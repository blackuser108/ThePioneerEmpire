"""Synthetic job-tree fixtures for the E5 pre-pack checklist. No real jobs."""
import json
import tempfile
import unittest
from pathlib import Path

from evaluation.packcheck import check_job, check_zip_size, find_secret

TASKS = [f"d4.tong-tien-hoa-don.s{i:04d}" for i in range(1, 5)]
CHECKSUMS = {task: f"sha-{task}" for task in TASKS}


class JobTree(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.job = self.root / "jobs" / "b1"
        self.job.mkdir(parents=True)
        (self.job / "config.json").write_text("{}", encoding="utf8")
        self.job_result = {"id": "job-1", "harness_version": "sha-1"}
        (self.job / "result.json").write_text(json.dumps(self.job_result), encoding="utf8")
        for task in TASKS:
            self.trial(task)

    def tearDown(self):
        self.temp.cleanup()

    def trial(self, task, *, checksum=True, job_id=True, trajectory=True,
              result=True, name=None):
        d = self.job / (name or f"{task}__t{len(list(self.job.iterdir()))}")
        (d / "agent").mkdir(parents=True, exist_ok=True)
        if result:
            res = {"task_name": f"tasks/examples/{task}",
                   "task_checksum": CHECKSUMS[task] if checksum else "sha-other"}
            (d / "result.json").write_text(json.dumps(res), encoding="utf8")
        if job_id:
            (d / "config.json").write_text(json.dumps({"job_id": "job-1"}), encoding="utf8")
        if trajectory:
            (d / "agent" / "trajectory.json").write_text('{"calls": 1}', encoding="utf8")
        return d

    def read(self):
        return check_job(self.job, TASKS, checksums=CHECKSUMS, harness_sha="sha-1")

    def test_healthy_tree(self):
        errors, warnings = self.read()
        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])

    def test_missing_task(self):
        """A task from the 100 with no trial must show up as a warning."""
        import shutil
        shutil.rmtree(next(p for p in self.job.iterdir()
                           if p.is_dir() and "s0004" in p.name))
        errors, warnings = self.read()
        self.assertEqual(errors, [])
        self.assertIn("d4.tong-tien-hoa-don.s0004: no trial, scores zero", warnings)

    def test_duplicate_trial(self):
        self.trial(TASKS[0], name=f"{TASKS[0]}__second")
        errors, warnings = self.read()
        self.assertTrue(any(f"{TASKS[0]}: 2 trials" in e for e in errors))

    def test_foreign_job_id(self):
        self.trial(TASKS[1], job_id=False)
        _, warnings = self.read()
        self.assertTrue(any("job_id differs" in w for w in warnings))

    def test_wrong_checksum(self):
        self.trial(TASKS[2], checksum=False)
        _, warnings = self.read()
        self.assertTrue(any("task_checksum differs" in w for w in warnings))

    def test_broken_result(self):
        self.trial(TASKS[3], result=False)
        _, warnings = self.read()
        self.assertTrue(any("missing or broken result.json" in w for w in warnings))

    def test_missing_trajectory(self):
        d = next(p for p in self.job.iterdir() if p.is_dir() and "s0001" in p.name)
        (d / "agent" / "trajectory.json").unlink()
        _, warnings = self.read()
        self.assertTrue(any("trajectory" in w for w in warnings))

    def test_empty_trajectory(self):
        d = next(p for p in self.job.iterdir() if p.is_dir() and "s0001" in p.name)
        (d / "agent" / "trajectory.json").write_text("   ", encoding="utf8")
        _, warnings = self.read()
        self.assertTrue(any("trajectory" in w for w in warnings))

    def test_wrong_harness_sha(self):
        (self.job / "result.json").write_text(
            json.dumps(self.job_result | {"harness_version": "unknown"}), encoding="utf8")
        errors, _ = self.read()
        self.assertTrue(any("harness_version" in e for e in errors))

    def test_missing_job_result(self):
        (self.job / "result.json").unlink()
        errors, _ = self.read()
        self.assertTrue(any("job result.json" in e for e in errors))

    def test_not_a_job(self):
        errors, _ = check_job(self.root / "elsewhere", TASKS)
        self.assertTrue(any("config.json" in e for e in errors))

    def test_empty_job(self):
        for p in list(self.job.iterdir()):
            if p.is_dir():
                import shutil
                shutil.rmtree(p)
        errors, _ = self.read()
        self.assertTrue(any("no trials" in e for e in errors))

    def test_secret_found(self):
        d = self.trial(TASKS[0], name=f"{TASKS[0]}__secret")
        (d / "agent" / "trajectory.json").write_text(
            '{"note": "VNPTAI_API_KEY=real-secret-here"}', encoding="utf8")
        hit = find_secret(self.job, ["VNPTAI_API_KEY="])
        self.assertIsNotNone(hit)
        self.assertIn("s0001__secret", hit)

    def test_secret_clean(self):
        self.assertIsNone(find_secret(self.job, ["VNPTAI_API_KEY="]))

    def test_zip_size(self):
        big = self.root / "batch_b1.zip"
        big.write_bytes(b"0" * (200 * 10**6 + 1))
        self.assertTrue(check_zip_size(big).startswith("batch_b1.zip"))
        ok = self.root / "ok.zip"
        ok.write_bytes(b"0")
        self.assertIsNone(check_zip_size(ok))


if __name__ == "__main__":
    unittest.main()
