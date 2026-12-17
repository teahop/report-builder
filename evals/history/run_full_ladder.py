"""Full History ladder: extract → ledger → brief → production draft.

The draft stage runs the production path (`history_draft.py`, the code behind
`POST /draft/history`: voice gates, `align_prose_to_facts`, entailment unless
`--skip-entailment`), not the diagnostic `history_writer.py` (DECISIONS
2026-08-21). Ladder runs before that change drafted through the diagnostic writer
and stay as that writer's record.

Does not overwrite evals/cache/fixture_001_ledger.json or evals/history/briefs/.
Does not auto-accept the ledger. Chart composer stays later.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_WEEK1 = Path(__file__).resolve().parents[2]
if str(_WEEK1) not in sys.path:
    sys.path.insert(0, str(_WEEK1))

from dotenv import load_dotenv

load_dotenv(_WEEK1 / ".env")

from conflicts import detect_disagreements_from_ledger
from evals.panel_checks import score_history_record
from evals.receipts.hashing import sha256_text
from evals.receipts.models import ArtifactRef, StageConfig
from evals.receipts.store import ReceiptStore, build_receipt, new_run_id
from extract import (
    EXTRACT_SYSTEM_PROMPT,
    build_ledger,
)
from history_compiler import (
    case_brief_json,
    compile_history_plan,
    render_evidence_brief_markdown,
)
from evals.history.production_draft import (
    PACKAGE as DRAFT_PACKAGE,
    TRACE_ALIGNMENT_STATUS,
    WRITER_MODULE,
    build_request,
    draft_production,
    resolve_provider,
    response_record,
)
from history_draft import history_policy_hash
from history_langfuse import flush_langfuse
from history_schemas import HistoryDraftRequest, HistoryDraftResponse
from history_structure import structure_spec_hash
from langfuse import observe
from provider import (
    BASTION_MODEL,
    DRAFT_TEMPERATURE,
    EXTRACT_TEMPERATURE,
    ModelProvider,
)
from fixtures.case_manifest import FIXTURE_001_MANIFEST_PATH, load_case_manifest
from trace_labels import ENV_EVAL, label_run

_CACHE = _WEEK1 / "evals" / "cache" / "fixture_001_ledger.json"
_OUT_ROOT = _WEEK1 / "evals" / "history" / "diagnostic_ladder"
_FIXTURE_ID = "fixture_001"
_STRUCTURE_SPEC_ID = "provisional_tj_v1"
# The parent half of the old history_writer banner still holds; the
# "prose→trace alignment not run" half does not — production aligns every section.
DIAGNOSTIC_BANNER = (
    "INTERIM PARENT — extraction accepted-for-now (2026-08-19), not final"
)
TABLE_POSITION_MARKER = "[SCHOOL HISTORY CHART — production table blocks, see sections/]"


class RecordingProvider:
    """Wraps ModelProvider and keeps every structured call's raw text."""

    def __init__(self, inner: ModelProvider) -> None:
        self._inner = inner
        self.calls: list[dict[str, Any]] = []

    def complete_structured(self, *args: Any, **kwargs: Any) -> Any:
        result = self._inner.complete_structured(*args, **kwargs)
        user = kwargs.get("user") or ""
        messages = kwargs.get("messages")
        source_id = None
        try:
            source_id = json.loads(user)["source"]["id"]
        except (TypeError, ValueError, KeyError):
            pass
        parsed = None
        data = getattr(result, "data", None)
        if data is not None and hasattr(data, "model_dump"):
            parsed = data.model_dump(mode="json")
        self.calls.append(
            {
                "source_id": source_id,
                "schema": getattr(kwargs.get("schema"), "__name__", None),
                "temperature": kwargs.get("temperature"),
                "user_sha256": sha256_text(user) if isinstance(user, str) else None,
                "messages_sha256": (
                    sha256_text(json.dumps(messages, ensure_ascii=False))
                    if messages
                    else None
                ),
                "raw_text": getattr(result, "raw_text", None),
                "parsed": parsed,
                "tokens": {
                    "total": getattr(result, "total_tokens", 0),
                    "prompt": getattr(result, "prompt_tokens", 0),
                    "completion": getattr(result, "completion_tokens", 0),
                },
            }
        )
        return result


def _sha_file(path: Path) -> str | None:
    if not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _banner_page(body: str) -> str:
    return f"{DIAGNOSTIC_BANNER}\n\n{body.rstrip()}\n"


# Filled once in main(); read by the @observe wrappers so every span in the
# ladder carries the same run identity.
_RUN_SESSION_ID: str | None = None
_RUN_LABELS: dict[str, Any] = {}


def _stage_labels(stage: str) -> dict[str, Any]:
    return {**_RUN_LABELS, "stage": stage}


@observe(name="eval.history.full_ladder.extract_source")
def _extract_source(provider: RecordingProvider, **kwargs: Any) -> Any:
    with label_run(
        session_id=_RUN_SESSION_ID,
        tags=["eval", "history", "full_ladder", "extract", _FIXTURE_ID],
        environment=ENV_EVAL,
        metadata=_stage_labels("extract"),
    ):
        return build_ledger(provider, **kwargs)  # type: ignore[arg-type]


@observe(name="eval.history.full_ladder.draft_history")
def _draft_history(provider: RecordingProvider, body: HistoryDraftRequest) -> HistoryDraftResponse:
    with label_run(
        session_id=_RUN_SESSION_ID,
        tags=["eval", "history", "full_ladder", "production_draft", _FIXTURE_ID],
        environment=ENV_EVAL,
        metadata=_stage_labels("draft_history"),
    ):
        return draft_production(
            provider,
            body,
            failure_prefix="Full ladder production draft failed validation after retry",
        )


def _compile_briefs(ledger: Any, out_dir: Path) -> dict[str, str | None]:
    conflicts, variance, *_ = detect_disagreements_from_ledger(ledger)
    plan = compile_history_plan(ledger, structure_spec_id="provisional_tj_v1")
    out_dir.mkdir(parents=True, exist_ok=True)
    hashes: dict[str, str | None] = {}
    for section in plan.sections:
        md = render_evidence_brief_markdown(
            plan, section, ledger, conflicts=conflicts, variance=variance
        )
        md_path = out_dir / f"{section.section_key}.md"
        md_path.write_text(_banner_page(md), encoding="utf-8")
        brief = case_brief_json(
            plan,
            section,
            ledger,
            conflicts=conflicts,
            variance=variance,
            reuse_records=[],
            fewshots=[],
        )
        json_path = out_dir / f"{section.section_key}.json"
        json_path.write_text(brief + "\n", encoding="utf-8")
        hashes[json_path.name] = _sha_file(json_path)
    return hashes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--provider",
        choices=("openai", "bastion"),
        default="bastion",
        help="Extract and draft on the same backend. Default: bastion.",
    )
    parser.add_argument(
        "--skip-entailment",
        action="store_true",
        help="Skip per-statement entailment in the draft stage (production runs it).",
    )
    args = parser.parse_args(argv)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_dir = _OUT_ROOT / f"run-{stamp}"
    run_dir.mkdir(parents=True, exist_ok=True)
    extract_dir = run_dir / "extract"
    extract_dir.mkdir()
    sections_dir = run_dir / "sections"
    sections_dir.mkdir()
    briefs_dir = run_dir / "briefs"
    # Provider-derived, not hardcoded: a run id that says "bastion" on an OpenAI
    # run is a label that lies, and it is the label the receipts and the Langfuse
    # session are both keyed on.
    receipt_run_id = new_run_id(f"{args.provider}-full-ladder")

    # Extract keeps its existing label; the draft stage reports what
    # POST /draft/history reports for this backend.
    inner, draft_model = resolve_provider(args.provider)
    model = BASTION_MODEL if args.provider == "bastion" else "gpt-4o-mini"
    provider = RecordingProvider(inner)

    global _RUN_SESSION_ID, _RUN_LABELS
    _RUN_SESSION_ID = receipt_run_id
    _RUN_LABELS = {
        "package": "history_full_ladder_production",
        "fixture_id": _FIXTURE_ID,
        "receipt_run_id": receipt_run_id,
        "provider": args.provider,
        "model": model,
        "draft_model": draft_model,
        "writer_module": WRITER_MODULE,
        "skip_entailment": args.skip_entailment,
        "run_dir": run_dir.name,
        "extract_prompt_sha256": sha256_text(EXTRACT_SYSTEM_PROMPT),
        "structure_spec_id": _STRUCTURE_SPEC_ID,
        "structure_spec_hash": structure_spec_hash(_STRUCTURE_SPEC_ID),
        "confirm_synthetic": True,
    }

    child, sources, _keys = load_case_manifest(FIXTURE_001_MANIFEST_PATH)
    ledger = None
    extract_tokens = 0
    extract_prompt = 0
    extract_completion = 0
    extract_call_count = 0
    tokens_by_source: dict[str, int] = {}
    extract_failures: list[dict[str, str]] = []
    predicates_for_review: list[str] = []
    subjects_for_review: list[str] = []
    start = time.perf_counter()

    print(
        f"FULL LADDER extract→ledger→brief→production draft ({WRITER_MODULE})  "
        f"provider={args.provider} model={model} draft_model={draft_model} "
        f"entailment={'skipped' if args.skip_entailment else 'run'}"
    )
    print(f"run_dir={run_dir}")
    print("Does not overwrite evals/cache/fixture_001_ledger.json")
    print()

    try:
        for source in sources:
            before = len(provider.calls)
            label = "SKIP-score" if source.doc_class == "score_report" else "EXTRACT"
            print(f"  {label} {source.id} {source.label!r} …", flush=True)
            t0 = time.perf_counter()
            try:
                ledger, toks, p_tok, c_tok, review, subj_review, *_rest = _extract_source(
                    provider,
                    child=child,
                    sources=[source],
                    model=model,
                    prior_ledger=ledger,
                )
            except Exception as exc:  # noqa: BLE001 — record then abort
                raw = getattr(exc, "raw_text", None)
                extract_failures.append(
                    {
                        "source_id": source.id,
                        "error": f"{type(exc).__name__}: {exc}",
                        "raw_text_chars": len(raw or ""),
                    }
                )
                (extract_dir / "failures.json").write_text(
                    json.dumps(extract_failures, indent=2) + "\n", encoding="utf-8"
                )
                if raw:
                    (extract_dir / f"{source.id}_parse_error.txt").write_text(
                        raw, encoding="utf-8"
                    )
                print(f"    FAILED {type(exc).__name__}: {exc}", file=sys.stderr)
                return 1
            tokens_by_source.update(toks)
            extract_tokens += sum(toks.values())
            extract_prompt += p_tok
            extract_completion += c_tok
            for name in review:
                if name not in predicates_for_review:
                    predicates_for_review.append(name)
            for name in subj_review:
                if name not in subjects_for_review:
                    subjects_for_review.append(name)
            new_calls = provider.calls[before:]
            extract_call_count += len(new_calls)
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            extra = f" new_predicates={review}" if review else ""
            print(
                f"    chunks={len(new_calls)} facts_so_far={len(ledger.facts)} "
                f"ms={elapsed_ms}{extra}",
                flush=True,
            )
            for i, call in enumerate(new_calls):
                chunk_path = extract_dir / f"{source.id}_chunk{i:02d}.json"
                chunk_path.write_text(
                    json.dumps(call, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
                raw = call.get("raw_text") or ""
                (extract_dir / f"{source.id}_chunk{i:02d}.txt").write_text(
                    raw, encoding="utf-8"
                )
            (run_dir / "ledger_partial.json").write_text(
                json.dumps(
                    {
                        "banner": DIAGNOSTIC_BANNER,
                        "last_source_id": source.id,
                        "facts": len(ledger.facts),
                        "ledger": ledger.model_dump(mode="json"),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
    finally:
        flush_langfuse()

    assert ledger is not None
    extract_ms = int((time.perf_counter() - start) * 1000)
    ledger_path = run_dir / "ledger.json"
    ledger_payload = {
        "banner": DIAGNOSTIC_BANNER,
        "provider": args.provider,
        "model": model,
        "extract_temperature": EXTRACT_TEMPERATURE,
        "built_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "extract_call_count": extract_call_count,
        "tokens_by_source": tokens_by_source,
        "ledger": ledger.model_dump(mode="json"),
    }
    ledger_path.write_text(
        json.dumps(ledger_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(
        f"extract done calls={extract_call_count} facts={len(ledger.facts)} "
        f"ms={extract_ms} predicates_for_review={predicates_for_review}"
    )

    brief_hashes = _compile_briefs(ledger, briefs_dir)
    print(f"briefs compiled under {briefs_dir.relative_to(_WEEK1)}")

    store = ReceiptStore()
    extract_receipt = build_receipt(
        store=store,
        run_id=receipt_run_id,
        stage="extract_raw",
        machine_payload={
            "provider": args.provider,
            "model": model,
            "extract_temperature": EXTRACT_TEMPERATURE,
            "system_prompt_sha256": sha256_text(EXTRACT_SYSTEM_PROMPT),
            "calls": provider.calls,
        },
        config=StageConfig(
            model=model,
            temperature=EXTRACT_TEMPERATURE,
            prompt_sha256=sha256_text(EXTRACT_SYSTEM_PROMPT),
            extra={"provider": args.provider, "fixture_id": "fixture_001"},
        ),
        counts={
            "extract_calls": extract_call_count,
            "sources": len(sources),
        },
        tokens={
            "total": extract_tokens,
            "prompt": extract_prompt,
            "completion": extract_completion,
        },
        latency_ms=extract_ms,
        lineage="evaluable",
        notes="Diagnostic complete-case extract. Not human-accepted.",
    )
    ledger_receipt = build_receipt(
        store=store,
        run_id=receipt_run_id,
        stage="ledger",
        machine_payload=ledger_payload,
        config=StageConfig(
            model=model,
            schema_version="1",
            extra={"provider": args.provider},
        ),
        parents=[
            ArtifactRef(
                stage="extract_raw",
                artifact_id=extract_receipt.artifact_id,
                sha256=extract_receipt.artifact_sha256,
                required_accepted=False,
            )
        ],
        counts={"facts": len(ledger.facts), "sources": len(ledger.sources)},
        lineage="evaluable",
        notes="Unaccepted diagnostic parent. Do not overwrite fixture_001 cache.",
    )
    brief_receipt = build_receipt(
        store=store,
        run_id=receipt_run_id,
        stage="brief",
        machine_payload={
            "structure_spec_id": "provisional_tj_v1",
            "compiled_brief_sha256": brief_hashes,
        },
        config=StageConfig(structure_spec_id="provisional_tj_v1"),
        parents=[
            ArtifactRef(
                stage="ledger",
                artifact_id=ledger_receipt.artifact_id,
                sha256=ledger_receipt.artifact_sha256,
                required_accepted=False,
            )
        ],
        lineage="evaluable",
        notes="Compiled from this run's Bastion ledger, not the cached OpenAI parent.",
    )

    conflicts, variance, *_ = detect_disagreements_from_ledger(ledger)
    body = build_request(
        ledger,
        conflicts=conflicts,
        variance=variance,
        model=draft_model,
        structure_spec_id=_STRUCTURE_SPEC_ID,
        skip_entailment=args.skip_entailment,
        case_id=receipt_run_id,
    )
    draft_calls_before = len(provider.calls)
    write_start = time.perf_counter()
    print(f"  DRAFT production path ({WRITER_MODULE}) …", flush=True)
    try:
        response = _draft_history(provider, body)
    except Exception as exc:  # noqa: BLE001 — record then abort, like extract
        draft_calls = provider.calls[draft_calls_before:]
        (run_dir / "draft_failure.json").write_text(
            json.dumps(
                {"error": f"{type(exc).__name__}: {exc}", "calls": draft_calls},
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        print(f"    DRAFT FAILED {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    finally:
        flush_langfuse()

    write_ms = int((time.perf_counter() - write_start) * 1000)
    draft_calls = provider.calls[draft_calls_before:]
    call_count = sum(1 for c in draft_calls if c.get("schema") == "ModelDraftOutput")
    entailment_call_count = sum(
        1 for c in draft_calls if c.get("schema") == "EntailmentJudgment"
    )
    record = {
        "fixture_id": _FIXTURE_ID,
        "provider": args.provider,
        "temperature": DRAFT_TEMPERATURE,
        "receipt_run_id": receipt_run_id,
        "status": "ok",
        **response_record(response, skip_entailment=args.skip_entailment),
    }
    (run_dir / "draft_record.json").write_text(
        json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (run_dir / "draft_calls.json").write_text(
        json.dumps(draft_calls, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    section_results: list[dict] = []
    for section in record["sections"]:
        if not section["section_populated"]:
            continue
        section_results.append(section)
        (sections_dir / f"{section['section_key']}.json").write_text(
            json.dumps(section, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        (sections_dir / f"{section['section_key']}.md").write_text(
            _banner_page(f"## {section['display_label']}\n\n{section['prose']}"),
            encoding="utf-8",
        )
    tokens_used = response.tokens_used
    cost_usd = response.cost_usd
    assembled_text = _banner_page(response.rendered_prose)
    (run_dir / "assembled.md").write_text(assembled_text, encoding="utf-8")
    prompt_tokens = sum(c["tokens"]["prompt"] for c in draft_calls)
    completion_tokens = sum(c["tokens"]["completion"] for c in draft_calls)

    draft_receipt = build_receipt(
        store=store,
        run_id=receipt_run_id,
        stage="draft",
        machine_payload=record,
        config=StageConfig(
            model=draft_model,
            temperature=DRAFT_TEMPERATURE,
            prompt_sha256=response.prompt_hash,
            structure_spec_id=_STRUCTURE_SPEC_ID,
            extra={
                "provider": args.provider,
                "writer_module": WRITER_MODULE,
                "policy_hash": history_policy_hash(),
                "voice_store_sha": response.voice_store_sha,
                "skip_entailment": args.skip_entailment,
            },
        ),
        parents=[
            ArtifactRef(
                stage="brief",
                artifact_id=brief_receipt.artifact_id,
                sha256=brief_receipt.artifact_sha256,
                required_accepted=False,
            )
        ],
        counts={
            "draft_calls": call_count,
            "entailment_calls": entailment_call_count,
            "voice_gate_failures": len(record["voice_gate_failures"]),
            "entailment_failures": len(record["entailment"]["failures"]),
        },
        tokens={
            "total": tokens_used,
            "prompt": prompt_tokens,
            "completion": completion_tokens,
        },
        latency_ms=write_ms,
        lineage="evaluable",
        notes=(
            f"Production History draft ({WRITER_MODULE}, POST /draft/history path). "
            "Parent interim-accepted."
        ),
    )

    cached_sha = _sha_file(_CACHE)
    ledger_sha = _sha_file(ledger_path)
    gate = record["voice_gate_summary"]
    entail = record["entailment"]
    manifest = {
        "banner": DIAGNOSTIC_BANNER,
        "fixture_id": "fixture_001",
        "package": "history_full_ladder_production",
        "draft_package": DRAFT_PACKAGE,
        "writer_module": WRITER_MODULE,
        "upstream_parent": f"this run's {args.provider} extract/ledger (interim acceptance)",
        "provider": args.provider,
        "model": model,
        "draft_model": draft_model,
        "extract_temperature": EXTRACT_TEMPERATURE,
        "draft_temperature": DRAFT_TEMPERATURE,
        "extract_call_count": extract_call_count,
        "draft_call_count": call_count,
        "entailment_call_count": entailment_call_count,
        "extract_tokens": {
            "total": extract_tokens,
            "prompt": extract_prompt,
            "completion": extract_completion,
        },
        "draft_tokens": {
            "total": tokens_used,
            "prompt": prompt_tokens,
            "completion": completion_tokens,
            "by_stage": record["tokens_by_stage"],
        },
        # Draft-stage cost as POST /draft/history reports it; extract not priced.
        "draft_cost_usd": cost_usd,
        "extract_latency_ms": extract_ms,
        "draft_latency_ms": write_ms,
        "facts": len(ledger.facts),
        "predicates_for_review": predicates_for_review,
        "subjects_for_review": subjects_for_review,
        "policy_hash": record["policy_hash"],
        "prompt_hash": record["prompt_hash"],
        "voice_store_sha": record["voice_store_sha"],
        "voice_gate_summary": gate,
        "entailment": {
            "status": entail["status"],
            "statements": entail["statements"],
            "failures": len(entail["failures"]),
        },
        "extract_prompt_sha256": sha256_text(EXTRACT_SYSTEM_PROMPT),
        "structure_spec_id": _STRUCTURE_SPEC_ID,
        "structure_spec_hash": structure_spec_hash(_STRUCTURE_SPEC_ID),
        "did_not_overwrite_cache": True,
        "cached_openai_ledger_sha256": cached_sha,
        "this_run_ledger_path": str(ledger_path.relative_to(_WEEK1)),
        "this_run_ledger_sha256": ledger_sha,
        "compiled_brief_sha256": brief_hashes,
        "receipt_run_id": receipt_run_id,
        "receipts": {
            "extract_raw": extract_receipt.artifact_id,
            "ledger": ledger_receipt.artifact_id,
            "brief": brief_receipt.artifact_id,
            "draft": draft_receipt.artifact_id,
        },
        "trace_alignment_status": TRACE_ALIGNMENT_STATUS,
        "skip_entailment": args.skip_entailment,
        "chart_composer": "not_exercised",
        "table_position_marker": TABLE_POSITION_MARKER,
        "section_keys": [r["section_key"] for r in section_results],
        "langfuse_trace_id": record["trace_id"],
        "langfuse_url": record["langfuse_url"],
        "tokens_by_source": tokens_by_source,
    }
    (run_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )

    entail_cell = (
        "skipped (`--skip-entailment`)"
        if entail["status"] == "skipped"
        else f"{len(entail['failures'])} failures / {entail['statements']} statements"
    )
    ladder = f"""{DIAGNOSTIC_BANNER}

# Ladder report — extract → ledger → brief → production draft

**Run:** `{run_dir.name}`
**Package:** production History draft (`{WRITER_MODULE}`, the `POST /draft/history` path) on a same-provider extract
**Provider:** {args.provider} · **Extract model:** {model} · **Draft model:** {draft_model}
**Extract calls:** {extract_call_count} (temp {EXTRACT_TEMPERATURE})
**Draft calls:** {call_count} (temp {DRAFT_TEMPERATURE}) · **Entailment calls:** {entailment_call_count}
**Facts in this ledger:** {len(ledger.facts)}
**Did not overwrite** `evals/cache/fixture_001_ledger.json` (sha `{cached_sha}`)
**This-run ledger sha:** `{ledger_sha}`
**Receipts:** `{receipt_run_id}`
**trace_alignment_status:** `{TRACE_ALIGNMENT_STATUS}`

| Stage | What this run can establish | Current status |
|---|---|---|
| source → raw extraction | complete-case extract; raw text retained per chunk | {extract_call_count} calls; interim-accepted |
| raw extraction → deterministic disposition | production extract gates applied | inspect extract/ and ledger.json |
| disposition → ledger | exact parent identifiable | interim-accepted; sha `{ledger_sha}` |
| ledger → brief | compiled from this ledger, not the OpenAI cache | hashed in manifest |
| brief → prose | production policy + Phase 1 examples, one call per populated section | {call_count} draft calls; see assembled.md, draft_record.json |
| prose → trace alignment | `align_prose_to_facts` on every section | statements + fact_ids in sections/*.json |
| voice gates | deterministic voice gates from the voice store | {gate['fail']} fail / {gate['pass']} pass / {gate['not_applicable']} n.a. |
| statement → source entailment | per-statement entailment | {entail_cell} |
| chart composition | not exercised | table blocks as drafted |

HARD STOP. No retune. No sweep. Parent is interim-accepted, not final.
"""
    (run_dir / "ladder_report.md").write_text(ladder, encoding="utf-8")

    print()
    print(assembled_text)
    print(f"run_dir={run_dir}")
    print(
        f"extract_calls={extract_call_count} draft_calls={call_count} "
        f"entailment_calls={entailment_call_count} facts={len(ledger.facts)} "
        f"provider={args.provider} model={model} draft_model={draft_model}"
    )
    print(
        f"voice_gate fail={gate['fail']} pass={gate['pass']} "
        f"n.a.={gate['not_applicable']}  entailment={entail_cell}"
    )
    for check in record["voice_gate_failures"]:
        print(f"  VOICE FAIL {check.get('section_key')}/{check.get('id')}: {check.get('summary')}")
    print()
    print(
        "TRACE checks — production path (the 2026-08-14 0/20 opener and 1/20 "
        "summarative figures are the diagnostic writer's baseline, not this path's)"
    )
    for check in score_history_record(record):
        mark = "pass" if check.passed else "fail"
        print(f"  {check.name}: {mark} — {check.detail}")
    print("HARD STOP — full ladder; no retune / no sweep / parent interim-accepted.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
