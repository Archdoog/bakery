# bakery

Build Tart golden images and run GitHub Actions runner VMs on one Apple Silicon Mac.

## Install and start

Requires macOS 13+ and a GitHub PAT with `admin:org` scope.
Run commands from the repository root.
For the default ASIF macOS image, use Tart 2.42 or later.

```sh
brew tap openai/tools
brew install openai/tools/softnet openai/tools/tart sshpass rustup
rustup-init -y

git clone git@github.com:Archdoog/bakery.git && cd bakery
cargo install --path .                   # Install to ~/.cargo/bin/bakery.
cp runners.yaml.example runners.yaml     # Set github.org and per-group resources.
export GH_PAT=ghp_...                    # Or set token_env in runners.yaml.
```

If Tart came from `cirruslabs/cli`, stop the watcher and runners before migrating the installation:

```sh
brew uninstall --ignore-dependencies tart softnet
brew tap openai/tools
brew install openai/tools/softnet openai/tools/tart
```

Edit `runners.yaml` for your organization and host resources.
Allow Tart Local Network access when macOS asks.

```sh
bakery plan
bakery build ubuntu
bakery build macos
bakery watch
```

`watch` maintains ephemeral runners and checks every 15 seconds (`--interval` changes this).
Use `bakery watch --force` to proceed when the fleet exceeds the host budget.
After each job, it saves diagnostics under `logs/` and replaces the VM from its golden.
Keep the watcher active, or run it through a service manager.
Keep the golden images available. Delete old diagnostic archives as needed.

`watch` pauses admission on battery power or when the Tart volume has less than 64 GiB free.
Busy jobs finish without a timeout. Idle runners deregister before their VMs stop.
Paused VM disks remain in place, so stopping a VM does not itself trigger disk-space recovery.
When AC power and sufficient disk space return, the watcher replaces paused VMs with fresh golden clones.
`bakery status` shows the host pause reason and saved runner pause reasons.

Set `host.pause_on_battery: false` to disable the battery check.
Set `host.reserve.disk_gb` to change the free-space threshold in GiB, or zero to disable the disk check.
Both conditions must clear before automatic admission resumes.
Recovery also needs `host.resume_headroom_gb` above the disk floor (8 GiB by default).
Saved paused-runner state preserves this margin after a watcher restart. Zero disables the additional margin. `--force` does not bypass these watcher checks.
If a policy check fails, the watcher leaves existing VMs unchanged and retries without starting replacements.
An active job can still exhaust host space or battery while draining. Keep additional headroom on hosts with other workloads.
The 64 GiB default exceeds the observed 16–29 GiB image growth in the local incident, but it does not reserve disk blocks.
Concurrent host writes can consume that headroom. Choose a higher threshold for hosts with large builds or other workloads.
Diagnostic collection stops after 30 seconds. Failed collection does not create a completed archive and does not block VM cleanup.
A full host volume can still prevent evidence retention.
Manual `up` does not apply the battery policy, but checks disk space before cloning or starting a VM.

## Update, reset, and stop

Stop the watcher before fleet changes. Wait until runners are idle before you recycle them.

```sh
git pull
cargo install --path .
bakery recycle
bakery watch
```

If bake scripts change, delete and rebuild the affected golden before `recycle`.
For example, run `tart delete ubuntu`, then `bakery build ubuntu`.

```sh
bakery status
bakery down --destroy
bakery clean
```

Stop the watcher before `down`. `clean` deletes Tart caches and keeps the goldens.
`clean --goldens` also deletes the goldens. Rebuild them before the next runner replacement.

`up`, `down`, `recycle`, and `watch` accept group or runner names, such as `ubuntu` or `ubuntu-1`.
For persistent groups (`ephemeral: false`), use `bakery up` and recycle when needed.
`up` alone does not replace runners after jobs. Use `bakery --help` for all commands.

## Fleet configuration

The example enables a fresh VM for every job on both runner groups.

```yaml
github:
  org: my-org
  token_env: GH_PAT

host:
  pause_on_battery: true
  reserve:
    cpu: 2
    memory_gb: 8
    disk_gb: 64

runners:
  - name: macos
    kind: macos
    image: macos
    count: 2
    ephemeral: true
    resources:
      cpu: 3
      memory_gb: 10
      disk_gb: 180
    labels: [self-hosted, macos, arm64, xcode, android]

  - name: ubuntu
    kind: linux
    image: ubuntu
    count: 1
    ephemeral: true
    resources:
      cpu: 2
      memory_gb: 4
      disk_gb: 40
    labels: [self-hosted, linux, arm64, node, python, rust]
```

| Setting | Meaning |
| --- | --- |
| `github.org` | Organization that owns the runners. |
| `root_images` | Shared root image for each bake script. Remote references without a tag use `latest`. |
| `github.token_env` | Environment variable with the PAT. Defaults to `GH_PAT`. |
| `host.reserve` | Host CPU, memory, and free disk space. Defaults to 4 cores, 8 GB RAM, and 64 GiB free disk. |
| `host.pause_on_battery` | Pause watched runners on battery or UPS power. Defaults to true. |
| `runners[].name` | Group name. Bakery names its VMs `<name>-1`, `<name>-2`, and so on. |
| `kind` | Guest platform: `macos` or `linux`. Selects the provisioning script. |
| `image` | Golden image to clone. Local goldens come from `bakery build <image>`. |
| `count` | Number of runners in the group. A host supports at most two macOS guests. |
| `ephemeral` | `true` limits each runner to one job. `watch` replaces it afterward. Omission defaults to `false`. |
| `resources.cpu` / `memory_gb` | Cores and GB per VM. `plan` checks the fleet against the host budget. |
| `resources.disk_gb` | Minimum disk size in GB. Zero or omission keeps the image size. Tart can grow disks only. |
| `labels` | Labels for workflow `runs-on` selection, such as `[self-hosted, macos, arm64, xcode]`. |
| `runner_version` | Optional top-level Actions runner version. Defaults to `latest`. Both platforms resolve it during the bake and reuse that version. Set a release number to pin it. |

See [Golden images](docs/golden-images.md) for root image settings, runner preparation, and rebuild steps.
The macOS golden defaults to the latest Xcode and stable Android SDK, without simulators or emulators.
Set Xcode versions and simulator targets under `goldens.<image>` in the fleet YAML.
See [Apple toolchains](docs/apple-toolchains.md) for the schema, sources, and rebuild steps.
Ephemeral runners inherit these tools from the golden when `watch` creates each fresh VM.
See [CONTRIBUTING.md](CONTRIBUTING.md) for development and additional golden images.
