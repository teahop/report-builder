"""Molly history API — staged extract → conflicts → draft (+ /ask pipeline, /ingest)."""

from __future__ import annotations

import json
import os
import time
from datetime import date, datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from langfuse import observe
from pydantic import ValidationError

from anchor import check_anchor_drift
from conflicts import detect_disagreements_from_ledger
from draft import draft_section
from draft_validators import validate_ledger_entailment
from extract import build_ledger
from ingest import classify_document
from case_purge import CasePurgeRequest, CasePurgeResponse, purge_case
from data_gate import assert_request_permitted
from stage_log import run_logged_stage
from provider import DEFAULT_MODEL, ModelProvider, compute_cost_usd
from retries import VALIDATION_RETRY_ATTEMPTS, run_with_validation_retries
from schemas import (
    AskRequest,
    AskResponse,
    Child,
    ConflictsRequest,
    ConflictsResponse,
    DraftRequest,
    DraftResponse,
    ExtractRequest,
    ExtractResponse,
    IngestRequest,
    IngestResponse,
    ReportSection,
    SaveCachedLedgerRequest,
    SaveCachedLedgerResponse,
    Source,
    SourcedFact,
)
from validators import (
    compute_age_years,
    validate_age_consistency,
    validate_provenance,
)
from profile import (
    backend_for_profile,
    env_file_for_profile,
    active_model_label,
    posture,
    set_active_backend,
)
from undersplit import detect_undersplit_facts
from trace_labels import app_environment, label_run

_DIR = Path(__file__).resolve().parent
_FIXTURES = _DIR / "fixtures"
_OPERATOR = _DIR / "static" / "operator"
_CACHE_LEDGER_001 = _DIR / "evals" / "cache" / "fixture_001_ledger.json"
_CACHE_001_CHILD_NAME = "Emma Rose Callahan"

load_dotenv(_DIR / env_file_for_profile(os.getenv("APP_PROFILE", "demo")))

app = FastAPI(
    title="Molly History Draft",
    description=(
        "Demo profile (APP_PROFILE unset): OpenAI, synthetic data only. "
        "Production profile (APP_PROFILE=production): BastionGPT API v2.0 under BAA. "
        "Pipeline: /extract → /conflicts → /draft/history. "
        "/ask runs that pipeline under the course-assignment contract. "
        "/ingest classifies a raw document for user confirmation (never silent). "
        "POST /case/purge deletes local artifacts and Langfuse traces for a case_id."
    ),
)
_backend = backend_for_profile()
set_active_backend(_backend)
provider = ModelProvider(backend=_backend)


def _plant_bad_age_section(body: AskRequest) -> ReportSection:
    """Deterministic bad draft so tests can prove the age validator fires."""

    wrong_age = compute_age_years(body.child.dob, body.child.evaluation_date) + 2
    source = body.sources[0]
    return ReportSection(
        section="history",
        prose=(
            f"{body.child.name} is a {wrong_age}-year-old student referred for "
            "evaluation of reading concerns. (PLANTED BAD AGE FOR VALIDATOR DEMO.)"
        ),
        facts=[
            SourcedFact(
                statement=f"{body.child.name} is {wrong_age} years old.",
                source_id=source.id,
                source_date=source.date,
                life_stage="current",
                reporter=None,
            )
        ],
        conflicts=[],
        coverage=["current"],
    )


def _run_pipeline(body: AskRequest, model: str) -> tuple[ReportSection, int, float, int]:
    """
    extract → conflicts → draft.

    Returns (section, tokens_used, cost_usd, age_years_expected).
    Token/cost sum every model call (extraction + draft + entailment).
    """

    (
        ledger,
        tokens_by_source,
        extract_prompt,
        extract_completion,
        _pred_review,
        _subj_review,
        _gap,
        _timelines,
    ) = build_ledger(
        provider,
        child=body.child,
        sources=body.sources,
        model=model,
    )
    extract_tokens = sum(tokens_by_source.values())
    extract_cost = compute_cost_usd(model, extract_prompt, extract_completion)

    conflicts, variance, _tls, _, _ = detect_disagreements_from_ledger(ledger)

    draft_body = DraftRequest(
        confirm_synthetic=True,
        section=body.section,
        ledger=ledger,
        conflicts=conflicts,
        variance=variance,
        model=model,
        entailment_model="gpt-4o-mini",
    )
    draft_resp = draft_section(provider, draft_body)
    if not draft_resp.section_populated or draft_resp.answer is None:
        raise ValueError(draft_resp.empty_reason or "Draft section not populated")

    tokens_used = extract_tokens + draft_resp.tokens_used
    cost_usd = extract_cost + draft_resp.cost_usd

    expected_age = validate_age_consistency(
        draft_resp.answer,
        dob=body.child.dob,
        evaluation_date=body.child.evaluation_date,
        ledger=ledger,
    )
    validate_provenance(draft_resp.answer, body.sources)

    return draft_resp.answer, tokens_used, cost_usd, expected_age


@app.get("/")
def home() -> FileResponse:
    """Multi-source demo UI (static file — avoids blank pages from f-string HTML)."""
    return FileResponse(_DIR / "static" / "index.html", media_type="text/html; charset=utf-8")


@app.get("/brief")
def brief_page() -> FileResponse:
    """One-page Demo Day brief — stranger-readable; no API key."""
    path = _DIR / "static" / "brief.html"
    if not path.is_file():
        raise HTTPException(status_code=404, detail="brief page missing")
    return FileResponse(path, media_type="text/html; charset=utf-8")


@app.get("/favicon.png", include_in_schema=False)
@app.get("/favicon.ico", include_in_schema=False)
def favicon() -> FileResponse:
    return FileResponse(_DIR / "favicon.png", media_type="image/png")


@app.get("/fixtures/{name}", response_model=None)
def get_fixture(name: str) -> FileResponse | JSONResponse:
    """Serve synthetic fixtures for the multi-source home UI and operator console."""

    safe = Path(name).name
    # Per-file case: assemble ask-shaped payload from the manifest (do not
    # inline ~900KB of duplicated content into a single static file).
    if safe in {"fixture_001", "fixture_001.json"}:
        return JSONResponse(_assemble_fixture_001_ask())

    if safe in {"cached_ledger_001", "cached_ledger_001.json"}:
        return _cached_ledger_001()

    if not safe.endswith(".json"):
        raise HTTPException(status_code=404, detail="Fixture not found")
    path = _FIXTURES / safe
    if not path.is_file() or not path.resolve().is_relative_to(_FIXTURES.resolve()):
        raise HTTPException(status_code=404, detail="Fixture not found")
    return FileResponse(path, media_type="application/json")


def _cached_ledger_001() -> JSONResponse:
    """Fixture_001 ledger from evals/cache — GET does not overwrite the file."""

    if not _CACHE_LEDGER_001.is_file():
        raise HTTPException(status_code=404, detail="cached fixture_001 ledger not on this deploy")
    payload = json.loads(_CACHE_LEDGER_001.read_text(encoding="utf-8"))
    ledger = payload.get("ledger")
    if not isinstance(ledger, dict):
        raise HTTPException(status_code=500, detail="cache file missing ledger")
    return JSONResponse(ledger)


@app.post("/fixtures/cached_ledger_001")
def save_cached_ledger_001(body: SaveCachedLedgerRequest) -> SaveCachedLedgerResponse:
    """Overwrite the fixture_001 smoke parent. Operator-only; not called by /extract."""

    child_name = (body.ledger.child.name or "").strip()
    if child_name != _CACHE_001_CHILD_NAME:
        raise HTTPException(
            status_code=400,
            detail=(
                f"cached ledger 001 is { _CACHE_001_CHILD_NAME } only; "
                f"got {child_name or '(missing name)'}"
            ),
        )
    built_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = {
        "model": body.model or "gpt-4o-mini",
        "built_at": built_at,
        "source": "operator_save",
        "ledger": body.ledger.model_dump(mode="json"),
    }
    _CACHE_LEDGER_001.parent.mkdir(parents=True, exist_ok=True)
    tmp = _CACHE_LEDGER_001.with_name(_CACHE_LEDGER_001.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp.replace(_CACHE_LEDGER_001)
    try:
        shown = str(_CACHE_LEDGER_001.relative_to(_DIR))
    except ValueError:
        shown = str(_CACHE_LEDGER_001)
    return SaveCachedLedgerResponse(
        path=shown,
        built_at=built_at,
        fact_count=len(body.ledger.facts),
        child_name=child_name,
    )


def _assemble_fixture_001_ask() -> dict:
    """Build an /ask-shaped body from fixtures/fixture_001/manifest.json."""

    man_path = _FIXTURES / "fixture_001" / "manifest.json"
    if not man_path.is_file():
        raise HTTPException(status_code=404, detail="fixture_001 manifest not found")

    man = json.loads(man_path.read_text(encoding="utf-8"))
    child = Child.model_validate(man["child"]).model_dump()
    sources: list[dict] = []
    for f in man["files"]:
        fx_path = man_path.parent / f["fixture"]
        if not fx_path.is_file():
            raise HTTPException(status_code=404, detail=f"Missing {f['fixture']}")
        fx = json.loads(fx_path.read_text(encoding="utf-8"))
        sources.append(Source.model_validate(fx["sources"][0]).model_dump())
    return {
        "confirm_synthetic": True,
        "section": man.get("section") or "history",
        "child": child,
        "sources": sources,
        "model": "gpt-4o-mini",
    }


@app.get("/health")
def health() -> dict[str, object]:
    snap = posture()
    bastion = snap["backend"] == "bastion"
    return {
        "status": "ok",
        "runtime": "bastiongpt-api-v2.0" if bastion else "openai-synthetic-only",
        "production": (
            "bastiongpt-baa-this-instance" if bastion else "bastiongpt-baa-not-this-repo"
        ),
        "pipeline": "extract→conflicts→draft",
        "profile": snap["profile"],
        "backend": snap["backend"],
        "restricted_allowed": snap["restricted_allowed"],
        "posture": snap["label"],
    }


@app.post("/case/purge")
def case_purge_endpoint(body: CasePurgeRequest) -> CasePurgeResponse:
    """Delete local artifacts and Langfuse traces for one case_id."""

    def _run() -> CasePurgeResponse:
        assert_request_permitted(body)
        try:
            result = purge_case(body.case_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="invalid case_id") from exc
        return CasePurgeResponse.model_validate(result)

    return run_logged_stage("case_purge", _run)


@app.post("/ingest")
@observe(name="stage.ingest")
def ingest(body: IngestRequest) -> IngestResponse:
    """
    Classify one raw document → {source_type, source_date, label, doc_class} for confirmation.

    Never silent: suggestion is returned; caller must confirm before the document
    enters the case packet. A wrong date is a provenance failure.
    """

    def _run() -> IngestResponse:
        assert_request_permitted(body)
        model = active_model_label(body.model or "gpt-4o-mini")

        def _attempt(_attempt_i: int) -> IngestResponse:
            start = time.perf_counter()
            suggestion, tokens, prompt_tok, completion_tok = classify_document(
                provider,
                content=body.content,
                model=model,
                today=date.today().isoformat(),
            )
            return IngestResponse(
                suggestion=suggestion,
                tokens_used=tokens,
                model=model,
                latency_ms=int((time.perf_counter() - start) * 1000),
                cost_usd=round(compute_cost_usd(model, prompt_tok, completion_tok), 6),
            )

        with label_run(
            session_id=body.case_id,
            tags=["app", "ingest"],
            environment=app_environment(),
            metadata={"package": "ingest", "model": model, "case_id": body.case_id},
        ):
            return run_with_validation_retries(
                _attempt,
                failure_prefix="Ingest failed validation after retry",
            )

    return run_logged_stage("ingest", _run)


@app.post("/extract")
@observe(name="stage.extract")
def extract(body: ExtractRequest) -> ExtractResponse:
    """
    Build or grow a case Ledger: one model call per new source, atomic facts only.

    Optional prior_ledger → extract new source(s), merge by source_id, recompute
    derived facts. No prior → build from scratch (batch / demo path).
    Returns ledger + gap_report + timelines (computed view). Nothing persisted.
    """

    def _run() -> ExtractResponse:
        assert_request_permitted(body)
        model = active_model_label(body.model or DEFAULT_MODEL)

        def _attempt(_attempt_i: int) -> ExtractResponse:
            start = time.perf_counter()
            (
                ledger,
                tokens_by_source,
                prompt_tokens,
                completion_tokens,
                review,
                subject_review,
                gap_report,
                timelines,
            ) = build_ledger(
                provider,
                child=body.child,
                sources=body.sources,
                model=model,
                prior_ledger=body.prior_ledger,
            )
            tokens_used = sum(tokens_by_source.values())
            cost_usd = compute_cost_usd(model, prompt_tokens, completion_tokens)

            entailment_failures = []
            if not body.skip_entailment:
                # Bastion serves every call regardless of the requested model,
                # so the label (and cost) follow the backend, not the request.
                entailment_model = active_model_label(
                    body.entailment_model or "gpt-4o-mini"
                )
                new_source_ids = {s.id for s in body.sources}
                entailment_failures, e_total, e_prompt, e_completion = (
                    validate_ledger_entailment(
                        provider,
                        model=entailment_model,
                        ledger=ledger,
                        source_ids=new_source_ids,
                    )
                )
                tokens_used += e_total
                cost_usd += compute_cost_usd(entailment_model, e_prompt, e_completion)

            latency_ms = int((time.perf_counter() - start) * 1000)
            return ExtractResponse(
                ledger=ledger,
                gap_report=gap_report,
                timelines=timelines,
                anchor_drift=check_anchor_drift(ledger),
                entailment_failures=entailment_failures,
                undersplit_findings=detect_undersplit_facts(ledger),
                tokens_used=tokens_used,
                model=model,
                latency_ms=latency_ms,
                cost_usd=round(cost_usd, 6),
                tokens_by_source=tokens_by_source,
                predicates_for_review=review,
                subjects_for_review=subject_review,
            )

        with label_run(
            session_id=body.case_id,
            tags=["app", "extract"],
            environment=app_environment(),
            metadata={"package": "extract", "model": model, "case_id": body.case_id},
        ):
            return run_with_validation_retries(
                _attempt,
                failure_prefix="Extraction failed validation after retry",
            )

    return run_logged_stage("extract", _run)


@app.post("/conflicts")
def conflicts(body: ConflictsRequest) -> ConflictsResponse:
    """
    Ledger in → record conflicts + perspectival variance + timelines out.

    Deterministic: no model call, no domain keywords. Nothing is persisted.
    """

    conflict_list, variance_list, timelines, review, subject_review = (
        detect_disagreements_from_ledger(body.ledger)
    )
    return ConflictsResponse(
        conflicts=conflict_list,
        variance=variance_list,
        timelines=timelines,
        predicates_for_review=review,
        subjects_for_review=subject_review,
    )


@app.post("/ask")
@observe(name="stage.ask")
def ask(body: AskRequest) -> AskResponse:
    """
    Course-assignment contract: AskRequest in → answer + tokens_used + cost_usd.

    Internally runs extract → conflicts → draft. Token/cost sum every model call
    in the pipeline (including per-fact entailment). Nothing persisted.
    """

    def _run() -> AskResponse:
        assert_request_permitted(body)
        model = body.model or DEFAULT_MODEL

        # force_bad_age burns attempt 0; keep headroom for age/provenance retries.
        max_attempts = 3 if body.force_bad_age else VALIDATION_RETRY_ATTEMPTS

        def _attempt(attempt: int) -> AskResponse:
            start = time.perf_counter()

            if body.force_bad_age and attempt == 0:
                section = _plant_bad_age_section(body)
                tokens_used = 0
                cost_usd = 0.0
                expected_age = validate_age_consistency(
                    section,
                    dob=body.child.dob,
                    evaluation_date=body.child.evaluation_date,
                )
                validate_provenance(section, body.sources)
            else:
                section, tokens_used, cost_usd, expected_age = _run_pipeline(body, model)

            latency_ms = int((time.perf_counter() - start) * 1000)
            return AskResponse(
                answer=section,
                tokens_used=tokens_used,
                model=model,
                latency_ms=latency_ms,
                cost_usd=round(cost_usd, 6),
                age_years_expected=expected_age,
            )

        with label_run(
            session_id=body.case_id,
            tags=["app", "ask"],
            environment=app_environment(),
            metadata={"package": "ask", "model": model, "case_id": body.case_id},
        ):
            return run_with_validation_retries(
                _attempt,
                max_attempts=max_attempts,
                failure_prefix="Draft failed validation after retry",
            )

    return run_logged_stage("ask", _run)


# Reason for Referral vertical slice — separate router; do not fold into /draft.
from referral_api import build_referral_router  # noqa: E402

app.include_router(build_referral_router(provider))

# History package — production drafting path (POST /draft/history).
from history_api import build_history_router  # noqa: E402

app.include_router(build_history_router(provider))

# Session 5 memory surface — read-only store + recall; never writes the store.
from memory_api import build_memory_router  # noqa: E402

app.include_router(build_memory_router())


class _RevalidatingStatic(StaticFiles):
    """Operator assets revalidate on every load.

    Without an explicit Cache-Control the browser caches heuristically, so a
    deploy can pair a fresh index.html with a stale operator_live.js — the
    console then dies on a helper the cached script has never heard of.
    `no-cache` still allows a 304 via the existing ETag, so this costs a
    conditional request, not a re-download.
    """

    def file_response(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response


@app.get("/operator", include_in_schema=False)
def operator_redirect() -> RedirectResponse:
    return RedirectResponse(url="/operator/", status_code=307)


if _OPERATOR.is_dir():
    app.mount(
        "/operator",
        _RevalidatingStatic(directory=str(_OPERATOR), html=True),
        name="operator",
    )
