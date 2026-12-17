"""Real-case eval run end to end on stubs: intake → (ledger) → production draft
→ judges → grading workbook → graded → text-free summary.

No model calls. Sources are synthetic text files; the ledger is the approved
anonymized Case 001 cache (drafting needs a realistic ledger).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from openpyxl import load_workbook

import profile as profile_mod
from case_store import case_dir
from evals.history import run_real_case_eval as runner
from evals.history.export_summary import export
from evals.history.real_case_outputs import (
    GRADE_SEP,
    assert_text_free,
    case_ref_for,
    confusion,
)
from evals.judge.judge_client import JudgeVerdict
from intake import IntakeError, IntakeRefused, add_golden, create_case, set_row
from provider import StructuredResult
from schemas import SourceExtraction
from test_eval_runners_production import StubProvider, _fixture_ledger

CHILD = "Testchild Q Example"
CRITERIA = [
    {"id": "crit.alpha", "description": "placeholder", "system": "Judge placeholder A."},
    {"id": "crit.beta", "system": "Judge placeholder B.", "user_template": "{block_label}: {text}"},
]


class CaseStub(StubProvider):
    """Production draft + entailment (parent stub), plus extraction and judges."""

    backend = "bastion"

    def __init__(self, ledger: Any, *, fail_source: str | None = None) -> None:
        super().__init__(ledger)
        self.fail_source = fail_source
        self.judge_users: list[str] = []

    def complete_structured(self, *, schema: Any, **kwargs: Any) -> StructuredResult:
        if schema is SourceExtraction:
            self.schemas.append("SourceExtraction")
            if self.fail_source and self.fail_source in (kwargs.get("user") or ""):
                raise ValueError("stub extraction failure")
            return StructuredResult(data=SourceExtraction(facts=[]), total_tokens=1, prompt_tokens=1, completion_tokens=0)
        if schema is JudgeVerdict:
            self.schemas.append("JudgeVerdict")
            user = kwargs["messages"][1]["content"]
            self.judge_users.append(user)
            verdict = "fail" if len(self.judge_users) % 3 == 0 else "pass"
            return StructuredResult(
                data=JudgeVerdict(verdict=verdict, quote=user[:20], rationale="stub rationale"),
                total_tokens=4, prompt_tokens=3, completion_tokens=1, provider="bastion",
            )
        return super().complete_structured(schema=schema, **kwargs)


@pytest.fixture()
def production_bastion(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APP_PROFILE", "production")
    profile_mod.set_active_backend("bastion")
    yield
    profile_mod.set_active_backend("openai")


@pytest.fixture()
def case_id(production_bastion: None, tmp_path: Path) -> str:
    folder = tmp_path / "case files"
    folder.mkdir()
    (folder / "a.txt").write_text("Parent reports early speech delay. Dated 2024-03-01.\n")
    (folder / "b.txt").write_text("Teacher reports strong effort in math. Dated 2024-05-01.\n")
    golden = folder / "final report.txt"
    golden.write_text("FINAL REPORT. Background and history: synthetic golden text.\n")
    case = create_case(
        folder, dob="2010-03-22", evaluation_date="2025-07-11", classify=False,  # match the Case 001 ledger
        golden=golden, echo=lambda *_: None,
    )
    cid = case["case_id"]
    assert len(case["files"]) == 2  # golden never became a source
    for row in case["files"]:
        set_row(cid, row["id"], source_type="parent", source_date="2024-03-01", label="Synthetic", doc_class="narrative")
    return cid


def _seed_ledger(cid: str) -> str:
    prior = case_dir(cid) / "run-seed"
    prior.mkdir(parents=True)
    (prior / "ledger.json").write_text(json.dumps({"ledger": _fixture_ledger().model_dump(mode="json")}))
    return "run-seed"


def test_full_run_workbook_and_text_free_summary(case_id: str) -> None:
    stub = CaseStub(_fixture_ledger())
    run_dir = runner.run_case(
        case_id, child_name=CHILD, provider=stub, runs=2, criteria=CRITERIA,
        ledger_from=_seed_ledger(case_id), echo=lambda *_: None,
    )
    # outputs live in the case store, not the repo
    assert run_dir.parent == case_dir(case_id)
    assert Path(runner.__file__).resolve().parents[2] not in run_dir.parents
    names = {p.name for p in run_dir.iterdir()}
    assert {"ledger.json", "draft_records.jsonl", "judges.jsonl", "manifest.json", "grading.xlsx"} <= names

    records = [json.loads(l) for l in (run_dir / "draft_records.jsonl").read_text().splitlines()]
    assert [r["status"] for r in records] == ["ok", "ok"]
    assert all(r["package"] == "history_draft_production" for r in records)
    assert all(r["panel_checks"] for r in records)
    assert "EntailmentJudgment" in stub.schemas  # production path ran entailment

    judges = [json.loads(l) for l in (run_dir / "judges.jsonl").read_text().splitlines()]
    prose_blocks = sum(1 for r in records for b in r["blocks"] if b["prose"].strip())
    assert len(judges) == prose_blocks * len(CRITERIA)
    for row in judges:
        assert row["backend"] == "bastion" and row["api_version"].startswith("bastion-")
        assert row["prompt_sha"] and row["temperature"] == 0.0
    beta_user = next(u for u in stub.judge_users if ": " in u)
    assert not beta_user.startswith("{")

    manifest = json.loads((run_dir / "manifest.json").read_text())
    assert manifest["backend"] == "bastion"
    assert manifest["models"]["draft"] == "bastiongpt-api-v2.0"
    assert manifest["golden_present"] is True
    assert set(manifest["shas"]["judge_system"]) == {"crit.alpha", "crit.beta"}
    assert manifest["shas"]["draft_prompt"]

    wb = load_workbook(run_dir / "grading.xlsx")
    assert {"Read me", "Blocks", "Drafts", "Golden"} <= set(wb.sheetnames)
    ws = wb["Blocks"]
    header = [c.value for c in ws[1]]
    for g in ("TJ", "Molly"):
        for cid in ("crit.alpha", "crit.beta"):
            assert f"{g}{GRADE_SEP}{cid}" in header
    assert "synthetic golden text" in " ".join(str(c.value) for c in wb["Golden"]["A"])
    # grade every block: TJ fails every 2nd row, Molly agrees on alpha
    col = {name: i + 1 for i, name in enumerate(header)}
    for r in range(2, ws.max_row + 1):
        for grader in ("TJ", "Molly"):
            for cid in ("crit.alpha", "crit.beta"):
                ws.cell(row=r, column=col[f"{grader}{GRADE_SEP}{cid}"]).value = "fail" if r % 2 == 0 else "pass"
        ws.cell(row=r, column=col["TJ notes"]).value = f"note mentioning {CHILD}"
    wb.save(run_dir / "grading.xlsx")

    path = export(case_id)
    raw = path.read_text()
    summary = json.loads(raw)
    assert_text_free(summary)
    # no names, no prose, no quotes, no notes, no case id
    assert CHILD not in raw and "Emma" not in raw and "stub rationale" not in raw
    assert case_id not in raw and summary["case_ref"] == case_ref_for(case_id)
    for row in judges:
        if len(row["quote"]) > 8:
            assert row["quote"] not in raw
    alpha = summary["criteria"]["crit.alpha"]
    assert alpha["human_agreement"]["rate"] == 1.0
    assert alpha["judge_vs_human"]["TJ"]["n"] > 0
    assert set(alpha["judge_vs_human"]["TJ"]) >= {"tpr", "tnr", "tp", "fn", "tn", "fp"}
    assert summary["counts"]["runs_ok"] == 2
    assert "voice.write_about_child" in summary["voice_gates"]
    assert "no_dob_age_opener" in summary["panel_checks"]


def test_extract_failure_is_recorded_and_run_continues(case_id: str) -> None:
    stub = CaseStub(_fixture_ledger(), fail_source="math")
    from intake import load_case_sources
    from schemas import Child

    _case, sources = load_case_sources(case_id)
    ledger, failures = runner.extract_case(
        stub, case_id=case_id, child=Child(name=CHILD, dob="2015-01-01", evaluation_date="2026-11-01"),
        sources=sources, model="bastiongpt-api-v2.0", echo=lambda *_: None,
    )
    assert ledger is not None
    assert [f["source_id"] for f in failures] == ["src_002"]
    assert failures[0]["error"] == "ValueError"  # type only, never the message


def test_run_refused_outside_production(case_id: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_PROFILE", "demo")
    with pytest.raises(IntakeRefused):
        runner.run_case(case_id, child_name=CHILD, provider=CaseStub(_fixture_ledger()))
    assert runner.main([case_id, "--child-name", CHILD]) == 3


def test_golden_cannot_be_a_source(case_id: str, tmp_path: Path) -> None:
    from intake import read_case

    case = read_case(case_id)
    src = Path(case["files"][0]["original_path"])
    with pytest.raises(IntakeError, match="skip it first"):
        add_golden(case_id, src)


def test_criteria_file_validation(tmp_path: Path) -> None:
    bad = tmp_path / "c.json"
    bad.write_text(json.dumps({"criteria": [{"id": "x"}]}))
    with pytest.raises(ValueError, match="'id' and 'system'"):
        runner.load_criteria(bad)
    dup = tmp_path / "d.json"
    dup.write_text(json.dumps({"criteria": [{"id": "x", "system": "s"}, {"id": "x", "system": "s"}]}))
    with pytest.raises(ValueError, match="duplicate"):
        runner.load_criteria(dup)


def test_text_free_validator_rejects_prose() -> None:
    with pytest.raises(ValueError):
        assert_text_free({"criteria": {"x": {"note": "Emma was described by her teacher as kind"}}})
    with pytest.raises(ValueError):
        assert_text_free({"Emma was described as kind by teacher": 1})
    assert_text_free({"voice_gates": {"voice.write_about_child": {"pass": 1}}, "sha": "ab" * 32})


def test_confusion_positive_class_is_fail() -> None:
    human = {"a": "fail", "b": "fail", "c": "pass", "d": "pass", "e": "n.a."}
    judge = {"a": "fail", "b": "pass", "c": "pass", "d": "fail", "e": "fail"}
    m = confusion(human, judge)
    assert (m["tp"], m["fn"], m["tn"], m["fp"], m["n"]) == (1, 1, 1, 1, 4)
    assert m["tpr"] == 0.5 and m["tnr"] == 0.5
