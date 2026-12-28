"""Stateless HTTP connections in a negotiated MCP session, one per trusted endpoint."""
import base64
from contextlib import ExitStack, closing
import hashlib
import http.client
import json
import re
import time
from urllib.parse import urlsplit

from .transport import MAX_BODY, private_connection


VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
TOOL_NAME = re.compile(r"[a-zA-Z0-9._-]{1,128}")


class RemoteMCPError(RuntimeError):
    """Public error message without response data or authentication details."""


def _names(config, key):
    names = config.get(key, [])
    if not isinstance(names, list) or not all(isinstance(n, str) and TOOL_NAME.fullmatch(n) for n in names):
        raise RemoteMCPError(f"{key} должен содержать список имён инструментов")
    return set(names)


def _authorization(config):
    token, user, password = (config.get(key, "") for key in ("token", "user", "password"))
    if not all(isinstance(v, str) for v in (token, user, password)):
        raise RemoteMCPError("Некорректный формат учётных данных MCP")
    if token:
        if user or password or not re.fullmatch(r"[!-~]+", token):
            raise RemoteMCPError("Укажите один токен Bearer без пробелов или пару user и password")
        return "Bearer " + token
    if user or password:
        if not user or not password or ":" in user:
            raise RemoteMCPError("Проверьте user и password для Basic")
        return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode("ascii")
    return None


def _events(response):
    # A server may leave its socket open after delivering the requested reply.
    deadline = time.monotonic() + 120
    remaining = MAX_BODY
    lines = []
    while True:
        line = response.readline(remaining + 1)
        remaining -= len(line)
        if remaining < 0 or time.monotonic() > deadline:
            raise RemoteMCPError("Превышен лимит потока MCP")
        if not line:
            return
        line = line.rstrip(b"\r\n")
        if not line:
            data = b"\n".join(lines)
            lines.clear()
            if data.strip():
                yield json.loads(data)
        elif line.startswith(b"data:"):
            lines.append(line[5:].removeprefix(b" "))


def _reply(response, request_id):
    kind = response.getheader("Content-Type", "").partition(";")[0].strip().lower()
    if kind == "text/event-stream":
        messages = _events(response)
    elif kind == "application/json":
        raw = response.read(MAX_BODY + 1)
        if len(raw) > MAX_BODY:
            raise RemoteMCPError("Ответ MCP превышает 8 МБ")
        messages = [json.loads(raw)]
    else:
        raise RemoteMCPError("Ожидается ответ MCP в формате JSON или SSE")
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            raise RemoteMCPError("Неверный формат JSON-RPC")
        if "method" in msg and "id" not in msg:
            continue
        if "method" in msg or type(msg.get("id")) is not int or msg["id"] != request_id:
            raise RemoteMCPError("Неожиданное сообщение MCP")
        if "error" in msg:
            error = msg["error"]
            code = error.get("code") if isinstance(error, dict) else None
            raise RemoteMCPError(f"Ошибка JSON-RPC {code}" if type(code) is int else "Ошибка JSON-RPC")
        if isinstance(msg.get("result"), dict):
            return msg["result"]
        break
    raise RemoteMCPError("Нет результата запроса MCP")


class _Session:
    def __init__(self, alias, config):
        if not isinstance(alias, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,23}", alias):
            raise RemoteMCPError("Проверьте имя подключения MCP")
        self.alias = alias
        if not isinstance(config, dict) or not isinstance(config.get("url"), str):
            raise RemoteMCPError("Задайте url сервера MCP")
        if config.keys() - {"url", "token", "user", "password", "allow", "read_only"}:
            raise RemoteMCPError("Неизвестный параметр в настройках сервера MCP")
        self.allow = _names(config, "allow")
        self.read_only = _names(config, "read_only")
        if not self.read_only <= self.allow:
            raise RemoteMCPError("Все read_only должны входить в allow")
        try:
            self.url = urlsplit(config["url"])
            self.loopback = self.url.scheme == "http" and self.url.hostname in ("127.0.0.1", "::1")
        except ValueError:
            raise RemoteMCPError("Неверный url MCP") from None
        self.headers = {"Accept": "application/json, text/event-stream"}
        auth = _authorization(config)
        if auth:
            if self.loopback:
                raise RemoteMCPError("Для передачи учётных данных требуется HTTPS")
            self.headers["Authorization"] = auth
        self.counter = 0
        self.expired = False
        self.schemas_changed = False
        self.input_schemas = {}

    def _exchange(self, message):
        method = "POST" if message else "DELETE"
        headers = self.headers.copy()
        if message:
            headers["Content-Type"] = "application/json"
        body = json.dumps(message, ensure_ascii=False).encode() if message else None
        try:
            with closing(private_connection(self.url, self.loopback)) as connection:
                if connection.sock:
                    connection.sock.settimeout(60)
                connection.request(method, self.url.path or "/", body=body, headers=headers)
                with connection.getresponse() as response:
                    if response.status == 404 and "Mcp-Session-Id" in headers:
                        self.headers.pop("Mcp-Session-Id", None)
                        self.headers.pop("MCP-Protocol-Version", None)
                        self.expired = True
                        raise RemoteMCPError("MCP HTTP 404. Сеанс истёк, проверьте результат операции")
                    if not 200 <= response.status < 300:
                        raise RemoteMCPError(f"MCP HTTP {response.status}")
                    if not message or "id" not in message:
                        return None
                    if message["method"] == "initialize":
                        session = response.getheader("Mcp-Session-Id")
                        if session is not None:
                            if not re.fullmatch(r"[!-~]{1,2048}", session):
                                raise RemoteMCPError("Некорректный идентификатор сеанса MCP")
                            self.headers["Mcp-Session-Id"] = session
                    return _reply(response, message["id"])
        except (ValueError, OSError, http.client.HTTPException, RecursionError):
            raise RemoteMCPError("Проверьте адрес, доступность, TLS и формат ответа MCP") from None

    def request(self, method, params):
        self.counter += 1
        return self._exchange({"jsonrpc": "2.0", "id": self.counter, "method": method, "params": params})

    def list_tools(self):
        response = self.request("initialize", {
            "protocolVersion": VERSIONS[0], "capabilities": {},
            "clientInfo": {"name": "EvolvingHarness", "version": "1.0"},
        })
        if response.get("protocolVersion") not in VERSIONS:
            raise RemoteMCPError("Несовместимая версия протокола MCP")
        self.headers["MCP-Protocol-Version"] = response["protocolVersion"]
        self._exchange({"jsonrpc": "2.0", "method": "notifications/initialized"})
        params = {}
        tools = {}
        seen = set()
        while True:
            page = self.request("tools/list", params)
            if not isinstance(page.get("tools"), list):
                raise RemoteMCPError("Сервер не вернул список инструментов MCP")
            for item in page["tools"]:
                name = item.get("name") if isinstance(item, dict) else None
                if not isinstance(name, str) or not TOOL_NAME.fullmatch(name) or name in tools:
                    raise RemoteMCPError("Недопустимое или повторяющееся имя инструмента MCP")
                tools[name] = item
            cursor = page.get("nextCursor")
            if cursor is None:
                return tools
            if not isinstance(cursor, str) or not cursor or cursor in seen or len(seen) >= 99:
                raise RemoteMCPError("Некорректная пагинация MCP или более 100 страниц")
            seen.add(cursor)
            params = {"cursor": cursor}

    def ensure_current(self):
        # Never replay a failed call. Renegotiate only on the next explicit request.
        if self.expired:
            self.counter = 0
            try:
                tools = self.list_tools()
            except RemoteMCPError:
                self.close()
                raise
            self.expired = False
            self.schemas_changed = any(
                tools.get(name, {}).get("inputSchema") != schema
                for name, schema in self.input_schemas.items()
            )
        if self.schemas_changed:
            raise RemoteMCPError("Каталог MCP изменился. Проверьте инструменты и переподключитесь")

    def close(self):
        if "Mcp-Session-Id" in self.headers:
            try:
                self._exchange(None)
            except RemoteMCPError:
                # Stateless or already expired sessions can decline DELETE.
                pass
        self.headers.pop("Mcp-Session-Id", None)
        self.headers.pop("MCP-Protocol-Version", None)


def discover(config, alias):
    """Explicit CLI discovery, independent of the set granted to the model."""
    if not isinstance(config, dict) or alias not in config:
        raise RemoteMCPError("Сервер отсутствует в remote_mcp")
    with closing(_Session(alias, config[alias])) as session:
        return list(session.list_tools().values())


def _public_name(alias, name):
    # OpenCode adds the work_ prefix. Keep the final name within 64 characters.
    public = f"remote_{alias}_{name}".replace(".", "_")
    if len(public) > 59:
        return public[:46] + "_" + hashlib.sha256(name.encode()).hexdigest()[:12]
    return public


class RemoteMCP:
    def __init__(self, config):
        if not isinstance(config, dict):
            raise RemoteMCPError("remote_mcp должен быть объектом JSON")
        self.config = config
        self.schemas = []
        self.errors = {}
        self.routes = {}
        self.stack = ExitStack()

    def __enter__(self):
        for alias, config in self.config.items():
            try:
                self._connect(alias, config)
            except RemoteMCPError as error:
                self.errors[alias] = str(error)
        return self

    def _connect(self, alias, config):
        session = _Session(alias, config)
        if not session.allow:
            return
        with ExitStack() as pending:
            pending.callback(session.close)
            tools = session.list_tools()
            missing = session.allow - tools.keys()
            if missing:
                raise RemoteMCPError("Сервер не объявил " + ", ".join(sorted(missing)))
            routes = {}
            schemas = []
            for name in sorted(session.allow):
                public = _public_name(alias, name)
                if public in self.routes or public in routes:
                    raise RemoteMCPError("Конфликт имён MCP. Измените имя подключения")
                spec = tools[name]
                schema = spec.get("inputSchema")
                if not isinstance(schema, dict) or schema.get("type") != "object":
                    raise RemoteMCPError(f"Ошибка inputSchema у {name}")
                description = spec.get("description") or name
                if not isinstance(description, str):
                    raise RemoteMCPError(f"Ошибка описания {name}")
                routes[public] = (session, name)
                session.input_schemas[name] = schema
                schemas.append({"name": public, "description": description, "inputSchema": schema})
            self.routes.update(routes)
            self.schemas.extend(schemas)
            self.stack.enter_context(pending.pop_all())

    def __exit__(self, *exc):
        self.routes.clear()
        self.schemas.clear()
        self.stack.close()

    def __contains__(self, name):
        return name in self.routes

    def requires_confirmation(self, name):
        session, original = self.routes[name]
        return original not in session.read_only

    def call_read_only(self, alias, name, arguments):
        for public, (session, original) in self.routes.items():
            if session.alias == alias and original == name and original in session.read_only:
                return self.call(public, arguments)
        raise RemoteMCPError("Запрошенный инструмент не разрешён для чтения")

    def call(self, name, arguments):
        if name not in self or not isinstance(arguments, dict):
            raise RemoteMCPError("Неизвестный инструмент MCP или неверные аргументы")
        session, original = self.routes[name]
        session.ensure_current()
        result = session.request("tools/call", {"name": original, "arguments": arguments})
        if not isinstance(result.get("content"), list):
            raise RemoteMCPError("Сервер вернул некорректный результат инструмента MCP")
        return result
