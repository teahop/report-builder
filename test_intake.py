"""Real-case intake CLI — local reading, gate, opaque ids, confirm rules.

Synthetic files only (built here from in-repo anonymized fixture text). The
classifier is a stub; no model call is made.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import profile as profile_mod
from intake import (
    IntakeError,
    IntakeRefused,
    confirm_rows,
    create_case,
    load_case_sources,
    main as intake_main,
    set_row,
)
from intake_read import read_document
from provider import StructuredResult
from schemas import IngestSuggestion

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "fixture_001"
TODAY = "2026-12-17"


def _fixture_text(doc_id: str) -> str:
    data = json.loads((FIXTURE_DIR / f"{doc_id}.json").read_text(encoding="utf-8"))
    return data["sources"][0]["content"]


def _pdf_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def write_pdf(path: Path, pages: list[list[str]]) -> None:
    """Minimal valid PDF: one Helvetica text stream per page (empty list = image-only page)."""

    objects: list[bytes] = []
    kids = []
    page_objs: list[tuple[int, int]] = []
    n_pages = len(pages)
    font_id = 3 + 2 * n_pages
    for i, lines in enumerate(pages):
        page_id = 3 + 2 * i
        content_id = page_id + 1
        kids.append(f"{page_id} 0 R")
        page_objs.append((page_id, content_id))
    objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objects.append(f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {n_pages} >>".encode())
    for (page_id, content_id), lines in zip(page_objs, pages):
        objects.append(
            (
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                f"/Resources << /Font << /F1 {font_id} 0 R >> >> /Contents {content_id} 0 R >>"
            ).encode()
        )
        ops = ["BT", "/F1 11 Tf", "14 TL", "50 740 Td"]
        for line in lines:
            ops.append(f"({_pdf_escape(line)}) Tj T*")
        ops.append("ET")
        stream = "\n".join(ops).encode("latin-1", "replace") if lines else b""
        objects.append(
            b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream"
        )
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")

    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for index, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{index} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    path.write_bytes(bytes(out))


def write_docx(path: Path, paragraphs: list[str], table: list[list[str]] | None = None) -> None:
    from docx import Document

    doc = Document()
    for text in paragraphs:
        doc.add_paragraph(text)
    if table:
        t = doc.add_table(rows=len(table), cols=len(table[0]))
        for r, row in enumerate(table):
            for c, value in enumerate(row):
                t.cell(r, c).text = value
    doc.add_paragraph("After the table.")
    doc.save(str(path))


class StubClassifier:
    backend = "bastion"

    def __init__(self, date: str = "2024-10-02", fail_on: str | None = None) -> None:
        self.calls: list[str] = []
        self.date = date
        self.fail_on = fail_on

    def complete_structured(self, *, user: str, **_: object) -> StructuredResult:
        self.calls.append(user)
        if self.fail_on and self.fail_on in user:
            raise RuntimeError("stub classifier failure")
        date = TODAY if "NO DATE HERE" in user else self.date
        return StructuredResult(
            data=IngestSuggestion(
                source_type="parent",
                source_date=date,
                label="Parent intake",
                doc_class="narrative",
            ),
            total_tokens=10,
            prompt_tokens=8,
            completion_tokens=2,
            provider="bastion",
        )


@pytest.fixture()
def production_bastion(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APP_PROFILE", "production")
    profile_mod.set_active_backend("bastion")
    yield
    profile_mod.set_active_backend("openai")


@pytest.fixture()
def case_folder(tmp_path: Path) -> Path:
    folder = tmp_path / "Smith, Jane - intake files"  # PHI-shaped names on purpose
    folder.mkdir()
    write_docx(
        folder / "Jane Smith parent questionnaire.docx",
        _fixture_text("doc_13").splitlines()[:40],
        table=[["Milestone", "Age"], ["Walked", "12 months"]],
    )
    write_pdf(
        folder / "Jane Smith IEP 2024.pdf",
        [
            ["Individualized Education Program", "Student reads below grade level."],
            ["Services: specialized reading instruction 3x weekly.", "Accommodations listed."],
        ],
    )
    write_pdf(folder / "scanned intake.pdf", [[], []])
    (folder / "notes.txt").write_text("NO DATE HERE\nMother reports early speech delay.\n")
    (folder / "notes copy.txt").write_text("NO DATE HERE\nMother reports early speech delay.\n")
    (folder / "broken.docx").write_bytes(b"not a zip at all")
    (folder / "old format.doc").write_bytes(b"\xd0\xcf\x11\xe0 legacy")
    (folder / ".DS_Store").write_bytes(b"junk")
    return folder


# --- reading ---------------------------------------------------------------


def test_docx_reads_paragraphs_and_tables_in_order(tmp_path: Path) -> None:
    path = tmp_path / "a.docx"
    write_docx(path, ["First paragraph."], table=[["Milestone", "Age"], ["Walked", "12 months"]])
    result = read_document(path)
    assert result.warnings == []
    assert result.text.index("First paragraph.") < result.text.index("Walked | 12 months")
    assert result.text.index("Walked | 12 months") < result.text.index("After the table.")


def test_pdf_text_and_page_count(tmp_path: Path) -> None:
    path = tmp_path / "a.pdf"
    write_pdf(path, [["Student reads below grade level in second grade."], ["Page two text here, readable."]])
    result = read_document(path)
    assert result.page_count == 2
    assert "reads below grade level" in result.text
    assert "Page two text" in result.text
    assert not result.needs_attention


def test_image_only_pdf_is_flagged_not_raised(tmp_path: Path) -> None:
    path = tmp_path / "scan.pdf"
    write_pdf(path, [[], [], []])
    result = read_document(path)
    assert result.page_count == 3
    assert result.warnings == ["no_readable_text"]
    assert result.needs_attention
    assert "scan" in result.reasons()[0]


def test_corrupt_and_unsupported_files_are_flagged(tmp_path: Path) -> None:
    bad = tmp_path / "bad.docx"
    bad.write_bytes(b"garbage")
    assert read_document(bad).warnings == ["unreadable_file"]
    bad_pdf = tmp_path / "bad.pdf"
    bad_pdf.write_bytes(b"%PDF-1.4 truncated")
    assert read_document(bad_pdf).needs_attention
    legacy = tmp_path / "x.doc"
    legacy.write_bytes(b"x")
    assert read_document(legacy).warnings == ["unsupported_type"]
    empty = tmp_path / "e.txt"
    empty.write_text("")
    assert read_document(empty).warnings == ["empty_file"]


# --- gate ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("app_profile", "expected"),
    [("demo", "profile is not production"), ("", "profile is not production")],
)
def test_intake_refuses_outside_production(
    monkeypatch: pytest.MonkeyPatch, case_folder: Path, app_profile: str, expected: str
) -> None:
    monkeypatch.setenv("APP_PROFILE", app_profile)
    stub = StubClassifier()
    with pytest.raises(IntakeRefused, match=expected):
        create_case(case_folder, dob="2015-01-01", evaluation_date="2026-11-01", provider=stub)
    assert stub.calls == []
    profile_mod.set_active_backend("openai")


def test_cli_exit_code_on_refusal(monkeypatch: pytest.MonkeyPatch, case_folder: Path, capsys) -> None:
    monkeypatch.setenv("APP_PROFILE", "demo")
    code = intake_main(["new", str(case_folder), "--dob", "2015-01-01", "--eval-date", "2026-11-01"])
    assert code == 3
    assert "Restricted data refused" in capsys.readouterr().err
    profile_mod.set_active_backend("openai")


# --- full intake -----------------------------------------------------------


def test_create_case_opaque_ids_flags_and_no_phi_at_rest(
    production_bastion: None, case_folder: Path
) -> None:
    stub = StubClassifier()
    case = create_case(
        case_folder,
        dob="2015-01-01",
        evaluation_date="2026-11-01",
        label="case A",
        provider=stub,
        today=TODAY,
        echo=lambda *_: None,
    )
    rows = {r["original_name"]: r for r in case["files"]}
    # duplicates skipped, hidden files ignored
    assert ".DS_Store" not in rows
    assert sum(name.startswith("notes") for name in rows) == 1
    # opaque ids, never filenames
    assert sorted(r["id"] for r in case["files"]) == [f"src_{i:03d}" for i in range(1, 7)]
    assert case["case_id"].startswith("case-") and "Smith" not in case["case_id"]
    # flags
    assert rows["scanned intake.pdf"]["warnings"] == ["no_readable_text"]
    assert rows["broken.docx"]["state"] == "needs_attention"
    assert rows["old format.doc"]["warnings"] == ["unsupported_type"]
    note = next(r for name, r in rows.items() if name.startswith("notes"))
    assert note["classification"]["date_not_found"] is True
    # only readable files were classified
    assert len(stub.calls) == 3
    # nothing confirmed yet; case folder outside the repo; no text, no name
    assert not any(r["confirmed"] for r in case["files"])
    from case_store import case_dir

    folder = case_dir(case["case_id"])
    raw = (folder / "case.json").read_text(encoding="utf-8")
    assert "speech delay" not in raw and "below grade level" not in raw
    assert sorted(p.name for p in folder.iterdir()) == ["case.json"]
    assert Path(__file__).resolve().parent not in folder.parents


def test_confirm_all_refuses_date_not_found_and_flagged_rows(
    production_bastion: None, case_folder: Path
) -> None:
    case = create_case(
        case_folder, dob="2015-01-01", evaluation_date="2026-11-01",
        provider=StubClassifier(), today=TODAY, echo=lambda *_: None,
    )
    cid = case["case_id"]
    done = confirm_rows(cid)
    assert len(done) == 2  # docx + IEP pdf
    with pytest.raises(IntakeError, match="unconfirmed sources"):
        load_case_sources(cid)
    note_id = next(r["id"] for r in case["files"] if r["original_name"].startswith("notes"))
    with pytest.raises(IntakeError, match="date_not_found"):
        confirm_rows(cid, [note_id])
    set_row(cid, note_id, source_date="2025-02-03")
    for row in case["files"]:
        if row["needs_attention"]:
            set_row(cid, row["id"], skip=True)
    _case, sources = load_case_sources(cid)
    assert [s.id for s in sources] == sorted(s.id for s in sources)
    assert {s.date for s in sources} >= {"2025-02-03"}
    joined = " ".join(s.content for s in sources)
    assert "Walked | 12 months" in joined and "specialized reading" in joined


def test_changed_original_is_refused(production_bastion: None, case_folder: Path) -> None:
    case = create_case(
        case_folder, dob="2015-01-01", evaluation_date="2026-11-01",
        provider=StubClassifier(), today=TODAY, echo=lambda *_: None,
    )
    cid = case["case_id"]
    for row in case["files"]:
        if row["needs_attention"] or (row.get("classification") or {}).get("date_not_found"):
            set_row(cid, row["id"], skip=True)
    confirm_rows(cid)
    target = next(r for r in case["files"] if r["original_name"].endswith("IEP 2024.pdf"))
    write_pdf(Path(target["original_path"]), [["Edited after intake, different text now."]])
    with pytest.raises(IntakeError, match="changed since intake"):
        load_case_sources(cid)


def test_one_failed_classification_does_not_stop_the_batch(
    production_bastion: None, case_folder: Path
) -> None:
    case = create_case(
        case_folder, dob="2015-01-01", evaluation_date="2026-11-01",
        provider=StubClassifier(fail_on="Individualized Education Program"),
        today=TODAY, echo=lambda *_: None,
    )
    states = sorted(r["state"] for r in case["files"])
    assert states.count("failed") == 1
    assert states.count("ready") == 2


def test_bad_dates_rejected(production_bastion: None, case_folder: Path) -> None:
    with pytest.raises(IntakeError):
        create_case(case_folder, dob="2026-12-01", evaluation_date="2026-11-01", provider=StubClassifier())


def test_case_store_refuses_git_checkout(monkeypatch: pytest.MonkeyPatch) -> None:
    from case_store import CaseStoreError, case_store_root

    monkeypatch.setenv("CASE_STORE_DIR", str(Path(__file__).resolve().parent / "cases"))
    with pytest.raises(CaseStoreError, match="Git checkout"):
        case_store_root()
    monkeypatch.setenv("CASE_STORE_DIR", "/Users/x/Library/Mobile Documents/com~apple~CloudDocs/cases")
    with pytest.raises(CaseStoreError, match="cloud-synced"):
        case_store_root()
