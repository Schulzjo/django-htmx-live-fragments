#!/usr/bin/env bash
# Runs `/impl-pr auto` PR after PR, each in a new background session with Remote Control on, so
# each one shows in claude.ai/code and the Claude app while it runs. It goes on while each PR merges
# by itself into the package's branch (the `Base:` line of its package file; never into main), and
# stops at the end of the package, at a PR that can't merge on its own, or when its budget is used.
# At a usage limit (the session's status `limited`, or the limit's message) it waits for the reset
# and resumes the session; after an API error (a connection lost mid-response) it waits a little
# and resumes it.
#
# Run it from the main checkout, in a terminal left open (the Mac is kept awake meanwhile):
#   .claude/auto-run.sh                        # at most 4 PRs, within the current package
#   .claude/auto-run.sh --max-prs 8 --until '2026-12-01 07:00' --across-packages
# Its log is .plans/auto/run.log; each session's last word is .plans/auto/status.json.
set -euo pipefail

MAX_PRS=4
UNTIL=""
MODEL="opus"
ACROSS_PACKAGES=0
POLL=${AUTO_RUN_POLL:-60}            # seconds between looks at the session
LIMIT_WAIT=${AUTO_RUN_LIMIT_WAIT:-900}     # seconds to wait at a usage limit when its reset time can't be read
MAX_RESUMES=30     # usage-limit resumes per PR, about 7 h at LIMIT_WAIT
MAX_HOURS_PER_PR=5   # working time, the waits for a usage limit's reset or an API retry not counted; a PR takes about 2 h
STALL_MINUTES=${AUTO_RUN_STALL:-45}   # no transcript write for this long: tell the maintainer (CI's wait is the longest, about 30 min)
API_RETRY_WAIT=${AUTO_RUN_API_RETRY_WAIT:-120}   # seconds to wait after an API error before resuming the session
REPORT_QUIET=${AUTO_RUN_REPORT_QUIET:-30}   # no transcript write for this many seconds after the status: the report is done (its longest pause was 14 s)
REPORT_WAIT=${AUTO_RUN_REPORT_WAIT:-180}   # seconds a session gets at most to finish its report after its status
MAX_API_RETRIES=5    # API-error resumes per PR; past them the run stops

# An update of Claude Code mid-run restarts the background service under the session. This
# holds back the updates of the processes this run starts, the service included when this
# run starts it; another open Claude Code session can still update the binary.
export DISABLE_AUTOUPDATER=1

die() { echo "auto-run: $*" >&2; exit 1; }

while [ $# -gt 0 ]; do
  case "$1" in
    --max-prs) MAX_PRS="$2"; shift 2 ;;
    --until) UNTIL="$2"; shift 2 ;;
    --model) MODEL="$2"; shift 2 ;;
    --across-packages) ACROSS_PACKAGES=1; shift ;;
    -h|--help) sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die "unknown option $1 (see --help)" ;;
  esac
done

command -v claude >/dev/null || die "claude is not on PATH"
command -v jq >/dev/null || die "jq is not on PATH (brew install jq)"

ROOT=$(git rev-parse --show-toplevel)
[ "$(git -C "$ROOT" rev-parse --git-dir)" = "$(git -C "$ROOT" rev-parse --git-common-dir)" ] \
  || die "run it from the main checkout, not from a worktree: /impl-pr works there"
cd "$ROOT"

UNTIL_EPOCH=""
if [ -n "$UNTIL" ]; then
  UNTIL_EPOCH=$(date -j -f '%Y-%m-%d %H:%M' "$UNTIL" +%s 2>/dev/null) \
    || die "--until takes 'YYYY-MM-DD HH:MM'"
fi

AUTO=.plans/auto
STATUS=$AUTO/status.json
LOG=$AUTO/run.log
mkdir -p "$AUTO"
mkdir "$AUTO/lock" 2>/dev/null || die "another auto run holds $AUTO/lock (remove it if none runs)"
trap 'rmdir "$AUTO/lock" 2>/dev/null || true' EXIT

log() { printf '%s %s\n' "$(date '+%F %T')" "$*" | tee -a "$LOG" >&2; }
notify() {
  local msg=${1//\"/}
  osascript -e "display notification \"$msg\" with title \"auto-run\"" >/dev/null 2>&1 || true
  log "notify: $1"
}
# Under `set -e` and `pipefail`, a look at the session that fails ends the run, with no line
# in the log, while the session goes on alone: each look below gives an empty answer instead
# (`claude agents` fails while the background service restarts for an upgrade), and any
# other failure is logged and told.
trap 'notify "The driver failed at line $LINENO ($BASH_COMMAND) and stopped: the session goes on alone"' ERR
agent() { claude agents --json 2>/dev/null | jq -r --arg id "$1" ".[] | select(.id == \$id) | .$2" || true; }
outcome() { [ -f "$STATUS" ] && jq -r '.outcome // empty' "$STATUS" 2>/dev/null || true; }
status_reason() { [ -f "$STATUS" ] && jq -r '.reason // empty' "$STATUS" 2>/dev/null || true; }
# Text that names Claude's usage limit: its error ("You've hit your limit · resets 5pm") or a
# session's own words.
names_limit() { grep -Eiq 'hit your .{0,20}limit|usage limit|limit · resets' <<<"$1"; }
plain_logs() { claude logs "$1" 2>/dev/null | sed -E $'s/\x1b\\[[0-9;?]*[A-Za-z]//g' | tail -c 20000 || true; }
# What a blocked background session $1 needs, from its job file: `claude agents` gives only
# its state. An API error reads "API unavailable — retry · API Error: …".
job_needs() { jq -r '.needs // .detail // empty' "$HOME/.claude/jobs/$1/state.json" 2>/dev/null || true; }

# When session $1 or one of its subagents last wrote to its transcript, in epoch seconds.
# `claude logs` can't tell: it redraws the status line while the session only waits.
# The subagents' folder $1/ only exists once one ran, and `find` fails on a missing path.
TRANSCRIPTS="$HOME/.claude/projects/$(sed 's/[^A-Za-z0-9-]/-/g' <<<"$ROOT")"
last_write() {
  { find "$TRANSCRIPTS/$1.jsonl" "$TRANSCRIPTS/$1" -type f -exec stat -f %m {} + 2>/dev/null || true; } | sort -n | tail -1
}

# The ids of session $1's background tasks that have not reported back: a Bash command run
# in the background or moved there at the tool's time limit, or a subagent. Each one wakes
# the session with a `<task-id>` notification when it ends, unless the session stopped it
# itself (TaskStop). A session whose turn ended while
# one runs, a CI watch most often, is waiting, though `claude agents` may call it `done`.
pending_tasks() {
  local f="$TRANSCRIPTS/$1.jsonl"
  [ -f "$f" ] || return 0
  comm -23 \
    <(grep -oE 'running in background with ID: [A-Za-z0-9]+|moved to the background \(ID: [A-Za-z0-9]+|agentId: [A-Za-z0-9]+' "$f" \
        | sed -E 's/.* //' | sort -u) \
    <(grep -oE '<task-id>[A-Za-z0-9]+</task-id>|Successfully stopped task: [A-Za-z0-9]+' "$f" \
        | sed -E 's/<\/?task-id>//g; s/.* //' | sort -u) \
    || true
}

# Seconds until the reset a usage-limit message names ("resets 5:40pm"), or LIMIT_WAIT.
seconds_to_reset() {
  printf '%s' "$1" | python3 -c '
import sys, re, datetime as dt
found = re.findall(r"resets (?:at )?(\d{1,2})(?::(\d{2}))? ?([ap])m", sys.stdin.read(), re.I)
if not found:
    sys.exit(1)
h, mi, ap = found[-1]
hour = int(h) % 12 + (12 if ap.lower() == "p" else 0)
now = dt.datetime.now()
at = now.replace(hour=hour, minute=int(mi or 0), second=0, microsecond=0)
if at <= now:
    at += dt.timedelta(days=1)
print(int((at - now).total_seconds()) + 120)
' 2>/dev/null || echo "$LIMIT_WAIT"
}

# Prints the id of a new background session running $1 as its prompt.
# A background session otherwise has to move into a worktree under .claude/worktrees/ before
# its first edit. /impl-pr works in the main checkout: the plans, the package files and the
# reviewer's memory are gitignored and missing from a new worktree, and only one session
# runs at a time.
start_session() {
  local prompt="$1" label="$2" out id
  shift 2
  out=$(claude --bg --remote-control "$label" -n "$label" --model "$MODEL" \
        --permission-mode auto --settings '{"worktree": {"bgIsolation": "none"}}' \
        "$@" "$prompt" 2>&1) || { log "claude --bg failed: $out"; return 1; }
  id=$(LC_ALL=C sed -nE 's/.*backgrounded[^[:alnum:]]*([0-9a-f]+).*/\1/p' <<<"$out" | head -1)
  [ -n "$id" ] || { log "no session id in: $out"; return 1; }
  echo "$id"
}

# Stops session $id and waits until it is no longer listed: `claude stop` returns before that,
# and the next preflight would take the session for another one that holds the checkout.
stop_session() {
  claude stop "$id" >/dev/null 2>&1 || true
  gone_within "$id" 60 || { claude rm "$id" >/dev/null 2>&1 || true; gone_within "$id" 10; } \
    || log "$id is still listed after stop and rm: going on beside it"
}

# Ends a merged PR's session. Its status comes before its last message and its Stop hooks (the
# Langfuse trace): it gets REPORT_WAIT seconds for them before the stop. `working` alone doesn't
# say that they are still to come: a session whose turn is over can keep that state when its
# last message says the run goes on. So a transcript that has gone quiet ends the wait too.
finish_session() {
  local waited=0 written
  while [ "$(agent "$id" state)" = working ]; do
    written=$(last_write "$sid")
    [ $(( $(date +%s) - ${written:-0} )) -lt "$REPORT_QUIET" ] || break
    [ "$waited" -lt "$REPORT_WAIT" ] || { log "$id still writes $REPORT_WAIT s after its status: stopping it"; break; }
    sleep 5; waited=$((waited + 5))
  done
  stop_session
}

# Resumes the PR's session $sid in a new background session: sets id and sid.
# Resuming a session that is still listed starts a copy beside it: stop it, and remove it if
# stopping leaves it listed (`claude --resume` still finds its transcript).
resume_session() {
  stop_session
  id=$(start_session "Continue the /impl-pr auto run where it stopped." "$label" --resume "$sid") || return 1
  sid=$(agent "$id" sessionId)
  log "resumed as $id, session $sid"
}

# Waits for the usage limit's reset, which text $1 may name, then resumes the session. The
# status goes first: a `limited` left in place would be read again at the next look.
# Fails past MAX_RESUMES.
limit_resume() {
  [ "$resumes" -lt "$MAX_RESUMES" ] || return 1
  local wait_s
  wait_s=$(seconds_to_reset "$1")
  log "usage limit: waiting $((wait_s / 60)) min, then resuming $sid"
  sleep "$wait_s"
  started=$((started + wait_s))
  rm -f "$STATUS"
  resume_session || { notify "Could not resume $sid: see $LOG"; exit 1; }
  resumes=$((resumes + 1))
}

# An earlier run keeps a blocked or overdue PR's session open for the maintainer, as a
# background session with `state` `blocked` (or `done`) and no `status`. This run holds the
# lock, so that run is over and the session isn't working: remove it, which `claude --resume`
# brings back. `stop` and `rm` both need the background service. When none runs, the
# session is only a file in ~/.claude/jobs/ that `claude agents` still lists, and the run
# goes on beside it. A session in any other state may still be working, and holds the
# checkout.
LEFTOVER='def leftover: .kind == "background" and ((.name // "") | startswith("auto PR "))
                           and (.state == "blocked" or .state == "done");'

listed() { [ -n "$(agent "$1" id)" ]; }
gone_within() { for _ in $(seq "$2"); do listed "$1" || return 0; sleep 1; done; ! listed "$1"; }

remove_leftovers() {
  local id sid name
  while IFS=$'\t' read -r id sid name; do
    [ -n "$id" ] || continue
    claude stop "$id" >/dev/null 2>&1 || true
    gone_within "$id" 10 || { claude rm "$id" >/dev/null 2>&1 || true; gone_within "$id" 10; } || {
      log "'$name', left by an earlier run, is still listed: no background service runs it, so it can't work. Going on beside it (claude rm $id removes it once the service runs)"
      continue
    }
    log "removed '$name', left open by an earlier run (claude --resume $sid brings it back)"
  done < <(claude agents --json 2>/dev/null | jq -r --arg cwd "$ROOT" \
    "$LEFTOVER"' .[] | select(.cwd == $cwd and leftover) | [.id, .sessionId, .name] | @tsv')
}

preflight() {
  [ -z "$(git status --porcelain)" ] || { log "the main checkout has changes: $(git status --short | head -3 | tr '\n' ' ')"; return 1; }
  remove_leftovers
  # `claude agents` also lists every interactive session ever left open, as `idle` with no
  # `state`: only one that isn't idle (working, or waiting for an answer) holds the checkout.
  local busy
  busy=$(claude agents --json 2>/dev/null | jq -r --arg cwd "$ROOT" \
         "$LEFTOVER"' [.[] | select(.cwd == $cwd and .status != "idle" and (leftover | not))]
           | map("\(.name) (\(.state // .status // "?")\(if .id then ", claude stop \(.id)" else "" end))") | join(", ")')
  [ -z "$busy" ] || { log "another session holds $ROOT: $busy. Wait for it, or stop it"; return 1; }
  docker compose up -d --wait >/dev/null 2>&1 || { log "docker compose up failed: is Docker running?"; return 1; }
}

caffeinate -dimsu -w $$ &

merged=0
log "start: at most $MAX_PRS PRs${UNTIL:+, none started after $UNTIL}, model $MODEL$([ $ACROSS_PACKAGES = 1 ] && echo ', across packages')"

while :; do
  if [ "$merged" -ge "$MAX_PRS" ]; then log "stop: $merged PRs merged, the budget"; break; fi
  if [ -n "$UNTIL_EPOCH" ] && [ "$(date +%s)" -ge "$UNTIL_EPOCH" ]; then log "stop: past $UNTIL"; break; fi
  preflight || { notify "Stopped before PR $((merged + 1)): see $LOG"; exit 1; }

  rm -f "$STATUS"
  label="auto PR $((merged + 1)) · $(date '+%m-%d %H:%M')"
  id=$(start_session "/impl-pr auto" "$label") || { notify "Could not start a session: see $LOG"; exit 1; }
  sid=$(agent "$id" sessionId)
  log "started $id ($label), session $sid"
  started=$(date +%s); resumes=0; api_retries=0; held_told=""; stall_told=""; blocked_told=""; pending_told=""

  while :; do
    sleep "$POLL"
    out=$(outcome)
    # A session may still call a usage limit `blocked`: it is the skill's `limited`. A reason
    # about GitHub's limits (Actions minutes, a spending limit) stays `blocked`.
    reason=$(status_reason)
    if [ "$out" = blocked ] && names_limit "$reason" \
       && ! grep -Eiq 'github|actions|billing|spending' <<<"$reason"; then
      out=limited
    fi
    case "$out" in
      merged|package-done|blocked) break ;;
      held)
        if [ -z "$held_told" ]; then
          notify "PR $((merged + 1)) waits for your answer, in session '$label'"
          held_told=1
        fi
        continue ;;
      limited)
        # The status comes before the session's last message: resume once its turn is over.
        [ "$(agent "$id" state)" != working ] || continue
        limit_resume "$(status_reason)" || { out="limit"; break; }
        continue ;;
    esac
    if [ $(( $(date +%s) - started )) -gt $(( MAX_HOURS_PER_PR * 3600 )) ]; then
      out="overdue"; break
    fi
    state=$(agent "$id" state)
    if [ "$state" = blocked ]; then
      # The session stopped on something it needs, with no final status. An API error needs
      # only a resume. Anything else needs the maintainer, who can answer through Remote
      # Control while this loop waits: tell them once.
      needs=$(job_needs "$id")
      if grep -Eq "API Error|API unavailable" <<<"$needs"; then
        if [ "$api_retries" -ge "$MAX_API_RETRIES" ]; then out="api-error"; break; fi
        log "API error: waiting $((API_RETRY_WAIT / 60)) min, then resuming $sid (${needs})"
        sleep "$API_RETRY_WAIT"
        started=$((started + API_RETRY_WAIT))
        resume_session || { notify "Could not resume $sid: see $LOG"; exit 1; }
        api_retries=$((api_retries + 1))
        continue
      fi
      if names_limit "$needs"; then
        limit_resume "$needs" || { out="limit"; break; }
        continue
      fi
      if [ -z "$blocked_told" ]; then
        notify "PR $((merged + 1)): session '$label' is blocked: ${needs:-see claude logs $id}"
        blocked_told=1
      fi
    else
      blocked_told=""
      # A command that hangs, a test of the reviewer's say, holds the session with nothing
      # to show for it: no limit inside it ends the wait. Checked in every state but blocked
      # (told above), so a state this loop doesn't know can't wait out the PR's hours unseen.
      written=$(last_write "$sid")
      if [ -n "$written" ] && [ $(( $(date +%s) - written )) -gt $(( STALL_MINUTES * 60 )) ]; then
        if [ -z "$stall_told" ]; then
          notify "PR $((merged + 1)): session '$label' has written nothing for $STALL_MINUTES min and may hang. See claude logs $id"
          stall_told=1
        fi
      else
        stall_told=""
      fi
    fi
    [ -z "$state" ] || [ "$state" = done ] || continue

    # The session's turn ended without a final status: a usage limit, or it stopped.
    sleep 5; out=$(outcome)
    case "$out" in merged|package-done|blocked|held|limited) continue ;; esac
    # A turn that ended on a running background task isn't the session's end: the task's
    # notification starts its next turn. A task that hangs is told as a stall above, and
    # MAX_HOURS_PER_PR ends the wait. A session no longer listed can't be woken.
    pending=""
    [ "$state" != done ] || pending=$(pending_tasks "$sid" | tr '\n' ' ')
    if [ -n "$pending" ]; then
      [ -n "$pending_told" ] || log "turn ended while background task ${pending% } runs: waiting for it"
      pending_told=1
      continue
    fi
    pending_told=""
    text=$(plain_logs "$id")
    if names_limit "$text"; then
      limit_resume "$text" || { out="limit"; break; }
      continue
    fi
    out="ended"; break
  done

  reason=$( [ -f "$STATUS" ] && jq -r '[.branch, (.pr // "" | tostring), .reason] | map(select(. != null and . != "")) | join(" · ")' "$STATUS" 2>/dev/null || true)
  log "PR $((merged + 1)): $out${reason:+ · $reason}"
  case "$out" in
    merged)
      merged=$((merged + 1))
      finish_session ;;
    package-done)
      merged=$((merged + 1))
      finish_session
      if [ "$ACROSS_PACKAGES" = 1 ]; then continue; fi
      notify "Package done after $merged PRs: its digest is in $AUTO/${reason:+. $reason}"
      break ;;
    blocked)
      notify "PR $((merged + 1)) can't merge on its own: ${reason:-see $STATUS}. Session '$label' stays open until the next run."
      break ;;
    overdue)
      notify "PR $((merged + 1)) ran past $MAX_HOURS_PER_PR h. Session '$label' stays open until the next run."
      break ;;
    limit)
      notify "PR $((merged + 1)) met the usage limit again after $MAX_RESUMES resumes. Session '$label' stays open until the next run."
      break ;;
    api-error)
      notify "PR $((merged + 1)) hit an API error again after $MAX_API_RETRIES resumes: $(job_needs "$id"). Session '$label' stays open until the next run."
      break ;;
    *)
      notify "Session '$label' ended without a status: see claude logs $id"
      break ;;
  esac
done

log "end: $merged PRs merged in this run"
