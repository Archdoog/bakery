#!/bin/bash
# Register and start the baked GitHub Actions runner inside a macOS guest.
# Run via SSH from the host. The first five arguments are required.
# Args: ORG REGISTRATION_TOKEN NAME LABELS_CSV RUNNER_VERSION [EPHEMERAL]
set -euo pipefail

ORG="$1"
TOKEN="$2"
NAME="$3"
LABELS="$4"
VERSION="$5"
EPHEMERAL="${6:-false}"
set --
if [[ "$EPHEMERAL" == "true" ]]; then
  set -- --ephemeral
fi

RUNNER_DIR="$HOME/actions-runner"
if [[ ! -f "$RUNNER_DIR/.bakery-runner-version" ]]; then
  echo "The macOS golden has no prepared runner. Rebuild it with bakery build macos." >&2
  exit 1
fi
cd "$RUNNER_DIR"
BAKED_VERSION="$(cat .bakery-runner-version)"
if [[ "$VERSION" != latest && "$VERSION" != "$BAKED_VERSION" ]]; then
  echo "The requested runner version differs from the golden. Rebuild the macOS golden." >&2
  exit 1
fi
if [[ ! "$BAKED_VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] \
    || [[ ! -x ./config.sh || ! -s bin/darwin.svc.sh.template || ! -s .env || ! -x runner-hooks/job-completed.sh ]] \
    || [[ "$(./bin/Runner.Listener --version)" != "$BAKED_VERSION" ]]; then
  echo "The baked runner is incomplete. Rebuild the macOS golden." >&2
  exit 1
fi

# A paused VM can have a stale clock and fail GitHub token validation.
sudo /usr/bin/sntp -sS "${BAKERY_NTP_SERVER:-time.apple.com}" >/dev/null 2>&1 || true

# Stop any prior listener/service so --replace can reconfigure cleanly.
./svc.sh stop 2>/dev/null || true
./svc.sh uninstall 2>/dev/null || true
pkill -f Runner.Listener || true
sleep 1

rm -f .runner* .credentials*

mkdir -p "$HOME/bakery-diagnostics"
python3 /tmp/bakery-readiness.py 2>&1 | tee "$HOME/bakery-diagnostics/startup.log"

set -a
source .env
set +a

./config.sh \
  --url    "https://github.com/${ORG}" \
  --token  "${TOKEN}" \
  --name   "${NAME}" \
  --labels "${LABELS}" \
  --unattended --replace --disableupdate "$@"

# The service starts the runner after guest login.
./svc.sh install
./svc.sh start
echo "actions-runner started as launchd service"
