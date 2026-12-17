"""The reported model label and cost follow the active backend (provenance).

Regression for the 2026-09-11 finding: on the production/Bastion profile the
draft reported `model: gpt-4o` and gpt-4o-priced cost even though BastionGPT
served it.
"""

from profile import active_model_label, set_active_backend
from provider import compute_cost_usd


def test_label_and_cost_follow_bastion_backend():
    set_active_backend("bastion")
    try:
        assert active_model_label("gpt-4o") == "bastiongpt-api-v2.0"
        assert active_model_label("gpt-4o-mini") == "bastiongpt-api-v2.0"
        # Bastion is not per-token billed to this app — report 0.0, not a
        # fabricated OpenAI-priced figure. Token counts stay real elsewhere.
        assert compute_cost_usd("bastiongpt-api-v2.0", 2000, 1000) == 0.0
    finally:
        set_active_backend("openai")


def test_label_passthrough_on_openai_backend():
    set_active_backend("openai")
    assert active_model_label("gpt-4o") == "gpt-4o"
    assert active_model_label("gpt-4o-mini") == "gpt-4o-mini"
    assert compute_cost_usd("gpt-4o", 1000, 0) == 0.0025


# --- /ingest and /extract (2026-09-29 finding) --------------------------------
# Same class as the draft fix: on Bastion these endpoints reported gpt-4o-mini /
# gpt-4o and OpenAI-priced cost. Provider work is stubbed — no live model calls.

import pytest
from fastapi.testclient import TestClient

import main as main_mod
from schemas import Child, GapReport, IngestSuggestion, Ledger

_CHILD = {"name": "Test Child", "dob": "2015-01-01", "evaluation_date": "2026-01-01"}
_SOURCE = {
    "id": "doc_1",
    "type": "other",
    "date": "2026-01-01",
    "label": "test",
    "content": "hello",
}


@pytest.fixture
def stubbed_calls(monkeypatch):
    seen: dict[str, str] = {}

    def fake_classify(provider, *, content, model, today):
        seen["ingest"] = model
        suggestion = IngestSuggestion(
            source_type="other",
            source_date="2026-01-01",
            label="test doc",
            doc_class="narrative",
        )
        return suggestion, 3000, 2000, 1000

    def fake_build(provider, *, child, sources, model, prior_ledger=None):
        seen["extract"] = model
        ledger = Ledger(
            child=Child(**_CHILD),
            ledger_version="1",
            built_at="2026-01-01T00:00:00Z",
            sources=[],
            facts=[],
        )
        return ledger, {"doc_1": 3000}, 2000, 1000, [], [], GapReport(), []

    def fake_entailment(provider, *, model, ledger, source_ids):
        seen["entailment"] = model
        return [], 3000, 2000, 1000

    monkeypatch.setattr(main_mod, "classify_document", fake_classify)
    monkeypatch.setattr(main_mod, "build_ledger", fake_build)
    monkeypatch.setattr(main_mod, "validate_ledger_entailment", fake_entailment)
    return seen


def _post_both(client: TestClient) -> tuple[dict, dict]:
    ingest = client.post("/ingest", json={"confirm_synthetic": True, "content": "hello"})
    extract = client.post(
        "/extract",
        json={"confirm_synthetic": True, "child": _CHILD, "sources": [_SOURCE]},
    )
    assert ingest.status_code == 200, ingest.text
    assert extract.status_code == 200, extract.text
    return ingest.json(), extract.json()


def test_ingest_and_extract_report_bastion_label_and_zero_cost(stubbed_calls):
    set_active_backend("bastion")
    try:
        ingest, extract = _post_both(TestClient(main_mod.app))
    finally:
        set_active_backend("openai")
    assert ingest["model"] == "bastiongpt-api-v2.0"
    assert ingest["cost_usd"] == 0.0
    assert extract["model"] == "bastiongpt-api-v2.0"
    # Includes the entailment pass — it is Bastion-served too.
    assert extract["cost_usd"] == 0.0
    assert stubbed_calls == {
        "ingest": "bastiongpt-api-v2.0",
        "extract": "bastiongpt-api-v2.0",
        "entailment": "bastiongpt-api-v2.0",
    }


def test_bastion_label_wins_over_explicit_client_model(stubbed_calls):
    # The operator console sends model="gpt-4o-mini" explicitly; Bastion has no
    # model field, so the report must still name Bastion, not the request.
    set_active_backend("bastion")
    try:
        client = TestClient(main_mod.app)
        ingest = client.post(
            "/ingest",
            json={"confirm_synthetic": True, "content": "hello", "model": "gpt-4o-mini"},
        )
        extract = client.post(
            "/extract",
            json={
                "confirm_synthetic": True,
                "child": _CHILD,
                "sources": [_SOURCE],
                "model": "gpt-4o",
                "entailment_model": "gpt-4o-mini",
            },
        )
    finally:
        set_active_backend("openai")
    assert ingest.json()["model"] == "bastiongpt-api-v2.0"
    assert ingest.json()["cost_usd"] == 0.0
    assert extract.json()["model"] == "bastiongpt-api-v2.0"
    assert extract.json()["cost_usd"] == 0.0


def test_ingest_and_extract_openai_labels_unchanged(stubbed_calls):
    set_active_backend("openai")
    ingest, extract = _post_both(TestClient(main_mod.app))
    assert ingest["model"] == "gpt-4o-mini"
    assert ingest["cost_usd"] == compute_cost_usd("gpt-4o-mini", 2000, 1000)
    assert extract["model"] == "gpt-4o"
    assert extract["cost_usd"] == round(
        compute_cost_usd("gpt-4o", 2000, 1000)
        + compute_cost_usd("gpt-4o-mini", 2000, 1000),
        6,
    )
    assert stubbed_calls == {
        "ingest": "gpt-4o-mini",
        "extract": "gpt-4o",
        "entailment": "gpt-4o-mini",
    }
