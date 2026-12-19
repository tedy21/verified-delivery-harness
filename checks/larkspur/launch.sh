#!/usr/bin/env bash
# The harness for the second Larkspur run: the relay with the operator pipeline, and the kit beside it. It starts no run:
# Sim Hours offers work only after somebody starts an attempt there. Safe to start again with the same folder after a crash.
#   checks/larkspur/launch.sh [folder]        default var/attempt-2; the first run's folder is refused
set -eu
cd "$(dirname "$0")/../.."
home=$(realpath -m "${1:-var/attempt-2}")
[[ $home != "$(realpath var)" ]] || { echo "refused: that folder holds the first run"; exit 1; }
if pgrep -f '[v]env/bin/vdh relay' >/dev/null; then echo "refused: a relay is already running"; exit 1; fi
mkdir -p "$home/logs"
export VDH_HOME="$home" VDH_PIPELINE=operator VDH_PREPARED_QUESTIONS=checks/larkspur/questions.json VDH_DELIVER_DEADLINE_S=27
export VDH_MODEL_INTERVIEW=false VDH_KEEP_RUN_SECRETS=true VDH_HMAC_MODE=enforce VDH_PUBLIC_URL=
log="$home/logs/relay-$(date +%Y%m%dT%H%M%S).log"
.venv/bin/python -u checks/larkspur/kit.py "$home" >>"$home/logs/kit.log" 2>&1 &
kit=$!
trap 'kill $kit 2>/dev/null || true' EXIT
echo "relay log: $log"; echo "kit log:   $home/logs/kit.log"
.venv/bin/vdh relay >>"$log" 2>&1
