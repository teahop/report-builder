"""Where a real case's working files live on the clinician's machine.

Real-case intake and eval runs write into one folder per case,
``$CASE_STORE_DIR/<case_id>/`` (default ``~/ReportBuilderCases``). That folder is
the only place case state rests on disk, so the rules live here, once:

- never inside a Git checkout (case data must not be one ``git add`` from a commit);
- never inside a known cloud-synced folder (that would copy PHI off the machine);
- ``case_id`` is opaque and random, never derived from a name or a filename,
  because it is also the Langfuse session id.

``case_purge.purge_case`` deletes this folder together with the case's traces.
No source text and no child name is written here by intake (SPEC-real-case-intake §3).
"""

from __future__ import annotations

import json
import os
import re
import secrets
from pathlib import Path
from typing import Any

CASE_STORE_ENV = "CASE_STORE_DIR"
DEFAULT_CASE_STORE = Path.home() / "ReportBuilderCases"
CASE_FILE = "case.json"

_CASE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")

# Path fragments of folders that sync to a cloud service on macOS.
_SYNCED_MARKERS = (
    "/Library/Mobile Documents/",  # iCloud Drive
    "/Library/CloudStorage/",  # Dropbox / Google Drive / OneDrive (File Provider)
    "/Dropbox/",
    "/Google Drive/",
    "/OneDrive",
    "/Box/",
    "/Box Sync/",
)


class CaseStoreError(RuntimeError):
    """The case store location is unsafe or a case folder is malformed."""


def safe_case_id(case_id: str) -> str:
    if not case_id or not _CASE_ID_RE.fullmatch(case_id) or case_id in {".", ".."}:
        raise ValueError("invalid case_id")
    return case_id


def new_case_id() -> str:
    """Opaque random id: never derived from PHI (it is the Langfuse session id)."""

    return f"case-{secrets.token_hex(6)}"


def _inside_git_checkout(path: Path) -> Path | None:
    for parent in (path, *path.parents):
        if (parent / ".git").exists():
            return parent
    return None


def _synced_marker(path: Path) -> str | None:
    text = str(path) + "/"
    for marker in _SYNCED_MARKERS:
        if marker in text:
            return marker.strip("/")
    return None


def check_store_location(path: Path) -> Path:
    """Refuse a store inside a Git checkout or a cloud-synced folder."""

    resolved = path.expanduser().resolve()
    repo = _inside_git_checkout(resolved)
    if repo is not None:
        raise CaseStoreError(
            f"Case store {resolved} is inside a Git checkout ({repo}). "
            f"Set {CASE_STORE_ENV} to a folder outside any repository."
        )
    marker = _synced_marker(resolved)
    if marker is not None:
        raise CaseStoreError(
            f"Case store {resolved} looks like a cloud-synced folder ({marker}); "
            "case files would leave this machine. Choose a local folder."
        )
    return resolved


def case_store_root(*, check: bool = True) -> Path:
    raw = os.getenv(CASE_STORE_ENV)
    root = Path(raw) if raw and raw.strip() else DEFAULT_CASE_STORE
    return check_store_location(root) if check else root.expanduser().resolve()


def case_dir(case_id: str, *, check: bool = True) -> Path:
    return case_store_root(check=check) / safe_case_id(case_id)


def read_case(case_id: str) -> dict[str, Any]:
    path = case_dir(case_id) / CASE_FILE
    if not path.is_file():
        raise CaseStoreError(f"No case {case_id} under {case_store_root()}.")
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("case_id") != case_id:
        raise CaseStoreError(f"{path} does not belong to case {case_id}.")
    return data


def write_case(case: dict[str, Any]) -> Path:
    cid = safe_case_id(str(case.get("case_id") or ""))
    folder = case_dir(cid)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / CASE_FILE
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(case, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def write_json(case_id: str, name: str, payload: Any) -> Path:
    """Write one artifact (ledger, run record) into the case folder."""

    if "/" in name or name.startswith("."):
        raise ValueError(f"invalid artifact name: {name!r}")
    folder = case_dir(case_id)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path
