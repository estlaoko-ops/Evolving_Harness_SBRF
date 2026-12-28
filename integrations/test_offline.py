"""Offline regression tests. No network, active reminders, or real notifications."""
import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from urllib.parse import urlsplit
from xml.etree import ElementTree

from integrations import api, exchange, transport
from scheduler import store, brief
from scheduler import __main__ as runner


class Offline(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        env = patch.dict(os.environ, {"HARNESS_HOME": folder.name, "HARNESS_TIMEZONE": "UTC"},
                         clear=True)
        env.start()
        self.addCleanup(env.stop)

    def test_delivery(self):
        at = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%dT09:00")
        job = api.call("schedule_add", {"text": "test", "at": at})
        self.assertEqual(len(store.active()["jobs"]), 1)
        self.assertTrue(store.cancel(job["id"])["cancelled"])
        store.add("once", at)
        daily = store.add("daily", at, repeat="daily")
        store.add("renamed", at, repeat="daily", id=daily["id"])
        with patch("time.time", return_value=time.time() + 8 * 86400), \
             patch.object(runner, "notify") as notify:
            notify.side_effect = OSError
            self.assertRaises(RuntimeError, runner.tick)
            self.assertEqual(len(store.active()["jobs"]), 2)
            notify.reset_mock()
            notify.side_effect = None
            runner.tick()
            runner.tick()
            self.assertEqual(notify.call_count, 2)
            self.assertEqual(store.active()["jobs"][0]["text"], "renamed")

    def test_notification_retry_reuses_brief(self):
        at = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%dT09:00")
        store.add("brief", at, kind="brief")
        with patch("time.time", return_value=time.time() + 2 * 86400), \
             patch.object(runner.subprocess, "run") as generate, \
             patch.object(runner, "notify", side_effect=[OSError, None]):
            generate.return_value.stdout = "brief"
            self.assertRaises(RuntimeError, runner.tick)
            runner.tick()
            self.assertEqual(generate.call_count, 1)
            self.assertEqual(store.active()["jobs"], [])

    def test_local_brief(self):
        self.assertIn("Недоступны", brief.generate())

    def test_reject_injection(self):
        with self.assertRaises(ValueError):
            api.call("mail_draft", {"to": "a@b", "subject": "s", "body": "b", "send": True})
        with self.assertRaises(ValueError):
            api.call("jira_get", {"key": "../"})
        with patch("socket.getaddrinfo", return_value=[(0, 0, 0, "", ("8.8.8.8", 443))]), \
             patch("socket.create_connection") as connect:
            with self.assertRaises(ValueError):
                transport.private_connection(urlsplit("https://internal"), False)
            connect.assert_not_called()

    def test_ews(self):
        raw = f"""<s:Envelope xmlns:s="{exchange.NS['s']}" xmlns:m="{exchange.NS['m']}"
              xmlns:t="{exchange.NS['t']}"><m:ResponseCode>NoError</m:ResponseCode>
              <m:Items><t:Message><t:ItemId Id="001" ChangeKey="A"/>
              <t:Subject>hello</t:Subject></t:Message></m:Items></s:Envelope>"""
        with patch.object(exchange, "request", return_value=raw.encode()) as http:
            self.assertEqual(api.call("mail_search", {})[0]["id"], "001")
            self.assertEqual(api.call("mail_read", {"id": "001"})["Subject"], "hello")
            api.call("mail_draft", {"to": "a@test", "body": "<&>", "subject": "s"})
            root = ElementTree.fromstring(http.call_args.kwargs["body"])
            self.assertEqual(root.find(".//m:CreateItem", exchange.NS).get("MessageDisposition"),
                             "SaveOnly")
            self.assertEqual(root.findtext(".//t:Body", namespaces=exchange.NS), "<&>")

    def test_rest(self):
        with patch.object(api, "request", return_value={"ok": True}) as http:
            api.call("confluence_update", {"id": "22", "version": 4, "title": "a", "body": "b"})
            self.assertEqual(http.call_args.args[3]["version"], {"number": 5})
            api.call("jira_search", {"jql": "assignee = currentUser()"})
            self.assertEqual(http.call_args.args[1], "/rest/api/2/search")


if __name__ == "__main__":
    unittest.main()
