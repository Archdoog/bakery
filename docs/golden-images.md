# Golden images

Set `root_images` in `runners.yaml` to choose the root image for each bake script:

```yaml
root_images:
  macos: ghcr.io/cirruslabs/macos-golden-gate-xcode
  ubuntu: ghcr.io/cirruslabs/ubuntu
```

Both references use `:latest`. These are also the defaults when a root entry is absent.
Use a tag or digest to pin a remote image. Local Tart image names remain unchanged.
Registry ports do not count as image tags.

Root image selection is independent of the configured Xcode versions. A macOS
bake installs any requested Xcode version that the root does not contain.
See [Apple toolchains](apple-toolchains.md) for Xcode and simulator settings.

To override the root for one golden, set its `source`:

```yaml
root_images:
  ubuntu: ghcr.io/cirruslabs/ubuntu

goldens:
  ubuntu-ci:
    source: ghcr.io/example/ubuntu-ci:24.04
```

Run `bakery build ubuntu --as ubuntu-ci` to use that override.
The same rule applies to macOS goldens. The destination selects the golden
entry, while the bake script name selects the shared root.

The selection order is:

1. The `BAKE_SOURCE` environment variable.
2. The destination golden's `source`.
3. The bake script's entry in `root_images`.
4. The built-in root for `macos` or `ubuntu`.

Both builds read the configuration file when it exists. Without one, they use
the default roots and tools.
`bakery build` still lists scripts without a configuration file.

Stop the watcher before rebuilding a golden. Wait until its runners are idle.
Stop the runners with `bakery down` to free the macOS guest slots.
After rebuilding, start the runners and restart the watcher.
Ephemeral replacements inherit the root and tools from the rebuilt golden.

## Prepared runner goldens

`bakery build ubuntu` and `bakery build macos` prepare the toolchains, Actions runner
package, job cleanup hook, and job environment. Ubuntu also installs the runner's runtime dependencies.
Each bake boots a fresh local clone and checks its runner and tools before it accepts the golden.
A failed build deletes the incomplete golden. The golden contains no runner registration or GitHub credentials.

The bake replaces inherited, unregistered runner files. It rejects roots with runner registration or service files.

Both goldens cache ARM64 Temurin HotSpot JDKs 21 and 25 in `/opt/hostedtoolcache`.
Java 21 remains the default. The runner exports `RUNNER_TOOL_CACHE` so `actions/setup-java`
can select a baked JDK without downloading it. The bake checks each archive's SHA-256 checksum
before it publishes the cache completion marker.

Use `distribution: temurin`, `java-version: '25'`, and the default JDK package and ARM64 architecture.
Keep `check-latest: false` to use the local cache without querying the provider.
Other distributions, architectures, package types, or unmatched versions need their own cache entries.
Build dependency caches, such as Gradle caches, can still use the network.

In a disposable clone, run `python3 scripts/bake/validate-java-action.py ACTION_BUNDLE` to test an existing setup-java bundle with networking disabled.
It requires cache hits for Java 21 and 25 and an offline failure for an uncached Java 99 selector.
macOS uses `sandbox-exec`. Linux uses a network namespace and runs the action as the runner user.

`runner_version: latest` resolves once during each bake. Set an exact version to pin the package.
The build uses the configured token environment variable when available.
Public release lookups also work without a token.

Replacements clone the local golden, check guest readiness, register with GitHub, and start the runner service.
They reuse the baked environment and runner package.
A missing package or a version mismatch fails with rebuild instructions.
Older goldens require a rebuild before they can start runners with this version of Bakery.

The macOS golden includes the periodic time-sync daemon.
Each macOS replacement also syncs its clock before registration to avoid expired GitHub tokens.
The bake and clone checks retain the configured Xcode, SDK, and simulator validation.

Both platforms disable automatic runner updates. Rebuild goldens regularly to keep their runner versions supported.
See [GitHub runner update requirements](https://docs.github.com/en/enterprise-cloud%40latest/actions/reference/runners/self-hosted-runners).
Repository dependencies and package manager versions selected by workflows still need their workflow setup.

To replace an existing Ubuntu golden:

1. Stop the watcher.
2. Wait until the Ubuntu runners are idle.
3. Run `bakery down ubuntu`.
4. Run `tart delete ubuntu`.
5. Run `bakery build ubuntu`.
6. Run `bakery recycle ubuntu`.
7. Restart the watcher.

Use `macos` instead of `ubuntu` for the macOS group and golden.
For a custom golden name, use `bakery build ubuntu --as NAME` and update the group's `image` setting.

## Ubuntu package maintenance

Ubuntu package maintenance runs during an explicit `bakery build ubuntu`, before the toolchain installation.
The bake runs `apt-get update` and `apt-get dist-upgrade`. It retains existing configuration files when package defaults change.
If a scheduled package transaction is already active, the bake waits up to 15 minutes without stopping that transaction.
A failed refresh rejects the candidate golden.

Runner clones inherit masked `apt-daily` and `apt-daily-upgrade` timers and services.
The policy also masks the installed `update-notifier-download` and `update-notifier-motd` timers and services.
APT periodic refreshes, downloads, and unattended upgrades are disabled, including the cron fallback.
The `90-updates-available` and `91-release-upgrade` login hooks are not executable.
Other services retain their settings. Workflows can still run explicit `apt-get update` and dependency installations.

The bake records update and completion times, the requested source image, repository hashes, and the maintenance script hash.
It also records the installed package inventory and its hash.
These files are `/var/lib/bakery/ubuntu-maintenance.json` and `/var/lib/bakery/ubuntu-packages.tsv` inside the golden.
Both the bake and its fresh clone must pass policy and package-inventory checks.
The record remains incomplete until package installation and policy checks succeed.

An operator triggers security maintenance by building a candidate from a selected root:

```sh
BAKE_SOURCE=ubuntu bakery build ubuntu --as ubuntu-refreshed
```

The current golden must be stopped before this command. Use a pinned registry source for a controlled root replacement.
Review the candidate's maintenance record and fresh-clone checks before promotion.
Schedule regular image rebuilds and rebuild promptly for relevant security fixes.
Ubuntu clones do not run scheduled APT or release checks. An operator decides when the image needs maintenance.
The recorded completion time shows image freshness. Bakery does not enforce a maximum image age.

macOS uses Apple Software Update and Homebrew. This Ubuntu policy leaves those settings unchanged.
A macOS bake installs its selected tools, but it does not perform an operating-system update.
Assess macOS update triggers and root-image maintenance separately before changing that policy.

## Disk capacity

`BAKE_DISK_GB` sets a minimum disk capacity for the bake. It defaults to 180 GB for macOS and 40 GB for Ubuntu.
The bake keeps equal or larger source disks. Tart can grow disks but cannot shrink them.
The disk capacity differs from the space that the image uses on the host.

For a smaller macOS golden, start from the base image instead of an existing larger golden:

```sh
BAKE_SOURCE=ghcr.io/cirruslabs/macos-golden-gate-base:latest BAKE_DISK_GB=120 bakery build macos
```

The base contains Homebrew but no Xcode. Bakery copies Xcode from a donor and installs the configured tools.
Set the runner group's `resources.disk_gb` to 120 or less to keep that capacity in runner clones.
Use the same `BAKE_DISK_GB` value for later rebuilds.
Only run `bakery recycle macos` after the bake succeeds. Only start the watcher after recycle succeeds.
