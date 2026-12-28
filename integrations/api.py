"""MCP tool schemas and dispatch. Confirmation is handled by the MCP host."""
import re
from urllib.parse import urlencode

from scheduler import store
from . import exchange
from .transport import request


def jira_key(key):
    if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]*-[0-9]+", key):
        raise ValueError("Неверный ключ задачи Jira")
    return "/rest/api/2/issue/" + key


def jira_search(jql, limit=20):
    return request("JIRA", "/rest/api/2/search", "POST", {
        "jql": jql, "maxResults": limit,
        "fields": ["summary", "status", "duedate", "priority", "assignee"],
    })


def page_path(id):
    if not re.fullmatch("[0-9]+", id):
        raise ValueError("Неверный ID страницы")
    return "/rest/api/content/" + id


def page(title, body):
    return {"type": "page", "title": title, "body": {"storage": {
        "value": body, "representation": "storage",
    }}}


def confluence_create(space, title, body):
    payload = page(title, body)
    payload["space"] = {"key": space}
    return request("CONFLUENCE", "/rest/api/content", "POST", payload)


def confluence_update(id, version, title, body):
    payload = page(title, body)
    payload["version"] = {"number": version + 1}
    return request("CONFLUENCE", page_path(id), "PUT", payload)


TOOLS = []
_handlers = {}
string = {"type": "string", "minLength": 1}
integer = {"type": "integer", "minimum": 1}
limit = {**integer, "maximum": 100}
fields = {"type": "object"}


def tool(name, description, handler, required, optional=None):
    properties = {**required, **(optional or {})}
    TOOLS.append({
        "name": name, "description": description,
        "inputSchema": {"type": "object", "properties": properties,
                        "required": list(required), "additionalProperties": False},
    })
    _handlers[name] = handler


tool("schedule_list", "Показать активные напоминания и настройки времени", store.active, {})
tool("schedule_add", "Создать напоминание или заменить запись по id. at в формате "
     "YYYY-MM-DDTHH:MM, timezone в формате IANA. brief запускает утреннюю сводку.",
     store.add, {"text": string, "at": string},
     {"timezone": string, "repeat": {"type": "string", "enum": list(store.REPEATS)},
      "kind": {"type": "string", "enum": ["brief", "reminder"]}, "id": integer})
tool("schedule_cancel", "Отменить напоминание", store.cancel, {"id": integer})
tool("mail_search", "Письма из inbox, sentitems, drafts или папки по ID. Поиск по теме.",
     exchange.find, {}, {"query": {"type": "string"}, "folder": string, "limit": limit})
tool("mail_read", "Содержимое письма", exchange.read, {"id": string})
message = {"to": string, "subject": string, "body": string}
tool("mail_draft", "Создать почтовый черновик для одного адресата", exchange.compose, message)
tool("mail_send", "Отправить письмо одному адресату",
     lambda **args: exchange.compose(send=True, **args), message)
tool("mail_move", "Переместить письмо в папку по ID или имени системной папки",
     exchange.move, {"id": string, "folder": string})
tool("mail_categorize", "Заменить список категорий письма", exchange.categorize,
     {"id": string, "categories": {"type": "array", "items": string}})
tool("calendar_list", "Встречи в диапазоне ISO 8601 с часовым поясом, до 100",
     lambda start, end: exchange.find(folder="calendar", window=(start, end)),
     {"start": string, "end": string})
tool("jira_search", "Найти задачи по JQL", jira_search, {"jql": string}, {"limit": limit})
tool("jira_get", "Получить задачу Jira по ключу",
     lambda key: request("JIRA", jira_key(key)), {"key": string})
tool("jira_create", "Создать задачу Jira по полям REST v2",
     lambda fields: request("JIRA", "/rest/api/2/issue", "POST", {"fields": fields}),
     {"fields": fields})
tool("jira_update", "Обновить поля задачи Jira",
     lambda key, fields: request("JIRA", jira_key(key), "PUT", {"fields": fields}),
     {"key": string, "fields": fields})
tool("confluence_search", "Поиск страниц по CQL",
     lambda cql, limit=20: request("CONFLUENCE", "/rest/api/content/search?" +
                                   urlencode({"cql": cql, "limit": limit})),
     {"cql": string}, {"limit": limit})
tool("confluence_get", "Прочитать страницу Confluence",
     lambda id: request("CONFLUENCE", page_path(id) + "?expand=body.storage,version"),
     {"id": string})
tool("confluence_create", "Создать страницу с телом в формате storage",
     confluence_create, {"space": string, "title": string, "body": string})
tool("confluence_update", "Заменить страницу. Передать текущую версию и полный body storage",
     confluence_update, {"id": string, "version": integer, "title": string, "body": string})


def call(name, arguments):
    spec = next((t["inputSchema"] for t in TOOLS if t["name"] == name), None)
    if not spec or not isinstance(arguments, dict):
        raise ValueError("Неверное имя инструмента или аргументы")
    if set(spec["required"]) - arguments.keys() or arguments.keys() - spec["properties"].keys():
        raise ValueError("Проверьте имена обязательных и дополнительных полей")
    types = {"string": str, "integer": int, "object": dict, "array": list}
    for key, value in arguments.items():
        field = spec["properties"][key]
        if type(value) is not types[field["type"]]:
            raise TypeError(key)
        if "enum" in field and value not in field["enum"]:
            raise ValueError(key)
        if isinstance(value, int) and not 1 <= value <= field.get("maximum", value):
            raise ValueError(key)
        if field.get("minLength") and not value.strip():
            raise ValueError(key)
        if isinstance(value, list) and not all(isinstance(s, str) and s.strip() for s in value):
            raise ValueError(key)
    return _handlers[name](**arguments)
