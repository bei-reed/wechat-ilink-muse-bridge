#!/usr/bin/env python3
"""Proactive window/quota state, dual-channel notify, token recovery.

The ~24h / ~10-bubble proactive limits are community-observed, not
official (Tencent's plugin docs publish neither number), so these
tests pin the estimate/fallback behavior, not a hard gate: important
notices always attempt WeChat once and only an actual failure falls
back to main chat; normal notices keep a quota reserve.
"""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
DATA_DIR = tempfile.mkdtemp(prefix="ilink-test-window-")
os.environ["ILINK_DATA_DIR"] = DATA_DIR
os.environ["ILINK_HOOK_STATE_DIR"] = tempfile.mkdtemp(prefix="ilink-test-state-")
import ilink  # noqa: E402

# bridge_state captures DATA from the environment at import time and
# other test modules rely on importing it first with their own env:
# load a private copy under a unique name instead of poisoning theirs.
import importlib.util as _ilu
_spec = _ilu.spec_from_file_location(
    "bridge_state_window",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..",
                 "bridge_state.py"))
bridge_state = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(bridge_state)

SEND_RESPONSE = {"code": 0, "message_id": 4242}
SEND_CALLS = []


def fake_api(*args, **kwargs):
    path = args[1] if len(args) > 1 else ""
    if "sendmessage" in path:
        SEND_CALLS.append(args[2] if len(args) > 2 else {})
        return dict(SEND_RESPONSE)
    if "notifystart" in path:
        return {"ret": 0}
    return {"msgs": [], "get_updates_buf": "B"}


def run(fn, *args, **kwargs):
    buf, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
        code = fn(*args, **kwargs)
    return code, buf.getvalue(), err.getvalue()


class WindowStateTest(unittest.TestCase):
    def setUp(self):
        ilink.BRIDGE = DATA_DIR
        ilink.SESSION_FILE = os.path.join(DATA_DIR, "session.json")
        ilink.CONTACTS_FILE = os.path.join(DATA_DIR, "contacts.json")
        ilink.SEND_AUDIT_FILE = os.path.join(DATA_DIR, "send_audit.jsonl")
        ilink.SEND_LEDGER_FILE = os.path.join(DATA_DIR, "send_ledger.json")
        ilink.TOKEN_STALE_FILE = os.path.join(DATA_DIR, "token_stale.json")
        ilink.QUOTE_CACHE_FILE = os.path.join(DATA_DIR, "quote_cache.json")
        ilink.QUOTE_CACHE_LOCK_FILE = os.path.join(DATA_DIR, "quote_cache.lock")
        ilink.DELIVERY_PENDING_FILE = os.path.join(
            DATA_DIR, "delivery_pending.json")
        for name in os.listdir(DATA_DIR):
            path = os.path.join(DATA_DIR, name)
            if os.path.isfile(path):
                os.remove(path)
        with open(ilink.SESSION_FILE, "w") as f:
            json.dump({"bot_token": "tok", "cursor": ""}, f)
        with open(os.path.join(DATA_DIR, "owner.json"), "w") as f:
            json.dump({"owner_id": "owner-1", "owner_ids": ["owner-1"]}, f)
        with open(ilink.CONTACTS_FILE, "w") as f:
            json.dump({"owner-1": {"context_token": "ctx",
                                   "updated_at": int(time.time())}}, f)
        ilink.api = fake_api
        SEND_RESPONSE.clear()
        SEND_RESPONSE.update({"code": 0, "message_id": 4242})
        SEND_CALLS.clear()

    def test_seeded_from_contacts_fresh(self):
        st = ilink._window_status("owner-1")
        self.assertEqual(st["state"], "fresh")
        self.assertTrue(st["last_inbound_seeded_from_contacts"])
        self.assertTrue(st["observed_not_official"])

    def test_states_by_age_and_quota(self):
        now = int(time.time())
        ilink._window_note_inbound("owner-1")
        ent = ilink._window_load()["owner-1"]
        ent["last_inbound_at"] = now - 21 * 3600
        with open(ilink._push_window_path(), "w") as f:
            json.dump({"owner-1": ent}, f)
        self.assertEqual(ilink._window_status("owner-1", now)["state"],
                         "expiring")
        ent["last_inbound_at"] = now - 25 * 3600
        with open(ilink._push_window_path(), "w") as f:
            json.dump({"owner-1": ent}, f)
        self.assertEqual(ilink._window_status("owner-1", now)["state"],
                         "likely_closed")
        ent["last_inbound_at"] = now
        ent["outbound_since_inbound"] = 10
        with open(ilink._push_window_path(), "w") as f:
            json.dump({"owner-1": ent}, f)
        st = ilink._window_status("owner-1", now)
        self.assertEqual(st["state"], "likely_closed")
        self.assertEqual(st["quota_est_remaining"], 0)

    def test_awaiting_inbound_after_relogin(self):
        ilink._window_note_inbound("owner-1")
        with open(ilink.SESSION_FILE, "w") as f:
            json.dump({"bot_token": "tok",
                       "relogin_at": int(time.time()) + 10}, f)
        self.assertEqual(ilink._window_status("owner-1")["state"],
                         "awaiting_inbound")

    def test_inbound_resets_and_outbound_counts(self):
        ilink._window_note_inbound("owner-1")
        code, out, _ = run(ilink.cmd_send, "owner-1", "ctx", "hi")
        self.assertEqual(code, 0)
        code, out, _ = run(ilink.cmd_proactive, "owner-1", "push")
        self.assertEqual(code, 0)
        st = ilink._window_status("owner-1")
        self.assertEqual(st["outbound_since_inbound"], 2)
        self.assertIsNotNone(st["last_proactive_ok_at"])
        ilink._window_note_inbound("owner-1")
        self.assertEqual(
            ilink._window_status("owner-1")["outbound_since_inbound"], 0)

    def test_proactive_prepare_failed_recorded_with_kind(self):
        SEND_RESPONSE.clear()
        SEND_RESPONSE.update({"ret": -2, "errmsg": "prepare failed"})
        code, out, _ = run(ilink.cmd_proactive, "owner-1", "push")
        self.assertEqual(code, 1)
        self.assertIn("PROACTIVE_FAILED", out)
        self.assertEqual(len(SEND_CALLS), 2)  # with ctx, then tokenless
        st = ilink._window_status("owner-1")
        self.assertEqual(st["last_proactive_fail_kind"], "prepare_failed")
        self.assertEqual(st["consecutive_proactive_fails"], 1)
        with open(ilink.SEND_AUDIT_FILE) as f:
            rows = [json.loads(x) for x in f if x.strip()]
        self.assertEqual([r.get("error") for r in rows],
                         ["prepare_failed", "prepare_failed"])

    def test_proactive_without_context_token_tries_tokenless(self):
        with open(ilink.CONTACTS_FILE, "w") as f:
            json.dump({}, f)
        code, out, err = run(ilink.cmd_proactive, "owner-1", "push")
        self.assertEqual(code, 0)
        self.assertIn("PROACTIVE_OK", out)
        self.assertEqual(len(SEND_CALLS), 1)
        self.assertNotIn("context_token", SEND_CALLS[0]["msg"])

    def test_proactive_without_context_token_failure_kind(self):
        with open(ilink.CONTACTS_FILE, "w") as f:
            json.dump({}, f)
        SEND_RESPONSE.clear()
        SEND_RESPONSE.update({"ret": -2, "errmsg": "prepare failed"})
        code, out, _ = run(ilink.cmd_proactive, "owner-1", "push")
        self.assertEqual(code, 1)
        self.assertEqual(len(SEND_CALLS), 1)  # no duplicate tokenless retry
        self.assertEqual(
            ilink._window_status("owner-1")["last_proactive_fail_kind"],
            "no_context_token:prepare_failed")

    def test_login_verify_lines(self):
        code, out, _ = run(ilink._verify_login)
        self.assertIn("LOGIN_VERIFIED", out)
        self.assertIn("LOGIN_NEXT", out)


class DaemonRecoveryTest(unittest.TestCase):
    def _load(self, tmp):
        import importlib.util
        os.environ["ILINK_HOOK_STATE_DIR"] = tmp
        os.environ["ILINK_DATA_DIR"] = tmp
        spec = importlib.util.spec_from_file_location(
            "ilink_daemon_window",
            os.path.join(os.path.dirname(__file__), "..", "ilink_daemon.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_expired_backoff_60_and_relogin_clears(self):
        tmp = tempfile.mkdtemp()
        mod = self._load(tmp)
        now = int(time.time())
        self.assertEqual(mod.token_backoff(now=now, data_dir=tmp), 60)
        with open(os.path.join(tmp, "session.json"), "w") as f:
            json.dump({"bot_token": "t"}, f)
        with open(os.path.join(tmp, "alert-state.json"), "w") as f:
            json.dump({"exp_since": now - 600}, f)
        self.assertEqual(mod.token_backoff(now=now, data_dir=tmp), 60)
        with open(os.path.join(tmp, "session.json"), "w") as f:
            json.dump({"bot_token": "t2", "relogin_at": now}, f)
        self.assertEqual(mod.token_backoff(now=now, data_dir=tmp), 0)


class NotifyFallbackTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="bridge-notify-")
        self.saved = {k: getattr(bridge_state, k) for k in
                      ("DATA", "FALLBACK_FILE", "SESSIONS_DIR",
                       "APPROVALS_DIR")}
        bridge_state.DATA = self.tmp
        bridge_state.FALLBACK_FILE = os.path.join(
            self.tmp, "fallback_outbox.json")
        bridge_state.SESSIONS_DIR = os.path.join(self.tmp, "sessions")
        bridge_state.APPROVALS_DIR = os.path.join(self.tmp, "approvals")
        with open(os.path.join(self.tmp, "owner.json"), "w") as f:
            json.dump({"owner_id": "owner-1",
                       "owner_ids": ["owner-1"]}, f)

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(bridge_state, k, v)

    def _fake_run(self, sent):
        def _run(*args, **kwargs):
            out = "PROACTIVE_OK\n" if sent else "PROACTIVE_FAILED:x\n"
            return subprocess.CompletedProcess(
                args[0], 0 if sent else 1, stdout=out, stderr="")
        return _run

    def test_important_failure_falls_back_without_storing_text(self):
        with mock.patch.object(bridge_state, "_window_status",
                               return_value={"state": "likely_closed",
                                             "quota_est_remaining": 0}), \
             mock.patch.object(bridge_state.subprocess, "run",
                               side_effect=self._fake_run(False)):
            code, result = bridge_state.notify_owner(
                "secret repayment detail", "important", "k1")
        self.assertEqual(code, 4)
        self.assertEqual(result["fallback"], "main_chat")
        items = bridge_state.fallback_list()
        self.assertEqual(len(items), 1)
        self.assertNotIn("secret", json.dumps(items))
        self.assertTrue(bridge_state.fallback_ack("k1"))
        self.assertEqual(bridge_state.fallback_list(), [])

    def test_important_ignores_quota_reserve_and_success_acks(self):
        bridge_state._fallback_record("k2", "important", "old")
        with mock.patch.object(bridge_state, "_window_status",
                               return_value={"state": "likely_closed",
                                             "quota_est_remaining": 0}), \
             mock.patch.object(bridge_state.subprocess, "run",
                               side_effect=self._fake_run(True)) as run_mock:
            code, result = bridge_state.notify_owner("hi", "important", "k2")
        self.assertEqual(code, 0)
        self.assertTrue(result["sent"])
        run_mock.assert_called_once()
        self.assertEqual(bridge_state.fallback_list(), [])

    def test_normal_quota_reserve_skips_send(self):
        with mock.patch.object(bridge_state, "_window_status",
                               return_value={"state": "expiring",
                                             "quota_est_remaining": 2}), \
             mock.patch.object(bridge_state.subprocess, "run") as run_mock:
            code, result = bridge_state.notify_owner("hi", "normal", "k3")
        self.assertEqual(code, 4)
        self.assertEqual(result["reason"], "quota_reserve")
        run_mock.assert_not_called()

    def test_normal_paused_suppressed_no_fallback(self):
        bridge_state.record_turn("owner-1", "x")
        with bridge_state._state_lock():
            s = bridge_state.load_session("owner-1")
            s["reminders_paused"] = True
            bridge_state.save_session(s)
        code, result = bridge_state.notify_owner("hi", "normal", "k4")
        self.assertEqual(code, 3)
        self.assertTrue(result["suppressed"])
        self.assertEqual(bridge_state.fallback_list(), [])


@unittest.skipUnless(shutil.which("jq") and shutil.which("bash"),
                     "needs bash + jq")
class WatchStaleWarnTest(unittest.TestCase):
    def test_stale_warn_once_after_10min(self):
        root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
        tmp = tempfile.mkdtemp(prefix="watch-stale-")
        bridge = os.path.join(tmp, "bridge")
        state = os.path.join(tmp, "state")
        os.makedirs(bridge)
        os.makedirs(state)
        calls = os.path.join(tmp, "calls.log")
        open(calls, "w").close()
        with open(os.path.join(bridge, "ilink.py"), "w") as f:
            f.write("#!/usr/bin/env python3\nprint('TOKEN_STALE')\n")
        with open(os.path.join(bridge, "owner.json"), "w") as f:
            json.dump({"owner_id": "owner1"}, f)
        now = int(time.time())
        with open(os.path.join(bridge, "alert-state.json"), "w") as f:
            json.dump({"stale_since": now - 900, "stale_warned": 0}, f)
        runtime = os.path.join(tmp, "runtime.sh")
        with open(runtime, "w") as f:
            f.write('log() { :; }\n'
                    'silent() { echo "SILENT $*" >> "$TRACE_CALLS"; }\n'
                    'wake() { echo "WAKE $1 $2" >> "$TRACE_CALLS"; }\n')
        env = dict(os.environ, ILINK_DATA_DIR=bridge,
                   ILINK_HOOK_STATE_DIR=state,
                   ILINK_CLIENT=os.path.join(bridge, "ilink.py"),
                   HATCH_HOOK_RUNTIME=runtime, TRACE_CALLS=calls)
        script = os.path.join(root, "examples", "muse-hook",
                              "ilink-watch.sh")
        for _ in range(2):
            r = subprocess.run(["bash", script], env=env,
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
        with open(calls) as f:
            trace = f.read()
        self.assertEqual(trace.count("WAKE token_stale_warn"), 1, trace)


if __name__ == "__main__":
    unittest.main()
