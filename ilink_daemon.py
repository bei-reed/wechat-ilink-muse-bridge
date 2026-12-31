#!/usr/bin/env python3
"""Resident production driver for the iLink WeChat bridge.

Why this exists: the official iLink architecture is a resident process
running the getupdates long-poll loop (see @tencent-weixin/openclaw-weixin
monitor loop). Driving the poll from a periodically-triggered hook script
meant polling stopped whenever the runtime stopped triggering rounds —
measured 875 idle minutes in ~27h, longest gap 114 minutes, while health
reported OK. This daemon is the resident driver; the hook is demoted to a
lightweight wake checker.

How it works, deliberately reusing the production round logic instead of
reimplementing it: each iteration runs examples/muse-hook/ilink-watch.sh
(the exact two-phase poll -> pending queue -> commit, alert state machine,
commit ledger, stuck-batch recovery) with a stub hook runtime. The stub
turns the script's wake()/silent() terminal decision into a JSON file
(ilink-wake-request.json in the state dir) instead of a HATCH_HOOK_RESULT
line. The hook script, on each of its (now instant) rounds, consumes that
file — or sees a non-empty pending queue — and emits the real wake.

Driver exclusivity: this daemon holds ilink-driver.lock for its whole
lifetime, so hook rounds cannot poll (they only wake-check). Startup
refuses when the hook heartbeat is fresh (hook driver active) unless
ILINK_DAEMON_TAKEOVER=1 (the planned production switch: acquiring the
lock makes the hook yield on its next round).

Liveness: touches ilink-daemon-heartbeat every iteration, every 30s
during a round, and every 15s during backoff sleeps — heartbeat age
stays under ~35s whenever the loop is alive, so the hook's self-heal
and the watchdog can treat staleness as death/hang, not backoff.
Writes ilink-daemon.pid, logs bounded lines to
stdout (systemd journal / append file with rotation by size cap here).

Env:
  ILINK_DATA_DIR          bridge data dir (default ./data beside script)
  ILINK_HOOK_STATE_DIR    state dir (default ~/hooks/state)
  ILINK_CLIENT            ilink.py path (default beside script)
  ILINK_DAEMON_TAKEOVER   1 = start even if hook heartbeat is fresh
  ILINK_DAEMON_ROUND_SECS pause between rounds (default 1)
"""
import fcntl
import json
import os
import signal
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("ILINK_DATA_DIR") or os.path.join(HERE, "data")
STATE_DIR = (
    os.environ.get("ILINK_HOOK_STATE_DIR")
    or os.environ.get("ILINK_HOOK_STATE")
    or os.path.expanduser("~/hooks/state")
)
CLIENT = os.environ.get("ILINK_CLIENT") or os.path.join(HERE, "ilink.py")
ROUND_SCRIPT = os.path.join(HERE, "examples", "muse-hook", "ilink-watch.sh")
DRIVER_LOCK = os.path.join(STATE_DIR, "ilink-driver.lock")
HOOK_HEARTBEAT = os.path.join(STATE_DIR, "ilink-heartbeat")
DAEMON_HEARTBEAT = os.path.join(STATE_DIR, "ilink-daemon-heartbeat")
DAEMON_PID = os.path.join(STATE_DIR, "ilink-daemon.pid")
WAKE_REQUEST = os.path.join(STATE_DIR, "ilink-wake-request.json")
ROUND_PAUSE = float(os.environ.get("ILINK_DAEMON_ROUND_SECS", "0.2"))
HOOK_FRESH_SECS = 120
ROUND_TIMEOUT = 240  # round script caps poll at 120s; margin for media etc.

_stop = False


def log(msg):
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def touch(path):
    try:
        with open(path, "a"):
            os.utime(path, None)
    except OSError:
        pass


def sleep_with_heartbeat(secs, chunk=15.0):
    """Sleep in chunks, refreshing the daemon heartbeat.

    Backoff pauses (token/poll-error/failure) used to be one long
    time.sleep with no heartbeat: a live daemon in token backoff
    looked dead to health/watchdog and to the hook's self-heal
    (stale heartbeat + driver lock held = presumed hung). Chunked
    sleep keeps heartbeat age <= chunk whenever the loop is alive,
    so staleness thresholds can stay tight; also wakes promptly on
    SIGTERM instead of sleeping through the whole pause.
    """
    deadline = time.monotonic() + secs
    while not _stop:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(chunk, remaining))
        touch(DAEMON_HEARTBEAT)


def load_environment_file(path="/etc/environment", environ=None):
    """Fill missing env vars from an EnvironmentFile-style file.

    systemd services do not inherit the agent runtime environment; the
    egress proxy + CA bundle live in /etc/environment. The unit declares
    EnvironmentFile=-/etc/environment, but load it here too (setdefault
    only) so an old unit copy restored after VM replacement cannot
    silently direct-connect and die with SSL WRONG_VERSION_NUMBER on
    every poll while the heartbeat stays fresh.
    """
    environ = os.environ if environ is None else environ
    loaded = []
    try:
        lines = open(path).read().splitlines()
    except OSError:
        return loaded
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in environ:
            environ[key] = value
            loaded.append(key)
    return loaded


def poll_error_backoff(alert_path=None, now=None):
    """Extra pause while rounds keep failing at poll level.

    The round script exits 0 on POLL_ERROR (its alert state machine owns
    user-facing alerts), so without this the daemon re-polls every ~3s
    through a network outage: CPU burn + poll.log spam. Back off by how
    long err_since has been set, capped at 30s so the 10-minute
    poll_failing alert and recovery detection stay timely.
    """
    alert_path = alert_path or os.path.join(DATA_DIR, "alert-state.json")
    try:
        err_since = json.load(open(alert_path)).get("err_since", 0)
    except (OSError, ValueError, AttributeError):
        return 0
    if not err_since:
        return 0
    dur = (now or time.time()) - err_since
    if dur < 60:
        return 5
    if dur < 300:
        return 15
    return 30


# Expired/no-token pause. Was 300s: after a re-scan the bridge then sat
# idle up to 5 minutes before its first poll proved recovery. One poll
# attempt a minute is negligible load and caps post-rescan recovery
# detection at ~60s + one round; alert cadence is owned by the watch
# script's state machine, not by this pause, so this cannot spam.
TOKEN_EXPIRED_BACKOFF = 60


def token_backoff(now=None, data_dir=None):
    """Extra pause for token states, from on-disk signals.

    TOKEN_STALE (token_stale.json inside its 1h window): 45s — the
    token may self-heal, but re-polling every ~1s was a busy loop.
    TOKEN_EXPIRED (alert exp_since set) / NO_TOKEN: 60s — only a
    re-scan fixes it, but recovery must be detected within ~a minute
    of that re-scan, not five. A relogin_at newer than exp_since ends
    the pause immediately (the fresh credential has not been tried
    yet). A successful poll clears both markers.
    """
    now = now or time.time()
    data_dir = data_dir or DATA_DIR
    session = {}
    try:
        session = json.load(open(os.path.join(data_dir, "session.json")))
        if not isinstance(session, dict):
            session = {}
    except (OSError, ValueError, AttributeError):
        session = {}
    try:
        alert = json.load(open(os.path.join(data_dir, "alert-state.json")))
        exp_since = alert.get("exp_since") or 0
        if exp_since:
            relogin_at = session.get("relogin_at") or 0
            if relogin_at and relogin_at > exp_since:
                return 0
            return TOKEN_EXPIRED_BACKOFF
    except (OSError, ValueError, AttributeError):
        pass
    try:
        first = json.load(open(os.path.join(
            data_dir, "token_stale.json"))).get("first_seen", 0)
        if first and 0 <= now - first < 3600:
            return 45
        if first and now - first >= 3600:
            return TOKEN_EXPIRED_BACKOFF
    except (OSError, ValueError, AttributeError):
        pass
    if not session.get("bot_token"):
        return TOKEN_EXPIRED_BACKOFF
    return 0


def notify_lifecycle(action):
    """Best-effort notifyStart/Stop via ilink.py; failure only logs."""
    env = dict(os.environ)
    env.update({"ILINK_DATA_DIR": DATA_DIR,
                "ILINK_HOOK_STATE_DIR": STATE_DIR})
    try:
        r = subprocess.run([sys.executable, CLIENT, "notify", action],
                           env=env, capture_output=True, text=True,
                           timeout=15)
        if r.returncode != 0:
            log(f"WARNING: notify {action} rc={r.returncode} "
                f"{(r.stdout or r.stderr or '').strip()[-120:]}")
    except Exception as e:
        log(f"WARNING: notify {action} failed: {type(e).__name__}")


def hook_heartbeat_fresh(now=None):
    try:
        mtime = os.path.getmtime(HOOK_HEARTBEAT)
    except OSError:
        return False
    return ((now or time.time()) - mtime) <= HOOK_FRESH_SECS


def acquire_driver_lock():
    """Hold ilink-driver.lock for the daemon lifetime.

    Returns the open file object, or None if another driver holds it.
    """
    os.makedirs(STATE_DIR, exist_ok=True)
    f = open(DRIVER_LOCK, "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        return None
    return f


STUB_RUNTIME = r"""
# Stub hook runtime for daemon rounds: terminal decisions become a
# wake-request file the real hook consumes; silent decisions just exit.
log() { :; }
disable_after_run() { :; }
silent() { exit 0; }
wake() {
  local reason="${1-}" payload="${2-\{\}}"
  # Per-kind request files: a message wake must never overwrite an
  # unconsumed token/poll alert (single-file queue lost alerts).
  local kind
  kind=$(printf '%s' "$reason" | tr -c 'A-Za-z0-9_-' '_')
  local target="${ILINK_WAKE_REQUEST%.json}-$kind.json"
  # Dedupe: same kind + same payload within 120s is one wake.
  if [ -s "$target" ]; then
    local prev_at prev_payload now_s
    prev_at=$(jq -r '.at // 0' "$target" 2>/dev/null || echo 0)
    prev_payload=$(jq -c '.payload // {}' "$target" 2>/dev/null || echo '{}')
    now_s=$(date +%s)
    if [ "$prev_payload" = "$(printf '%s' "$payload" | jq -c . 2>/dev/null)" ] \
       && [ $((now_s - prev_at)) -lt 120 ] 2>/dev/null; then
      exit 0
    fi
  fi
  local tmp="$target.tmp.$$"
  jq -cn --arg reason "$reason" --argjson payload "$payload" \
    --argjson at "$(date +%s)" \
    '{reason:$reason, payload:$payload, at:$at}' > "$tmp" \
    && mv "$tmp" "$target"
  exit 0
}
"""


def run_round(stub_path):
    """One production round. Returns (returncode, stderr_tail)."""
    env = dict(os.environ)
    env.update({
        "ILINK_DATA_DIR": DATA_DIR,
        "ILINK_HOOK_STATE_DIR": STATE_DIR,
        "ILINK_CLIENT": CLIENT,
        "ILINK_WAKE_REQUEST": WAKE_REQUEST,
        "ILINK_DRIVER_LOCK_HELD": "1",
        "HATCH_HOOK_RUNTIME": stub_path,
        "HATCH_HOOK_DRY_RUN": "0",
    })
    try:
        r = subprocess.run(
            ["bash", ROUND_SCRIPT], env=env,
            capture_output=True, text=True, timeout=ROUND_TIMEOUT,
        )
        return r.returncode, (r.stderr or "").strip()[-300:]
    except subprocess.TimeoutExpired:
        return -1, "round timeout"
    except OSError as e:
        return -1, str(e)


def main():
    load_environment_file()
    if hook_heartbeat_fresh() and os.environ.get("ILINK_DAEMON_TAKEOVER") != "1":
        log("DRIVER_LOCK: hook driver active (fresh heartbeat); refusing "
            "to start. Set ILINK_DAEMON_TAKEOVER=1 for planned switch.")
        return 2
    lock = acquire_driver_lock()
    if lock is None and os.environ.get("ILINK_DAEMON_TAKEOVER") == "1":
        # Planned switch: hook rounds hold the lock for one long poll
        # (~20-35s) back-to-back, so wait for the inter-round gap
        # instead of exiting and racing systemd restarts against it.
        log("DRIVER_LOCK: waiting for hook round to release the lock…")
        # Blocking flock: inter-round gaps are milliseconds, polling
        # for them races and loses; a queued waiter gets the lock on
        # release and the next hook round yields instead.
        f = open(DRIVER_LOCK, "w")
        try:
            signal.signal(signal.SIGALRM, lambda *a: (_ for _ in ()).throw(TimeoutError()))
            signal.alarm(180)
            fcntl.flock(f, fcntl.LOCK_EX)
            signal.alarm(0)
            lock = f
        except (TimeoutError, OSError):
            f.close()
            lock = None
    if lock is None:
        log("DRIVER_LOCK: another driver holds the lock; refusing to start.")
        return 2

    def _term(signum, frame):
        global _stop
        _stop = True

    signal.signal(signal.SIGTERM, _term)
    signal.signal(signal.SIGINT, _term)

    stub_path = os.path.join(STATE_DIR, "ilink-daemon-runtime.sh")
    with open(stub_path, "w") as f:
        f.write(STUB_RUNTIME)
    with open(DAEMON_PID, "w") as f:
        f.write(str(os.getpid()))
    log(f"ilink daemon started pid={os.getpid()} state={STATE_DIR}")
    notify_lifecycle("start")

    failures = 0
    while not _stop:
        touch(DAEMON_HEARTBEAT)
        # A round can legitimately take minutes (120s poll cap + media);
        # keep the heartbeat fresh during it or health/watchdog will
        # call a busy-but-alive daemon stale.
        hb_stop = threading.Event()
        # Heartbeat only while the round is within its budget: a
        # thread touching unconditionally masked a hung main loop.
        round_deadline = time.monotonic() + ROUND_TIMEOUT + 30

        def _heartbeat():
            while not hb_stop.wait(30):
                if time.monotonic() < round_deadline:
                    touch(DAEMON_HEARTBEAT)

        hb = threading.Thread(target=_heartbeat, daemon=True)
        hb.start()
        try:
            rc, err = run_round(stub_path)
        finally:
            hb_stop.set()
        touch(DAEMON_HEARTBEAT)
        if rc != 0:
            failures += 1
            log(f"round failed rc={rc} failures={failures} err={err!r}")
            # Bounded backoff; the round script's own alert state machine
            # handles user-facing poll_failing/token alerts.
            sleep_with_heartbeat(min(60, 2 ** min(failures, 5)))
        else:
            failures = 0
            sleep_with_heartbeat(ROUND_PAUSE + poll_error_backoff()
                                 + token_backoff())
    notify_lifecycle("stop")
    log("ilink daemon stopping")
    return 0


if __name__ == "__main__":
    sys.exit(main())
