#!/usr/bin/env bash
# Preflight before a Sim Hours run: read-only checks, no run started, no secret printed.
# Usage: make preflight   (exit code 0 = every check passed)
set -u
cd "$(dirname "$0")/.."
fail=0
ok()  { printf '  PASS  %s\n' "$1"; }
bad() { printf '  FAIL  %s\n' "$1"; fail=1; }
warn(){ printf '  WARN  %s\n' "$1"; }

echo "== code"
if out=$(uv run pytest -q -p no:warnings -o addopts="" 2>&1 | tail -1); [[ $out == *passed* && ! $out =~ [0-9]+\ (failed|errors?) ]]; then ok "tests: $out"; else bad "tests: $out"; fi
git diff --check >/dev/null 2>&1 && ok "git diff --check clean" || bad "whitespace errors (git diff --check)"

echo "== git"
git fetch -q origin 2>/dev/null || warn "could not reach origin"
[[ -z $(git status --porcelain) ]] && ok "working tree clean" || warn "uncommitted changes: the relay runs them, but GitHub does not have them"
[[ $(git rev-parse HEAD) == $(git rev-parse origin/main 2>/dev/null) ]] && ok "HEAD = origin/main ($(git rev-parse --short HEAD))" || warn "HEAD differs from origin/main"

echo "== secrets (names only)"
for k in VDH_RELAY_KEY; do
  v=$(grep -E "^$k=" .env 2>/dev/null | tail -1 | cut -d= -f2-)
  [[ -n $v ]] && ok "$k is set" || bad "$k is missing in .env"
done
pub=$(uv run python -c 'from vdh.config import Settings; print(bool(Settings().vdh_public_url))' 2>/dev/null)
[[ $pub == False ]] && ok "VDH_PUBLIC_URL empty (relay transport)" || warn "VDH_PUBLIC_URL is set; relay transport does not use it"
dl=$(grep -E '^VDH_DELIVER_DEADLINE_S=' .env 2>/dev/null | tail -1 | cut -d= -f2-)
[[ ${dl:-60} == 120 ]] && ok "deliver deadline 120 s (brief: Halden Trail)" || warn "deliver deadline is ${dl:-60} s; the brief says 120 s"

echo "== approved payments"
sp=$(uv run python -c 'from vdh.config import Settings; from vdh.pipeline.halden import stranded_payments as s; print(len(s(Settings())))' 2>/dev/null)
[[ $sp == 0 ]] && ok "no approved payment left unpaid" || bad "approved payments left unpaid by an earlier process: ${sp:-unknown} (a person must pay or close them)"

lr=$(uv run python -c 'from vdh.config import Settings; from vdh.frontdoor.relay import late_replies_path as p; f=p(Settings()); print(sum(1 for _ in open(f)) if f.exists() else 0)' 2>/dev/null)
[[ $lr == 0 ]] && ok "no late relay replies recorded" || warn "late relay replies recorded: ${lr:-unknown} (var/relay/late_replies.jsonl; review them)"

echo "== URLs"
relay_url=$(uv run python -c 'from vdh.config import Settings; print(Settings().vdh_relay_url)' 2>/dev/null)
[[ $relay_url == https://simhours.10academy.org/* ]] && ok "relay URL $relay_url" || bad "relay URL unexpected: $relay_url"
code=$(curl -s -o /dev/null -m 10 -w '%{http_code}' https://simhours.10academy.org/) && [[ $code =~ ^[23] ]] && ok "simhours.10academy.org reachable (HTTP $code)" || bad "simhours.10academy.org not reachable (HTTP ${code:-none})"
code=$(curl -s -o /dev/null -m 10 -w '%{http_code}' -X POST "$relay_url")
[[ $code == 401 || $code == 403 ]] && ok "relay endpoint answers (HTTP $code without a key, as expected)" || bad "relay endpoint: HTTP ${code:-none}"

echo "== relay process"
n=$(pgrep -fc '[v]env/bin/vdh relay' || true)
case $n in
  1) pid=$(pgrep -f '[v]env/bin/vdh relay'); started=$(ps -o lstart= -p "$pid")
     ok "one relay running (pid $pid, started $started)"
     t_relay=$(date -d "$started" +%s); t_src=$(git ls-files -co --exclude-standard src | grep '\.py$' | xargs -d '\n' stat -c %Y | sort -n | tail -1)
     (( t_src > t_relay )) && bad "source changed after the relay started: restart it" || ok "relay started after the last source change";;
  0) bad "no relay running: start it with 'uv run vdh relay'";;
  *) bad "$n relays running: keep exactly one";;
esac

echo
[[ $fail == 0 ]] && echo "PREFLIGHT PASSED" || echo "PREFLIGHT FAILED"
exit $fail
