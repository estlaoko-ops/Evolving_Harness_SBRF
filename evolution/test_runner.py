"""Use the bundled Python on the target Mac outside a nested sandbox."""
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from . import runner


class RunnerTests(unittest.TestCase):
    def test_requires_macos(self):
        with patch.object(sys, "platform", "unsupported"), patch.object(subprocess, "Popen") as start:
            with self.assertRaises(RuntimeError):
                runner.run("def f(): return 1", "f", [], {})
            start.assert_not_called()

    def test_parameter_validation(self):
        for source, name in (("x" * 17000, "f"), ("def f(): pass", "f()")):
            with self.assertRaises(ValueError):
                runner.run(source, name, [], {})

    @unittest.skipUnless(sys.platform == "darwin", "requires macOS")
    def test_sandbox_os_rules(self):
        # Test the kernel policy itself with a trusted probe, independently
        # of the untrusted function's AST and restricted Python namespace.
        probe = """
import errno, json, os, socket, subprocess, sys
source, target, port = json.load(sys.stdin)
def fork_probe():
    if not os.fork():
        os._exit(0)
    os.wait()
def write_probe():
    with open(target, "x"):
        pass
checks = [
    lambda: open(source, "rb").read(1),
    write_probe,
    lambda: socket.create_connection(("127.0.0.1", port), timeout=1),
    fork_probe,
    lambda: subprocess.run(["/usr/bin/true"], check=True),
]
for check in checks:
    try:
        check()
    except OSError as error:
        if error.errno in (errno.EACCES, errno.EPERM):
            continue
        raise
    raise AssertionError(check)
"""
        with socket.socket() as listener, tempfile.TemporaryDirectory() as directory:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            test_file = str(Path(__file__).resolve())
            command = runner._command()[:-1] + [probe]
            target = str(Path(directory) / "sandbox-test")
            subprocess.run(command, env={}, cwd="/", check=True, timeout=4, text=True,
                           input=json.dumps([test_file, target, listener.getsockname()[1]]))

    @unittest.skipUnless(sys.platform == "darwin", "requires macOS")
    def test_arguments_and_timings(self):
        source = "def f(data, scale=1): return [sum(range(x))*scale for x in data]"
        result = runner.run(source, "f", [[2, 5]], {"scale": 3})
        self.assertEqual(result["value"], [3, 30])
        self.assertGreaterEqual(result["cpu_ms"], 0)
        self.assertGreaterEqual(result["wall_ms"], 0)
        text = "Я" * 30000
        self.assertEqual(runner.run("def f(x): return x", "f", [text], {})["value"], text)

    @unittest.skipUnless(sys.platform == "darwin", "requires macOS")
    def test_reject_unsafe_and_unbounded(self):
        for body in ("import os", "return open('x')", "return f.__globals__",
                     "return 'x' * 66000", "return float('nan')", "while True: pass"):
            with self.subTest(body=body), self.assertRaises(ValueError):
                runner.run("def f():\n    " + body, "f", [], {})
        with patch.object(runner, "MEMORY_LIMIT", 1024):
            with self.assertRaisesRegex(ValueError, "памяти"):
                runner.run("def f(): return 1", "f", [], {})
        with patch.object(runner, "TIMEOUT", 0.0001):
            with self.assertRaisesRegex(ValueError, "время"):
                runner.run("def f(): return 1", "f", [], {})


if __name__ == "__main__":
    unittest.main()
