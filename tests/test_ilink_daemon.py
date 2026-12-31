"""Resident daemon driver: lock gate, heartbeat freshness, stub runtime."""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)


def load_daemon(state_dir):
    os.environ["ILINK_HOOK_STATE_DIR"] = state_dir
    os.environ["ILINK_DATA_DIR"] = os.path.join(state_dir, "data")
    spec = importlib.util.spec_from_file_location(
        "ilink_daemon", os.path.join(ROOT, "ilink_daemon.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class DaemonGateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.mod = load_daemon(self.tmp)

    def test_heartbeat_freshness(self):
        self.assertFalse(self.mod.hook_heartbeat_fresh())
        self.mod.touch(self.mod.HOOK_HEARTBEAT)
        self.assertTrue(self.mod.hook_heartbeat_fresh())
        old = time.time() - 1000
        os.utime(self.mod.HOOK_HEARTBEAT, (old, old))
        self.assertFalse(self.mod.hook_heartbeat_fresh())

    def test_driver_lock_exclusive(self):
        first = self.mod.acquire_driver_lock()
        self.assertIsNotNone(first)
        self.assertIsNone(self.mod.acquire_driver_lock())
        first.close()
        second = self.mod.acquire_driver_lock()
        self.assertIsNotNone(second)
        second.close()

    def test_stub_runtime_writes_wake_request(self):
        stub = os.path.join(self.tmp, "runtime.sh")
        with open(stub, "w") as f:
            f.write(self.mod.STUB_RUNTIME)
        wake_req = os.path.join(self.tmp, "ilink-wake-request.json")
        env = dict(os.environ, ILINK_WAKE_REQUEST=wake_req)
        r = subprocess.run(
            ["bash", "-c",
             f'source "{stub}"; wake "new_wechat_messages" '
             '\'{"count":2}\''],
            env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        # Per-kind request file: alerts and messages never overwrite
        # each other in a single shared wake-request file.
        with open(os.path.join(
                self.tmp, "ilink-wake-request-new_wechat_messages.json")) as f:
            data = json.load(f)
        self.assertEqual(data["reason"], "new_wechat_messages")
        self.assertEqual(data["payload"], {"count": 2})

    def test_stub_silent_writes_nothing(self):
        stub = os.path.join(self.tmp, "runtime.sh")
        with open(stub, "w") as f:
            f.write(self.mod.STUB_RUNTIME)
        wake_req = os.path.join(self.tmp, "ilink-wake-request.json")
        env = dict(os.environ, ILINK_WAKE_REQUEST=wake_req)
        r = subprocess.run(
            ["bash", "-c", f'source "{stub}"; silent "no new messages"'],
            env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(wake_req))


if __name__ == "__main__":
    unittest.main()


class DaemonEnvBackoffTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.mod = load_daemon(self.tmp)

    def test_load_environment_file_setdefault_only(self):
        path = os.path.join(self.tmp, "environment")
        with open(path, "w") as f:
            f.write('# comment\nhttps_proxy=http://proxy:3128\n'
                    'EXISTING="kept"\nBADLINE\n')
        env = {"EXISTING": "original"}
        loaded = self.mod.load_environment_file(path, env)
        self.assertEqual(env["https_proxy"], "http://proxy:3128")
        self.assertEqual(env["EXISTING"], "original")
        self.assertEqual(loaded, ["https_proxy"])

    def test_load_environment_file_missing(self):
        self.assertEqual(
            self.mod.load_environment_file("/nonexistent/env", {}), [])

    def test_poll_error_backoff_tiers(self):
        alert = os.path.join(self.tmp, "alert-state.json")
        self.assertEqual(self.mod.poll_error_backoff(alert), 0)
        now = 1_000_000
        for err_since, want in [(now - 10, 5), (now - 120, 15),
                                (now - 900, 30), (0, 0)]:
            with open(alert, "w") as f:
                json.dump({"err_since": err_since}, f)
            self.assertEqual(
                self.mod.poll_error_backoff(alert, now=now), want)

    def test_unit_declares_environment_file(self):
        unit = open(os.path.join(
            ROOT, "deploy", "wechat-ilink-daemon.service")).read()
        self.assertIn("EnvironmentFile=-/etc/environment", unit)
        self.assertNotIn("StandardOutput=append:", unit)
