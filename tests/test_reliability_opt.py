#!/usr/bin/env python3
"""2026-12-22 reliability optimization: ledger unknown/failed states,
processing lease, merge_state marker."""
import contextlib, io, json, os, sys, tempfile, time, unittest
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
DATA_DIR = tempfile.mkdtemp(prefix="ilink-test-relopt-")
os.environ["ILINK_DATA_DIR"] = DATA_DIR
os.environ["ILINK_HOOK_STATE_DIR"] = DATA_DIR
import ilink  # noqa: E402

class LedgerOutcomeTest(unittest.TestCase):
    def setUp(self):
        os.environ["ILINK_HOOK_STATE_DIR"] = DATA_DIR
        os.environ.pop("ILINK_HOOK_STATE", None)
        ilink.BRIDGE = DATA_DIR
        ilink.SEND_LEDGER_FILE = os.path.join(DATA_DIR, "send_ledger.json")
        ilink.SEND_LEDGER_LOCK_FILE = os.path.join(DATA_DIR, "send_ledger.lock")
        for p in (ilink.SEND_LEDGER_FILE, ilink.SEND_LEDGER_LOCK_FILE):
            try: os.remove(p)
            except FileNotFoundError: pass
    def test_unknown_reuses_client_id_and_is_queryable(self):
        cid, sent = ilink._resolve_send_intent("k1")
        self.assertFalse(sent)
        ilink._mark_send_ledger_outcome("k1", cid, "unknown", "TimeoutError")
        cid2, sent2 = ilink._resolve_send_intent("k1")
        self.assertEqual(cid, cid2); self.assertFalse(sent2)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(ilink.cmd_ledger_status(), 0)
        out = json.loads(buf.getvalue())
        self.assertEqual(out["counts"].get("unknown"), 1)
        self.assertEqual(out["unknown"][0]["key"], "k1")
    def test_failed_then_sent_not_downgraded(self):
        cid, _ = ilink._resolve_send_intent("k2")
        ilink._mark_send_ledger_outcome("k2", cid, "failed", "app_error")
        ilink._mark_send_ledger_sent("k2", cid)
        ilink._mark_send_ledger_outcome("k2", cid, "unknown", "TimeoutError")
        self.assertTrue(ilink._check_send_ledger("k2"))
    def test_processing_lease_writes_fresh_heartbeat(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(ilink.cmd_processing_lease(), 0)
        with open(os.path.join(DATA_DIR, "ilink-processing-lease.json")) as f:
            lease = json.load(f)
        self.assertLessEqual(abs(time.time() - lease["heartbeat"]), 5)

class WatchScriptMarkerTest(unittest.TestCase):
    def test_merge_state_and_death_watch_present(self):
        root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
        with open(os.path.join(root, "examples/muse-hook/ilink-watch.sh")) as f:
            s = f.read()
        self.assertIn("merge_state=queued_next", s)
        self.assertIn("merge_state=open", s)
        self.assertIn("ilink-processing-lease.json", s)
        self.assertIn("ilink-recycle-warned.json", s)

if __name__ == "__main__":
    unittest.main()
