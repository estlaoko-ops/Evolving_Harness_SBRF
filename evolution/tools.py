"""MCP tool definitions and workspace-confined artifact generation."""
import json
from pathlib import Path
import re
import tempfile
from zipfile import ZipFile, ZIP_DEFLATED

from . import bpmn


def text(limit):
    return {"type": "string", "minLength": 1, "maxLength": limit}


def array(item, limit):
    return {"type": "array", "items": item, "minItems": 1, "maxItems": limit}


def obj(properties, required):
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


def integer(low, high):
    return {"type": "integer", "minimum": low, "maximum": high}


def tool(name, description, properties, required):
    return {"name": name, "description": description, "inputSchema": obj(properties, required)}


CHECKS = array(text(500), 32)
CASES = array(obj({
    "args": {"type": "array", "items": {}, "maxItems": 64},
    "kwargs": {"type": "object"},
    "expected": {},
}, ["args", "expected"]), 8)
EXAMPLES = array(obj({"prompt": text(4000), "contains": CHECKS, "excludes": CHECKS,
                      "equals": text(4000)}, ["prompt"]), 20)
TOOLS = [
    tool("code_optimize", "Optimize a pure Python function in a repository module with isolated dynamic JSON tests.", {
        "repo_path": text(250), "function": text(128), "train": CASES, "holdout": CASES,
        "scope": {**text(8), "enum": ["module", "function"]},
        "max_calls": integer(1, 8), "max_tokens": integer(4096, 500000),
    }, ["repo_path", "function", "train", "holdout"]),
    tool("bpmn_generate", "Create a BPMN process and local SVG preview, using zero-based node indices.", {
        "title": text(200),
        "nodes": array(obj({"type": text(20), "name": text(64)}, ["type", "name"]), 60),
        "flows": array(obj({"source": integer(0, 59), "target": integer(0, 59), "label": text(20)},
                           ["source", "target"]), 120),
    }, ["title", "nodes", "flows"]),
    tool("skill_optimize", "Optimize a SKILL.md body via GEPA with separate train and holdout checks.", {
        "path": text(250), "train": EXAMPLES, "holdout": EXAMPLES,
        "max_calls": integer(8, 200), "max_tokens": integer(4096, 500000),
    }, ["path", "train", "holdout"]),
    tool("skill_export", "Package a skill folder from the output workspace into a versioned .skill ZIP.",
         {"path": text(250)}, ["path"]),
    tool("skill_import", "Stage a .skill ZIP in the output workspace for manual review without activating it.",
         {"path": text(250)}, ["path"]),
]


def validate(value, schema):
    if not schema:
        return
    if "enum" in schema and value not in schema["enum"]:
        raise ValueError("Недопустимый вариант параметра")
    kind = schema["type"]
    if kind == "object" and isinstance(value, dict):
        if "properties" not in schema:
            return
        if set(schema["required"]) <= value.keys() <= schema["properties"].keys():
            for key, part in value.items():
                validate(part, schema["properties"][key])
            return
    if kind == "array" and isinstance(value, list) and schema.get("minItems", 0) <= len(value) <= schema["maxItems"]:
        for item in value:
            validate(item, schema["items"])
        return
    if kind == "integer" and type(value) is int and schema["minimum"] <= value <= schema["maximum"]:
        return
    if kind == "string" and isinstance(value, str) and value.strip() and len(value) <= schema["maxLength"]:
        if not re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", value):
            return
    raise ValueError(f"Недопустимый параметр типа {kind}")


def relative_path(name):
    path = Path(name)
    if path.is_absolute() or not path.parts or "\\" in name or ":" in name:
        raise ValueError("Укажите относительный путь в каталоге результатов")
    if any(part.startswith(".") for part in path.parts):
        raise ValueError("Скрытые файлы и выход из каталога запрещены")
    return path


def safe_path(root, name):
    for part in relative_path(name).parts:
        root = root / part
        if root.is_symlink():
            raise ValueError("Ссылки запрещены")
    return root


def read_files(path):
    files = {}

    def add(name, size, read):
        name = relative_path(name).as_posix()
        if Path(name).suffix.lower() not in {".md", ".py", ".json", ".txt", ".yaml", ".yml", ".csv", ".js"}:
            raise ValueError("Пакет должен содержать только исходные тексты и документацию")
        if size > 1_000_000 or len(files) >= 64 or name in files:
            raise ValueError("Слишком большой пакет или повтор имени")
        content = read().decode("utf-8")
        if "\0" in content:
            raise ValueError("Недопустимый файл")
        files[name] = content

    if path.is_dir():
        for item in path.rglob("*"):
            if item.is_symlink():
                raise ValueError("Ссылки в пакете запрещены")
            if item.is_file():
                add(item.relative_to(path).as_posix(), item.stat().st_size, item.read_bytes)
    elif path.suffix in {".skill", ".zip"} and path.is_file() and path.stat().st_size < 10_000_000:
        with ZipFile(path) as archive:
            for info in archive.infolist():
                if not info.is_dir():
                    add(info.filename, info.file_size, lambda: archive.read(info))
    if "SKILL.md" not in files:
        raise ValueError("Ожидается SKILL.md в корне")
    return files


def call(name, arguments, workspace: Path):
    if name == "code_optimize":
        raise ValueError("Для динамических тестов укажите репозиторий и подтвердите запуск")
    definition = next((tool for tool in TOOLS if tool["name"] == name), None)
    if not definition:
        raise ValueError("Неизвестный инструмент")
    validate(arguments, definition["inputSchema"])
    root = Path(workspace).resolve(strict=True)
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        staging = Path(tmp)
        report = {}
        if name == "bpmn_generate":
            bpmn.generate(**arguments, folder=staging)
            target = staging
        else:
            source = safe_path(root, arguments["path"])
            if source.is_dir() == (name == "skill_import"):
                raise ValueError("Для импорта укажите архив, для экспорта или оптимизации — каталог")
            files = read_files(source)
            header, sep, body = files["SKILL.md"].partition("\n---\n")
            match = re.search(r"^name: *([a-z0-9]+(?:-[a-z0-9]+)*) *$", header, re.M)
            if not (header.startswith("---\n") and match and sep and body.strip()
                    and re.search(r"^description: *\S", header, re.M)):
                raise ValueError("Проверьте поля name и description в начале SKILL.md")
            skill = match[1]
            if name == "skill_export":
                target = staging / (skill + ".skill")
                with ZipFile(target, "x", ZIP_DEFLATED) as archive:
                    for key, content in files.items():
                        archive.writestr(key, content)
            else:
                if name == "skill_optimize":
                    from .optimize import optimize
                    selected, report = optimize(body, arguments["train"], arguments["holdout"],
                                                arguments.get("max_calls", 32), arguments.get("max_tokens", 160000))
                    files["SKILL.md"] = header + sep + selected
                    files["optimization-report.json"] = json.dumps(report, indent=2)
                target = staging / skill
                for key, content in files.items():
                    path = safe_path(target, key)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with path.open("x", encoding="utf-8") as out:
                        out.write(content)
        # Publish only a fully built result. A new directory preserves all earlier versions.
        relative = target.relative_to(staging)
        published = Path(tempfile.mkdtemp(prefix=name+"-", dir=root))
        staging.replace(published)
        result = published / relative
        return {"path": str(result.relative_to(root)),
                "files": sorted(str(item.relative_to(published)) for item in published.rglob("*") if item.is_file()),
                **report}


def call_code(arguments, source, workspace: Path):
    from .code import extract_function, optimize_code

    schema = next(tool["inputSchema"] for tool in TOOLS if tool["name"] == "code_optimize")
    validate(arguments, schema)
    if relative_path(arguments["repo_path"]).suffix != ".py":
        raise ValueError("Требуется исходник .py")
    if arguments.get("scope") == "function":
        source = extract_function(source, arguments["function"])
    cases = json.dumps(arguments, ensure_ascii=False, allow_nan=False)
    if len(cases.encode()) > 500000:
        raise ValueError("Общий размер тестовых данных превышает 500 КБ")
    selected, report = optimize_code(
        source, arguments["function"], arguments["train"], arguments["holdout"],
        arguments.get("max_calls", 3), arguments.get("max_tokens", 80000),
    )
    root = Path(workspace).resolve(strict=True)
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        staging = Path(tmp)
        name = "python-" + report["selected_sha256"][:12]
        function = arguments["function"]
        if report["all_tests_passed"]:
            (staging / "SKILL.md").write_text(
                f"---\nname: {name}\ndescription: Локальная функция Python {function} с проверками JSON\n---\n\n"
                f"Функция {function} находится в implementation.py. Перед использованием проверьте "
                "контракт по cases.json и результаты в optimization-report.json. "
                "Выполняйте только в изоляции на разрешённых данных.\n"
            )
            (staging / "implementation.py").write_text(selected)
        (staging / "cases.json").write_text(cases)
        (staging / "optimization-report.json").write_text(json.dumps(report, indent=2))
        target = Path(tempfile.mkdtemp(prefix="code_optimize-", dir=root))
        staging.replace(target)
    return {"path": target.name, "files": sorted(path.name for path in target.iterdir()), **report}
