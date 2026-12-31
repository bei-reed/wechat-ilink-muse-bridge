#!/usr/bin/env python3
"""Hook self-heal of the daemon unit + fast stuck-batch recycling.

Two residual risks pinned here:

  * Environment replacement drops /etc/systemd/system's daemon unit;
    recovery used to wait for the 15-minute watchdog cron (worst
    ~25 min). The hook runs every ~5s, so it is the recovery trigger:
    daemon heartbeat stale >=120s with the driver lock free (daemon
    dead, hook fallback-polling), or >=300s with the lock still held
    (daemon hung), restores the unit from its canonical copy and
    reset-failed+restarts, throttled to one attempt per 300s, logged
    to poll.log only — no wake, no spam. No heartbeat file (daemon
    mode never established, hook-only deploy), the watchdog-off
    maintenance flag, or ILINK_DAEMON_SELF_HEAL=0 all disable it.
  * A stuck worker batch (processing ctime >=240s) used to recycle
    only at the daemon's next round start — up to a full long-poll
    (pathologically 180s) later. The hook wake-check path now
    recycles too (shared recycle lock serializes both paths), so
    requeue lands within ~5s of the threshold and wakes a new worker
    in the same hook round.

    python3 -m unittest discover -s tests -v
"""
import fcntl
import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
SCRIPT_SRC = os.path.join(ROOT, "examples", "muse-hook", "ilink-watch.sh")

RUNTIME_STUB = """# Test stub for the Muse hook runtime library.
log() { echo "LOG $*" >> "$TRACE_CALLS"; }
silent() { echo "SILENT $*" >> "$TRACE_CALLS"; }
wake() { echo "WAKE $1 $2" >> "$TRACE_CALLS"; }
"""

FAKE_ILINK = """#!/usr/bin/env python3
import os, sys
if len(sys.argv) > 1 and sys.argv[1] == "poll":
    print(os.environ.get("FAKE_OUT", ""))
elif len(sys.argv) > 1 and sys.argv[1] == "commit":
    sys.stdin.read()
    with open(os.environ["TRACE_CALLS"], "a") as f:
        f.write("COMMIT\\n")
"""

FAKE_SYSTEMCTL = """#!/usr/bin/env bash
echo "systemctl $*" >> "$SYSTEMCTL_TRACE"
exit 0
"""

EMPTY = json.dumps({"msgs": [], "commit": {"cursor": "B9", "ids": []}})


@unittest.skipUnless(shutil.which("jq") and shutil.which("bash"),
                     "needs bash + jq")
class SelfHealTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ilink-self-heal-")
        self.bridge = os.path.join(self.dir, "bridge")
        self.state = os.path.join(self.dir, "state")
        self.fakebin = os.path.join(self.dir, "bin")
        for d in (self.bridge, self.state, self.fakebin):
            os.makedirs(d)
        self.calls = os.path.join(self.dir, "calls.log")
        open(self.calls, "w").close()
        self.systemctl_trace = os.path.join(self.dir, "systemctl.log")
        open(self.systemctl_trace, "w").close()
        with open(os.path.join(self.bridge, "ilink.py"), "w") as f:
            f.write(FAKE_ILINK)
        with open(os.path.join(self.bridge, "owner.json"), "w") as f:
            json.dump({"owner_id": "owner1"}, f)
        ctl = os.path.join(self.fakebin, "systemctl")
        with open(ctl, "w") as f:
            f.write(FAKE_SYSTEMCTL)
        os.chmod(ctl, 0o755)
        self.unit_src = os.path.join(self.dir, "canonical.service")
        with open(self.unit_src, "w") as f:
            f.write("[Service]\nExecStart=/bin/true\n")
        self.unit_path = os.path.join(self.dir, "installed.service")
        self.runtime = os.path.join(self.dir, "runtime.sh")
        with open(self.runtime, "w") as f:
            f.write(RUNTIME_STUB)
        self.script = os.path.join(self.dir, "watch.sh")
        shutil.copy(SCRIPT_SRC, self.script)
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def run_hook(self, extra_env=None):
        env = dict(os.environ)
        for k in list(env):
            if k.startswith("ILINK_DAEMON_") or k in (
                    "ILINK_UNIT_PATH", "ILINK_PROCESSING_STALE_SECS"):
                del env[k]
        env.update({
            "ILINK_DATA_DIR": self.bridge,
            "ILINK_HOOK_STATE_DIR": self.state,
            "ILINK_HOOK_STATE": self.state,
            "ILINK_CLIENT": os.path.join(self.bridge, "ilink.py"),
            "ILINK_UNIT_PATH": self.unit_path,
            "ILINK_DAEMON_UNIT_SRC": self.unit_src,
            "HATCH_HOOK_RUNTIME": self.runtime,
            "HATCH_HOOK_DRY_RUN": "0",
            "TRACE_CALLS": self.calls,
            "SYSTEMCTL_TRACE": self.systemctl_trace,
            "FAKE_OUT": EMPTY,
            "PATH": self.fakebin + os.pathsep + env.get("PATH", ""),
        })
        if extra_env:
            env.update(extra_env)
        r = subprocess.run(["bash", self.script], env=env,
                           capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr
        with open(self.calls) as f:
            return f.read()

    def daemon_heartbeat(self, age_secs):
        hb = os.path.join(self.state, "ilink-daemon-heartbeat")
        open(hb, "w").close()
        t = time.time() - age_secs
        os.utime(hb, (t, t))

    def wait_systemctl(self, needle, timeout=5.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            with open(self.systemctl_trace) as f:
                trace = f.read()
            if needle in trace:
                return trace
            time.sleep(0.05)
        with open(self.systemctl_trace) as f:
            return f.read()

    def systemctl_trace_now(self):
        time.sleep(0.5)  # background heal would have landed by now
        with open(self.systemctl_trace) as f:
            return f.read()

    def hold_driver_lock(self):
        lock_path = os.path.join(self.state, "ilink-driver.lock")
        lock_f = open(lock_path, "w")
        fcntl.flock(lock_f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.addCleanup(lock_f.close)
        return lock_f

    # --- daemon unit self-heal -------------------------------------

    def test_dead_daemon_unit_restored_and_restarted(self):
        # VM replacement: unit file gone, daemon heartbeat long stale,
        # hook fallback-polling. One hook round must restore + restart
        # in the background AND still poll/commit this round.
        self.daemon_heartbeat(age_secs=1000)
        calls = self.run_hook()
        trace = self.wait_systemctl("restart wechat-ilink-daemon.service")
        self.assertIn("systemctl daemon-reload", trace)
        self.assertIn("systemctl enable wechat-ilink-daemon.service", trace)
        self.assertIn(
            "systemctl reset-failed wechat-ilink-daemon.service", trace)
        self.assertTrue(os.path.exists(self.unit_path))
        with open(self.unit_path) as f:
            self.assertIn("ExecStart=/bin/true", f.read())
        self.assertIn("COMMIT", calls)  # fallback poll not delayed
        self.assertNotIn("WAKE", calls)  # heal never wakes/spams
        self.assertTrue(os.path.exists(
            os.path.join(self.state, "ilink-daemon-heal-attempt")))
        with open(os.path.join(self.bridge, "poll.log")) as f:
            self.assertIn("DAEMON_SELF_HEAL", f.read())
        # Second round inside the throttle window: no new attempt.
        before = self.systemctl_trace_now()
        self.run_hook()
        self.assertEqual(self.systemctl_trace_now(), before)

    def test_fresh_daemon_heartbeat_no_heal(self):
        # systemd RestartSec=5 territory: heartbeat 30s old, lock free
        # for a moment — do not fight systemd's own restart.
        self.daemon_heartbeat(age_secs=30)
        self.run_hook()
        self.assertEqual(self.systemctl_trace_now(), "")

    def test_no_heartbeat_file_no_heal(self):
        # Daemon mode never established (hook-only deploy): the hook
        # must not install a daemon unasked.
        self.run_hook()
        self.assertEqual(self.systemctl_trace_now(), "")
        self.assertFalse(os.path.exists(self.unit_path))

    def test_watchdog_off_and_kill_switch_disable_heal(self):
        self.daemon_heartbeat(age_secs=1000)
        open(os.path.join(self.state, "ilink-watchdog-off"), "w").close()
        self.run_hook()
        self.assertEqual(self.systemctl_trace_now(), "")
        os.remove(os.path.join(self.state, "ilink-watchdog-off"))
        self.run_hook(extra_env={"ILINK_DAEMON_SELF_HEAL": "0"})
        self.assertEqual(self.systemctl_trace_now(), "")

    def test_hung_daemon_holding_lock_restarted(self):
        # Lock held but heartbeat 1000s stale: daemon hung, not dead.
        # Wake-check round restarts it (unit exists: no copy/reload).
        with open(self.unit_path, "w") as f:
            f.write("[Service]\nExecStart=/bin/true\n")
        self.daemon_heartbeat(age_secs=1000)
        self.hold_driver_lock()
        calls = self.run_hook()
        trace = self.wait_systemctl("restart wechat-ilink-daemon.service")
        self.assertNotIn("daemon-reload", trace)
        self.assertIn("SILENT daemon driving", calls)

    def test_busy_daemon_holding_lock_not_restarted(self):
        # Heartbeat 200s old with lock held is inside the 300s hung
        # threshold (long round / transition): leave it alone.
        self.daemon_heartbeat(age_secs=200)
        self.hold_driver_lock()
        self.run_hook()
        self.assertEqual(self.systemctl_trace_now(), "")

    # --- fast stuck-batch recycling --------------------------------

    def write_queue(self, name, msgs):
        with open(os.path.join(self.state, name), "w") as f:
            json.dump({"msgs": msgs}, f)

    def pending(self):
        p = os.path.join(self.state, "ilink-pending.json")
        if not os.path.exists(p):
            return None
        with open(p) as f:
            return json.load(f)

    def test_wake_check_recycles_stale_processing_and_wakes(self):
        # Daemon driving (lock held): recycling must not wait for the
        # daemon's next round — this hook round requeues and wakes.
        self.hold_driver_lock()
        self.write_queue("ilink-processing.json", [{"message_id": 1}])
        calls = self.run_hook(
            extra_env={"ILINK_PROCESSING_STALE_SECS": "0"})
        self.assertEqual(self.pending(), {"msgs": [{"message_id": 1}]})
        self.assertFalse(os.path.exists(
            os.path.join(self.state, "ilink-processing.json")))
        self.assertIn("WAKE pending_wechat_messages", calls)
        self.assertIn('"count":1', calls)

    def test_wake_check_recycle_merges_ahead_of_pending(self):
        self.hold_driver_lock()
        self.write_queue("ilink-processing.json", [{"message_id": 1}])
        self.write_queue("ilink-pending.json", [{"message_id": 2}])
        calls = self.run_hook(
            extra_env={"ILINK_PROCESSING_STALE_SECS": "0"})
        self.assertEqual(self.pending(),
                         {"msgs": [{"message_id": 1}, {"message_id": 2}]})
        self.assertIn('"count":2', calls)

    def test_wake_check_leaves_fresh_processing_alone(self):
        self.hold_driver_lock()
        self.write_queue("ilink-processing.json", [{"message_id": 1}])
        calls = self.run_hook()
        self.assertTrue(os.path.exists(
            os.path.join(self.state, "ilink-processing.json")))
        self.assertIsNone(self.pending())
        self.assertNotIn("WAKE", calls)

    def test_main_round_still_recycles(self):
        # Fallback-polling path keeps recycling (regression for the
        # refactor into the shared function).
        self.write_queue("ilink-processing.json", [{"message_id": 1}])
        calls = self.run_hook(
            extra_env={"ILINK_PROCESSING_STALE_SECS": "0"})
        self.assertEqual(self.pending(), {"msgs": [{"message_id": 1}]})
        self.assertIn("WAKE pending_wechat_messages", calls)


class DaemonHeartbeatSleepTest(unittest.TestCase):
    def test_sleep_with_heartbeat_touches_and_stops(self):
        tmp = tempfile.mkdtemp(prefix="ilink-daemon-hb-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        os.environ["ILINK_HOOK_STATE_DIR"] = tmp
        os.environ["ILINK_DATA_DIR"] = os.path.join(tmp, "data")
        spec = importlib.util.spec_from_file_location(
            "ilink_daemon", os.path.join(ROOT, "ilink_daemon.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        hb = os.path.join(tmp, "ilink-daemon-heartbeat")
        mod.DAEMON_HEARTBEAT = hb
        # Backoff sleep refreshes the heartbeat (a live daemon in
        # token backoff must not look hung to the hook self-heal).
        mod.sleep_with_heartbeat(0.05, chunk=0.01)
        self.assertTrue(os.path.exists(hb))
        self.assertLess(time.time() - os.path.getmtime(hb), 5)
        # SIGTERM responsiveness: stop flag cuts a long pause short.
        mod._stop = True
        start = time.time()
        mod.sleep_with_heartbeat(60, chunk=15)
        self.assertLess(time.time() - start, 2)


if __name__ == "__main__":
    unittest.main()
