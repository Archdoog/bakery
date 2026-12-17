import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


class MacosBakeTests(unittest.TestCase):
    def bake(self, failure="", disk=180, requested=180):
        root = Path(__file__).parents[1]
        with tempfile.TemporaryDirectory() as folder:
            workspace = Path(folder)
            scripts = workspace / "scripts"
            (scripts / "bake").mkdir(parents=True)
            shutil.copy(root / "scripts/bake-macos.sh", scripts)
            for name in ("macos-install.sh", "macos-runner.sh", "validate-runner.sh", "cache-java.py"):
                (scripts / "bake" / name).touch()
            resource_script = root / "scripts/bake/set-resources.sh"
            shutil.copy(resource_script, scripts / "bake")
            (scripts / "guest-readiness.py").touch()
            log = workspace / "commands.log"
            binary = workspace / "bin"
            binary.mkdir()
            for command, body in {
                "tart": 'if [[ "$1" == clone && "$2" == test-golden ]]; then rm -f "$READINESS_SCRIPT"; fi\n'
                        """if [[ "$1" == get ]]; then echo '{"Disk":' "$CURRENT_DISK" '}'; fi\n"""
                        'if [[ "$1" == set && "$*" == *--disk-size* && "${@: -1}" -le "$CURRENT_DISK" ]]; then echo "New disk size must be larger" >&2; exit 42; fi\n'
                        '[[ "$1" != ip ]] || echo 192.0.2.1\n',
                "ssh": 'if [[ -n "$FAIL_PHASE" && "${@: -1}" == *"$FAIL_PHASE"* ]]; then exit 42; fi\n'
                       'if [[ "${@: -1}" == *"--validate-clone"* && ! -f "$READINESS_SCRIPT" ]]; then exit 2; fi\n',
                "scp": 'if [[ "${@: -1}" == *":/tmp/bakery-readiness.py" ]]; then touch "$READINESS_SCRIPT"; fi\n',
                "bakery": "",
            }.items():
                path = binary / command
                path.write_text('#!/bin/bash\nprintf "%s %s\\n" "${0##*/}" "$*" >> "$COMMAND_LOG"\n' + body)
                path.chmod(0o755)
            env = dict(os.environ, PATH=f"{binary}:{os.environ['PATH']}",
                       CURRENT_DISK=str(disk), BAKE_DISK_GB=str(requested), BAKERY_RUNNER_VERSION="2.337.0", BAKERY_BIN=str(binary / "bakery"), BAKERY_TOOLS_JSON='{"simulators":[]}',
                       COMMAND_LOG=str(log), FAIL_PHASE=failure, READINESS_SCRIPT=str(workspace / "readiness.py"))
            result = subprocess.run(["bash", str(scripts / "bake-macos.sh"), "test-golden"],
                                    env=env, capture_output=True, text=True, timeout=15)
            return result, log.read_text().splitlines()

    def test_golden_succeeds_only_after_fresh_clone_validation(self):
        result, calls = self.bake()
        self.assertEqual(result.returncode, 0, result.stderr)
        bake = next(i for i, line in enumerate(calls) if "--bake " in line)
        clone = next(i for i, line in enumerate(calls) if line.startswith("tart clone test-golden bakery-validation-"))
        validate = next(i for i, line in enumerate(calls) if "--validate-clone " in line)
        install = next(i for i, line in enumerate(calls) if "bash /tmp/macos-runner.sh '2.337.0'" in line)
        self.assertLess(install, bake)
        self.assertTrue(any("bash /tmp/validate-runner.sh" in line for line in calls[clone:validate]))
        self.assertLess(bake, clone)
        self.assertLess(clone, validate)
        self.assertTrue(any(line.startswith("tart delete bakery-validation-") for line in calls[validate:]))
        self.assertNotIn("tart delete test-golden", calls)
        requested = next(i for i, line in enumerate(calls) if "scp " == line[:4] and "bakery-requested-tools.json" in line)
        prepare = next(i for i, line in enumerate(calls) if line.startswith("bakery prepare-tools "))
        self.assertLess(requested, prepare)

    def test_disk_size_is_a_floor_for_local_goldens(self):
        for current, requested, resize in ((140, 180, True), (180, 180, False), (200, 180, False), (180, 100, False)):
            with self.subTest(current=current, requested=requested):
                result, calls = self.bake(disk=current, requested=requested)
                self.assertEqual(result.returncode, 0, result.stderr)
                resource_call = next(line for line in calls if line.startswith("tart set test-golden "))
                self.assertEqual("--disk-size" in resource_call, resize)
                self.assertIn("--cpu 6 --memory 12288", resource_call)

    def test_failed_bake_or_clone_validation_deletes_incomplete_golden(self):
        for phase in ("bash /tmp/macos-runner.sh", "bash /tmp/validate-runner.sh", "--bake", "--validate-clone"):
            with self.subTest(phase=phase):
                result, calls = self.bake(phase)
                self.assertEqual(result.returncode, 42, result.stderr)
                self.assertIn("tart delete test-golden", calls)
                self.assertTrue(any(line.startswith("tart delete bakery-validation-") for line in calls))
                if phase == "--bake":
                    self.assertFalse(any(line.startswith("tart clone test-golden ") for line in calls))


if __name__ == "__main__":
    unittest.main()
