import io
import json
import unittest
from unittest.mock import patch

from . import remote_mcp as client


class Reply(io.BytesIO):
    def __init__(self, value=None, *, status=200, session=None, sse=False):
        self.status = status
        self.headers = {"Content-Type": "application/json"}
        if session:
            self.headers["Mcp-Session-Id"] = session
        raw = json.dumps(value).encode() if value is not None else b""
        if sse:
            self.headers["Content-Type"] = "text/event-stream; charset=utf-8"
            raw = (b': ping\r\ndata:\r\n\r\ndata: {"jsonrpc":"2.0","method":"notifications/progress"}\n\n'
                   + b"event: message\ndata: " + raw + b"\n\n")
        super().__init__(raw)

    def getheader(self, name, default=None):
        return self.headers.get(name, default)


def reply(number, result, **kwargs):
    return Reply({"jsonrpc": "2.0", "id": number, "result": result}, **kwargs)


def tool(name):
    return {"name": name, "inputSchema": {"type": "object", "properties": {}},
            "annotations": {"readOnlyHint": True}}


def handshake(*tools):
    return [
        reply(1, {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}}, session="abc"),
        Reply(status=202),
        reply(2, {"tools": list(tools)}),
    ]


class RemoteTests(unittest.TestCase):
    def setUp(self):
        self.config = {"outlook": {"url": "https://mail.corp.local/mcp", "token": "test-key",
                                   "allow": ["search", "send"], "read_only": ["search"]}}

    @patch.object(client, "private_connection")
    def test_sse_pagination_mapping_and_confirmation(self, connect):
        conn = connect.return_value
        result = {"content": [{"type": "text", "text": "OK"}]}
        conn.getresponse.side_effect = [
            *handshake()[:2],
            reply(2, {"tools": [tool("search")], "nextCursor": "more"}, sse=True),
            reply(3, {"tools": [tool("send"), tool("not_allowed")]}),
            reply(4, result, sse=True),
            Reply(status=204),
        ]
        with client.RemoteMCP(self.config) as remote:
            self.assertEqual(remote.errors, {})
            self.assertEqual([s["name"] for s in remote.schemas],
                             ["remote_outlook_search", "remote_outlook_send"])
            self.assertFalse(remote.requires_confirmation("remote_outlook_search"))
            self.assertTrue(remote.requires_confirmation("remote_outlook_send"))
            self.assertRaises(client.RemoteMCPError, remote.call, "remote_outlook_not_allowed", {})
            self.assertEqual(remote.call("remote_outlook_search", {"query": "abc"}), result)
        requests = conn.request.call_args_list
        self.assertEqual(len(requests), 6)
        self.assertEqual(requests[-1].args, ("DELETE", "/mcp"))
        for i, request in enumerate(requests):
            headers = request.kwargs["headers"]
            self.assertEqual(headers["Authorization"], "Bearer test-key")
            if i:
                self.assertEqual(headers["Mcp-Session-Id"], "abc")
                self.assertEqual(headers["MCP-Protocol-Version"], "2025-06-18")
        self.assertEqual(json.loads(requests[3].kwargs["body"])["params"], {"cursor": "more"})
        self.assertEqual(json.loads(requests[4].kwargs["body"])["params"],
                         {"name": "search", "arguments": {"query": "abc"}})
        self.assertNotIn("remote_outlook_search", remote)

    @patch.object(client, "private_connection")
    def test_scheduled_calls_require_exact_original_names_and_read_access(self, connect):
        self.config["outlook"].update(allow=["list.items", "send"], read_only=["list.items"])
        result = {"content": [{"type": "text", "text": "OK"}]}
        connect.return_value.getresponse.side_effect = [
            *handshake(tool("list.items"), tool("send")), reply(3, result), Reply(status=204),
        ]
        with client.RemoteMCP(self.config) as remote:
            for alias, name in (("else", "list.items"), ("outlook", "list_items"), ("outlook", "send")):
                self.assertRaises(client.RemoteMCPError, remote.call_read_only, alias, name, {})
            self.assertEqual(remote.call_read_only("outlook", "list.items", {}), result)

    @patch.object(client, "private_connection")
    def test_explicit_discovery_and_basic(self, connect):
        config = {"mail": {"url": "https://mail.corp.local/mcp", "user": "u", "password": "p"}}
        with client.RemoteMCP(config) as remote:
            self.assertFalse(remote.schemas)
        connect.assert_not_called()
        conn = connect.return_value
        conn.getresponse.side_effect = [*handshake(tool("mail.find")), Reply(status=405)]
        self.assertEqual(client.discover(config, "mail"), [tool("mail.find")])
        self.assertEqual(conn.request.call_args.kwargs["headers"]["Authorization"], "Basic dTpw")

    @patch.object(client, "private_connection")
    def test_server_isolation_and_no_redirects(self, connect):
        config = {"broken": {"url": "https://down.local/mcp", "allow": ["test"]}, **self.config}
        conn = connect.return_value
        conn.getresponse.side_effect = [
            Reply(status=307), *handshake(tool("search"), tool("send")), Reply(status=404), Reply(status=204)
        ]
        with client.RemoteMCP(config) as remote:
            self.assertEqual(remote.errors, {"broken": "MCP HTTP 307"})
            self.assertIn("remote_outlook_send", remote)
            self.assertRaisesRegex(client.RemoteMCPError, "404", remote.call, "remote_outlook_send", {})
            self.assertEqual(conn.request.call_count, 5)

    @patch.object(client, "private_connection")
    def test_expiration_renegotiates_only_on_next_explicit_call(self, connect):
        conn = connect.return_value
        tools = [tool("search"), tool("send")]
        fresh = handshake(*tools)
        fresh[0].headers["Mcp-Session-Id"] = "new"
        result = {"content": []}
        conn.getresponse.side_effect = [
            *handshake(*tools), Reply(status=404), *fresh, reply(3, result), Reply(status=204)
        ]
        with client.RemoteMCP(self.config) as remote:
            self.assertRaisesRegex(client.RemoteMCPError, "404", remote.call, "remote_outlook_send", {})
            self.assertEqual(conn.request.call_count, 4)
            self.assertEqual(remote.call("remote_outlook_search", {}), result)
            requests = conn.request.call_args_list
            self.assertNotIn("Mcp-Session-Id", requests[4].kwargs["headers"])
            self.assertNotIn("MCP-Protocol-Version", requests[4].kwargs["headers"])
            self.assertEqual(requests[7].kwargs["headers"]["Mcp-Session-Id"], "new")
            self.assertEqual(json.loads(requests[7].kwargs["body"])["params"]["name"], "search")

    @patch.object(client, "private_connection")
    def test_expiration_blocks_changed_tools_until_reconnect(self, connect):
        changed = tool("send")
        changed["inputSchema"]["properties"] = {"body": {"type": "string"}}
        for replacement in [changed, tool("renamed")]:
            conn = connect.return_value
            conn.reset_mock()
            conn.getresponse.side_effect = [
                *handshake(tool("search"), tool("send")), Reply(status=404),
                *handshake(tool("search"), replacement), Reply(status=204),
            ]
            with client.RemoteMCP(self.config) as remote:
                self.assertRaisesRegex(client.RemoteMCPError, "404", remote.call, "remote_outlook_send", {})
                for _ in range(2):
                    self.assertRaisesRegex(client.RemoteMCPError, "переподключитесь", remote.call,
                                           "remote_outlook_send", {})
                self.assertEqual(conn.request.call_count, 7)

    def test_credentials_and_destinations(self):
        for url in ("http://127.0.0.1:8080/mcp", "http://mail.corp.local/mcp", "https://user@a/mcp"):
            self.config["outlook"]["url"] = url
            with patch("socket.getaddrinfo") as dns:
                self.assertRaises(client.RemoteMCPError, client.discover, self.config, "outlook")
                dns.assert_not_called()
        self.config["outlook"]["url"] = "https://mail.corp.local/mcp"
        with patch("socket.getaddrinfo", return_value=[(0, 0, 0, "", ("8.8.8.8", 443))]), \
                patch("socket.create_connection") as tcp:
            self.assertRaises(client.RemoteMCPError, client.discover, self.config, "outlook")
            tcp.assert_not_called()

    @patch.object(client, "private_connection")
    def test_disagreement_does_not_grant_partial_access(self, connect):
        conn = connect.return_value
        conn.getresponse.side_effect = [*handshake(tool("search")), Reply(status=204)]
        with client.RemoteMCP(self.config) as remote:
            self.assertEqual(remote.schemas, [])
            self.assertIn("send", remote.errors["outlook"])
        self.assertEqual(conn.request.call_args.args[0], "DELETE")


if __name__ == "__main__":
    unittest.main()
