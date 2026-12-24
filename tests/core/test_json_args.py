import json
import unittest

from team_agent.agent import _tool_arguments


class JsonArgs(unittest.TestCase):
    def content(self, value, suffix="json", tool="data.write"):
        raw = json.dumps({"path": "/app/output/a." + suffix, "content": value})
        return _tool_arguments(tool, raw)["content"]

    def test_decodes_structured_content_once(self):
        for value in [{"amount": 37}, [{"x": "[1]"}]]:
            self.assertEqual(self.content(json.dumps(value)), value)
            self.assertEqual(self.content(value), value)

    def test_preserves_other_content(self):
        for value in ["37", "null", "false", '"[1]"', "hello", 12, None]:
            self.assertEqual(self.content(value), value)
        for suffix in ["txt", "csv"]:
            self.assertEqual(self.content("[1]", suffix), "[1]")
        self.assertEqual(self.content("[1]", tool="ui.act"), "[1]")

    def test_unsafe_content(self):
        for value in ['[{"a":1,"a":2}]', "[NaN]", "[Infinity]", "[-Infinity]", "[1e999]"]:
            with self.assertRaises(ValueError):
                self.content(value)
