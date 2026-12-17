"""Suite-wide guards.

Every test gets a throwaway ``CASE_STORE_DIR`` so nothing — intake, eval runs or
the purge (which deletes ``$CASE_STORE_DIR/<case_id>``) — can ever touch a real
case folder on the machine running the suite.
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _isolated_case_store(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CASE_STORE_DIR", str(tmp_path_factory.mktemp("case_store")))
    yield
