"""Package filter: what may and may not ship to the clinician's machine."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "build_package", Path(__file__).resolve().parent / "packaging" / "build_package.py"
)
build_package = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(build_package)  # type: ignore[union-attr]


@pytest.mark.parametrize(
    "path",
    [
        "data/restricted/x.txt",
        "fixtures/fixture_001/doc_01.json",
        "evals/cache/fixture_001_ledger.json",
        "evals/history/diagnostic_ladder/run-1/ledger.json",
        "evals/history/baseline_coded.json",
        "evals/judge/results/dev.jsonl",
        "evals/judge/register_labels.xlsx",
        "evals/judge/register_label_manifest.json",
        "evals/receipts/store/a.json",
        "test_intake.py",
        "evals/referral/test_acceptance_source_only.py",
        "conftest.py",
        ".env",
        ".env.production",
        ".env.example",
        ".claude/settings.json",
    ],
)
def test_excluded(path: str) -> None:
    assert build_package.excluded(path)


@pytest.mark.parametrize(
    "path",
    [
        ".env.production.example",
        "intake.py",
        "voice_store.json",
        "evals/judge/judge_client.py",
        "evals/history/production_draft.py",
        "evals/history/run_real_case_eval.py",
        "static/operator/index.html",
        "history_structures/provisional_tj_v1.json",
    ],
)
def test_kept(path: str) -> None:
    assert not build_package.excluded(path)
