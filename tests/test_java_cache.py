import hashlib
import importlib.util
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location("java_cache", Path(__file__).parents[1] / "scripts/bake/cache-java.py")
cache = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cache)


class JavaCacheTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)

    def release(self, major, system="linux", checksum=None, binary_major=None):
        data = io.BytesIO()
        with tarfile.open(fileobj=data, mode="w:gz") as archive:
            name = "jdk/Contents/Home/bin/java" if system == "mac" else "jdk/bin/java"
            binary = f"#!/bin/sh\necho 'openjdk {binary_major or major}.0.1'\n".encode()
            entry = tarfile.TarInfo(name)
            entry.mode = 0o755
            entry.size = len(binary)
            archive.addfile(entry, io.BytesIO(binary))
        data = data.getvalue()
        release = {"version": {"major": major, "semver": f"{major}.0.1+9"},
                   "binary": {"package": {"link": "https://example.com/jdk.tar.gz",
                   "checksum": checksum or hashlib.sha256(data).hexdigest()}}}
        responses = [io.BytesIO(json.dumps([release]).encode()), io.BytesIO(data)]
        return patch.object(cache.urllib.request, "urlopen", side_effect=responses)

    def test_java_21_and_25_have_completed_action_cache_entries_on_both_platforms(self):
        for system in ("linux", "mac"):
            root = self.root / system
            for major in (21, 25):
                with self.release(major, system):
                    target = cache._install(major, system, root)
                self.assertEqual(target, root / cache.TOOL / f"{major}.0.1-9" / "arm64")
                self.assertTrue(target.with_suffix(".complete").is_file())
            cache._verify(root)

    def test_bad_checksum_cannot_publish_java_25_or_damage_java_21(self):
        with self.release(21):
            prior = cache._install(21, "linux", self.root)
        with self.release(25, checksum="0" * 64), self.assertRaisesRegex(RuntimeError, "checksum"):
            cache._install(25, "linux", self.root)
        self.assertTrue(prior.with_suffix(".complete").is_file())
        self.assertFalse(list((self.root / cache.TOOL).glob("25.*/arm64.complete")))

    def test_wrong_java_binary_cannot_publish_a_completed_entry(self):
        with self.release(25, binary_major=21), self.assertRaisesRegex(RuntimeError, "does not match"):
            cache._install(25, "linux", self.root)
        self.assertFalse(list((self.root / cache.TOOL).glob("25.*/arm64.complete")))

    def test_missing_completion_marker_rejects_an_incomplete_clone(self):
        for major in (21, 25):
            with self.release(major):
                target = cache._install(major, "linux", self.root)
        target.with_suffix(".complete").unlink()
        with self.assertRaisesRegex(RuntimeError, "no completed Temurin 25"):
            cache._verify(self.root)

    def test_version_check_reads_the_version_after_a_jvm_warning(self):
        output = cache.subprocess.CompletedProcess([], 0, "[0.014s][warning][cds] Archive disabled\nopenjdk 21.0.13.1 LTS\n", "")
        with patch.object(cache.subprocess, "run", return_value=output):
            cache._check(self.root, 21)


if __name__ == "__main__":
    unittest.main()
