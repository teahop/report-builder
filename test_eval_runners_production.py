"""History eval runners draft through the production path (DECISIONS 2026-08-21).

Stubbed providers only — no live model calls. The stub answers the production
draft schema (`ModelDraftOutput`) with one fact-worded sentence per planned prose
block and the entailment schema with `supported=True`, so the real
`draft_history_package` runs end to end: alignment, voice gates, entailment.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from openpyxl import load_workbook

from evals.backfill_scores import automated_scores, workbook_scores
from evals.history import production_draft
from evals.history import run_full_ladder, run_writer_sweep
from evals.panel_checks import score_history_record
from history_compiler import compile_history_plan
from history_draft import ModelDraftBlock, ModelDraftOutput
from provider import StructuredResult
from schemas import DraftBlockKind, EntailmentJudgment, Ledger

_DIR = Path(__file__).resolve().parent
# Anonymized Case 001 parent, approved for evaluation; read-only here. Production
# drafting needs its derived age fact, which the unit-test mini ledger lacks.
_FIXTURE_LEDGER = _DIR / "evals" / "cache" / "fixture_001_ledger.json"


def _fixture_ledger() -> Ledger:
    raw = json.loads(_FIXTURE_LEDGER.read_text(encoding="utf-8"))
    return Ledger.model_validate(raw["ledger"])


class StubProvider:
    """Answers the production draft and entailment schemas without a model."""

    def __init__(self, ledger: Ledger) -> None:
        plan = compile_history_plan(ledger, structure_spec_id="provisional_tj_v1")
        self._sections = {s.section_key: s for s in plan.sections}
        self._facts = {f.id: f for f in ledger.facts}
        self.schemas: list[str] = []

    def complete_structured(self, *, schema: Any, **kwargs: Any) -> StructuredResult:
        self.schemas.append(schema.__name__)
        if schema is EntailmentJudgment:
            return StructuredResult(
                data=EntailmentJudgment(supported=True, rationale="stub"),
                total_tokens=3,
                prompt_tokens=2,
                completion_tokens=1,
            )
        assert schema is ModelDraftOutput, schema
        brief = json.loads(kwargs["messages"][-1]["content"])
        section = self._sections[brief["section_key"]]
        blocks = []
        for block in section.blocks:
            if block.kind != "prose" or not block.fact_ids:
                continue
            fact = self._facts[block.fact_ids[0]]
            text = (fact.value_text or str(fact.value)).strip()
            blocks.append(
                ModelDraftBlock(
                    kind=DraftBlockKind.PROSE,
                    label=block.display_label,
                    prose=f"{text.rstrip('.')}.",
                )
            )
        return StructuredResult(
            data=ModelDraftOutput(blocks=blocks),
            total_tokens=10,
            prompt_tokens=6,
            completion_tokens=4,
        )


def _write_ledger(tmp_path: Path) -> tuple[Path, Ledger]:
    ledger = _fixture_ledger()
    path = tmp_path / "ledger.json"
    path.write_text(
        json.dumps({"ledger": ledger.model_dump(mode="json")}), encoding="utf-8"
    )
    return path, ledger


def _judge_style_blocks(jsonl: Path) -> list[dict[str, Any]]:
    """The register judge's `load_blocks` contract (evals/judge/register_judge.py
    on feature/register-judge): rec["blocks"][i]["prose" | "block_label"],
    rec["run_index"], rec["trace_id"]. Mirrored here, not imported — that module
    lives on another branch."""

    items = []
    for line in jsonl.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        for i, block in enumerate(rec.get("blocks") or []):
            prose = (block.get("prose") or "").strip()
            if not prose:
                continue
            items.append(
                {
                    "item_id": f"r{rec['run_index']:02d}b{i:02d}",
                    "trace_id": rec["trace_id"],
                    "block_label": block.get("block_label") or "",
                    "prose": prose,
                }
            )
    return items


def test_runners_do_not_import_the_diagnostic_writer() -> None:
    for module in (run_writer_sweep, run_full_ladder):
        src = Path(module.__file__).read_text(encoding="utf-8")
        assert "from history_writer import" not in src, module.__name__
        assert "import history_writer" not in src, module.__name__
        assert "draft_production" in src, module.__name__


def test_bastion_label_matches_what_the_endpoint_reports() -> None:
    from profile import active_backend, active_model_label, set_active_backend

    before = active_backend()
    try:
        set_active_backend("bastion")
        assert production_draft.BASTION_DRAFT_MODEL == active_model_label("gpt-4o-mini")
    finally:
        set_active_backend(before)


def test_request_pins_entailment_to_the_drafting_model() -> None:
    ledger = _fixture_ledger()
    body = production_draft.build_request(
        ledger, conflicts=[], variance=[], model="bastiongpt-api-v2.0"
    )
    assert body.entailment_model == "bastiongpt-api-v2.0"
    assert body.skip_entailment is False
    assert body.data_class == "synthetic"


def test_sweep_drafts_through_production_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger_path, ledger = _write_ledger(tmp_path)
    stub = StubProvider(ledger)
    traces = tmp_path / "traces"
    coding = tmp_path / "coding"
    monkeypatch.setattr(run_writer_sweep, "_TRACES", traces)
    monkeypatch.setattr(run_writer_sweep, "_CODING", coding)
    monkeypatch.setattr(run_writer_sweep, "_N_RUNS", 2)
    monkeypatch.setattr(
        run_writer_sweep, "resolve_provider", lambda name: (stub, f"stub-{name}")
    )

    assert run_writer_sweep.main(["--provider", "openai", "--ledger", str(ledger_path)]) == 0

    (jsonl,) = traces.glob("sweep-*.jsonl")
    rows = [json.loads(line) for line in jsonl.read_text().splitlines() if line.strip()]
    assert [r["run_index"] for r in rows] == [1, 2]
    for row in rows:
        assert row["status"] == "ok"
        assert row["package"] == "history_draft_production"
        assert row["writer_module"] == "history_draft.py"
        assert row["provider"] == "openai"
        assert row["model"] == "stub-openai"
        assert row["trace_alignment_status"] == "production_align_prose_to_facts"
        assert row["voice_gate"]["checks"], "voice gates did not run"
        assert row["entailment"]["status"] == "run"
        assert row["entailment"]["statements"] > 0
        prose_blocks = [b for b in row["blocks"] if b["kind"] == "prose"]
        assert prose_blocks
        assert any(b["statements"] for b in prose_blocks)
        for block in prose_blocks:
            for stmt in block["statements"]:
                assert stmt["fact_ids"], stmt
                assert set(stmt["fact_ids"]) <= {f.id for f in ledger.facts}
        # panel_checks still read the record.
        names = {c.name for c in score_history_record(row)}
        assert names == {"no_dob_age_opener", "no_summarative_register"}
    assert "EntailmentJudgment" in stub.schemas
    assert "WriterSectionOutput" not in stub.schemas

    # The register judge's loader shape still yields block prose + labels.
    items = _judge_style_blocks(jsonl)
    assert items and all(i["block_label"] and i["prose"] for i in items)

    # backfill_scores still reads the JSONL and the workbook's fixed columns.
    assert automated_scores(jsonl)
    (xlsx,) = coding.glob("sweep-*.xlsx")
    wb = load_workbook(xlsx)
    blocks = wb["Blocks"]
    header = [c.value for c in blocks[1]]
    assert header[:10] == [
        "#", "trace_id", "fixture", "run", "block_label",
        "block_prose", "fact_ids", "YOUR NOTES", "PASS/FAIL", "YOUR LABEL",
    ]
    assert header[10] == "statements (quote → fact_ids)"
    assert blocks["G2"].value and blocks["G2"].value.startswith("f_")
    assert "→ f_" in (blocks["K2"].value or "")
    drafts = wb["Drafts"]
    assert [c.value for c in drafts[1]][11] == "status"
    assert drafts["L2"].value == "ok"
    blocks["I2"] = "pass"
    drafts["J2"] = "fail"
    wb.save(xlsx)
    names = {s.name for s in workbook_scores(xlsx)}
    assert names  # human columns still land where backfill reads them


def test_sweep_records_validation_failure_and_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger_path, _ledger = _write_ledger(tmp_path)

    class Refuses:
        def complete_structured(self, **_kwargs: Any) -> StructuredResult:
            raise ValueError("stub: unparseable draft")

    monkeypatch.setattr(run_writer_sweep, "_TRACES", tmp_path / "traces")
    monkeypatch.setattr(run_writer_sweep, "_CODING", tmp_path / "coding")
    monkeypatch.setattr(run_writer_sweep, "_N_RUNS", 2)
    monkeypatch.setattr(
        run_writer_sweep, "resolve_provider", lambda name: (Refuses(), "stub")
    )
    assert run_writer_sweep.main(["--ledger", str(ledger_path), "--skip-entailment"]) == 0
    (jsonl,) = (tmp_path / "traces").glob("sweep-*.jsonl")
    rows = [json.loads(line) for line in jsonl.read_text().splitlines() if line.strip()]
    assert [r["status"] for r in rows] == ["validation_failed", "validation_failed"]
    assert rows[0]["provider"] == "bastion"  # default backend unchanged
    assert _judge_style_blocks(jsonl) == []
    assert automated_scores(jsonl) == []


def test_full_ladder_drafts_through_production_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = _fixture_ledger()
    stub = StubProvider(ledger)
    source = ledger.sources[0].model_copy(update={"doc_class": "intake"})

    def fake_extract(provider: Any, **_kwargs: Any) -> tuple:
        return ledger, {source.id: 0}, 0, 0, [], []

    from evals.receipts.store import ReceiptStore

    # The ladder prints/records paths relative to the repo root.
    monkeypatch.setattr(run_full_ladder, "_WEEK1", tmp_path)
    monkeypatch.setattr(run_full_ladder, "_OUT_ROOT", tmp_path / "ladder")
    monkeypatch.setattr(run_full_ladder, "_extract_source", fake_extract)
    monkeypatch.setattr(
        run_full_ladder, "load_case_manifest", lambda _p: (ledger.child, [source], {})
    )
    monkeypatch.setattr(
        run_full_ladder, "ReceiptStore", lambda: ReceiptStore(root=tmp_path / "receipts")
    )
    monkeypatch.setattr(
        run_full_ladder, "resolve_provider", lambda name: (stub, f"stub-{name}")
    )

    assert run_full_ladder.main(["--provider", "openai"]) == 0

    (run_dir,) = (tmp_path / "ladder").glob("run-*")
    record = json.loads((run_dir / "draft_record.json").read_text())
    assert record["writer_module"] == "history_draft.py"
    assert record["model"] == "stub-openai"
    assert record["voice_gate"]["checks"]
    assert any(b["statements"] for b in record["blocks"])
    manifest = json.loads((run_dir / "manifest.json").read_text())
    assert manifest["writer_module"] == "history_draft.py"
    assert manifest["draft_call_count"] >= 1
    assert manifest["entailment_call_count"] >= 1
    assert manifest["skip_entailment"] is False
    assert "prose→trace alignment not run" not in (run_dir / "assembled.md").read_text()
    assert list((run_dir / "sections").glob("*.json"))
    calls = json.loads((run_dir / "draft_calls.json").read_text())
    assert {c["schema"] for c in calls} == {"ModelDraftOutput", "EntailmentJudgment"}
    assert all(c["messages_sha256"] for c in calls if c["schema"] == "ModelDraftOutput")


def test_history_writer_is_fenced_to_the_diagnostic_ladder() -> None:
    """Only the fenced ladder may import the diagnostic writer from eval code."""

    allowed = {_DIR / "evals" / "history" / "run_writer_ladder.py"}
    offenders = []
    for path in (_DIR / "evals").rglob("*.py"):
        if path in allowed:
            continue
        src = path.read_text(encoding="utf-8")
        if "from history_writer import" in src or "import history_writer" in src:
            offenders.append(str(path.relative_to(_DIR)))
    assert offenders == [], offenders


def test_writer_ladder_refuses_without_diagnostic_flag(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from evals.history import run_writer_ladder

    assert run_writer_ladder.main(["--provider", "openai"]) == 2
    assert "--diagnostic-writer" in capsys.readouterr().err
    src = Path(run_writer_ladder.__file__).read_text(encoding="utf-8")
    assert '"headline_eligible": HEADLINE_ELIGIBLE' in src
