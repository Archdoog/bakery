"""Refresh Ubuntu packages during a golden bake and check the clone update policy."""

import datetime
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time


ROOT = Path("/")
UNITS = tuple(f"{name}.{kind}" for name in (
    "apt-daily", "apt-daily-upgrade", "update-notifier-download", "update-notifier-motd"
) for kind in ("timer", "service"))
PERIODIC = ("Enable", "Update-Package-Lists", "Unattended-Upgrade", "Download-Upgradeable-Packages")
HOOKS = ("90-updates-available", "91-release-upgrade")


def _run(*args):
    return subprocess.check_output(args, text=True,
                                   env=dict(os.environ, DEBIAN_FRONTEND="noninteractive"))


def _record_path():
    return ROOT / "var/lib/bakery/ubuntu-maintenance.json"


def _units():
    return [unit for unit in UNITS if any((ROOT / folder / unit).exists()
            for folder in ("usr/lib/systemd/system", "lib/systemd/system"))]


def _configure():
    policy = ROOT / "etc/apt/apt.conf.d/99zz-bakery-golden"
    policy.parent.mkdir(parents=True, exist_ok=True)
    policy.write_text("".join(f'APT::Periodic::{key} "0";\n' for key in PERIODIC))
    units = _units()
    if not all(unit in units for unit in UNITS[:4]):
        raise RuntimeError("The Ubuntu image has no APT timer units.")
    for unit in units:
        if unit.endswith(".timer"):
            _run("systemctl", "stop", unit)
        _run("systemctl", "mask", unit)
    for name in HOOKS:
        path = ROOT / "etc/update-motd.d" / name
        if path.exists():
            path.chmod(path.stat().st_mode & ~0o111)


def _wait_for_idle(timeout=900):
    deadline = time.monotonic() + timeout
    while any(_run("systemctl", "show", unit, "--property=ActiveState", "--value").strip()
              in ("active", "activating", "deactivating")
              for unit in _units() if unit.endswith(".service")):
        if time.monotonic() >= deadline:
            raise TimeoutError("Scheduled package maintenance did not finish within 900 seconds.")
        time.sleep(5)


def _now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _refresh(source):
    record = _record_path()
    record.unlink(missing_ok=True)
    _configure()
    _wait_for_idle()
    _verify_policy()
    if _run("dpkg", "--audit").strip():
        raise RuntimeError("Ubuntu packages have incomplete installation work.")
    started = _now()
    print("Refresh Ubuntu package indexes and installed packages.", flush=True)
    _run("apt-get", "-o", "APT::Update::Error-Mode=any", "update")
    _run("apt-get", "-o", "DPkg::Lock::Timeout=900", "-o", "Dpkg::Options::=--force-confdef",
         "-o", "Dpkg::Options::=--force-confold", "-y", "dist-upgrade")
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(json.dumps({"phase": "updated", "source_image": source,
                                 "started_at": started, "packages_updated_at": _now()}, indent=2) + "\n")


def _packages():
    return "".join(sorted(_run("dpkg-query", "-W", "-f=${binary:Package}\t${Version}\n").splitlines(True)))


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _seal():
    record = _record_path()
    details = json.loads(record.read_text())
    if details["phase"] != "updated":
        raise RuntimeError("Refresh Ubuntu packages before sealing the golden.")
    _configure()
    _wait_for_idle()
    _verify_policy()
    if _run("dpkg", "--audit").strip():
        raise RuntimeError("Ubuntu packages have incomplete installation work.")
    packages = _packages()
    (record.parent / "ubuntu-packages.tsv").write_text(packages)
    sources = [ROOT / "etc/apt/sources.list"]
    sources += sorted((ROOT / "etc/apt/sources.list.d").glob("*.list"))
    sources += sorted((ROOT / "etc/apt/sources.list.d").glob("*.sources"))
    details.update(phase="sealed", sealed_at=_now(), packages_sha256=_digest(packages.encode()),
                   package_count=len(packages.splitlines()), os_release=(ROOT / "etc/os-release").read_text(),
                   sources_sha256=_digest(b"".join(p.read_bytes() for p in sources if p.is_file())),
                   maintenance_script_sha256=_digest(Path(__file__).read_bytes()), units=_units())
    record.write_text(json.dumps(details, indent=2) + "\n")
    print(f"Sealed Ubuntu package inventory at {details['sealed_at']}.", flush=True)


def _verify():
    details = json.loads(_record_path().read_text())
    if details["phase"] != "sealed" or details["packages_sha256"] != _digest(_packages().encode()):
        raise RuntimeError("The Ubuntu package inventory differs from the completed golden refresh.")
    for key in ("started_at", "packages_updated_at", "sealed_at"):
        datetime.datetime.fromisoformat(details[key])
    _verify_policy()
    print(f"Ubuntu package refresh completed at {details['sealed_at']}. Automatic package updates are disabled.", flush=True)


def _verify_policy():
    for unit in _units():
        if _run("systemctl", "show", unit, "--property=UnitFileState", "--value").strip() != "masked":
            raise RuntimeError(f"The automatic update unit {unit} is not masked.")
        if _run("systemctl", "show", unit, "--property=ActiveState", "--value").strip() not in ("inactive", "failed"):
            raise RuntimeError(f"The automatic update unit {unit} is active.")
    for key in PERIODIC:
        value = _run("apt-config", "shell", "value", f"APT::Periodic::{key}").strip()
        if value != "value='0'":
            raise RuntimeError(f"APT::Periodic::{key} permits automatic package activity.")
    for name in HOOKS:
        path = ROOT / "etc/update-motd.d" / name
        if path.exists() and path.stat().st_mode & 0o111:
            raise RuntimeError(f"The login update hook {name} is executable.")


if __name__ == "__main__":
    if os.geteuid() != 0:
        raise SystemExit("Run Ubuntu golden maintenance with sudo.")
    if len(sys.argv) == 3 and sys.argv[1] == "refresh":
        _refresh(sys.argv[2])
    elif sys.argv[1:] == ["seal"]:
        _seal()
    elif sys.argv[1:] == ["verify"]:
        _verify()
    else:
        raise SystemExit("Usage: ubuntu-updates.py refresh SOURCE | seal | verify")
