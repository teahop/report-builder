"""Delete-on-finish: local case artifacts + Langfuse traces for one case_id.

Local artifacts are both the app's ``local_store/cases/<id>`` and the real-case
folder ``$CASE_STORE_DIR/<id>`` (``case_store``) that intake and eval runs write.
Langfuse traces are listed page by page until exhausted, deleted, then
re-listed so the result reports how many (if any) remain.

CLI (asks before deleting; irreversible):
  python case_purge.py <case_id>
"""

from __future__ import annotations

import os
import re
import shutil
from pathlib import Path
from typing import Any, Protocol

import httpx
from pydantic import BaseModel, Field

from data_gate import DataClassification

_CASE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
LOCAL_CASES = Path(__file__).resolve().parent / "local_store" / "cases"


class LangfuseTraceClient(Protocol):
    def list_trace_ids(self, session_id: str) -> list[str]: ...
    def delete_trace(self, trace_id: str) -> None: ...


class CasePurgeRequest(DataClassification):
    case_id: str = Field(min_length=1, max_length=128)


class CasePurgeResponse(BaseModel):
    case_id: str
    local_deleted: list[str]
    langfuse_traces_deleted: int
    langfuse_traces_remaining: int | None = None


TRACE_PAGE_LIMIT = 100
MAX_TRACE_PAGES = 200
MAX_DELETE_PASSES = 3


def safe_case_id(case_id: str) -> str:
    if not case_id or not _CASE_ID_RE.fullmatch(case_id):
        raise ValueError("invalid case_id")
    return case_id


def local_case_dir(case_id: str) -> Path:
    return LOCAL_CASES / safe_case_id(case_id)


def case_store_dirs(case_id: str) -> list[Path]:
    """Every local folder that may hold this case's files."""

    from case_store import case_dir as store_case_dir

    paths = [local_case_dir(case_id)]
    # check=False: purge must still reach a folder created before a location rule
    # existed; refusing to delete PHI because its folder is badly placed helps no one.
    store = store_case_dir(case_id, check=False)
    if store not in paths:
        paths.append(store)
    return paths


def purge_local_case(case_id: str) -> list[str]:
    deleted: list[str] = []
    for path in case_store_dirs(safe_case_id(case_id)):
        if path.is_dir():
            shutil.rmtree(path)
            deleted.append(str(path))
    return deleted


class EnvLangfuseTraceClient:
    """Public Langfuse REST — traces for a session, then delete each."""

    def __init__(self) -> None:
        self.host = (
            os.getenv("LANGFUSE_HOST") or os.getenv("LANGFUSE_BASE_URL") or ""
        ).rstrip("/")
        self.public_key = os.getenv("LANGFUSE_PUBLIC_KEY") or ""
        self.secret_key = os.getenv("LANGFUSE_SECRET_KEY") or ""

    def _enabled(self) -> bool:
        return bool(self.host and self.public_key and self.secret_key)

    def list_trace_ids(self, session_id: str) -> list[str]:
        if not self._enabled():
            return []
        ids: list[str] = []
        seen: set[str] = set()
        for page in range(1, MAX_TRACE_PAGES + 1):
            response = httpx.get(
                f"{self.host}/api/public/traces",
                params={"sessionId": session_id, "limit": TRACE_PAGE_LIMIT, "page": page},
                auth=(self.public_key, self.secret_key),
                timeout=30.0,
            )
            response.raise_for_status()
            payload = response.json()
            rows = payload.get("data") or payload.get("traces") or []
            fresh = 0
            for row in rows:
                if isinstance(row, dict) and row.get("id") and str(row["id"]) not in seen:
                    seen.add(str(row["id"]))
                    ids.append(str(row["id"]))
                    fresh += 1
            meta = payload.get("meta") or {}
            total_pages = meta.get("totalPages")
            if not rows or fresh == 0 or len(rows) < TRACE_PAGE_LIMIT:
                break
            if isinstance(total_pages, int) and page >= total_pages:
                break
        return ids

    def delete_trace(self, trace_id: str) -> None:
        if not self._enabled():
            return
        response = httpx.delete(
            f"{self.host}/api/public/traces/{trace_id}",
            auth=(self.public_key, self.secret_key),
            timeout=30.0,
        )
        response.raise_for_status()


def delete_langfuse_session_verified(
    session_id: str,
    *,
    client: LangfuseTraceClient | None = None,
) -> tuple[int, int]:
    """Delete every trace in the session; return (deleted, still listed after)."""

    cid = safe_case_id(session_id)
    api = client or EnvLangfuseTraceClient()
    deleted: set[str] = set()
    remaining = api.list_trace_ids(cid)
    for _ in range(MAX_DELETE_PASSES):
        fresh = [trace_id for trace_id in remaining if trace_id not in deleted]
        if not fresh:
            break
        for trace_id in fresh:
            api.delete_trace(trace_id)
            deleted.add(trace_id)
        remaining = api.list_trace_ids(cid)
    return len(deleted), len(remaining)


def delete_langfuse_session(
    session_id: str,
    *,
    client: LangfuseTraceClient | None = None,
) -> int:
    deleted, _remaining = delete_langfuse_session_verified(session_id, client=client)
    return deleted


def purge_case(
    case_id: str,
    *,
    langfuse_client: LangfuseTraceClient | None = None,
) -> dict[str, Any]:
    cid = safe_case_id(case_id)
    local = purge_local_case(cid)
    traces, remaining = delete_langfuse_session_verified(cid, client=langfuse_client)
    return {
        "case_id": cid,
        "local_deleted": local,
        "langfuse_traces_deleted": traces,
        "langfuse_traces_remaining": remaining,
    }


def main(argv: list[str] | None = None) -> int:
    import argparse
    import sys

    from dotenv import load_dotenv

    from profile import env_file_for_profile

    load_dotenv(Path(__file__).resolve().parent / env_file_for_profile(os.getenv("APP_PROFILE")))
    parser = argparse.ArgumentParser(
        description="Delete one case's local files and Langfuse traces. Irreversible."
    )
    parser.add_argument("case_id")
    parser.add_argument("--yes", action="store_true", help="Do not ask for confirmation.")
    args = parser.parse_args(argv)
    try:
        cid = safe_case_id(args.case_id)
    except ValueError:
        print("invalid case_id", file=sys.stderr)
        return 2
    targets = [str(p) for p in case_store_dirs(cid) if p.is_dir()]
    print(f"This permanently deletes case {cid}:")
    for target in targets or ["(no local folder found)"]:
        print(f"  folder  {target}")
    print(f"  traces  every Langfuse trace in session {cid}")
    if not args.yes and input("Type the case id to confirm: ").strip() != cid:
        print("Not deleted.")
        return 1
    result = purge_case(cid)
    print(
        f"deleted {len(result['local_deleted'])} folder(s), "
        f"{result['langfuse_traces_deleted']} trace(s); "
        f"{result['langfuse_traces_remaining']} trace(s) still listed"
    )
    return 0 if not result["langfuse_traces_remaining"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
