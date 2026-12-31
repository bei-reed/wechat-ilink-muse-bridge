"""上游 v1.3.4 借鉴项 1/4/5（已选定，2/3/6 不动）回归测试。"""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import ilink  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class SeenCorruptAlert(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.old = ilink.SEEN_FILE
        ilink.SEEN_FILE = os.path.join(self.tmp, "seen_ids.json")
        ilink._seen_corrupt_warned = False

    def tearDown(self):
        ilink.SEEN_FILE = self.old

    def test_corrupt_seen_warns_and_flags(self):
        with open(ilink.SEEN_FILE, "w") as f:
            f.write("{broken")
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(ilink.load_seen(), [])
        self.assertIn("WARNING: corrupt seen file", err.getvalue())
        self.assertTrue(ilink.seen_file_corrupt())

    def test_healthy_and_missing_not_corrupt(self):
        self.assertFalse(ilink.seen_file_corrupt())
        with open(ilink.SEEN_FILE, "w") as f:
            json.dump(["m1"], f)
        self.assertFalse(ilink.seen_file_corrupt())
        self.assertEqual(ilink.load_seen(), ["m1"])


class WarmTyping(unittest.TestCase):
    def test_threshold_150(self):
        self.assertEqual(ilink.TYPING_WARM_SECS, 150)

    def test_dispatch_interval_150(self):
        with open(os.path.join(
                ROOT, "examples/muse-hook/ilink-dispatch.sh")) as f:
            self.assertIn("due_interval warm-typing 150", f.read())


class RecycleMergeDedupe(unittest.TestCase):
    def test_merge_jq_dedupes_by_message_id(self):
        with open(os.path.join(
                ROOT, "examples/muse-hook/ilink-watch.sh")) as f:
            script = f.read()
        self.assertIn("借鉴项1", script)
        # 直接验 jq 表达式语义
        proc = {"msgs": [{"message_id": 1, "t": "a"},
                         {"message_id": 2, "t": "b"}]}
        pend = {"msgs": [{"message_id": 2, "t": "b-dup"},
                         {"message_id": 3, "t": "c"},
                         {"t": "anon"}]}
        with tempfile.TemporaryDirectory() as d:
            a, b = os.path.join(d, "a.json"), os.path.join(d, "b.json")
            json.dump(proc, open(a, "w"))
            json.dump(pend, open(b, "w"))
            expr = ('{msgs: (reduce (.[0].msgs + .[1].msgs)[] as $m '
                    '({seen: {}, out: []}; '
                    'if ($m.message_id // null) == null '
                    'then .out += [$m] '
                    'elif .seen[($m.message_id | tostring)] then . '
                    'else .seen[($m.message_id | tostring)] = true '
                    '| .out += [$m] end) | .out)}')
            out = subprocess.run(["jq", "-s", expr, a, b],
                                 capture_output=True, text=True)
            self.assertEqual(out.returncode, 0, out.stderr)
            msgs = json.loads(out.stdout)["msgs"]
            self.assertEqual([m.get("message_id") for m in msgs],
                             [1, 2, 3, None])
            self.assertEqual(msgs[1]["t"], "b")  # 保留首次


if __name__ == "__main__":
    unittest.main()
