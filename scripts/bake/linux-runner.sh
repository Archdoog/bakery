#!/bin/bash
# Prepare the unregistered Linux runner during a golden bake.
set -euo pipefail
VERSION="${1:?Runner version is required}"
[[ "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "Invalid runner version" >&2; exit 1; }
RUNNER_DIR="$HOME/actions-runner"
if compgen -G "$RUNNER_DIR/.runner*" >/dev/null \
    || compgen -G "$RUNNER_DIR/.credentials*" >/dev/null \
    || [[ -e "$RUNNER_DIR/.service" ]]; then
  echo "The root image contains runner registration or service files. Use an unregistered root image." >&2
  exit 1
fi
rm -rf "$RUNNER_DIR"
mkdir -p "$RUNNER_DIR"
cd "$RUNNER_DIR"
curl -fsSL -o runner.tar.gz \
  "https://github.com/actions/runner/releases/download/v${VERSION}/actions-runner-linux-arm64-${VERSION}.tar.gz"
tar xzf runner.tar.gz
rm runner.tar.gz
sudo ./bin/installdependencies.sh
[[ "$(./bin/Runner.Listener --version)" == "$VERSION" ]]
HOOK_DIR="$RUNNER_DIR/runner-hooks"
mkdir -p "$HOOK_DIR"
cat >"$HOOK_DIR/job-completed.sh" <<'HOOK'
#!/bin/bash
# Hook errors must not fail a completed job.
set -u
RUNNER_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WORK="$RUNNER_ROOT/_work"

rm -rf "$WORK/_temp"/* 2>/dev/null || true
find "$WORK/_actions" -mindepth 1 -maxdepth 3 -type d -mtime +7 \
    -exec rm -rf {} + 2>/dev/null || true
find "$RUNNER_ROOT/_diag" -type f -mtime +7 -delete 2>/dev/null || true

df -h / 2>/dev/null | awk 'NR==2 {printf "[hook] disk: %s used of %s (%s)\n",$3,$2,$5}'
exit 0
HOOK
chmod +x "$HOOK_DIR/job-completed.sh"

{
  NEW_PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/snap/bin"
  echo "COREPACK_ENABLE_DOWNLOAD_PROMPT=0"
  echo "RUNNER_TOOL_CACHE=/opt/hostedtoolcache"
  if [[ -d /opt/android-sdk ]]; then
    echo "ANDROID_HOME=/opt/android-sdk"
    echo "ANDROID_SDK_ROOT=/opt/android-sdk"
    NEW_PATH="$NEW_PATH:/opt/android-sdk/cmdline-tools/latest/bin:/opt/android-sdk/platform-tools"
  fi
  [[ -d "$HOME/.cargo/bin" ]]  && NEW_PATH="$NEW_PATH:$HOME/.cargo/bin"
  [[ -d "$HOME/.local/bin" ]]  && NEW_PATH="$NEW_PATH:$HOME/.local/bin"
  echo "PATH=$NEW_PATH"
  echo "ACTIONS_RUNNER_HOOK_JOB_COMPLETED=$HOOK_DIR/job-completed.sh"
} > .env
printf '%s\n' "$NEW_PATH" > .path

printf '%s\n' "$VERSION" > .bakery-runner-version
