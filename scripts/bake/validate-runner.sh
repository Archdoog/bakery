#!/bin/bash
# Check the baked runner without registration or downloads.
set -euo pipefail
cd "$HOME/actions-runner"
if compgen -G '.runner*' >/dev/null || compgen -G '.credentials*' >/dev/null; then
  echo "The golden contains runner registration files. Use an unregistered root image." >&2
  exit 1
fi
if [[ ! -x config.sh || ! -s .env || ! -x runner-hooks/job-completed.sh ]]; then
  echo "The baked runner is incomplete." >&2
  exit 1
fi
if [[ ! -s bin/systemd.svc.sh.template && ! -s bin/darwin.svc.sh.template ]]; then
  echo "The baked runner has no service template." >&2
  exit 1
fi
[[ "$(./bin/Runner.Listener --version)" == "$(cat .bakery-runner-version)" ]]
set -a
source .env
set +a
java -version
python3 /tmp/bakery-cache-java.py --verify
node --version
corepack --version
python3 --version
if [[ "$(uname -s)" == Linux ]]; then
  gh --version
  gh_fields=$(GH_TOKEN=validation-only gh issue view 1 --repo cli/cli --json 2>&1 || true)
  [[ "$gh_fields" == *closedByPullRequestsReferences* ]]
  jq --version
fi
rustc --version
cargo fmt --version
cargo clippy --version
just --version
uv --version
echo "The baked runner is ready."
