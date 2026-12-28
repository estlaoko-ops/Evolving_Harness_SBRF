"""One clean macOS process per dynamic test. Only JSON crosses the boundary."""
import ctypes
import json
import os
from pathlib import Path
import selectors
import subprocess
import sys
import time


SOURCE_LIMIT = 16384
JSON_LIMIT = 65536
MEMORY_LIMIT = 192 * 1024 * 1024
TIMEOUT = 3

# The dynamic loader needs its own OS rules. No network, user-file, fork,
# file-write or process-control grants. Only this Python binary can start.
PROFILE = """
(version 1)
(deny default)
(import "dyld-support.sb")
(allow syscall*)
(allow mach-bootstrap)
(allow sysctl-read (sysctl-name-prefix "hw.") (sysctl-name "kern.osrelease"))
(allow process-exec (literal (param "PYTHON")))
(allow file-read-metadata (path-ancestors (param "PYTHON")) (path-ancestors (param "LIB")))
(allow file-read* file-map-executable
    (literal (param "PYTHON")) (subpath (param "LIB"))
    (subpath "/usr/lib") (subpath "/System/Library"))
(allow file-read* (literal "/dev/urandom") (literal "/dev/random") (literal "/dev/null"))
"""

# Passing a fixed bootstrap with -c keeps both the source tree and test data
# out of the sandbox's read grants and the process command line.
WORKER = r"""
import ast, builtins, json, resource, sys, time

for key, limit in [(resource.RLIMIT_CPU, 1), (resource.RLIMIT_NOFILE, 16),
                   (resource.RLIMIT_FSIZE, 0), (resource.RLIMIT_CORE, 0)]:
    resource.setrlimit(key, (limit, limit))

allowed = '''
abs all any bin bool chr dict divmod enumerate filter float format frozenset
hex int isinstance len list map max min oct ord pow range reversed round set
slice sorted str sum tuple zip Exception ValueError KeyError TypeError IndexError
ZeroDivisionError
'''.split()
namespace = {"__builtins__": {k: getattr(builtins, k) for k in allowed}}
try:
    source, name, args, kwargs, limit = json.load(sys.stdin)
    tree = ast.parse(source)
    if not all(isinstance(node, ast.FunctionDef) for node in tree.body):
        raise ValueError
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom, ast.ClassDef)):
            raise ValueError
        if isinstance(node, ast.Attribute) and (
            node.attr.startswith("_") or node.attr in ("format", "format_map")
        ):
            raise ValueError
        if isinstance(node, ast.FunctionDef) and node.decorator_list:
            raise ValueError
    exec(compile(tree, "<candidate>", "exec"), namespace)
    start = time.perf_counter_ns()
    cpu = time.process_time_ns()
    value = namespace[name](*args, **kwargs)
    cpu_ms = (time.process_time_ns() - cpu) / 1000000
    wall_ms = (time.perf_counter_ns() - start) / 1000000
    output = json.dumps(value, allow_nan=False, ensure_ascii=False).encode()
    if len(output) > limit:
        raise ValueError
    sys.stdout.buffer.write(json.dumps([cpu_ms, wall_ms]).encode() + b"\n" + output)
except BaseException as error:
    sys.stdout.write("error:" + type(error).__name__)
"""


def _command():
    if sys.platform != "darwin" or not os.access("/usr/bin/sandbox-exec", os.X_OK):
        raise RuntimeError("Для динамического теста требуется macOS sandbox-exec")
    python = Path(sys.executable).resolve()
    lib = Path(sys.base_prefix).resolve() / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}"
    return ["/usr/bin/sandbox-exec", "-D", f"PYTHON={python}", "-D", f"LIB={lib}",
            "-p", PROFILE, str(python), "-I", "-S", "-B", "-c", WORKER]


def _check_memory(process, proc, task_info):
    # macOS can briefly return no task information across exec or exit.
    # Do not feed another input chunk until the task can be inspected.
    for _ in range(4):
        if process.poll() is not None:
            return
        size = proc.proc_pidinfo(process.pid, 4, 0, task_info, ctypes.sizeof(task_info))
        if size == ctypes.sizeof(task_info):
            if task_info[1] > MEMORY_LIMIT:
                raise ValueError("Превышен лимит памяти теста")
            return
        time.sleep(0.001)
    if process.poll() is None:
        raise RuntimeError("Не удалось проверить память изолированного процесса")


def _exchange(process, payload):
    # macOS arm64 rejects small RLIMIT_AS values. Monitor the child's resident
    # bytes independently via proc_taskinfo (sys/proc_info.h, PROC_PIDTASKINFO).
    proc = ctypes.CDLL("/usr/lib/libproc.dylib")
    task_info = (ctypes.c_uint64 * 12)()
    deadline = time.monotonic() + TIMEOUT
    output = bytearray()
    with selectors.DefaultSelector() as selector:
        os.set_blocking(process.stdin.fileno(), False)
        selector.register(process.stdin, selectors.EVENT_WRITE)
        selector.register(process.stdout, selectors.EVENT_READ)
        while selector.get_map():
            if time.monotonic() > deadline:
                raise ValueError("Превышено время теста")
            _check_memory(process, proc, task_info)
            for key, event in selector.select(0.005):
                if event == selectors.EVENT_WRITE:
                    try:
                        payload = payload[os.write(key.fd, payload):]
                    except BrokenPipeError:
                        payload = b""
                    if not payload:
                        selector.unregister(key.fileobj)
                        key.fileobj.close()
                else:
                    chunk = os.read(key.fd, 8192)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    output.extend(chunk)
                    if len(output) > JSON_LIMIT + 128:
                        raise ValueError("Превышен размер результата теста")
    try:
        code = process.wait(timeout=max(0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired as error:
        raise ValueError("Превышено время теста") from error
    if code < 0:
        raise ValueError("Тест остановлен системой")
    if code:
        raise RuntimeError("Не удалось запустить изолированный тест")
    return output


def run(source: str, function: str, args: list, kwargs: dict) -> dict:
    """Run one pure function on JSON arguments and return its value and timings."""
    if not isinstance(source, str) or len(source.encode()) > SOURCE_LIMIT:
        raise ValueError("Размер исходного кода должен быть до 16 КиБ")
    if not isinstance(function, str) or not function.isidentifier() or function.startswith("__"):
        raise ValueError("Некорректное имя функции")
    if not isinstance(args, list) or not isinstance(kwargs, dict):
        raise ValueError("Ожидаются args и kwargs")
    try:
        payload = json.dumps([source, function, args, kwargs, JSON_LIMIT],
                             ensure_ascii=False, allow_nan=False).encode()
    except (TypeError, RecursionError) as error:
        raise ValueError("Аргументы должны быть JSON") from error
    if len(payload) > SOURCE_LIMIT + JSON_LIMIT or len(
        json.dumps([args, kwargs], ensure_ascii=False).encode()
    ) > JSON_LIMIT:
        raise ValueError("Превышен размер входных данных")
    with subprocess.Popen(_command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, env={}, cwd="/", start_new_session=True) as process:
        try:
            output = _exchange(process, payload)
        finally:
            if process.poll() is None:
                process.kill()
    if output.startswith(b"error:"):
        raise ValueError("Ошибка тестируемой функции: " + output[6:].decode())
    timing, _, value = output.partition(b"\n")
    cpu_ms, wall_ms = json.loads(timing)
    return {"value": json.loads(value), "cpu_ms": cpu_ms, "wall_ms": wall_ms}
