import importlib.util
import io
import json
import plistlib
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("readiness", Path(__file__).parents[1] / "scripts/guest-readiness.py")
readiness = importlib.util.module_from_spec(spec)
spec.loader.exec_module(readiness)


class ReadinessTests(unittest.TestCase):
    def setUp(self):
        self.output = redirect_stdout(io.StringIO())
        self.output.__enter__()
        self.addCleanup(self.output.__exit__, None, None, None)

    def wait(self, loads, timeout=900):
        clock = [0]

        def sleep(seconds):
            clock[0] += seconds

        with patch.object(readiness.os, "cpu_count", return_value=4), \
             patch.object(readiness.os, "getloadavg", side_effect=[(load, 0, 0) for load in loads]), \
             patch.object(readiness.time, "monotonic", side_effect=lambda: clock[0]), \
             patch.object(readiness.time, "sleep", side_effect=sleep):
            readiness.wait_for_host(timeout)
        return clock[0]

    def test_load_spike_restarts_stability_window(self):
        self.assertEqual(self.wait([450, 8, 7, 300, 8, 7, 6]), 30)

    def test_cold_clone_can_recover_after_ten_minutes(self):
        self.assertEqual(self.wait([450] * 121 + [8, 7, 6]), 615)

    def test_overload_fails_at_deadline(self):
        with self.assertRaisesRegex(TimeoutError, "12 seconds"):
            self.wait([450] * 4, timeout=12)

    def test_initializes_only_ios_devices_and_leaves_them_shutdown(self):
        devices = '{"devices":{"com.apple.CoreSimulator.SimRuntime.iOS-27-2":[{"name":"iPhone","udid":"phone","state":"Shutdown"}],"com.apple.CoreSimulator.SimRuntime.watchOS-27-2":[{"udid":"watch"}]}}'
        with patch.object(readiness, "run", side_effect=[devices, "", "", ""]) as run, patch.object(readiness, "wait_for_host") as settle:
            readiness.warm_simulators()
        settle.assert_not_called()
        self.assertEqual([call.args for call in run.call_args_list[1:]], [
            ("xcrun", "simctl", "boot", "phone"),
            ("xcrun", "simctl", "bootstatus", "phone", "-b"),
            ("xcrun", "simctl", "shutdown", "phone"),
        ])

    def test_configured_simulator_waits_for_catalog_recovery_and_stops_at_deadline(self):
        identifier = "com.apple.CoreSimulator.SimRuntime.iOS-27-2"
        targets = [{"version": "27.2", "devices": ["iPhone 17 Pro Max"]}]
        for recovery in ("device", "runtime", None):
            clock = [0]
            calls = []
            with tempfile.TemporaryDirectory() as bundle:
                contents = Path(bundle) / "Contents"
                contents.mkdir()
                (contents / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": identifier}))

                def simulate(*args):
                    calls.append(args)
                    if args[2:4] == ("list", "runtimes"):
                        return json.dumps({"runtimes": [{"identifier": identifier, "version": "27.2",
                                                        "isAvailable": recovery != "runtime" or clock[0] >= 5,
                                                        "bundlePath": bundle}]})
                    if args[2:4] == ("list", "devices"):
                        entries = [{"name": "iPhone 17 Pro Max", "udid": "phone", "state": "Shutdown"}]
                        visible = recovery == "runtime" or recovery == "device" and clock[0] >= 5
                        return json.dumps({"devices": {identifier: entries if visible else []}})
                    if args[2] == "io":
                        Path(args[-1]).write_bytes(b"frame")
                    return ""

                def sleep(seconds):
                    clock[0] += seconds

                with self.subTest(recovery=recovery), patch.object(readiness, "run", side_effect=simulate), \
                     patch.object(readiness.time, "monotonic", side_effect=lambda: clock[0]), \
                     patch.object(readiness.time, "sleep", side_effect=sleep), \
                     patch.object(readiness, "wait_for_host"):
                    if recovery:
                        readiness.warm_simulators(targets)
                        self.assertEqual(clock[0], 5)
                        self.assertIn(("xcrun", "simctl", "io", "phone", "screenshot"), [call[:-1] for call in calls])
                        self.assertEqual(calls[-1], ("xcrun", "simctl", "shutdown", "phone"))
                        clock[0] = 0
                        calls.clear()
                        inventory = readiness.simulator_inventory(targets)
                        self.assertEqual(clock[0], 5)
                        self.assertEqual(inventory["devices"][identifier], [{"name": "iPhone 17 Pro Max", "udid": "phone"}])
                    else:
                        with self.assertRaisesRegex(RuntimeError, "Missing devices"):
                            readiness.warm_simulators(targets)
                        self.assertEqual(clock[0], 180)
                        self.assertFalse(any(call[2] == "boot" for call in calls))

    def test_pinned_build_rejects_another_build_with_the_same_ios_version(self):
        identifier = "com.apple.CoreSimulator.SimRuntime.iOS-27-2"
        target = {"version": "27.2", "build": "24B8117", "devices": ["iPhone 17 Pro Max"]}
        devices = {identifier: [{"name": "iPhone 17 Pro Max", "udid": "phone"}]}
        with tempfile.TemporaryDirectory() as folder:
            contents = Path(folder) / "Contents"
            contents.mkdir()
            (contents / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": identifier}))
            runtime = {"identifier": identifier, "version": "27.2", "buildversion": "24B91016s",
                       "isAvailable": True, "bundlePath": folder}
            with patch.object(readiness, "run", side_effect=lambda *args: json.dumps({"runtimes": [runtime]})):
                with self.assertRaisesRegex(RuntimeError, "Missing devices"):
                    readiness.check_simulator_targets([target], devices)
                runtime["buildversion"] = "24B8117"
                self.assertEqual(readiness.check_simulator_targets([target], devices), {"phone"})

    def test_failed_boot_completion_still_shuts_down_simulator(self):
        devices = '{"devices":{"com.apple.CoreSimulator.SimRuntime.iOS-27-2":[{"name":"iPhone","udid":"phone","state":"Booted"}]}}'
        with patch.object(readiness, "run", side_effect=[devices, subprocess.TimeoutExpired("bootstatus", 180), ""]) as run:
            with self.assertRaises(subprocess.TimeoutExpired):
                readiness.warm_simulators()
        self.assertEqual(run.call_args.args, ("xcrun", "simctl", "shutdown", "phone"))

    def test_unsettled_simulator_blocks_admission_and_shuts_down(self):
        devices = '{"devices":{"com.apple.CoreSimulator.SimRuntime.iOS-27-2":[{"name":"iPhone","udid":"phone","state":"Shutdown"}]}}'
        with patch.object(readiness, "run", side_effect=[devices, "", "", ""]) as run, patch.object(
            readiness, "wait_for_host", side_effect=TimeoutError
        ):
            with self.assertRaises(TimeoutError):
                with patch.object(readiness, "check_simulator_targets", return_value={"phone"}):
                    readiness.warm_simulators([{"version": "27.2"}])
        self.assertEqual(run.call_args.args, ("xcrun", "simctl", "shutdown", "phone"))

    def test_selected_device_must_produce_a_screen_before_shutdown(self):
        devices = '{"devices":{"com.apple.CoreSimulator.SimRuntime.iOS-27-2":[{"name":"iPhone","udid":"phone","state":"Booted"}]}}'
        for image in (b"", b"frame"):
            calls = []

            def simulate(*args):
                calls.append(args[2])
                if args[2] == "list":
                    return devices
                if args[2] == "io":
                    Path(args[-1]).write_bytes(image)
                return ""

            with self.subTest(image=image), patch.object(readiness, "run", side_effect=simulate), patch.object(
                readiness, "check_simulator_targets", return_value={"phone"}
            ), patch.object(readiness, "wait_for_host", side_effect=lambda: calls.append("settle")):
                if image:
                    readiness.warm_simulators([{"version": "27.2"}])
                else:
                    with self.assertRaisesRegex(RuntimeError, "empty screenshot"):
                        readiness.warm_simulators([{"version": "27.2"}])
            self.assertEqual(calls, ["list", "bootstatus", "settle", "io", "shutdown"])

    def test_cleanup_preserves_screenshot_failure(self):
        devices = json.dumps({"devices": {"com.apple.CoreSimulator.SimRuntime.iOS-27-2": [
            {"name": "iPhone", "udid": "phone", "state": "Booted"}]}})
        screenshot_error = subprocess.CalledProcessError(1, "screenshot", stderr="Device is not booted")
        shutdown_error = subprocess.CalledProcessError(149, "shutdown", stderr="Already shut down")
        for final in (devices, devices.replace("Booted", "Shutdown"), subprocess.TimeoutExpired("list", 180)):
            with self.subTest(final=final), \
                 patch.object(readiness, "run", side_effect=[devices, "", screenshot_error, shutdown_error, final]), \
                 patch.object(readiness, "check_simulator_targets", return_value={"phone"}), \
                 patch.object(readiness, "wait_for_host"):
                with self.assertRaises(subprocess.CalledProcessError) as raised:
                    readiness.warm_simulators([{"version": "27.2"}])
            self.assertIs(raised.exception, screenshot_error)

    def test_shutdown_error_requires_confirmed_shutdown_state(self):
        for state in ("Shutdown", "Booted", None):
            with self.subTest(state=state):
                initial = json.dumps({"devices": {"com.apple.CoreSimulator.SimRuntime.iOS-27-2": [
                    {"name": "iPhone", "udid": "phone", "state": "Booted"}]}})
                final = json.dumps({"devices": {"runtime": [
                    {"udid": "phone", "state": state}] if state else []}})
                error = subprocess.CalledProcessError(149, "shutdown")
                with patch.object(readiness, "run", side_effect=[initial, "", error, final]):
                    if state == "Shutdown":
                        readiness.warm_simulators()
                    else:
                        with self.assertRaises(subprocess.CalledProcessError) as raised:
                            readiness.warm_simulators()
                        self.assertIs(raised.exception, error)

    def test_configured_runtime_requires_mounted_bundle_and_selected_device(self):
        identifier = "com.apple.CoreSimulator.SimRuntime.iOS-27-2"
        target = [{"version": "27.2", "devices": ["iPhone"]}]
        with tempfile.TemporaryDirectory() as bundle:
            runtime = {"identifier": identifier, "version": "27.2", "isAvailable": True, "bundlePath": bundle}
            with patch.object(readiness, "run", return_value=json.dumps({"runtimes": [runtime]})):
                contents = Path(bundle) / "Contents"
                contents.mkdir()
                info = contents / "Info.plist"
                info.write_bytes(plistlib.dumps({}))
                with self.assertRaisesRegex(RuntimeError, "identifier"):
                    readiness.check_simulator_targets(target, {identifier: [{"name": "iPhone", "udid": "phone"}]})
                info.write_bytes(plistlib.dumps({"CFBundleIdentifier": identifier}))
                with self.assertRaisesRegex(RuntimeError, "Missing devices"):
                    readiness.check_simulator_targets(target, {})
                self.assertEqual(readiness.check_simulator_targets(target, {identifier: [{"name": "iPhone", "udid": "phone"}]}), {"phone"})
        with patch.object(readiness, "run", return_value='{"runtimes":[]}'):
            with self.assertRaisesRegex(RuntimeError, "unavailable"):
                readiness.check_simulator_targets([{"version": "27.2"}], {})

    def test_resource_drift_prevents_simulator_initialization(self):
        with patch.object(readiness.sys, "platform", "darwin"), \
             patch.dict(readiness.os.environ, {"BAKERY_RUNNER_METADATA": '{"cpu":6,"memory_gb":12}'}), \
             patch.object(readiness.os, "cpu_count", return_value=4), \
             patch.object(readiness, "run", side_effect=[str(12 * 1024**3), "boot", "xcode"]), \
             patch.object(readiness, "diagnostics"), \
             patch.object(readiness, "warm_simulators") as warm:
            with self.assertRaisesRegex(RuntimeError, "CPU count differs"):
                readiness.main()
        warm.assert_not_called()

    def test_inventory_ignores_device_state_and_mount_path_but_detects_tool_changes(self):
        runtime = "com.apple.CoreSimulator.SimRuntime.iOS-27-2"

        def inventory(state="Shutdown", udid="phone", build="A", bundle_path="/runtime"):
            devices = {"devices": {runtime: [{"name": "iPhone", "udid": udid, "state": state}]}}
            runtimes = {"runtimes": [{"identifier": runtime, "version": "27.2", "buildversion": build,
                                     "isAvailable": True, "bundlePath": bundle_path}]}
            with patch.object(readiness, "run", side_effect=[json.dumps(devices), json.dumps(runtimes)]):
                return readiness.simulator_inventory([])

        original = inventory()
        self.assertEqual(original, inventory(state="Booted"))
        self.assertEqual(original, inventory(bundle_path="/different-mount/runtime"))
        self.assertNotEqual(original, inventory(udid="replacement"))
        self.assertNotEqual(original, inventory(build="B"))

    def test_validation_record_preserves_requested_and_resolved_tools(self):
        requested = {"xcodes": [], "simulators": []}
        resolved = {"xcodes": ["27.2"], "simulators": []}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "golden-validation.json"
            manifest = Path(folder) / "requested.json"
            manifest.write_text(json.dumps(requested))
            original_read = Path.read_text

            def read(path, *args, **kwargs):
                return original_read(manifest if str(path) == "/tmp/bakery-requested-tools.json" else path, *args, **kwargs)

            with patch.object(readiness, "validation_path", return_value=path), \
                 patch.object(readiness, "readiness_version", return_value="version"), \
                 patch.object(readiness, "golden_configuration", return_value={"xcode": "27.2"}), \
                 patch.object(readiness, "run", return_value="bakery 0.2.0"), \
                 patch.object(Path, "read_text", read):
                readiness.record_golden_validation(resolved)
                record = readiness.check_golden_validation({"golden_tools": requested})
                self.assertEqual(record["resolved_tools"], resolved)
                self.assertEqual(record["bakery_version"], "bakery 0.2.0")
                self.assertFalse(path.with_suffix(".tmp").exists())

    def test_configuration_drift_blocks_admission(self):
        tools = {"xcodes": ["27.2"], "simulators": []}
        record = {"readiness_version": "version", "requested_tools": tools,
                  "resolved_tools": tools, "configuration": {"xcode": "27.2"}}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "golden-validation.json"
            path.write_text(json.dumps(record))
            for expected, actual in (({}, {"xcode": "27.2"}), (tools, {"xcode": "26.5"})):
                with self.subTest(expected=expected, actual=actual), \
                     patch.object(readiness, "validation_path", return_value=path), \
                     patch.object(readiness, "readiness_version", return_value="version"), \
                     patch.object(readiness, "golden_configuration", return_value=actual):
                    with self.assertRaisesRegex(RuntimeError, "Rebuild the golden"):
                        readiness.check_golden_validation({"golden_tools": expected})

    def test_missing_or_stale_record_requires_full_checks(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "golden-validation.json"
            for contents in (None, {"readiness_version": "old"}):
                if contents is not None:
                    path.write_text(json.dumps(contents))
                with self.subTest(contents=contents), \
                     patch.object(readiness, "validation_path", return_value=path), \
                     patch.object(readiness, "readiness_version", return_value="version"):
                    self.assertIsNone(readiness.check_golden_validation({}))
                    with self.assertRaisesRegex(RuntimeError, "Rebuild the golden"):
                        readiness.check_golden_validation({}, required=True)

    def test_validated_admission_skips_boot_and_load_checks_but_clone_validation_repeats_them(self):
        targets = [{"version": "27.2", "devices": ["iPhone"]}]
        record = {"resolved_tools": {"simulators": targets}}
        for clone, validation in ((False, record), (True, record), (False, None)):
            with self.subTest(clone=clone, validation=validation), \
                 patch.object(readiness.sys, "platform", "darwin"), \
                 patch.dict(readiness.os.environ, {"BAKERY_RUNNER_METADATA": '{"cpu":4,"memory_gb":12}'}), \
                 patch.object(readiness.os, "cpu_count", return_value=4), \
                 patch.object(readiness, "run", side_effect=[str(12 * 1024**3), "boot", "xcode"]), \
                 patch.object(readiness, "diagnostics"), \
                 patch.object(readiness, "check_golden_validation", return_value=validation) as check, \
                 patch.object(readiness, "warm_simulators") as warm, \
                 patch.object(readiness, "wait_for_host") as settle, \
                 patch.object(readiness, "record_golden_validation") as record_validation:
                readiness.main(validate_clone=clone)
                self.assertEqual(check.call_args.kwargs, {"required": clone})
                if clone:
                    warm.assert_called_once_with(targets)
                elif validation is None:
                    warm.assert_called_once_with([])
                else:
                    warm.assert_not_called()
                self.assertEqual(settle.call_count, int(clone or validation is None))
                record_validation.assert_not_called()

    def test_failed_bake_never_records_validation(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "record.json"
            path.write_text("old validation")
            with patch.object(readiness.sys, "platform", "darwin"), \
                 patch.dict(readiness.os.environ, {"BAKERY_RUNNER_METADATA": '{}'}), \
                 patch.object(readiness, "run", side_effect=["1024", "boot", "xcode"]), \
                 patch.object(readiness.Path, "read_text", return_value='{"simulators":[]}'), \
                 patch.object(readiness, "validation_path", return_value=path), \
                 patch.object(readiness, "diagnostics"), \
                 patch.object(readiness, "warm_simulators"), \
                 patch.object(readiness, "wait_for_host", side_effect=TimeoutError("load")), \
                 patch.object(readiness, "record_golden_validation") as record:
                with self.assertRaises(TimeoutError):
                    readiness.main(bake=True)
                record.assert_not_called()
                self.assertFalse(path.exists())

    def test_failed_macos_readiness_prints_catalogs_without_replacing_failure(self):
        catalogs = [
            ("xcrun", "simctl", "list", "runtimes", "-j"),
            ("xcrun", "simctl", "list", "devices", "-j"),
            ("xcrun", "simctl", "runtime", "list", "-j"),
        ]
        for catalog_error in (None, OSError("missing"), subprocess.TimeoutExpired("xcrun", 10)):
            calls = []
            failure = RuntimeError("Missing devices for iOS 27.2")

            def collect(args, **kwargs):
                calls.append(args)
                if args == catalogs[0] and catalog_error:
                    raise catalog_error
                return subprocess.CompletedProcess(args, 1, "catalog output", "catalog error")

            output = io.StringIO()
            with self.subTest(catalog_error=catalog_error), redirect_stdout(output), \
                 patch.object(readiness.sys, "platform", "darwin"), \
                 patch.dict(readiness.os.environ, {"BAKERY_RUNNER_METADATA": '{}'}), \
                 patch.object(readiness, "run", side_effect=["1024", "boot", "xcode"]), \
                 patch.object(readiness, "check_golden_validation", return_value=None), \
                 patch.object(readiness, "warm_simulators", side_effect=failure), \
                 patch.object(readiness.subprocess, "run", side_effect=collect):
                with self.assertRaises(RuntimeError) as raised:
                    readiness.main()
            self.assertIs(raised.exception, failure)
            self.assertEqual([args for args in calls if args[0] == "xcrun"], catalogs)
            self.assertIn("xcrun simctl runtime list -j", output.getvalue())
            self.assertIn("catalog output", output.getvalue())
            self.assertIn("catalog error", output.getvalue())

    def test_linux_waits_for_cloud_init_and_systemd(self):
        with patch.object(readiness.shutil, "which", return_value="/usr/bin/cloud-init"), \
             patch.object(readiness, "run", side_effect=["done", "running"]) as run:
            readiness.wait_for_linux_boot()
        self.assertEqual([call.args for call in run.call_args_list], [
            ("cloud-init", "status", "--wait"), ("systemctl", "is-system-running", "--wait")])
        self.assertTrue(all(call.kwargs["timeout"] == 900 for call in run.call_args_list))

    def test_missing_cloud_init_still_checks_systemd(self):
        with patch.object(readiness.shutil, "which", return_value=None), \
             patch.object(readiness, "run", return_value="running") as run:
            readiness.wait_for_linux_boot()
        run.assert_called_once_with("systemctl", "is-system-running", "--wait", timeout=900)

    def test_cloud_init_failure_stops_before_systemd(self):
        with patch.object(readiness.shutil, "which", return_value="/usr/bin/cloud-init"), \
             patch.object(readiness, "run", side_effect=subprocess.CalledProcessError(1, "cloud-init")) as run:
            with self.assertRaises(subprocess.CalledProcessError):
                readiness.wait_for_linux_boot()
        self.assertEqual(run.call_count, 1)

    def test_failed_systemd_startup_blocks_load_acceptance(self):
        with patch.object(readiness.sys, "platform", "linux"), \
             patch.dict(readiness.os.environ, {"BAKERY_RUNNER_METADATA": '{}'}), \
             patch.object(readiness.Path, "read_text", return_value="kernel metrics"), \
             patch.object(readiness, "diagnostics"), \
             patch.object(readiness, "wait_for_linux_boot", side_effect=subprocess.CalledProcessError(1, "systemctl")), \
             patch.object(readiness, "wait_for_host") as host:
            with self.assertRaises(subprocess.CalledProcessError):
                readiness.main()
        host.assert_not_called()

    def test_linux_boot_and_admission_phases(self):
        for boot_only in (True, False):
            with self.subTest(boot_only=boot_only), \
                 patch.object(readiness.sys, "platform", "linux"), \
                 patch.dict(readiness.os.environ, {"BAKERY_RUNNER_METADATA": '{"cpu":4,"memory_gb":12}'}), \
                 patch.object(readiness.os, "cpu_count", return_value=4), \
                 patch.object(readiness.Path, "read_text", return_value="kernel metrics"), \
                 patch.object(readiness, "run") as run, \
                 patch.object(readiness, "diagnostics"), \
                 patch.object(readiness, "wait_for_linux_boot") as boot, \
                 patch.object(readiness, "wait_for_host") as host:
                readiness.main(boot_only=boot_only)
            run.assert_not_called()
            boot.assert_called_once()
            self.assertEqual(host.call_count, 0 if boot_only else 1)


if __name__ == "__main__":
    unittest.main()
