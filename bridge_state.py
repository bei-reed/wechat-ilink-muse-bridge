#!/usr/bin/env python3
"""Persistent session, command layer and approval forwarding for the bridge.

Sits beside ilink.py and never touches the protocol: ilink.py keeps owning
poll/commit/send/proactive, this module owns three pieces of local state
under $ILINK_DATA_DIR (default ./data):

  sessions/<owner>.json   per-owner session: recent turn summaries, open
                          topics, reminder switch, last-active time.
                          Atomic write, mode 0600, capped history.
  approvals/<code>.json   one pending sensitive-operation approval each:
                          summary, created/expires, one-time code, status
                          pending|approved|rejected|expired. Timeout,
                          rejection and silence all mean "do not execute".

CLI (all state commands print one JSON object unless noted):
  bridge_state.py session-get <owner_id>
  bridge_state.py session-record <owner_id> [--pending <text>]   # summary via stdin
  bridge_state.py command <owner_id>                             # message text via stdin
      -> {"handled": bool, "reply": str|null, ...}
      Handles exactly: 帮助 / 状态 / 暂停提醒 / 恢复提醒, numbered
      quick replies (approval cards: 1 approve / 2 reject), plus a
      friendly hint for unknown
      command-like input (leading / or 指令). Typed 批准 <code> /
      拒绝 <code> is still parsed as a hidden fallback only — owner
      asked 2026-12-17 that cards/help never display it; digits are
      the only shown approval interaction. 订阅/取消订阅/安装更新
      stay with the existing ilink.py flow (handled=false).
      Only allowlisted owners (data/owner.json) can trigger anything;
      anyone else gets handled=false and no state change.
  bridge_state.py menu-set <owner_id>   # JSON list of option intents via stdin
      Sets the numbered quick-reply menu (30 min) for a reply the
      worker is about to send (e.g. analysis expansion options).
      Options are full intent strings; when the owner replies a
      digit, `command` returns handled=false, reason="quick_option",
      option=<intent> for non-command options, so the worker answers
      that intent. Only promise digits after menu-set succeeds.
  bridge_state.py questionnaire-set <owner_id>  # JSON questions via stdin
      Sets the numbered questionnaire (<=3 questions, defaults
      marked, 30 min) for an analysis long form's 六、确认方向.
      Clears any quick menu (one live menu). Owner replies a digit
      string or 就按默认; `command` echoes the selection back with
      action="questionnaire" and answers[].
  bridge_state.py reminder-gate <owner_id> <normal|important>
      exit 0 = may send, exit 3 = suppressed. Pausing reminders only
      suppresses "normal" proactive pushes; "important" (repayment due,
      gold threshold, Guangzhou weather warning, login expiry) always
      passes.
  bridge_state.py approval-create [--ttl-mins N] [--send]        # summary via stdin
      Creates a pending approval and prints {"code", "expires_at", ...}.
      --send also pushes it to the primary owner via ilink.py proactive
      (cached context_token; the ~24h activation window applies — on
      failure prints "sent": false and the caller must fall back to
      main-chat approval).
  bridge_state.py notify --level important|normal --key <id>  # text via stdin
      The one entry point for proactive notices (dual-channel, no
      double-send): tries WeChat once via ilink.py proactive with an
      idempotency key. Exit 0 + {"sent": true} = delivered on WeChat,
      do NOT repeat in main chat. Exit 4 + {"sent": false,
      "fallback": "main_chat", ...} = WeChat failed (or, for normal
      level, the observed quota reserve/window says don't burn a
      bubble): caller posts the same text in main chat once, then
      runs fallback-ack <key>. Exit 3 = normal reminder suppressed by
      the pause switch (no fallback: pausing means pausing).
      Important level ignores the pause switch and the quota reserve
      and always attempts WeChat once — the ~24h/~10 window numbers
      are community-observed, not official, so they never suppress an
      important notice; only an actual send failure falls back.
  bridge_state.py fallback-list          # unacked main-chat fallbacks
  bridge_state.py fallback-ack <key>     # main chat posted it; clear it
  bridge_state.py approval-status <code>
      -> {"status": pending|approved|rejected|expired|unknown, ...}
      Lazy expiry: a pending approval past its deadline reads expired
      and can never be decided afterwards. Codes are single-use.

No tokens or credentials are read or printed here; owner.json only
supplies the allowlist ids.
"""
import contextlib
import fcntl
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get("ILINK_DATA_DIR", os.path.join(HERE, "data"))
SESSIONS_DIR = os.path.join(DATA, "sessions")
APPROVALS_DIR = os.path.join(DATA, "approvals")
TURN_CAP = 20
PENDING_CAP = 10
CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no 0/O/1/I/L lookalikes
# --- Display templates: WeChat text format system (2026-12-17) -----
# Owner rejected image cards; format redesigned from official docs
# + community projects (workspace/your_files/wechat-layout-design/
# 微信文本格式复盘与重设计.md §4). Principles: safe MD subset only
# (H1-H4/bold/strikethrough/inline code/fence/table/quote/---/
# bullets) with deterministic outbound cleaning in md_format.py;
# single bubble preferred (<=4000 chars, split only above at
# logical boundaries); conclusion first line; layering from ##
# sections + bold lead-ins + blank lines only — no card pretence.
# Quote block = conclusion/alert only, --- separates the options
# zone, strikethrough marks old values, inline code marks short
# numbers, fences only for copyable content. Digits accepted only
# in an explicit selection state (menu/questionnaire/approval);
# ordinary replies carry no digit menu. Approval: numbered card,
# digits only displayed, synonyms 批准/拒绝 accepted, timeout /
# silence / unrecognised = reject. Anti-patterns: image cards
# (owner-rejected), mockup-based confirmation, code-block data
# cards, per-paragraph emoji, inline-squeezed options, promising
# tappable elements (protocol has no button/callback).
# Emoji/symbols (owner 2026-12-17): restrained interspersion,
# sparser after the simple-and-readable tweak — anchors only where
# they carry type/status meaning (💳🌦️🪙⚠️ important type, 🔐
# approval, 🟢 status, ✅/✖️ receipts), direction symbols ▲▼→
# beside values, 👉 heading the options zone. No per-section
# icons. Ordinary chat almost none. Never per-paragraph emoji.
# Options (owner 2026-12-17): keycap emoji digits replace the
# plain serial numbers, bold labels, ONE OPTION PER LINE (never
# squeezed inline with · separators):
#   👉 回数字选择
#   **1️⃣ 批准**
#   **2️⃣ 拒绝**
# Simple & readable (owner 2026-12-17, one notch down, not a
# redesign): conclusion first, short paragraphs, few sections
# (analysis keeps only needed ones), key points as line-leading
# "· " one per line, lists only when needed, fewer emoji (anchors
# kept but sparser: no per-section icons), fewer tables (only
# genuine data comparison, e.g. the 2-col trend table; scenarios
# are "·" lines). Keycap options one per line and approval
# digits-only stay as before.
# Line breaks (owner 2026-12-17): blank line between sections,
# --- before the options zone, question line then its options
# each on its own line, blank line between questionnaire items.
# Single \n = line break in this client (Markwon renders it);
# \n\n = paragraph/section gap. The owner still replies a plain
# digit / digit string.

def _md_escape(text):
    t = str(text or "").replace("`", "'").replace("*", "＊") \
        .replace("|", "/").strip()
    return re.sub(r"^[#>]+\s*", "", t)


_KEYCAPS = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣"]


def _keycap(n):
    return _KEYCAPS[n - 1] if 1 <= n <= len(_KEYCAPS) else str(n)


def _options_lines(items):
    """Options zone: 👉 lead line, then ONE option per line as
    bold keycap buttons (reply a plain digit):
    👉 回数字选择
    **1️⃣ …**
    **2️⃣ …**"""
    lines = ["👉 回数字选择"]
    lines += [f"**{_keycap(i)} {_md_escape(item)}**"
              for i, item in enumerate(items, 1)]
    return "\n".join(lines)


def _point(line):
    """Key point line: line-leading "· ", one point per line."""
    t = str(line).strip()
    return t if t.startswith("· ") else f"· {t}"


def render_help():
    return (
        "## 帮助\n"
        "直接发消息就能聊天。\n"
        "· **状态**：在线、提醒与待批\n"
        "· **暂停提醒 / 恢复提醒**：普通提醒开关\n"
        "· **订阅 / 取消订阅 / 安装更新**：更新相关\n"
        "· 审批卡回数字批准 / 拒绝，重要通知不受暂停影响\n"
        "---\n"
        + _options_lines(["状态", "暂停提醒", "恢复提醒"])
    )


COMMANDS_HELP = render_help()


def render_status(paused, pending_count, last_active):
    toggle = "恢复提醒" if paused else "暂停提醒"
    active = (last_active or "")[5:16].replace("T", " ") or "暂无记录"
    return (
        "## 🟢 状态\n"
        "· **在线**：正常\n"
        f"· **普通提醒**：{'已暂停（重要仍发）' if paused else '开启'}\n"
        f"· **待批操作**：{pending_count} 条\n"
        f"· **上次活跃**：{active}\n"
        "---\n"
        + _options_lines(["帮助", toggle])
    )


def render_approval_request(a, example=False):
    code = a.get("code", "")
    head = f"## 🔐 需要批准 #{code}" + ("（示例）" if example else "")
    return (
        f"{head}\n"
        f"· **操作**：{_md_escape(a['summary'])}\n"
        f"· **有效至**：{a['expires_at'][5:16].replace('T', ' ')}\n"
        "> 超时、拒绝或不回复，都不会执行。\n"
        "---\n"
        + _options_lines(["批准", "拒绝"])
    )


def render_approval_receipt(approved, summary, code=None):
    tag = f" #{code}" if code else ""
    if approved:
        return f"**✅ 已批准{tag}**\n{_md_escape(summary)}\n执行完我会回报。"
    return f"**✖️ 已拒绝{tag}**\n{_md_escape(summary)}\n不会执行。"


def render_important(kind, title, lines, copyable=None, action=None,
                     options=None):
    """Important notice: bold conclusion first line (notification
    preview), <=5 key-value lines, quote block for 需要你做, ---
    then <=3 digit options. kind: repayment|weather|gold|login|alert."""
    icons = {"repayment": "💳", "weather": "🌦️", "gold": "🪙",
             "login": "⚠️", "alert": "⚠️"}
    icon = icons.get(kind, "")
    head = f"**{icon} {_md_escape(title)}**" if icon else f"**{_md_escape(title)}**"
    body = [_point(x) for x in (lines or []) if x][:5]
    parts = [head] + body
    if action:
        parts.append(f"> 需要你做：{action}")
    if copyable:
        parts.append(f"```\n{copyable}\n```")
    if options:
        parts.append("---\n" + _options_lines(list(options)[:3]))
    return "\n".join(parts)


def render_alert(title, detail, action=None):
    parts = [f"**⚠️ {_md_escape(title)}**", _md_escape(detail)]
    if action:
        parts.append(f"> 需要你做：{action}")
    return "\n".join(parts)


def _section(num, title):
    # No per-section emoji (owner 2026-12-17: fewer emoji); the
    # Chinese ordinal + bold lead-ins carry the hierarchy.
    return f"## {num}、{_md_escape(title)[:10]}"


def render_questionnaire(questions):
    """Numbered questionnaire, one option per line:
    **确认方向**
    回数字串，如 121；或回「就按默认」

    **一、目的？**
    　**1️⃣ 了解走势（默认）**
    　**2️⃣ 准备买入**

    **二、周期？**
    ...
    Question ordinals are Chinese numerals, never Arabic: on
    device (owner screenshot 2026-12-17) "1." question numbers
    flush-left above "1️⃣" options read as the same numbering
    system as the digit-string answer and confused the mapping.
    Options indent one full-width space to group under their
    question; the reply instruction gets its own line so it
    cannot wrap mid-phrase. Caller must questionnaire-set
    before promising digit answers."""
    ordinals = ["一", "二", "三"]
    blocks = ["**确认方向**\n回数字串，如 121；或回「就按默认」"]
    for i, item in enumerate((questions or [])[:3], 1):
        opts = [str(o) for o in (item.get("options") or [])][:4]
        try:
            default = int(item.get("default", 1))
        except (TypeError, ValueError):
            default = 1
        default = min(max(default, 1), max(len(opts), 1))
        lines = [f"**{ordinals[i - 1]}、{_md_escape(item.get('q', ''))}**"]
        lines += [
            f"　**{_keycap(j)} {_md_escape(o)}"
            + ("（默认）" if j == default else "") + "**"
            for j, o in enumerate(opts, 1)]
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def render_analysis(spec):
    """Analysis long form, single bubble (design §4.2/§4.3):
    conclusion two paragraphs -> 一、关键指标 key-value lines
    (inline-code values, strikethrough old values) -> 二、近期走势
    2-col table + read sentence -> 三、为什么 hand-numbered bold
    reasons as "·" lines -> 四、接下来看什么 scenario "·" lines
    (no default table; tables only for data comparison) ->
    五、判断 short/mid/long "·" lines + quote risk ->
    --- questionnaire/options. spec keys: intro, conclusion,
    indicators[{label,value,change,note,old}], trend{title,headers,
    rows,note}, reasons_title, reasons[{point,text}], outlook_title,
    scenarios[{name,shows,watch}], judgment{short,mid,long,risk},
    questionnaire, options."""
    spec = spec or {}
    parts = []
    head = []
    if spec.get("intro"):
        head.append(_md_escape(spec["intro"]))
    if spec.get("conclusion"):
        head.append(f"**{_md_escape(spec['conclusion'])}**")
    if head:
        parts.append("\n".join(head))
    indicators = (spec.get("indicators") or [])[:4]
    if indicators:
        lines = [_section("一", "关键指标")]
        for ind in indicators:
            line = f"**{_md_escape(ind.get('label',''))}**：`{_md_escape(ind.get('value',''))}`"
            extra = []
            if ind.get("change"):
                change = _md_escape(ind["change"])
                arrow = "▼" if re.search(r"[-−]\d[\d.]*%", change) else \
                    "▲" if re.search(r"\+\d[\d.]*%", change) else "→"
                extra.append(f"{arrow} {change}")
            if ind.get("note"):
                extra.append(_md_escape(ind["note"]))
            if extra:
                line += "（" + "，".join(extra) + "）"
            if ind.get("old"):
                line += f"，旧值 ~~{_md_escape(ind['old'])}~~"
            lines.append(_point(line))
        parts.append("\n".join(lines))
    trend = spec.get("trend") or {}
    if trend.get("rows"):
        headers = [str(h) for h in (trend.get("headers") or ["日期", "数值"])][:2]
        lines = [_section("二", trend.get("title") or "近期走势"),
                 f"| {headers[0]} | {headers[1]} |", "|---|---|"]
        for row in trend["rows"][:7]:
            cells = [str(c).replace("|", "/") for c in list(row)[:2]]
            while len(cells) < 2:
                cells.append("")
            lines.append(f"| {cells[0]} | {cells[1]} |")
        if trend.get("note"):
            lines.append("")
            lines.append(_md_escape(trend["note"]))
        parts.append("\n".join(lines))
    reasons = (spec.get("reasons") or [])[:4]
    if reasons:
        lines = [_section("三", spec.get("reasons_title") or "为什么")]
        for i, r in enumerate(reasons, 1):
            lines.append(_point(f"**{i}. {_md_escape(r.get('point',''))}**：{_md_escape(r.get('text',''))}"))
        parts.append("\n".join(lines))
    scenarios = (spec.get("scenarios") or [])[:3]
    if scenarios:
        lines = [_section("四", spec.get("outlook_title") or "接下来看什么")]
        # Fewer tables (owner 2026-12-17): scenarios are "·"
        # lines; tables only for genuine data comparison.
        for sc in scenarios:
            lines.append(_point(f"**{_md_escape(sc.get('name',''))}**："
                                f"{_md_escape(sc.get('shows',''))}；看{_md_escape(sc.get('watch',''))}"))
        parts.append("\n".join(lines))
    judgment = spec.get("judgment") or {}
    if any(judgment.get(k) for k in ("short", "mid", "long")):
        lines = [_section("五", "判断")]
        for label, key in (("短期", "short"), ("中期", "mid"), ("长期", "long")):
            if judgment.get(key):
                lines.append(_point(f"**{label}**：{_md_escape(judgment[key])}"))
        if judgment.get("risk"):
            lines.append("")
            lines.append(f"> {_md_escape(judgment['risk'])}")
        parts.append("\n".join(lines))
    if spec.get("questionnaire"):
        parts.append("---\n" + render_questionnaire(spec["questionnaire"]))
    elif spec.get("options"):
        parts.append("---\n" + _options_lines(spec["options"][:3]))
    return "\n\n".join(parts)


def render_analysis_bubbles(spec):
    """Compat: analysis is single-bubble now; split only >4000."""
    from md_format import split_message as _split
    return _split(render_analysis(spec))


def split_message(text, limit=4000):
    """Single bubble <=4000; above, logical-boundary split."""
    from md_format import split_message as _split
    return _split(text, limit)


def _now():
    return int(time.time())


def _iso(ts):
    from datetime import datetime, timedelta, timezone
    return datetime.fromtimestamp(
        ts, timezone(timedelta(hours=8))).strftime("%Y-%m-%dT%H:%M:%S+08:00")


def _atomic_write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp-{os.getpid()}-{secrets.token_hex(4)}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    with contextlib.suppress(OSError):
        dfd = os.open(os.path.dirname(path), os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)


@contextlib.contextmanager
def _state_lock():
    """Serialize load-modify-write across worker/main-agent processes."""
    os.makedirs(DATA, exist_ok=True)
    fd = os.open(os.path.join(DATA, ".bridge_state.lock"),
                 os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else (default or {})
    except Exception:
        return default or {}


def owner_ids():
    data = _read_json(os.path.join(DATA, "owner.json"))
    ids = [str(i) for i in (data.get("owner_ids") or []) if i]
    if data.get("owner_id"):
        ids.append(str(data["owner_id"]))
    return set(ids)


def primary_owner():
    data = _read_json(os.path.join(DATA, "owner.json"))
    if data.get("owner_id"):
        return str(data["owner_id"])
    ids = data.get("owner_ids") or []
    return str(ids[0]) if ids else None


# --- persistent session -------------------------------------------------

def _session_path(owner_id):
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", str(owner_id))
    if safe != str(owner_id):  # avoid collisions after sanitising
        safe += "-" + hashlib.sha256(str(owner_id).encode()).hexdigest()[:8]
    return os.path.join(SESSIONS_DIR, safe + ".json")


def load_session(owner_id):
    path = _session_path(owner_id)
    s = _read_json(path)
    corrupt = os.path.exists(path) and not s
    if not isinstance(s.get("turns"), list):
        corrupt = corrupt or "turns" in s
        s["turns"] = []
    s["turns"] = [t for t in s["turns"] if isinstance(t, dict)][-TURN_CAP:]
    if not isinstance(s.get("pending_topics"), list):
        corrupt = corrupt or "pending_topics" in s
        s["pending_topics"] = []
    s["pending_topics"] = [str(t) for t in s["pending_topics"]][-PENDING_CAP:]
    if not isinstance(s.get("reminders_paused"), bool):
        s["reminders_paused"] = False
    s["owner_id"] = str(owner_id)
    s.setdefault("last_active_at", None)
    if corrupt:
        s["_corrupt_backup_pending"] = True
    return s


def save_session(session):
    session = dict(session)
    path = _session_path(session["owner_id"])
    if session.pop("_corrupt_backup_pending", False) and os.path.exists(path):
        with contextlib.suppress(OSError):
            os.replace(path, f"{path}.corrupt-{_now()}-{secrets.token_hex(3)}")
    session["updated_at"] = _iso(_now())
    _atomic_write_json(path, session)
    return session


def record_turn(owner_id, summary, pending=None):
    with _state_lock():
        return _record_turn_locked(owner_id, summary, pending)


def _record_turn_locked(owner_id, summary, pending=None):
    s = load_session(owner_id)
    summary = (summary or "").strip()
    if summary:
        s["turns"].append({"at": _iso(_now()), "summary": summary[:500]})
        s["turns"] = s["turns"][-TURN_CAP:]
    if pending:
        for topic in pending:
            topic = topic.strip()
            if topic and topic not in s["pending_topics"]:
                s["pending_topics"].append(topic[:200])
        s["pending_topics"] = s["pending_topics"][-PENDING_CAP:]
    s["last_active_at"] = _iso(_now())
    return save_session(s)


# --- quick-number replies (click alternative) ---------------------------
# iLink has no button/card/callback item type (official plugin latest
# 2.4.10 and beta 3.0.0-beta-1 MessageItemType: TEXT/IMAGE/VOICE/FILE/
# VIDEO/TOOL_CALL_START/TOOL_CALL_RESULT only), so the closest
# interaction is a numbered menu: the card ends with one inline
# options zone (👉 lead + one keycap option per line); owner
# replies a single digit. The menu lives in the session with an expiry;
# a bare digit with no live menu stays ordinary chat. Approval menus
# map to the same one-time-code decide path. Typed 批准/拒绝 <code>
# parsing stays as a hidden fallback (e.g. push failed so no menu was
# set) but is never displayed on cards or in help.

QUICK_MENU_TTL = 1800


def set_quick_menu(owner_id, options):
    """options: list of command strings; digit i+1 dispatches options[i]."""
    with _state_lock():
        s = load_session(owner_id)
        s["quick_menu"] = {"options": [str(o) for o in options][:9],
                           "expires_ts": _now() + QUICK_MENU_TTL}
        s.pop("questionnaire", None)  # one live menu at a time
        s["last_active_at"] = _iso(_now())
        save_session(s)


def _pop_quick_menu(owner_id):
    with _state_lock():
        s = load_session(owner_id)
        menu = s.pop("quick_menu", None)
        save_session(s)
    if not isinstance(menu, dict):
        return None
    try:
        if _now() > int(menu.get("expires_ts", 0)):
            return None
    except (TypeError, ValueError):
        return None
    opts = menu.get("options")
    return opts if isinstance(opts, list) and opts else None


# --- questionnaire (ChatGPT single-choice card -> numbered reply) -----
# Stored in the session like quick_menu, same 30-min TTL. Setting a
# questionnaire clears quick_menu and vice versa: digits must never
# be ambiguous. The owner replies a digit string ("1 2 1" / "121" /
# "1,2,1") or 就按默认; the command layer echoes the selection back
# (handled=true, action="questionnaire", answers=[...]) and the
# worker continues from the echoed choice. A malformed digit string
# gets a format hint and the questionnaire stays live; any other
# message abandons it (cleared, then handled normally).

def _clean_questions(questions):
    out = []
    for item in (questions or [])[:3]:
        if not isinstance(item, dict):
            continue
        opts = [str(o).strip() for o in (item.get("options") or [])
                if str(o).strip()][:4]
        if not opts:
            continue
        try:
            default = int(item.get("default", 1))
        except (TypeError, ValueError):
            default = 1
        out.append({"q": str(item.get("q", "")).strip()[:60],
                    "options": opts,
                    "default": min(max(default, 1), len(opts))})
    return out


def set_questionnaire(owner_id, questions):
    questions = _clean_questions(questions)
    if not questions:
        return []
    with _state_lock():
        s = load_session(owner_id)
        s["questionnaire"] = {"questions": questions,
                              "expires_ts": _now() + QUICK_MENU_TTL}
        s.pop("quick_menu", None)  # one live menu at a time
        s["last_active_at"] = _iso(_now())
        save_session(s)
    return questions


def _live_questionnaire(owner_id):
    s = load_session(owner_id)
    q = s.get("questionnaire")
    if not isinstance(q, dict):
        return None
    try:
        if _now() > int(q.get("expires_ts", 0)):
            return None
    except (TypeError, ValueError):
        return None
    questions = _clean_questions(q.get("questions"))
    return questions or None


def _clear_questionnaire(owner_id):
    with _state_lock():
        s = load_session(owner_id)
        if s.pop("questionnaire", None) is not None:
            save_session(s)


def _questionnaire_echo(questions, picks):
    lines = ["**已按这个方向**"]
    answers = []
    for item, pick in zip(questions, picks):
        chosen = item["options"][pick - 1]
        answers.append({"q": item["q"], "choice": chosen, "index": pick})
        lines.append(f"**{_md_escape(item['q'])}**：{_md_escape(chosen)}")
    return "\n".join(lines), answers


def _handle_questionnaire(owner_id, text, questions):
    """Returns a result dict, or None if text is not an answer
    (questionnaire then abandoned by the caller)."""
    if text in ("就按默认", "按默认", "默认"):
        picks = [q["default"] for q in questions]
    else:
        digits = re.sub(r"[\s,，、·/-]", "", text)
        if not digits.isdigit():
            return None
        picks = [int(d) for d in digits]
        if len(picks) != len(questions) or any(
                p < 1 or p > len(q["options"])
                for p, q in zip(picks, questions)):
            example = " ".join(str(q["default"]) for q in questions)
            return {"handled": True, "action": "questionnaire_retry",
                    "reply": f"没对上：要回 {len(questions)} 个数字，如 {example}，或回「就按默认」。"}
    _clear_questionnaire(owner_id)
    reply, answers = _questionnaire_echo(questions, picks)
    record_turn(owner_id, "问卷选择：" + "；".join(
        f"{a['q']}={a['choice']}" for a in answers))
    return {"handled": True, "action": "questionnaire",
            "reply": reply, "answers": answers}


# --- approvals ----------------------------------------------------------

def _approval_path(code):
    return os.path.join(APPROVALS_DIR, re.sub(r"[^A-Za-z0-9]", "", code) + ".json")


def _load_approval(code):
    a = _read_json(_approval_path(code))
    if not a or a.get("status") not in ("pending", "approved",
                                         "rejected", "expired"):
        return None  # corrupt/unknown state never executes
    try:
        expires_ts = int(a.get("expires_ts", 0))
    except (TypeError, ValueError):
        expires_ts = 0
    if a["status"] == "pending" and _now() > expires_ts:
        a["status"] = "expired"
        a["decided_at"] = _iso(_now())
        _atomic_write_json(_approval_path(code), a)
    return a


def create_approval(summary, ttl_mins=30):
    ttl_mins = min(max(int(ttl_mins), 1), 1440)
    os.makedirs(APPROVALS_DIR, exist_ok=True)
    now = _now()
    for _ in range(50):
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(6))
        a = {
            "code": code,
            "summary": (summary or "").strip()[:1000],
            "status": "pending",
            "created_at": _iso(now),
            "expires_at": _iso(now + ttl_mins * 60),
            "expires_ts": now + ttl_mins * 60,
            "decided_at": None,
            "decided_by": None,
        }
        try:  # O_EXCL: a collision can never overwrite a live approval
            fd = os.open(_approval_path(code),
                         os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(a, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        return a
    raise RuntimeError("could not allocate a unique approval code")


def _decide_attempts_path():
    return os.path.join(APPROVALS_DIR, ".attempts.json")


def decide_approval(code, owner_id, approve):
    """Returns (ok, reply). Single-use; expired/rejected/silence = no-op.
    Wrong-code guessing is throttled: 10 failures in 10 minutes locks
    deciding for the rest of the window (only the owner can even reach
    this, so the lock can only ever be self-inflicted)."""
    with _state_lock():
        return _decide_approval_locked(code, owner_id, approve)


def _decide_approval_locked(code, owner_id, approve):
    now = _now()
    attempts = _read_json(_decide_attempts_path())
    fails = [t for t in attempts.get("fails", [])
             if isinstance(t, int) and now - t < 600]
    if len(fails) >= 10:
        return False, render_alert("审批暂时锁定", "审批码输错太多次，稍后再试。这次操作不会执行。")
    a = _load_approval(code.upper())
    if a is None:
        fails.append(now)
        _atomic_write_json(_decide_attempts_path(), {"fails": fails})
        return False, render_alert("审批码无效", f"没找到审批码 {code.upper()}，可能已过期或输错了。这次操作不会执行。")
    if a["status"] == "expired":
        return False, render_alert("审批已超时", "这条审批已超时作废，操作不会执行。", "需要的话在主聊天重新发起")
    if a["status"] != "pending":
        return False, render_alert("审批已处理", f"这条审批已经处理过了（{a['status']}），审批码只能用一次。")
    a["status"] = "approved" if approve else "rejected"
    a["decided_at"] = _iso(_now())
    a["decided_by"] = str(owner_id)
    _atomic_write_json(_approval_path(a["code"]), a)
    _atomic_write_json(_decide_attempts_path(), {"fails": []})
    return True, render_approval_receipt(approve, a["summary"], a["code"])


def pending_approvals():
    out = []
    try:
        names = os.listdir(APPROVALS_DIR)
    except OSError:
        return out
    for name in names:
        if name.endswith(".json"):
            a = _load_approval(name[:-5])
            if a and a.get("status") == "pending":
                out.append(a)
    return out


def prune_approvals(max_age_days=30):
    """Delete decided/expired approval files older than max_age_days
    (monthly maintenance). Live pending approvals are never touched;
    a pending file past expiry is first flipped to expired by
    _load_approval, then aged by expires_ts. Returns deleted count."""
    cutoff = _now() - max_age_days * 86400
    deleted = 0
    try:
        names = os.listdir(APPROVALS_DIR)
    except OSError:
        return 0
    for name in names:
        if not name.endswith(".json") or name.startswith("."):
            continue
        a = _load_approval(name[:-5])
        if not a or a.get("status") == "pending":
            continue
        try:
            expires_ts = int(a.get("expires_ts", 0))
        except (TypeError, ValueError):
            expires_ts = 0
        if expires_ts and expires_ts < cutoff:
            try:
                os.remove(os.path.join(APPROVALS_DIR, name))
                deleted += 1
            except OSError:
                pass
    return deleted


# --- proactive notify + main-chat fallback ---------------------------------
# Dual-channel policy (2026-12-17): important notices go to WeChat first;
# main chat is the fallback, not a second copy. The failure is recorded
# in fallback_outbox.json (no message text — the caller already has it;
# storing a second copy of e.g. repayment details buys nothing) so a
# caller that dies between the failed push and the main-chat post still
# leaves a visible, ack-able trace instead of a silently lost notice.

FALLBACK_FILE = os.path.join(DATA, "fallback_outbox.json")
# Normal notices keep this many observed quota bubbles in reserve for
# important ones; at/below it a normal notice goes straight to fallback
# instead of spending what may be the last bubble before the owner
# writes again. Observed quota ~10 (not official): reserve 2.
NORMAL_QUOTA_RESERVE = 2


def _fallback_load():
    data = _read_json(FALLBACK_FILE)
    items = data.get("items")
    return [i for i in items if isinstance(i, dict)] \
        if isinstance(items, list) else []


def _fallback_record(key, level, reason, window_state=None):
    """Record (or refresh) one unacked fallback. Same key re-recorded
    updates in place: retries of one notice are one fallback."""
    with _state_lock():
        items = [i for i in _fallback_load() if i.get("key") != key]
        items.append({"key": key, "level": level, "reason": reason,
                      "window_state": window_state, "at": _now(),
                      "acked": False})
        _atomic_write_json(FALLBACK_FILE, {"items": items[-100:]})


def fallback_ack(key):
    with _state_lock():
        items = _fallback_load()
        hit = [i for i in items if i.get("key") == key]
        items = [i for i in items if i.get("key") != key]
        _atomic_write_json(FALLBACK_FILE, {"items": items})
    return bool(hit)


def fallback_list():
    return _fallback_load()


def _window_status(owner):
    """ilink.py window-status --json, or None when unavailable (an
    unknown window must not block an important send)."""
    env = dict(os.environ, ILINK_DATA_DIR=DATA)
    try:
        r = subprocess.run(
            [sys.executable, os.path.join(HERE, "ilink.py"),
             "window-status", owner, "--json"],
            capture_output=True, text=True, timeout=30, env=env)
        data = json.loads((r.stdout or "").strip().splitlines()[-1])
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def notify_owner(text, level, key):
    """Send one proactive notice to the primary owner. Returns
    (exit_code, result_dict): 0 sent / 4 fallback to main chat /
    3 suppressed (normal + paused)."""
    owner = primary_owner()
    if not owner:
        _fallback_record(key, level, "no_owner")
        return 4, {"sent": False, "fallback": "main_chat",
                   "reason": "no_owner", "key": key}
    if level == "normal" and not reminder_allowed(owner, "normal"):
        return 3, {"sent": False, "suppressed": True,
                   "reason": "reminders_paused", "key": key}
    window = _window_status(owner)
    wstate = (window or {}).get("state")
    if level == "normal" and window is not None and (
            wstate in ("likely_closed", "awaiting_inbound")
            or int(window.get("quota_est_remaining") or 0)
            <= NORMAL_QUOTA_RESERVE):
        reason = ("window_" + wstate) if wstate in (
            "likely_closed", "awaiting_inbound") else "quota_reserve"
        _fallback_record(key, level, reason, wstate)
        return 4, {"sent": False, "fallback": "main_chat",
                   "reason": reason, "key": key, "window_state": wstate}
    env = dict(os.environ, ILINK_DATA_DIR=DATA)
    try:
        r = subprocess.run(
            [sys.executable, os.path.join(HERE, "ilink.py"), "proactive",
             owner, "-", "--key", key],
            input=text, capture_output=True, text=True, timeout=60,
            env=env)
        out = r.stdout or ""
        sent = "SEND_ALREADY_SENT" in out or (
            r.returncode == 0
            and ("PROACTIVE_OK" in out or "SEND_OK" in out))
        detail = (out.strip().splitlines() or [""])[-1][:80]
    except Exception as e:
        sent, detail = False, type(e).__name__
    if sent:
        fallback_ack(key)  # a late success clears any earlier fallback
        return 0, {"sent": True, "channel": "wechat", "key": key,
                   "window_state": wstate}
    _fallback_record(key, level, detail or "proactive_failed", wstate)
    return 4, {"sent": False, "fallback": "main_chat",
               "reason": detail or "proactive_failed", "key": key,
               "window_state": wstate}



def send_approval_to_owner(a):
    owner = primary_owner()
    if not owner:
        return False
    text = render_approval_request(a)
    env = dict(os.environ, ILINK_DATA_DIR=DATA)
    try:
        r = subprocess.run(
            [sys.executable, os.path.join(HERE, "ilink.py"), "proactive",
             owner, "-", "--key", f"approval-{a['code']}"],
            input=text, capture_output=True, text=True, timeout=60, env=env)
    except Exception:
        return False
    out = r.stdout or ""
    sent = "SEND_ALREADY_SENT" in out or \
        (r.returncode == 0 and ("PROACTIVE_OK" in out or "SEND_OK" in out))
    if sent:
        fallback_ack(f"approval-{a['code']}")
        set_quick_menu(owner, [f"批准 {a['code']}", f"拒绝 {a['code']}"])
    else:
        _fallback_record(f"approval-{a['code']}", "important",
                         "approval_push_failed")
    return sent


# --- command layer ------------------------------------------------------

def handle_command(owner_id, text):
    """Exact-match command dispatch. Returns dict; handled=False means
    ordinary chat (or an existing ilink.py flow) should take it."""
    text = (text or "").strip()
    if str(owner_id) not in owner_ids():
        return {"handled": False, "reply": None, "reason": "not_owner"}
    if text in ("订阅", "订阅更新", "取消订阅", "安装更新"):
        return {"handled": False, "reply": None, "reason": "existing_flow"}
    questions = _live_questionnaire(owner_id)
    if questions:
        res = _handle_questionnaire(owner_id, text, questions)
        if res is not None:
            return res
        _clear_questionnaire(owner_id)  # abandoned; handle normally
    if re.fullmatch(r"[1-9]", text):
        opts = _pop_quick_menu(owner_id)
        if opts and int(text) <= len(opts):
            chosen = str(opts[int(text) - 1])
            res = handle_command(owner_id, chosen)
            if not res.get("handled") and res.get("reason") == "chat":
                # Free-form expansion option (e.g. analysis detail):
                # hand the intent back so the worker answers it.
                return {"handled": False, "reply": None,
                        "reason": "quick_option", "option": chosen}
            return res
        return {"handled": False, "reply": None, "reason": "chat"}
    if text in ("批准", "拒绝", "同意", "不同意"):
        pend = pending_approvals()
        approve = text in ("批准", "同意")
        if len(pend) == 1:
            ok, reply = decide_approval(pend[0]["code"], owner_id, approve)
            record_turn(owner_id, f"审批{text} {pend[0]['code']}：{'生效' if ok else '未生效'}")
            return {"handled": True, "reply": reply, "code": pend[0]["code"],
                    "action": "approval_decide", "ok": ok}
        if len(pend) > 1:
            return {"handled": True, "action": "approval_ambiguous",
                    "reply": "现在有多条待批，怕串单：请在对应审批卡回数字。\n**1️⃣ 批准**\n**2️⃣ 拒绝**"}
        return {"handled": False, "reply": None, "reason": "chat"}
    m = re.fullmatch(r"(批准|拒绝)\s*#?\s*([A-Za-z0-9]{4,10})", text)
    if m:
        ok, reply = decide_approval(m.group(2), owner_id, m.group(1) == "批准")
        record_turn(owner_id, f"审批{m.group(1)} {m.group(2).upper()}：{'生效' if ok else '未生效'}")
        return {"handled": True, "reply": reply, "code": m.group(2).upper(),
                "action": "approval_decide", "ok": ok}
    if text in ("帮助", "help", "/help", "指令"):
        set_quick_menu(owner_id, ["状态", "暂停提醒", "恢复提醒"])
        return {"handled": True, "reply": COMMANDS_HELP, "action": "help"}
    if text in ("状态", "/status"):
        s = load_session(owner_id)
        pend = pending_approvals()
        reply = render_status(s["reminders_paused"], len(pend),
                                s.get("last_active_at"))
        set_quick_menu(owner_id, ["帮助", "恢复提醒" if s["reminders_paused"] else "暂停提醒"])
        return {"handled": True, "reply": reply, "action": "status"}
    if text in ("暂停提醒", "/pause"):
        with _state_lock():
            s = load_session(owner_id)
            s["reminders_paused"] = True
            s["last_active_at"] = _iso(_now())
            save_session(s)
        set_quick_menu(owner_id, ["恢复提醒", "状态"])
        return {"handled": True, "action": "pause_reminders",
                "reply": "**普通提醒已暂停**\n重要通知仍会第一时间发你。\n---\n" + _options_lines(["恢复提醒", "状态"])}
    if text in ("恢复提醒", "/resume"):
        with _state_lock():
            s = load_session(owner_id)
            s["reminders_paused"] = False
            s["last_active_at"] = _iso(_now())
            save_session(s)
        set_quick_menu(owner_id, ["暂停提醒", "状态"])
        return {"handled": True, "action": "resume_reminders",
                "reply": "**普通提醒已恢复**\n重要通知照常。\n---\n" + _options_lines(["暂停提醒", "状态"])}
    # Only command-shaped input gets the hint; ordinary chat that merely
    # starts with 指令 or contains a path stays chat.
    if re.fullmatch(r"/[A-Za-z][\w-]*", text) or \
            re.match(r"指令[\s:：]", text):
        set_quick_menu(owner_id, ["状态", "暂停提醒", "恢复提醒"])
        return {"handled": True, "action": "unknown_command",
                "reply": "没识别这个指令。\n" + COMMANDS_HELP}
    return {"handled": False, "reply": None, "reason": "chat"}


def reminder_allowed(owner_id, kind):
    if kind == "important":
        return True
    if str(owner_id) not in owner_ids():
        return False  # unknown recipient: never a normal push
    return not load_session(owner_id).get("reminders_paused", False)


# --- fast path: command-layer direct answer, no agent worker -------------
#
# Latency root cause (2026-12-17/18 measurement): every inbound batch,
# including a bare 状态/帮助/approval digit, paid a full agent cold
# start (73-88s measured; warm 11-37s) before the command layer was
# even consulted, because handle_command only ran inside the worker.
# The watch script now offers each freshly queued batch to fastpath()
# before waking anyone. Eligibility is deliberately narrow so the
# worker contract is untouched for everything else:
#   * exactly one pending message, kind=text, allowlisted owner,
#     no quote/media fields, and no batch currently processing
#     (never jump ahead of an in-flight conversation);
#   * the text resolves — without side effects, checked by peeking —
#     to a command whose reply is final: help / status / pause /
#     resume / unknown-command hint / approval decide / ambiguous.
#     Digits only qualify when the live quick menu maps them to such
#     a command (a free-form expansion option stays with the worker,
#     menu unpopped).
#   * expanded 2026-12-18 (owner choice), still pure-local with no
#     new authority: exact 订阅/订阅更新/取消订阅 and the welcome
#     subscribe-ask window's yes/no (same interpretation the worker
#     contract already applies, run through ilink.py subscribe /
#     unsubscribe, both idempotent), and questionnaire answers —
#     the echo (or the malformed-answer hint) is final and goes out
#     directly; a successful echo additionally drops a
#     questionnaire_answered wake-request carrying answers[] so the
#     worker still does the targeted follow-up (echo NOT resent;
#     its send key is the message_id, follow-up keys suffix it).
#     A non-answer message under a live questionnaire stays with
#     the worker (abandon + chat), questionnaire untouched here.
#     安装更新 deliberately stays with the worker: installing code
#     is not a pure-local final reply.
# The pending file is claimed by atomic rename first, mirroring the
# worker claim, so a warm worker racing us either wins the rename
# (we no-op) or sees no pending. The reply goes out through
# ilink.py send with the same --key <message_id> idempotency key the
# worker would use, so even a lost race cannot double-send. Any
# failure restores the batch to pending (merged ahead of newer
# arrivals) and the normal wake path handles it. Approval decides
# additionally drop an approval_decided wake-request beside the
# queue so a worker still reports the outcome to the main agent;
# the approval file itself remains the source of truth the creator
# polls via approval-status. Kill switch: ILINK_FASTPATH=0.

FASTPATH_ACTIONS = frozenset({
    "help", "status", "pause_reminders", "resume_reminders",
    "unknown_command", "approval_decide", "approval_ambiguous",
    "subscribe", "unsubscribe", "questionnaire", "questionnaire_retry",
})

_COMMAND_TEXTS = frozenset({
    "帮助", "help", "/help", "指令", "状态", "/status",
    "暂停提醒", "/pause", "恢复提醒", "/resume",
    "批准", "拒绝", "同意", "不同意",
    "订阅", "订阅更新", "取消订阅",
})

_SUBSCRIBE_TEXTS = frozenset({"订阅", "订阅更新"})
_UNSUBSCRIBE_TEXTS = frozenset({"取消订阅"})
# Welcome subscribe-ask window answers (AGENTS.md §2): only while the
# marker ilink.py wrote after the welcome is <24h old.
_ASK_YES = frozenset({"是", "好", "好的", "要", "可以"})
_ASK_NO = frozenset({"不", "不用", "算了", "不要"})
_QUESTIONNAIRE_DEFAULTS = frozenset({"就按默认", "按默认", "默认"})


def _command_shaped(text):
    """Side-effect-free peek: would handle_command finish this text
    with a final reply? (Questionnaire/menu state checked by caller
    for digits; approval synonym with 0 pending falls back to chat
    in handle_command and is filtered by the action allowlist.)"""
    text = (text or "").strip()
    if text in _COMMAND_TEXTS:
        return True
    if re.fullmatch(r"(批准|拒绝)\s*#?\s*[A-Za-z0-9]{4,10}", text):
        return True
    if re.fullmatch(r"/[A-Za-z][\w-]*", text):
        return True
    if re.match(r"指令[\s:：]", text):
        return True
    return False


def _peek_quick_menu(owner_id):
    s = load_session(owner_id)
    menu = s.get("quick_menu")
    if not isinstance(menu, dict):
        return None
    try:
        if _now() > int(menu.get("expires_ts", 0)):
            return None
    except (TypeError, ValueError):
        return None
    opts = menu.get("options")
    return opts if isinstance(opts, list) and opts else None


def _subscribe_decision(owner, text):
    """True = subscribe, False = unsubscribe, None = not a
    subscription decision. Exact keywords always count; bare yes/no
    only inside the fresh (<24h) welcome ask window for this owner —
    the same reading the worker contract applies, just faster."""
    if text in _SUBSCRIBE_TEXTS:
        return True
    if text in _UNSUBSCRIBE_TEXTS:
        return False
    if text not in _ASK_YES and text not in _ASK_NO:
        return None
    ask = _read_json(os.path.join(DATA, "subscribe_ask.json"))
    if not ask or str(ask.get("owner_id")) != str(owner):
        return None
    try:
        if _now() - int(ask.get("asked_at", 0)) >= 86400:
            return None
    except (TypeError, ValueError):
        return None
    return text in _ASK_YES


def _questionnaire_answer_shaped(text):
    """Side-effect-free peek mirroring _handle_questionnaire: a
    default keyword or a digit string (separators allowed). Validity
    (count/range) is handle_command's call — malformed still gets
    its final hint reply via questionnaire_retry."""
    if text in _QUESTIONNAIRE_DEFAULTS:
        return True
    digits = re.sub(r"[\s,，、·/-]", "", text)
    return bool(digits) and digits.isdigit()


def _fastpath_eligible(msg):
    if not isinstance(msg, dict) or msg.get("kind") != "text":
        return False
    if any(msg.get(k) for k in ("media_path", "media_error",
                                 "quoted_text", "quoted_media_path",
                                 "file_name")):
        return False
    owner = str(msg.get("from_user_id") or "")
    if owner not in owner_ids():
        return False
    text = (msg.get("text") or "").strip()
    if _live_questionnaire(owner):
        # Only an answer (echo/hint is final); anything else abandons
        # the questionnaire and chats — that stays with the worker,
        # and peeking here must not clear it as a side effect.
        return _questionnaire_answer_shaped(text)
    if _subscribe_decision(owner, text) is not None:
        return True
    if re.fullmatch(r"[1-9]", text):
        opts = _peek_quick_menu(owner)
        if not opts or int(text) > len(opts):
            return False
        return _command_shaped(str(opts[int(text) - 1]))
    return _command_shaped(text)


def _restore_pending(claim_path, pending_path):
    """Put a claimed batch back, ahead of anything queued meanwhile."""
    try:
        with open(claim_path) as f:
            claimed = json.load(f).get("msgs") or []
    except Exception:
        claimed = []
    newer = []
    if os.path.exists(pending_path):
        try:
            with open(pending_path) as f:
                newer = json.load(f).get("msgs") or []
        except Exception:
            newer = []
    tmp = f"{pending_path}.restore-{os.getpid()}"
    with open(tmp, "w") as f:
        json.dump({"msgs": claimed + newer}, f, ensure_ascii=False)
    os.replace(tmp, pending_path)
    with contextlib.suppress(OSError):
        os.remove(claim_path)


def fastpath(pending_path):
    """Try to answer the queued batch directly. Returns a result dict;
    handled=False always leaves the queue exactly as the wake path
    expects it."""
    if os.environ.get("ILINK_FASTPATH") == "0":
        return {"handled": False, "reason": "disabled"}
    state_dir = os.path.dirname(os.path.abspath(pending_path))
    if os.path.exists(os.path.join(state_dir, "ilink-processing.json")):
        return {"handled": False, "reason": "processing_in_flight"}
    # Peek before claiming: an ineligible batch must never be touched,
    # or a warm worker's claim mv could fail against our rename and
    # the worker would exit believing someone else took the batch.
    try:
        with open(pending_path) as f:
            msgs = json.load(f).get("msgs") or []
    except Exception:
        return {"handled": False, "reason": "no_pending"}
    if len(msgs) != 1 or not _fastpath_eligible(msgs[0]):
        return {"handled": False, "reason": "not_eligible"}
    claim = f"{pending_path}.fastpath-{os.getpid()}"
    try:
        os.replace(pending_path, claim)
    except OSError:
        return {"handled": False, "reason": "no_pending"}
    try:
        with open(claim) as f:
            claimed = json.load(f).get("msgs") or []
    except Exception:
        claimed = []
    if len(claimed) != 1 or \
            claimed[0].get("message_id") != msgs[0].get("message_id"):
        _restore_pending(claim, pending_path)
        return {"handled": False, "reason": "raced"}
    msg = msgs[0]
    owner = str(msg.get("from_user_id"))
    text = (msg.get("text") or "").strip()
    client = os.environ.get("ILINK_CLIENT") or os.path.join(HERE, "ilink.py")
    env = dict(os.environ, ILINK_DATA_DIR=DATA)
    # Snapshot a live questionnaire before handle_command consumes
    # it: if the echo send fails, the batch goes back to pending AND
    # the questionnaire goes back with it, or the worker re-run
    # would see a bare digit string with nothing to answer.
    questionnaire_snapshot = None
    if _live_questionnaire(owner):
        questionnaire_snapshot = load_session(owner).get("questionnaire")
    # A quick-menu digit mapping to 订阅/取消订阅 resolves here too:
    # handle_command would pop the menu then return existing_flow,
    # and a restored batch would find the menu gone.
    effective = text
    if re.fullmatch(r"[1-9]", text):
        opts = _peek_quick_menu(owner)
        if opts and int(text) <= len(opts):
            effective = str(opts[int(text) - 1]).strip()
    decision = None if questionnaire_snapshot else \
        _subscribe_decision(owner, effective)
    if decision is not None:
        # Pure-local, idempotent either way (ilink.py subscribe /
        # unsubscribe); a worker re-run after a send failure lands
        # in the same state and re-sends the same confirmation.
        if effective != text:
            _pop_quick_menu(owner)  # digit consumed the menu
        verb = "subscribe" if decision else "unsubscribe"
        try:
            r = subprocess.run([sys.executable, client, verb, owner],
                               stdin=subprocess.DEVNULL,
                               capture_output=True, text=True,
                               timeout=30, env=env)
            applied = r.returncode == 0 and \
                ("SUBSCRIBED:" in (r.stdout or "") if decision
                 else "UNSUBSCRIBED:" in (r.stdout or ""))
        except Exception:
            applied = False
        if not applied:
            _restore_pending(claim, pending_path)
            return {"handled": False, "reason": "subscribe_failed",
                    "action": verb}
        res = {"handled": True, "action": verb,
               "reply": "已订阅，有新版时我会在微信上告诉你" if decision
                        else "已取消订阅"}
    else:
        res = handle_command(owner, msg.get("text") or "")
    if not res.get("handled") or res.get("action") not in FASTPATH_ACTIONS \
            or not res.get("reply"):
        _restore_pending(claim, pending_path)
        return {"handled": False, "reason": "not_final",
                "action": res.get("action")}
    sent = False
    try:
        r = subprocess.run(
            [sys.executable, client, "send", owner,
             str(msg.get("context_token") or ""), "-",
             "--key", str(msg.get("message_id"))],
            input=res["reply"], capture_output=True, text=True,
            timeout=30, env=env)
        out = r.stdout or ""
        sent = "SEND_ALREADY_SENT" in out or (
            r.returncode == 0 and "SEND_OK" in out)
    except Exception:
        sent = False
    if not sent:
        # Command side effects (pause toggle, approval decide,
        # subscribe) are already applied and idempotent under a
        # worker re-run; the batch goes back so the owner still
        # gets a reply. A consumed questionnaire is restored from
        # the snapshot (original expiry kept) for the same reason.
        if questionnaire_snapshot and res["action"] == "questionnaire":
            with _state_lock():
                s = load_session(owner)
                s["questionnaire"] = questionnaire_snapshot
                save_session(s)
        _restore_pending(claim, pending_path)
        return {"handled": False, "reason": "send_failed",
                "action": res.get("action")}
    with contextlib.suppress(OSError):
        os.remove(claim)
    if res["action"] in ("help", "status", "unknown_command",
                         "approval_ambiguous", "subscribe",
                         "unsubscribe"):
        record_turn(owner, f"指令层直答：{res['action']}")
    wake = None
    if res["action"] == "approval_decide":
        wake = ("approval_decided",
                {"code": res.get("code"), "ok": bool(res.get("ok"))})
    elif res["action"] == "questionnaire":
        # Echo already sent under --key <message_id>; the worker
        # continues from answers[] and must suffix its follow-up
        # send key (payload carries message_id for that).
        wake = ("questionnaire_answered",
                {"answers": res.get("answers") or [],
                 "message_id": msg.get("message_id"),
                 "owner_id": owner})
    if wake:
        req = {"reason": wake[0], "at": _now(), "payload": wake[1]}
        req_path = os.path.join(
            state_dir, f"ilink-wake-request-{wake[0]}.json")
        tmp = f"{req_path}.tmp-{os.getpid()}"
        with open(tmp, "w") as f:
            json.dump(req, f, ensure_ascii=False)
        os.replace(tmp, req_path)
    return {"handled": True, "action": res["action"],
            "ok": res.get("ok"), "code": res.get("code")}


# --- CLI ----------------------------------------------------------------

def main(argv):
    if len(argv) < 2:
        print(__doc__)
        return 2
    cmd = argv[1]
    if cmd == "session-get" and len(argv) == 3:
        print(json.dumps(load_session(argv[2]), ensure_ascii=False))
        return 0
    if cmd == "session-record" and len(argv) >= 3:
        pending = []
        rest = argv[3:]
        while rest:
            if rest[0] == "--pending" and len(rest) > 1:
                pending.append(rest[1])
                rest = rest[2:]
            else:
                print("usage: session-record <owner_id> [--pending <text>] (summary via stdin)")
                return 2
        s = record_turn(argv[2], sys.stdin.read(), pending)
        print(json.dumps({"ok": True, "turns": len(s["turns"]),
                          "last_active_at": s["last_active_at"]}, ensure_ascii=False))
        return 0
    if cmd == "command" and len(argv) == 3:
        print(json.dumps(handle_command(argv[2], sys.stdin.read()), ensure_ascii=False))
        return 0
    if cmd == "fastpath" and len(argv) == 3:
        print(json.dumps(fastpath(argv[2]), ensure_ascii=False))
        return 0
    if cmd == "menu-set" and len(argv) == 3:
        try:
            opts = json.loads(sys.stdin.read() or "[]")
        except Exception:
            opts = []
        opts = [str(o).strip() for o in opts if str(o).strip()][:9] \
            if isinstance(opts, list) else []
        if str(argv[2]) not in owner_ids() or not opts:
            print(json.dumps({"ok": False}, ensure_ascii=False))
            return 1
        set_quick_menu(argv[2], opts)
        print(json.dumps({"ok": True, "options": opts}, ensure_ascii=False))
        return 0
    if cmd == "questionnaire-set" and len(argv) == 3:
        try:
            questions = json.loads(sys.stdin.read() or "[]")
        except Exception:
            questions = []
        if str(argv[2]) not in owner_ids():
            print(json.dumps({"ok": False}, ensure_ascii=False))
            return 1
        cleaned = set_questionnaire(argv[2], questions)
        if not cleaned:
            print(json.dumps({"ok": False}, ensure_ascii=False))
            return 1
        print(json.dumps({"ok": True, "questions": cleaned},
                         ensure_ascii=False))
        return 0
    if cmd == "reminder-gate" and len(argv) == 4 and argv[3] in ("normal", "important"):
        allowed = reminder_allowed(argv[2], argv[3])
        print(json.dumps({"allowed": allowed, "kind": argv[3]}))
        return 0 if allowed else 3
    if cmd == "notify":
        level, key, rest = "important", None, argv[2:]
        while rest:
            if rest[0] == "--level" and len(rest) > 1 \
                    and rest[1] in ("important", "normal"):
                level = rest[1]; rest = rest[2:]
            elif rest[0] == "--key" and len(rest) > 1:
                key = rest[1]; rest = rest[2:]
            else:
                print("usage: notify --level important|normal "
                      "--key <id>  (text via stdin)")
                return 2
        if not key:
            print("usage: notify --level important|normal "
                  "--key <id>  (text via stdin)")
            return 2
        code, result = notify_owner(sys.stdin.read(), level, key)
        print(json.dumps(result, ensure_ascii=False))
        return code
    if cmd == "fallback-list":
        print(json.dumps({"items": fallback_list()},
                         ensure_ascii=False))
        return 0
    if cmd == "fallback-ack" and len(argv) == 3:
        print(json.dumps({"acked": fallback_ack(argv[2])}))
        return 0
    if cmd == "approval-create":
        ttl, send, rest = 30, False, argv[2:]
        while rest:
            if rest[0] == "--ttl-mins" and len(rest) > 1:
                try:
                    ttl = min(max(1, int(rest[1])), 1440)
                except ValueError:
                    print("usage: approval-create [--ttl-mins N] [--send] (summary via stdin)")
                    return 2
                rest = rest[2:]
            elif rest[0] == "--send":
                send = True; rest = rest[1:]
            else:
                print("usage: approval-create [--ttl-mins N] [--send] (summary via stdin)")
                return 2
        a = create_approval(sys.stdin.read(), ttl)
        out = {"code": a["code"], "status": a["status"],
               "expires_at": a["expires_at"], "summary": a["summary"]}
        if send:
            out["sent"] = send_approval_to_owner(a)
            if not out["sent"]:
                out["fallback"] = "微信推送失败（可能超出约24小时激活窗口），请回退主聊天审批；整行指令解析保留为隐藏兜底、卡片不展示。"
        print(json.dumps(out, ensure_ascii=False))
        return 0
    if cmd == "approval-status" and len(argv) == 3:
        a = _load_approval(argv[2].upper())
        if a is None:
            print(json.dumps({"status": "unknown"}))
            return 0
        print(json.dumps({k: a.get(k) for k in
                          ("code", "status", "summary", "created_at",
                           "expires_at", "decided_at")}, ensure_ascii=False))
        return 0
    if cmd == "approval-prune":
        days = 30
        if len(argv) == 4 and argv[2] == "--max-age-days":
            try:
                days = max(1, int(argv[3]))
            except ValueError:
                print("usage: approval-prune [--max-age-days N]")
                return 2
        print(json.dumps({"deleted": prune_approvals(days)}))
        return 0
    if cmd == "render" and len(argv) == 3:
        # JSON via stdin -> MD text on stdout. Kinds:
        # important {kind,title,lines[],copyable?} / alert {title,detail,action?}
        # approval-example {summary} (labelled example, never a live code)
        try:
            spec = json.loads(sys.stdin.read() or "{}")
        except Exception:
            print("render: stdin must be JSON"); return 2
        kind = argv[2]
        if kind == "important":
            print(render_important(spec.get("kind", "alert"),
                                   spec.get("title", ""), spec.get("lines", []),
                                   spec.get("copyable"), spec.get("action"),
                                   spec.get("options")))
        elif kind == "alert":
            print(render_alert(spec.get("title", ""), spec.get("detail", ""),
                               spec.get("action")))
        elif kind == "approval-example":
            print(render_approval_request(
                {"summary": spec.get("summary", "示例操作"),
                 "code": "EXAMPLE", "expires_at": "2026-01-01T00:30:00+08:00"},
                example=True))
        elif kind == "help":
            print(render_help())
        elif kind == "analysis":
            # Single-bubble long form; prints {"text":..., "bubbles":
            # [...]} — bubbles only splits above 4000 chars. Set the
            # questionnaire/menu first.
            text = render_analysis(spec)
            print(json.dumps(
                {"text": text, "bubbles": split_message(text)},
                ensure_ascii=False))
        elif kind == "questionnaire":
            print(render_questionnaire(spec.get("questions", [])))
        elif kind == "status":
            print(render_status(bool(spec.get("paused")),
                                int(spec.get("pending_count", 0)),
                                spec.get("last_active")))
        else:
            print("render kinds: important|alert|approval-example|help|status|analysis|questionnaire")
            return 2
        return 0
    if cmd == "clean":
        from md_format import clean_markdown
        sys.stdout.write(clean_markdown(sys.stdin.read()))
        return 0
    if cmd == "split":
        print(json.dumps(split_message(sys.stdin.read()), ensure_ascii=False))
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
