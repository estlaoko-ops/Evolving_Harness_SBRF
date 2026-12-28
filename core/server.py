"""Loopback Chat Completions and stateless Streamable HTTP MCP endpoints."""
from contextlib import contextmanager
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import secrets
import threading

from core.model import Model, event_stream


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, value):
        stream = isinstance(value, bytes)
        data = value if stream else json.dumps(value, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/event-stream" if stream else "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.reply(405, {})

    def do_POST(self):
        server = self.server
        auth = self.headers.get("Authorization", "")
        if self.headers.get("Origin") or not hmac.compare_digest(auth.encode(), server.auth):
            return self.reply(403, {})
        try:
            self.connection.settimeout(30)
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 8 * 1024**2:
                return self.reply(413, {})
            data = json.loads(self.rfile.read(size))
            if self.path == "/v1/chat/completions":
                result = server.model.complete(data)
                return self.reply(200, event_stream(result) if data.get("stream") else result)
            if self.path != "/mcp":
                return self.reply(404, {})
            if "id" not in data:
                return self.reply(202, b"")
            envelope = {"jsonrpc": "2.0", "id": data["id"]}
            method = data["method"]
            params = data.get("params", {})
            if method == "initialize":
                result = {"protocolVersion": params["protocolVersion"], "capabilities": {"tools": {}},
                          "serverInfo": {"name": "work", "version": "1.0"}}
            elif method == "tools/list":
                result = {"tools": server.tools.schemas}
            elif method == "tools/call":
                try:
                    result = server.tools.mcp_result(params["name"], params.get("arguments", {}))
                except Exception as error:
                    message = str(error) if isinstance(error, (ValueError, RuntimeError)) else type(error).__name__
                    result = {"isError": True, "content": [{"type": "text", "text": message[:500]}]}
            elif method == "ping":
                result = {}
            else:
                return self.reply(200, {**envelope, "error": {"code": -32601, "message": "Unknown method"}})
            self.reply(200, {**envelope, "result": result})
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as error:
            message = str(error) if isinstance(error, (RuntimeError, ValueError)) else type(error).__name__
            self.reply(400, {"error": {"message": message[:500]}})


@contextmanager
def serve(config, tools, log):
    token = secrets.token_hex(32)
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.tools = tools
        server.auth = ("Bearer " + token).encode()
        server.model = Model(config, log)
        port = server.server_port
        os.environ.update(HARNESS_BASE_URL=f"http://127.0.0.1:{port}/v1", HARNESS_MODEL=config["model"],
                          HARNESS_TOKEN=token, NO_PROXY="127.0.0.1,localhost")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield port, token
        finally:
            server.shutdown()
