"""Synthetic D3 container fixtures, no access to release inputs."""
import gzip
import io
import tarfile
import tempfile
import unittest
from pathlib import Path

from team_agent import data
from team_agent.contracts import Request, check
from .test_handler import TaskContainerContext


class PublicFiles(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.app = root / "app"
        for folder in ("logs", "backup", "chia_se"):
            (self.app / folder).mkdir(parents=True)
        self.ctx = TaskContainerContext(root)

    async def run_linux(self, path, operation, **options):
        req = Request(version="2.1", call_id="fixture", timeout_ms=10000, args={
            "tool": "data.run", "engine": "linux", "task": operation,
            "inputs": ["/app/" + path], "params": {"operation": operation, **options}})
        return check(req, await data.handle(req, self.ctx))

    async def test_gzip_text(self):
        name = "logs/events.log.1.gz"
        path = self.app / name
        path.write_bytes(gzip.compress("event\nLỗi: abc\n".encode()))
        result = await self.run_linux(name, "cat")
        self.assertEqual(result.data["result"]["text"], "event\nLỗi: abc\n")
        result = await self.run_linux(name, "grep", text="Lỗi")
        self.assertEqual(result.data["result"]["matches"], [{"line": 2, "text": "Lỗi: abc"}])
        for payload in [b"bad", gzip.compress(b"x\0y"), gzip.compress(b"x" * (21 << 20))]:
            path.write_bytes(payload)
            self.assertEqual((await self.run_linux(name, "cat")).error.code, "INVALID_INPUT")

    async def test_recursive(self):
        folder = self.app / "chia_se/sub"
        folder.mkdir()
        for name in (".env.team", "a.key", "visible.txt"):
            (folder / name).touch()
        result = await self.run_linux("chia_se/", "list", recursive=True)
        self.assertEqual(result.data["result"]["entries"], [
            {"name": "sub", "directory": True}, {"name": "sub/visible.txt", "directory": False}])

    async def test_tar_listing(self):
        name = "backup/set.tar.gz"
        path = self.app / name
        with tarfile.open(path, "w:gz") as archive:
            for entry in ("folder/doc.txt", "../outside", "/outside", ".ssh/key", "a/.session"):
                info = tarfile.TarInfo(entry)
                info.size = 1
                archive.addfile(info, io.BytesIO(b"x"))
            link = tarfile.TarInfo("alias")
            link.type = tarfile.SYMTYPE
            link.linkname = "folder/doc.txt"
            archive.addfile(link)
        result = await self.run_linux(name, "tar_list")
        self.assertEqual(result.data["result"]["entries"], [
            {"name": "folder/doc.txt", "size": 1, "directory": False}])
        self.assertEqual(list(path.parent.iterdir()), [path])
        self.assertFalse((await self.run_linux(name, "cat")).success)
