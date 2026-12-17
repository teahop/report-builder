"""20-run History drafting sweep on a frozen ledger. Writes JSONL + coding xlsx.

Drafts through the production path (`history_draft.py`, the code behind
`POST /draft/history`: voice gates, `align_prose_to_facts`, entailment unless
`--skip-entailment`) — not the diagnostic `history_writer.py` (DECISIONS
2026-08-21). The 2026-08-14 sweep (`sweep-20260814-181838-3a53a2`) stays as the
diagnostic-writer baseline.

Does not re-extract. Does not retune. Parent acceptance is interim (2026-08-19).
Workbook columns A–K (Drafts) and A–J (Blocks) match
evals/templates/Open-coding workbook — TEMPLATE.xlsx so `evals/backfill_scores.py`
still reads them; production evidence is appended in later columns.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

_WEEK1 = Path(__file__).resolve().parents[2]
if str(_WEEK1) not in sys.path:
    sys.path.insert(0, str(_WEEK1))

from dotenv import load_dotenv

load_dotenv(_WEEK1 / ".env")

from conflicts import detect_disagreements_from_ledger
from evals.panel_checks import aggregate_check_results
from evals.history.production_draft import (
    PACKAGE,
    PROVIDERS,
    build_request,
    draft_production,
    resolve_provider,
    response_record,
)
from fastapi import HTTPException
from history_draft import history_policy_hash
from history_langfuse import flush_langfuse
from history_schemas import HistoryDraftRequest
from history_structure import structure_spec_hash
from langfuse import observe
from openpyxl import load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.styles.numbers import FORMAT_PERCENTAGE_00
from provider import DRAFT_TEMPERATURE
from schemas import Ledger
from trace_labels import ENV_EVAL, current_trace_ids, git_sha, label_run

_LEDGER = (
    _WEEK1
    / "evals"
    / "history"
    / "diagnostic_ladder"
    / "run-20260814T180644Z"
    / "ledger.json"
)
_TEMPLATE = _WEEK1 / "evals" / "templates" / "Open-coding workbook — TEMPLATE.xlsx"
_TRACES = _WEEK1 / "evals" / "traces"
_CODING = _WEEK1 / "evals" / "coding"
_N_RUNS = 20
_FIXTURE_ID = "fixture_001"
_STRUCTURE_SPEC_ID = "provisional_tj_v1"
_INPUT_FILL = PatternFill("solid", fgColor="FFF2CC")
_BAND_FILL = PatternFill("solid", fgColor="F7F7F7")
_HEADER_FONT = Font(name="Arial", size=10, bold=True, color="1F3864")
_BODY_FONT = Font(name="Arial", size=10)


def _sha_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _load_ledger(path: Path = _LEDGER) -> Ledger:
    raw = json.loads(path.read_text(encoding="utf-8"))
    return Ledger.model_validate(raw["ledger"] if "ledger" in raw else raw)


def _rel(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(_WEEK1))
    except ValueError:
        return str(path)


def _completed_indexes(path: Path) -> set[int]:
    if not path.is_file():
        return set()
    done: set[int] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if row.get("status") == "ok":
            done.add(int(row["run_index"]))
    return done


@observe(name="eval.history.writer_sweep.draft")
def _draft_one(
    provider: Any,
    *,
    provider_name: str,
    body: HistoryDraftRequest,
    eval_run_id: str,
    run_index: int,
    ledger_path: Path,
    ledger_sha: str,
) -> dict[str, Any]:
    """Label the trace, then draft. Labeling wraps the whole span, not part of it."""

    with label_run(
        session_id=eval_run_id,
        tags=["eval", "history", "production_draft", provider_name, _FIXTURE_ID],
        environment=ENV_EVAL,
        metadata={
            "package": PACKAGE,
            "fixture_id": _FIXTURE_ID,
            "run_index": run_index,
            "model": body.model,
            "provider": provider_name,
            "temperature": DRAFT_TEMPERATURE,
            "policy_hash": history_policy_hash(),
            "structure_spec_id": _STRUCTURE_SPEC_ID,
            "structure_spec_hash": structure_spec_hash(_STRUCTURE_SPEC_ID),
            "ledger_sha": ledger_sha,
            "skip_entailment": body.skip_entailment,
            "data_class": "synthetic",
        },
    ):
        return _draft_once(
            provider,
            provider_name=provider_name,
            body=body,
            eval_run_id=eval_run_id,
            run_index=run_index,
            ledger_path=ledger_path,
            ledger_sha=ledger_sha,
        )


def _draft_once(
    provider: Any,
    *,
    provider_name: str,
    body: HistoryDraftRequest,
    eval_run_id: str,
    run_index: int,
    ledger_path: Path,
    ledger_sha: str,
) -> dict[str, Any]:
    identity = {
        "eval_run_id": eval_run_id,
        "fixture_id": _FIXTURE_ID,
        "run_index": run_index,
        "provider": provider_name,
        "temperature": DRAFT_TEMPERATURE,
        "ledger_path": _rel(ledger_path),
        "ledger_sha": ledger_sha,
        "git_sha": git_sha(),
    }
    start = time.perf_counter()
    try:
        response = draft_production(
            provider,
            body,
            failure_prefix="History sweep draft failed validation after retry",
        )
    except HTTPException as exc:
        # The endpoint would return this 502 to Molly; it is a run outcome, not
        # a reason to abort the distribution.
        trace_id, langfuse_url = current_trace_ids()
        return {
            **identity,
            "trace_id": trace_id or uuid4().hex,
            "langfuse_url": langfuse_url,
            "status": "validation_failed",
            "package": PACKAGE,
            "model": body.model,
            "skip_entailment": body.skip_entailment,
            "error": str(exc.detail),
            "latency_ms": int((time.perf_counter() - start) * 1000),
            "blocks": [],
            "sections": [],
        }
    record = response_record(response, skip_entailment=body.skip_entailment)
    trace_id, langfuse_url = current_trace_ids()
    record["trace_id"] = record.get("trace_id") or trace_id or uuid4().hex
    record["langfuse_url"] = record.get("langfuse_url") or langfuse_url
    return {**identity, "status": "ok", **record}


def _style_input_cell(cell: Any, *, wrap: bool = True) -> None:
    cell.font = _BODY_FONT
    cell.fill = _INPUT_FILL
    cell.alignment = Alignment(wrap_text=wrap, vertical="top")


def _style_body_cell(cell: Any, *, band: bool, wrap: bool = True) -> None:
    cell.font = _BODY_FONT
    if band:
        cell.fill = _BAND_FILL
    cell.alignment = Alignment(wrap_text=wrap, vertical="top")


# Production evidence appended after the template's coding columns, so
# backfill_scores' fixed column letters (Drafts I/J/K, Blocks H/I/J) still hold.
_DRAFTS_EXTRA_HEADERS = {
    "L": "status",
    "M": "voice gate (fail / pass / n.a.)",
    "N": "voice gate failures",
    "O": "entailment (status · failures / statements)",
}
_BLOCKS_EXTRA_HEADERS = {
    "K": "statements (quote → fact_ids)",
    "L": "section voice gate failures",
}


def _format_gate_failures(checks: list[dict[str, Any]]) -> str:
    return "\n".join(
        f"{c.get('section_key') or '-'} / {c.get('id')}: {c.get('summary')}"
        + (f" span={c.get('span')!r}" if c.get("span") else "")
        for c in checks
    )


def _format_statements(statements: list[dict[str, Any]]) -> str:
    return "\n".join(
        f"\u201c{s.get('quote')}\u201d \u2192 {', '.join(s.get('fact_ids') or [])}"
        for s in statements
    )


def _draft_prose(record: dict[str, Any]) -> str:
    if record.get("status") != "ok":
        return f"[{record.get('status')}] {record.get('error') or ''}".strip()
    return record.get("prose") or ""


def _write_extra_headers(sheet: Any, headers: dict[str, str]) -> None:
    for col, title in headers.items():
        cell = sheet[f"{col}1"]
        cell.value = title
        sheet.column_dimensions[col].width = 48


def export_workbook(rows: list[dict[str, Any]], dest: Path) -> None:
    if not _TEMPLATE.is_file():
        raise FileNotFoundError(f"missing coding template: {_TEMPLATE}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(_TEMPLATE, dest)
    wb = load_workbook(dest)

    drafts = wb["Drafts"]
    for row in drafts.iter_rows(min_row=2, max_row=max(drafts.max_row, 23)):
        for cell in row:
            cell.value = None
            cell.hyperlink = None

    for i, record in enumerate(rows, start=1):
        r = i + 1
        band = i % 2 == 0
        drafts.row_dimensions[r].height = 210
        values = {
            "A": i,
            "B": record["trace_id"],
            "C": record.get("langfuse_url") or "",
            "D": record["fixture_id"],
            "E": record["run_index"],
            "F": record.get("block_labels") or "",
            "G": _draft_prose(record),
            "H": len(record.get("unanchored_quotes") or []),
            "I": None,
            "J": None,
            "K": None,
        }
        gate = record.get("voice_gate_summary") or {}
        entail = record.get("entailment") or {}
        values.update(
            {
                "L": record.get("status") or "",
                "M": (
                    f"{gate.get('fail', 0)} / {gate.get('pass', 0)} / "
                    f"{gate.get('not_applicable', 0)}"
                    if gate
                    else ""
                ),
                "N": _format_gate_failures(record.get("voice_gate_failures") or []),
                "O": (
                    f"{entail.get('status')} \u00b7 "
                    f"{len(entail.get('failures') or [])} / {entail.get('statements', 0)}"
                    if entail
                    else ""
                ),
            }
        )
        for col, value in values.items():
            cell = drafts[f"{col}{r}"]
            cell.value = value
            if col in {"I", "J", "K"}:
                _style_input_cell(cell)
            else:
                _style_body_cell(cell, band=band, wrap=col in {"F", "G", "N"})
        drafts[f"A{r}"].font = _BODY_FONT
        url = record.get("langfuse_url")
        if url:
            drafts[f"C{r}"].hyperlink = url
            drafts[f"C{r}"].font = Font(name="Arial", size=10, color="0563C1", underline="single")

    _write_extra_headers(drafts, _DRAFTS_EXTRA_HEADERS)
    for cell in drafts[1]:
        cell.font = _HEADER_FONT
        cell.alignment = Alignment(wrap_text=True, vertical="center")

    blocks = wb["Blocks"]
    for row in blocks.iter_rows(min_row=2, max_row=max(blocks.max_row, 10)):
        for cell in row:
            cell.value = None

    n = 0
    for record in rows:
        failures_by_section: dict[str, list[dict[str, Any]]] = {}
        for check in record.get("voice_gate_failures") or []:
            failures_by_section.setdefault(check.get("section_key") or "", []).append(
                check
            )
        for block in record.get("blocks") or []:
            n += 1
            r = n + 1
            band = n % 2 == 0
            blocks.row_dimensions[r].height = 56
            fact_ids = block.get("fact_ids") or []
            values = {
                "A": n,
                "B": record["trace_id"],
                "C": record["fixture_id"],
                "D": record["run_index"],
                "E": block.get("block_label") or "",
                "F": block.get("prose") or "",
                "G": ", ".join(fact_ids),
                "H": None,
                "I": None,
                "J": None,
                "K": _format_statements(block.get("statements") or []),
                "L": _format_gate_failures(
                    failures_by_section.get(block.get("section_key") or "", [])
                ),
            }
            for col, value in values.items():
                cell = blocks[f"{col}{r}"]
                cell.value = value
                if col in {"H", "I", "J"}:
                    _style_input_cell(cell)
                else:
                    _style_body_cell(
                        cell, band=band, wrap=col in {"E", "F", "K", "L"}
                    )
    _write_extra_headers(blocks, _BLOCKS_EXTRA_HEADERS)
    for cell in blocks[1]:
        cell.font = _HEADER_FONT
        cell.alignment = Alignment(wrap_text=True, vertical="center")

    tally = wb["Tally"]
    tally["C8"].number_format = FORMAT_PERCENTAGE_00
    for coord in ("C11", "C12", "C13", "C14", "C15"):
        tally[coord].number_format = FORMAT_PERCENTAGE_00

    wb.save(dest)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--provider",
        choices=PROVIDERS,
        default="bastion",
        help="Drafting (and entailment) backend. Default: bastion.",
    )
    parser.add_argument(
        "--ledger",
        type=Path,
        default=_LEDGER,
        help=(
            "Frozen fixture_001 ledger to draft from (a run_full_ladder "
            f"run-*/ledger.json). Default: {_LEDGER.relative_to(_WEEK1)}"
        ),
    )
    parser.add_argument(
        "--skip-entailment",
        action="store_true",
        help="Skip per-statement entailment (production runs it). Cuts cost.",
    )
    args = parser.parse_args(argv)

    ledger_path: Path = args.ledger
    if not ledger_path.is_file():
        print(f"Missing ledger: {ledger_path}", file=sys.stderr)
        return 2
    if not _TEMPLATE.is_file():
        print(f"Missing coding template: {_TEMPLATE}", file=sys.stderr)
        return 2

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    eval_run_id = f"sweep-{stamp}-{uuid4().hex[:6]}"
    _TRACES.mkdir(parents=True, exist_ok=True)
    _CODING.mkdir(parents=True, exist_ok=True)
    jsonl_path = _TRACES / f"{eval_run_id}.jsonl"
    xlsx_path = _CODING / f"{eval_run_id}.xlsx"

    ledger = _load_ledger(ledger_path)
    ledger_sha = _sha_file(ledger_path)
    conflicts, variance, *_ = detect_disagreements_from_ledger(ledger)
    provider, model = resolve_provider(args.provider)
    body = build_request(
        ledger,
        conflicts=conflicts,
        variance=variance,
        model=model,
        structure_spec_id=_STRUCTURE_SPEC_ID,
        skip_entailment=args.skip_entailment,
        case_id=eval_run_id,
    )

    print(
        f"20-run History sweep — production path (history_draft.py)  "
        f"provider={args.provider} model={model} n={_N_RUNS} fixture={_FIXTURE_ID} "
        f"entailment={'skipped' if args.skip_entailment else 'run'}"
    )
    print(f"eval_run_id={eval_run_id}")
    print(f"ledger={_rel(ledger_path)} sha={ledger_sha[:12]}")
    print("Does not re-extract. Parent interim-accepted. Coding columns empty.")
    print()

    done = _completed_indexes(jsonl_path)
    records: list[dict[str, Any]] = []
    if jsonl_path.is_file():
        for line in jsonl_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                row = json.loads(line)
                if row.get("status") == "ok":
                    records.append(row)

    try:
        with jsonl_path.open("a", encoding="utf-8") as fh:
            for run_index in range(1, _N_RUNS + 1):
                if run_index in done:
                    print(f"  skip run {run_index} (already in jsonl)", flush=True)
                    continue
                print(f"  draft run {run_index}/{_N_RUNS} …", flush=True)
                record = _draft_one(
                    provider,
                    provider_name=args.provider,
                    body=body,
                    eval_run_id=eval_run_id,
                    run_index=run_index,
                    ledger_path=ledger_path,
                    ledger_sha=ledger_sha,
                )
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
                fh.flush()
                records.append(record)
                if record["status"] == "ok":
                    gate = record.get("voice_gate_summary") or {}
                    print(
                        f"    tokens={record['tokens_used']} latency_ms={record['latency_ms']} "
                        f"voice_fail={gate.get('fail', 0)} "
                        f"trace={record['trace_id'][:12]}",
                        flush=True,
                    )
                else:
                    print(f"    {record['status']}: {record.get('error')}", flush=True)
    finally:
        flush_langfuse()

    records.sort(key=lambda r: int(r["run_index"]))
    export_workbook(records, xlsx_path)
    ok = [r for r in records if r.get("status") == "ok"]
    print()
    print(f"jsonl={jsonl_path}")
    print(f"coding workbook={xlsx_path}")
    print(f"rows={len(records)} ok={len(ok)} failed={len(records) - len(ok)}")
    if ok:
        print("Deterministic checks (production path):")
        for check in aggregate_check_results(ok):
            print(f"  {check.name}: {check.detail}")
    print("HARD STOP — open-coding workbook is the review file; input columns empty.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
