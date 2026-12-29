#!/usr/bin/env bash
#
# Smoke test for install.sh: a first install, then an update over an existing
# config. Installs into a temporary directory with stand-ins for sudo and the
# Cardano tools. It downloads the pinned files from GitHub, like an operator.

set -uo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

mkdir -p "$TMP/bin" "$TMP/installed" "$TMP/home"
printf '#!/bin/sh\nexec "$@"\n' > "$TMP/bin/sudo"
for tool in cardano-cli cncli; do printf '#!/bin/sh\nexit 0\n' > "$TMP/bin/$tool"; done
chmod +x "$TMP/bin/"*

export HOME="$TMP/home" PATH="$TMP/bin:$PATH" GERO_MONITOR_INSTALL_DIR="$TMP/installed"
CONFIG="$HOME/.gero-node-monitor/config.json"

fail=0
check() {
  if eval "$2"; then echo "  ok   $1"; else echo "  FAIL $1"; fail=1; fi
}
# Answers "no" to the systemd question.
run_install() { echo n | bash "$ROOT/install.sh" > "$TMP/out" 2>&1; }

echo "First install:"
check "succeeds" run_install
check "installs the agent" '[ -x "$TMP/installed/gero-node-monitor.sh" ]'
check "creates a config with a token" '[ "$(jq -r ".authToken | length" "$CONFIG")" -ge 32 ]'
check "does not suggest a plain http address" '! grep -q "http://your-node-ip" "$TMP/out"'

echo "Update:"
echo '{"host":"0.0.0.0","poolId":"mine","authToken":"keep-me"}' > "$CONFIG"
cp "$CONFIG" "$TMP/before"
check "succeeds" run_install
check "keeps the existing config" 'cmp -s "$CONFIG" "$TMP/before"'
check "does not print the saved token" '! grep -q "keep-me" "$TMP/out"'
check "has no token warning" '! grep -q "no authToken" "$TMP/out"'

echo "Update of a config without a token:"
echo '{"host":"0.0.0.0","poolId":"mine","authToken":""}' > "$CONFIG"
cp "$CONFIG" "$TMP/before"
check "succeeds" run_install
check "keeps the existing config" 'cmp -s "$CONFIG" "$TMP/before"'
check "says how to add a token" 'grep -q "no authToken" "$TMP/out"'

if [ "$fail" -ne 0 ]; then
  echo; echo "last installer output:"; sed 's/^/  /' "$TMP/out"
  exit 1
fi
echo; echo "installer smoke test passed"
