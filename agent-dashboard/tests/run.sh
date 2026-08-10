#!/usr/bin/env bash
# Run the full test suite. Offline tests always run; live tests auto-skip if
# the dashboard/Jarvis services aren't up.
#   ./tests/run.sh          # all suites
#   ./tests/run.sh offline  # skip the live/network suite
set -e
cd "$(dirname "$0")/.."
PY="${PY:-python3}"
command -v python3.14 >/dev/null 2>&1 && PY=python3.14

echo "== offline unit tests (server logic) =="
$PY -m unittest tests.test_server
echo "== agent definition + safety tests =="
$PY -m unittest tests.test_agents
if [ "$1" != "offline" ]; then
  echo "== live smoke tests (skip if services down) =="
  $PY -m unittest tests.test_live
fi
echo "All requested suites passed."
