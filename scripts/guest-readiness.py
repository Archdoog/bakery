"""Wait for guest boot completion and host recovery before runner registration."""

import hashlib
import json
import os
import platform
import plistlib
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time


def run(*args, timeout=180):
    return subprocess.run(args, check=True, capture_output=True, text=True, timeout=timeout).stdout.strip()


def check_simulator_targets(targets, devices):
    runtimes = json.loads(run("xcrun", "simctl", "list", "runtimes", "-j"))["runtimes"]
    selected = set()
    for target in targets:
        version = target["version"]
        names = set(target.get("devices", []))
        found = set()
        mounted = False
        for runtime in runtimes:
            identifier = runtime["identifier"]
            if (not runtime["isAvailable"] or runtime["version"] != version
                    or (target.get("build") and runtime.get("buildversion") != target["build"])
                    or not identifier.startswith("com.apple.CoreSimulator.SimRuntime.iOS-")):
                continue
            matches = [device for device in devices.get(identifier, []) if device["name"] in names]
            if names and not matches:
                continue
            info = Path(runtime["bundlePath"]) / "Contents" / "Info.plist"
            with info.open("rb") as stream:
                if not plistlib.load(stream).get("CFBundleIdentifier"):
                    raise RuntimeError(f"The runtime identifier is missing from {info}.")
            mounted = True
            found.update(device["name"] for device in matches)
            selected.update(device["udid"] for device in matches)
        if not mounted and not names:
            raise RuntimeError(f"The configured iOS {version} runtime is unavailable.")
        if names - found:
            raise RuntimeError(f"Missing devices for iOS {version}: {sorted(names - found)}")
    return selected


def shutdown_simulator(udid):
    """Shut down the simulator with this UDID. Raise if shutdown cannot be confirmed."""
    try:
        run("xcrun", "simctl", "shutdown", udid)
    except subprocess.CalledProcessError:
        devices = json.loads(run("xcrun", "simctl", "list", "devices", "-j"))["devices"]
        if not any(device["udid"] == udid and device["state"] == "Shutdown"
                   for entries in devices.values() for device in entries):
            raise


def simulator_devices(targets):
    """Return available devices and selected UDIDs when all targets are available."""
    deadline = time.monotonic() + 180
    while True:
        devices = json.loads(run("xcrun", "simctl", "list", "devices", "available", "-j"))["devices"]
        try:
            selected = check_simulator_targets(targets, devices) if targets else set()
            return devices, selected
        except RuntimeError as error:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            print(f"Wait for simulator catalog: {error}", flush=True)
            time.sleep(min(5, remaining))


def warm_simulators(targets=()):
    devices, selected = simulator_devices(targets)
    for runtime, entries in devices.items():
        if not runtime.startswith("com.apple.CoreSimulator.SimRuntime.iOS-"):
            continue
        for device in entries:
            udid = device["udid"]
            print(f"Initialize simulator: {device['name']} ({udid})", flush=True)
            if device["state"] != "Booted":
                run("xcrun", "simctl", "boot", udid)
            try:
                run("xcrun", "simctl", "bootstatus", udid, "-b")
                if udid in selected:
                    wait_for_host()
                    with tempfile.TemporaryDirectory() as folder:
                        screen = Path(folder) / "screen.png"
                        run("xcrun", "simctl", "io", udid, "screenshot", str(screen))
                        if not screen.is_file() or not screen.stat().st_size:
                            raise RuntimeError(f"The simulator {udid} returned an empty screenshot.")
            finally:
                readiness_failed = sys.exc_info()[0] is not None
                try:
                    shutdown_simulator(udid)
                except Exception as error:
                    if not readiness_failed:
                        raise
                    print(f"Simulator cleanup also failed: {error}", file=sys.stderr)
                    if isinstance(error, subprocess.CalledProcessError) and error.stderr:
                        print(error.stderr, file=sys.stderr)


def wait_for_host(timeout=900):
    limit = 2 * (os.cpu_count() or 1)
    deadline = time.monotonic() + timeout
    stable = 0
    while True:
        load = os.getloadavg()[0]
        stable = stable + 1 if load <= limit else 0
        print(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} Host load: {load:.2f}, limit {limit}, stable samples {stable}/3", flush=True)
        if stable == 3:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"Host load did not settle within {timeout} seconds.")
        time.sleep(min(5, remaining))


def simulator_inventory(targets):
    devices, _ = simulator_devices(targets)
    runtimes = json.loads(run("xcrun", "simctl", "list", "runtimes", "-j"))["runtimes"]
    return {
        "runtimes": sorted([
            {key: runtime.get(key) for key in ("identifier", "version", "buildversion", "isAvailable")}
            for runtime in runtimes
            if runtime["identifier"].startswith("com.apple.CoreSimulator.SimRuntime.iOS-")
        ], key=lambda runtime: runtime["identifier"]),
        "devices": {runtime: sorted([
            {key: device[key] for key in ("name", "udid")} for device in entries
        ], key=lambda device: device["udid"])
            for runtime, entries in devices.items()
            if runtime.startswith("com.apple.CoreSimulator.SimRuntime.iOS-")},
    }


def golden_configuration(tools):
    xcodes = {}
    for info in sorted(Path("/Applications").glob("Xcode*.app/Contents/Info.plist")):
        with info.open("rb") as stream:
            details = plistlib.load(stream)
        xcodes[str(info)] = {key: details.get(key) for key in ("CFBundleShortVersionString", "CFBundleVersion")}
    return {
        "os": platform.platform(),
        "xcode": run("xcodebuild", "-version"),
        "developer_dir": run("xcode-select", "-p"),
        "xcodes": xcodes,
        "simulators": simulator_inventory(tools.get("simulators", [])),
    }


def validation_path():
    return Path.home() / "bakery-diagnostics" / "golden-validation.json"


def readiness_version():
    return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def record_golden_validation(tools):
    record = {
        "readiness_version": readiness_version(),
        "bakery_version": run("/tmp/bakery", "--version"),
        "requested_tools": json.loads(Path("/tmp/bakery-requested-tools.json").read_text()),
        "resolved_tools": tools,
        "configuration": golden_configuration(tools),
    }
    path = validation_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(record, sort_keys=True) + "\n")
    temporary.replace(path)


def check_golden_validation(metadata, required=False):
    path = validation_path()
    if not path.is_file():
        if required:
            raise RuntimeError("The golden validation record is missing. Rebuild the golden.")
        print("No golden validation record. Bakery runs full readiness checks.", flush=True)
        return None
    record = json.loads(path.read_text())
    if record.get("readiness_version") != readiness_version():
        if required:
            raise RuntimeError("The golden readiness version differs. Rebuild the golden.")
        print("The golden readiness version differs. Bakery runs full readiness checks.", flush=True)
        return None
    expected = metadata.get("golden_tools")
    if expected is not None and expected != record["requested_tools"]:
        raise RuntimeError("The configured golden tools differ from the baked tools. Rebuild the golden.")
    if golden_configuration(record["resolved_tools"]) != record["configuration"]:
        raise RuntimeError("The guest tools differ from the validated golden. Rebuild the golden.")
    print("Golden configuration matches the validation record.", flush=True)
    return record


def wait_for_linux_boot():
    if shutil.which("cloud-init"):
        print(run("cloud-init", "status", "--wait", timeout=900), flush=True)
    else:
        print("cloud-init is not installed.", flush=True)
    print(run("systemctl", "is-system-running", "--wait", timeout=900), flush=True)


def diagnostics(simulators=False):
    commands = (
        (("sysctl", "vm.loadavg", "vm.swapusage"), ("memory_pressure", "-Q"),
         ("ps", "-Ao", "pcpu,pmem,rss,comm", "-r"))
        if sys.platform == "darwin" else
        (("uptime",), ("free", "-b"), ("systemctl", "--failed", "--no-pager"),
         ("ps", "-eo", "pcpu,pmem,rss,comm", "--sort=-pcpu"))
    )
    if simulators and sys.platform == "darwin":
        commands += (("xcrun", "simctl", "list", "runtimes", "-j"),
                     ("xcrun", "simctl", "list", "devices", "-j"),
                     ("xcrun", "simctl", "runtime", "list", "-j"))
    for args in commands:
        try:
            if args[0] == "xcrun":
                print("Diagnostics: " + " ".join(args), flush=True)
            result = subprocess.run(args, capture_output=True, text=True, timeout=10)
            print(result.stdout if args[0] != "ps" else "\n".join(result.stdout.splitlines()[:9]), flush=True)
            if result.returncode and result.stderr:
                print(result.stderr, flush=True)
        except (OSError, subprocess.TimeoutExpired) as error:
            print(f"Cannot collect {args[0]} diagnostics: {error}", flush=True)


def main(boot_only=False, bake=False, validate_clone=False):
    metadata = json.loads(os.environ.get("BAKERY_RUNNER_METADATA", "{}"))
    cpu = os.cpu_count()
    phase = "clone-validation" if validate_clone else "bake" if bake else "boot" if boot_only else "admission"
    details = {"phase": phase, "configured": metadata, "actual_cpu": cpu, "os": platform.platform()}
    if sys.platform == "darwin":
        memory = int(run("sysctl", "-n", "hw.memsize"))
        details.update(actual_memory_bytes=memory, boot=run("sysctl", "-n", "kern.boottime"),
                       xcode=run("xcodebuild", "-version"))
    else:
        details.update(meminfo=Path("/proc/meminfo").read_text(), uptime=Path("/proc/uptime").read_text())
    print(json.dumps(details), flush=True)
    diagnostics()
    try:
        if metadata and cpu != metadata["cpu"]:
            raise RuntimeError("Guest CPU count differs from the runner configuration. Recycle this runner.")
        if sys.platform == "darwin":
            if metadata and memory != metadata["memory_gb"] * 1024**3:
                raise RuntimeError("Guest memory differs from the runner configuration. Recycle this runner.")
            targets = metadata.get("simulators") or []
            if bake:
                validation_path().unlink(missing_ok=True)
                tools = json.loads(Path("/tmp/bakery-tools.json").read_text())
                targets = tools.get("simulators", [])
            validation = None if bake else check_golden_validation(metadata, required=validate_clone)
            if validate_clone:
                targets = validation["resolved_tools"].get("simulators", [])
            if validation is None or validate_clone:
                warm_simulators(targets)
        else:
            wait_for_linux_boot()
        if not boot_only and (sys.platform != "darwin" or bake or validate_clone or validation is None):
            wait_for_host()
        if bake:
            record_golden_validation(tools)
    finally:
        diagnostics(simulators=sys.exc_info()[0] is not None)


if __name__ == "__main__":
    try:
        main(boot_only=sys.argv[1:] == ["--boot-only"], bake=sys.argv[1:] == ["--bake"],
             validate_clone=sys.argv[1:] == ["--validate-clone"])
    except (OSError, ValueError, plistlib.InvalidFileException, RuntimeError, subprocess.SubprocessError) as error:
        print(f"Runner readiness failed: {error}", file=sys.stderr)
        if isinstance(error, subprocess.CalledProcessError):
            for output in (error.stdout, error.stderr):
                if output:
                    print(output, file=sys.stderr)
        sys.exit(1)
