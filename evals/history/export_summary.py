#!/usr/bin/env python3
"""Write the text-free summary of a real-case eval run (after grading).

Reads a run folder in ``$CASE_STORE_DIR/<case_id>/`` — manifest, draft records,
judge rows and the (graded) ``grading.xlsx`` — and writes ``summary.json``:
check names, pass/fail counts, judge TPR/TNR against TJ and against Molly,
model labels and prompt shas, and an opaque case number. No prose, no quotes,
no rationales, no notes, no names (``real_case_outputs.assert_text_free``).

Usage:
  python evals/history/export_summary.py <case_id> [--run run-…] [--out FILE]
Default run: the newest. Default out: <run folder>/summary.json.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import intake  # noqa: E402
from case_store import case_dir  # noqa: E402
from evals.history.real_case_outputs import build_summary, read_grades, write_summary  # noqa: E402


def _jsonl(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def export(case_id: str, *, run: str | None = None, out: Path | None = None) -> Path:
    intake.require_restricted_runtime()
    root = case_dir(case_id)
    runs = sorted(p for p in root.glob("run-*") if (p / "manifest.json").is_file())
    if not runs:
        raise intake.IntakeError(f"No completed runs for {case_id}.")
    run_dir = root / run if run else runs[-1]
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    workbook = run_dir / "grading.xlsx"
    summary = build_summary(
        case_id=case_id,
        manifest=manifest,
        records=_jsonl(run_dir / "draft_records.jsonl"),
        judge_rows=_jsonl(run_dir / "judges.jsonl"),
        grades=read_grades(workbook) if workbook.is_file() else None,
    )
    return write_summary(out or run_dir / "summary.json", summary)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Text-free summary of a graded real-case run.")
    parser.add_argument("case_id")
    parser.add_argument("--run", default=None)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args(argv)
    try:
        path = export(args.case_id, run=args.run, out=args.out)
    except intake.IntakeRefused as exc:
        print(str(exc), file=sys.stderr)
        return 3
    except (intake.IntakeError, ValueError, FileNotFoundError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(f"summary: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
