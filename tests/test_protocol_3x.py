#!/usr/bin/env python3
"""Protocol 3.0.0-beta-1 alignment tests.

Upstream @tencent-weixin/openclaw-weixin: 2.4.10 is npm `latest`,
3.0.0-beta-1 is the current generation. docs/protocol.md says the
backend identifies the plugin from base_info.channel_version and
treats below-minimum values as unsupported. The bot-API wire format
is unchanged; the login flow is what moved (POST get_bot_qrcode +
local_token_list since 2.3.1, need_verifycode PIN, scaned_but_redirect,
binded_redirect). These tests pin the bridge's side of that, all
mocked — no live login, no sends.
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
DATA_DIR = tempfile.mkdtemp(prefix="ilink-test-3x-")
os.environ["ILINK_DATA_DIR"] = DATA_DIR
os.environ["ILINK_HOOK_STATE_DIR"] = tempfile.mkdtemp(prefix="ilink-test-state-")
import ilink  # noqa: E402


class Protocol3xBase(unittest.TestCase):
    def setUp(self):
        ilink.BRIDGE = DATA_DIR
        ilink.SESSION_FILE = os.path.join(DATA_DIR, "session.json")
        ilink.CONTACTS_FILE = os.path.join(DATA_DIR, "contacts.json")
        for name in os.listdir(DATA_DIR):
            path = os.path.join(DATA_DIR, name)
            if os.path.isfile(path):
                os.remove(path)
        with open(ilink.SESSION_FILE, "w") as f:
            json.dump({}, f)

    def run_login(self, qrcode="QR-1", stdin_text=""):
        old = sys.stdin
        sys.stdin = io.StringIO(stdin_text)
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = ilink.cmd_login(qrcode, 30)
        finally:
            sys.stdin = old
        return code, buf.getvalue()


class ChannelVersionTest(Protocol3xBase):
    def test_declares_3x_generation(self):
        self.assertTrue(ilink.CHANNEL_VERSION.startswith("3.0.0"))
        self.assertEqual(ilink._base_info()["channel_version"],
                         ilink.CHANNEL_VERSION)
        self.assertIn("bot_agent", ilink._base_info())

    def test_client_version_encoding(self):
        # 3.0.0 -> 3<<16; the -beta-1 suffix must not corrupt it.
        self.assertEqual(ilink._client_version_code(), str(3 << 16))
        self.assertEqual(ilink._client_version_code("2.4.10"),
                         str((2 << 16) | (4 << 8) | 10))
        self.assertEqual(ilink._client_version_code("3.0.1/hermes-1.2.0"),
                         str((3 << 16) | 1))

    def test_headers_carry_3x(self):
        h = ilink.headers("tok")
        self.assertEqual(h["iLink-App-Id"], "bot")
        self.assertEqual(h["iLink-App-ClientVersion"], str(3 << 16))

    def test_app_only_headers_for_qr_status(self):
        h = ilink.headers(app_only=True)
        self.assertEqual(set(h), {"iLink-App-Id", "iLink-App-ClientVersion"})


class FetchQrcodeTest(Protocol3xBase):
    def test_post_with_local_token_list_no_base_info(self):
        with open(ilink.SESSION_FILE, "w") as f:
            json.dump({"bot_token": "tok-local"}, f)
        calls = []

        def fake(method, path, body=None, token=None, timeout=40, **kw):
            calls.append((method, path, body, token))
            return {"qrcode": "QR-P", "qrcode_img_content": "http://x"}

        with mock.patch.object(ilink, "api", side_effect=fake):
            data = ilink._fetch_qrcode()
        self.assertEqual(data["qrcode"], "QR-P")
        self.assertEqual(len(calls), 1)
        method, path, body, token = calls[0]
        self.assertEqual(method, "POST")
        self.assertIn("bot_type=3", path)
        self.assertEqual(body, {"local_token_list": ["tok-local"]})
        self.assertNotIn("base_info", body)
        self.assertNotIn("bot_spam_ticket", body)
        self.assertNotIn("bot_spam_business_data", body)
        self.assertIsNone(token)

    def test_empty_local_token_list_when_logged_out(self):
        seen = {}

        def fake(method, path, body=None, token=None, timeout=40, **kw):
            seen["body"] = body
            return {"qrcode": "QR-E", "qrcode_img_content": ""}

        with mock.patch.object(ilink, "api", side_effect=fake):
            ilink._fetch_qrcode()
        self.assertEqual(seen["body"], {"local_token_list": []})

    def test_legacy_get_fallback_on_post_failure(self):
        calls = []

        def fake(method, path, body=None, token=None, timeout=40, **kw):
            calls.append(method)
            if method == "POST":
                raise OSError("boom")
            return {"qrcode": "QR-G", "qrcode_img_content": ""}

        with mock.patch.object(ilink, "api", side_effect=fake):
            data = ilink._fetch_qrcode()
        self.assertEqual(data["qrcode"], "QR-G")
        self.assertEqual(calls, ["POST", "GET"])


class LoginFlow3xTest(Protocol3xBase):
    def scripted(self, statuses, qrcodes=None):
        calls = []
        queue = list(statuses)
        qr_queue = list(qrcodes or [])

        def fake(method, path, body=None, token=None, timeout=40, **kw):
            calls.append((method, path, kw))
            if "get_bot_qrcode" in path:
                if qr_queue:
                    return qr_queue.pop(0)
                return {"qrcode": "QR-NEW", "qrcode_img_content": ""}
            if queue:
                return queue.pop(0)
            return {"status": "canceled"}

        return fake, calls

    def test_need_verifycode_pin_then_scaned_drops_code(self):
        fake, calls = self.scripted([
            {"status": "need_verifycode"},
            {"status": "scaned"},
            {"status": "confirmed", "bot_token": "tok-pin",
             "ilink_bot_id": "bot1", "ilink_user_id": "user1",
             "baseurl": "https://ilinkai.weixin.qq.com"},
        ])
        with mock.patch.object(ilink, "api", side_effect=fake), \
                mock.patch.object(ilink.time, "sleep", lambda s: None):
            code, out = self.run_login(stdin_text="654321\n")
        self.assertEqual(code, 0)
        self.assertIn("VERIFY_CODE_REQUIRED", out)
        status_urls = [p for m, p, kw in calls if "get_qrcode_status" in p]
        self.assertNotIn("verify_code", status_urls[0])
        self.assertIn("verify_code=654321", status_urls[1])
        self.assertNotIn("verify_code", status_urls[2])
        with open(ilink.SESSION_FILE) as f:
            s = json.load(f)
        self.assertEqual(s["bot_token"], "tok-pin")
        self.assertEqual(s["ilink_bot_id"], "bot1")
        self.assertEqual(s["ilink_user_id"], "user1")

    def test_confirmed_but_need_verifycode_prompts(self):
        fake, calls = self.scripted([
            {"status": "confirmed_but_need_verifycode"},
            {"status": "confirmed", "bot_token": "tok-c"},
        ])
        with mock.patch.object(ilink, "api", side_effect=fake), \
                mock.patch.object(ilink.time, "sleep", lambda s: None):
            code, out = self.run_login(stdin_text="111222\n")
        self.assertEqual(code, 0)
        urls = [p for m, p, kw in calls if "get_qrcode_status" in p]
        self.assertIn("verify_code=111222", urls[1])

    def test_verify_code_blocked_refreshes_qr(self):
        fake, calls = self.scripted(
            [{"status": "verify_code_blocked"},
             {"status": "confirmed", "bot_token": "tok-b"}],
            qrcodes=[{"qrcode": "QR-2", "qrcode_img_content": ""}])
        with mock.patch.object(ilink, "api", side_effect=fake), \
                mock.patch.object(ilink.time, "sleep", lambda s: None):
            code, out = self.run_login()
        self.assertEqual(code, 0)
        self.assertIn("QR_CODE:QR-2", out)
        urls = [p for m, p, kw in calls if "get_qrcode_status" in p]
        self.assertIn("qrcode=QR-2", urls[1])

    def test_scaned_but_redirect_switches_host(self):
        fake, calls = self.scripted([
            {"status": "scaned_but_redirect",
             "redirect_host": "idc.example.qq.com"},
            {"status": "confirmed", "bot_token": "tok-r"},
        ])
        with mock.patch.object(ilink, "api", side_effect=fake), \
                mock.patch.object(ilink.time, "sleep", lambda s: None):
            code, out = self.run_login()
        self.assertEqual(code, 0)
        self.assertIn("LOGIN_REDIRECT_HOST:idc.example.qq.com", out)
        status_calls = [(p, kw) for m, p, kw in calls
                        if "get_qrcode_status" in p]
        self.assertNotIn("base_url", status_calls[0][1])
        self.assertEqual(status_calls[1][1].get("base_url"),
                         "https://idc.example.qq.com")

    def test_redirect_host_with_scheme_rejected(self):
        fake, calls = self.scripted([
            {"status": "scaned_but_redirect",
             "redirect_host": "https://evil.example/x"},
            {"status": "confirmed", "bot_token": "tok-r2"},
        ])
        with mock.patch.object(ilink, "api", side_effect=fake), \
                mock.patch.object(ilink.time, "sleep", lambda s: None):
            code, out = self.run_login()
        self.assertEqual(code, 0)
        self.assertNotIn("LOGIN_REDIRECT_HOST", out)

    def test_binded_redirect_with_local_token_is_already_bound(self):
        with open(ilink.SESSION_FILE, "w") as f:
            json.dump({"bot_token": "tok-existing"}, f)
        fake, calls = self.scripted([{"status": "binded_redirect"}])
        with mock.patch.object(ilink, "api", side_effect=fake):
            code, out = self.run_login()
        self.assertEqual(code, 0)
        self.assertIn("LOGIN_ALREADY_BOUND", out)
        with open(ilink.SESSION_FILE) as f:
            self.assertEqual(json.load(f)["bot_token"], "tok-existing")

    def test_binded_redirect_without_token_fails(self):
        fake, calls = self.scripted([{"status": "binded_redirect"}])
        with mock.patch.object(ilink, "api", side_effect=fake):
            code, out = self.run_login()
        self.assertEqual(code, 1)
        self.assertIn("LOGIN_FAILED:binded_no_token", out)

    def test_qrcode_and_pin_are_url_encoded(self):
        fake, calls = self.scripted([
            {"status": "need_verifycode"},
            {"status": "confirmed", "bot_token": "tok-e"},
        ])
        with mock.patch.object(ilink, "api", side_effect=fake), \
                mock.patch.object(ilink.time, "sleep", lambda s: None):
            code, out = self.run_login(qrcode="a+b/c=", stdin_text="1 2\n")
        self.assertEqual(code, 0)
        urls = [p for m, p, kw in calls if "get_qrcode_status" in p]
        self.assertIn("qrcode=a%2Bb%2Fc%3D", urls[0])
        self.assertIn("verify_code=1%202", urls[1])


if __name__ == "__main__":
    unittest.main()
