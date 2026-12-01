#!/usr/bin/env bash
# Thermal guard: run a command, SIGSTOP it while the eGPU is hot.
#
# THE OTHER HALF OF THE ANSWER. The thermal daemon owns every fan on this
# box, but moving air is all it can do — it cannot slow a workload down.
# This wrapper can, by pausing the whole process group. Together they are
# the two responses to a hot card: spend airflow first, and stop making
# heat when airflow has run out.
#
# ARMED BY THE INFERENCE PROFILE, AND BY NOTHING ELSE. Ask the daemon
# which profile is active (it publishes the thresholds too, so there is
# exactly one copy of the calibration and it lives with the process that
# owns the fans):
#
#   profile inference      guard, on the daemon's published thresholds
#   any other profile      run UNGUARDED, loudly - a game is a sustained
#                          moderate load that this was never meant to
#                          interrupt
#   daemon unreachable     guard anyway, on the compiled defaults below,
#                          loudly. You asked for a guard; not guarding
#                          when asked is the worse failure.
#
#   ./thermal-guard.sh -- python train.py
#   ./thermal-guard.sh --pause 82 --resume 72 --csv run.csv -- ./benchmark
#   ./thermal-guard.sh --force -- ./benchmark     # guard whatever the profile
#
# Any explicit threshold flag implies --force: you asked for specific
# numbers, so they are used whatever the profile says.
#
# GATES ON EDGE (temp1_input), not junction: junction is a hotspot that
# moves 30 C in half a second and would resume you straight back into
# full load. See THERMAL-GUARD.md and FINDINGS.md section 4.
#
# FAIL CLOSED. No readable sensor means this tool cannot do the one thing
# it exists to do, so it refuses to start rather than running your job
# with a guard that is not guarding. A sensor that dies mid-run stops the
# workload. The daemon independently forces every fan to maximum on an
# unreadable sensor, in every profile, so the cooling side is covered
# either way - this is about not lying to you about the throttle.
set -uo pipefail

PCI="${GUARD_PCI:-0000:03:00.0}"
SOCK="${GUARD_SOCK:-/run/glados-thermal.sock}"

# Compiled-in fallbacks, used only when the daemon cannot be reached.
# They are the inference profile's values; the daemon is the source of
# truth and these exist so an unreachable daemon does not mean no guard.
# Recalibrated 2026-12-01: the old 58/48 sat BELOW this card's measured
# healthy peak of edge 68 C with the fans working, so it paused on 11 of
# 12 scored turns of a real run. The card's own limit is temp1_crit =
# temp2_crit = 100 C, which is the SW CTF that powers the HOST off.
PAUSE=80; RESUME=70; CEIL=95; POLL=0.5; MAXWAIT=300; CSV=""
FORCE=0

while [ $# -gt 0 ]; do
  case "$1" in
    --pause)    PAUSE=$2; FORCE=1; shift 2 ;;
    --resume)   RESUME=$2; FORCE=1; shift 2 ;;
    --ceiling)  CEIL=$2; FORCE=1; shift 2 ;;
    --max-wait) MAXWAIT=$2; FORCE=1; shift 2 ;;
    --poll)     POLL=$2; shift 2 ;;
    --csv)      CSV=$2; shift 2 ;;
    --pci)      PCI=$2; shift 2 ;;
    --sock)     SOCK=$2; shift 2 ;;
    --force)    FORCE=1; shift ;;
    -h|--help)  sed -n '2,40p' "$0" | sed 's/^# \?//'; exit 0 ;;
    --) shift; break ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done
[ $# -gt 0 ] || { echo "usage: $0 [opts] -- <command...>" >&2; exit 2; }

# --- what does the daemon say? ----------------------------------------------
# Prints "<profile> <pause> <resume> <ceiling> <maxwait>", or nothing at
# all if the daemon cannot be reached or does not answer in JSON.
ask_daemon() {
  python3 -c '
import json, socket, sys
try:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(3)
    s.connect(sys.argv[1])
    s.sendall(b"status")
    buf = b""
    while not buf.endswith(b"\n"):
        chunk = s.recv(65536)
        if not chunk:
            break
        buf += chunk
    d = json.loads(buf.decode())
except Exception:
    sys.exit(1)
p = d.get("profile") or "?"
g = d.get("guard") or {}
print(p, g.get("pause_edge_c", ""), g.get("resume_edge_c", ""),
      g.get("ceiling_junction_c", ""), g.get("max_wait_s", ""))
' "$SOCK" 2>/dev/null
}

loud() {
  printf '\n' >&2
  printf 'thermal-guard: ===================================================\n' >&2
  while [ $# -gt 0 ]; do printf 'thermal-guard: %s\n' "$1" >&2; shift; done
  printf 'thermal-guard: ===================================================\n' >&2
  printf '\n' >&2
}

PROFILE="unknown"
if [ "$FORCE" -eq 0 ]; then
  if reply=$(ask_daemon) && [ -n "$reply" ]; then
    # `read`, not `set --`: a profile with no guard reports empty fields,
    # and word-splitting would COLLAPSE them, so a positional shift would
    # consume the command itself. read leaves missing fields empty.
    read -r PROFILE d_pause d_resume d_ceil d_wait <<<"$reply"
    if [ "$PROFILE" = inference ] && [ -n "$d_pause" ]; then
      PAUSE=${d_pause%.*}; RESUME=${d_resume%.*}
      CEIL=${d_ceil%.*};   MAXWAIT=${d_wait%.*}
    elif [ "$PROFILE" != inference ]; then
      loud "NOT GUARDING. The active profile is '$PROFILE', not 'inference'." \
           "This job runs with NO thermal throttle on the workload." \
           "The fan daemon still governs every fan and still forces" \
           "maximum on a real excursion - but nothing will pause THIS" \
           "process if the card gets hot." \
           "" \
           "  to guard anyway:   $0 --force -- <command>" \
           "  to arm by profile: ally-platform profile inference"
      exec "$@"
    fi
  else
    loud "Could not reach the thermal daemon at $SOCK." \
         "Guarding anyway, on the compiled-in inference thresholds" \
         "(pause ${PAUSE}C, resume ${RESUME}C, ceiling ${CEIL}C)." \
         "These may not match the running profile."
  fi
fi

# --- the sensor. Fail closed. -----------------------------------------------
H=$(echo /sys/bus/pci/devices/$PCI/hwmon/hwmon* 2>/dev/null)
[ -d "$H" ] || { echo "thermal-guard: no hwmon at $PCI — refusing to start (fail closed)" >&2; exit 2; }
[ -r "$H/temp1_input" ] || { echo "thermal-guard: edge sensor unreadable (D3cold? try 'echo on > /sys/bus/pci/devices/$PCI/power/control') — refusing to start (fail closed)" >&2; exit 2; }

edge() { echo $(( $(cat "$H/temp1_input" 2>/dev/null || echo 0)/1000 )); }
junc() { echo $(( $(cat "$H/temp2_input" 2>/dev/null || echo 0)/1000 )); }
watt() { echo $(( $(cat "$H/power1_average" 2>/dev/null || echo 0)/1000000 )); }

echo "thermal-guard: profile=${PROFILE} gate on EDGE — pause ${PAUSE}C, resume ${RESUME}C, ceiling junction ${CEIL}C, poll ${POLL}s" >&2
setsid "$@" &
PID=$!
[ -n "$CSV" ] && echo "ts,edge_c,junction_c,watts,state" > "$CSV"

state=run; pauses=0; paused_total=0; peak=0; fails=0
trap 'kill -CONT -$PID 2>/dev/null; kill -TERM -$PID 2>/dev/null' EXIT INT TERM

while kill -0 "$PID" 2>/dev/null; do
  e=$(edge); j=$(junc)
  if [ "$e" -eq 0 ]; then
    fails=$((fails+1))
    [ $fails -eq 3 ] && echo "thermal-guard: sensor stopped responding — stopping the workload (fail closed)" >&2
    [ $fails -ge 3 ] && { kill -CONT -$PID 2>/dev/null; kill -TERM -$PID 2>/dev/null; break; }
  else fails=0; fi
  [ "$e" -gt "$peak" ] && peak=$e

  if [ "$state" = run ] && { [ "$e" -ge "$PAUSE" ] || [ "$j" -ge "$CEIL" ]; }; then
    kill -STOP -$PID 2>/dev/null; state=stop; pauses=$((pauses+1)); t0=$SECONDS
    printf 'thermal-guard: edge %sC (junction %sC) — cooling off, resuming at %sC\n' "$e" "$j" "$RESUME" >&2
  elif [ "$state" = stop ]; then
    if [ "$e" -le "$RESUME" ]; then
      kill -CONT -$PID 2>/dev/null; state=run
      w=$((SECONDS-t0)); paused_total=$((paused_total+w))
      printf 'thermal-guard: resumed at edge %sC after %ss (junction %sC)\n' "$e" "$w" "$j" >&2
    elif [ $((SECONDS-t0)) -ge "$MAXWAIT" ]; then
      printf 'thermal-guard: edge did not fall below %sC within %ss (still %sC). Killing.\n' "$RESUME" "$MAXWAIT" "$e" >&2
      printf '               Check airflow is not obstructed and the fan service is running.\n' >&2
      kill -CONT -$PID 2>/dev/null; kill -TERM -$PID 2>/dev/null; break
    fi
  fi
  [ -n "$CSV" ] && { echo "$(date +%s),$e,$j,$(watt),$state" >> "$CSV"; sync -d "$CSV" 2>/dev/null; }
  sleep "$POLL"
done

wait "$PID" 2>/dev/null; rc=$?
echo "thermal-guard: ${pauses} pause(s), ${paused_total}s total, peak edge ${peak}C — child rc=$rc" >&2
exit $rc
