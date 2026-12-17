"""Judge client — parsing, repair, provenance, gate. Stub transports; no model calls."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import profile as profile_mod
from evals.judge.judge_client import (
    JudgeError,
    JudgeVerdict,
    REPAIR_INSTRUCTION,
    judge,
    prompt_sha,
    quote_in_text,
)
from provider import BASTION_API_VERSION, ModelProvider

SYSTEM = "You are a judge. Criterion: placeholder (no real criterion here)."
BLOCK = "Emma was described by her teacher as  attentive in small groups."


class _Resp:
    def __init__(self, content: str, finish: str = "stop") -> None:
        self.status_code = 200
        self._body = {
            "id": "resp-1",
            "choices": [{"message": {"content": content}, "finishReason": finish}],
            "usage": {"promptTokens": 50, "completionTokens": 12, "totalTokens": 62},
        }
        self.text = json.dumps(self._body)

    def json(self) -> dict:
        return self._body


class _SeqHttp:
    def __init__(self, *contents: str) -> None:
        self.replies = list(contents)
        self.calls: list[dict] = []

    def post(self, url, headers, json, timeout=None):  # noqa: A002
        self.calls.append(json)
        return _Resp(self.replies.pop(0))


@pytest.fixture()
def production_bastion(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APP_PROFILE", "production")
    profile_mod.set_active_backend("bastion")
    yield
    profile_mod.set_active_backend("openai")


def _bastion(http: _SeqHttp) -> ModelProvider:
    return ModelProvider(backend="bastion", http_client=http, bastion_api_key="test-key")


def test_bastion_verdict_parsed_with_provenance(production_bastion: None) -> None:
    http = _SeqHttp(
        'Here you go:\n```json\n{"verdict": "FAIL", "quote": "attentive in small groups", '
        '"rationale": "Summarises rather than reports."}\n```'
    )
    result = judge(
        _bastion(http), system=SYSTEM, user=BLOCK, criterion_id="crit.x",
        judged_text=BLOCK, case_id="case-abc",
    )
    assert result.verdict == "fail"
    assert result.quote_found is True
    assert result.backend == "bastion"
    assert result.api_version == f"bastion-{BASTION_API_VERSION}"
    assert result.model == "bastiongpt-api-v2.0"
    assert result.temperature == 0.0
    assert result.prompt_sha == prompt_sha(SYSTEM, BLOCK)
    assert result.repair_attempts == 0
    assert result.total_tokens == 62
    assert http.calls[0]["temperature"] == 0.0
    row = result.record()
    json.dumps(row)
    for key in ("backend", "api_version", "prompt_sha", "temperature", "verdict", "quote", "rationale"):
        assert key in row


def test_bastion_repairs_once_then_parses(production_bastion: None) -> None:
    http = _SeqHttp(
        "I think this passes because it is fine.",
        '{"verdict": "n/a", "quote": "", "rationale": "No informant statement in block."}',
    )
    result = judge(_bastion(http), system=SYSTEM, user=BLOCK, judged_text=BLOCK)
    assert result.verdict == "n.a."
    assert result.repair_attempts == 1
    assert result.quote_found is None
    second = http.calls[1]["messages"]
    assert second[-2] == {"role": "assistant", "content": "I think this passes because it is fine."}
    assert second[-1]["content"] == REPAIR_INSTRUCTION


def test_bastion_second_parse_failure_raises_with_record(production_bastion: None) -> None:
    http = _SeqHttp("nope", "still nope")
    with pytest.raises(JudgeError) as info:
        judge(_bastion(http), system=SYSTEM, user=BLOCK, criterion_id="crit.y")
    assert info.value.record["repair_attempts"] == 1
    assert info.value.record["criterion_id"] == "crit.y"
    assert info.value.record["backend"] == "bastion"


def test_unsupported_quote_is_reported_not_flipped(production_bastion: None) -> None:
    http = _SeqHttp('{"verdict": "fail", "quote": "never said this", "rationale": "r"}')
    result = judge(_bastion(http), system=SYSTEM, user=BLOCK, judged_text=BLOCK)
    assert result.verdict == "fail"
    assert result.quote_found is False


def test_openai_backend_on_synthetic(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_PROFILE", "demo")
    profile_mod.set_active_backend("openai")
    seen: dict = {}

    def parse(**kwargs):
        seen.update(kwargs)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(
                parsed=JudgeVerdict(verdict="pass", quote="attentive", rationale="ok")))],
            usage=SimpleNamespace(total_tokens=9, prompt_tokens=7, completion_tokens=2),
        )

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(parse=parse)))
    result = judge(
        ModelProvider(client=client, backend="openai"), system=SYSTEM, user=BLOCK,
        judged_text=BLOCK, data_class="synthetic", temperature=0.2,
    )
    assert result.verdict == "pass"
    assert result.backend == "openai"
    assert result.model == "gpt-4o"
    assert result.api_version == "openai-chat-completions"
    assert result.temperature == 0.2
    assert seen["temperature"] == 0.2 and seen["response_format"] is JudgeVerdict


def test_restricted_refused_outside_production(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_PROFILE", "demo")
    profile_mod.set_active_backend("openai")
    http = _SeqHttp('{"verdict": "pass", "quote": "", "rationale": "r"}')
    with pytest.raises(HTTPException) as info:
        judge(_bastion(http), system=SYSTEM, user=BLOCK)  # default data_class=restricted
    assert info.value.status_code == 403
    assert http.calls == []


def test_quote_in_text_normalises_whitespace_and_quotes() -> None:
    assert quote_in_text("“Attentive in   small groups”", BLOCK)
    assert not quote_in_text("", BLOCK)
