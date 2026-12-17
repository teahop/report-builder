# Report Builder — real-case History evals on Molly's Mac

For TJ. This folder runs the History pipeline on Molly's real cases with BastionGPT only (BAA). It is built from a tagged commit (`BUILD_INFO.json`). It contains no fixtures, no eval artifacts, no tests and no data.

## Install (once)

1. Unzip anywhere **outside** iCloud Drive, Dropbox or OneDrive. `~/ReportBuilder/` is a good place.
2. Double-click **`setup-production.command`**. It needs Python 3.11 or newer (from python.org). It creates `.venv` and installs the packages. If macOS blocks it, right-click → Open.
3. Put **`.env.production`** in this folder by hand. Start from `.env.production.example`: the Bastion key and the Langfuse **HIPAA project** keys. Never copy it anywhere else, and never put an OpenAI key in it.
4. Optional: set `CASE_STORE_DIR` in `.env.production`. The default is `~/ReportBuilderCases`. The tools refuse a folder inside a Git checkout or a cloud-synced folder.

## Run a case

Double-click **`run-eval.command`**. It always runs as PRODUCTION · Bastion and refuses anything else. Menu:

| # | Step | Notes |
|---|---|---|
| 1 | New case from a folder | Drag in the case folder. Enter DOB, evaluation date and a short label with no names (e.g. "case A"). Each file is read on this Mac and classified on Bastion. Files get opaque ids (`src_001…`) and the case gets a random `case-…` id. |
| 3, 4, 5 | Review / correct / confirm | Nothing runs until every file is confirmed or skipped. Rows flagged `date_not_found`, `no_readable_text` (a scan), `unreadable_file` or `unsupported_type` must be fixed or skipped one at a time with option 4. |
| 6 | Add the golden report | Molly's completed final report. It goes to `<case>/golden/` and is **never** a source. If it is in the case folder, skip its row first. |
| 7 | Run the History eval | Asks for the child's name (not saved to `case.json`). Steps: extract → ledger → production History draft → judges, if you give a criteria file. A source that fails extraction is recorded and the run continues. To redraft without re-extracting, reuse an earlier run's ledger. |
| 8 | Export summary | After grading: writes `summary.json`, which holds only counts, pass/fail, judge TPR/TNR against TJ and against Molly, model labels, shas and an opaque case number. |
| 9 | Delete a case | Removes the case folder **and** every Langfuse trace for the case id. Irreversible. You type the case id to confirm. |

Each run writes `~/ReportBuilderCases/<case>/run-<time>/`:
- `ledger.json`
- `draft_records.jsonl`
- `judges.jsonl`
- `manifest.json` (backend, API version, models, temperatures, prompt/policy/voice-store shas, build tag)
- **`grading.xlsx`**

## Grading

Open `grading.xlsx`:
- **Blocks**: one row per drafted block with its text and the judge verdicts, if any. TJ and Molly each fill their own yellow columns (pass / fail / n.a.) **independently**. Notes go in the notes columns.
- **Golden**: Molly's final report, for reference.

Then run menu 8.

## What may leave this Mac

**Only `summary.json`.** Everything else in the case folder holds case text: ledger, drafts, workbook, golden report. That stays on this Mac until menu 9 is run (Molly agreed to keep eval artifacts for the eval period). PHI leaves this Mac only to BastionGPT and the Langfuse HIPAA project.

## Judge criteria

None ship with this package. Pass a JSON file at menu 7:

```json
{"criteria": [{"id": "register.summarative", "description": "…", "system": "<judge prompt>",
               "user_template": "{section_label} — {block_label}\n\n{text}"}]}
```

Placeholders: `{text}`, `{block_label}`, `{section_label}`, `{section_key}`, `{kind}`. Each verdict records the backend, API version, prompt sha and temperature.

## Command line (same steps)

```bash
export APP_PROFILE=production; source .venv/bin/activate
python intake.py new <folder> --dob YYYY-MM-DD --eval-date YYYY-MM-DD --label "case A" [--golden <final report>]
python intake.py show|confirm --all|set|golden|list …
python evals/history/run_real_case_eval.py <case_id> [--runs N] [--criteria FILE] [--ledger-from run-…] [--skip-entailment]
python evals/history/export_summary.py <case_id> [--run run-…]
python case_purge.py <case_id>
```
