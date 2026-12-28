"""Local command entry point. User configuration lives outside the distribution."""
import argparse
from contextlib import nullcontext
from datetime import datetime
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import tempfile
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from core import opencode, server
from core.tools import Tools
from integrations.remote_mcp import RemoteMCP, discover
from integrations.transport import NETWORKS
from scheduler import __main__ as scheduler

HOME = Path(os.environ["HARNESS_HOME"]).resolve()
SETTINGS = HOME / "settings.json"


def audit(event, **details):
    record = dict(time=datetime.now().astimezone().isoformat(), event=event, **details)
    with (HOME / "events.jsonl").open("a") as out:
        out.write(json.dumps(record) + "\n")


def network_guard(event, args):
    if event not in {"socket.connect", "socket.bind"}:
        return
    sock, address = args
    if sock.family not in {socket.AF_INET, socket.AF_INET6}:
        raise PermissionError("Разрешены только IP-соединения")
    ip = ipaddress.ip_address(address[0])
    if ip.is_loopback or (event == "socket.connect" and any(ip in net for net in NETWORKS)):
        return
    raise PermissionError("Сетевое назначение запрещено")


def settings():
    if not SETTINGS.exists():
        with tempfile.NamedTemporaryFile(mode="w", dir=HOME) as out:
            out.write((ROOT / "config/settings.example.json").read_text())
            out.flush()
            try:
                os.link(out.name, SETTINGS)
            except FileExistsError:
                pass
    config = json.loads(SETTINGS.read_text())
    for key in list(os.environ):
        if key.startswith(("JIRA_", "CONFLUENCE_", "EWS_")) or key in {
            "HARNESS_BASE_URL", "HARNESS_TOKEN", "HARNESS_MODEL", "HARNESS_CA_FILE"
        }:
            del os.environ[key]
    for key, value in config["services"].items():
        if not re.fullmatch(r"(?:JIRA|CONFLUENCE|EWS)_(?:URL|USER|PASSWORD|TOKEN)|HARNESS_(?:TIMEZONE|MORNING|CA_FILE)", key):
            raise ValueError(f"Неизвестный параметр {key}")
        if value:
            os.environ[key] = value
    for limit in ("max_parallel", "session_calls", "session_tokens"):
        if type(config[limit]) is not int or config[limit] < 1:
            raise ValueError(f"Проверьте {limit}")
    if config["cli"] and config["llm_url"]:
        raise ValueError("Выберите одно подключение к LLM")
    return config


def main():
    sys.addaudithook(network_guard)
    args = sys.argv[1:]
    if args and args[0] in ("install", "uninstall", "tick", "brief", "list", "add", "cancel"):
        config = settings()
        if args[0] == "brief":
            from scheduler.brief import generate
            gateway = server.serve(config, None, audit) if config["llm_url"] or config["cli"] else nullcontext()
            mappings = config.get("brief_mcp", {})
            selected = {v["server"] for v in mappings.values()}
            connections = {k: v for k, v in config.get("remote_mcp", {}).items() if k in selected}
            with gateway, RemoteMCP(connections) as remote:
                print(generate(remote, mappings))
        else:
            scheduler.main(args)
        return 0
    parser = argparse.ArgumentParser(description="Evolving Harness · macOS ARM64",
        epilog="Расписание: install, uninstall, add --help, list, cancel ID, brief.")
    parser.add_argument("command", nargs="?", choices=["chat", "check", "setup", "mcp-list"], default="chat")
    parser.add_argument("server", nargs="?", help="Имя подключения для mcp-list")
    parser.add_argument("--role", choices=["analyst", "skill-developer"], default="analyst")
    parser.add_argument("--repo", help="Каталог исходников для чтения")
    parser.add_argument("--skill", help="Путь к проверенному SKILL.md на этот сеанс")
    parser.add_argument("--prompt", help="Разовый запрос вместо диалога")
    options = parser.parse_args()
    if options.command == "mcp-list" and not options.server:
        parser.error("Укажите имя сервера, например ./start.sh mcp-list outlook")
    if options.server and options.command != "mcp-list":
        parser.error("Имя сервера используется только с mcp-list")
    if options.command == "check":
        from tests.smoke import check
        return check(HOME)
    config = settings()
    if options.command == "mcp-list":
        catalog = discover(config.get("remote_mcp", {}), options.server)
        print(json.dumps(catalog, indent=2))
        return 0
    if options.command == "setup" or not (config["llm_url"] or config["cli"]):
        print(f"Настройки подключения к модели и сервисам\n{SETTINGS}")
        print("Заполните llm_url и model либо cli, затем запустите ./start.sh")
        print("Без подключения доступны ./start.sh check, ./start.sh list и ./start.sh brief")
        return 0 if options.command == "setup" or not options.prompt else 1
    connections = config.get("remote_mcp", {}) if options.role == "analyst" else {}
    with RemoteMCP(connections) as remote:
        for alias, reason in remote.errors.items():
            print(f"MCP {alias} недоступен. {reason}", file=sys.stderr)
        tools = Tools(HOME, options.role, options.repo or config.get("repository"), audit, remote)
        with server.serve(config, tools, audit) as (port, token):
            return opencode.run(HOME, options.role, port, token, options.prompt, options.skill)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except (OSError, ValueError, RuntimeError, KeyError, subprocess.SubprocessError) as error:
        sys.exit(f"Ошибка запуска: {error}")
