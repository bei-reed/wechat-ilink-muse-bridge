#!/usr/bin/env python3
"""Outbound Markdown cleaning + logical splitting for WeChat text.

Evidence base (design doc 2026-12-17, §1.2): the official
openclaw-weixin plugin runs every outbound text through a
StreamingMarkdownFilter that strips syntax WeChat does not render.
Kept (= expected to render): H1-H4, **bold**, ~~strikethrough~~,
`inline code`, code fences, tables, blockquotes, --- dividers,
unordered lists. Stripped (= unsupported): H5/H6 markers, italics
wrapping CJK, Markdown image syntax. This module applies the same
deterministic cleaning on our send path instead of trusting the
model, plus the community bare-"<" guard (full-width ＜ so a
"<80%" is not eaten as an HTML tag).

Splitting: single bubble preferred; the official plugin declares
textChunkLimit 4000. Only above the limit do we split, at logical
boundaries (paragraph -> line -> sentence), never inside a code
fence, and a table that must split repeats its header row.
"""
import re

CHUNK_LIMIT = 4000

_FENCE_RE = re.compile(r"^```")
_H56_RE = re.compile(r"^(#{5,6})\s+", re.M)
_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
# Italics wrapping CJK: *中文* or _中文_ (official filter strips the
# markers). Bold **中文** must survive: the lookarounds exclude a
# second asterisk, and _bold_ is not a thing we emit.
_CJK = r"[\u3400-\u9fff\uff00-\uffef]"
_ITALIC_STAR_RE = re.compile(
    r"(?<!\*)\*(?!\*)([^*\n]*" + _CJK + r"[^*\n]*)(?<!\*)\*(?!\*)")
_ITALIC_UND_RE = re.compile(
    r"(?<![\w_])_([^_\n]*" + _CJK + r"[^_\n]*)_(?![\w_])")
_TASK_RE = re.compile(r"^(\s*[-*])\s+\[[ xX]\]\s+", re.M)
_BARE_LT_RE = re.compile(r"<(?=[\d\s])")


def clean_markdown(text):
    """Deterministic outbound cleaning to the safe MD subset.

    Fenced code blocks pass through untouched (copyable content must
    stay byte-exact). Outside fences: strip H5/H6 markers, remove MD
    image syntax, unwrap CJK italics, degrade task lists to plain
    bullets, and full-width a bare "<" before a digit/space.
    Idempotent.
    """
    if not text:
        return text
    out, buf, in_fence = [], [], False

    def flush():
        if buf:
            out.append(_clean_segment("\n".join(buf)))
            buf.clear()

    for line in str(text).split("\n"):
        if _FENCE_RE.match(line):
            if in_fence:
                out.append(line)
                in_fence = False
            else:
                flush()
                out.append(line)
                in_fence = True
            continue
        if in_fence:
            out.append(line)
        else:
            buf.append(line)
    flush()
    return "\n".join(out)


def _clean_segment(seg):
    seg = _MD_IMAGE_RE.sub("", seg)
    seg = _H56_RE.sub("", seg)
    seg = _TASK_RE.sub(r"\1 ", seg)
    seg = _ITALIC_STAR_RE.sub(r"\1", seg)
    seg = _ITALIC_UND_RE.sub(r"\1", seg)
    seg = _BARE_LT_RE.sub("＜", seg)
    return seg


def _blocks(text):
    """Split into logical blocks: paragraphs, tables and fences stay
    whole. A block is (kind, text); kind in para|table|fence."""
    blocks, cur, cur_kind = [], [], None

    def flush():
        nonlocal cur, cur_kind
        if cur:
            blocks.append((cur_kind or "para", "\n".join(cur)))
            cur, cur_kind = [], None

    in_fence = False
    for line in str(text).split("\n"):
        if _FENCE_RE.match(line):
            if in_fence:
                cur.append(line)
                flush()
                in_fence = False
            else:
                flush()
                cur, cur_kind = [line], "fence"
                in_fence = True
            continue
        if in_fence:
            cur.append(line)
            continue
        if line.strip() == "":
            flush()
            continue
        kind = "table" if line.lstrip().startswith("|") else "para"
        if cur and kind != cur_kind:
            flush()
        cur.append(line)
        cur_kind = kind
    flush()
    return blocks


def _split_table(block, limit):
    """Split a table by rows, repeating header+separator each chunk."""
    lines = block.split("\n")
    if len(lines) < 3:
        return [block]
    head = lines[:2]
    chunks, cur = [], list(head)
    for row in lines[2:]:
        cand = cur + [row]
        if len("\n".join(cand)) <= limit or len(cur) == 2:
            cur = cand
        else:
            chunks.append("\n".join(cur))
            cur = list(head) + [row]
    if len(cur) > 2:
        chunks.append("\n".join(cur))
    return chunks or [block]


def _split_para(block, limit):
    """Paragraph -> lines -> sentences -> hard cut, in that order."""
    if len(block) <= limit:
        return [block]
    pieces = []
    for line in block.split("\n"):
        if len(line) <= limit:
            pieces.append(line)
            continue
        # sentence boundary: CJK/ASCII terminators kept with the piece
        parts = re.split(r"(?<=[。！？!?；;])", line)
        buf = ""
        for p in parts:
            if len(buf) + len(p) <= limit:
                buf += p
                continue
            if buf:
                pieces.append(buf)
            while len(p) > limit:
                pieces.append(p[:limit])
                p = p[limit:]
            buf = p
        if buf:
            pieces.append(buf)
    # re-pack adjacent pieces
    chunks, cur = [], ""
    for p in pieces:
        cand = f"{cur}\n{p}" if cur else p
        if len(cand) <= limit:
            cur = cand
        else:
            chunks.append(cur)
            cur = p
    if cur:
        chunks.append(cur)
    return chunks


def _split_fence(block, limit):
    if len(block) <= limit:
        return [block]
    lines = block.split("\n")
    open_line = lines[0]
    body = lines[1:-1] if len(lines) > 1 and _FENCE_RE.match(lines[-1]) \
        else lines[1:]
    chunks, cur = [], []
    for line in body:
        cand = cur + [line]
        if len("\n".join([open_line] + cand + ["```"])) <= limit or not cur:
            cur = cand
        else:
            chunks.append("\n".join([open_line] + cur + ["```"]))
            cur = [line]
    if cur:
        chunks.append("\n".join([open_line] + cur + ["```"]))
    return chunks or [block]


def split_message(text, limit=CHUNK_LIMIT):
    """Single bubble at or under `limit`; above it, split at logical
    boundaries. Multi-chunk results carry an (i/n) suffix line."""
    text = str(text or "")
    if len(text) <= limit:
        return [text] if text else []
    units = []
    for kind, block in _blocks(text):
        if len(block) <= limit:
            units.append(block)
        elif kind == "table":
            units.extend(_split_table(block, limit))
        elif kind == "fence":
            units.extend(_split_fence(block, limit))
        else:
            units.extend(_split_para(block, limit))
    chunks, cur = [], ""
    for u in units:
        cand = f"{cur}\n\n{u}" if cur else u
        if len(cand) <= limit:
            cur = cand
        else:
            chunks.append(cur)
            cur = u
    if cur:
        chunks.append(cur)
    if len(chunks) > 1:
        n = len(chunks)
        chunks = [f"{c}\n\n({i}/{n})" for i, c in enumerate(chunks, 1)]
    return chunks
