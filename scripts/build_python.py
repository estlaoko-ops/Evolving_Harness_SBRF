"""Rebuild runtime/python.tar.gz offline with Python 3.13.

Run python3.13 scripts/build_python.py INPUT from the source checkout.
INPUT/cpython.tar.gz is the official python-build-standalone release:
https://github.com/astral-sh/python-build-standalone/releases/download/20261215/cpython-3.13.18%2B20261215-aarch64-apple-darwin-install_only_stripped.tar.gz
INPUT/wheels holds the three PyPI wheels listed below. No pip or wheel
installer is shipped. Skill Seekers is restricted to its local code parser.
"""

import argparse
import gzip
import hashlib
import io
from pathlib import Path
import tarfile
import tempfile
import zipfile


PYTHON_SHA = "d48c41b0e03bb060c3a87e18b00e4b1947671fb0286fa6c9066e1637f40c82c8"
WHEELS = {
    "gepa-0.1.4-py3-none-any.whl": "12b971039599625c156d2231f6d72a29c31a22e9c237689459b5f1a3c353f532",
    "skill_seekers-3.11.0-py3-none-any.whl": "4f080ee2fbbd08d5d637e5e6ffcf302cb6e7044a8a927ea4221200d7a5ec529b",
    "tqdm-4.70.2-py3-none-any.whl": "5420da0446299e28e4ffacbf567e78f76c304202c830ce2d8333284137ec592e",
}
PARSER_FILES = {
    "skill_seekers/__init__.py",
    "skill_seekers/_version.py",
    "skill_seekers/cli/code_analyzer.py",
    "skill_seekers/cli/utils.py",
    "skill_seekers-3.11.0.dist-info/licenses/LICENSE",
}
LIB = "python/lib/python3.13/"
INTERPRETER = "python/bin/python3.13"


def verify(path, expected):
    if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
        raise ValueError(f"Unexpected digest for {path.name}")


def append(archive, name, data):
    if name.startswith("/") or ".." in name.split("/") or name.lower().endswith(".exe"):
        raise ValueError(f"Unexpected archive entry {name}")
    info = tarfile.TarInfo(name)
    info.mode = 0o755 if name == INTERPRETER else 0o644
    info.size = len(data)
    archive.addfile(info, io.BytesIO(data))


def pack(archive, inputs):
    source = inputs / "cpython.tar.gz"
    verify(source, PYTHON_SHA)
    with tarfile.open(source) as python:
        for item in python:
            if not item.isfile():
                continue
            if item.name != INTERPRETER and not item.name.startswith(LIB):
                continue
            relative = item.name.removeprefix(LIB)
            if relative.startswith(("site-packages/", "ensurepip/", "idlelib/",
                                    "tkinter/", "lib-dynload/_tkinter", "config-")):
                continue
            append(archive, item.name, python.extractfile(item).read())

    for filename, digest in WHEELS.items():
        path = inputs / "wheels" / filename
        verify(path, digest)
        with zipfile.ZipFile(path) as wheel:
            for name in sorted(wheel.namelist()):
                if name.endswith("/"):
                    continue
                if filename.startswith("skill_seekers-") and name not in PARSER_FILES:
                    continue
                append(archive, LIB + "site-packages/" + name, wheel.read(name))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", type=Path)
    destination = Path(__file__).resolve().parents[1] / "runtime" / "python.tar.gz"
    destination.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as temp:
        output = Path(temp) / destination.name
        with gzip.GzipFile(output, "wb", mtime=0) as compressed:
            with tarfile.open(fileobj=compressed, mode="w") as archive:
                pack(archive, parser.parse_args().inputs)
        output.replace(destination)
