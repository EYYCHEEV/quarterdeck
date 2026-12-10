#!/usr/bin/env bash
set -euo pipefail

root=$(git -C "$(dirname "${BASH_SOURCE[0]}")" rev-parse --show-toplevel)
evidence=${1:-$(mktemp -d "${TMPDIR:-/tmp}/qd-verify-evidence.XXXXXX")}
scratch=$(mktemp -d "${TMPDIR:-/tmp}/qd-verify-seat.XXXXXX")
mkdir -p "$evidence"
export PATH="$root/packages/qd-cli/bin:$PATH"
export QD_SEAT=bot-a
export QD_SEAT_DIR="$scratch/seat"
export QD_OWNER_PID=$$
unset QD_OWNER_START QD_SEATS_DIR QD_HOME_DIR
transcript="$scratch/transcript.jsonl"
waiter=""
failed=0

cleanup() {
  if [ -n "$waiter" ]; then
    kill "$waiter" 2>/dev/null || true
    wait "$waiter" 2>/dev/null || true
  fi
  cp "$QD_SEAT_DIR/journal" "$evidence/journal.txt" 2>/dev/null || true
  rm -rf "$scratch"
}
trap cleanup EXIT

expect() {
  if grep -qF -- "$2" "$evidence/$1"; then
    echo "ok   $1 has: $2"
  else
    echo "FAIL $1 lacks: $2"
    failed=1
  fi
}

hook() {
  printf '%s' "$2" | qd seat hook "$1" > "$evidence/$3" 2> "$evidence/$3.err"
}

wait_status() {
  for _ in $(seq 1 100); do
    qd seat status > "$evidence/$2"
    if grep -qF -- "\"waiter\":\"$1\"" "$evidence/$2"; then
      return 0
    fi
    sleep 0.1
  done
  return 0
}

qd seat init > "$evidence/01-init.json"
hook SessionStart '{}' 02-session-start.json
qd seat enqueue --kind captain_chat --id m-1 --text "What is the status?" > "$evidence/03-enqueue-chat.json"
qd seat enqueue --kind fleet_notice --id n-1 --text "Decision needed for a42" --urgent > "$evidence/04-enqueue-notice.json"
hook PreInvocation "{\"invocationNum\":0,\"transcriptPath\":\"$transcript\"}" 05-pre-invocation.json
python3 -c 'import json, sys
for step in json.load(sys.stdin).get("injectSteps", []):
    row = {"type": "SYSTEM_MESSAGE", "source": "SYSTEM_SDK", "status": "DONE", "content": step["systemMessage"]["systemMessage"]}
    print(json.dumps(row))' < "$evidence/05-pre-invocation.json" >> "$transcript"
hook PostInvocation "{\"invocationNum\":0,\"transcriptPath\":\"$transcript\"}" 06-post-invocation.json
qd reply "All checks are green." > "$evidence/07-reply.json"
hook Stop "{\"terminationReason\":\"NO_TOOL_CALL\",\"continuationActive\":false,\"transcriptPath\":\"$transcript\"}" 08-stop.json
cp "$QD_SEAT_DIR/journal" "$evidence/09-journal-after-turn.txt"
qd owed > "$evidence/10-owed.json"

qd seat arm --poll-s 0.1 > "$evidence/11-waiter-wake.txt" &
waiter=$!
wait_status up 12-status-armed.json
qd seat arm --poll-s 0.1 > "$evidence/13-second-waiter.txt"
qd seat enqueue --kind captain_chat --id m-2 --text "body that must never reach the waiter output" > /dev/null
wait "$waiter"
waiter=""

hook PreInvocation "{\"invocationNum\":0,\"transcriptPath\":\"$transcript\"}" 14-pre-invocation-2.json
qd seat arm --poll-s 0.1 > "$evidence/15-waiter-victim.txt" &
waiter=$!
wait_status up 16-status-rearmed.json
kill -9 "$waiter"
wait "$waiter" 2>/dev/null || true
waiter=""
wait_status down 17-status-after-kill.json
qd seat arm --poll-s 0.1 > "$evidence/18-waiter-recovered.txt" &
waiter=$!
wait_status up 19-status-recovered.json

expect 05-pre-invocation.json '[qd offer gen=1 inv=t1-1-i0 count=2]'
expect 05-pre-invocation.json 'm-1'
expect 07-reply.json '"answers":["m-1"]'
expect 08-stop.json '"decision":"continue"'
expect 09-journal-after-turn.txt 'offer 1 t1-1 t1-1-i0 m-1'
expect 09-journal-after-turn.txt 'read 1 m-1'
expect 09-journal-after-turn.txt 'done 1 n-1'
expect 09-journal-after-turn.txt 'answer 1 m-1'
expect 09-journal-after-turn.txt 'turn_close 1 t1-1'
expect 10-owed.json '{"owed":[]}'
expect 11-waiter-wake.txt 'qd: 1 new (1 urgent)'
expect 12-status-armed.json '"waiter":"up"'
expect 13-second-waiter.txt 'ALREADY_ARMED'
expect 14-pre-invocation-2.json 'm-2'
expect 16-status-rearmed.json '"waiter":"up"'
expect 17-status-after-kill.json '"waiter":"down"'
expect 19-status-recovered.json '"waiter":"up"'
if grep -q 'must never reach' "$evidence/11-waiter-wake.txt"; then
  echo "FAIL 11-waiter-wake.txt carries message content"
  failed=1
fi

if [ "$failed" -eq 0 ]; then
  echo "seat-journey: PASS, evidence $evidence"
else
  echo "seat-journey: FAIL, evidence $evidence"
fi
exit "$failed"
