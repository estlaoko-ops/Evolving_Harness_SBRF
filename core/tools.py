"""Role-scoped tools. No user-controlled shell commands or plug-ins."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading

from evolution import tools as evolution
from integrations import api

LANGUAGES = dict(zip(
    ".py .js .ts .go .rs .java .kt .rb .cpp .c .cs .php .gd".split(),
    "Python JavaScript TypeScript Go Rust Java Kotlin Ruby C++ C C# PHP GDScript".split(),
))
TEXT = set(LANGUAGES) | {".md", ".txt", ".json", ".yaml", ".yml", ".sql", ".xml",
                         ".bpmn", ".toml", ".jsx", ".tsx", ".sh", ".csv", ".swift", ".scala"}
CHANGES = {"mail_send", "mail_draft", "mail_move", "mail_categorize", "jira_create",
           "jira_update", "confluence_create", "confluence_update", "schedule_add", "schedule_cancel"}


def file_tool(name, description, *keys):
    return {"name": name, "description": description,
            "inputSchema": {"type": "object", "required": list(keys),
                            "properties": {k: {"type": "string"} for k in keys},
                            "additionalProperties": False}}


def safe_path(root, relative):
    path = Path(relative)
    if path.is_absolute() or any(part.startswith(".") for part in path.parts):
        raise ValueError("Ожидается относительный путь без скрытых файлов")
    current = root
    for part in path.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError("Ссылки отключены")
    if not current.resolve().is_relative_to(root):
        raise ValueError("Выход за границы папки")
    return current


def read_text(path):
    if not path.is_file() or path.suffix.lower() not in TEXT or path.stat().st_size > 512000:
        raise ValueError("Нужен текстовый файл до 500 КБ")
    return path.read_text(encoding="utf-8")


def analyze(root, path):
    from skill_seekers.cli.code_analyzer import CodeAnalyzer

    analyzer = CodeAnalyzer("deep")
    if path.is_file():
        source = read_text(path)
        lang = LANGUAGES.get(path.suffix)
        return analyzer.analyze_file(path.name, source, lang) if lang else {"text": source[:20000]}
    if not path.is_dir():
        raise ValueError("Папка не найдена")
    index = []
    for folder, dirs, files in os.walk(path):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in
                         {"node_modules", "vendor", "__pycache__", "build", "dist"})
        for filename in sorted(files):
            item = Path(folder) / filename
            if filename.startswith(".") or item.is_symlink() or item.suffix not in TEXT:
                continue
            entry = {"path": str(item.relative_to(root))}
            if len(index) < 30 and item.suffix in LANGUAGES:
                try:
                    info = analyzer.analyze_file(filename, read_text(item), LANGUAGES[item.suffix])
                    entry["symbols"] = [s.get("name") for key in ("classes", "functions")
                                        for s in info.get(key, []) if isinstance(s, dict)][:25]
                except (ValueError, SyntaxError, OSError):
                    entry["error"] = "Недоступен статический разбор"
            index.append(entry)
            if len(index) == 300:
                return {"files": index, "limit": 300}
    return {"files": index}


def confirm(home, name, arguments):
    if name == "code_optimize":
        arguments = {
            "Действие": "Передать код настроенной модели и испытать его в песочнице",
            "Область": arguments.get("scope", "module"),
            "Файл": arguments["repo_path"], "Функция": arguments["function"],
            "Обучающих примеров": len(arguments["train"]),
            "Отложенных примеров": len(arguments["holdout"]),
            "Лимит вызовов модели": arguments.get("max_calls", 3),
            "Лимит токенов": arguments.get("max_tokens", 80000),
        }
    if name == "skill_optimize":
        arguments = {
            "path": arguments["path"], "train": len(arguments["train"]),
            "holdout": len(arguments["holdout"]), "max_calls": arguments.get("max_calls", 32),
            "max_tokens": arguments.get("max_tokens", 160000),
        }
    preview = json.dumps(arguments, ensure_ascii=False, indent=2)
    if len(preview) > 2000:
        raise ValueError("Операция слишком длинная для проверки. Сохраните локальный черновик.")
    script = '''on run argv
        set details to read POSIX file (item 1 of argv) as «class utf8»
        display dialog details with title "Evolving Harness" buttons {"Отмена", "Подтвердить"} default button 1 cancel button 1
    end run'''
    with tempfile.NamedTemporaryFile(dir=home, mode="w") as data:
        data.write(name + "\n" + preview)
        data.flush()
        result = subprocess.run(["/usr/bin/osascript", "-e", script, "--", data.name],
                                env={"PATH": "/usr/bin:/bin"}, capture_output=True, timeout=180)
        if result.returncode:
            raise RuntimeError("Операция отменена")


class Tools:
    def __init__(self, home, role, repository, log, remote=None):
        self.home = home
        self.workspace = (home / "artifacts").resolve()
        self.workspace.mkdir(exist_ok=True)
        self.repository = Path(repository).expanduser().resolve(strict=True) if repository else None
        if self.repository and (not self.repository.is_dir() or home.is_relative_to(self.repository)
                                or self.repository.is_relative_to(home)):
            raise ValueError("Выберите отдельную рабочую папку без данных харнеса")
        self.log = log
        self.remote = remote if role == "analyst" else None
        self.lock = threading.Lock()
        self.schemas = [
            file_tool("write_artifact", "Новый текстовый файл в папке результатов", "path", "text"),
            file_tool("read_artifact", "Прочитать текстовый результат по относительному пути", "path"),
        ]
        if role == "analyst":
            self.schemas.extend(api.TOOLS)
            if self.remote is not None:
                self.schemas.extend(self.remote.schemas)
        else:
            self.schemas.append(file_tool("creator_reference", "Read a skill-creator reference by path", "path"))
        if self.repository:
            self.schemas.extend([
                file_tool("repo_analyze", "Статический анализ папки ('.') или файла Skill Seekers", "path"),
                file_tool("repo_read", "Прочитать исходник из выбранной папки", "path"),
            ])
        for tool in evolution.TOOLS:
            if tool["name"] == "code_optimize" and not self.repository:
                continue
            if role == "skill-developer" or tool["name"] == "bpmn_generate":
                self.schemas.append(tool)

    def mcp_result(self, name, arguments):
        if self.remote is not None and name in self.remote:
            with self.lock:
                if self.remote.requires_confirmation(name):
                    confirm(self.home, name, arguments)
                self.log("remote_tool", name=name)
                return self.remote.call(name, arguments)
        output = self.call(name, arguments)
        return {"content": [{"type": "text", "text": json.dumps(output, ensure_ascii=False)}]}

    def call(self, name, arguments):
        if name not in {t["name"] for t in self.schemas}:
            raise ValueError("Инструмент недоступен")
        with self.lock:
            self.log("tool", name=name)
            if name in CHANGES or name in {"skill_import", "skill_optimize"}:
                confirm(self.home, name, arguments)
            if name == "code_optimize":
                path = safe_path(self.repository, arguments["repo_path"])
                if path.suffix != ".py":
                    raise ValueError("Для динамического теста выберите Python-файл")
                source = read_text(path)
                confirm(self.home, name, arguments)
                return evolution.call_code(arguments, source, self.workspace)
            if name == "creator_reference":
                root = Path(__file__).resolve().parents[1] / "skills/skill-creator"
                return read_text(safe_path(root, arguments["path"]))
            if name in {"repo_read", "repo_analyze"}:
                path = safe_path(self.repository, arguments["path"])
                if name == "repo_read":
                    return read_text(path)
                return analyze(self.repository, path)
            if name in {"write_artifact", "read_artifact"}:
                path = safe_path(self.workspace, arguments["path"])
                if name == "read_artifact":
                    return read_text(path)
                if path.suffix.lower() not in TEXT - {".sh"}:
                    raise ValueError("Требуется текстовый формат")
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("x", encoding="utf-8") as file:
                    file.write(arguments["text"])
                return {"created": str(path.relative_to(self.workspace))}
            if name in {t["name"] for t in api.TOOLS}:
                return api.call(name, arguments)
            return evolution.call(name, arguments, self.workspace)
