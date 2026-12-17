"""Production History drafting for eval runners — the `POST /draft/history` path.

Eval runners that report a drafting number must draft through this module, not
`history_writer.py` (DECISIONS 2026-08-21: the standing drafting numbers measured
the diagnostic writer). It calls `history_draft.draft_history_package` exactly as
`history_api.draft_history` does — data gate, validation retries, voice gates,
`align_prose_to_facts`, entailment unless skipped — and flattens the response into
a JSONL record that `evals/panel_checks.py` and the register judge's sweep loader
(`rec["blocks"][i]["prose" | "block_label"]`, `run_index`, `trace_id`) still read.
"""

from __future__ import annotations

import time
from typing import Any

from data_gate import assert_request_permitted
from history_draft import draft_history_package
from history_schemas import HistoryDraftRequest, HistoryDraftResponse
from provider import ModelProvider
from retries import VALIDATION_RETRY_ATTEMPTS, run_with_validation_retries
from schemas import Ledger

PACKAGE = "history_draft_production"
WRITER_MODULE = "history_draft.py"
PROVIDERS = ("openai", "bastion")
OPENAI_DRAFT_MODEL = "gpt-4o-mini"
# What `POST /draft/history` reports on Bastion (`profile.active_model_label`).
# Not `provider.BASTION_MODEL` ("bastiongpt-auto"): that label has no price row,
# so compute_cost_usd would bill Bastion tokens at the gpt-4o fallback rate.
BASTION_DRAFT_MODEL = "bastiongpt-api-v2.0"
# Production runs align_prose_to_facts on every section; entailment is the only
# trace stage an eval can opt out of.
TRACE_ALIGNMENT_STATUS = "production_align_prose_to_facts"


def resolve_provider(name: str) -> tuple[ModelProvider, str]:
    """Backend + model label for a runner's ``--provider`` flag."""

    if name == "bastion":
        return ModelProvider(backend="bastion"), BASTION_DRAFT_MODEL
    if name == "openai":
        return ModelProvider(), OPENAI_DRAFT_MODEL
    raise ValueError(f"unknown provider {name!r}; expected one of {PROVIDERS}")


def build_request(
    ledger: Ledger,
    *,
    conflicts: list,
    variance: list,
    model: str,
    structure_spec_id: str = "provisional_tj_v1",
    skip_entailment: bool = False,
    case_id: str | None = None,
    data_class: str = "synthetic",
) -> HistoryDraftRequest:
    """Request for an anonymized fixture (default) or, with
    ``data_class="restricted"``, a real case — which the data gate in
    ``draft_production`` then admits only on production + Bastion.
    Entailment runs on the drafting backend.

    ``entailment_model`` is pinned to ``model``: the request default is
    ``gpt-4o-mini``, which on a Bastion run would mislabel the entailment calls and
    price them as OpenAI tokens.
    """

    return HistoryDraftRequest(
        data_class=data_class,
        confirm_synthetic=True if data_class == "synthetic" else None,
        case_id=case_id,
        ledger=ledger,
        conflicts=conflicts,
        variance=variance,
        structure_spec_id=structure_spec_id,
        model=model,
        entailment_model=model,
        skip_entailment=skip_entailment,
    )


def draft_production(
    provider: Any,
    body: HistoryDraftRequest,
    *,
    failure_prefix: str = "History production draft failed validation after retry",
) -> HistoryDraftResponse:
    """Same call sequence as ``POST /draft/history``, minus the HTTP layer."""

    assert_request_permitted(body)

    def _attempt(_attempt_i: int) -> HistoryDraftResponse:
        start = time.perf_counter()
        response = draft_history_package(provider, body)
        response.latency_ms = int((time.perf_counter() - start) * 1000)
        if not response.model:
            response.model = body.model or ""
        return response

    return run_with_validation_retries(
        _attempt,
        max_attempts=VALIDATION_RETRY_ATTEMPTS,
        failure_prefix=failure_prefix,
    )


def _statement_rows(statements: list[Any]) -> list[dict[str, Any]]:
    return [
        {"quote": s.quote, "statement": s.statement, "fact_ids": list(s.fact_ids)}
        for s in statements
    ]


def response_record(
    response: HistoryDraftResponse, *, skip_entailment: bool
) -> dict[str, Any]:
    """Everything the production path emits, in the sweep/ladder record shape.

    ``blocks`` is the flat per-block list the coding workbook and the register
    judge read; ``sections`` mirrors ``run_smoke``. Table blocks carry
    ``prose: ""`` plus the table, so prose-only readers skip them.
    """

    package = response.package
    sections: list[dict[str, Any]] = []
    blocks: list[dict[str, Any]] = []
    unanchored: list[str] = []
    for section in package.sections:
        section_blocks: list[dict[str, Any]] = []
        for drafted in section.blocks:
            db = drafted.draft_block
            row = {
                "section_key": section.section_key,
                "section_label": section.display_label,
                "block_key": drafted.block_key,
                "block_label": drafted.display_label,
                "kind": drafted.kind,
                "prose": db.prose or "",
                "fact_ids": list(drafted.fact_ids),
                "statements": _statement_rows(db.statements),
                "table": db.table.model_dump(mode="json") if db.table else None,
            }
            section_blocks.append(row)
            blocks.append(row)
        legacy = section.legacy_draft
        if legacy is not None:
            unanchored.extend(legacy.unanchored_quotes)
        sections.append(
            {
                "section_key": section.section_key,
                "display_label": section.display_label,
                "purpose": section.purpose,
                "section_populated": section.section_populated,
                "empty_reason": section.empty_reason,
                "blocks": section_blocks,
                "prose": section.draft_output.prose if section.draft_output else "",
                "statements": (
                    _statement_rows(section.draft_output.statements)
                    if section.draft_output
                    else []
                ),
                "statement_fact_ids": (
                    [s.fact_ids for s in section.draft_output.statements]
                    if section.draft_output
                    else []
                ),
            }
        )

    gate = response.voice_gate or {}
    checks = list(gate.get("checks") or [])
    review = [item.model_dump() for item in response.review.items]
    entailment_failures = [r for r in review if r["kind"] == "entailment_failure"]
    statement_count = sum(len(s["statements"]) for s in sections)
    return {
        "package": PACKAGE,
        "writer_module": WRITER_MODULE,
        "model": response.model,
        "policy_hash": package.policy_hash,
        "prompt_hash": response.prompt_hash,
        "structure_spec_id": package.structure_spec_id,
        "structure_spec_hash": package.structure_spec_hash,
        "voice_store_sha": response.voice_store_sha,
        "trace_alignment_status": TRACE_ALIGNMENT_STATUS,
        "skip_entailment": skip_entailment,
        "section_populated": response.section_populated,
        "input_schema_gaps": list(package.input_schema_gaps),
        "rendered_prose": response.rendered_prose,
        "prose": response.rendered_prose,
        "block_labels": " | ".join(b["block_label"] for b in blocks),
        "blocks": blocks,
        "sections": sections,
        "reuse_records": [r.model_dump() for r in package.reuse_records],
        "unanchored_quotes": unanchored,
        "voice_gate": gate or None,
        "voice_gate_summary": {
            "pass": sum(1 for c in checks if c.get("result") == "pass"),
            "fail": sum(1 for c in checks if c.get("result") == "fail"),
            "not_applicable": sum(
                1 for c in checks if c.get("result") == "not_applicable"
            ),
        },
        "voice_gate_failures": [c for c in checks if c.get("result") == "fail"],
        "review": review,
        "entailment": {
            "status": "skipped" if skip_entailment else "run",
            "statements": statement_count,
            "failures": entailment_failures,
        },
        "tokens_used": response.tokens_used,
        "tokens_by_stage": dict(response.tokens_by_stage),
        "cost_usd": response.cost_usd,
        "latency_ms": response.latency_ms,
        "trace_id": response.trace_id,
        "langfuse_url": response.langfuse_url,
    }
