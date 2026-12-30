#!/bin/bash
# Install Ubuntu toolchains during a golden bake.
set -euo pipefail

echo ">>> apt base packages"
sudo DEBIAN_FRONTEND=noninteractive apt-get update -qq
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq \
  apt-transport-https build-essential ca-certificates cmake curl git gpg jq \
  libclang-dev libssl-dev lsb-release pkg-config protobuf-compiler \
  python-is-python3 unzip wget zip

echo ">>> GitHub CLI"
sudo mkdir -p -m 755 /etc/apt/keyrings
curl --proto '=https' --tlsv1.2 -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
  | sudo tee /etc/apt/keyrings/githubcli-archive-keyring.gpg >/dev/null
sudo chmod go+r /etc/apt/keyrings/githubcli-archive-keyring.gpg
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
  | sudo tee /etc/apt/sources.list.d/github-cli.list >/dev/null
sudo DEBIAN_FRONTEND=noninteractive apt-get update -qq
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq gh

echo ">>> Temurin JDK 21 (Adoptium apt repo)"
wget -qO - https://packages.adoptium.net/artifactory/api/gpg/key/public \
  | sudo gpg --yes --dearmor -o /usr/share/keyrings/adoptium.gpg
echo "deb [signed-by=/usr/share/keyrings/adoptium.gpg] https://packages.adoptium.net/artifactory/deb $(lsb_release -cs) main" \
  | sudo tee /etc/apt/sources.list.d/adoptium.list >/dev/null
sudo DEBIAN_FRONTEND=noninteractive apt-get update -qq
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq temurin-21-jdk
python3 /tmp/bakery-cache-java.py

echo ">>> Node.js 24 LTS + corepack"
curl -fsSL https://deb.nodesource.com/setup_24.x | sudo -E bash - >/dev/null
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq nodejs
if ! command -v corepack >/dev/null; then
  sudo npm install -g corepack
fi
sudo corepack enable

echo ">>> uv (Astral Python)"
curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null

echo ">>> rustup + stable (default profile: rustfmt + clippy)"
curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs \
  | sh -s -- -y --default-toolchain stable --profile default >/dev/null

echo ">>> just (prebuilt aarch64 binary)"
# Upstream installer picks the right target; --to a PATH-included dir.
just_release=$(curl -fsSL -o /dev/null -w '%{url_effective}' https://github.com/casey/just/releases/latest)
curl --proto '=https' --tlsv1.2 -sSf https://just.systems/install.sh \
  | bash -s -- --force --tag "${just_release##*/}" --to "$HOME/.cargo/bin" >/dev/null

# GitHub-hosted images ship /opt/hostedtoolcache owned by the runner user;
# setup-ruby/setup-go/setup-python hardcode that path and EACCES on a vanilla
# /opt. Pre-create it so tool-cache downloads work on first job.
echo ">>> /opt/hostedtoolcache (runner-owned)"
sudo mkdir -p /opt/hostedtoolcache
sudo chown "$(id -u):$(id -g)" /opt/hostedtoolcache

echo ">>> shell profile"
cat <<EOF >> "$HOME/.bashrc"

# --- bakery golden toolchain ---
# corepack's download prompt defaults to y/n interactive; non-interactive CI
# shells never answer and hang until GHA times out. Force auto-proceed.
export COREPACK_ENABLE_DOWNLOAD_PROMPT=0
export PATH=\$PATH:\$HOME/.cargo/bin:\$HOME/.local/bin
EOF

echo ">>> apt cleanup"
sudo apt-get clean
sudo rm -rf /var/lib/apt/lists/*

echo ">>> installed versions:"
java -version 2>&1 | head -1
node --version
corepack --version
python3 --version
gh --version
jq --version
"$HOME/.cargo/bin/rustc" --version
"$HOME/.cargo/bin/cargo" fmt --version
"$HOME/.cargo/bin/cargo" clippy --version
"$HOME/.cargo/bin/just" --version
"$HOME/.local/bin/uv" --version
echo ">>> done"
