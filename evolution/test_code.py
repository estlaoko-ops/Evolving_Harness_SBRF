"""Offline regression tests using real GEPA, the local gateway and isolated Python."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core import model, server
from . import tools


class CodeOptimization(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.workspace = Path(directory.name)
        self.source = "def fee(n):\n    return n + 2\n"
        self.options = {
            "repo_path": "fees.py", "function": "fee", "max_calls": 1,
            "train": [{"args": [5], "expected": 6}],
            "holdout": [{"args": [], "kwargs": {"n": 123456789}, "expected": 123456790}],
        }

    def optimize(self, candidate):
        sent = []

        def fixture(config, body):
            sent.append(body)
            return {"choices": [{"message": {"content": f"```python\n{candidate}\n```"}}]}

        config = {"model": "offline", "session_calls": 3, "session_tokens": 150000,
                  "max_parallel": 1, "llm_url": ""}
        with patch.dict(os.environ), patch.object(model, "corporate", fixture):
            with server.serve(config, None, lambda *args, **kwargs: None):
                report = tools.call_code(self.options, self.source, self.workspace)
        self.assertEqual(len(sent), 1)
        self.assertNotIn(b"123456789", sent[0])
        self.assertNotIn(b"123456790", sent[0])
        folder = self.workspace / report["path"]
        self.assertEqual(json.loads((folder / "optimization-report.json").read_text())["calls"], 1)
        if not report["all_tests_passed"]:
            self.assertFalse((folder / "SKILL.md").exists())
            self.assertFalse((folder / "implementation.py").exists())
            self.assertRaises(ValueError, tools.call, "skill_export", {"path": report["path"]}, self.workspace)
            return report, None
        return report, (folder / "implementation.py").read_text()

    def test_extract_from_larger_module(self):
        self.options["scope"] = "function"
        self.source = "import os\nraise Exception('module ran')\n" + self.source
        report, selected = self.optimize("def fee(n):\n    return n + 1")
        self.assertTrue(report["accepted"])
        self.assertNotIn("import os", selected)

    def test_correctness_and_export(self):
        report, selected = self.optimize("def fee(n):\n    return n + 1")
        self.assertEqual(report["reason"], "correctness_improved")
        self.assertIn("return n + 1", selected)
        exported = tools.call("skill_export", {"path": report["path"]}, self.workspace)
        self.assertTrue((self.workspace / exported["path"]).is_file())

    def test_reject_training_only_solution(self):
        report, selected = self.optimize("def fee(n):\n    return 6")
        self.assertEqual(report["reason"], "contract_failed")
        self.assertIsNone(selected)

    def test_reject_signature_change(self):
        report, selected = self.optimize("def fee(amount):\n    return amount + 1")
        self.assertFalse(report["accepted"])
        self.assertIsNone(selected)

    def test_equal_solution_keeps_original(self):
        self.source = "def fee(n):\n    return n + 1"
        report, selected = self.optimize(self.source)
        self.assertFalse(report["accepted"])
        self.assertEqual(selected, self.source)

    def test_faster_equivalent_solution(self):
        self.source = "def fee(n):\n    return n + 1 + sum(range(150000)) - 11249925000\n"
        report, _ = self.optimize("def fee(n):\n    return n + 1")
        self.assertEqual(report["reason"], "cpu_improved")

    def test_duplicate_examples(self):
        self.options["holdout"] = self.options["train"]
        with self.assertRaisesRegex(ValueError, "различаться"):
            tools.call_code(self.options, self.source, self.workspace)

    def test_equivalent_input_bindings(self):
        for parameters, args, kwargs in [
            ("n", [], {"n": 5}),
            ("n, rate=1", [5, 1], {}),
            ("n, /, *args, rate=1, **extras", [5], {"rate": 1}),
        ]:
            with self.subTest(parameters=parameters):
                source = f"def fee({parameters}):\n    return n + 1"
                self.options["holdout"] = [{"args": args, "kwargs": kwargs, "expected": 6}]
                with self.assertRaisesRegex(ValueError, "различаться"):
                    tools.call_code(self.options, source, self.workspace)


if __name__ == "__main__":
    unittest.main()
