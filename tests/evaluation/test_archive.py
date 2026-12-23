"""Read-only checks on synthetic archives in a temporary directory."""
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
import warnings
from zipfile import ZipFile

from evaluation.packcheck import check_zip


class ArchiveTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.archive = Path(folder.name) / "fixture.zip"
        self.checksums = {f"t{i}": f"digest{i}" for i in range(100)}
        self.files = {"job/config.json": b"{}", "job/result.json": b'{"id":"sample"}'}
        for task, checksum in self.checksums.items():
            trial = f"job/{task}__abc/"
            self.files[trial + "result.json"] = json.dumps({
                "task_name": f"fake/{task}", "task_checksum": checksum}).encode()
            self.files[trial + "config.json"] = b'{"job_id":"sample"}'
            event = {"type":"model", "response_id":task, "response":{
                "id": task, "choices":[{"message":{"content":"reply"}}]}}
            self.files[trial + "agent/trajectory.json"] = json.dumps({"events":[event]}).encode()

    def run_check(self, *, duplicate=False, extra=False, **overrides):
        manifest = dict(manifest_version=1, release="release", harness_version="sha",
                        harbor_version="h", track2_version="v", batch_id="dry",
                        created_at="2026-01-01T00:00:00Z",
                        files={k: hashlib.sha256(v).hexdigest() for k,v in self.files.items()})
        with ZipFile(self.archive, "w") as fixture:
            fixture.writestr("manifest.json", json.dumps(manifest | overrides))
            fixture.mkdir("job/t0__abc/empty")
            for key, value in self.files.items():
                fixture.writestr(key, value)
            if duplicate:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", UserWarning)
                    fixture.writestr("job/config.json", b"{}")
            if extra:
                fixture.writestr("job/surprise", b"extra")
        original = self.archive.read_bytes()
        result = check_zip(self.archive, self.checksums, batch_id="dry", release="release",
                           harness_sha="sha", harbor_version="h", track2_version="v",
                           secrets=["private-marker"])
        self.assertEqual(self.archive.read_bytes(), original)
        return result

    def test_valid(self):
        self.assertEqual(self.run_check(), ([], []))

    def test_duplicate_extra_or_corrupt(self):
        self.assertTrue(self.run_check(duplicate=True)[0])
        self.assertTrue(self.run_check(extra=True)[0])
        self.archive.write_bytes(b"broken archive")
        errors, _ = check_zip(self.archive, self.checksums, batch_id="dry", release="release",
                              harness_sha="sha", harbor_version="h", track2_version="v")
        self.assertTrue(errors)

    def test_manifest(self):
        for k in ("release","batch_id","harbor_version","harness_version","track2_version"):
            with self.subTest(k=k):
                self.assertTrue(self.run_check(**{k:"wrong"})[0])
        files = {k: hashlib.sha256(v).hexdigest() for k,v in self.files.items()}
        files["job/config.json"] = "0"*64
        self.assertTrue(self.run_check(files=files)[0])

    def test_dangerous_name(self):
        self.files["job/../outside"] = b"no"
        self.assertTrue(self.run_check()[0])

    def test_false_full_batch(self):
        self.files["job/t1__abc/result.json"] = self.files["job/t2__abc/result.json"]
        errors, warnings = self.run_check()
        self.assertTrue(errors)
        self.assertTrue(any("t1" in w for w in warnings))

    def test_bad_state(self):
        key = "job/t1__abc/result.json"
        self.files[key] = json.dumps(dict(json.loads(self.files[key]), task_checksum="wrong",
                                          exception_info={"reason":"oops"})).encode()
        self.files["job/t1__abc/config.json"] = b'{"job_id":"foreign"}'
        self.files["job/t1__abc/agent/trajectory.json"] = b'{"events":[]}'
        errors, warnings = self.run_check()
        for key in ("job_id", "task_checksum", "exception", "trajectory"):
            self.assertIn(key, str(errors + warnings))

    def test_secret_scan(self):
        self.files["job/note"] = b"x" * (2**16 - 2) + b"private-marker"
        errors, _ = self.run_check()
        self.assertTrue(errors)
        self.assertNotIn("private-marker", str(errors))
