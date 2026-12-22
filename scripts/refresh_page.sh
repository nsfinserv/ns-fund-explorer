#!/usr/bin/env bash
# Refresh the data of RK's private "NS fund tools" page. Used by the scheduled task, in four steps:
#   scripts/refresh_page.sh start    make a one-time key, start the data job on GitHub
#   scripts/refresh_page.sh wait     wait up to 9 minutes; prints DONE, RUNNING or FAILED (call again while RUNNING)
#   scripts/refresh_page.sh unpack   fetch the locked data, open it with the one-time key, add RK's own files (OWN_KEY=...), check it, write ./page/data
#   scripts/refresh_page.sh clean    delete the one-time key
set -euo pipefail
R=repos/nsfinserv/ns-fund-explorer; HERE="$(cd "$(dirname "$0")/.." && pwd)"; W="${TMPDIR:-/tmp}/ns-refresh"
case "${1:-}" in
start)
  rm -rf "$W"; mkdir -p "$W"; chmod 700 "$W"
  openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:4096 -out "$W/key.pem" 2>/dev/null
  PUB=$(openssl pkey -in "$W/key.pem" -pubout | base64 | tr -d '\n')
  OLD=$(gh api "$R/actions/workflows/private-analysis.yml/runs?per_page=1&branch=fund-data" --jq '.workflow_runs[0].id // 0')
  gh api -X POST "$R/actions/workflows/private-analysis.yml/dispatches" -f ref=fund-data -f "inputs[public_key]=$PUB" -f "inputs[files_only]=${FILES_ONLY:-false}" -f "inputs[debug]=${DEBUG:-false}"
  for _ in $(seq 1 24); do sleep 5; ID=$(gh api "$R/actions/workflows/private-analysis.yml/runs?per_page=1&branch=fund-data" --jq '.workflow_runs[0].id // 0'); [ "$ID" != "$OLD" ] && break; done
  [ "$ID" != "$OLD" ] || { echo "FAILED: the job did not start"; exit 1; }
  echo "$ID" > "$W/run"; echo "STARTED $ID" ;;
wait)
  ID=$(cat "$W/run")
  for _ in $(seq 1 17); do S=$(gh api "$R/actions/runs/$ID" --jq '.status+" "+(.conclusion//"")' 2>/dev/null || echo "unknown"); case "$S" in completed\ success) echo DONE; exit 0;; completed*) echo "FAILED: $S"; exit 0;; esac; sleep 30; done
  echo RUNNING ;;
unpack)
  ID=$(cat "$W/run"); rm -rf "$W/branch" "$W/data" "$HERE/page"; mkdir -p "$W/data" "$HERE/page"
  git clone -q --depth 1 -b private-analysis https://github.com/nsfinserv/ns-fund-explorer.git "$W/branch"
  grep -q "Run: $ID" "$W/branch/README.md" || { echo "FAILED: the saved data is from another run"; exit 1; }
  openssl pkeyutl -decrypt -inkey "$W/key.pem" -pkeyopt rsa_padding_mode:oaep -in "$W/branch/key.enc" -out "$W/k.bin"
  cat "$W"/branch/data.tgz.enc.* | openssl enc -d -aes-256-cbc -pbkdf2 -pass "file:$W/k.bin" | tar -xz -C "$W/data"
  rm -f "$W/k.bin"
  # RK's own files: the job adds them when the repository has the OWN_KEY secret. If not, OWN_KEY is needed here;
  # without it this stops, so the page never loses them.
  [ -f "$W/data/data/own-added" ] || python3 "$HERE/scripts/own_files.py" add "$W/data/data"
  python3 "$HERE/scripts/pack_page.py" "$W/data/data" "$HERE/page"
  python3 - "$W/data/data" <<'PY'
import collections, json, sys
j = json.load(open(sys.argv[1] + "/funds.json")); r = json.load(open(sys.argv[1] + "/portfolio_report.json")); a = j["meta"]["amcs"]
print("Holdings months:", dict(collections.Counter(f["pm"] for f in j["funds"] if f.get("pm"))))
has = {a[f["a"]] for f in j["funds"] if f.get("pm")}
print("Fund houses without holdings:", ", ".join(x for x in a if x not in has and any(a[f["a"]] == x for f in j["funds"])))
PY
  ls -d "$HERE"/page/data/* ;;
clean) rm -rf "$W"; echo cleaned ;;
*) echo "use: start | wait | unpack | clean"; exit 2 ;;
esac
