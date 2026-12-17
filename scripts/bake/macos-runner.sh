#!/bin/bash
# Prepare the unregistered macOS runner during a golden bake.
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
  "https://github.com/actions/runner/releases/download/v${VERSION}/actions-runner-osx-arm64-${VERSION}.tar.gz"
tar xzf runner.tar.gz
rm runner.tar.gz
[[ "$(./bin/Runner.Listener --version)" == "$VERSION" ]]
NTP_SERVER="${BAKERY_NTP_SERVER:-time.apple.com}"
sudo systemsetup -setnetworktimeserver "$NTP_SERVER" >/dev/null 2>&1 || true
sudo systemsetup -setusingnetworktime on             >/dev/null 2>&1 || true

sudo tee /Library/LaunchDaemons/com.bakery.timesync.plist >/dev/null <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.bakery.timesync</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/sntp</string>
    <string>-sS</string>
    <string>${NTP_SERVER}</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>StartInterval</key>
  <integer>300</integer>
</dict>
</plist>
PLIST
sudo launchctl bootout   system /Library/LaunchDaemons/com.bakery.timesync.plist 2>/dev/null || true
sudo launchctl bootstrap system /Library/LaunchDaemons/com.bakery.timesync.plist

HOOK_DIR="$RUNNER_DIR/runner-hooks"
mkdir -p "$HOOK_DIR"
cat >"$HOOK_DIR/job-completed.sh" <<'HOOK'
#!/bin/bash
set -u
RUNNER_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WORK="$RUNNER_ROOT/_work"

rm -rf "$WORK/_temp"/* 2>/dev/null || true
find "$WORK/_actions" -mindepth 1 -maxdepth 3 -type d -mtime +7 \
    -exec rm -rf {} + 2>/dev/null || true
find "$RUNNER_ROOT/_diag" -type f -mtime +7 -delete 2>/dev/null || true

DD_DIRS=(
  "$HOME/Library/Developer/Xcode/DerivedData"
  "$HOME/.derived-data"
)
if [ -n "${RUNNER_DERIVED_DATA_DIRS:-}" ]; then
  IFS=':' read -r -a _extra <<< "$RUNNER_DERIVED_DATA_DIRS"
  DD_DIRS+=("${_extra[@]}")
fi

for DD in "${DD_DIRS[@]}"; do
  [ -n "$DD" ] && [ -d "$DD" ] || continue
  rm -rf "$DD/ModuleCache.noindex" 2>/dev/null || true
  find "$DD" -mindepth 1 -maxdepth 1 -type d -mtime +7 \
      -exec rm -rf {} + 2>/dev/null || true
done

MIN_FREE_GB="${RUNNER_DISK_MIN_FREE_GB:-15}"
FREE_GB="$(df -g / 2>/dev/null | awk 'NR==2 {print $4}')"
if [ -n "$FREE_GB" ] && [ "$FREE_GB" -lt "$MIN_FREE_GB" ]; then
  echo "[hook] free ${FREE_GB}G < ${MIN_FREE_GB}G floor — aggressive DerivedData sweep"
  for DD in "${DD_DIRS[@]}"; do
    [ -n "$DD" ] && [ -d "$DD" ] || continue
    find "$DD" -mindepth 1 -maxdepth 1 -exec rm -rf {} + 2>/dev/null || true
  done
  find "$WORK" -type d -name DerivedData -prune -exec rm -rf {} + 2>/dev/null || true
fi

df -h / 2>/dev/null | awk 'NR==2 {printf "[hook] disk: %s used of %s (%s)\n",$3,$2,$5}'
exit 0
HOOK
chmod +x "$HOOK_DIR/job-completed.sh"

{
  echo "COREPACK_ENABLE_DOWNLOAD_PROMPT=0"
  echo "RUNNER_TOOL_CACHE=/opt/hostedtoolcache"
  NEW_PATH="/opt/homebrew/bin:/opt/homebrew/sbin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
  ANDROID_ROOT="$HOME/Library/Android/sdk"
  if [[ -d "$ANDROID_ROOT" ]]; then
    echo "ANDROID_HOME=$ANDROID_ROOT"
    echo "ANDROID_SDK_ROOT=$ANDROID_ROOT"
    NEW_PATH="$NEW_PATH:$ANDROID_ROOT/cmdline-tools/latest/bin:$ANDROID_ROOT/platform-tools:$ANDROID_ROOT/emulator"
    if [[ -d "$ANDROID_ROOT/ndk" ]]; then
      NDK_VER="$(ls -1 "$ANDROID_ROOT/ndk" | sort -V | tail -1)"
      if [[ -n "$NDK_VER" ]]; then
        echo "ANDROID_NDK_HOME=$ANDROID_ROOT/ndk/$NDK_VER"
        echo "ANDROID_NDK_ROOT=$ANDROID_ROOT/ndk/$NDK_VER"
      fi
    fi
  fi
  if JH="$(/usr/libexec/java_home -v 21 2>/dev/null)"; then
    echo "JAVA_HOME=$JH"
    NEW_PATH="$JH/bin:$NEW_PATH"
  fi
  NEW_PATH="$HOME/.local/bin:$NEW_PATH"
  if [[ -d "$HOME/.cargo/bin" ]]; then
    NEW_PATH="$HOME/.cargo/bin:$NEW_PATH"
  fi
  echo "PATH=$NEW_PATH"
  echo "ACTIONS_RUNNER_HOOK_JOB_COMPLETED=$HOOK_DIR/job-completed.sh"
} > .env
printf '%s\n' "$NEW_PATH" > .path

printf '%s\n' "$VERSION" > .bakery-runner-version
