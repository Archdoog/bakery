import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).parents[1]


class RunnerGoldenTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.workspace = Path(self.folder.name)
        self.binary = self.workspace / "bin"
        self.binary.mkdir()
        self.log = self.workspace / "commands.log"
        self.env = dict(os.environ, HOME=str(self.workspace), USER="admin",
                        PATH=f"{self.binary}:{os.environ['PATH']}", COMMAND_LOG=str(self.log),
                        BAKERY_RUNNER_VERSION="2.337.0", FAIL_PHASE="")

    def command(self, name, body=""):
        path = self.binary / name
        path.write_text('#!/bin/bash\nprintf "%s %s\\n" "${0##*/}" "$*" >> "$COMMAND_LOG"\n' + body)
        path.chmod(0o755)

    def run_script(self, script, *args):
        return subprocess.run(["bash", str(ROOT / "scripts" / script), *args],
                              env=self.env, capture_output=True, text=True, timeout=15)

    def bake(self, failure="", clone_only=False):
        self.env["CLONE_STARTED"] = str(self.workspace / "clone-started")
        self.env["FAIL_CLONE_ONLY"] = "true" if clone_only else "false"
        self.command("tart", 'if [[ "$1" == clone && "$2" == test-ubuntu ]]; then touch "$CLONE_STARTED"; fi\n'
                     """if [[ "$1" == get ]]; then echo '{"Disk":40}'; fi\n"""
                     '[[ "$1" != ip ]] || echo 192.0.2.1\n')
        self.command("scp")
        self.command("ssh", 'if [[ -n "$FAIL_PHASE" && "${@: -1}" == *"$FAIL_PHASE"* ]] && [[ "$FAIL_CLONE_ONLY" == false || -f "$CLONE_STARTED" ]]; then exit 42; fi\n')
        self.env["FAIL_PHASE"] = failure
        return self.run_script("bake-ubuntu.sh", "test-ubuntu")

    def test_bake_validates_a_fresh_clone_before_accepting_the_golden(self):
        result = self.bake()
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.log.read_text().splitlines()
        install = next(i for i, line in enumerate(calls) if "bash /tmp/linux-runner.sh '2.337.0'" in line)
        maintenance = calls[install]
        self.assertLess(maintenance.index("ubuntu-updates.py refresh"), maintenance.index("bash /tmp/ubuntu-install.sh"))
        self.assertLess(maintenance.index("bash /tmp/linux-runner.sh"), maintenance.index("ubuntu-updates.py seal"))
        clone = next(i for i, line in enumerate(calls) if line.startswith("tart clone test-ubuntu "))
        checks = [i for i, line in enumerate(calls) if line.startswith("ssh ") and "bash /tmp/validate-runner.sh" in line]
        self.assertEqual(len(checks), 2)
        self.assertTrue(all("ubuntu-updates.py verify" in calls[i] for i in checks))
        self.assertLess(install, checks[0])
        self.assertLess(checks[0], clone)
        self.assertLess(clone, checks[1])
        self.assertNotIn("tart delete test-ubuntu", calls)
        self.assertTrue(any(line.startswith("tart delete bakery-ubuntu-validation-") for line in calls[checks[1]:]))

    def test_failed_install_or_validation_deletes_the_incomplete_golden(self):
        for phase in ("ubuntu-updates.py refresh", "ubuntu-updates.py seal",
                      "bash /tmp/linux-runner.sh", "bash /tmp/validate-runner.sh"):
            with self.subTest(phase=phase):
                result = self.bake(phase)
                self.assertEqual(result.returncode, 42, result.stderr)
                self.assertIn("tart delete test-ubuntu", self.log.read_text().splitlines())
                self.log.unlink()

    def test_failed_clone_validation_rejects_the_golden(self):
        result = self.bake("bash /tmp/validate-runner.sh", clone_only=True)
        self.assertEqual(result.returncode, 42, result.stderr)
        calls = self.log.read_text().splitlines()
        self.assertTrue(any(line.startswith("tart clone test-ubuntu ") for line in calls))
        self.assertIn("tart delete test-ubuntu", calls)

    def prepare_runner(self):
        runner = self.workspace / "actions-runner"
        (runner / "bin").mkdir(parents=True)
        (runner / "runner-hooks").mkdir()
        (runner / ".bakery-runner-version").write_text("2.337.0\n")
        (runner / ".env").write_text("COREPACK_ENABLE_DOWNLOAD_PROMPT=0\n")
        for name, body in {
            "bin/Runner.Listener": "echo 2.337.0\n",
            "config.sh": 'printf "config %s\\n" "$*" >> "$COMMAND_LOG"\nprintf "%s" "$PATH" > .path\ncp "bin/${SERVICE_TEMPLATE:-systemd.svc.sh.template}" svc.sh\nchmod +x svc.sh\n',
            "bin/systemd.svc.sh.template": 'printf "service %s\\n" "$*" >> "$COMMAND_LOG"\n',
            "bin/darwin.svc.sh.template": 'printf "service %s\\n" "$*" >> "$COMMAND_LOG"\n',
            "runner-hooks/job-completed.sh": "",
        }.items():
            path = runner / name
            path.write_text("#!/bin/bash\n" + body)
            path.chmod(0o755)
        self.command("sudo", 'if [[ "$1" == ./* ]]; then "$@"; fi\n')
        for name in ("pkill", "sleep", "python3"):
            self.command(name)
        for name in ("curl", "apt-get", "npm"):
            self.command(name, "exit 97\n")
        return runner

    def provision(self, version="latest", ephemeral="true", kind="linux"):
        self.env["SERVICE_TEMPLATE"] = "systemd.svc.sh.template" if kind == "linux" else "darwin.svc.sh.template"
        return self.run_script(f"provision-{kind}.sh", "test-org", "test-token", "test-1", "linux,arm64", version, ephemeral)

    def test_replacement_reuses_baked_files_without_package_downloads(self):
        runner = self.prepare_runner()
        (runner / ".env").write_text(f"PATH={self.env['PATH']}\nCOREPACK_ENABLE_DOWNLOAD_PROMPT=0\n")
        self.assertFalse((runner / "svc.sh").exists())
        before = (runner / ".env").read_bytes()
        for kind in ("linux", "macos"):
            for version, ephemeral in (("latest", "true"), ("2.337.0", "false")):
                with self.subTest(kind=kind, version=version):
                    result = self.provision(version, ephemeral, kind)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    calls = self.log.read_text()
                    self.assertIn("--disableupdate", calls)
                    self.assertEqual("--ephemeral" in calls, ephemeral == "true")
                    self.assertIn("service start", calls)
                    self.assertEqual((runner / ".path").read_text(), self.env["PATH"])
                    self.assertNotIn("curl ", calls)
                    self.assertNotIn("apt-get ", calls)
                    self.assertNotIn("tee ", calls)
                    self.assertEqual((runner / ".env").read_bytes(), before)
                    self.log.unlink()

    def test_bake_prepares_an_unregistered_runner_and_requires_dependencies(self):
        runner = self.prepare_runner()
        dependency_installer = runner / "bin/installdependencies.sh"
        dependency_installer.write_text('#!/bin/bash\nexit "${DEPENDENCY_STATUS:-0}"\n')
        dependency_installer.chmod(0o755)
        (runner / ".bakery-runner-version").unlink()
        archive = self.workspace / "package.tgz"
        subprocess.run(["tar", "czf", str(archive), "-C", str(runner), "."], check=True)
        self.env["RUNNER_ARCHIVE"] = str(archive)
        self.command("curl", 'cp "$RUNNER_ARCHIVE" runner.tar.gz\n')
        (runner / "stale-runner-file").touch()
        result = self.run_script("bake/linux-runner.sh", "2.337.0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((runner / ".bakery-runner-version").read_text(), "2.337.0\n")
        self.assertIn("ACTIONS_RUNNER_HOOK_JOB_COMPLETED=", (runner / ".env").read_text())
        self.assertIn("RUNNER_TOOL_CACHE=/opt/hostedtoolcache", (runner / ".env").read_text())
        self.assertFalse((runner / "stale-runner-file").exists())
        self.assertNotIn("config ", self.log.read_text())
        self.assertNotIn("service ", self.log.read_text())
        shutil.rmtree(runner)
        self.env["DEPENDENCY_STATUS"] = "42"
        result = self.run_script("bake/linux-runner.sh", "2.337.0")
        self.assertEqual(result.returncode, 42, result.stderr)
        self.assertFalse((runner / ".bakery-runner-version").exists())

    def test_macos_bake_prepares_the_environment_and_time_sync_without_registration(self):
        runner = self.prepare_runner()
        (runner / ".bakery-runner-version").unlink()
        archive = self.workspace / "package.tgz"
        subprocess.run(["tar", "czf", str(archive), "-C", str(runner), "."], check=True)
        self.env["RUNNER_ARCHIVE"] = str(archive)
        self.command("curl", 'cp "$RUNNER_ARCHIVE" runner.tar.gz\n')
        (runner / "stale-runner-file").touch()
        result = self.run_script("bake/macos-runner.sh", "2.337.0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("launchctl bootstrap system", self.log.read_text())
        self.assertFalse((runner / "stale-runner-file").exists())
        self.assertNotIn("config ", self.log.read_text())
        self.assertNotIn("service ", self.log.read_text())
        self.assertIn(str(self.workspace / ".local/bin"), (runner / ".env").read_text())
        self.assertIn("RUNNER_TOOL_CACHE=/opt/hostedtoolcache", (runner / ".env").read_text())
        self.assertEqual((runner / ".bakery-runner-version").read_text(), "2.337.0\n")

    def test_bake_rejects_registered_roots_before_replacing_runner_files(self):
        runner = self.prepare_runner()
        credentials = runner / ".credentials"
        credentials.write_text("registered")
        for kind in ("linux", "macos"):
            result = self.run_script(f"bake/{kind}-runner.sh", "2.337.0")
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(credentials.read_text(), "registered")
            self.assertFalse(self.log.exists())

    def test_clone_validation_rejects_credentials_and_missing_tools(self):
        runner = self.prepare_runner()
        for name in ("java", "node", "corepack", "python3", "rustc", "cargo", "just", "uv"):
            self.command(name)
        result = self.run_script("bake/validate-runner.sh")
        self.assertEqual(result.returncode, 0, result.stderr)
        (runner / ".credentials").touch()
        self.assertNotEqual(self.run_script("bake/validate-runner.sh").returncode, 0)
        (runner / ".credentials").unlink()
        self.command("uv", "exit 42\n")
        self.assertEqual(self.run_script("bake/validate-runner.sh").returncode, 42)

    def test_missing_or_mismatched_golden_fails_before_registration(self):
        result = self.provision()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Rebuild", result.stderr)
        runner = self.prepare_runner()
        for kind in ("linux", "macos"):
            result = self.provision("2.338.0", kind=kind)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("differs", result.stderr)
        (runner / "bin/Runner.Listener").write_text("#!/bin/bash\necho 2.336.0\n")
        for kind in ("linux", "macos"):
            result = self.provision(kind=kind)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("incomplete", result.stderr)
        self.assertFalse(self.log.exists())


if __name__ == "__main__":
    unittest.main()
