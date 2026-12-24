from types import SimpleNamespace
import unittest

from team_agent.core.hybrid import TaskProfile, RunState


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.answer = "/app/output/answer.json"
        self.target = "mail:/inbox#reply"
        self.folder = "/app/output/submission/"
        self.source = "/app/files/doc.pdf"
        self.dest = self.folder + "Tài liệu.pdf"
        self.copy = dict(path=self.dest, source=self.source, content={"operation": "copy"})
        self.profile = TaskProfile.parse("mail.local Trả lời đúng 1 thư. Sao chép vào " +
                                         self.folder + "<tên tệp> và ghi " + self.answer)
        self.state = RunState(self.profile)

    def record(self, tool, args, **data):
        self.state.record(tool, args, SimpleNamespace(success=True, data=data))

    def test_direct_child_only(self):
        self.profile.guard("data.write", self.copy)
        for name in ["", "nested/x.pdf", "../x.pdf", r"..\x", ".session", "<name>"]:
            with self.assertRaises(ValueError):
                self.profile.guard("data.write", dict(self.copy, path=self.folder + name))
        with self.assertRaises(ValueError):
            self.profile.guard("data.write", dict(self.copy, content="forged"))

    def test_mixed_obligations_and_fresh_verification(self):
        self.record("data.write", {"path": self.answer}, verified=True)
        self.record("qa.verify", {"artifact": self.answer}, verdict="PASS")
        self.assertFalse(self.state.complete())
        self.record("ui.observe", {"target": self.target})
        self.record("ui.act", {"target": self.target, "action": "click"}, verified=True)
        self.record("qa.verify", {"artifact": "ui:" + self.target}, verdict="PASS")
        self.assertFalse(self.state.complete())
        self.record("data.write", self.copy, verified=True)
        self.assertFalse(self.state.complete())
        self.record("qa.verify", {"artifact": self.dest}, verdict="PASS")
        self.assertTrue(self.state.complete())
        self.record("data.write", self.copy, verified=True)
        self.assertFalse(self.state.complete())

    def test_read_only_shop_needs_observation(self):
        self.state = RunState(TaskProfile.parse("shop.local tra cứu " + self.answer))
        self.record("data.write", {"path": self.answer}, verified=True)
        self.record("qa.verify", {"artifact": self.answer}, verdict="PASS")
        self.assertFalse(self.state.complete())
        self.record("ui.observe", {"target": "shop:/admin"})
        self.assertTrue(self.state.complete())
