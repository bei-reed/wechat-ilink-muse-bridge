#!/usr/bin/env python3
"""Tests for the 2026-12-17 full-audit fix bundle.

Covers: -14 three-field judgement, token backoff signals, pending
merge (hook integration lives in test_hook_integration), typing rate
limit, health/watchdog fault surfacing, official timeouts +
longpolling_timeout_ms adoption, bot_agent/headers, media batch
budget + plaintext image fallback, upload 4xx no-retry, wake-request
per-kind files, fsync atomic write, seen/ledger sizing, clock-skew
guards, queue timestamps, 4000-char send chunking, outbound pacing,
-2 classification, re-login context clearing, approval pruning.

    python3 -m unittest discover -s tests -v
"""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
DATA_DIR = tempfile.mkdtemp(prefix="ilink-test-audit-")
STATE_DIR = tempfile.mkdtemp(prefix="ilink-test-audit-state-")
os.environ["ILINK_DATA_DIR"] = DATA_DIR
os.environ["ILINK_HOOK_STATE_DIR"] = STATE_DIR
os.environ["ILINK_SEND_MIN_INTERVAL"] = "0"
import ilink  # noqa: E402


def _pin():
    ilink.BRIDGE = DATA_DIR
    for name, fn in [
            ("SESSION_FILE", "session.json"),
            ("CONTACTS_FILE", "contacts.json"),
            ("SEEN_FILE", "seen_ids.json"),
            ("SEND_AUDIT_FILE", "send_audit.jsonl"),
            ("SEND_LEDGER_FILE", "send_ledger.json"),
            ("SEND_LEDGER_LOCK_FILE", "send_ledger.lock"),
            ("DELIVERY_PENDING_FILE", "delivery_pending.json"),
            ("QUOTE_CACHE_FILE", "quote_cache.json"),
            ("QUOTE_CACHE_LOCK_FILE", "quote_cache.lock"),
            ("TOKEN_STALE_FILE", "token_stale.json")]:
        setattr(ilink, name, os.path.join(DATA_DIR, fn))
    ilink.MEDIA_DIR = os.path.join(DATA_DIR, "media")
    os.makedirs(ilink.MEDIA_DIR, exist_ok=True)
    os.environ["ILINK_HOOK_STATE_DIR"] = STATE_DIR
    os.environ["ILINK_SEND_MIN_INTERVAL"] = "0"


def _clean():
    for d in (DATA_DIR, STATE_DIR):
        for name in os.listdir(d):
            path = os.path.join(d, name)
            if os.path.isfile(path):
                os.remove(path)


def _session(token="tok", **kw):
    data = {"bot_token": token}
    data.update(kw)
    with open(ilink.SESSION_FILE, "w") as f:
        json.dump(data, f)


def _run(func, *args, **kw):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = func(*args, **kw)
    return code, buf.getvalue()


class AuditBase(unittest.TestCase):
    def setUp(self):
        _pin()
        _clean()
        _session()


class Minus14ThreeFieldsTest(AuditBase):
    def test_ret_and_errcode_judged(self):
        for data in ({"code": -14}, {"ret": -14}, {"errcode": -14},
                     {"code": 0, "ret": -14}, {"code": 0, "errcode": "-14"}):
            self.assertTrue(ilink._is_token_stale_response(data), data)
            self.assertEqual(ilink._classify_send_response(data),
                             "token_expired", data)
        self.assertFalse(ilink._is_token_stale_response({"code": 0, "ret": 0}))

    def test_poll_ret_minus14_is_stale(self):
        with mock.patch.object(ilink, "api", return_value={"ret": -14}):
            code, out = _run(ilink.cmd_poll)
        self.assertEqual(code, 3)
        self.assertIn("TOKEN_STALE", out)

    def test_expired_does_not_flap(self):
        old = int(time.time()) - ilink.TOKEN_STALE_WINDOW - 5
        with open(ilink.TOKEN_STALE_FILE, "w") as f:
            json.dump({"first_seen": old}, f)
        for _ in range(2):
            with mock.patch.object(ilink, "api",
                                   return_value={"errcode": -14}):
                code, out = _run(ilink.cmd_poll)
            self.assertEqual((code, "TOKEN_EXPIRED" in out), (2, True))


class TimeoutAndHeadersTest(AuditBase):
    def test_official_timeouts(self):
        self.assertEqual(ilink.SEND_TIMEOUT, 15)
        self.assertEqual(ilink.CONFIG_TIMEOUT, 10)
        self.assertEqual(ilink.TYPING_TIMEOUT, 10)
        self.assertEqual(ilink.LONGPOLL_DEFAULT_MS, 35000)

    def test_longpoll_adoption(self):
        self.assertEqual(ilink._longpoll_timeout_secs({}), 40)
        self.assertEqual(
            ilink._longpoll_timeout_secs({"longpolling_timeout_ms": 20000}),
            25)
        # clamped
        self.assertEqual(
            ilink._longpoll_timeout_secs({"longpolling_timeout_ms": 999999}),
            65)
        with mock.patch.object(
                ilink, "api",
                return_value={"msgs": [], "get_updates_buf": "B",
                              "longpolling_timeout_ms": 21000}):
            code, _ = _run(ilink.cmd_poll)
        self.assertEqual(code, 0)
        self.assertEqual(ilink.load_session()["longpolling_timeout_ms"],
                         21000)
        self.assertIsNotNone(ilink._last_poll_ok_age())

    def test_headers_and_base_info(self):
        h = ilink.headers("tok")
        self.assertEqual(h["iLink-App-Id"], "bot")
        self.assertEqual(h["iLink-App-ClientVersion"],
                         ilink._client_version_code())
        info = ilink._base_info()
        self.assertEqual(info["channel_version"], ilink.CHANNEL_VERSION)
        self.assertIn("bot_agent", info)


class SendChunkingTest(AuditBase):
    def test_split_limit(self):
        text = ("段落一。\n\n" * 800)
        chunks = ilink._split_send_text(text)
        self.assertTrue(all(len(c) <= 4000 for c in chunks))
        self.assertGreater(len(chunks), 1)

    def test_cmd_send_chunks_with_key_suffixes(self):
        calls = []

        def fake_api(method, path, body=None, token=None, timeout=None):
            calls.append(body)
            return {"code": 0, "message_id": f"m{len(calls)}"}

        text = "x" * 9000
        with mock.patch.object(ilink, "api", side_effect=fake_api):
            code, out = _run(ilink.cmd_send, "u1", "ctx", text, key="batch1")
        self.assertEqual(code, 0)
        self.assertIn("SEND_OK", out)
        self.assertEqual(len(calls), 3)
        book = ilink._load_send_ledger()
        for suffix in ("batch1-1", "batch1-2", "batch1-3"):
            self.assertIn(suffix, book)
        # retry: all chunks already sent, no new API calls
        with mock.patch.object(ilink, "api", side_effect=fake_api):
            code, out = _run(ilink.cmd_send, "u1", "ctx", text, key="batch1")
        self.assertIn("SEND_ALREADY_SENT", out)
        self.assertEqual(len(calls), 3)


class MinusTwoTest(AuditBase):
    def test_classification(self):
        self.assertEqual(ilink._classify_send_response(
            {"ret": -2, "errmsg": "prepare failed: ctx"}), "prepare_failed")
        self.assertEqual(ilink._classify_send_response(
            {"ret": -2, "errmsg": "rate limited"}), "minus_two")

    def test_send_minus_two_retries_with_backoff(self):
        responses = [{"ret": -2, "errmsg": "slow down"},
                     {"code": 0, "message_id": "m1"}]
        with mock.patch.object(ilink, "api", side_effect=responses), \
                mock.patch.object(ilink.time, "sleep") as sleep:
            code, out = _run(ilink.cmd_send, "u1", "ctx", "hi")
        self.assertEqual(code, 0)
        self.assertIn("SEND_OK", out)
        sleep.assert_called_with(2)


class TypingRateLimitTest(AuditBase):
    def test_start_throttled_within_10s(self):
        with open(ilink.CONTACTS_FILE, "w") as f:
            json.dump({"u1": {"context_token": "ctx",
                              "typing_ticket": "tkt",
                              "typing_ticket_at": int(time.time())}}, f)
        with mock.patch.object(ilink, "api",
                               return_value={"ret": 0}) as api:
            code1, out1 = _run(ilink.cmd_typing, "u1", "start")
            code2, out2 = _run(ilink.cmd_typing, "u1", "start")
            code3, out3 = _run(ilink.cmd_typing, "u1", "stop")
            code4, out4 = _run(ilink.cmd_typing, "u1", "start")
        self.assertIn("TYPING_OK", out1)
        self.assertIn("TYPING_THROTTLED", out2)
        self.assertIn("TYPING_OK", out3)   # stop always goes through
        self.assertIn("TYPING_OK", out4)   # stop cleared the marker
        self.assertEqual(api.call_count, 3)


class HealthWatchdogFaultsTest(AuditBase):
    def _daemon_fresh(self):
        open(os.path.join(STATE_DIR, "ilink-daemon-heartbeat"), "w").close()
        open(os.path.join(STATE_DIR,
                          "ilink-hook-wake-check-heartbeat"), "w").close()
        with open(os.path.join(DATA_DIR, "owner.json"), "w") as f:
            json.dump({"owner_id": "u1"}, f)

    def test_health_exp_since_is_bad(self):
        self._daemon_fresh()
        with open(os.path.join(DATA_DIR, "alert-state.json"), "w") as f:
            json.dump({"exp_since": int(time.time()) - 3600}, f)
        with mock.patch.object(ilink, "_daemon_unit_status",
                               return_value=(True, True)):
            code, out = _run(ilink.cmd_health, offline=True)
        self.assertEqual(code, 2)
        self.assertIn("token expired", out)

    def test_health_err_since_and_last_poll_bad(self):
        self._daemon_fresh()
        now = int(time.time())
        with open(os.path.join(DATA_DIR, "alert-state.json"), "w") as f:
            json.dump({"err_since": now - 900}, f)
        with open(os.path.join(DATA_DIR, "last_poll_ok.json"), "w") as f:
            json.dump({"at": now - 1800}, f)
        with mock.patch.object(ilink, "_daemon_unit_status",
                               return_value=(True, True)):
            code, out = _run(ilink.cmd_health, offline=True)
        self.assertEqual(code, 2)
        self.assertIn("poll failing", out)
        self.assertIn("last successful poll", out)

    def test_health_probe_respects_stale_window(self):
        self._daemon_fresh()
        with open(ilink.TOKEN_STALE_FILE, "w") as f:
            json.dump({"first_seen": int(time.time()) - 60}, f)
        with mock.patch.object(ilink, "_daemon_unit_status",
                               return_value=(True, True)), \
                mock.patch.object(ilink, "api") as api:
            code, out = _run(ilink.cmd_health, offline=False)
        api.assert_not_called()
        self.assertIn("token stale", out)
        self.assertNotEqual(code, 2)

    def test_watchdog_bad_kinds(self):
        self._daemon_fresh()
        with open(os.path.join(DATA_DIR, "alert-state.json"), "w") as f:
            json.dump({"exp_since": int(time.time()) - 60}, f)
        with mock.patch.object(ilink, "_daemon_unit_status",
                               return_value=(True, True)):
            code, out = _run(ilink.cmd_watchdog, max_age_mins=10)
        self.assertEqual(code, 1)
        self.assertIn("WATCHDOG_BAD:token_expired", out)

    def test_watchdog_unit_missing(self):
        self._daemon_fresh()
        with mock.patch.object(ilink, "_daemon_unit_status",
                               return_value=(False, None)):
            code, out = _run(ilink.cmd_watchdog, max_age_mins=10)
        self.assertEqual(code, 1)
        self.assertIn("WATCHDOG_BAD:unit_missing", out)


class MediaBudgetTest(AuditBase):
    def test_plaintext_image_fallback(self):
        item = {"image_item": {"media": {"full_url": "https://cdn/x"}}}
        with mock.patch.object(
                ilink, "_http_get_range",
                return_value=(200, b"\xff\xd8jpeg", 6, True)):
            path = ilink.download_media_item(item, 2)
        self.assertIsNotNone(path)
        with open(path, "rb") as f:
            self.assertEqual(f.read(), b"\xff\xd8jpeg")

    def test_no_key_file_still_errors(self):
        item = {"file_item": {"media": {"full_url": "https://cdn/x"},
                              "file_name": "a.bin"}}
        self.assertIsNone(ilink.download_media_item(item, 4))

    def test_poll_batch_budget_queues_media_error(self):
        with open(os.path.join(DATA_DIR, "owner.json"), "w") as f:
            json.dump({"owner_id": "u1"}, f)
        msg = {"message_type": 1, "from_user_id": "u1", "message_id": 9,
               "context_token": "ctx",
               "item_list": [{"type": 2, "image_item": {"media": {}}}]}
        with mock.patch.object(
                ilink, "api",
                return_value={"msgs": [msg], "get_updates_buf": "B"}), \
                mock.patch.object(ilink, "MEDIA_BATCH_BUDGET_SECS", -1):
            code, out = _run(ilink.cmd_poll)
        entry = json.loads(out)["msgs"][0]
        self.assertEqual(entry["media_error"],
                         "media batch budget exceeded")
        self.assertIn("enqueued_at", entry)

    def test_poll_entry_carries_server_at(self):
        with open(os.path.join(DATA_DIR, "owner.json"), "w") as f:
            json.dump({"owner_id": "u1"}, f)
        msg = {"message_type": 1, "from_user_id": "u1", "message_id": 10,
               "context_token": "ctx", "create_time": 1797528000123,
               "item_list": [{"type": 1, "text_item": {"text": "hi"}}]}
        with mock.patch.object(
                ilink, "api",
                return_value={"msgs": [msg], "get_updates_buf": "B"}):
            code, out = _run(ilink.cmd_poll)
        entry = json.loads(out)["msgs"][0]
        self.assertEqual(entry["server_at"], 1797528000)
        self.assertIn("enqueued_at", entry)

    def test_upload_4xx_not_retried(self):
        err = urllib.error.HTTPError("u", 403, "forbidden", {}, None)
        with mock.patch.object(ilink, "_upload_media_once",
                               side_effect=err) as once:
            with self.assertRaises(urllib.error.HTTPError):
                ilink._upload_media("u1", b"data", 2, "tok")
        self.assertEqual(once.call_count, 1)

    def test_upload_5xx_retried(self):
        err = urllib.error.HTTPError("u", 503, "busy", {}, None)
        with mock.patch.object(ilink, "_upload_media_once",
                               side_effect=[err, {"ok": 1}]) as once, \
                mock.patch.object(ilink.time, "sleep"):
            self.assertEqual(ilink._upload_media("u1", b"d", 2, "t"),
                             {"ok": 1})
        self.assertEqual(once.call_count, 2)


class StateSizingClockTest(AuditBase):
    def test_seen_cap_and_ledger_ttl(self):
        self.assertEqual(ilink.SEEN_CAP, 5000)
        self.assertEqual(ilink.SEND_LEDGER_TTL, 7 * 86400)

    def test_future_timestamps_guarded(self):
        now = int(time.time())
        self.assertEqual(ilink._safe_age(now, now + 9999), 0)
        self.assertTrue(ilink._is_future_ts(now, now + 9999))
        self.assertFalse(ilink._ledger_entry_is_fresh(
            {"at": now + 99999, "status": "sent"}))
        self.assertTrue(ilink._ledger_entry_is_fresh(
            {"at": now - 6 * 86400, "status": "sent"}))

    def test_atomic_write_fsyncs(self):
        path = os.path.join(DATA_DIR, "x.json")
        with mock.patch.object(ilink.os, "fsync") as fsync:
            ilink._atomic_write(path, lambda f: json.dump({"a": 1}, f))
        self.assertGreaterEqual(fsync.call_count, 1)
        with open(path) as f:
            self.assertEqual(json.load(f), {"a": 1})

    def test_relogin_clears_context_and_typing(self):
        with open(ilink.CONTACTS_FILE, "w") as f:
            json.dump({"u1": {"context_token": "old",
                              "typing_ticket": "t",
                              "typing_ticket_at": 1}}, f)
        with open(ilink.TOKEN_STALE_FILE, "w") as f:
            json.dump({"first_seen": int(time.time())}, f)
        ilink._save_login_session({"bot_token": "newtok"})
        contacts = ilink.load_contacts()
        self.assertNotIn("context_token", contacts["u1"])
        self.assertNotIn("typing_ticket", contacts["u1"])
        self.assertFalse(os.path.exists(ilink.TOKEN_STALE_FILE))


class DaemonBackoffTest(unittest.TestCase):
    def _load(self, tmp):
        import importlib.util
        os.environ["ILINK_HOOK_STATE_DIR"] = tmp
        os.environ["ILINK_DATA_DIR"] = tmp
        spec = importlib.util.spec_from_file_location(
            "ilink_daemon_audit",
            os.path.join(os.path.dirname(__file__), "..", "ilink_daemon.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_token_backoff_tiers(self):
        tmp = tempfile.mkdtemp()
        mod = self._load(tmp)
        now = int(time.time())
        # no session -> NO_TOKEN backoff (60s: post-rescan recovery must be detected within ~a minute)
        self.assertEqual(mod.token_backoff(now=now, data_dir=tmp), 60)
        with open(os.path.join(tmp, "session.json"), "w") as f:
            json.dump({"bot_token": "t"}, f)
        self.assertEqual(mod.token_backoff(now=now, data_dir=tmp), 0)
        with open(os.path.join(tmp, "token_stale.json"), "w") as f:
            json.dump({"first_seen": now - 60}, f)
        self.assertEqual(mod.token_backoff(now=now, data_dir=tmp), 45)
        with open(os.path.join(tmp, "alert-state.json"), "w") as f:
            json.dump({"exp_since": now - 60}, f)
        self.assertEqual(mod.token_backoff(now=now, data_dir=tmp), 60)
        self.assertEqual(mod.ROUND_PAUSE, 0.2)


class ApprovalPruneTest(unittest.TestCase):
    def test_prune_old_decided_only(self):
        tmp = tempfile.mkdtemp()
        env = dict(os.environ, ILINK_DATA_DIR=tmp)
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
        import bridge_state
        old = int(time.time()) - 40 * 86400
        approvals = os.path.join(tmp, "approvals")
        os.makedirs(approvals)
        for code, status, exp in (("OLDONE", "approved", old),
                                  ("LIVE01", "pending",
                                   int(time.time()) + 600)):
            with open(os.path.join(approvals, code + ".json"), "w") as f:
                json.dump({"code": code, "status": status,
                           "summary": "x", "expires_ts": exp}, f)
        with mock.patch.object(bridge_state, "APPROVALS_DIR", approvals):
            deleted = bridge_state.prune_approvals(30)
        self.assertEqual(deleted, 1)
        self.assertFalse(os.path.exists(os.path.join(approvals,
                                                     "OLDONE.json")))
        self.assertTrue(os.path.exists(os.path.join(approvals,
                                                    "LIVE01.json")))


if __name__ == "__main__":
    unittest.main()
