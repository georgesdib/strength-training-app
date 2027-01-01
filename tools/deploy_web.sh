#!/usr/bin/env bash
# Deploy strength-coach-web: sync the checkout, rebuild the Rust resolver CLI,
# restart the web service and the intelligence MCP service, and verify both.
set -euo pipefail

SERVICE=strength-coach-web.service
MCP_SERVICE=strength-intelligence-mcp.service
HEALTH_URL=${WEB_HEALTH_URL:-http://127.0.0.1:8000/}
SYNC=1
INSTALL_DEPS=0

usage() {
  cat <<'EOF'
Usage: tools/deploy_web.sh [--no-sync] [--install-deps]

Deploy strength-coach-web from its checkout. By default the script:
  1. requires a clean tree and fast-forwards the current branch to its upstream;
  2. rebuilds rust/target/release/resolver-cli with --release --locked;
  3. restarts strength-coach-web.service;
  4. waits for the web health endpoint and reports the commit, CLI hash and PID;
  5. restarts strength-intelligence-mcp.service, which runs from the same
     checkout, and waits until its new process is listening. It is skipped when
     the unit is not installed or was stopped on purpose (inactive).

Set WEB_HEALTH_URL to check a different URL (default http://127.0.0.1:8000/).

Options:
  --no-sync        deploy the checkout as-is; do not fetch/fast-forward
  --install-deps   also reinstall the Python requirements and editable package
  -h, --help       show this help
EOF
}

while (($#)); do
  case "$1" in
    --no-sync) SYNC=0 ;;
    --install-deps) INSTALL_DEPS=1 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "error: unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

if ! command -v systemctl >/dev/null 2>&1; then
  echo "error: systemctl is required" >&2
  exit 1
fi
if ! command -v curl >/dev/null 2>&1; then
  echo "error: curl is required for the health check" >&2
  exit 1
fi
if ! systemctl --no-ask-password cat "$SERVICE" >/dev/null 2>&1; then
  echo "error: unit $SERVICE is not installed" >&2
  exit 1
fi

SERVICE_ROOT="$(systemctl --no-ask-password show -p WorkingDirectory --value "$SERVICE")"
if [[ -n "$SERVICE_ROOT" && "$SERVICE_ROOT" != "$ROOT" ]]; then
  echo "error: run this script from the service checkout ($SERVICE_ROOT), not $ROOT" >&2
  exit 1
fi
SERVICE_USER="$(systemctl --no-ask-password show -p User --value "$SERVICE")"
if [[ -n "$SERVICE_USER" && "$(id -un)" != "$SERVICE_USER" ]]; then
  echo "error: run this script as the service user ($SERVICE_USER), not $(id -un)" >&2
  exit 1
fi

# The MCP service is optional. Decide before touching anything whether it is
# restarted: a unit the operator stopped (inactive) is not started by a deploy.
RESTART_MCP=0
if ! systemctl --no-ask-password cat "$MCP_SERVICE" >/dev/null 2>&1; then
  echo "Note: $MCP_SERVICE is not installed; skipping it"
elif [[ "$(systemctl --no-ask-password show -p ActiveState --value "$MCP_SERVICE")" == inactive ]]; then
  echo "Note: $MCP_SERVICE is stopped; leaving it stopped"
else
  MCP_ROOT="$(systemctl --no-ask-password show -p WorkingDirectory --value "$MCP_SERVICE")"
  if [[ -n "$MCP_ROOT" && "$MCP_ROOT" != "$ROOT" ]]; then
    echo "error: $MCP_SERVICE runs from $MCP_ROOT, not $ROOT" >&2
    exit 1
  fi
  if ! command -v ss >/dev/null 2>&1; then
    echo "error: ss is required to check $MCP_SERVICE" >&2
    exit 1
  fi
  RESTART_MCP=1
fi

cd "$ROOT"
if ! git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  echo "error: $ROOT is not a Git worktree" >&2
  exit 1
fi
if [[ -n "$(git status --porcelain)" ]]; then
  echo "error: the service checkout has uncommitted changes; commit or stash them before deploying" >&2
  git status --short
  exit 1
fi

if ((SYNC)); then
  branch="$(git branch --show-current)"
  if [[ -z "$branch" ]]; then
    echo "error: detached HEAD; check out a branch or rerun with --no-sync" >&2
    exit 1
  fi
  if ! upstream="$(git rev-parse --abbrev-ref --symbolic-full-name '@{upstream}' 2>/dev/null)"; then
    echo "error: branch '$branch' has no upstream" >&2
    exit 1
  fi
  remote="${upstream%%/*}"
  remote_branch="${upstream#*/}"
  echo "Syncing $branch from $upstream..."
  GIT_TERMINAL_PROMPT=0 git fetch "$remote" "$remote_branch"
  git merge --ff-only "$upstream"
fi

branch="$(git branch --show-current || true)"
commit="$(git rev-parse --short HEAD)"
echo "Deploying ${branch:-detached}@${commit} from $ROOT"

if ! command -v cargo >/dev/null 2>&1; then
  if [[ -x "${HOME:-}/.cargo/bin/cargo" ]]; then
    export PATH="${HOME}/.cargo/bin:$PATH"
  elif [[ -n "${CARGO_HOME:-}" && -x "$CARGO_HOME/bin/cargo" ]]; then
    export PATH="$CARGO_HOME/bin:$PATH"
  fi
fi
if ! command -v cargo >/dev/null 2>&1; then
  echo "error: cargo not found; install Rust or add it to PATH" >&2
  exit 1
fi

echo "Building the locked release resolver CLI..."
cargo build --manifest-path "$ROOT/rust/Cargo.toml" --release --locked -p resolver-cli
CLI="$ROOT/rust/target/release/resolver-cli"
if [[ ! -x "$CLI" ]]; then
  echo "error: expected the resolver CLI at $CLI" >&2
  exit 1
fi
cli_sha="$(sha256sum "$CLI" | awk '{print $1}')"
cli_time="$(stat -c '%y' "$CLI")"
echo "Rust CLI: $CLI"
echo "  built: $cli_time"
echo "  sha256: $cli_sha"

if ((INSTALL_DEPS)); then
  if [[ ! -x "$ROOT/.venv/bin/python" ]]; then
    echo "error: expected the virtualenv at $ROOT/.venv" >&2
    exit 1
  fi
  echo "Installing Python dependencies..."
  "$ROOT/.venv/bin/python" -m pip install -r requirements.lock
  "$ROOT/.venv/bin/python" -m pip install --no-deps -e ".[intelligence]"
fi

echo "Restarting $SERVICE..."
systemctl --no-ask-password restart "$SERVICE"

healthy=0
for _ in $(seq 1 30); do
  if systemctl --no-ask-password is-active --quiet "$SERVICE" &&
     curl -fsS --max-time 2 -o /dev/null "$HEALTH_URL"; then
    healthy=1
    break
  fi
  sleep 1
done
if ((healthy == 0)); then
  echo "error: $SERVICE did not become healthy at $HEALTH_URL" >&2
  systemctl --no-ask-password status --no-pager "$SERVICE" >&2 || true
  echo "Check logs with: journalctl -u $SERVICE -n 50 --no-pager" >&2
  exit 1
fi

pid="$(systemctl --no-ask-password show -p MainPID --value "$SERVICE")"
echo "Deployed ${branch:-detached}@${commit}"
echo "Service $SERVICE (PID $pid) is healthy at $HEALTH_URL"

if ((RESTART_MCP)); then
  echo "Restarting $MCP_SERVICE..."
  systemctl --no-ask-password restart "$MCP_SERVICE"
  # The unit never restarts itself, so a startup failure stays down. Its bind
  # address is host configuration: check that the new process is listening.
  mcp_healthy=0
  for _ in $(seq 1 30); do
    mcp_pid="$(systemctl --no-ask-password show -p MainPID --value "$MCP_SERVICE")"
    if [[ "$mcp_pid" != 0 ]] &&
       systemctl --no-ask-password is-active --quiet "$MCP_SERVICE" &&
       [[ "$(ss -ltnpH)" == *"pid=$mcp_pid,"* ]]; then
      mcp_healthy=1
      break
    fi
    sleep 1
  done
  if ((mcp_healthy == 0)); then
    echo "error: $MCP_SERVICE did not start listening (the web deploy succeeded)" >&2
    systemctl --no-ask-password status --no-pager "$MCP_SERVICE" >&2 || true
    echo "Check logs with: journalctl -u $MCP_SERVICE -n 50 --no-pager" >&2
    exit 1
  fi
  echo "Service $MCP_SERVICE (PID $mcp_pid) is listening"
fi
