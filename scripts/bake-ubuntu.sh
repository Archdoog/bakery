#!/bin/bash
# Bake a Linux golden VM: Temurin 21, Node 24 LTS + corepack, uv, rustup.
# BAKE_SOURCE selects the root image. The first argument names the golden (default: "ubuntu").
#
# Usage:
#   scripts/bake-ubuntu.sh               # -> local VM "ubuntu"
#   scripts/bake-ubuntu.sh my-ubuntu     # -> local VM "my-ubuntu"
#
# Env overrides:
#   BAKE_CPU       cores during bake (default 6)
#   BAKE_MEM_MB    memory during bake, MB (default 8192)
#   BAKE_DISK_GB   disk size for the golden (default 40)
set -euo pipefail

readonly HERE="$(cd "$(dirname "$0")" && pwd)"
readonly SOURCE_IMAGE="${BAKE_SOURCE:-ghcr.io/cirruslabs/ubuntu:latest}"
readonly DEST_NAME="${1:-ubuntu}"
readonly BAKE_CPU="${BAKE_CPU:-6}"
readonly BAKE_MEM_MB="${BAKE_MEM_MB:-8192}"
readonly BAKE_DISK_GB="${BAKE_DISK_GB:-40}"
readonly VALIDATION_VM="bakery-ubuntu-validation-$$"
readonly RUNNER_VERSION="${BAKERY_RUNNER_VERSION:?Run bakery build ubuntu}"
[[ "$RUNNER_VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "Invalid runner version" >&2; exit 1; }
readonly GUEST_USER=admin
readonly GUEST_PASS=admin
readonly INSTALL_SCRIPT="$HERE/bake/ubuntu-install.sh"

command -v tart >/dev/null \
  || { echo "tart not found. Install openai/tools/tart with Homebrew." >&2; exit 1; }
[[ -f "$INSTALL_SCRIPT" ]] \
  || { echo "missing $INSTALL_SCRIPT" >&2; exit 1; }

readonly SSH_OPTS=(-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR -o ConnectTimeout=15 -o PubkeyAuthentication=no -o PreferredAuthentications=password -o IdentitiesOnly=yes)
export SSH_ASKPASS="$HERE/bake/guest-askpass.sh" SSH_ASKPASS_REQUIRE=force BAKE_GUEST_PASS="$GUEST_PASS"
ssh_run() { ssh "${SSH_OPTS[@]}" "$GUEST_USER@$1" "$2"; }
scp_to()  { scp "${SSH_OPTS[@]}" "$2" "$GUEST_USER@$1:$3"; }

VM_NAME="" TART_PID="" PARTIAL_GOLDEN=""
wait_vm_exit() {
  for _ in {1..60}; do
    kill -0 "$TART_PID" 2>/dev/null || break
    sleep 2
  done
  kill "$TART_PID" 2>/dev/null || true
  wait "$TART_PID" 2>/dev/null || true
  TART_PID=""
}
cleanup() {
  if [[ -n "$TART_PID" ]] && kill -0 "$TART_PID" 2>/dev/null; then
    tart stop "$VM_NAME" >/dev/null 2>&1 || true
    wait_vm_exit
  fi
  tart delete "$VALIDATION_VM" >/dev/null 2>&1 || true
  [[ -z "$PARTIAL_GOLDEN" ]] || tart delete "$PARTIAL_GOLDEN" >/dev/null 2>&1 || true
}
trap cleanup EXIT
trap 'exit 1' INT TERM
boot_vm() {
  VM_NAME="$1"
  local log="/tmp/bake-$VM_NAME.log"
  echo ">>> booting $VM_NAME (log: $log)"
  tart run --no-graphics "$VM_NAME" >"$log" 2>&1 &
  TART_PID=$!
  IP=$(tart ip "$VM_NAME" --wait 120)
  for _ in {1..90}; do
    if ssh_run "$IP" true 2>/dev/null; then return 0; fi
    sleep 2
  done
  echo "SSH to $IP failed after 3 minutes" >&2
  exit 1
}
shutdown_vm() {
  ssh_run "$IP" "sudo shutdown -h now" || true
  wait_vm_exit
}
validate_vm() {
  scp_to "$IP" "$HERE/bake/ubuntu-updates.py" /tmp/bakery-ubuntu-updates.py
  scp_to "$IP" "$HERE/bake/cache-java.py" /tmp/bakery-cache-java.py
  scp_to "$IP" "$HERE/bake/validate-runner.sh" /tmp/validate-runner.sh
  scp_to "$IP" "$HERE/guest-readiness.py" /tmp/bakery-readiness.py
  ssh_run "$IP" "sudo python3 /tmp/bakery-ubuntu-updates.py verify && python3 /tmp/bakery-readiness.py && bash /tmp/validate-runner.sh"
}

echo ">>> cloning $SOURCE_IMAGE -> $DEST_NAME"
tart clone "$SOURCE_IMAGE" "$DEST_NAME"
PARTIAL_GOLDEN="$DEST_NAME"
bash "$HERE/bake/set-resources.sh" "$DEST_NAME" "$BAKE_CPU" "$BAKE_MEM_MB" "$BAKE_DISK_GB"
boot_vm "$DEST_NAME"
scp_to "$IP" "$HERE/guest-readiness.py" /tmp/bakery-readiness.py
ssh_run "$IP" "python3 /tmp/bakery-readiness.py --boot-only"

echo ">>> installing Ubuntu tools and runner $RUNNER_VERSION"
scp_to "$IP" "$HERE/bake/cache-java.py" /tmp/bakery-cache-java.py
scp_to "$IP" "$HERE/bake/ubuntu-updates.py" /tmp/bakery-ubuntu-updates.py
scp_to "$IP" "$INSTALL_SCRIPT" /tmp/ubuntu-install.sh
scp_to "$IP" "$HERE/bake/linux-runner.sh" /tmp/linux-runner.sh
ssh_run "$IP" "sudo python3 /tmp/bakery-ubuntu-updates.py refresh $(printf '%q' "$SOURCE_IMAGE") && bash /tmp/ubuntu-install.sh && bash /tmp/linux-runner.sh '$RUNNER_VERSION' && sudo python3 /tmp/bakery-ubuntu-updates.py seal"
validate_vm
shutdown_vm

echo ">>> validating a fresh Ubuntu golden clone"
tart clone "$DEST_NAME" "$VALIDATION_VM"
boot_vm "$VALIDATION_VM"
validate_vm
shutdown_vm
tart delete "$VALIDATION_VM"
PARTIAL_GOLDEN=""

echo ">>> done. Golden VM: $DEST_NAME"
echo "    Next: set runners.yaml -> image: $DEST_NAME"
