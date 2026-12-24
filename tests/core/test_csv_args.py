import json
import unittest

from team_agent.agent import _tool_arguments


class CsvArgs(unittest.TestCase):
    def parse(self, value, tool="data.write", suffix="CSV"):
        raw = json.dumps({"path": "/app/output/report." + suffix, "content": value})
        return _tool_arguments(tool, raw)["content"]

    def test_structured_once(self):
        table = {"header": ["item", "amount"], "rows": [["[1]", 25]]}
        self.assertEqual(self.parse(json.dumps(table)), table)
        self.assertEqual(self.parse(table), table)
        self.assertEqual(self.parse('{"operation":"copy"}'), '{"operation":"copy"}')

    def test_literal_csv(self):
        data = 'sku,note\r\n001,"a,b"\r\n002,"a\nb"\r\n'
        self.assertEqual(self.parse(data), {
            "header": ["sku", "note"], "rows": [["001", "a,b"], ["002", "a\nb"]]})
        self.assertEqual(self.parse(data, suffix="txt"), data)
        self.assertEqual(self.parse(data, tool="ui.act"), data)

    def test_invalid_or_ambiguous(self):
        for value in ["[1]", "a,b", "true", 1, None]:
            self.assertEqual(self.parse(value), value)
        for value in ['{"header":[],"rows":[],"rows":[]}', 'a,b\n"unclosed,b',
                      '{"header":["a"],"rows":[[NaN]]}', 'a,b\n1,2,3']:
            with self.assertRaises(ValueError):
                self.parse(value)
