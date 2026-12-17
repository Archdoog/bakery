import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location("ubuntu_updates", Path(__file__).parents[1] / "scripts/bake/ubuntu-updates.py")
updates = importlib.util.module_from_spec(spec)
spec.loader.exec_module(updates)


class UbuntuUpdateTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.addCleanup(patch.stopall)
        patch.object(updates, "ROOT", self.root).start()
        self.calls = []
        self.active = set()
        self.masked = set()
        self.packages = "libc6:arm64\t2.39\napt:arm64\t2.7\n"
        self.periodic = "0"
        self.fail_upgrade = False
        self.audit = ""
        patch.object(updates, "_run", side_effect=self.command).start()
        for unit in (*updates.UNITS, "cron.service", "fwupd-refresh.timer"):
            path = self.root / "usr/lib/systemd/system" / unit
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        for name in (*updates.HOOKS, "50-landscape-sysinfo"):
            path = self.root / "etc/update-motd.d" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
            path.chmod(0o755)
        (self.root / "etc/os-release").write_text('ID=ubuntu\nVERSION_ID="24.04"\n')

    def command(self, *args):
        self.calls.append(args)
        if args[0] == "systemctl":
            if args[1] == "mask":
                self.masked.add(args[2])
            elif args[1] == "show":
                if "--property=UnitFileState" in args:
                    return "masked\n" if args[2] in self.masked else "enabled\n"
                return "active\n" if args[2] in self.active else "inactive\n"
        elif args[0] == "apt-config":
            return f"value='{self.periodic}'\n"
        elif args[0] == "dpkg-query":
            return self.packages
        elif args[0] == "dpkg":
            return self.audit
        elif args[0] == "apt-get" and args[-1] == "dist-upgrade" and self.fail_upgrade:
            raise subprocess.CalledProcessError(42, args)
        return ""

    def test_explicit_refresh_updates_packages_and_seals_verifiable_provenance(self):
        updates._refresh("ubuntu-root@sha256:example")
        self.assertEqual(json.loads(updates._record_path().read_text())["phase"], "updated")
        with self.assertRaisesRegex(RuntimeError, "inventory"):
            updates._verify()
        updates._seal()
        updates._verify()
        record = json.loads(updates._record_path().read_text())
        self.assertEqual(record["source_image"], "ubuntu-root@sha256:example")
        self.assertEqual(record["package_count"], 2)
        self.assertIn("packages_updated_at", record)
        apt = [call for call in self.calls if call[0] == "apt-get"]
        self.assertEqual([call[-1] for call in apt], ["update", "dist-upgrade"])
        self.assertEqual(self.masked, set(updates.UNITS))
        self.assertFalse((self.root / "etc/update-motd.d/90-updates-available").stat().st_mode & 0o111)
        self.assertTrue((self.root / "etc/update-motd.d/50-landscape-sysinfo").stat().st_mode & 0o111)
        self.assertFalse(any("cron.service" in call or "fwupd-refresh.timer" in call for call in self.calls))
        self.assertTrue(all(call[2].endswith(".timer") for call in self.calls
                            if call[:2] == ("systemctl", "stop")))

    def test_failed_upgrade_invalidates_the_previous_completed_record(self):
        updates._refresh("source")
        updates._seal()
        self.fail_upgrade = True
        with self.assertRaises(subprocess.CalledProcessError):
            updates._refresh("source")
        self.assertFalse(updates._record_path().exists())

    def test_running_scheduled_transaction_is_not_stopped_to_make_the_bake_continue(self):
        self.active.add("apt-daily-upgrade.service")
        with patch.object(updates.time, "monotonic", side_effect=(0, 1, 901)), patch.object(updates.time, "sleep"):
            with self.assertRaises(TimeoutError):
                updates._refresh("source")
        self.assertFalse(any(call[0] == "apt-get" for call in self.calls))
        self.assertNotIn(("systemctl", "stop", "apt-daily-upgrade.service"), self.calls)
        self.assertFalse(updates._record_path().exists())

    def test_clone_rejects_package_drift_and_reenabled_automatic_updates(self):
        updates._refresh("source")
        updates._seal()
        self.packages += "unexpected-package\t1\n"
        with self.assertRaisesRegex(RuntimeError, "inventory"):
            updates._verify()
        self.packages = self.packages.removesuffix("unexpected-package\t1\n")
        self.masked.remove("apt-daily.timer")
        with self.assertRaisesRegex(RuntimeError, "not masked"):
            updates._verify()
        self.masked.add("apt-daily.timer")
        self.periodic = "1"
        with self.assertRaisesRegex(RuntimeError, "automatic package activity"):
            updates._verify()

    def test_incomplete_package_configuration_cannot_be_sealed(self):
        updates._refresh("source")
        self.audit = "A package remains unpacked."
        with self.assertRaisesRegex(RuntimeError, "incomplete installation"):
            updates._seal()
        self.assertEqual(json.loads(updates._record_path().read_text())["phase"], "updated")

    def test_failed_policy_check_cannot_publish_a_sealed_record(self):
        updates._refresh("source")
        self.periodic = "1"
        with self.assertRaisesRegex(RuntimeError, "automatic package activity"):
            updates._seal()
        self.assertEqual(json.loads(updates._record_path().read_text())["phase"], "updated")


if __name__ == "__main__":
    unittest.main()
