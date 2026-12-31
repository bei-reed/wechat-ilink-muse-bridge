# AGENTS.md — instructions for the agent deploying this bridge

You are an AI agent (typically Muse) whose user asked you to connect WeChat
to yourself using this repository. Follow these steps. Only one step needs
the human: scanning a QR code.

## 0. Prerequisites

- Python 3.10+ and `pip install -r requirements.txt` (the only hard
  dependency is `cryptography`, used for the encrypted media CDN).
- A WeChat account the user can scan a QR code with.
- Pick a data directory and export it for every command below:
  `ILINK_DATA_DIR=<dir>` (default `./data/`).

## 1. Log in (human scans once)

```bash
python3 ilink.py qrcode        # prints the path of a QR image file
python3 ilink.py login <qrcode-id>
```

Show the QR image to the user and wait for them to scan and confirm in
WeChat. On success the session is saved to `$ILINK_DATA_DIR/session.json`.
That file is a **login credential**: keep it local, never commit it, never
send it anywhere.

## 1.5 Bind the owner (required, before starting any driver)

Binding is a dedicated, time-boxed step. Do NOT start the hook or the
daemon before it completes — a running driver would consume the binding
message as an ordinary turned-away sender. After login, run:

```bash
python3 ilink.py bind            # opens one 600-second binding window
```

The moment it prints `BIND_WAITING:600`, tell the user in your main
chat: **"Deployment is ready — please send the bot any WeChat message
within 10 minutes to bind this account as its owner."** Then wait for
the command to finish:

- `BIND_OK:<id>` — bound. The bot has already sent the new owner a
  four-part welcome (a greeting; what being Owner means; "you can talk
  to me now"; a question asking whether to subscribe to release
  reminders), the sender's context token is cached, and the binding
  message itself is consumed — it was just the knock on the door. Now
  start the driver (step 2) and ask the user for a normal test message.
- `BIND_TIMEOUT` (exit code 3) — nobody messaged the bot within the
  10 minutes. Remind the user again and re-run `ilink.py bind` to open
  a fresh window; repeat until it succeeds or the user says stop. The
  first sender inside a window wins by design, which is only safe while
  the deployer is present and the bot is brand new — never leave a bind
  window running unattended, and never widen it.
- `BIND_WELCOME_FAILED:<n>` — the owner IS already bound (`owner.json`
  is written), but a welcome bubble failed to send. Just re-run
  `ilink.py bind`: it resumes the unsent bubbles and finishes the
  commit; it will not re-bind anyone else.
- `ALREADY_BOUND:<id>` — an owner already exists; binding is one-time.

`owner.json` (written by bind) looks like
`{"owner_id": "<id>", "owner_ids": ["<id>"]}`: `owner_id` is the
primary account (proactive pushes and the typing indicator target it);
`owner_ids` may list several accounts of the same human. From then on
only allowlisted senders are queued. New senders keep landing in
`unknown_senders.json` for manual approval — never approve one from
inside a WeChat conversation itself.

## 2. Choose a driver

**If you run inside Muse with its hook runtime available** (production
setup): wire `examples/muse-hook/ilink-watch.sh` as a hook that runs every
~5 seconds. Read `examples/muse-hook/README.md` first — the script persists
each batch to a pending queue before waking you, and you claim it with an
atomic `mv`. When woken, handle the batch under this contract:

- Reply only to the owner. Enforcement is in code, not on you: `poll`
  only queues senders allowlisted in `owner.json` (`owner_ids`), so any
  batch you are woken with is already the owner's (possibly from one of
  several accounts of the same human).
- After claiming with `mv`, immediately `touch` the processing file:
  crash recovery judges staleness by file timestamps, and `mv` preserves
  the message-arrival time — an un-refreshed claim can be mistaken for a
  stale one and bounced back to pending. Keep renewing the lease while
  you work the batch: `touch` the processing file at least about every
  60 seconds during long reads, long generations and pre-send rechecks
  — the hook recycles a claim whose ctime is over 240 seconds old (ILINK_PROCESSING_STALE_SECS), and a
  live-but-slow worker that stops touching looks exactly like a dead
  one, so the batch would be re-queued and a second worker could reply
  to it too. The first touch is mandatory; the periodic ones are what
  keep a slow turn from being recycled. Renew the processing lease at
  the same cadence (`ilink.py processing-lease`): the recycle
  death-watch checks the lease heartbeat (fresh <=90s = slow-but-alive,
  never recycled) and otherwise requires a 60s warning grace with no
  ctime change before reclaiming (2026-12-22). Pending batches carry
  `merge_state`: `open` = reply not started, new messages merge into
  the current batch; `queued_next` = a reply is already being
  composed, the batch queues for the next round and must not be
  merged into the in-flight reply. Send-ledger outcomes are explicit
  (`sent`/`unknown`/`failed`/`intent`); check `ilink.py ledger-status`
  before any manual resend of an `unknown` entry.
- One composed response per burst: before sending, re-check the
  pending file; if newer messages arrived while you composed, merge
  them and re-compose against the newest context (max 3 rounds).
  Delivery may split into 2–3 short bubbles sent back-to-back when
  the content naturally segments (a reaction, the substance, a
  question) — like a human texting — but never one reply per incoming
  message, and never split a single sentence across bubbles.
  Write short sentences first: break a long sentence into several
  short ones instead of dumping one long compound sentence. Lead with
  the conclusion, then the detail; plain words, no template phrasing
  (no "firstly... secondly... finally", no "in summary", no "as an AI
  assistant"), no canned comfort lines, and don't repeat the previous
  reply's opening or phrasing. Keep the emotional tone continuous
  across turns: don't flip from angry to warm in one turn, let
  negative tones fade slowly, and make transitions gradual. If the
  conversation resumes after a gap (overnight or days), pick it up
  naturally instead of acting as if nothing happened. Complex or
  technical content may keep longer sentences to preserve the logic;
  the short-sentence default never overrides accuracy. Before sending,
  self-check tone, length, word choice, structure, and emotional
  directness — rewrite if any of them feels off.
- Quote context: an entry may carry `quoted_text` (the original message
  being quoted), `quoted_kind`, `quoted_fragment` (start/end characters
  of a selective quote), and `quoted_media_path` (when the quoted
  message is media). Treat "this / that message" as referring to
  `quoted_text`; with only a fragment, go by the fragment; with
  neither, say the original is not visible instead of guessing it.
- Release-reminder subscription (check this BEFORE composing a normal
  reply): the owner's message is a subscription decision, not chat,
  when it is exactly `订阅` / `订阅更新` (subscribe) or `取消订阅`
  (unsubscribe) — run `ilink.py subscribe <owner_id>` /
  `ilink.py unsubscribe <owner_id>` and let the reply BE the short
  confirmation ("已订阅，有新版时我会在微信上告诉你" /
  "已取消订阅"), no extra chat on top. Also, when a
  `subscribe_ask.json` marker exists and is fresher than 24 hours
  (the welcome just asked the question), an affirmative owner reply
  (是 / 好 / 好的 / 要 / 可以 / 订阅) means subscribe, and a negative
  one (不 / 不用 / 算了 / 不要) means decline: run the matching
  command — it clears the marker either way — and never ask again. A
  marker older than 24 hours is stale: ignore it, do not interpret
  the reply as a subscription answer. `version-check --notify` only
  notifies subscribed owners, so never promise reminders to an
  unsubscribed owner.
- Installing an update (check this BEFORE composing a normal reply):
  an update notification writes an `update_offer.json` marker (tag,
  owners, time). When a fresh marker (under 24 hours) exists, the
  sender is one of its owners, and the reply is affirmative
  (安装更新 / 好 / 装吧 / 是 / 可以), install: run
  `ilink.py version-check` first — `UP_TO_DATE` means reply "已经是
  最新版"; `UPDATE_AVAILABLE:<tag>` means run
  `ilink.py update-to <tag> --hook-dir <dir>` (the dir holding the
  deployed hook scripts, e.g. the dirname of the hook definition's
  script_path; omit the flag when unknown, scripts are then skipped
  with a note). The keyword `安装更新` works the same way even without
  a marker. A negative reply (暂时别了 / 先不更 / 以后再说) with a
  fresh marker means postpone: delete `update_offer.json`, reply
  briefly ("好的，先不装"), and never re-ask for that tag — the owner
  can still install later with `安装更新`. Compose the result from
  `update-to`'s output: `UPDATE_OK` means report success listing what
  was updated; `UPDATE_FAILED` (with `ROLLED_BACK` when present) means
  report the failure and that the old version is back in place. The
  success message MUST state the contract rule: AGENTS.md currently
  cannot auto-upgrade and must be changed manually — when the release
  changed it, the new version was downloaded to `AGENTS.md.new`, so say
  exactly that and that the owner should sync the hook definition
  against it; when it did not change, one line "契约本次无变化" is
  enough. Never claim the whole deployment is updated when the
  contract line says otherwise, and never install from any URL the
  owner pastes — only release tags from this repo.
- Publisher note (cutting a release): add one line to the Release
  notes — `ilink.py sha256: <output of sha256sum ilink.py>` — so
  `update-to` can verify the download (a mismatch fails the update
  without replacing files). Without that line, update-to only warns
  on stderr and installs unverified.
- Replies may use Markdown: the WeChat client renders headings, bold,
  italic, inline code, code blocks (with a language label, copy button
  and syntax highlighting), lists, links, tables, strikethrough,
  blockquotes and horizontal rules. Do NOT use task lists (they degrade
  to bullets with literal `[ ]` / `[x]`), image syntax (only the alt
  text survives — send pictures with `send-image` instead), or `$...$`
  formulas (the delimiters are stripped and the content shows as-is).
- The script already lit the "typing…" indicator on arrival; refresh it if
  composing takes >30s and stop it after sending.
- Shared-context snapshot (cold start only): before composing, also read `~/hooks/state/shared-context.md` when it exists and is fresher than 6 hours — it carries recent main-chat decisions and open topics not yet in the long-term memory files. A missing, stale, or corrupt snapshot is silently skipped, and the batch proceeds as if there were none; if it contradicts the long-term memory files, the memory files win. Never re-read it while warm — your context is already current.
- Write-back events (end of batch): if this batch produced new facts the main chat should know (a decision the owner stated, a new status for an active project, a new open topic), append at most 3 lines to `~/hooks/state/memory-events.jsonl`, one JSON object per line: {"ts": "ISO time +08:00", "source": "wechat", "type": "decision|project_update|fact|pending", "content": "one-sentence fact", "ref": "the batch's first message_id", "status": "new"}. Only facts with a source message; no inferences, nothing already in the long-term memory files, no passwords/keys/tokens/codes. Trim the oldest lines when the file passes 200 lines.
- **Stay warm for follow-ups**: after cleanup, run
  `examples/muse-hook/ilink-warm-wait.sh` instead of ending the turn. It
  maintains the warm marker the watch script checks (while its heartbeat
  is fresh the script will not wake a second worker) and prints one
  line: on `NEW_MESSAGES`, loop back and claim the new batch WITHOUT
  re-reading the memory/context files — your context is already current
  (still re-check pending before sending and log the exchange as usual,
  then wait again). On `IDLE_TIMEOUT` (default 1800 quiet seconds) or
  `TOTAL_CAP` (default 60-minute session cap, the context-drift
  guard — a warm worker never re-reads memory/shared-context),
  end the turn quietly.
- Read what the user actually sent: image entries carry a downloaded
  `media_path` — look at the picture; file entries also carry a
  downloaded `media_path` (plus `file_name`) — open and read the
  document (PDF/Office/text/code) and answer from its contents instead
  of claiming you cannot open files. Only say so when the download
  failed (`media_error`) or the format is truly unreadable; video
  contents remain out of reach. For a large file (~50 KB+), send a
  short receipt first ("got your 《name》, it's a big spreadsheet, give
  me a moment"), then sample-read (head + totals/structure) for the
  real reply and deep-read on follow-up questions — and always cite at
  least one detail only a real read could know (a count, a first item,
  a number), never a summary guessed from the file name.
- Never manually retry a failed send; the client already retries once with
  the same client_id.
- Send with an idempotency key: when replying to a batch, pass the
  batch's first message's `message_id` as `--key` to `ilink.py send`
  (e.g. `ilink.py send <to> <ctx> - --key <message_id>`). A repeated
  invocation with the same key prints `SEND_ALREADY_SENT` and does not
  resend — this stops the "two independent invocations, fresh
  client_ids" duplicates that server-side dedupe cannot catch. If the
  reply splits into several bubbles, suffix each bubble's key with its
  bubble number (`<message_id>-1`, `<message_id>-2`, …), or the later
  bubbles will be suppressed as duplicates.
- On `token_expired`, tell the user once that a re-scan is needed.
- The script also runs a closed alert loop (see
  `examples/muse-hook/README.md`): an unfixed expiry is re-reported
  hourly (`token_expired` with `repeat: true`), 10+ minutes of poll
  failures wake you as `poll_failing`, recovery wakes you as
  `recovered`, and a recycled stuck batch adds `stuck_alert` to the
  message payload. Report each in one short line; never "make up" for
  missed reminders.

**Otherwise**: run `python3 daemon.py --echo` to verify the loop. For an
LLM-backed bot, `python3 daemon.py --llm` is a ready-made example handler
for any OpenAI-compatible API (config via `LLM_API_KEY` / `LLM_BASE_URL` /
`LLM_MODEL` env vars); replace it with your own reply logic when you need
more (see `daemon.py`).

- **Hook 与 daemon 二选一，且由共享驱动锁强制执行**（不只靠文档）：两者都会 poll 并处理同一批消息，锁文件是状态目录下的 `ilink-driver.lock`（与 `ilink.py health` 的状态目录一致，两个驱动必须指向同一个状态目录，锁才共享）。先跑起来的驱动赢，后到的安静让路：daemon 常驻持有该锁，启动时若 hook 心跳（`ilink-heartbeat`，hook 每轮都 touch）新鲜则直接拒绝启动（退出码 2）；hook 每轮尝试非阻塞拿同一把锁，拿不到就安静退出，不 touch 心跳、不 poll、不 wake。生产自 2026-12-17 起用常驻 daemon 驱动（`ilink_daemon.py`，systemd 服务 `wechat-ilink-daemon.service`，unit canonical 副本在 `deploy/`）：它循环跑同一套生产轮次逻辑（`examples/muse-hook/ilink-watch.sh`，stub runtime 把 wake 决策落盘 `ilink-wake-request.json`），hook 降为轻量唤醒检查（消费 wake-request 或见 pending 非空才 wake，不 poll）。根因是 hook 触发式轮询曾空档合计 875 分钟/27h；官方架构本就是常驻长轮询。daemon 心跳 `ilink-daemon-heartbeat`（轮次中每 30s、退避睡眠中每 15s 续租，活着时年龄 <~35s），health/watchdog 认它。VM 替换丢 unit 的恢复已前移到 hook 自愈（2026-12-17）：hook 每 ~5s 一轮，daemon 心跳过期 ≥120s 且驱动锁空闲（daemon 已死、hook 兜底轮询中），或 ≥300s 却仍占锁（daemon 挂死），hook 后台从 `deploy/` canonical 副本恢复 unit 并 `reset-failed`+`restart`，尝试节流 300s、只写 poll.log 不 wake——恢复最坏约 2.5 分钟（旧链路只有 15 分钟看门狗 cron、最坏约 25 分钟）；兜底轮询期间消息照常流动。无心跳文件（daemon 模式从未建立）不自愈，有意停桥 touch `ilink-watchdog-off` 或设 `ILINK_DAEMON_SELF_HEAL=0`；看门狗 cron 降为 hook 与 daemon 双死时的兜底。卡死批次回收（processing ctime ≥240s）同样在 hook wake-check 路径跑（与 daemon 轮次共用回收锁），重排最迟约 245s，不等 daemon 下一轮长轮询。daemon unit 必须带 `EnvironmentFile=-/etc/environment`（出口代理+CA 在那里，systemd 不继承 agent 运行时环境；缺了会直连被拦截、每轮 poll SSL WRONG_VERSION_NUMBER 而心跳仍新鲜，2026-12-17 实测），`ilink_daemon.py` 启动时也会 setdefault 补读该文件兜底旧 unit。`daemon.py` 仍只是示例驱动。发送账本的 key 仍是最后一道防线（同跑时多半能兜住重复投递），但锁才是防止双唤醒和白费算力的正门。

## 3. Verify

Ask the user to send the bot a WeChat message. Confirm: it is received, a
single reply goes back, and the typing indicator appears promptly. Also
test a proactive push:

```bash
python3 ilink.py proactive <user_id> -   # text via stdin
```

Any time something seems off, run the self-check before digging through
logs — it covers auth age, a live token probe, queue backlog and the
last poll error, with a 0/1/2 exit code:

```bash
python3 ilink.py health            # add --offline to skip the live probe
```

For an end-to-end check (not just local state), run `ilink.py smoke-test`:
it probes the token live, checks receive/ledger readiness, and — unless
`--no-send` — sends the owner a real test text plus a 1x1 test image
through the production send paths. Exit 0 means every check passed
(SKIP does not fail); anything else prints SMOKE_FAILED with the failed
legs.

## 4. Ongoing behavior

- Approving new senders: ids of turned-away senders collect in
  `unknown_senders.json`. When the user asks — in the main chat, never
  via WeChat — to approve one, list the pending ids with first/last
  seen times and counts, add only the id the user confirms to
  `owner.json`'s `owner_ids`, and remove that entry from
  `unknown_senders.json`. Takes effect on the next poll; no restart.
- Session lifetime is unpredictable: early community reports suggested
  roughly 24h, but in production one login has stayed valid for 3+ days.
  When commands report `TOKEN_EXPIRED` / `NO_TOKEN`, ask the user to
  re-scan. With the hook driver, the script's alert loop handles the
  cadence (first notice, hourly repeats, recovery announcement) — don't
  nag on your own schedule on top of it. `TOKEN_STALE` is different:
  a -14 inside the backoff window, meaning the token may self-heal —
  do NOT ask the user to re-scan; treat it as transient and retry
  later.
- Hook liveness: the watch script touches `ilink-heartbeat` in the
  hook state dir on every run, and `ilink.py watchdog` is the
  dead-man's switch for it — cron `wechat-ilink-watchdog` runs it
  every 15 minutes (`--max-age-mins 10`), kicks the hook once via
  hooks run on a stale sighting, and reports only alert/recovery.
  (This cron was documented but did not exist until 2026-12-17,
  when hook rounds were found to gap 30–114 minutes — 875 idle
  minutes in ~27h — while health said OK because it never checked
  the heartbeat. Health now warns >3min stale, BAD >15min, and
  warns on a poll error <15min old.) If the bridge is intentionally
  stopped, touch `ilink-watchdog-off` in the same dir to silence
  it, and remove the flag when the bridge resumes. A silent bridge
  with a fresh heartbeat is a healthy idle bridge; a silent bridge
  with a stale heartbeat is a dead hook — check the heartbeat
  before assuming anything else. Poll rounds also retry in-round
  (3 attempts) on remote-close, and inbound media download is
  capped at 45s total so one item cannot stall the queue.
- Maintenance (monthly cron `wechat-ilink-monthly-maintenance`):
  `ilink.py prune-media`, `ilink.py rotate-chatlog`, and
  `bridge_state.py approval-prune` (decided/expired approvals >30d).
- Audit bundle (2026-12-17): -14 is judged on code/ret/errcode;
  TOKEN_STALE backs the daemon off 45s, TOKEN_EXPIRED/NO_TOKEN 60s
  (was 300s: post-rescan recovery detection capped at ~1min, and a
  relogin_at newer than exp_since ends the pause immediately),
  and EXPIRED no longer flaps back to STALE. Pending non-empty no
  longer blocks polling — new batches merge into pending with
  occurrence-aware dedupe (processing is never overwritten), typing
  is async + rate-limited (>=10s/user), wake requests are per-kind
  files (`ilink-wake-request-<kind>.json`, alerts first, >24h or
  already-claimed message requests dropped) and same-batch pending
  wakes throttle to one per 120s. Timeouts follow the official
  client (long-poll 35s adopting `longpolling_timeout_ms`, send 15s,
  config/typing 10s); requests carry `bot_agent` + `iLink-App-Id` /
  `iLink-App-ClientVersion`; the daemon calls notifyStart/Stop
  best-effort. Media downloads share a 60s batch budget (over-budget
  items queue as `media_error`), no-key images fall back to plaintext
  download, upload 4xx is not retried. Health/watchdog treat
  err_since>=10m, exp_since, last-successful-poll >15m, pending
  >30m, missing/disabled unit and stale hook wake-check heartbeat
  as BAD (`WATCHDOG_BAD:<kind>:...`); the watchdog cron restarts
  (with `systemctl reset-failed` first) only for heartbeat/unit
  kinds. Sends chunk at 4000 chars with per-chunk `--key` suffixes,
  pace >=0.3s per recipient, and classify -2 prepare-failed
  (tokenless retry, no熔断) vs other -2 (backoff). Seen cap 5000,
  send-ledger TTL 7d, atomic writes fsync, queue entries carry
  `enqueued_at`, re-login clears cached context_token/typing_ticket.
  Protocol 3.x (2026-12-17): `channel_version` is now
  `3.0.0-beta-1` (upstream npm `latest` is still 2.4.10; beta-1 is
  the current generation and docs/protocol.md says the backend
  gates on this version — bump to the stable string when 3.0
  ships, do not stay on beta). Bot-API wire format unchanged.
  Login flow aligned: POST `get_bot_qrcode` with
  `local_token_list` (legacy GET fallback), `need_verifycode`
  substring PIN prompt, `verify_code_blocked` QR refresh,
  `scaned_but_redirect` host switch, `binded_redirect` =
  already-bound success when a local token exists, app-only
  headers on QR-status polls, `ilink_bot_id`/`ilink_user_id`
  saved on login. Deliberately NOT sent: `bot_spam_ticket`
  (real-name other-owner bind) and `bot_spam_business_data`
  (forced PIN) — both opt-in upstream, self-bind omits them.
  Live-verified without a re-scan: getconfig probe + daemon
  long-poll rounds OK on the new version; the PIN/redirect login
  branches are mock-tested only until the next real re-scan.
- Proactive window/quota + dual-channel notify (2026-12-17): Tencent's
  official plugin docs publish NO window/quota numbers (only: echo
  context_token back; -14 pauses 1h). Community clients observe ~24h
  after the owner's last inbound and ~10 consecutive bot bubbles, then
  ret=-2 prepare-failed until the owner writes again (context_token
  itself may live ~48h, so bubble count may bind first). The bridge
  records this passively in `data/push_window.json` (inbound resets,
  every confirmed outbound bubble counts, proactive failures record
  their kind: prepare_failed/minus_two/token_expired/
  no_context_token:…); read it with `ilink.py window-status [--json]`,
  health shows the same line and WARNs on expiring/likely_closed/
  awaiting_inbound. Verification is passive by design — never burn
  quota on probe pushes; an active check rides a real notice, or one
  owner-consented test after >20h idle. Send notices ONLY via
  `bridge_state.py notify --level important|normal --key <id>` (text
  stdin): exit 0 = on WeChat, do not repeat in main chat; exit 4 =
  WeChat failed (important always attempts once — observed numbers
  never suppress it) or normal hit the quota reserve (last 2 bubbles
  kept for important) / closed window: post the same text in main
  chat once, then `fallback-ack <key>`; exit 3 = normal suppressed by
  暂停提醒, no fallback. Failures land in `data/fallback_outbox.json`
  (no message text) — check `fallback-list` when a caller may have
  died mid-fallback; approval --send failures record there too. No
  cached context_token (e.g. right after re-login) now attempts one
  tokenless send instead of refusing locally.
- Token recovery timing (2026-12-17): -14 inside the 1h stale window
  stays silent except ONE `token_stale_warn` wake at 10 minutes
  (prepare to re-scan, main chat only, never WeChat); expiry wakes
  `token_expired` immediately then hourly, payload carries
  action/fallback. After the owner re-scans, `login` prints
  LOGIN_VERIFIED (notifyStart probe, no cursor touch, nothing sent to
  the owner) and LOGIN_NEXT (owner must send any WeChat message to
  reopen the proactive window — re-login cleared the cached
  context_token); daemon recovery detection is then <=~60s + one
  round, and the watch script wakes `recovered` once.
- Chatlog rotation: `ilink.py rotate-chatlog` (monthly cron) archives
  past-month `chatlog.md` lines into `chatlog-YYYY-MM.md` files and
  keeps current-month lines in place. Reading the last 30 lines of
  `chatlog.md` still works after rotation; the archives exist only
  for manual lookup of older months.
- The bot only receives messages sent **to the bot**. It cannot read the
  user's main-account chats, contacts, or Moments; the protocol has no
  such endpoints. Do not promise otherwise.
- Media you send (`send-image` / `send-file` / `proactive-image` /
  `proactive-file`) goes through the encrypted CDN upload implemented in
  `ilink.py`; the protocol traps are documented in its comments.

## 5. Persistent session, commands, approval forwarding (bridge_state.py)

`bridge_state.py` (beside `ilink.py`, same `ILINK_DATA_DIR`) owns local
state only; the protocol stays in `ilink.py`.

- **Persistent session**: `data/sessions/<owner>.json` (atomic, 0600)
  holds recent turn summaries (cap 20), pending topics, the reminder
  switch and last-active time. The hook worker reads it on cold start
  (`session-get`) before shared-context/memory, and updates it at the
  end of each batch (`session-record`, summary via stdin, `--pending`
  for open topics). Cursor/context_token/dedupe/send-ledger persistence
  in `ilink.py` is unchanged.
- **Command layer**: `bridge_state.py command <owner_id>` (text via
  stdin) exact-matches 帮助 / 状态 / 暂停提醒 / 恢复提醒, numbered
  quick replies, and hints on unknown `/`-commands. Typed
  批准 <code> / 拒绝 <code> is still parsed as a **hidden fallback
  only** (owner, 2026-12-17): approval cards and help never display
  it — digits are the only shown approval interaction;
  订阅/取消订阅/安装更新 stay on the existing flow, everything else is
  chat. Only allowlisted owners trigger anything. **Fast path**
  (2026-12-18 latency work): the watch script offers each freshly
  queued batch to `bridge_state.py fastpath <pending_file>` before
  waking a worker — a single text message resolving to a final
  command reply （帮助/状态/暂停/恢复/未知指令提示/审批决定） is
  answered directly in ~1-3s instead of paying an agent cold start
  (measured 73-88s cold, 11-37s warm; send itself ~1.4s median).
  Eligibility is narrow (no processing batch in flight, digits only
  via a quick menu mapping to a command; free-form options and chat
  stay with the worker, queue untouched), the claim is the same
  atomic rename the worker uses, and the send carries the same
  `--key <message_id>` idempotency key, so races cannot double-send.
  Send failure restores the batch for the normal wake path. An
  approval decide additionally drops an `approval_decided`
  wake-request so a worker still reports the outcome to the main
  agent — execution authority remains the approval file the creator
  polls. Expanded 2026-12-18 (owner choice), pure-local only: exact
  订阅/订阅更新/取消订阅 plus the fresh (<24h) subscribe-ask
  window's yes/no run through `ilink.py subscribe|unsubscribe`
  (idempotent) with the standard confirmation reply; questionnaire
  answers get their echo (or malformed hint) directly, and a
  successful echo drops a `questionnaire_answered` wake-request
  carrying answers[] + message_id — the woken worker does the
  targeted follow-up WITHOUT resending the echo and suffixes its
  send key (`<message_id>-followup`), since the echo already used
  `--key <message_id>`. Send failure restores batch + questionnaire.
  安装更新 stays with the worker (installing code is not pure-local).
  Kill switch `ILINK_FASTPATH=0`.
  While pending/processing is non-empty the hook wake-check also
  refreshes the typing indicator (≥10s throttle inside `cmd_typing`)
  so it survives the cold start without worker tool rounds. Pausing reminders
  suppresses only *normal* proactive pushes — check with
  `reminder-gate <owner_id> normal|important` (exit 3 = suppressed);
  important notices (repayment due, gold threshold, Guangzhou weather
  warning, login expiry) always pass. Analysis long forms may end in
  a numbered questionnaire (`questionnaire-set`, §6): digit-string or
  就按默认 answers come back `action="questionnaire"` with an echo
  reply and `answers[]`; questionnaire and quick menu clear each
  other so digits are never ambiguous.
- **Approval forwarding**: for a sensitive operation, the main agent
  runs `bridge_state.py approval-create --send` (summary via stdin,
  `--ttl-mins` default 30). It writes `data/approvals/<code>.json`
  (0600, one-time code) and pushes it to the primary owner via
  `ilink.py proactive`. The owner replies with a digit (1 approve /
  2 reject on the numbered card `## 需要批准 #编号`; synonyms
  批准/拒绝 decide only when exactly one approval is pending);
  poll `approval-status <code>` for the outcome. Timeout, rejection
  and silence all mean do-not-execute; codes are single-use; only the
  allowlisted owner can decide. Protocol limits stand: context_token
  only comes from inbound messages and proactive pushes ride the ~24h
  activation window — when `--send` reports `"sent": false`, fall back
  to main-chat approval and say so. The code stays valid after a failed
  push, so before executing on a main-chat approval, re-check
  `approval-status` — never execute twice via both paths. Wrong-code
  guessing is throttled (10 failures / 10 min locks deciding).

## 6. Display & interaction design (WeChat text format system, 2026-12-17)

Redesigned from official docs + community projects after seven
rejected rounds (full review:
`workspace/your_files/wechat-layout-design/微信文本格式复盘与重设计.md`).
**Image cards are owner-rejected — never send analysis/important
notices as images.** Mockups must never be used for format
confirmation; real-device screenshots only.

Protocol facts (checked): 7 bot endpoints, no edit/recall/button/
callback/card/menu; text is one string, Markdown rendering is
client-side. Safe MD subset (from the official plugin's outbound
filter): H1-H4, **bold**, ~~strikethrough~~, `inline code`, code
fences, tables, blockquotes, `---`, unordered lists. Stripped:
H5/H6, italics wrapping CJK, MD image syntax. Links/ordered lists
have no official guarantee (hand-number reasons: `**1. point**`).

Principles:

- **Outbound cleaning is deterministic**: `md_format.clean_markdown`
  runs on every text send (`ilink.py` send path); templates also
  stay inside the safe subset. Fences pass through byte-exact.
- **Single bubble preferred**: <=4000 chars never split; above,
  `bridge_state.py split` splits at paragraph/line/sentence
  boundaries, tables split by rows repeating the header, fences
  never split internally, chunks carry `(i/n)`.
- **Conclusion first line** (notification preview); layering only
  from `##` sections + bold lead-ins + blank lines. No card
  pretence — the protocol has none.
- **Simple and readable** (owner 2026-12-17, one notch down from
  the format above, not a redesign): short paragraphs, few
  sections (analysis keeps only the sections it needs, never
  padded), key points as line-leading `· ` one per line, lists
  only when needed, fewer emoji (anchors kept but sparser),
  fewer tables (only genuine data comparison). Do not stack
  format for its own sake.
- **Approved summary layout** (owner 2026-12-18, "这个就完美了，
  一定要记住这个排版。写进去" — supersedes the sparser-emoji
  note above for multi-topic summaries/roundups): content the
  owner needs is NOT trimmed away; the fault was cramming, not
  volume, and grey inline-code background is fine. Open the
  layout up: one emoji + `##` heading per category
  (e.g. `## 💳 还款`, `## 🌦️ 天气`, `## 👶 宝宝`), every
  `· ` point on its own line with a BLANK LINE between points
  (not just between sections), short plain-language notes as
  their own spaced paragraphs, `---` before the closing
  question. Make good use of line breaks and emoji as category
  anchors. Never pile all content together with no hierarchy
  or breathing room.
- Quote block = conclusion/alert only (max one); `---` separates
  body from the options zone; strikethrough = old value; inline
  code = short numbers/ids; fences only for copyable content.
- **Emoji/symbols, restrained interspersion** (owner 2026-12-17,
  sparser after the simple-and-readable tweak): anchors only
  where they carry type/status meaning — important one type icon
  (💳🌦️🪙⚠️) + `> 需要你做`; approval `## 🔐 需要批准 #编号`,
  receipts ✅/✖️; status `## 🟢 状态`. No per-section icons, no
  questionnaire/help icon.
  Direction symbols ▲▼→ beside indicator values. Options zone
  (owner 2026-12-17): keycap emoji digits replace the plain
  serial numbers, bold labels, ONE OPTION PER LINE, never
  squeezed inline — `👉 回数字选择` lead line, then
  `**1️⃣ …**` / `**2️⃣ …**` each on its own line; the owner
  still replies a plain digit / digit string. Line breaks:
  blank line between sections, `---` before the options zone,
  questionnaire question line then its options each on its own
  line, blank line between questionnaire items (single `\n`
  is a line break in this client, `\n\n` a section gap). Ordinary chat almost none (max one,
  only when natural). Never per-paragraph emoji, never stacked.
- Digits are accepted only in an explicit selection state
  (live menu/questionnaire/approval); ordinary replies carry no
  digit menu; expired menu -> bare digit is chat again.
- Chinese keyword entry （帮助/状态/暂停提醒/恢复提醒）; typing
  indicator instead of progress bubbles; errors in plain words:
  what happened, whether it is the owner's side, next step.

Five forms (templates in `bridge_state.py`, CLI `render ...`):

- **Ordinary chat**: no template, natural short paragraphs,
  conclusion first, key points as `· ` lines when listing, no
  digit menu.
- **Analysis long form** (`render analysis` JSON spec ->
  `{"text","bubbles"}`): conclusion two paragraphs (2nd wholly
  bold) -> `## 一、关键指标` `· ` key-value lines (inline-code
  values, strikethrough old values) -> `## 二、近期走势` 2-col
  table (data comparison, the one default table) + one read
  sentence -> `## 三、为什么` `· ` hand-numbered bold reasons ->
  `## 四、接下来看什么` scenario `· ` lines (no table) ->
  `## 五、判断` `· ` **短期/中期/长期** + quote-block risk ->
  `---` questionnaire/options. Sources as short parenthetical
  notes; no per-section emoji; <=6 sections, fewer when the
  content does not need them.
- **Important notice** (`render important`): bold conclusion first
  line (<=1 type icon), <=5 `· ` key-value lines,
  `> 需要你做：...`, `---` + <=3 digit options.
- **Approval**: `## 🔐 需要批准 #编号` -> 操作/有效至 key-value lines ->
  quote timeout rule -> `---` -> `👉 回数字选择` + `**1️⃣ 批准**` /
  `**2️⃣ 拒绝**` each on its own line. Digits only
  displayed, no whole-line code block; synonyms 批准/拒绝 accepted
  when exactly one approval is pending (ambiguous -> never decide,
  ask for the digit on the card); timeout/silence/unrecognised =
  reject; receipt carries the number.
- **Status/help**: `## 🟢 状态` / `## 帮助` `· ` key-value lines ->
  `---` -> related digit options.

Questionnaire: <=3 questions, question line bold with a Chinese
ordinal (`**一、…？**` — never Arabic, which on device read as the
same numbering system as the keycap options and the digit-string
answer; owner screenshot 2026-12-17), options keycap+bold one per
line indented one full-width space under their question
(`　**1️⃣ …（默认）**` / `　**2️⃣ …**`), blank line between
questions, defaults marked （默认）, reply instruction on its own
line under the `**确认方向**` head (never appended to it — it
wrapped mid-phrase), reply a digit string or 就按默认； set it
with `questionnaire-set` BEFORE promising digits; echo reply +
`answers[]` come back from the command layer. Questionnaire and
quick menu clear each other.

Anti-patterns (rejected on-device, keep out): image cards,
mockup-confirmed formats, compressing analysis into lists,
code-block data cards, blockquote cards, per-paragraph emoji,
default scenario tables, format
stacking, inline-squeezed options, three-bubble section
splitting, promising tappable elements, recording owner
confirmation of a mockup as confirmation of the real rendering.
(Per-category emoji headings in multi-topic summaries were
explicitly approved by the owner 2026-12-18 — see Approved
summary layout above; cramming content together without blank
lines is the rejected pattern.)

### Click interaction: not in the protocol (checked 2026-12-17)

iLink `sendmessage` has no button/card/menu/quick-reply item type and
no click-callback inbound event. Evidence: official
`@tencent-weixin/openclaw-weixin` latest 2.4.10 and beta 3.0.0-beta-1
`src/api/types.ts` `MessageItemType` is only TEXT/IMAGE/VOICE/FILE/
VIDEO/TOOL_CALL_START(11)/TOOL_CALL_RESULT(12); no button/callback
types anywhere in either package. The new WeChat version added
Markdown rendering, not button callbacks. Do not invent protocol
fields, and do not present numbered options as tappable.

Closest alternative, implemented: **numbered quick replies** and the
**numbered questionnaire** (§6). Cards end with an options zone
(`👉 回数字选择` lead, then keycap+bold options one per line);
the owner replies a single digit (or a
digit string for a questionnaire) within 30 minutes. The menu is stored in the session
(`quick_menu`, expiry) by `bridge_state.py`; a bare digit with no
live menu stays ordinary chat, strangers trigger nothing, and
approval digits dispatch to the same one-time-code decide path
(single-use, timeout defaults to no). Typed 批准/拒绝 <code> parsing
remains as a hidden fallback only and is never shown on cards/help;
other typed commands （帮助/状态/暂停提醒/恢复提醒） remain supported.
If Tencent ever adds a button item type, swap the
options zone for real buttons behind the same menu state.
