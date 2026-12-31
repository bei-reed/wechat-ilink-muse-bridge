#!/usr/bin/env python3
"""Tests for the command-layer fast path (bridge_state.py fastpath).

A bare 状态/帮助/approval digit used to pay a full agent cold start
before handle_command was consulted. fastpath answers final commands
directly from the watch round; everything else must leave the queue
byte-identical for the worker. Pinned here:

  * status/help/pause answered + sent with --key <message_id>,
    pending consumed, no worker needed
  * ordinary chat / multi-message / media / processing-in-flight /
    questionnaire non-answer / free-form quick-menu digit: untouched,
    menu/questionnaire not consumed as a side effect
  * approval digit decides once, sends receipt, drops an
    approval_decided wake-request for worker reporting
  * subscribe/unsubscribe (+ fresh ask-window yes/no) and
    questionnaire echo/retry answered directly; echo drops a
    questionnaire_answered wake-request for worker follow-up
  * send failure restores the batch to pending (worker fallback),
    questionnaire restored with it
  * ILINK_FASTPATH=0 disables

    python3 -m unittest discover -s tests -v
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
BS = os.path.join(ROOT, "bridge_state.py")

FAKE_ILINK = """#!/usr/bin/env python3
import os, sys
with open(os.environ["SEND_LOG"], "a") as f:
    f.write(repr(sys.argv[1:]) + "\\n" + sys.stdin.read() + "\\n---\\n")
if len(sys.argv) > 1 and sys.argv[1] in ("subscribe", "unsubscribe"):
    if os.environ.get("FAKE_SUBSCRIBE_FAIL"):
        print("BOOM")
        sys.exit(1)
    print(("SUBSCRIBED:" if sys.argv[1] == "subscribe"
           else "UNSUBSCRIBED:") + sys.argv[2])
    sys.exit(0)
if os.environ.get("FAKE_SEND_FAIL"):
    print("SEND_FAILED:boom")
    sys.exit(1)
print("SEND_OK")
"""


class FastpathTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ilink-fastpath-")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.data = os.path.join(self.dir, "data")
        self.state = os.path.join(self.dir, "state")
        os.makedirs(self.data)
        os.makedirs(self.state)
        with open(os.path.join(self.data, "owner.json"), "w") as f:
            json.dump({"owner_id": "owner1", "owner_ids": ["owner1"]}, f)
        self.fake = os.path.join(self.dir, "ilink.py")
        with open(self.fake, "w") as f:
            f.write(FAKE_ILINK)
        self.send_log = os.path.join(self.dir, "send.log")
        self.pending = os.path.join(self.state, "ilink-pending.json")

    def queue(self, msgs):
        with open(self.pending, "w") as f:
            json.dump({"msgs": msgs}, f, ensure_ascii=False)

    def msg(self, text, mid=11, **kw):
        m = {"from_user_id": "owner1", "context_token": "ctx",
             "kind": "text", "message_id": mid, "text": text}
        m.update(kw)
        return m

    def run_fastpath(self, extra_env=None):
        env = dict(os.environ, ILINK_DATA_DIR=self.data,
                   ILINK_CLIENT=self.fake, SEND_LOG=self.send_log)
        env.pop("ILINK_FASTPATH", None)
        env.pop("FAKE_SEND_FAIL", None)
        env.pop("FAKE_SUBSCRIBE_FAIL", None)
        if extra_env:
            env.update(extra_env)
        r = subprocess.run([sys.executable, BS, "fastpath", self.pending],
                           env=env, capture_output=True, text=True,
                           timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout.strip().splitlines()[-1])

    def cli(self, *args, stdin=""):
        env = dict(os.environ, ILINK_DATA_DIR=self.data,
                   ILINK_CLIENT=self.fake, SEND_LOG=self.send_log)
        r = subprocess.run([sys.executable, BS, *args], input=stdin,
                           env=env, capture_output=True, text=True,
                           timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout.strip().splitlines()[-1])

    def sends(self):
        if not os.path.exists(self.send_log):
            return ""
        with open(self.send_log) as f:
            return f.read()

    def test_status_answered_directly(self):
        self.queue([self.msg("状态")])
        res = self.run_fastpath()
        self.assertTrue(res["handled"])
        self.assertEqual(res["action"], "status")
        self.assertFalse(os.path.exists(self.pending))
        self.assertIn("'--key', '11'", self.sends())
        self.assertIn("状态", self.sends())

    def test_pause_then_digit_resume(self):
        self.queue([self.msg("暂停提醒")])
        self.assertEqual(self.run_fastpath()["action"], "pause_reminders")
        # pause reply sets quick menu [恢复提醒, 状态]; digit 1 resumes
        self.queue([self.msg("1", mid=12)])
        self.assertEqual(self.run_fastpath()["action"], "resume_reminders")

    def test_ordinary_chat_untouched(self):
        self.queue([self.msg("今天天气怎么样")])
        before = open(self.pending).read()
        res = self.run_fastpath()
        self.assertFalse(res["handled"])
        self.assertEqual(open(self.pending).read(), before)
        self.assertEqual(self.sends(), "")

    def test_multi_message_and_media_untouched(self):
        self.queue([self.msg("状态"), self.msg("在吗", mid=12)])
        self.assertFalse(self.run_fastpath()["handled"])
        self.queue([self.msg("状态", kind="image",
                              media_path="/tmp/x.jpg")])
        self.assertFalse(self.run_fastpath()["handled"])
        self.assertEqual(self.sends(), "")

    def test_processing_in_flight_blocks(self):
        with open(os.path.join(self.state, "ilink-processing.json"),
                  "w") as f:
            json.dump({"msgs": [self.msg("hi", mid=9)]}, f)
        self.queue([self.msg("状态")])
        res = self.run_fastpath()
        self.assertFalse(res["handled"])
        self.assertEqual(res["reason"], "processing_in_flight")
        self.assertTrue(os.path.exists(self.pending))

    def test_freeform_quick_digit_not_consumed(self):
        self.cli("menu-set", "owner1", stdin=json.dumps(["展开讲讲细节"]))
        self.queue([self.msg("1")])
        self.assertFalse(self.run_fastpath()["handled"])
        # menu still live for the worker: command returns quick_option
        res = self.cli("command", "owner1", stdin="1")
        self.assertEqual(res.get("reason"), "quick_option")

    def test_questionnaire_answer_echoes_and_wakes(self):
        self.cli("questionnaire-set", "owner1", stdin=json.dumps(
            [{"q": "方向", "options": ["A", "B"], "default": 1},
             {"q": "节奏", "options": ["快", "慢"], "default": 2}]))
        self.queue([self.msg("21")])
        res = self.run_fastpath()
        self.assertTrue(res["handled"])
        self.assertEqual(res["action"], "questionnaire")
        self.assertFalse(os.path.exists(self.pending))
        self.assertIn("已按这个方向", self.sends())
        req = os.path.join(
            self.state, "ilink-wake-request-questionnaire_answered.json")
        with open(req) as f:
            payload = json.load(f)
        self.assertEqual(payload["reason"], "questionnaire_answered")
        self.assertEqual(payload["payload"]["message_id"], 11)
        self.assertEqual(
            [a["choice"] for a in payload["payload"]["answers"]],
            ["B", "快"])

    def test_questionnaire_default_and_retry(self):
        self.cli("questionnaire-set", "owner1", stdin=json.dumps(
            [{"q": "方向", "options": ["A", "B"], "default": 2}]))
        self.queue([self.msg("9", mid=12)])  # out of range: hint only
        res = self.run_fastpath()
        self.assertEqual(res["action"], "questionnaire_retry")
        self.assertIn("没对上", self.sends())
        # questionnaire stays live after a retry hint
        self.queue([self.msg("就按默认", mid=13)])
        res = self.run_fastpath()
        self.assertEqual(res["action"], "questionnaire")
        self.assertIn("B", self.sends())

    def test_questionnaire_non_answer_untouched(self):
        self.cli("questionnaire-set", "owner1", stdin=json.dumps(
            [{"q": "方向", "options": ["A", "B"], "default": 1}]))
        self.queue([self.msg("先聊聊别的")])
        before = open(self.pending).read()
        self.assertFalse(self.run_fastpath()["handled"])
        self.assertEqual(open(self.pending).read(), before)
        self.assertEqual(self.sends(), "")
        # questionnaire not cleared by the peek: answer still works
        self.queue([self.msg("1", mid=12)])
        self.assertEqual(self.run_fastpath()["action"], "questionnaire")

    def test_questionnaire_send_failure_restores_all(self):
        self.cli("questionnaire-set", "owner1", stdin=json.dumps(
            [{"q": "方向", "options": ["A", "B"], "default": 1}]))
        self.queue([self.msg("2")])
        res = self.run_fastpath({"FAKE_SEND_FAIL": "1"})
        self.assertFalse(res["handled"])
        self.assertEqual(res["reason"], "send_failed")
        self.assertTrue(os.path.exists(self.pending))
        # questionnaire restored: worker re-run can still answer it
        res = self.cli("command", "owner1", stdin="2")
        self.assertEqual(res["action"], "questionnaire")

    def test_subscribe_unsubscribe_direct(self):
        self.queue([self.msg("订阅")])
        res = self.run_fastpath()
        self.assertEqual(res["action"], "subscribe")
        self.assertIn("'subscribe', 'owner1'", self.sends())
        self.assertIn("已订阅", self.sends())
        self.assertFalse(os.path.exists(self.pending))
        self.queue([self.msg("取消订阅", mid=12)])
        res = self.run_fastpath()
        self.assertEqual(res["action"], "unsubscribe")
        self.assertIn("已取消订阅", self.sends())

    def test_subscribe_ask_window_yes_no(self):
        import time
        with open(os.path.join(self.data, "subscribe_ask.json"), "w") as f:
            json.dump({"owner_id": "owner1",
                       "asked_at": int(time.time())}, f)
        self.queue([self.msg("好的")])
        self.assertEqual(self.run_fastpath()["action"], "subscribe")
        with open(os.path.join(self.data, "subscribe_ask.json"), "w") as f:
            json.dump({"owner_id": "owner1",
                       "asked_at": int(time.time()) - 90000}, f)
        self.queue([self.msg("好的", mid=12)])  # stale window: chat
        self.assertFalse(self.run_fastpath()["handled"])
        self.assertTrue(os.path.exists(self.pending))

    def test_subscribe_failure_restores_pending(self):
        self.queue([self.msg("订阅")])
        res = self.run_fastpath({"FAKE_SUBSCRIBE_FAIL": "1"})
        self.assertFalse(res["handled"])
        self.assertEqual(res["reason"], "subscribe_failed")
        self.assertTrue(os.path.exists(self.pending))

    def test_menu_digit_subscribe_consumes_menu(self):
        self.cli("menu-set", "owner1", stdin=json.dumps(["订阅", "状态"]))
        self.queue([self.msg("1")])
        self.assertEqual(self.run_fastpath()["action"], "subscribe")
        # menu popped: a second bare digit is chat again
        self.queue([self.msg("1", mid=12)])
        self.assertFalse(self.run_fastpath()["handled"])

    def test_approval_digit_decides_and_wakes(self):
        created = self.cli("approval-create", stdin="测试操作")
        code = created["code"]
        self.cli("menu-set", "owner1",
                 stdin=json.dumps([f"批准 {code}", f"拒绝 {code}"]))
        self.queue([self.msg("1")])
        res = self.run_fastpath()
        self.assertTrue(res["handled"])
        self.assertEqual(res["action"], "approval_decide")
        self.assertTrue(res["ok"])
        self.assertEqual(res["code"], code)
        req = os.path.join(
            self.state, "ilink-wake-request-approval_decided.json")
        with open(req) as f:
            payload = json.load(f)
        self.assertEqual(payload["reason"], "approval_decided")
        self.assertEqual(payload["payload"]["code"], code)
        status = self.cli("approval-status", code)
        self.assertEqual(status["status"], "approved")

    def test_send_failure_restores_pending(self):
        self.queue([self.msg("帮助")])
        res = self.run_fastpath({"FAKE_SEND_FAIL": "1"})
        self.assertFalse(res["handled"])
        self.assertEqual(res["reason"], "send_failed")
        with open(self.pending) as f:
            self.assertEqual(json.load(f)["msgs"][0]["text"], "帮助")

    def test_kill_switch(self):
        self.queue([self.msg("状态")])
        res = self.run_fastpath({"ILINK_FASTPATH": "0"})
        self.assertFalse(res["handled"])
        self.assertTrue(os.path.exists(self.pending))
        self.assertEqual(self.sends(), "")


if __name__ == "__main__":
    unittest.main()
