"""A non-streaming corporate boundary with local SSE translation for OpenCode."""
import json
import os
import subprocess
import threading
import time
from urllib.parse import urlsplit

from integrations.transport import private_connection, MAX_BODY


def sandbox(port=0):
    profile = "(version 1)(allow default)(deny network*)"
    if port:
        if not 1 <= int(port) <= 65535:
            raise ValueError("Недопустимый локальный порт")
        profile += f'(allow network-outbound (remote ip "localhost:{int(port)}"))'
    return ["/usr/bin/sandbox-exec", "-p", profile]


def corporate(config, body):
    if config["cli"]:
        # Explicit JSON-in / JSON-out executable, with no inherited service credentials.
        command = config["cli"]
        if not isinstance(command, list) or not os.path.isabs(command[0]):
            raise ValueError("cli должен быть массивом с абсолютным путём к программе")
        result = subprocess.run(
            sandbox(config.get("cli_local_port")) + command,
            env={"PATH": "/usr/bin:/bin", "HOME": os.environ["HOME"]},
            input=body, capture_output=True, timeout=120, check=True,
        )
        return json.loads(result.stdout)
    url = urlsplit(config["llm_url"])
    connection = private_connection(url, url.hostname in ("127.0.0.1", "::1"))
    headers = {"Content-Type": "application/json"}
    if config.get("llm_token"):
        headers["Authorization"] = "Bearer " + config["llm_token"]
    try:
        connection.timeout = 120
        if connection.sock:
            connection.sock.settimeout(120)
        connection.request("POST", url.path.rstrip("/") + "/chat/completions", body, headers)
        response = connection.getresponse()
        if response.status != 200:
            raise RuntimeError(f"Внутренняя модель вернула HTTP {response.status}")
        data = response.read(MAX_BODY + 1)
        if len(data) > MAX_BODY:
            raise ValueError("Ответ модели превышает 8 МБ")
        return json.loads(data)
    finally:
        connection.close()


class Model:
    def __init__(self, config, log):
        self.config = config
        self.log = log
        self.calls = int(config["session_calls"])
        self.tokens = int(config["session_tokens"])
        self.lock = threading.Lock()
        self.slots = threading.BoundedSemaphore(int(config["max_parallel"]))

    def complete(self, request):
        body = {key: request[key] for key in (
            "messages", "tools", "tool_choice", "temperature", "top_p",
            "max_tokens", "response_format", "stop",
        ) if key in request}
        body.update(model=self.config["model"], stream=False)
        body["max_tokens"] = min(int(body.get("max_tokens") or 4096), 16384)
        if body["max_tokens"] <= 0:
            raise ValueError("Некорректный лимит генерации")
        payload = json.dumps(body, ensure_ascii=False).encode()
        # Reserve conservatively before concurrent calls. Keep the reservation on failure.
        reserve = len(payload) + body["max_tokens"]
        with self.slots:
            with self.lock:
                if self.calls <= 0 or self.tokens < reserve:
                    raise RuntimeError("Исчерпан бюджет сеанса")
                self.calls -= 1
                self.tokens -= reserve
            result = corporate(self.config, payload)
            charged = int((result.get("usage") or {}).get("total_tokens") or reserve)
            if charged < 1:
                charged = reserve
            with self.lock:
                self.tokens += reserve - charged
            self.log("model", tokens=charged, destination=urlsplit(self.config["llm_url"]).hostname or "cli")
            result["choices"][0]["message"]
            return result


def event_stream(response):
    chunk = {
        "id": response.get("id", "chatcmpl-local"),
        "object": "chat.completion.chunk", "created": int(time.time()),
        "model": response.get("model", "internal"),
    }
    choice = response["choices"][0]
    message = dict(choice["message"])
    for index, tool in enumerate(message.get("tool_calls") or []):
        tool["index"] = index
    chunk["choices"] = [{"index": 0, "delta": message, "finish_reason": None}]
    first = json.dumps(chunk)
    chunk["choices"] = [{"index": 0, "delta": {}, "finish_reason": choice.get("finish_reason") or "stop"}]
    if response.get("usage"):
        chunk["usage"] = response["usage"]
    return f"data: {first}\n\ndata: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode()
