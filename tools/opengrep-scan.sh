#!/usr/bin/env bash
set -euo pipefail

# Keep the engine and rules identical locally and in GitHub Actions.
version=2.1.0
rules_sha=f1d2b562b414783763fd02a6ed2736eaed622efa
root=${OPENGREP_SCAN_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}
if (( $# > 1 )); then
  echo "Usage: bash tools/opengrep-scan.sh [baseline-ref]" >&2
  exit 2
fi
cd "$root"
baseline=()
if [[ -n ${1:-} ]]; then
  baseline=(--baseline-commit "$(git rev-parse --verify --end-of-options "$1^{commit}")")
fi

case "$(uname -s)-$(uname -m)" in
  Linux-x86_64) asset=opengrep_linux_x86; digest=d6a68a84c01a3d8ee933f60847decf1b4d0fd7791a26833b32b95922baf28974 ;;
  Linux-aarch64|Linux-arm64) asset=opengrep_linux_aarch64; digest=3abfc87d66f208efd143a1b408d489af934cea7d9968ab1f37dca001f9886092 ;;
  Darwin-arm64) asset=opengrep_osx_arm64; digest=0beb60121c3f1702c0aee34c0a7ca02599902f16676f54e4a95f317838f19bdd ;;
  Darwin-x86_64) asset=opengrep_osx_x86; digest=4009b6fa5c45e027835b54837eedf7aa5ea7d778c77a9f98f27cfbc463b2a0da ;;
  *) echo 'Unsupported platform; run this script from macOS, Linux or WSL.' >&2; exit 2 ;;
esac

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
binary="$tmp/opengrep"
rules="$tmp/rules"
curl --fail --silent --show-error --location --retry 2 --max-time 120 \
  "https://github.com/opengrep/opengrep/releases/download/v$version/$asset" -o "$binary"
if command -v sha256sum >/dev/null; then
  printf '%s  %s\n' "$digest" "$binary" | sha256sum --check --status
else
  printf '%s  %s\n' "$digest" "$binary" | shasum -a 256 --check --status
fi
chmod +x "$binary"
git init -q "$rules"
git -C "$rules" fetch -q --depth 1 https://github.com/opengrep/opengrep-rules.git "$rules_sha"
git -C "$rules" checkout -q --detach FETCH_HEAD
if [[ "$(git -C "$rules" rev-parse HEAD)" != "$rules_sha" ]]; then
  echo 'Unexpected Opengrep rules revision.' >&2
  exit 1
fi

report=${OPENGREP_REPORT:-opengrep-results.sarif}
"$binary" scan --jobs 2 --no-rewrite-rule-ids --sarif --output "$report" "${baseline[@]}" \
  --config "$rules/python/lang/security" --config "$rules/python/fastapi/security" \
  --config "$rules/python/sqlalchemy/security" --config "$rules/python/jwt/security" \
  --config "$rules/python/boto3/security" src/app main.py
python3 - "$report" <<'PY'
import json
import sys
from pathlib import Path

report = Path(sys.argv[1])
data = json.loads(report.read_text(encoding="utf-8"))
runs = data["runs"]
if not runs:
    raise SystemExit("No Opengrep scan run was recorded.")
if any(run.get("invocations") and any(not inv.get("executionSuccessful", True) for inv in run["invocations"]) for run in runs):
    raise SystemExit("Opengrep did not complete successfully; inspect the scanner output.")
counts = sum(len(run.get("results", [])) for run in runs)
print(f"Opengrep: {counts} static analysis findings. SARIF: {report}")
PY
