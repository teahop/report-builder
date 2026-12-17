"""Outputs of a real-case History eval run: the grading workbook and the text-free summary.

Two very different artifacts, kept in one module so their contract sits together:

``grading.xlsx`` (stays on the clinician's machine, in the case's run folder)
    Every drafted block with its text, the judge verdicts if judges ran, and
    empty grade columns for TJ and Molly (pass / fail / n.a. drop-downs, plus
    notes). The golden final report is on its own sheet for reference.

``summary.json`` (the only thing meant to leave the machine)
    Built from a whitelist of counts, rates, check/criterion ids and hashes.
    It never copies a string from a draft, a quote, a rationale, a note, a
    label or a name; ``assert_text_free`` re-checks the result before writing.
    Judge TPR/TNR are computed against each human grader's column, with
    *fail* as the positive class (a judge's job is to catch failures).
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Iterable

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.datavalidation import DataValidation

GRADERS = ("TJ", "Molly")
GRADE_VALUES = ("pass", "fail", "n.a.")
OVERALL_CRITERION = "overall"
JUDGE_PREFIX = "judge · "
GRADE_SEP = " · "
EXCEL_CELL_LIMIT = 32_000
SUMMARY_SCHEMA = "real_case_summary/1"

_HEADER_FILL = PatternFill("solid", fgColor="DDE7F0")
_GRADE_FILL = PatternFill("solid", fgColor="FFF6D5")
_WRAP = Alignment(wrap_text=True, vertical="top")


# --- block text -------------------------------------------------------------


def block_text(block: dict[str, Any]) -> str:
    """Prose, or a table rendered as `` | ``-joined rows."""

    if block.get("prose"):
        return str(block["prose"])
    table = block.get("table") or {}
    if not table:
        return ""
    lines = [str(table.get("title") or ""), " | ".join(table.get("columns") or [])]
    for row in table.get("rows") or []:
        lines.append(" | ".join(str((cell or {}).get("text") or "") for cell in row))
    return "\n".join(line for line in lines if line)


def block_ref(run_index: int, block_index: int) -> str:
    return f"r{run_index + 1}-b{block_index + 1:02d}"


def _chunks(text: str, limit: int = EXCEL_CELL_LIMIT) -> list[str]:
    """Paragraph rows short enough for an Excel cell."""

    out: list[str] = []
    for para in re.split(r"\n\s*\n", text or ""):
        para = para.strip()
        while len(para) > limit:
            out.append(para[:limit])
            para = para[limit:]
        if para:
            out.append(para)
    return out


# --- workbook ---------------------------------------------------------------


def _criteria_ids(criteria: list[dict[str, Any]]) -> list[str]:
    return [c["id"] for c in criteria] or [OVERALL_CRITERION]


def write_grading_workbook(
    path: Path,
    *,
    case_ref: str,
    records: list[dict[str, Any]],
    judge_rows: list[dict[str, Any]],
    criteria: list[dict[str, Any]],
    golden_text: str | None,
) -> Path:
    criterion_ids = _criteria_ids(criteria)
    judged = {c["id"] for c in criteria}
    verdicts = {
        (row["block_ref"], row["criterion_id"]): row for row in judge_rows if row.get("block_ref")
    }

    wb = Workbook()
    readme = wb.active
    readme.title = "Read me"
    for line in (
        [f"Case {case_ref} — History draft grading"],
        [""],
        ["Grade each block in the yellow columns: pass, fail, or n.a. (drop-down)."],
        ["TJ and Molly grade independently; do not look at each other's column first."],
        ["Judge columns (if any) are the model judge's verdict; grade without relying on them."],
        ["Criteria:"],
        *[[f"  {c['id']}: {c.get('description') or ''}"] for c in criteria],
        *([[f"  {OVERALL_CRITERION}: overall acceptability of the block"]] if not criteria else []),
        [""],
        ["This workbook contains case text. It stays on this computer."],
        ["Only summary.json (counts and hashes, no text) is meant to leave it."],
    ):
        readme.append(line)
    readme.column_dimensions["A"].width = 110

    ws = wb.create_sheet("Blocks")
    header = ["block", "run", "section", "block label", "kind", "text"]
    for cid in criterion_ids:
        if cid in judged:
            header += [f"{JUDGE_PREFIX}{cid}", f"judge quote · {cid}", f"judge rationale · {cid}"]
        header += [f"{g}{GRADE_SEP}{cid}" for g in GRADERS]
    header += [f"{g} notes" for g in GRADERS]
    ws.append(header)
    for cell in ws[1]:
        cell.font = Font(bold=True)
        cell.fill = _GRADE_FILL if any(cell.value.startswith(g + GRADE_SEP) for g in GRADERS) else _HEADER_FILL
        cell.alignment = _WRAP

    dv = DataValidation(type="list", formula1='"' + ",".join(GRADE_VALUES) + '"', allow_blank=True)
    ws.add_data_validation(dv)
    for record in records:
        run_index = int(record.get("run_index", 0))
        for b_index, block in enumerate(record.get("blocks") or []):
            ref = block_ref(run_index, b_index)
            row: list[Any] = [
                ref,
                run_index + 1,
                block.get("section_label") or block.get("section_key"),
                block.get("block_label"),
                block.get("kind"),
                block_text(block)[:EXCEL_CELL_LIMIT],
            ]
            for cid in criterion_ids:
                if cid in judged:
                    v = verdicts.get((ref, cid)) or {}
                    row += [v.get("verdict") or v.get("error_kind") or "", v.get("quote") or "", v.get("rationale") or ""]
                row += [""] * len(GRADERS)
            row += [""] * len(GRADERS)
            ws.append(row)
    n_rows = ws.max_row
    for col_index, name in enumerate(header, start=1):
        letter = ws.cell(row=1, column=col_index).column_letter
        if any(name.startswith(g + GRADE_SEP) for g in GRADERS):
            if n_rows > 1:
                dv.add(f"{letter}2:{letter}{n_rows}")
            ws.column_dimensions[letter].width = 11
        elif name == "text":
            ws.column_dimensions[letter].width = 80
        elif name.startswith("judge rationale") or name.endswith("notes"):
            ws.column_dimensions[letter].width = 40
        else:
            ws.column_dimensions[letter].width = 16
    for row in ws.iter_rows(min_row=2):
        for cell in row:
            cell.alignment = _WRAP
    ws.freeze_panes = "G2"

    drafts = wb.create_sheet("Drafts")
    drafts.append(["run", "assembled draft (paragraphs)"])
    for record in records:
        for para in _chunks(record.get("rendered_prose") or ""):
            drafts.append([int(record.get("run_index", 0)) + 1, para])
    drafts.column_dimensions["B"].width = 120

    gold = wb.create_sheet("Golden")
    gold.append(["Molly's completed final report (reference)"])
    if golden_text:
        for para in _chunks(golden_text):
            gold.append([para])
    else:
        gold.append(["(no golden report added for this case)"])
    gold.column_dimensions["A"].width = 120
    for sheet in (drafts, gold):
        for row in sheet.iter_rows(min_row=2):
            for cell in row:
                cell.alignment = _WRAP

    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(str(path))
    return path


def read_grades(path: Path) -> dict[str, dict[tuple[str, str], str]]:
    """{grader: {(block_ref, criterion_id): grade}} from a graded workbook."""

    wb = load_workbook(str(path), read_only=True, data_only=True)
    ws = wb["Blocks"]
    rows = ws.iter_rows(values_only=True)
    header = [str(h or "") for h in next(rows)]
    columns: list[tuple[int, str, str]] = []
    for index, name in enumerate(header):
        for grader in GRADERS:
            prefix = grader + GRADE_SEP
            if name.startswith(prefix):
                columns.append((index, grader, name[len(prefix):]))
    grades: dict[str, dict[tuple[str, str], str]] = {g: {} for g in GRADERS}
    for row in rows:
        ref = row[0]
        if not ref:
            continue
        for index, grader, cid in columns:
            value = normalize_grade(row[index] if index < len(row) else None)
            if value:
                grades[grader][(str(ref), cid)] = value
    wb.close()
    return grades


def normalize_grade(value: Any) -> str | None:
    if value is None:
        return None
    key = str(value).strip().lower()
    return {
        "pass": "pass", "p": "pass", "fail": "fail", "f": "fail",
        "n.a.": "n.a.", "na": "n.a.", "n/a": "n.a.", "n.a": "n.a.",
    }.get(key)


# --- summary ---------------------------------------------------------------


def case_ref_for(case_id: str) -> str:
    """Opaque case number for the summary: not the case id (Langfuse session)."""

    return "c" + hashlib.sha256(("real-case:" + case_id).encode()).hexdigest()[:10]


def _counts(values: Iterable[str | None]) -> dict[str, int]:
    out = {"pass": 0, "fail": 0, "n.a.": 0, "error": 0}
    for value in values:
        out[value if value in out else "error"] += 1
    return out


def confusion(human: dict[str, str], judge: dict[str, str]) -> dict[str, Any]:
    """Judge vs one human; positive class = fail. n.a. on either side is excluded."""

    keys = [k for k in judge if k in human and human[k] in {"pass", "fail"} and judge[k] in {"pass", "fail"}]
    tp = sum(human[k] == "fail" and judge[k] == "fail" for k in keys)
    fn = sum(human[k] == "fail" and judge[k] == "pass" for k in keys)
    tn = sum(human[k] == "pass" and judge[k] == "pass" for k in keys)
    fp = sum(human[k] == "pass" and judge[k] == "fail" for k in keys)
    return {
        "n": len(keys),
        "tp": tp, "fn": fn, "tn": tn, "fp": fp,
        "tpr": round(tp / (tp + fn), 4) if tp + fn else None,
        "tnr": round(tn / (tn + fp), 4) if tn + fp else None,
    }


def agreement(a: dict[str, str], b: dict[str, str]) -> dict[str, Any]:
    keys = [k for k in a if k in b]
    same = sum(a[k] == b[k] for k in keys)
    return {"n": len(keys), "agree": same, "rate": round(same / len(keys), 4) if keys else None}


def build_summary(
    *,
    case_id: str,
    manifest: dict[str, Any],
    records: list[dict[str, Any]],
    judge_rows: list[dict[str, Any]],
    grades: dict[str, dict[tuple[str, str], str]] | None,
) -> dict[str, Any]:
    """Counts, rates, ids and hashes only. Every string comes from code or a hash."""

    voice: dict[str, list[str | None]] = {}
    panel: dict[str, list[str | None]] = {}
    for record in records:
        for check in (record.get("voice_gate") or {}).get("checks") or []:
            rid = str(check.get("id"))
            result = check.get("result")
            voice.setdefault(rid, []).append("n.a." if result == "not_applicable" else result)
        for check in record.get("panel_checks") or []:
            panel.setdefault(str(check["name"]), []).append("pass" if check["passed"] else "fail")

    by_criterion: dict[str, dict[str, str]] = {}
    for row in judge_rows:
        cid = str(row.get("criterion_id"))
        by_criterion.setdefault(cid, {})[str(row.get("block_ref"))] = row.get("verdict") or "error"

    grades = grades or {g: {} for g in GRADERS}
    criteria_ids = sorted(
        set(by_criterion) | {cid for g in grades.values() for (_ref, cid) in g}
    )
    criteria: dict[str, Any] = {}
    for cid in criteria_ids:
        judge = by_criterion.get(cid, {})
        human = {g: {ref: v for (ref, c), v in grades.get(g, {}).items() if c == cid} for g in GRADERS}
        entry: dict[str, Any] = {
            "judge_verdicts": _counts(judge.values()) if judge else None,
            "human_grades": {g: _counts(human[g].values()) for g in GRADERS},
            "judge_vs_human": {g: confusion(human[g], judge) for g in GRADERS} if judge else None,
            "human_agreement": agreement(human[GRADERS[0]], human[GRADERS[1]]),
        }
        prompt_shas = sorted({str(r.get("prompt_sha")) for r in judge_rows if r.get("criterion_id") == cid and r.get("prompt_sha")})
        entry["judge_system_sha"] = sorted(
            {str(r.get("system_sha")) for r in judge_rows if r.get("criterion_id") == cid and r.get("system_sha")}
        )
        entry["judge_prompt_count"] = len(prompt_shas)
        criteria[cid] = entry

    blocks = [b for r in records for b in r.get("blocks") or []]
    summary = {
        "schema": SUMMARY_SCHEMA,
        "case_ref": case_ref_for(case_id),
        "run_ref": manifest.get("run_ref"),
        "build": manifest.get("build"),
        "backend": manifest.get("backend"),
        "api_version": manifest.get("api_version"),
        "models": manifest.get("models"),
        "temperatures": manifest.get("temperatures"),
        "shas": manifest.get("shas"),
        "counts": {
            "sources_used": manifest.get("counts", {}).get("sources_used"),
            "sources_failed": manifest.get("counts", {}).get("sources_failed"),
            "facts": manifest.get("counts", {}).get("facts"),
            "runs": len(records),
            "runs_ok": sum(1 for r in records if r.get("status") == "ok"),
            "blocks": len(blocks),
            "prose_blocks": sum(1 for b in blocks if b.get("prose")),
            "table_blocks": sum(1 for b in blocks if not b.get("prose")),
            "entailment_failures": sum(len((r.get("entailment") or {}).get("failures") or []) for r in records),
            "unanchored_quotes": sum(len(r.get("unanchored_quotes") or []) for r in records),
            "golden_present": bool(manifest.get("golden_present")),
        },
        "voice_gates": {rid: _counts(v) for rid, v in sorted(voice.items())},
        "panel_checks": {name: _counts(v) for name, v in sorted(panel.items())},
        "criteria": criteria,
    }
    assert_text_free(summary)
    return summary


_SAFE_STRING = re.compile(r"^[A-Za-z0-9._:+\-/ ·]{0,80}$")


def assert_text_free(obj: Any, path: str = "$") -> None:
    """Every key and string value must be short and id-shaped. Raises on anything else."""

    if isinstance(obj, dict):
        for key, value in obj.items():
            if not isinstance(key, str) or not _SAFE_STRING.fullmatch(key) or len(key.split()) > 3:
                raise ValueError(f"summary key not id-shaped at {path}: {key!r}"[:120])
            assert_text_free(value, f"{path}.{key}")
    elif isinstance(obj, list):
        for index, value in enumerate(obj):
            assert_text_free(value, f"{path}[{index}]")
    elif isinstance(obj, str):
        if not _SAFE_STRING.fullmatch(obj) or len(obj.split()) > 3:
            raise ValueError(f"summary string not id-shaped at {path}")
    elif obj is not None and not isinstance(obj, (int, float, bool)):
        raise ValueError(f"summary value of type {type(obj).__name__} at {path}")


def write_summary(path: Path, summary: dict[str, Any]) -> Path:
    assert_text_free(summary)
    path.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path
