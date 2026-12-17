#!/bin/bash
# Double-click to run real-case History evals on this machine (production profile,
# BastionGPT only). Case files are written to $CASE_STORE_DIR (default
# ~/ReportBuilderCases), never into this folder.
set -uo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"

if [ ! -x .venv/bin/python ]; then
  echo "Not set up yet. Double-click setup-production.command first."
  read -r -p "Press Return to close." _
  exit 1
fi
if [ ! -f .env.production ]; then
  echo "Missing .env.production. Copy .env.production.example and fill in the keys."
  read -r -p "Press Return to close." _
  exit 1
fi

export APP_PROFILE=production
PY="$DIR/.venv/bin/python"

ask() {  # ask "Prompt" → value in REPLY (trailing spaces / quotes from drag-and-drop removed)
  read -r -p "$1: " REPLY
  REPLY="${REPLY%"${REPLY##*[![:space:]]}"}"
  REPLY="${REPLY#\'}"; REPLY="${REPLY%\'}"
  REPLY="${REPLY//\\ / }"
}

while true; do
  echo
  echo "Report Builder — real-case evals (PRODUCTION · Bastion)"
  echo "  1) New case from a folder of files"
  echo "  2) List cases"
  echo "  3) Show a case's file table"
  echo "  4) Correct one file (type / date / label / class / skip)"
  echo "  5) Confirm all files that can be bulk-confirmed"
  echo "  6) Add the completed final report (golden) to a case"
  echo "  7) Run the History eval for a case"
  echo "  8) Export the text-free summary of a graded run"
  echo "  9) Delete a case (files on this Mac + Langfuse traces)"
  echo "  q) Quit"
  read -r -p "> " choice
  case "$choice" in
    1)
      ask "Drag the case folder here, then press Return"; folder="$REPLY"
      ask "Child's date of birth (YYYY-MM-DD)"; dob="$REPLY"
      ask "Evaluation date (YYYY-MM-DD)"; evald="$REPLY"
      ask "Short label, no names (e.g. case A)"; label="$REPLY"
      "$PY" intake.py new "$folder" --dob "$dob" --eval-date "$evald" --label "$label"
      ;;
    2) "$PY" intake.py list ;;
    3) ask "Case id"; "$PY" intake.py show "$REPLY" ;;
    4)
      ask "Case id"; cid="$REPLY"
      ask "File id (e.g. src_004)"; sid="$REPLY"
      echo "Leave blank to keep. Types: assessment school parent teacher observation prior_eval other"
      args=()
      ask "Type"; [ -n "$REPLY" ] && args+=(--type "$REPLY")
      ask "Date (YYYY-MM-DD)"; [ -n "$REPLY" ] && args+=(--date "$REPLY")
      ask "Label"; [ -n "$REPLY" ] && args+=(--label "$REPLY")
      ask "Class (narrative / score_report)"; [ -n "$REPLY" ] && args+=(--class "$REPLY")
      ask "Skip this file? (y/N)"; [ "$REPLY" = "y" ] && args+=(--skip)
      "$PY" intake.py set "$cid" "$sid" ${args[@]+"${args[@]}"}
      ;;
    5) ask "Case id"; "$PY" intake.py confirm "$REPLY" --all ;;
    6)
      ask "Case id"; cid="$REPLY"
      ask "Drag the final report file here, then press Return"
      "$PY" intake.py golden "$cid" "$REPLY"
      ;;
    7)
      ask "Case id"; cid="$REPLY"
      args=()
      ask "Number of draft runs [1]"; [ -n "$REPLY" ] && args+=(--runs "$REPLY")
      ask "Judge criteria file (drag here, or leave blank for none)"; [ -n "$REPLY" ] && args+=(--criteria "$REPLY")
      ask "Reuse the ledger from an earlier run folder (e.g. run-2026…; blank = extract again)"
      [ -n "$REPLY" ] && args+=(--ledger-from "$REPLY")
      "$PY" evals/history/run_real_case_eval.py "$cid" ${args[@]+"${args[@]}"}
      ;;
    8)
      ask "Case id"; cid="$REPLY"
      ask "Run folder (blank = newest)"
      if [ -n "$REPLY" ]; then
        "$PY" evals/history/export_summary.py "$cid" --run "$REPLY"
      else
        "$PY" evals/history/export_summary.py "$cid"
      fi
      ;;
    9) ask "Case id"; "$PY" case_purge.py "$REPLY" ;;
    q|Q) exit 0 ;;
    *) echo "Choose 1–9 or q." ;;
  esac
done
