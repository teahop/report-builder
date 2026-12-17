#!/usr/bin/env python3
"""Real-case History eval: intake'd case → extract on Bastion → ledger →
production History draft → optional judges → grading workbook.

Runs on the clinician's machine only (production profile + Bastion; the
restricted-data gate refuses anything else). Every model call is traced under
the case id as the Langfuse session, so ``case_purge.py <case_id>`` removes them.

Reuses the eval runners' production path (``evals/history/production_draft.py``:
the ``POST /draft/history`` sequence — data gate, retries, voice gates,
``align_prose_to_facts``, entailment unless skipped) with ``data_class="restricted"``.
Unlike the fixture ladder, one source that fails extraction does not stop the
case; it is recorded and the run says so.

Outputs, in ``$CASE_STORE_DIR/<case_id>/run-<stamp>/`` (never in the repo):
  ledger.json           merged ledger (reuse with --ledger-from)
  extract_failures.json sources that failed extraction (if any)
  draft_records.jsonl   one production draft record per --runs
  judges.jsonl          one row per (block × criterion) when --criteria is given
  manifest.json         provenance: backend, API version, models, temperatures, shas
  grading.xlsx          blocks + judge verdicts + empty TJ/Molly grade columns
Then ``export_summary.py <case_id>`` writes the text-free ``summary.json``.

Judge criteria are not part of this package. ``--criteria FILE`` takes JSON:
  {"criteria": [{"id": "register.summarative", "description": "...",
                 "system": "<judge prompt>",
                 "user_template": "{section_label} — {block_label}\\n\\n{text}"}]}
``user_template`` is optional (default: the block text). Placeholders:
{text}, {block_label}, {section_label}, {section_key}, {kind}.

Usage:
  python evals/history/run_real_case_eval.py <case_id> [--runs 1]
      [--criteria judges.json] [--skip-entailment] [--ledger-from run-...]
"""

from __future__ import annotations

import argparse
import datetime as dt
import getpass
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import intake  # noqa: E402  (loads the profile's env file)
from case_store import case_dir  # noqa: E402
from conflicts import detect_disagreements_from_ledger  # noqa: E402
from evals.history.production_draft import (  # noqa: E402
    BASTION_DRAFT_MODEL,
    OPENAI_DRAFT_MODEL,
    WRITER_MODULE,
    build_request,
    draft_production,
    response_record,
)
from evals.history.real_case_outputs import (  # noqa: E402
    block_ref,
    block_text,
    case_ref_for,
    write_grading_workbook,
)
from evals.judge.judge_client import (  # noqa: E402
    DEFAULT_JUDGE_TEMPERATURE,
    JudgeError,
    api_version_for,
    judge,
    sha256_text,
)
from evals.panel_checks import score_history_record  # noqa: E402
from extract import EXTRACT_SYSTEM_PROMPT, build_ledger  # noqa: E402
from history_langfuse import flush_langfuse  # noqa: E402
from intake_read import read_document  # noqa: E402
from profile import active_backend, active_model_label  # noqa: E402
from provider import DEFAULT_MODEL, DRAFT_TEMPERATURE, EXTRACT_TEMPERATURE, ModelProvider  # noqa: E402
from schemas import Child, Ledger  # noqa: E402
from trace_labels import ENV_EVAL, label_run  # noqa: E402

PACKAGE = "history_real_case_eval"
STRUCTURE_SPEC_ID = "provisional_tj_v1"
BUILD_INFO = _ROOT / "BUILD_INFO.json"


def build_info() -> dict[str, Any]:
    """Tag + commit of the code that ran: BUILD_INFO.json in a package, else git."""

    if BUILD_INFO.is_file():
        data = json.loads(BUILD_INFO.read_text(encoding="utf-8"))
        return {"tag": data.get("tag"), "commit": data.get("commit")}
    try:
        commit = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=_ROOT, capture_output=True, text=True, check=True
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        commit = None
    return {"tag": None, "commit": commit}


def load_criteria(path: Path | None) -> list[dict[str, Any]]:
    if path is None:
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    rows = data.get("criteria") if isinstance(data, dict) else data
    if not isinstance(rows, list) or not rows:
        raise ValueError(f"{path}: expected {{'criteria': [...]}} with at least one criterion")
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict) or not row.get("id") or not row.get("system"):
            raise ValueError(f"{path}: every criterion needs 'id' and 'system'")
        if row["id"] in seen:
            raise ValueError(f"{path}: duplicate criterion id {row['id']!r}")
        seen.add(row["id"])
    return rows


class _SafeFormat(dict):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def judge_user_prompt(criterion: dict[str, Any], block: dict[str, Any]) -> str:
    text = block_text(block)
    template = criterion.get("user_template")
    if not template:
        return text
    return template.format_map(
        _SafeFormat(
            text=text,
            block_label=block.get("block_label") or "",
            section_label=block.get("section_label") or "",
            section_key=block.get("section_key") or "",
            kind=block.get("kind") or "",
        )
    )


def _traced(name: str, case_id: str, stage: str, fn: Any, *args: Any, **kwargs: Any) -> Any:
    from langfuse import observe

    @observe(name=name)
    def _run() -> Any:
        with label_run(
            session_id=case_id,
            tags=["eval", "history", "real_case", stage],
            environment=ENV_EVAL,
            metadata={"package": PACKAGE, "case_id": case_id, "stage": stage},
        ):
            return fn(*args, **kwargs)

    return _run()


def extract_case(
    provider: Any, *, case_id: str, child: Child, sources: list[Any], model: str, echo: Any = print
) -> tuple[Ledger | None, list[dict[str, Any]]]:
    """Sequential extract-and-merge; a failed source is recorded, not fatal."""

    ledger: Ledger | None = None
    failures: list[dict[str, Any]] = []
    for source in sources:
        echo(f"  extract {source.id} ({source.doc_class}) …")
        try:
            ledger, *_rest = _traced(
                "eval.history.real_case.extract_source",
                case_id,
                "extract",
                build_ledger,
                provider,
                child=child,
                sources=[source],
                model=model,
                prior_ledger=ledger,
            )
        except Exception as exc:  # noqa: BLE001 — record and go on
            failures.append({"source_id": source.id, "error": type(exc).__name__})
            echo(f"    FAILED {type(exc).__name__}: {str(exc)[:300]} — continuing")
    return ledger, failures


def run_case(
    case_id: str,
    *,
    child_name: str,
    provider: Any | None = None,
    runs: int = 1,
    criteria: list[dict[str, Any]] | None = None,
    skip_entailment: bool = False,
    ledger_from: str | None = None,
    echo: Any = print,
) -> Path:
    """Run the whole eval for one case; return the run folder."""

    backend = intake.require_restricted_runtime()
    case, sources = intake.load_case_sources(case_id)
    criteria = criteria or []
    provider = provider if provider is not None else ModelProvider(backend=active_backend())
    child = Child(
        name=child_name,
        dob=case["child"]["dob"],
        evaluation_date=case["child"]["evaluation_date"],
    )
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_dir = case_dir(case_id) / f"run-{stamp}"
    run_dir.mkdir(parents=True, exist_ok=False)
    extract_model = active_model_label(DEFAULT_MODEL)
    draft_model = BASTION_DRAFT_MODEL if backend == "bastion" else OPENAI_DRAFT_MODEL
    echo(f"case {case_id}: {len(sources)} source(s), backend={backend}, run={run_dir.name}")

    failures: list[dict[str, Any]] = []
    try:
        if ledger_from:
            prior = case_dir(case_id) / ledger_from / "ledger.json"
            ledger = Ledger.model_validate(json.loads(prior.read_text(encoding="utf-8"))["ledger"])
            ledger = ledger.model_copy(update={"child": child})
            echo(f"  reusing ledger from {ledger_from} ({len(ledger.facts)} facts)")
        else:
            ledger, failures = extract_case(
                provider, case_id=case_id, child=child, sources=sources, model=extract_model, echo=echo
            )
    finally:
        flush_langfuse()
    if failures:
        (run_dir / "extract_failures.json").write_text(json.dumps(failures, indent=2) + "\n", encoding="utf-8")
    if ledger is None:
        raise RuntimeError("No source extracted; nothing to draft. See extract_failures.json.")
    (run_dir / "ledger.json").write_text(
        json.dumps(
            {"case_id": case_id, "model": extract_model, "ledger_from": ledger_from,
             "ledger": ledger.model_dump(mode="json")},
            ensure_ascii=False, indent=2,
        ) + "\n",
        encoding="utf-8",
    )
    echo(f"  ledger: {len(ledger.facts)} facts")

    conflicts, variance, *_ = detect_disagreements_from_ledger(ledger)
    records: list[dict[str, Any]] = []
    judge_rows: list[dict[str, Any]] = []
    for run_index in range(runs):
        body = build_request(
            ledger,
            conflicts=conflicts,
            variance=variance,
            model=draft_model,
            structure_spec_id=STRUCTURE_SPEC_ID,
            skip_entailment=skip_entailment,
            case_id=case_id,
            data_class="restricted",
        )
        echo(f"  draft run {run_index + 1}/{runs} …")
        start = time.perf_counter()
        try:
            response = _traced(
                "eval.history.real_case.draft_history", case_id, "draft", draft_production, provider, body
            )
            record = {
                "run_index": run_index,
                "status": "ok",
                **response_record(response, skip_entailment=skip_entailment),
            }
            record["panel_checks"] = [
                {"name": c.name, "passed": bool(c.passed)} for c in score_history_record(record)
            ]
        except Exception as exc:  # noqa: BLE001
            record = {"run_index": run_index, "status": "draft_failed", "error": type(exc).__name__, "blocks": []}
            # Message on this terminal only; the record keeps the type alone.
            echo(f"    DRAFT FAILED {type(exc).__name__}: {str(exc)[:300]}")
        finally:
            flush_langfuse()
        record["wall_ms"] = int((time.perf_counter() - start) * 1000)
        records.append(record)

        for b_index, block in enumerate(record.get("blocks") or []):
            if not block_text(block).strip():
                continue
            for criterion in criteria:
                judge_rows.append(
                    _judge_block(provider, case_id, criterion, block, block_ref(run_index, b_index))
                )
        flush_langfuse()

    with (run_dir / "draft_records.jsonl").open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    if criteria:
        with (run_dir / "judges.jsonl").open("w", encoding="utf-8") as handle:
            for row in judge_rows:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")

    golden = intake.golden_path(case)
    golden_text = read_document(golden).text if golden else None
    ok = [r for r in records if r.get("status") == "ok"]
    manifest = {
        "package": PACKAGE,
        "case_id": case_id,
        "run_ref": run_dir.name,
        "build": build_info(),
        "backend": backend,
        "api_version": api_version_for(backend),
        "models": {
            "extract": extract_model,
            "draft": draft_model,
            "entailment": draft_model,
            "judge": sorted({r["model"] for r in judge_rows if r.get("model")}),
        },
        "temperatures": {
            "extract": EXTRACT_TEMPERATURE,
            "draft": DRAFT_TEMPERATURE,
            "judge": DEFAULT_JUDGE_TEMPERATURE if criteria else None,
        },
        "shas": {
            "extract_prompt": sha256_text(EXTRACT_SYSTEM_PROMPT),
            "draft_prompt": sorted({r.get("prompt_hash") for r in ok if r.get("prompt_hash")}),
            "policy": sorted({r.get("policy_hash") for r in ok if r.get("policy_hash")}),
            "voice_store": sorted({r.get("voice_store_sha") for r in ok if r.get("voice_store_sha")}),
            "structure_spec": sorted({r.get("structure_spec_hash") for r in ok if r.get("structure_spec_hash")}),
            "judge_system": {c["id"]: sha256_text(c["system"]) for c in criteria},
        },
        "writer_module": WRITER_MODULE,
        "structure_spec_id": STRUCTURE_SPEC_ID,
        "skip_entailment": skip_entailment,
        "ledger_from": ledger_from,
        "golden_present": golden is not None,
        "counts": {
            "sources_used": len(sources),
            "sources_failed": len(failures),
            "facts": len(ledger.facts),
            "runs": runs,
            "runs_ok": len(ok),
            "judge_rows": len(judge_rows),
        },
    }
    (run_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    write_grading_workbook(
        run_dir / "grading.xlsx",
        case_ref=case_ref_for(case_id),
        records=records,
        judge_rows=judge_rows,
        criteria=criteria,
        golden_text=golden_text,
    )
    echo(f"  done: {run_dir}")
    echo(f"  grading workbook: {run_dir / 'grading.xlsx'}")
    return run_dir


def _judge_block(
    provider: Any, case_id: str, criterion: dict[str, Any], block: dict[str, Any], ref: str
) -> dict[str, Any]:
    user = judge_user_prompt(criterion, block)
    base = {"block_ref": ref, "criterion_id": criterion["id"]}
    try:
        result = judge(
            provider,
            system=criterion["system"],
            user=user,
            criterion_id=criterion["id"],
            judged_text=block_text(block),
            temperature=criterion.get("temperature", DEFAULT_JUDGE_TEMPERATURE),
            case_id=case_id,
        )
        return {**base, **result.record()}
    except JudgeError as exc:
        return {**base, **{k: v for k, v in exc.record.items() if k != "error"},
                "verdict": None, "error_kind": "parse_failed"}
    except Exception as exc:  # noqa: BLE001 — one bad call never stops the grid
        return {**base, "verdict": None, "error_kind": type(exc).__name__}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Real-case History eval (production + Bastion only).")
    parser.add_argument("case_id")
    parser.add_argument("--child-name", default=None, help="Asked for if omitted; not written to case.json.")
    parser.add_argument("--runs", type=int, default=1, help="Draft runs on the same ledger (default 1).")
    parser.add_argument("--criteria", type=Path, default=None, help="Judge criteria JSON (optional).")
    parser.add_argument("--skip-entailment", action="store_true")
    parser.add_argument("--ledger-from", default=None, help="Reuse ledger.json from an earlier run-… folder.")
    args = parser.parse_args(argv)
    if args.runs < 1:
        parser.error("--runs must be at least 1")
    try:
        criteria = load_criteria(args.criteria)
        intake.require_restricted_runtime()
        name = args.child_name or getpass.getpass("Child's full name (not shown, not saved to case.json): ")
        if not name.strip():
            print("A name is required for drafting.", file=sys.stderr)
            return 2
        run_case(
            args.case_id,
            child_name=name.strip(),
            runs=args.runs,
            criteria=criteria,
            skip_entailment=args.skip_entailment,
            ledger_from=args.ledger_from,
        )
    except intake.IntakeRefused as exc:
        print(str(exc), file=sys.stderr)
        return 3
    except (intake.IntakeError, ValueError, RuntimeError, FileNotFoundError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
