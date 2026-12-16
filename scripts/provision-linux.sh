#!/bin/bash
# Register and start the baked GitHub Actions runner inside a Linux guest.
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
  echo "The Ubuntu golden has no prepared runner. Rebuild it with bakery build ubuntu." >&2
  exit 1
fi
cd "$RUNNER_DIR"
BAKED_VERSION="$(cat .bakery-runner-version)"
if [[ "$VERSION" != latest && "$VERSION" != "$BAKED_VERSION" ]]; then
  echo "The requested runner version differs from the golden. Rebuild the Ubuntu golden." >&2
  exit 1
fi
if [[ ! "$BAKED_VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] \
    || [[ ! -x ./config.sh || ! -s bin/systemd.svc.sh.template || ! -s .env || ! -x runner-hooks/job-completed.sh ]] \
    || [[ "$(./bin/Runner.Listener --version)" != "$BAKED_VERSION" ]]; then
  echo "The baked runner is incomplete. Rebuild the Ubuntu golden." >&2
  exit 1
fi

sudo ./svc.sh stop 2>/dev/null || true
sudo ./svc.sh uninstall 2>/dev/null || true
pkill -f Runner.Listener || true
sleep 1

mkdir -p "$HOME/bakery-diagnostics"
python3 /tmp/bakery-readiness.py --boot-only 2>&1 | tee "$HOME/bakery-diagnostics/startup.log"

# config.sh refuses if the runner is still configured locally; force-clean.
rm -f .runner* .credentials*

set -a
source .env
set +a

./config.sh \
  --url    "https://github.com/${ORG}" \
  --token  "${TOKEN}" \
  --name   "${NAME}" \
  --labels "${LABELS}" \
  --unattended --replace --disableupdate "$@"

# The service starts the runner after a guest reboot.
sudo ./svc.sh install "$USER"
sudo ./svc.sh start
echo "actions-runner started as systemd service"
