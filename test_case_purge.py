"""Delete-on-finish purge — local case dir + Langfuse session traces."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from case_purge import (
    LOCAL_CASES,
    local_case_dir,
    purge_case,
    safe_case_id,
)


class _FakeLangfuse:
    def __init__(self) -> None:
        self.deleted: list[str] = []

    def list_trace_ids(self, session_id: str) -> list[str]:
        assert session_id == "case-001"
        return ["tr_a", "tr_b"]

    def delete_trace(self, trace_id: str) -> None:
        self.deleted.append(trace_id)


def test_safe_case_id_rejects_path_traversal() -> None:
    with pytest.raises(ValueError):
        safe_case_id("../secret")
    with pytest.raises(ValueError):
        safe_case_id("a/b")
    with pytest.raises(ValueError):
        safe_case_id("")
    assert safe_case_id("case-001") == "case-001"


def test_purge_case_removes_local_dir_and_langfuse_traces(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr("case_purge.LOCAL_CASES", tmp_path)
    case_dir = tmp_path / "case-001"
    case_dir.mkdir()
    (case_dir / "notes.txt").write_text("should vanish")
    fake = _FakeLangfuse()
    result = purge_case("case-001", langfuse_client=fake)
    assert result["case_id"] == "case-001"
    assert result["langfuse_traces_deleted"] == 2
    assert fake.deleted == ["tr_a", "tr_b"]
    assert not case_dir.exists()


def test_purge_endpoint_rejects_invalid_id() -> None:
    import main as main_mod

    client = TestClient(main_mod.app)
    r = client.post(
        "/case/purge",
        json={"confirm_synthetic": True, "case_id": "../etc"},
    )
    assert r.status_code == 400, r.text
    assert r.json()["detail"] == "invalid case_id"


def test_local_case_dir_stays_under_store() -> None:
    path = local_case_dir("fixture_001")
    assert path.parent == LOCAL_CASES
    assert path.name == "fixture_001"


def test_purge_removes_case_store_folder(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Real-case folders under $CASE_STORE_DIR are deleted with the case."""

    from case_store import case_dir as store_case_dir

    monkeypatch.setattr("case_purge.LOCAL_CASES", tmp_path / "local_store")
    folder = store_case_dir("case-abc123")
    folder.mkdir(parents=True)
    (folder / "case.json").write_text("{}")
    (folder / "ledger.json").write_text("{}")

    class _Empty:
        def list_trace_ids(self, session_id: str) -> list[str]:
            return []

        def delete_trace(self, trace_id: str) -> None:
            raise AssertionError("nothing to delete")

    result = purge_case("case-abc123", langfuse_client=_Empty())
    assert result["local_deleted"] == [str(folder)]
    assert result["langfuse_traces_remaining"] == 0
    assert not folder.exists()


def test_purge_relists_until_no_new_traces_and_reports_remaining() -> None:
    from case_purge import delete_langfuse_session_verified

    class _Lagging:
        """Second listing surfaces traces the first page did not (e.g. late writes)."""

        def __init__(self) -> None:
            self.store = {f"tr_{i}" for i in range(150)}
            self.listed = 0
            self.deleted: list[str] = []

        def list_trace_ids(self, session_id: str) -> list[str]:
            self.listed += 1
            if self.listed == 1:
                return sorted(self.store)[:100]
            return sorted(self.store)

        def delete_trace(self, trace_id: str) -> None:
            self.store.discard(trace_id)
            self.deleted.append(trace_id)

    fake = _Lagging()
    deleted, remaining = delete_langfuse_session_verified("case-x", client=fake)
    assert deleted == 150
    assert remaining == 0
    assert len(set(fake.deleted)) == 150


def test_env_client_pages_through_all_traces(monkeypatch: pytest.MonkeyPatch) -> None:
    import case_purge

    monkeypatch.setenv("LANGFUSE_HOST", "https://lf.example")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-test")
    pages: list[int] = []

    class _Resp:
        def __init__(self, payload: dict) -> None:
            self._payload = payload

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return self._payload

    def fake_get(url: str, params: dict, **_: object) -> _Resp:
        page = params["page"]
        pages.append(page)
        total = 230
        start = (page - 1) * params["limit"]
        rows = [{"id": f"t{i}"} for i in range(start, min(start + params["limit"], total))]
        return _Resp({"data": rows, "meta": {"page": page, "totalPages": 3}})

    monkeypatch.setattr(case_purge.httpx, "get", fake_get)
    ids = case_purge.EnvLangfuseTraceClient().list_trace_ids("case-x")
    assert len(ids) == 230
    assert pages == [1, 2, 3]
