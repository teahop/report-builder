#!/bin/bash
# Double-click once after unzipping: creates .venv and installs dependencies.
# Safe to run again (it upgrades in place). Does not create or read .env.production.
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"

pick_python() {
  for candidate in python3.14 python3.13 python3.12 python3.11 python3; do
    if command -v "$candidate" >/dev/null 2>&1; then
      if "$candidate" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
        command -v "$candidate"
        return 0
      fi
    fi
  done
  return 1
}

PY="$(pick_python || true)"
if [ -z "$PY" ]; then
  echo "Python 3.11 or newer is required. Install it from https://www.python.org/downloads/macos/ and run this again."
  read -r -p "Press Return to close." _
  exit 1
fi
echo "Using $PY ($("$PY" --version))"

if [ ! -x .venv/bin/python ]; then
  "$PY" -m venv .venv
fi
.venv/bin/python -m pip install --upgrade pip >/dev/null
.venv/bin/python -m pip install -r requirements.txt -r requirements-dev.txt

echo
echo "Checking the install…"
.venv/bin/python - <<'PY'
import importlib
for name in ("docx", "pdfminer", "openpyxl", "fastapi", "httpx", "langfuse", "dotenv"):
    importlib.import_module(name)
import intake, case_purge, voice_store  # noqa: F401
from evals.judge import judge_client  # noqa: F401
print("imports ok")
PY

if [ ! -f .env.production ]; then
  echo
  echo "Next: place .env.production in this folder (copy .env.production.example and fill in the keys)."
else
  echo ".env.production is present."
fi
echo
echo "Setup complete. Double-click run-eval.command to start."
read -r -p "Press Return to close." _
