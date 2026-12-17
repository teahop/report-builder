#!/usr/bin/env python3
"""Build the installable zip for the clinician's machine from a tagged commit.

  python packaging/build_package.py --tag molly-eval-v1 [--out dist/]

``git archive`` of the tag (committed files only — never the working tree), then
filtered: no eval artifacts, no fixtures, no ``data/``, no tests, no ``.env*``
except ``.env.production.example``. Adds ``BUILD_INFO.json`` (tag + commit, read
by the eval runner into every manifest) and ``INSTALL.md`` at the top level.
The result is checked again after writing; a forbidden path fails the build.

``--ref`` builds from any commit (for a dry run); the zip name then says so.
"""

from __future__ import annotations

import argparse
import datetime as dt
import fnmatch
import io
import json
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
INSTALL_DOC = Path(__file__).resolve().parent / "INSTALL.md"

EXCLUDED_PREFIXES = (
    "data/",
    "fixtures/",
    "packaging/",
    ".claude/",
    ".cursor/",
    ".github/",
    "evals/cache/",
    "evals/history/diagnostic_ladder/",
    "evals/history/extraction_audit/",
    "evals/history/traces/",
    "evals/history/briefs/",
    "evals/referral/traces/",
    "evals/traces/",
    "evals/receipts/store/",
    "evals/judge/results/",
    "evals/templates/",
    "local_store/",
)
EXCLUDED_GLOBS = (
    "test_*.py",
    "*/test_*.py",
    "conftest.py",
    "*.xlsx",
    "*.jsonl",
    "*.sqlite*",
    "evals/history/*.json",
    "evals/judge/*.json",
    "evals/judge/*.md",
)
ALLOWED_ENV = {".env.production.example"}
REQUIRED = (
    "INSTALL.md",
    "BUILD_INFO.json",
    "setup-production.command",
    "run-eval.command",
    "requirements.txt",
    "requirements-dev.txt",
    ".env.production.example",
    "intake.py",
    "intake_read.py",
    "case_store.py",
    "case_purge.py",
    "voice_store.json",
    "evals/judge/judge_client.py",
    "evals/history/production_draft.py",
    "evals/history/run_real_case_eval.py",
    "evals/history/export_summary.py",
)
EXECUTABLE = {"setup-production.command", "run-eval.command", "run-production.command"}


def excluded(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    if name.startswith(".env") and name not in ALLOWED_ENV:
        return True
    if any(path.startswith(prefix) for prefix in EXCLUDED_PREFIXES):
        return True
    return any(fnmatch.fnmatch(path, pattern) for pattern in EXCLUDED_GLOBS)


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=REPO, capture_output=True, text=True, check=True
    ).stdout.strip()


def resolve(ref: str) -> str:
    try:
        return _git("rev-parse", "--verify", f"{ref}^{{commit}}")
    except subprocess.CalledProcessError as exc:
        raise SystemExit(f"Unknown ref {ref!r}: {exc.stderr.strip()}") from None


def build(*, ref: str, tag: str | None, out_dir: Path) -> Path:
    commit = resolve(ref)
    label = tag or f"untagged-{commit[:10]}"
    prefix = f"report-builder-{label}/"
    archive = subprocess.run(
        ["git", "archive", "--format=tar", commit], cwd=REPO, capture_output=True, check=True
    ).stdout
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"report-builder-{label}.zip"
    kept: list[str] = []
    dropped = 0
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar, zipfile.ZipFile(
        target, "w", compression=zipfile.ZIP_DEFLATED
    ) as zf:
        for member in tar.getmembers():
            if not member.isfile():
                continue
            if excluded(member.name):
                dropped += 1
                continue
            data = tar.extractfile(member).read()  # type: ignore[union-attr]
            info = zipfile.ZipInfo(prefix + member.name, date_time=(2026, 1, 1, 0, 0, 0))
            mode = 0o755 if (member.mode & 0o111 or member.name in EXECUTABLE) else 0o644
            info.external_attr = (0o100000 | mode) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, data)
            kept.append(member.name)
        build_info = {
            "tag": tag,
            "commit": commit,
            "built_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        }
        for name, data in (
            ("BUILD_INFO.json", json.dumps(build_info, indent=2) + "\n"),
            ("INSTALL.md", INSTALL_DOC.read_text(encoding="utf-8")),
        ):
            info = zipfile.ZipInfo(prefix + name, date_time=(2026, 1, 1, 0, 0, 0))
            info.external_attr = (0o100644) << 16
            zf.writestr(info, data)
            kept.append(name)
    verify(target, prefix)
    print(f"{target}  ({len(kept)} files kept, {dropped} dropped, commit {commit[:10]})")
    return target


def verify(zip_path: Path, prefix: str) -> None:
    with zipfile.ZipFile(zip_path) as zf:
        names = [n for n in zf.namelist()]
    problems = [n for n in names if not n.startswith(prefix)]
    relative = [n[len(prefix):] for n in names if n.startswith(prefix)]
    problems += [n for n in relative if excluded(n) and n not in {"INSTALL.md", "BUILD_INFO.json"}]
    missing = [n for n in REQUIRED if n not in relative]
    if problems or missing:
        zip_path.unlink(missing_ok=True)
        raise SystemExit(
            "Package check failed; zip removed.\n"
            + "".join(f"  forbidden: {p}\n" for p in problems)
            + "".join(f"  missing:   {m}\n" for m in missing)
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--tag", help="Release tag to package (required for a real build).")
    group.add_argument("--ref", help="Any commit, for a dry run (zip is named untagged-…).")
    parser.add_argument("--out", type=Path, default=REPO / "dist")
    args = parser.parse_args(argv)
    if args.tag:
        try:
            _git("rev-parse", "--verify", f"refs/tags/{args.tag}")
        except subprocess.CalledProcessError:
            print(f"No tag {args.tag!r}. Tag the commit first (git tag {args.tag}).", file=sys.stderr)
            return 1
        build(ref=f"refs/tags/{args.tag}", tag=args.tag, out_dir=args.out)
    else:
        build(ref=args.ref, tag=None, out_dir=args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
