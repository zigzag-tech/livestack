#!/usr/bin/env bash
# Install / update / inspect the Harmony router on requester machines.
#
#   scripts/harmony-router-rollout.sh [host…] [--status] [--rev <sha>] [--fleetd-rev <sha>]
#
#   scripts/harmony-router-rollout.sh <host> --rev <sha> --guard-from <old-sha> [--check-only]
# Guarded mode only updates one installed Linux archive router without fleetd.
# --check-only validates the transfer, source, service, and loadable candidate.
#
# With no host: every machine in HOSTS below. A router is a facade with zero units
# (node-py/examples/harmony-llm/router.py) bound to 127.0.0.1:8188; GPU hosts get
# none. It is pinned to the revision the SERVING nodes report on their /health,
# not to whatever repo-sync last pulled: a router and its targets must agree on
# the routed-request contract, so a GPU redeploy is followed by a rollout.
#
# Idempotent: a second run against an up-to-date host reports "no changes" and
# restarts nothing. After installing, the router must answer a /harmony/route
# dry run that NAMES a target, or the host is reported failed.
#
# A fleetd=1 host's fleet broker runs its OWN source (--fleetd-rev, default
# --rev), shipped as an archive to ~/.local/share/harmony-fleetd/src: the broker
# may need a newer revision than the serving nodes (the MCP endpoint), and the
# router must stay at the serving one. It shares the router's venv.
#
#   HARMONY_ROUTER_PIP_INDEX   pip index for hosts that cannot reach pypi.org
#                              (cn hosts default to a CN mirror)
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/.." && pwd)"
UNIT_DIR="$REPO/node-py/examples/harmony-llm/systemd/router"

# name|ssh target ("local" = this machine)|region|fleet broker for that region|fleetd|archive
# archive: the host cannot reach GitHub or a peer repo, so the pinned source is
# shipped as a `git archive` over ssh and the revision is declared, not read.
# fleetd=1: this host also runs the region's fleet broker (observe-only), `cn` on
# relay-a (moved from node-e 2026-11-21). A host with fleetd=0 that still has
# a harmony-fleetd unit gets it stopped and removed. The `na` broker is
# livestack-fleetd on node-a, not ours.
HOSTS=(
  "node-l|local|cn|http://100.64.220.1:8801|0"
  "node-b|ubuntu@100.64.219.1|na|http://100.64.215.1:8801|0"
  "node-d|ubuntu@100.64.241.1|cn|http://100.64.220.1:8801|0"
  "node-e|ubuntu@100.64.202.1|cn|http://100.64.220.1:8801|0"
  # relay-a: the Nanjing Lighthouse box (DERP + Benchday relay + exit node), cn
  # fleet broker only; its router is just the rollout's health/dry-run harness. It
  # reaches neither GitHub nor a peer repo, so archive; and it authorizes only a few
  # operator keys (node-a, node-b), so run its row from one of those:
  #   ssh 100.64.215.1 'cd <livestack> && scripts/harmony-router-rollout.sh relay-a --rev <sha>'
  "relay-a|ubuntu@100.64.220.1|cn|http://100.64.220.1:8801|1|archive"
  # WSL2 in mirrored-network mode shares loopback with Windows, so this one router
  # also answers 127.0.0.1:8188 for Windows-native callers. `#2222` is the ssh port.
  "node-c|ubuntu@100.64.200.1#2222|cn|http://100.64.220.1:8801|0"
  # The public hub box (Tokyo): neither na nor cn, so no region (vantage = the fleet
  # broker's own probe). Installing the router is additive; pointing the hub at it
  # is a hub env change and a hub restart, which goes through the fenced deploy.
  "public-tokyo|ubuntu@100.64.211.1||http://100.64.215.1:8801|0|archive"
  # node-i: a MacBook (macOS, user `yy`, launchd agent) in China. It has no livestack
  # checkout, and non-interactive ssh there gets no proxy (GitHub unreachable), so
  # its source is shipped as an archive.
  "node-i|yy@100.64.201.1|cn|http://100.64.220.1:8801|0|archive"
)
# What a regional fleet broker watches: every llm node, every embed node, and the cn hosts.
FLEETD_PEERS="http://100.64.230.1:8230/livestack,http://100.64.215.1:8188/livestack,http://100.64.239.1:8188/livestack,http://100.64.241.1:8100/livestack,http://100.64.241.1:8766/livestack,http://100.64.241.1:8844/livestack,http://100.64.251.1:8188/livestack"
FLEETD_LINK_PEERS="node-d=http://100.64.241.1:8799,node-a=http://100.64.215.1:8799,node-g=http://100.64.239.1:8799,node-h=http://100.64.251.1:8799"
# What the cn broker's MCP vocabulary merges beyond its own seeds (the na broker's
# full view, fetched in the background).
FLEETD_MCP_VIEWS="http://100.64.215.1:8801/fleet"
# The serving nodes whose /health says which revision routers must run.
SERVING=(http://100.64.215.1:8188 http://100.64.239.1:8188)
# Where a host that cannot reach GitHub fetches the pinned revision from.
PEER_REPO="ubuntu@100.64.215.1:livestack"
ORIGIN_URL="$(git -C "$REPO" remote get-url origin 2>/dev/null || echo git@github.com:zigzag-tech/livestack.git)"

# The table above names no real host (this repository is shared). The machines you
# actually run it against come from a private file that replaces HOSTS and the FLEETD_* /
# SERVING / PEER_REPO settings: HARMONY_ROUTER_HOSTS_FILE, default
# ~/.config/harmony-router/rollout-hosts.sh (bash, sourced).
ROLLOUT_HOSTS_FILE="${HARMONY_ROUTER_HOSTS_FILE:-$HOME/.config/harmony-router/rollout-hosts.sh}"
if [ -f "$ROLLOUT_HOSTS_FILE" ]; then
  # shellcheck disable=SC1090
  . "$ROLLOUT_HOSTS_FILE"
fi

STATUS=0; REV=""; FLEETD_REV=""; WANT=(); GUARD_FROM=""; GUARD_MODE=activate
while [ $# -gt 0 ]; do
  case "$1" in
    --status) STATUS=1 ;;
    --guard-from) GUARD_FROM="${2:?missing previous revision}"; shift ;;
    --check-only) GUARD_MODE=check ;;
    --rev) REV="$2"; shift ;;
    --fleetd-rev) FLEETD_REV="$2"; shift ;;
    -h|--help) sed -n '2,24p' "$0"; exit 0 ;;
    *) WANT+=("$1") ;;
  esac
  shift
done

serving_rev() {
  local revs=() u r
  for u in "${SERVING[@]}"; do
    r="$(curl -fsS --max-time 8 "$u/health" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("revision",""))' 2>/dev/null || true)"
    [ -n "$r" ] && [ "$r" != unknown ] || { echo "serving node $u reports no revision (redeploy it first)" >&2; return 1; }
    revs+=("$r")
  done
  [ "$(printf '%s\n' "${revs[@]}" | sort -u | wc -l)" = 1 ] \
    || { echo "serving nodes run different revisions: ${revs[*]} — pass --rev to choose" >&2; return 1; }
  echo "${revs[0]}"
}

# The part that runs ON the host. Reads its parameters from the environment.
remote_install() { cat <<'REMOTE'
set -euo pipefail
changed=()
SHARE="$HOME/.local/share/harmony-router"; SRC="$SHARE/src"; VENV="$SHARE/venv"
CONF="$HOME/.config/harmony-router"; mkdir -p "$SHARE" "$CONF"
OS="$(uname -s)"

# 1. source at the pinned revision (a worktree of ~/livestack when there is one).
if [ "${ARCHIVE:-}" = archive ]; then
  [ "$(cat "$SRC/.archive-rev" 2>/dev/null)" = "$REV" ] || { echo "FAILED: archive not shipped" >&2; exit 1; }
elif [ ! -e "$SRC/.git" ]; then
  # A hand-installed source (a symlink or copied tree, seen on the cn hosts
  # 2026-10-19) is not ours to update: keep it beside, then install the worktree.
  if [ -e "$SRC" ] || [ -L "$SRC" ]; then mv "$SRC" "$SRC.replaced-$(date +%Y%m%d-%H%M%S)"; changed+=(replaced-unmanaged-source); fi
  if [ -d "$HOME/livestack/.git" ]; then
    git -C "$HOME/livestack" fetch -q origin 2>/dev/null || true
    git -C "$HOME/livestack" worktree add -q --detach "$SRC" HEAD
  else
    git clone -q --no-checkout "$ORIGIN_URL" "$SRC" || git clone -q --no-checkout "$PEER_REPO" "$SRC"
  fi
  changed+=(source)
fi
if [ "${ARCHIVE:-}" != archive ] && [ "$(git -C "$SRC" rev-parse HEAD)" != "$REV" ]; then
  git -C "$SRC" cat-file -e "$REV^{commit}" 2>/dev/null \
    || git -C "$SRC" fetch -q origin "$REV" 2>/dev/null \
    || git -C "$SRC" fetch -q "$PEER_REPO" "$REV"
  git -C "$SRC" checkout -q --detach "$REV"
  changed+=("rev=$REV")
fi

# A fresh --no-checkout clone already has HEAD at the pinned revision and an
# empty tree: populate it.
if [ "${ARCHIVE:-}" != archive ] && [ ! -f "$SRC/node-py/examples/harmony-llm/router.py" ]; then
  git -C "$SRC" checkout -q -f --detach "$REV"; changed+=(checkout)
fi

# 2. venv with the router's few dependencies (marker = the dependency set).
DEPS="fastapi uvicorn httpx pydantic cryptography"
deps_ok() { "$VENV/bin/python" -c "import fastapi, uvicorn, httpx, pydantic, cryptography" 2>/dev/null; }
if ! deps_ok || [ "$(cat "$SHARE/.deps" 2>/dev/null)" != "$DEPS" ]; then
  idx=(); [ -n "${PIP_INDEX:-}" ] && idx=(--index-url "$PIP_INDEX")
  if command -v uv >/dev/null; then
    uv venv -q "$VENV" && VIRTUAL_ENV="$VENV" uv pip install -q "${idx[@]}" $DEPS
  else
    rm -rf "$VENV"
    if python3 -m venv "$VENV" 2>/dev/null; then
      "$VENV/bin/pip" install -q "${idx[@]}" $DEPS
    else
      # No python3-venv (ensurepip) on this host: a pip-less venv plus get-pip.
      rm -rf "$VENV"; python3 -m venv --without-pip "$VENV"
      curl -fsS https://bootstrap.pypa.io/get-pip.py | "$VENV/bin/python" - -q "${idx[@]}"
      "$VENV/bin/pip" install -q "${idx[@]}" $DEPS
    fi
  fi
  deps_ok || { echo "FAILED: router dependencies did not install" >&2; exit 1; }
  echo "$DEPS" > "$SHARE/.deps"; changed+=(venv)
fi

# 3. env file (no fleet token, ever).
want_env="HARMONY_LLM_FLEET_URL=$FLEET_URL
LIVESTACK_NODE_REGION=$REGION
HARMONY_ROUTER_HOST=127.0.0.1
HARMONY_ROUTER_PORT=8188
HARMONY_ROUTER_ID=router-$NAME
HARMONY_DEMAND_LOG_AGE_DAYS=21"
[ "${ARCHIVE:-}" = archive ] && want_env="$want_env
HARMONY_ROUTER_REV=$REV"
if [ "$(cat "$CONF/env" 2>/dev/null)" != "$want_env" ]; then
  printf '%s\n' "$want_env" > "$CONF/env"; changed+=(env)
fi

# 4. the service.
restart=0
if [ "$OS" = Darwin ]; then
  PLIST="$HOME/Library/LaunchAgents/io.zztech.harmony-router.plist"; mkdir -p "$(dirname "$PLIST")" "$HOME/Library/Logs"
  envxml="$(while IFS== read -r k v; do printf '    <key>%s</key><string>%s</string>\n' "$k" "$v"; done <<<"$want_env")"
  rendered="$(ENVXML="$envxml" T="$PLIST_TEMPLATE" python3 -c 'import os; print(os.environ["T"].replace("__HOME__", os.environ["HOME"]).replace("__ENV__", os.environ["ENVXML"]), end="")')"
  if [ "$(cat "$PLIST" 2>/dev/null)" != "$rendered" ]; then
    printf '%s\n' "$rendered" > "$PLIST"; plutil -lint "$PLIST" >/dev/null; changed+=(plist); restart=1
  fi
  # launchd keeps the definition it loaded: `kickstart -k` after a plist change
  # restarts the OLD env (seen 2026-11-21: node-i kept its old fleet URL). Reload it.
  if [ "$restart" = 1 ] && launchctl print "gui/$(id -u)/io.zztech.harmony-router" >/dev/null 2>&1; then
    launchctl bootout "gui/$(id -u)/io.zztech.harmony-router" 2>/dev/null || true
    for _ in $(seq 1 20); do launchctl print "gui/$(id -u)/io.zztech.harmony-router" >/dev/null 2>&1 || break; sleep 0.5; done
  fi
  launchctl print "gui/$(id -u)/io.zztech.harmony-router" >/dev/null 2>&1 || { launchctl bootstrap "gui/$(id -u)" "$PLIST"; changed+=(started); restart=0; }
  if [ "$restart" = 1 ] || [[ " ${changed[*]:-} " == *" rev="* ]] || [[ " ${changed[*]:-} " == *" env "* ]]; then
    launchctl kickstart -k "gui/$(id -u)/io.zztech.harmony-router"
  fi
else
  UD="$HOME/.config/systemd/user"; mkdir -p "$UD"
  if [ "$(cat "$UD/harmony-router.service" 2>/dev/null)" != "$UNIT" ]; then
    printf '%s\n' "$UNIT" > "$UD/harmony-router.service"; systemctl --user daemon-reload; changed+=(unit); restart=1
  fi
  loginctl show-user "$USER" -p Linger 2>/dev/null | grep -q yes || { sudo -n loginctl enable-linger "$USER" 2>/dev/null || loginctl enable-linger "$USER"; changed+=(linger); }
  systemctl --user is-enabled harmony-router >/dev/null 2>&1 || { systemctl --user enable harmony-router >/dev/null 2>&1; changed+=(enabled); }
  if ! systemctl --user is-active harmony-router >/dev/null; then
    systemctl --user start harmony-router; changed+=(started)
  elif [ "$restart" = 1 ] || [[ " ${changed[*]:-} " == *" rev="* ]] || [[ " ${changed[*]:-} " == *" env "* ]]; then
    systemctl --user restart harmony-router
  fi
fi

# 4b. the region's fleet broker, where this host is the one (Linux only).
if [ "${FLEETD:-0}" = 1 ] && [ "$OS" != Darwin ]; then
  want_fenv="LIVESTACK_HOST_ID=$NAME
LIVESTACK_PEERS=$FLEETD_PEERS
LIVESTACK_LINK_PEERS=$FLEETD_LINK_PEERS
HARMONY_MCP_VIEWS=$FLEETD_MCP_VIEWS
HARMONY_FLEETD_REV=$FLEETD_REV"
  [ "$(cat "$HOME/.local/share/harmony-fleetd/src/.archive-rev" 2>/dev/null)" = "$FLEETD_REV" ] \
    || { echo "FAILED: fleetd archive not shipped" >&2; exit 1; }
  frestart=0
  if [ "$(cat "$CONF/fleetd.env" 2>/dev/null)" != "$want_fenv" ]; then
    printf '%s\n' "$want_fenv" > "$CONF/fleetd.env"; changed+=(fleetd-env); frestart=1
  fi
  if [ "$(cat "$UD/harmony-fleetd.service" 2>/dev/null)" != "$FLEETD_UNIT" ]; then
    printf '%s\n' "$FLEETD_UNIT" > "$UD/harmony-fleetd.service"; systemctl --user daemon-reload; changed+=(fleetd-unit); frestart=1
  fi
  systemctl --user is-enabled harmony-fleetd >/dev/null 2>&1 || { systemctl --user enable harmony-fleetd >/dev/null 2>&1; changed+=(fleetd-enabled); }
  if ! systemctl --user is-active harmony-fleetd >/dev/null; then systemctl --user start harmony-fleetd; changed+=(fleetd-started)
  elif [ "$frestart" = 1 ] || [[ " ${changed[*]:-} " == *" venv "* ]]; then systemctl --user restart harmony-fleetd; fi
  for _ in $(seq 1 30); do curl -fsS --max-time 3 http://127.0.0.1:8801/fleet >/dev/null 2>&1 && break; sleep 1; done
  curl -fsS --max-time 5 http://127.0.0.1:8801/fleet | python3 -c '
import json,sys
v=json.load(sys.stdin)
rows=[(h,n.get("peer"),n.get("region"),n.get("state")) for h,row in v["hosts"].items() for n in row.get("nodes",[])]
print("fleetd: %d node(s): %s" % (len(rows), "; ".join("%s %s %s" % (h,r,s) for h,_p,r,s in rows)))' \
    || { echo "FAILED: regional fleet broker not answering on :8801" >&2; exit 1; }
elif [ "$OS" != Darwin ] && [ -f "$UD/harmony-fleetd.service" ]; then
  # The region's broker moved off this host: retire the old copy.
  systemctl --user disable --now harmony-fleetd >/dev/null 2>&1 || true
  rm -rf "$UD/harmony-fleetd.service" "$CONF/fleetd.env" "$HOME/.local/share/harmony-fleetd"; systemctl --user daemon-reload; changed+=(fleetd-retired)
fi

# 5. it must come up at the pinned revision and name a target.
# (macOS scans a freshly built venv on its first launch; 60+ s is not unusual)
for _ in $(seq 1 120); do
  h="$(curl -fsS --max-time 3 http://127.0.0.1:8188/health 2>/dev/null || true)"
  [[ "$h" == *"\"revision\":\"$REV"* ]] && break
  sleep 1
done
[[ "$h" == *"\"revision\":\"$REV"* ]] || { echo "FAILED: router not healthy at $REV: $h" >&2; exit 1; }
echo "${changed[*]:-no changes}" > "$SHARE/.last-run"
echo "CHANGED: ${changed[*]:-no changes}"
REMOTE
}

dry_run() { cat <<'REMOTE'
# A freshly started regional fleet broker needs a few seconds to learn its nodes.
for _ in 1 2 3 4 5 6 7 8; do
  r="$(curl -fsS --max-time 15 -X POST http://127.0.0.1:8188/harmony/route -H 'content-type: application/json' \
    -d '{"model":"require:class=llm","messages":[{"role":"user","content":"x"}]}')" || r=""   # a just-started router answers 503 until its fleet view loads
  printf '%s' "$r" | grep -q '"chosen":"http' && break
  sleep 3
done
[ -n "$r" ] || { echo "dry run: router unreachable"; exit 1; }
printf '%s' "$r" | python3 -c '
import json,sys
d=json.load(sys.stdin); f=d["fleet"]
print("dry run: chosen=%s expect=%s vantage=%s decision=%s" % (f.get("chosen"), f.get("expect"), f.get("vantage"), f.get("decision")))
sys.exit(0 if f.get("chosen") else 2)'
REMOTE
}

status_script() { cat <<'REMOTE'
h="$(curl -fsS --max-time 3 http://127.0.0.1:8188/health 2>/dev/null)" || { echo "health: router not running"; exit 1; }
printf '%s' "$h" | python3 -c 'import json,sys; d=json.load(sys.stdin); print("health: role=%s revision=%s region=%s fleet=%s contract=%s" % (d.get("role"),d.get("revision","")[:12],d.get("region"),d.get("fleet_url"),d.get("contract")))'
REMOTE
}

run_on() {  # run_on <ssh-target|local> <script-text> [VAR=value…]
  local target="$1" script="$2"; shift 2
  local envs=("$@")
  if [ "$target" = local ]; then env "${envs[@]}" bash -c "$script"
  else
    local port=22; [[ "$target" == *"#"* ]] && { port="${target#*#}"; target="${target%%#*}"; }
    ssh -p "$port" -o ConnectTimeout=10 -o BatchMode=yes "$target" "$(printf '%q ' env "${envs[@]}") bash -s" <<<"$script"
  fi
}

# Ship node-py at $REV as a tarball (no git on the far side needed), into
# ~/.local/share/<dir>/src (harmony-router by default).
ship_archive() {
  local target="$1" rev="$2" dir="${3:-harmony-router}" port=22
  [[ "$target" == *"#"* ]] && { port="${target#*#}"; target="${target%%#*}"; }
  git -C "$REPO" archive --format=tar "$rev" node-py | ssh -p "$port" -o BatchMode=yes "$target" \
    'set -e; d="$HOME/.local/share/'"$dir"'/src"; rm -rf "$d"; mkdir -p "$d"; tar -x -C "$d"; echo '"$rev"' > "$d/.archive-rev"'
}

if [ "$GUARD_MODE" = check ] || [ -n "$GUARD_FROM" ]; then
  if [ "$STATUS" != 0 ] || [ "${#WANT[@]}" != 1 ] || [ -n "$FLEETD_REV" ] ||
      [[ ! "$GUARD_FROM" =~ ^[0-9a-f]{7,40}$ || ! "$REV" =~ ^[0-9a-f]{7,40}$ ]]; then
    echo "FAILED: guarded rollout requires one host, --guard-from <old-sha> and --rev <sha>" >&2
    exit 2
  fi
  rows=()
  for row in "${HOSTS[@]}"; do
    if [ "${row%%|*}" = "${WANT[0]}" ]; then rows+=("$row"); fi
  done
  [ "${#rows[@]}" = 1 ] || { echo "FAILED: unknown or ambiguous requester" >&2; exit 2; }
  IFS='|' read -r name target region fleet fleetd archive <<<"${rows[0]}"
  [ "$fleetd" = 0 ] && [ "${archive:-}" = archive ] || {
    echo "FAILED: guard requires an archive requester without fleetd" >&2; exit 2; }
  prior="$(git -C "$REPO" rev-parse --verify "$GUARD_FROM^{commit}")"
  pin="$(git -C "$REPO" rev-parse --verify "$REV^{commit}")"
  echo "== $name (guarded archive)"
  python3 "$HERE/guard_router_archive.py" send "$target" "$name" "$fleet" "$region" "$prior" "$pin" "$GUARD_MODE"
  if [ "$GUARD_MODE" = activate ]; then
    run_on "$target" "$(status_script)"
    run_on "$target" "$(dry_run)"
  fi
  exit 0
fi

rc=0
[ "$STATUS" = 1 ] || { [ -n "$REV" ] || REV="$(serving_rev)"
  # Hosts fetch the pin by name, and `git fetch <remote> <short-sha>` fails
  # ("couldn't find remote ref"): expand to the full sha when this repo has it.
  REV="$(git -C "$REPO" rev-parse --verify -q "$REV^{commit}" 2>/dev/null || echo "$REV")"
  echo "pinned revision: $REV"
  FLEETD_REV="$(git -C "$REPO" rev-parse --verify -q "${FLEETD_REV:-$REV}^{commit}" 2>/dev/null || echo "${FLEETD_REV:-$REV}")"
  echo "fleetd revision: $FLEETD_REV"; }
for row in "${HOSTS[@]}"; do
  IFS='|' read -r name target region fleet fleetd archive <<<"$row"
  if [ ${#WANT[@]} -gt 0 ]; then
    hit=0; for w in "${WANT[@]}"; do [ "$w" = "$name" ] && hit=1; done; [ $hit = 1 ] || continue
  fi
  echo "== $name ($region, fleet $fleet)"
  if [ "$STATUS" = 0 ]; then
    pip_index="${HARMONY_ROUTER_PIP_INDEX:-}"
    [ -z "$pip_index" ] && [ "$region" = cn ] && pip_index="https://pypi.tuna.tsinghua.edu.cn/simple"
    if [ "${archive:-}" = archive ]; then
      ship_archive "$target" "$REV" || { rc=1; continue; }
    fi
    if [ "$fleetd" = 1 ]; then
      ship_archive "$target" "$FLEETD_REV" harmony-fleetd || { rc=1; continue; }
    fi
    run_on "$target" "$(remote_install)" \
      "ARCHIVE=${archive:-}" \
      "REV=$REV" "NAME=$name" "REGION=$region" "FLEET_URL=$fleet" "PIP_INDEX=$pip_index" \
      "ORIGIN_URL=$ORIGIN_URL" "PEER_REPO=$PEER_REPO" \
      "FLEETD=$fleetd" "FLEETD_REV=$FLEETD_REV" "FLEETD_PEERS=$FLEETD_PEERS" "FLEETD_LINK_PEERS=$FLEETD_LINK_PEERS" \
      "FLEETD_MCP_VIEWS=$FLEETD_MCP_VIEWS" \
      "FLEETD_UNIT=$(cat "$UNIT_DIR/harmony-fleetd.service")" \
      "UNIT=$(cat "$UNIT_DIR/harmony-router.service")" \
      "PLIST_TEMPLATE=$(cat "$UNIT_DIR/io.zztech.harmony-router.plist")" || { rc=1; continue; }
  fi
  run_on "$target" "$(status_script)" || { rc=1; continue; }
  run_on "$target" "$(dry_run)" || rc=1
done
exit $rc
