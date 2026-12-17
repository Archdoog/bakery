"""Cache ARM64 Temurin JDKs 21 and 25 for actions/setup-java."""

import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request


CACHE = Path("/opt/hostedtoolcache")
TOOL = "Java_Temurin-Hotspot_jdk"


def _home(path):
    mac_home = path / "Contents" / "Home"
    return mac_home if mac_home.is_dir() else path


def _check(path, major):
    result = subprocess.run([str(_home(path) / "bin" / "java"), "--version"],
                            check=True, capture_output=True, text=True)
    version = re.search(r'^(?:openjdk|java)\s+(?:version\s+)?"?(\d+)[^\n]*', result.stdout, re.MULTILINE)
    if not version or int(version.group(1)) != major:
        raise RuntimeError(f"The cached JDK does not match Java {major}.")
    print(version.group(0), flush=True)


def _install(major, system, cache):
    url = (f"https://api.adoptium.net/v3/assets/latest/{major}/hotspot"
           f"?architecture=aarch64&image_type=jdk&os={system}&vendor=eclipse")
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "bakery-golden"}), timeout=60) as response:
        release = json.load(response)[0]
    version = release["version"]["semver"]
    if not re.fullmatch(r"\d+\.\d+\.\d+(?:\+[0-9A-Za-z.-]+)?", version):
        raise RuntimeError("The Temurin release has an invalid version.")
    if release["version"]["major"] != major:
        raise RuntimeError("The Temurin release has the wrong Java version.")
    target = cache / TOOL / version.replace("+", "-") / "arm64"
    marker = target.with_suffix(".complete")
    if marker.is_file():
        _check(target, major)
        return target
    package = release["binary"]["package"]
    cache.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache, prefix=".bakery-java-") as folder:
        folder = Path(folder)
        archive = folder / "jdk.tar.gz"
        digest = hashlib.sha256()
        request = urllib.request.Request(package["link"], headers={"User-Agent": "bakery-golden"})
        with urllib.request.urlopen(request, timeout=120) as response, archive.open("wb") as output:
            while chunk := response.read(1024 * 1024):
                digest.update(chunk)
                output.write(chunk)
        if digest.hexdigest() != package["checksum"]:
            raise RuntimeError("The Temurin archive checksum does not match.")
        extracted = folder / "jdk"
        extracted.mkdir()
        subprocess.run(["tar", "xzf", str(archive), "--strip-components=1", "-C", str(extracted)], check=True)
        _check(extracted, major)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            shutil.rmtree(target)
        extracted.rename(target)
        marker.touch()
    print(f"Cached Temurin {version} at {target}", flush=True)
    return target


def _verify(cache):
    for major in (21, 25):
        entries = [path for path in (cache / TOOL).glob(f"{major}.*/arm64")
                   if path.with_suffix(".complete").is_file() and "-ea" not in path.parent.name]
        if not entries:
            raise RuntimeError(f"The runner tool cache has no completed Temurin {major} JDK.")
        for path in entries:
            _check(path, major)


if __name__ == "__main__":
    if sys.argv[1:] == ["--verify"]:
        _verify(CACHE)
    elif not sys.argv[1:]:
        if platform.machine() not in ("arm64", "aarch64") or sys.platform not in ("darwin", "linux"):
            raise RuntimeError("The Java bake requires ARM64 macOS or Linux.")
        subprocess.run(["sudo", "mkdir", "-p", str(CACHE)], check=True)
        subprocess.run(["sudo", "chown", f"{os.getuid()}:{os.getgid()}", str(CACHE)], check=True)
        for major in (21, 25):
            _install(major, "mac" if sys.platform == "darwin" else "linux", CACHE)
    else:
        raise SystemExit("Use cache-java.py or cache-java.py --verify.")
