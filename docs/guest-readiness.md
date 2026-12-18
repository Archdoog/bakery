# Guest readiness

Both platforms check readiness before runner registration.
Before Bakery clones or starts a runner, it checks free space on the Tart VM volume.
Set `host.reserve.disk_gb` to the minimum free space in GiB. The default is 64 GiB.
The watcher also drains runners on low disk space or battery power before stopping idle VMs.
Jobs can use more space after admission and during draining.

Each guest must report the configured CPU count.
macOS also checks physical memory against the configured allocation.
Linux records `/proc/meminfo`, which excludes kernel reservations from usable memory.

During the macOS bake, Bakery checks each configured iOS runtime for a readable bundle identifier.
It checks that CoreSimulator lists each configured device.
Missing targets trigger repeated catalog checks within a three-minute retry window.
For each configured device, Bakery waits for boot completion and checks guest load while the device runs.
It then captures a screenshot and shuts down the simulator.
A missing device, load timeout, or failed capture stops the bake.

The bake records the requested tools, resolved tools, Bakery version, and readiness script hash.
The record also includes the macOS version, installed Xcode versions, active Xcode, iOS runtimes, and simulator devices.
The guest stores this record at `~/bakery-diagnostics/golden-validation.json`.

After shutdown, Bakery creates a temporary clone and repeats the full checks in that clone.
Bakery copies the readiness script into the clone after boot.
The build succeeds only after clone validation succeeds. A failed build deletes the incomplete golden and temporary clone.

Before registration, each macOS runner compares its configured tools and installed tools with the validation record.
A match skips simulator boots, screenshots, and load settling.
A configuration change or installed tool change stops registration with a rebuild message.
Runtime mount paths can change between boots and do not count as tool changes.

CPU and memory checks still apply to each runner.
Goldens without a record, or with a different readiness script hash, use the full startup checks.
Rebuild these goldens to enable the shorter startup checks.

Ubuntu waits for `cloud-init status --wait` when cloud-init is installed.
It then waits for `systemctl is-system-running --wait`.

Each Linux boot check has a fifteen-minute limit.
A failed cloud-init run or a degraded systemd state stops registration.
Ubuntu checks boot completion before installing runner dependencies and repeats readiness before registration.

The startup log records failed services. A guest without cloud-init still requires systemd readiness.

Full macOS readiness checks and Linux admission require three load samples at or below twice the guest CPU count.
Samples occur five seconds apart. Each load check has a fifteen-minute limit.
A timeout stops provisioning. The watcher can replace the failed clone on its next attempt.

`~/bakery-diagnostics/startup.log` records image identity, configured resources, actual resources, boot information, and resource diagnostics.
The log includes the image fingerprint and Bakery package version.
Ephemeral replacement archives this directory with runner diagnostics under the host's `logs/` directory.
A failed provisioning attempt retains its VM address so replacement can archive its startup log.

Install the updated Bakery binary and scripts on each host before recycling idle runners.
Rebuild the macOS golden to add bake initialization. Ubuntu needs no re-bake for these provisioning checks.
The macOS golden also retains `~/bakery-diagnostics/bake.log`.

If macOS readiness fails, the log includes simulator runtime, device, and runtime image catalogs.
The bake prints these catalogs before it deletes the incomplete VM. Save the terminal output after a failed bake.
App installation, simulator test preferences, and backend fixtures remain workflow responsibilities.
