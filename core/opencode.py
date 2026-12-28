"""Run a clean, per-session OpenCode process, never inside an untrusted repository."""
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import tempfile

from core.model import sandbox

ROOT = Path(__file__).resolve().parents[1]


def prepare(session, role, port, token, approved_skill=None):
    url = f"http://127.0.0.1:{port}"
    settings = session / ".config/opencode"
    settings.mkdir(parents=True)
    (settings / "agents").mkdir()
    shutil.copyfile(ROOT / "agents" / f"{role}.md", settings / "agents" / f"{role}.md")
    shutil.copytree(ROOT / "skills", settings / "skills")
    if approved_skill:
        source = Path(approved_skill).expanduser().resolve(strict=True)
        if not source.is_file() or source.name != "SKILL.md" or source.stat().st_size > 512000:
            raise ValueError("Укажите проверенный SKILL.md до 500 КБ")
        content = source.read_text()
        match = re.match(r"---\nname: *([a-z0-9]+(?:-[a-z0-9]+)*) *\n", content)
        if not match:
            raise ValueError("Начните SKILL.md со строки --- и поля name")
        folder = settings / "skills" / match[1]
        folder.mkdir()
        (folder / "SKILL.md").write_text(content)
    config = {
        "autoupdate": False, "share": "disabled", "enabled_providers": ["internal"],
        "default_agent": role, "model": "internal/assistant", "small_model": "internal/assistant",
        "provider": {"internal": {
            "npm": "@ai-sdk/openai-compatible", "name": "Internal",
            "options": {"baseURL": url + "/v1", "apiKey": token},
            "models": {"assistant": {"name": "Assistant", "limit": {"context": 64000, "output": 4096}}},
        }},
        "mcp": {"work": {
            "type": "remote", "url": url + "/mcp", "oauth": False,
            "headers": {"Authorization": "Bearer " + token}, "timeout": 1800000,
        }},
        "permission": {"*": "deny", "skill": "allow", "work_*": "allow"},
    }
    (settings / "opencode.json").write_text(json.dumps(config))
    env = {
        "HOME": str(session), "PATH": str(Path(os.environ["HARNESS_BIN"]).parent) + ":/usr/bin:/bin",
        "TMPDIR": str(session) + "/",
        "LANG": "en_US.UTF-8", "TERM": os.environ.get("TERM", "xterm-256color"),
        "OPENCODE_DISABLE_MODELS_FETCH": "1", "OPENCODE_DISABLE_AUTOUPDATE": "1",
        "OPENCODE_DISABLE_PROJECT_CONFIG": "1", "OPENCODE_DISABLE_CLAUDE_CODE": "1",
        "OPENCODE_DISABLE_DEFAULT_PLUGINS": "1", "OPENCODE_DISABLE_LSP_DOWNLOAD": "1",
        "OPENCODE_DISABLE_EXTERNAL_SKILLS": "1",
    }
    command = sandbox(port)
    command[-1] += (
        '(deny file-write*)(allow file-write* (subpath ' + json.dumps(str(session), ensure_ascii=False) + ')'
        '(literal "/dev/null")(literal "/dev/tty"))'
        '(deny file-read* (subpath "/Users") (subpath "/Volumes") (subpath "/private/tmp"))'
        '(allow file-read* (subpath ' + json.dumps(str(session), ensure_ascii=False) + ')'
        '(subpath ' + json.dumps(str(Path(os.environ["HARNESS_BIN"]).parent), ensure_ascii=False) + '))'
    )
    return command + [os.environ["HARNESS_BIN"]], env


def run(home, role, port, token, prompt, approved_skill=None):
    with tempfile.TemporaryDirectory(dir=home, prefix="session-") as directory:
        session = Path(directory).resolve()
        command, env = prepare(session, role, port, token, approved_skill)
        if prompt:
            command.extend(["run", "--agent", role, "--", prompt])
        else:
            command.extend(["--agent", role])
        return subprocess.run(command, cwd=session, env=env).returncode
