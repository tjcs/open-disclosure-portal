#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${REPO_ROOT}"

if [[ -f "${REPO_ROOT}/.env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source "${REPO_ROOT}/.env"
  set +a
fi

PYTHON_BIN="${REPO_ROOT}/.venv/bin/python"
PYTEST_BIN="${REPO_ROOT}/.venv/bin/pytest"

if [[ ! -x "${PYTHON_BIN}" ]]; then
  echo "Error: Python virtualenv not found at ${PYTHON_BIN}" >&2
  exit 1
fi

echo "=== [1/5] Ensuring local PostgreSQL 18 is running ==="
"${REPO_ROOT}/scripts/pg_local.sh" start

echo ""
echo "=== [2/5] Running idempotent database migrations ==="
"${PYTHON_BIN}" -m db.migrate

echo ""
echo "=== [3/5] Running pytest automated test suite ==="
"${PYTEST_BIN}" -v

echo ""
echo "=== [4/5] Verifying reconciliation invariants (enforcing our_bug_count == 0) ==="
RECON_JSON="$("${PYTHON_BIN}" -m odp.cli verify-reconciliation)"
echo "${RECON_JSON}"
"${PYTHON_BIN}" -c '
import json, sys
data = json.loads(sys.stdin.read())
bug_count = int(data["our_bug_count"])
total = int(data["total_active_versions"])
if bug_count != 0:
    print(f"FAIL: our_bug_count={bug_count} (expected 0)", file=sys.stderr)
    sys.exit(1)
print(f"OK: verified {total} active versions with our_bug_count == 0")
' <<< "${RECON_JSON}"

echo ""
echo "=== [5/5] Building Next.js portal and running strictly headless Playwright E2E ==="
(
  cd "${REPO_ROOT}/web"
  npm run typecheck
  npm run build
  # Strictly headless: web/playwright.config.ts enforces headless: true (never pass --headed or --ui)
  npx playwright test
)

echo ""
echo "=== ALL VERIFICATION CHECKS PASSED ==="
