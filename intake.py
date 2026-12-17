#!/usr/bin/env python3
"""Real-case intake, CLI-first: a folder of case files → confirmed per-source records.

Restricted data only, so every command that touches case files runs the
restricted-data gate first and refuses unless ``APP_PROFILE=production`` with
the Bastion backend (``data_gate`` / ``profile``; never reimplemented here).

Flow (SPEC-real-case-intake §1, without the web UI):

  new      read every .pdf/.docx/.txt in a folder locally, give each an opaque
           id (src_001…; filenames can be PHI), classify it on Bastion like
           /ingest does, and write ``case.json`` to ``$CASE_STORE_DIR/<case_id>/``.
           Nothing is confirmed yet.
  show     print the confirm table.
  set      correct one row (type, date, label, class, skip); that row is confirmed.
  golden   store the clinician's completed final report for this case in
           ``<case>/golden/`` — the eval's reference, never a source. A golden
           file is refused as a source in both directions (by content hash).
  confirm  confirm rows. ``--all`` refuses rows whose date was not found or that
           need attention — a wrong date is a provenance failure.

``case.json`` holds the file table (opaque id, original path, hash, classification,
flags, confirmation) and the child's DOB and evaluation date. It holds no source
text and no child name: ``load_case_sources`` re-reads text from the original
files and checks each hash, so an edited original is caught, not silently used.

Usage:
  python intake.py new ~/Desktop/CaseA --dob 2012-01-01 --eval-date 2026-11-01 --label "case A"
  python intake.py show <case_id>
  python intake.py set <case_id> src_004 --type parent --date 2025-03-01
  python intake.py confirm <case_id> --all
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import sys
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

_DIR = Path(__file__).resolve().parent
if str(_DIR) not in sys.path:
    sys.path.insert(0, str(_DIR))

from profile import env_file_for_profile  # noqa: E402

load_dotenv(_DIR / env_file_for_profile(os.getenv("APP_PROFILE")))

from case_store import (  # noqa: E402
    CaseStoreError,
    case_dir,
    new_case_id,
    read_case,
    write_case,
)
from intake_read import (  # noqa: E402
    SUPPORTED_SUFFIXES,
    WARNINGS,
    read_document,
    sha256_file,
)
from schemas import Source  # noqa: E402

INTAKE_SCHEMA_VERSION = 1
GOLDEN_DIR = "golden"
CLASSIFY_CHAR_LIMIT = 30_000
SOURCE_TYPES = ("assessment", "school", "parent", "teacher", "observation", "prior_eval", "other")
DOC_CLASSES = ("narrative", "score_report")


class IntakeRefused(RuntimeError):
    """The runtime is not allowed to handle restricted data."""


class IntakeError(RuntimeError):
    """A case cannot proceed as asked (unconfirmed rows, changed originals…)."""


# --- gate -------------------------------------------------------------------


def require_restricted_runtime() -> str:
    """Select the profile's backend, then run the shared restricted-data gate.

    Returns the active backend. Raises IntakeRefused with the gate's own reason.
    """

    from fastapi import HTTPException

    from data_gate import assert_data_permitted
    from profile import backend_for_profile, set_active_backend

    backend = set_active_backend(backend_for_profile())
    try:
        assert_data_permitted(data_class="restricted")
    except HTTPException as exc:
        raise IntakeRefused(str(exc.detail)) from None
    return backend


def _default_provider() -> Any:
    from provider import ModelProvider
    from profile import active_backend

    return ModelProvider(backend=active_backend())


# --- reading ----------------------------------------------------------------


def list_case_files(folder: Path) -> list[Path]:
    """Every regular file directly in the folder, sorted; hidden files ignored."""

    if not folder.is_dir():
        raise IntakeError(f"Not a folder: {folder}")
    return sorted(
        (p for p in folder.iterdir() if p.is_file() and not p.name.startswith((".", "~$"))),
        key=lambda p: p.name.lower(),
    )


def _date_not_found(source_date: str, today: str) -> bool:
    """The classifier falls back to today's date when a document states none."""

    return source_date == today


def classify_text(
    provider: Any,
    *,
    case_id: str,
    source_id: str,
    text: str,
    today: str,
) -> dict[str, Any]:
    from langfuse import observe

    from ingest import classify_document
    from profile import active_model_label
    from trace_labels import app_environment, label_run

    model_label = active_model_label("gpt-4o-mini")

    @observe(name="intake.classify")
    def _run() -> dict[str, Any]:
        with label_run(
            session_id=case_id,
            tags=["app", "intake", "ingest"],
            environment=app_environment(),
            metadata={"package": "intake", "case_id": case_id, "source_id": source_id},
        ):
            suggestion, tokens, _prompt, _completion = classify_document(
                provider,
                content=text[:CLASSIFY_CHAR_LIMIT],
                model="gpt-4o-mini",
                today=today,
            )
        return {
            "source_type": suggestion.source_type,
            "source_date": suggestion.source_date,
            "label": suggestion.label,
            "doc_class": suggestion.doc_class,
            "model": model_label,
            "tokens": tokens,
            "date_not_found": _date_not_found(suggestion.source_date, today),
        }

    return _run()


def create_case(
    folder: Path,
    *,
    dob: str,
    evaluation_date: str,
    label: str | None = None,
    classify: bool = True,
    provider: Any | None = None,
    today: str | None = None,
    case_id: str | None = None,
    golden: Path | None = None,
    echo: Any = print,
) -> dict[str, Any]:
    """Read and classify a folder of case files into a new case. Gate first.

    ``golden`` (the completed final report) is never read as a source, even
    when it sits in the same folder; it is copied to ``<case>/golden/``.
    """

    backend = require_restricted_runtime()
    _check_dates(dob, evaluation_date)
    golden_sha = None
    if golden is not None:
        if not golden.is_file():
            raise IntakeError(f"No such golden file: {golden}")
        golden_sha = sha256_file(golden)
    files = [p for p in list_case_files(folder) if golden_sha is None or sha256_file(p) != golden_sha]
    if not files:
        raise IntakeError(f"No files in {folder}")
    cid = case_id or new_case_id()
    if (case_dir(cid) / "case.json").exists():
        raise IntakeError(f"Case {cid} already exists.")
    today = today or dt.date.today().isoformat()
    model_provider = provider if provider is not None or not classify else _default_provider()

    rows: list[dict[str, Any]] = []
    seen_hashes: dict[str, str] = {}
    next_index = 1
    for path in files:
        digest = sha256_file(path)
        if digest in seen_hashes:
            echo(f"  skip duplicate: {path.name} (same content as {seen_hashes[digest]})")
            continue
        sid = f"src_{next_index:03d}"
        next_index += 1
        seen_hashes[digest] = sid
        result = read_document(path)
        row: dict[str, Any] = {
            "id": sid,
            "original_path": str(path.resolve()),
            "original_name": path.name,
            "sha256": digest,
            "kind": result.kind,
            "page_count": result.page_count,
            "char_count": result.char_count,
            "warnings": list(result.warnings),
            "needs_attention": result.needs_attention,
            "classification": None,
            "confirmed": False,
            "skip": False,
        }
        if result.needs_attention:
            row["state"] = "needs_attention"
        elif classify:
            try:
                row["classification"] = classify_text(
                    model_provider,
                    case_id=cid,
                    source_id=sid,
                    text=result.text,
                    today=today,
                )
                row["state"] = "ready"
            except Exception as exc:  # one failed file never stops the batch
                row["state"] = "failed"
                row["error"] = f"{type(exc).__name__}: classification failed"
        else:
            row["state"] = "unclassified"
        rows.append(row)
        echo(f"  {sid}  {row['state']:<15} {path.name}")

    case = {
        "schema_version": INTAKE_SCHEMA_VERSION,
        "case_id": cid,
        "label": label or "",
        "created": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "backend": backend,
        "source_folder": str(folder.resolve()),
        "child": {"dob": dob, "evaluation_date": evaluation_date},
        "files": rows,
    }
    write_case(case)
    if golden is not None:
        case = add_golden(cid, golden)
    return case


def add_golden(case_id: str, path: Path) -> dict[str, Any]:
    """Copy the completed final report into ``<case>/golden/``; record its hash."""

    import shutil

    require_restricted_runtime()
    case = read_case(case_id)
    if not path.is_file():
        raise IntakeError(f"No such file: {path}")
    digest = sha256_file(path)
    for row in case["files"]:
        if row["sha256"] == digest and not row.get("skip"):
            raise IntakeError(
                f"That file is in the case as {row['id']}. A final report is the "
                f"reference, not a source: skip it first (set {case_id} {row['id']} --skip)."
            )
    target_dir = case_dir(case_id) / GOLDEN_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    for old in target_dir.iterdir():
        old.unlink()
    target = target_dir / f"final_report{path.suffix.lower()}"
    shutil.copy2(path, target)
    case["golden"] = {
        "file": f"{GOLDEN_DIR}/{target.name}",
        "sha256": digest,
        "original_name": path.name,
        "added": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
    }
    write_case(case)
    return case


def golden_path(case: dict[str, Any]) -> Path | None:
    info = case.get("golden") or {}
    if not info.get("file"):
        return None
    path = case_dir(case["case_id"]) / info["file"]
    return path if path.is_file() else None


def _check_dates(dob: str, evaluation_date: str) -> None:
    try:
        born = dt.date.fromisoformat(dob)
        evaluated = dt.date.fromisoformat(evaluation_date)
    except ValueError as exc:
        raise IntakeError("DOB and evaluation date must be YYYY-MM-DD.") from exc
    if evaluated <= born:
        raise IntakeError("Evaluation date must be after the date of birth.")


# --- confirm ----------------------------------------------------------------


def _row(case: dict[str, Any], source_id: str) -> dict[str, Any]:
    for row in case["files"]:
        if row["id"] == source_id:
            return row
    raise IntakeError(f"No source {source_id} in case {case['case_id']}.")


def set_row(
    case_id: str,
    source_id: str,
    *,
    source_type: str | None = None,
    source_date: str | None = None,
    label: str | None = None,
    doc_class: str | None = None,
    skip: bool | None = None,
) -> dict[str, Any]:
    """Correct one row; the clinician's correction is a confirmation."""

    require_restricted_runtime()
    case = read_case(case_id)
    row = _row(case, source_id)
    if skip is not None:
        row["skip"] = skip
    cls = dict(row.get("classification") or {})
    if source_type is not None:
        if source_type not in SOURCE_TYPES:
            raise IntakeError(f"type must be one of {', '.join(SOURCE_TYPES)}")
        cls["source_type"] = source_type
    if source_date is not None:
        dt.date.fromisoformat(source_date)
        cls["source_date"] = source_date
        cls["date_not_found"] = False
    if label is not None:
        cls["label"] = label
    if doc_class is not None:
        if doc_class not in DOC_CLASSES:
            raise IntakeError(f"class must be one of {', '.join(DOC_CLASSES)}")
        cls["doc_class"] = doc_class
    if cls:
        cls.setdefault("model", "clinician")
        row["classification"] = cls
    if not row["skip"]:
        missing = [k for k in ("source_type", "source_date", "label", "doc_class") if not cls.get(k)]
        if missing:
            raise IntakeError(f"{source_id} still needs: {', '.join(missing)}")
    row["confirmed"] = True
    row["confirmed_by"] = "set"
    write_case(case)
    return row


def confirm_rows(case_id: str, source_ids: list[str] | None = None) -> list[str]:
    """Confirm the named rows, or every bulk-confirmable row when none are named.

    Bulk confirm skips rows whose date was not found and rows that need
    attention; those must be fixed or skipped one at a time with ``set``.
    """

    require_restricted_runtime()
    case = read_case(case_id)
    confirmed: list[str] = []
    for row in case["files"]:
        if source_ids is not None and row["id"] not in source_ids:
            continue
        if row.get("skip") or row.get("confirmed"):
            continue
        cls = row.get("classification") or {}
        blocked = row.get("needs_attention") or not cls or cls.get("date_not_found")
        if blocked:
            if source_ids is not None:
                raise IntakeError(
                    f"{row['id']} cannot be confirmed as-is ({_flags(row)}); "
                    "fix it with `set` or skip it."
                )
            continue
        row["confirmed"] = True
        row["confirmed_by"] = "confirm"
        confirmed.append(row["id"])
    write_case(case)
    return confirmed


def _flags(row: dict[str, Any]) -> str:
    flags = list(row.get("warnings") or [])
    cls = row.get("classification") or {}
    if cls.get("date_not_found"):
        flags.append("date_not_found")
    if row.get("state") == "failed":
        flags.append("classification_failed")
    if not cls and not row.get("needs_attention") and row.get("state") != "failed":
        flags.append("unclassified")
    return ",".join(flags) or "-"


def format_table(case: dict[str, Any]) -> str:
    lines = [
        f"case {case['case_id']}  {case.get('label') or ''}".rstrip(),
        f"{'id':<8} {'ok':<4} {'type':<12} {'date':<11} {'class':<13} {'flags':<28} label / file",
    ]
    for row in case["files"]:
        cls = row.get("classification") or {}
        ok = "skip" if row.get("skip") else ("yes" if row.get("confirmed") else "no")
        lines.append(
            f"{row['id']:<8} {ok:<4} {cls.get('source_type', '-'):<12} "
            f"{cls.get('source_date', '-'):<11} {cls.get('doc_class', '-'):<13} "
            f"{_flags(row):<28} {cls.get('label', '-')}  [{row['original_name']}]"
        )
    pending = [
        r["id"] for r in case["files"] if not r.get("skip") and not r.get("confirmed")
    ]
    lines.append(f"unconfirmed: {', '.join(pending) if pending else 'none'}")
    golden = case.get("golden") or {}
    lines.append(f"golden final report: {golden.get('original_name') or 'not added'}")
    reasons = {
        code
        for r in case["files"]
        for code in r.get("warnings") or []
    }
    for code in sorted(reasons):
        lines.append(f"  {code}: {WARNINGS.get(code, code)}")
    return "\n".join(lines)


def format_case_list() -> str:
    from case_store import CASE_FILE, case_store_root

    root = case_store_root()
    lines = [f"case store: {root}"]
    if not root.is_dir():
        return "\n".join([*lines, "  (no cases yet)"])
    for folder in sorted(p for p in root.iterdir() if (p / CASE_FILE).is_file()):
        try:
            case = read_case(folder.name)
        except (CaseStoreError, ValueError):
            continue
        used = sum(1 for r in case["files"] if not r.get("skip"))
        pending = sum(1 for r in case["files"] if not r.get("skip") and not r.get("confirmed"))
        runs = sorted(p.name for p in folder.glob("run-*") if p.is_dir())
        lines.append(
            f"  {case['case_id']}  {case.get('label') or '-':<12} {used} file(s), "
            f"{pending} unconfirmed, {len(runs)} run(s)  created {case.get('created', '?')[:10]}"
        )
    return "\n".join(lines)


# --- load for the pipeline -------------------------------------------------


def load_case_sources(case_id: str) -> tuple[dict[str, Any], list[Source]]:
    """Confirmed, non-skipped rows → pipeline ``Source`` objects, text re-read.

    Refuses while any row is unconfirmed, or if an original changed since intake.
    """

    require_restricted_runtime()
    case = read_case(case_id)
    pending = [r["id"] for r in case["files"] if not r.get("skip") and not r.get("confirmed")]
    if pending:
        raise IntakeError(
            f"Case {case_id} has unconfirmed sources: {', '.join(pending)}. "
            "Run `intake.py show` and confirm or skip them."
        )
    golden_sha = (case.get("golden") or {}).get("sha256")
    sources: list[Source] = []
    for row in case["files"]:
        if row.get("skip"):
            continue
        if golden_sha and row["sha256"] == golden_sha:
            raise IntakeError(
                f"{row['id']} is the golden final report; skip it — it must not be a source."
            )
        path = Path(row["original_path"])
        if not path.is_file():
            raise IntakeError(f"{row['id']}: original file is missing ({row['original_name']}).")
        if sha256_file(path) != row["sha256"]:
            raise IntakeError(
                f"{row['id']}: original file changed since intake ({row['original_name']}). "
                "Start a new case so the ledger matches the files."
            )
        result = read_document(path)
        if result.needs_attention:
            raise IntakeError(f"{row['id']}: no usable text ({', '.join(result.warnings)}); skip it.")
        cls = row["classification"]
        sources.append(
            Source(
                id=row["id"],
                type=cls["source_type"],
                date=cls["source_date"],
                label=cls["label"],
                content=result.text,
                doc_class=cls["doc_class"],
            )
        )
    if not sources:
        raise IntakeError(f"Case {case_id} has no usable sources.")
    return case, sources


# --- CLI --------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Real-case intake (production profile only).")
    sub = parser.add_subparsers(dest="command", required=True)

    new = sub.add_parser("new", help="Read and classify a folder of case files.")
    new.add_argument("folder", type=Path)
    new.add_argument("--dob", required=True, help="Child's DOB, YYYY-MM-DD")
    new.add_argument("--eval-date", required=True, help="Evaluation date, YYYY-MM-DD")
    new.add_argument("--label", default=None, help="Non-identifying label, e.g. 'case A'")
    new.add_argument("--no-classify", action="store_true", help="Read only; set rows by hand.")
    new.add_argument("--golden", type=Path, default=None, help="Completed final report (reference, never a source).")

    gold = sub.add_parser("golden", help="Store the completed final report for a case.")
    gold.add_argument("case_id")
    gold.add_argument("file", type=Path)

    show = sub.add_parser("show", help="Print the confirm table.")
    show.add_argument("case_id")

    setp = sub.add_parser("set", help="Correct (and confirm) one row.")
    setp.add_argument("case_id")
    setp.add_argument("source_id")
    setp.add_argument("--type", dest="source_type", choices=SOURCE_TYPES)
    setp.add_argument("--date", dest="source_date")
    setp.add_argument("--label")
    setp.add_argument("--class", dest="doc_class", choices=DOC_CLASSES)
    skip = setp.add_mutually_exclusive_group()
    skip.add_argument("--skip", action="store_true", default=None)
    skip.add_argument("--unskip", action="store_true", default=None)

    sub.add_parser("list", help="List cases in the case store.")

    conf = sub.add_parser("confirm", help="Confirm rows.")
    conf.add_argument("case_id")
    conf.add_argument("source_ids", nargs="*")
    conf.add_argument("--all", action="store_true", help="Every row that can be bulk-confirmed.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if args.command == "new":
            for path in list_case_files(args.folder):
                if path.suffix.lower() not in SUPPORTED_SUFFIXES:
                    print(f"  note: {path.name} is not PDF/DOCX/TXT; it will be flagged.")
            case = create_case(
                args.folder,
                dob=args.dob,
                evaluation_date=args.eval_date,
                label=args.label,
                classify=not args.no_classify,
                golden=args.golden,
            )
            print()
            print(format_table(case))
            print(f"\ncase folder: {case_dir(case['case_id'])}")
        elif args.command == "golden":
            case = add_golden(args.case_id, args.file)
            print(f"golden stored: {case_dir(case['case_id']) / case['golden']['file']}")
        elif args.command == "list":
            require_restricted_runtime()
            print(format_case_list())
        elif args.command == "show":
            require_restricted_runtime()
            print(format_table(read_case(args.case_id)))
        elif args.command == "set":
            skip = True if args.skip else (False if args.unskip else None)
            set_row(
                args.case_id,
                args.source_id,
                source_type=args.source_type,
                source_date=args.source_date,
                label=args.label,
                doc_class=args.doc_class,
                skip=skip,
            )
            print(format_table(read_case(args.case_id)))
        elif args.command == "confirm":
            if not args.all and not args.source_ids:
                print("Name source ids or pass --all.", file=sys.stderr)
                return 2
            done = confirm_rows(args.case_id, None if args.all else args.source_ids)
            print(f"confirmed: {', '.join(done) if done else 'none'}")
            print(format_table(read_case(args.case_id)))
    except IntakeRefused as exc:
        print(str(exc), file=sys.stderr)
        return 3
    except (IntakeError, CaseStoreError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
