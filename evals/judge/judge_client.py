"""Provider-agnostic judge client: one judge prompt in, one parsed verdict out.

Plumbing only. Criteria, rubrics and labels belong to the judge author; this
module knows nothing about what is being judged. It sends one prompt through
``provider.ModelProvider`` (OpenAI structured output, or Bastion JSON-mode) and
returns a ``JudgeResult`` stamped with what produced it: backend, API version,
model label, prompt sha and temperature.

Verdicts are ``pass`` / ``fail`` / ``n.a.`` with a quoted span and a rationale.
When the caller passes the judged text, ``quote_found`` says whether the quote
appears in it verbatim (whitespace-normalised) — the client reports this and
never flips a verdict; what an unsupported quote means is the judge author's call.

Bastion JSON-mode is not schema-constrained. The provider already strips fences
and preambles; if the reply still does not parse, the client asks once more
with the bad reply shown and an instruction to return only the JSON object
(``repair_attempts`` records it). A second failure raises ``JudgeError``.

Restricted data (real cases) is gated like every other entry point: the
default ``data_class="restricted"`` refuses unless production + Bastion.
Synthetic fixtures on the demo profile pass ``data_class="synthetic"``.

Usage:
    from evals.judge.judge_client import judge
    result = judge(provider, system=CRITERION_PROMPT, user=block_text,
                   criterion_id="register.summarative", judged_text=block_text,
                   case_id=case_id)
    row = result.record()   # JSON-safe dict for a JSONL results file
"""

from __future__ import annotations

import hashlib
import re
import time
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from provider import BASTION_API_VERSION, BastionParseError, ModelProvider

Verdict = Literal["pass", "fail", "n.a."]
DEFAULT_JUDGE_TEMPERATURE = 0.0
DEFAULT_JUDGE_MODEL = "gpt-4o"
OPENAI_API_VERSION = "openai-chat-completions"
BASTION_MODEL_LABEL = "bastiongpt-api-v2.0"
MAX_REPAIR_ATTEMPTS = 1

_VERDICT_ALIASES: dict[str, Verdict] = {
    "pass": "pass",
    "passed": "pass",
    "yes": "pass",
    "fail": "fail",
    "failed": "fail",
    "no": "fail",
    "n.a.": "n.a.",
    "n.a": "n.a.",
    "na": "n.a.",
    "n/a": "n.a.",
    "not applicable": "n.a.",
    "not_applicable": "n.a.",
}

REPAIR_INSTRUCTION = (
    "Your previous reply could not be parsed. Reply again with only the single JSON "
    'object {"verdict": "pass" | "fail" | "n.a.", "quote": "...", "rationale": "..."} — '
    "no markdown fences, no commentary. Do not change your judgment."
)


class JudgeVerdict(BaseModel):
    """What the model must return."""

    verdict: Verdict = Field(description='One of "pass", "fail", "n.a."')
    quote: str = Field(
        default="",
        description="Verbatim span from the judged text that the verdict rests on; empty for n.a.",
    )
    rationale: str = Field(description="One or two sentences: why this verdict.")

    @field_validator("verdict", mode="before")
    @classmethod
    def _normalize_verdict(cls, value: Any) -> Any:
        if isinstance(value, str):
            key = value.strip().lower()
            return _VERDICT_ALIASES.get(key, key)
        return value


class JudgeResult(BaseModel):
    """One verdict plus its provenance. ``record()`` is the JSONL row."""

    criterion_id: str | None
    verdict: Verdict
    quote: str
    rationale: str
    quote_found: bool | None
    backend: str
    api_version: str
    model: str
    temperature: float | None
    prompt_sha: str
    system_sha: str
    user_sha: str
    repair_attempts: int
    latency_ms: int
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    response_id: str | None = None
    finish_reason: str | None = None
    case_id: str | None = None

    def record(self) -> dict[str, Any]:
        return self.model_dump()


class JudgeError(RuntimeError):
    """The judge reply could not be parsed after repair. ``record`` keeps provenance."""

    def __init__(self, message: str, *, record: dict[str, Any]) -> None:
        super().__init__(message)
        self.record = record


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def prompt_sha(system: str, user: str) -> str:
    """Hash of the exact prompt sent (system + user), before any JSON-mode suffix."""

    return sha256_text(system + "\n\x1e\n" + user)


def _squash(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


def quote_in_text(quote: str, text: str) -> bool:
    """Verbatim containment after whitespace/case normalisation. Empty quote → False."""

    q = _squash(quote).strip("\"'“”‘’ ")
    return bool(q) and q in _squash(text)


def api_version_for(backend: str) -> str:
    return f"bastion-{BASTION_API_VERSION}" if backend == "bastion" else OPENAI_API_VERSION


def model_label_for(backend: str, model: str) -> str:
    """Bastion has no model field; its label names the API version (as profile.py does)."""

    return BASTION_MODEL_LABEL if backend == "bastion" else model


def judge(
    provider: ModelProvider,
    *,
    system: str,
    user: str,
    criterion_id: str | None = None,
    judged_text: str | None = None,
    model: str = DEFAULT_JUDGE_MODEL,
    temperature: float | None = DEFAULT_JUDGE_TEMPERATURE,
    data_class: str = "restricted",
    case_id: str | None = None,
    max_tokens: int | None = 1024,
) -> JudgeResult:
    """Send one judge prompt; return the parsed verdict with provenance."""

    from data_gate import assert_data_permitted

    assert_data_permitted(data_class=data_class)
    backend = provider.backend
    provenance: dict[str, Any] = {
        "criterion_id": criterion_id,
        "backend": backend,
        "api_version": api_version_for(backend),
        "model": model_label_for(backend, model),
        "temperature": temperature,
        "prompt_sha": prompt_sha(system, user),
        "system_sha": sha256_text(system),
        "user_sha": sha256_text(user),
        "case_id": case_id,
    }
    return _judge_traced(
        provider,
        system=system,
        user=user,
        judged_text=judged_text,
        model=model,
        temperature=temperature,
        max_tokens=max_tokens,
        provenance=provenance,
    )


def _judge_traced(provider: ModelProvider, **kwargs: Any) -> JudgeResult:
    from langfuse import observe

    from trace_labels import ENV_EVAL, label_run

    provenance = kwargs["provenance"]

    @observe(name="eval.judge.verdict")
    def _run() -> JudgeResult:
        with label_run(
            session_id=provenance["case_id"],
            tags=["eval", "judge", provenance["backend"]],
            environment=ENV_EVAL,
            metadata={
                "package": "judge_client",
                "criterion_id": provenance["criterion_id"],
                "prompt_sha": provenance["prompt_sha"][:12],
                "api_version": provenance["api_version"],
            },
        ):
            return _call(provider, **kwargs)

    return _run()


def _call(
    provider: ModelProvider,
    *,
    system: str,
    user: str,
    judged_text: str | None,
    model: str,
    temperature: float | None,
    max_tokens: int | None,
    provenance: dict[str, Any],
) -> JudgeResult:
    messages: list[dict[str, str]] = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]
    repair_attempts = 0
    start = time.perf_counter()
    while True:
        try:
            result = provider.complete_structured(
                model=model,
                messages=messages,
                schema=JudgeVerdict,
                temperature=temperature,
                max_tokens=max_tokens,
            )
            break
        except BastionParseError as exc:
            if exc.finish_reason == "content_filter" or repair_attempts >= MAX_REPAIR_ATTEMPTS:
                raise JudgeError(
                    f"judge reply not parseable after {repair_attempts} repair(s)",
                    record={
                        **provenance,
                        "error": str(exc),
                        "finish_reason": exc.finish_reason,
                        "response_id": exc.response_id,
                        "repair_attempts": repair_attempts,
                    },
                ) from exc
            repair_attempts += 1
            messages = [
                *messages[:2],
                {"role": "assistant", "content": exc.raw_text},
                {"role": "user", "content": REPAIR_INSTRUCTION},
            ]

    parsed = result.data
    assert isinstance(parsed, JudgeVerdict)
    quote_found = (
        quote_in_text(parsed.quote, judged_text) if judged_text is not None and parsed.quote else None
    )
    return JudgeResult(
        verdict=parsed.verdict,
        quote=parsed.quote,
        rationale=parsed.rationale,
        quote_found=quote_found,
        repair_attempts=repair_attempts,
        latency_ms=int((time.perf_counter() - start) * 1000),
        prompt_tokens=result.prompt_tokens,
        completion_tokens=result.completion_tokens,
        total_tokens=result.total_tokens,
        response_id=result.response_id,
        finish_reason=result.finish_reason,
        **provenance,
    )
