"""Test a setup-java bundle against the baked cache with networking disabled."""

import hashlib
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Usage: validate-java-action.py ACTION_BUNDLE")
    action = Path(sys.argv[1]).resolve()
    print(f"setup-java bundle SHA-256: {hashlib.sha256(action.read_bytes()).hexdigest()}", flush=True)
    node = Path.home() / "actions-runner/externals/node24/bin/node"
    print(subprocess.check_output([str(node), "--version"], text=True).strip(), flush=True)
    if platform.system() == "Darwin":
        offline = ["sandbox-exec", "-p", "(version 1)(allow default)(deny network*)"]
    else:
        offline = ["sudo", "unshare", "--net", "--", "sudo", "-u", os.environ["USER"], "--"]
    print(f"Network isolation: {offline[0]}", flush=True)
    for major in (21, 25, 99):
        with tempfile.TemporaryDirectory(prefix="bakery-java-action-") as folder:
            folder = Path(folder)
            env = {key: os.environ[key] for key in ("PATH", "HOME", "USER", "TMPDIR") if key in os.environ}
            env.update({"RUNNER_TOOL_CACHE": "/opt/hostedtoolcache", "RUNNER_TEMP": str(folder),
                        "GITHUB_WORKSPACE": str(folder), "INPUT_DISTRIBUTION": "temurin",
                        "INPUT_JAVA-VERSION": str(major), "INPUT_JAVA-PACKAGE": "jdk",
                        "INPUT_ARCHITECTURE": "arm64", "INPUT_CHECK-LATEST": "false",
                        "INPUT_OVERWRITE-SETTINGS": "true", "INPUT_SERVER-ID": "github",
                        "INPUT_SERVER-USERNAME": "GITHUB_ACTOR", "INPUT_SERVER-PASSWORD": "GITHUB_TOKEN",
                        "INPUT_SETTINGS-PATH": str(folder), "INPUT_JOB-STATUS": "success"})
            for name in ("GITHUB_ENV", "GITHUB_PATH", "GITHUB_OUTPUT"):
                path = folder / name
                path.touch()
                env[name] = str(path)
            command = offline + ["env"] + [f"{key}={value}" for key, value in env.items()] + [str(node), str(action)]
            try:
                result = subprocess.run(command, capture_output=True, text=True, timeout=45)
            except subprocess.TimeoutExpired as error:
                if major != 99 or b"Trying to resolve" not in (error.stdout or b""):
                    raise
                print((error.stdout or b"").decode(errors="replace"), flush=True)
                print("Java 99 offline resolution reached the 45-second limit.", flush=True)
                continue
            print(result.stdout, flush=True)
            if major == 99:
                if result.returncode == 0 or "Trying to resolve" not in result.stdout:
                    raise RuntimeError("The missing-JDK control did not fail during offline resolution.")
                print(result.stderr[:2000], flush=True)
                print("Java 99 cache-miss control failed with networking disabled.", flush=True)
            elif result.returncode or "from tool-cache" not in result.stdout:
                raise RuntimeError(f"Java {major} did not resolve from the offline cache: {result.stderr}")
            else:
                expected = "/opt/hostedtoolcache/Java_Temurin-Hotspot_jdk/"
                if expected not in Path(env["GITHUB_ENV"]).read_text():
                    raise RuntimeError("setup-java did not export the baked JDK path.")
                print(f"Java {major} resolved from the baked cache with networking disabled.", flush=True)
