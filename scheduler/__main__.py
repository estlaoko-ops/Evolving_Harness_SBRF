"""Foreground CLI and per-user LaunchAgent for scheduled notifications."""
import argparse
import fcntl
import json
import os
import plistlib
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import store


ROOT = Path(__file__).resolve().parents[1]
LABEL = "local.evolving-harness.schedule"
APPLE_SCRIPT = """on run argv
    display notification (item 1 of argv) with title "Evolving Harness"
end run"""


def notify(text):
    subprocess.run(["/usr/bin/osascript", "-e", APPLE_SCRIPT, "--", text[:240]],
                   timeout=15, check=True)


def deliver_brief(row, now):
    with store.database() as db:
        current = db.execute("SELECT * FROM jobs WHERE id=?", (row["id"],)).fetchone()
        if current != row:
            return
    cached = store.home() / f'brief-{row["id"]}-{row["due"]}.txt'
    if not cached.exists():
        result = subprocess.run([str(ROOT / "start.sh"), "brief"], capture_output=True,
                                timeout=180, check=True, text=True)
        with tempfile.NamedTemporaryFile(mode="w", dir=store.home(), delete=False) as output:
            output.write(result.stdout)
        os.replace(output.name, cached)

    def publish():
        with tempfile.NamedTemporaryFile(dir=store.home(), delete=False) as out:
            out.write(cached.read_bytes())
        os.replace(out.name, store.home() / "brief.txt")
        notify("Утренняя сводка готова. Откройте brief.txt в каталоге данных.")

    store.deliver(row, publish, now)
    cached.unlink(missing_ok=True)


def tick():
    with (store.home() / "tick.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        now = int(time.time())
        with store.database() as db:
            rows = db.execute("SELECT * FROM jobs WHERE due<=? ORDER BY kind DESC, due", (now,)).fetchall()
        failures = 0
        for row in rows:
            try:
                if row["kind"] == "brief":
                    deliver_brief(row, now)
                else:
                    store.deliver(row, lambda: notify(row["text"]), now)
            except (OSError, subprocess.SubprocessError):
                failures += 1
        if failures:
            raise RuntimeError(f"Не доставлено уведомлений: {failures}")


def agent(install):
    label = LABEL
    domain = f"gui/{os.getuid()}"
    path = Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"
    ctl = ["/bin/launchctl"]
    if subprocess.run(ctl + ["print", f"{domain}/{label}"], capture_output=True).returncode == 0:
        subprocess.run(ctl + ["bootout", f"{domain}/{label}"], check=True)
    if not install:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"Label": label, "StartInterval": 60, "RunAtLoad": True,
            "ProgramArguments": [str(ROOT / "start.sh"), "tick"],
            "EnvironmentVariables": {"HARNESS_HOME": str(store.home())}}
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
        plistlib.dump(data, output)
    os.replace(output.name, path)
    subprocess.run(ctl + ["bootstrap", domain, str(path)], check=True)


def main(args=None):
    parser = argparse.ArgumentParser(description="Локальные напоминания")
    commands = parser.add_subparsers(dest="action", required=True)
    for name in ("tick", "brief", "install", "uninstall", "list"):
        commands.add_parser(name)
    commands.add_parser("cancel").add_argument("id", type=int)
    add = commands.add_parser("add")
    add.add_argument("text")
    add.add_argument("--at", required=True, help="YYYY-MM-DDTHH:MM")
    add.add_argument("--timezone")
    add.add_argument("--repeat", choices=store.REPEATS, default="once")
    add.add_argument("--kind", choices=("brief", "reminder"), default="reminder")
    add.add_argument("--id", type=int, help="Заменить существующую запись")
    opts = vars(parser.parse_args(args))
    action = opts.pop("action")
    if action == "tick":
        tick()
    elif action == "brief":
        from .brief import generate
        print(generate())
    elif action in ("install", "uninstall"):
        agent(action == "install")
    else:
        handler = {"add": store.add, "cancel": store.cancel, "list": store.active}[action]
        print(json.dumps(handler(**opts), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
