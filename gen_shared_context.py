#!/usr/bin/env python3
"""Zero-token shared-context snapshot generator.

Extracts the newest claim entries from the last two daily memory files
(~/memory/YYYY-MM-DD.md, Asia/Shanghai dates) and atomically writes
~/hooks/state/shared-context.md in the format ilink.py health parses
(version: 1 / updated_at: ISO+08:00 header, one "- " line per entry).
Run by ilink-shared-context.timer every 2 hours; no agent involved.
"""
import os
import re
import sys
from datetime import datetime, timedelta, timezone

HOME = os.path.expanduser("~")
if not os.path.isdir(os.path.join(HOME, "memory")):
    HOME = "/home/hatch"  # systemd oneshot runs as root with HOME=/root
MEMORY_DIR = os.path.join(HOME, "memory")
OUT = os.environ.get(
    "ILINK_SHARED_CONTEXT_OUT",
    os.path.join(HOME, "hooks", "state", "shared-context.md"),
)
MAX_ENTRIES = 15
MAX_CHARS = 6000
CST = timezone(timedelta(hours=8))
ENTRY_RE = re.compile(r"^- \[[a-z]+\|[a-z]+\]\s+(.*\S)\s*$")


def collect(now_cst):
    entries = []
    for delta in (1, 0):  # yesterday, then today: file order = time order
        day = (now_cst - timedelta(days=delta)).strftime("%Y-%m-%d")
        path = os.path.join(MEMORY_DIR, f"{day}.md")
        try:
            with open(path, encoding="utf-8") as f:
                for line in f:
                    m = ENTRY_RE.match(line.rstrip("\n"))
                    if m:
                        entries.append(m.group(1))
        except FileNotFoundError:
            continue
    return entries


def main():
    now_cst = datetime.now(CST)
    entries = collect(now_cst)
    if not entries:
        print("gen_shared_context: no entries found, snapshot untouched",
              file=sys.stderr)
        return 1
    picked = []
    total = 0
    for text in reversed(entries):  # newest first
        if len(picked) >= MAX_ENTRIES:
            break
        if picked and total + len(text) > MAX_CHARS:
            break
        picked.append(text)
        total += len(text)
    header = f"version: 1\nupdated_at: {now_cst.isoformat(timespec='seconds')}\n\n"
    body = "".join(f"- {t}\n" for t in picked)
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    tmp = OUT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(header + body)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, OUT)
    print(f"gen_shared_context: wrote {len(picked)} entries, {total} chars")
    return 0


if __name__ == "__main__":
    sys.exit(main())
