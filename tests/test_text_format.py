#!/usr/bin/env python3
"""Text format system tests (design 2026-12-17 §4): outbound MD
cleaning, logical splitting, five message forms, numbered approval
with synonyms, questionnaire, menu isolation.

Run: python3 -m unittest tests.test_text_format -v
"""
import json
import os
import sys
import tempfile
import unittest

DATA_DIR = tempfile.mkdtemp(prefix="ilink-test-format-")
os.environ["ILINK_DATA_DIR"] = DATA_DIR
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
with open(os.path.join(DATA_DIR, "owner.json"), "w") as f:
    json.dump({"owner_ids": ["owner1"]}, f)

import bridge_state as bs  # noqa: E402
import md_format as mf  # noqa: E402

OWNER = "owner1"
STRANGER = "stranger9"

GOLD_SPEC = {
    "intro": "截至 12 月 16 日收盘，黄金大跌一波后弱修复。",
    "conclusion": "短线偏弱，还没走出反转，先按 790–800 区间看。",
    "indicators": [
        {"label": "国内 Au99.99", "value": "795.88 元/克",
         "change": "12-16，-0.32%"},
        {"label": "三日累计", "value": "+0.75%",
         "note": "未达你的提醒阈值"},
        {"label": "跌前平台", "value": "现价低约 15 元", "old": "811"},
    ],
    "trend": {"headers": ["日期", "收盘"],
              "rows": [["12-08", "812.66"], ["12-11", "789.99"],
                       ["12-16", "795.88"]],
              "note": "12-11 单日 -2.59% 是主跌日。"},
    "reasons_title": "为什么偏弱",
    "reasons": [{"point": "弱修复", "text": "反弹后又回落"}],
    "scenarios": [{"name": "偏弱", "shows": "跌破 790", "watch": "下一支撑"}],
    "judgment": {"short": "偏弱观察", "mid": "看 800", "long": "不下结论",
                 "risk": "以上是走势梳理，不构成买卖建议。"},
    "questionnaire": [
        {"q": "目的", "options": ["了解走势", "准备买入"], "default": 1},
        {"q": "周期", "options": ["1–2 周", "1–3 个月"], "default": 2},
    ],
}


class CleanTest(unittest.TestCase):
    def test_strips_unsupported(self):
        out = mf.clean_markdown(
            "##### 深标题\n###### 更深\n*中文斜体* 和 _中文_\n"
            "![图](http://x/y.png)正文\n- [ ] 任务\n- [x] 完成")
        self.assertNotIn("#", out)
        self.assertIn("中文斜体 和 中文", out)
        self.assertNotIn("![", out)
        self.assertIn("- 任务", out)
        self.assertIn("- 完成", out)

    def test_keeps_safe_subset(self):
        text = ("## 一、指标\n**粗体** ~~旧值~~ `795.88`\n"
                 "| 日期 | 收盘 |\n|---|---|\n| 12-16 | 795.88 |\n"
                 "> 警示\n---\n- 条目")
        self.assertEqual(mf.clean_markdown(text), text)

    def test_fence_untouched_and_bare_lt(self):
        out = mf.clean_markdown("占比 <80%\n```\n*原样* <80%\n```")
        self.assertIn("＜80%", out)
        self.assertIn("*原样* <80%", out)

    def test_idempotent(self):
        text = "##### t\n*中文* <5 ![a](b)"
        once = mf.clean_markdown(text)
        self.assertEqual(mf.clean_markdown(once), once)


class SplitTest(unittest.TestCase):
    def test_single_bubble_under_limit(self):
        self.assertEqual(mf.split_message("短" * 3999), ["短" * 3999])

    def test_split_paragraphs_with_suffix(self):
        text = "\n\n".join("段" * 1500 for _ in range(4))
        chunks = mf.split_message(text)
        self.assertGreater(len(chunks), 1)
        for i, c in enumerate(chunks, 1):
            self.assertTrue(c.endswith(f"({i}/{len(chunks)})"))
            self.assertLessEqual(len(c), 4000 + 10)

    def test_table_split_repeats_header(self):
        rows = "\n".join(f"| 12-{i:02d} | {i} |" for i in range(1, 29))
        chunks = mf.split_message(f"| 日期 | 值 |\n|---|---|\n{rows}",
                                  limit=120)
        self.assertGreater(len(chunks), 1)
        for c in chunks:
            self.assertIn("| 日期 | 值 |", c)

    def test_fence_not_split_internally(self):
        text = "前言\n\n```\n" + "x" * 100 + "\n```\n\n" + "后" * 3900
        chunks = mf.split_message(text)
        self.assertTrue(any("```\n" + "x" * 100 + "\n```" in c
                            for c in chunks))


class TemplateTest(unittest.TestCase):
    def test_analysis_single_bubble_prototype_shape(self):
        text = bs.render_analysis(GOLD_SPEC)
        self.assertEqual(len(bs.split_message(text)), 1)
        for needle in ("**短线偏弱", "## 一、关键指标", "· **国内 Au99.99**", "▼ 12-16，-0.32%", "`795.88 元/克`",
                       "~~811~~", "## 二、近期走势", "| 日期 | 收盘 |", "## 三、为什么偏弱", "· **1. 弱修复**",
                       "## 四、接下来看什么", "· **偏弱**：跌破 790；看下一支撑", "## 五、判断", "· **短期**",
                       "> 以上是走势梳理", "---\n**确认方向**",
                       "**一、目的**\n　**1️⃣ 了解走势（默认）**\n　**2️⃣ 准备买入**"):
            self.assertIn(needle, text)
        self.assertNotIn("```", text)  # no code-block fake card

    def test_important_quote_and_options(self):
        out = bs.render_important("repayment", "工行 12-20 还款",
                                  ["**金额**：见账单"], action="提前还款",
                                  options=["已还", "提醒我"])
        self.assertTrue(out.startswith("**💳 工行"))
        self.assertIn("> 需要你做：提前还款", out)
        self.assertIn("· **金额**：见账单", out)
        self.assertIn("---\n👉 回数字选择\n**1️⃣ 已还**\n**2️⃣ 提醒我**", out)

    def test_help_status_sections(self):
        self.assertTrue(bs.render_help().startswith("## 帮助"))
        self.assertTrue(bs.render_status(False, 0, None)
                        .startswith("## 🟢 状态"))

    def test_approval_card_numbered_digits_only(self):
        out = bs.render_approval_request(
            {"summary": "删文件", "code": "AB12CD",
             "expires_at": "2026-12-17T05:00:00+08:00"})
        self.assertIn("## 🔐 需要批准 #AB12CD", out)
        self.assertIn("> 超时", out)
        self.assertTrue(out.endswith("👉 回数字选择\n**1️⃣ 批准**\n**2️⃣ 拒绝**"))
        self.assertNotIn("```", out)


class EmojiSymbolTest(unittest.TestCase):
    def test_cleaning_keeps_emoji_and_symbols(self):
        text = "## 📊 一、指标\n**价**：`795.88`（▼ -0.32%）→ 观察 · ⚠️"
        self.assertEqual(mf.clean_markdown(text), text)

    def test_analysis_density_one_anchor_per_section(self):
        # owner 2026-12-17 simple-and-readable: no per-section
        # emoji, points are line-leading "·", scenarios are not
        # a table (tables only for data comparison: trend stays).
        text = bs.render_analysis(GOLD_SPEC)
        for icon in ("📊", "📈", "🔎", "🧭", "⚖️", "❓", "⚠️"):
            self.assertNotIn(icon, text)
        self.assertNotIn("| 情景 |", text)
        self.assertIn("| 日期 | 收盘 |", text)
        point_lines = [ln for ln in text.splitlines()
                       if ln.startswith("· ")]
        self.assertGreaterEqual(len(point_lines), 6)

    def test_keycap_bold_options_everywhere(self):
        # help/status/pause options, questionnaire options: keycap+bold,
        # no plain "回 1 …" left; cleaning keeps keycaps and bold.
        for out in (bs.render_help(), bs.render_status(False, 0, None)):
            self.assertIn("👉 回数字选择\n**1️⃣ ", out)
            self.assertNotIn(" · **", out)  # never inline-squeezed
            self.assertEqual(mf.clean_markdown(out), out)
        q = bs.render_questionnaire(GOLD_SPEC["questionnaire"])
        self.assertIn("**2️⃣ 1–3 个月（默认）**", q)
        self.assertEqual(mf.clean_markdown(q), q)

    def test_options_one_per_line_and_breaks(self):
        # owner 2026-12-17: keycap replaces serial, one option per
        # line, blank line between questionnaire items/sections.
        q = bs.render_questionnaire(GOLD_SPEC["questionnaire"])
        # owner screenshot 2026-12-17: Arabic question numbers above
        # keycap options confused the digit-string mapping; question
        # ordinals are Chinese, options indent under their question,
        # and the reply instruction sits on its own line.
        self.assertIn("**确认方向**\n回数字串，如 121；或回「就按默认」\n\n"
                      "**一、目的**\n　**1️⃣ 了解走势（默认）**\n"
                      "　**2️⃣ 准备买入**\n\n**二、周期**", q)
        self.assertNotIn("**1. ", q)
        self.assertNotIn(" · **", q)
        text = bs.render_analysis(GOLD_SPEC)
        self.assertIn("\n\n## 一、关键指标", text)
        self.assertIn("---\n**确认方向**", text)
        self.assertEqual(mf.clean_markdown(text), text)

    def test_status_and_receipt_anchors(self):
        self.assertIn("· **普通提醒**：开启", bs.render_status(False, 0, None))
        self.assertIn("· **普通提醒**：已暂停", bs.render_status(True, 0, None))
        self.assertNotIn("🔔", bs.render_status(False, 0, None))
        self.assertTrue(bs.render_approval_receipt(True, "x", "AB")
                        .startswith("**✅ 已批准 #AB**"))
        self.assertTrue(bs.render_approval_receipt(False, "x", "AB")
                        .startswith("**✖️ 已拒绝 #AB**"))


class SimpleDotTest(unittest.TestCase):
    def test_dot_points_in_templates(self):
        # owner 2026-12-17: simple & readable, key points as
        # line-leading "·" one per line across templates.
        self.assertIn("· **状态**：", bs.render_help())
        self.assertIn("· **在线**：正常", bs.render_status(False, 0, None))
        appr = bs.render_approval_request(
            {"summary": "删文件", "code": "AB12CD",
             "expires_at": "2026-12-17T05:00:00+08:00"})
        self.assertIn("· **操作**：删文件", appr)
        self.assertIn("**1️⃣ 批准**", appr)  # keycap options kept
        imp = bs.render_important("gold", "金价提醒",
                                  ["**现价**：795.88", "· 已带点不重复"])
        self.assertIn("· **现价**：795.88", imp)
        self.assertIn("\n· 已带点不重复", imp)
        self.assertNotIn("· · ", imp)
        for out in (bs.render_help(), appr, imp):
            self.assertEqual(mf.clean_markdown(out), out)


class InteractionTest(unittest.TestCase):
    def setUp(self):
        for name in os.listdir(bs.APPROVALS_DIR) \
                if os.path.isdir(bs.APPROVALS_DIR) else []:
            os.remove(os.path.join(bs.APPROVALS_DIR, name))

    def test_approval_synonym_single_pending(self):
        a = bs.create_approval("测试操作", 30)
        res = bs.handle_command(OWNER, "批准")
        self.assertTrue(res["handled"] and res["ok"])
        self.assertIn(f"#{a['code']}", res["reply"])
        self.assertEqual(bs._load_approval(a["code"])["status"],
                         "approved")

    def test_approval_synonym_ambiguous_never_decides(self):
        a1 = bs.create_approval("操作一", 30)
        a2 = bs.create_approval("操作二", 30)
        res = bs.handle_command(OWNER, "拒绝")
        self.assertEqual(res["action"], "approval_ambiguous")
        self.assertEqual(bs._load_approval(a1["code"])["status"],
                         "pending")
        self.assertEqual(bs._load_approval(a2["code"])["status"],
                         "pending")

    def test_approval_numbered_form_and_single_use(self):
        a = bs.create_approval("测试操作", 30)
        res = bs.handle_command(OWNER, f"拒绝 #{a['code']}")
        self.assertTrue(res["ok"])
        res2 = bs.handle_command(OWNER, f"批准 #{a['code']}")
        self.assertFalse(res2["ok"])

    def test_questionnaire_digit_string_and_default(self):
        qs = bs.set_questionnaire(OWNER, GOLD_SPEC["questionnaire"])
        self.assertTrue(qs)
        res = bs.handle_command(OWNER, "就按默认")
        self.assertEqual(res["action"], "questionnaire")
        self.assertEqual(len(res["answers"]), 2)

    def test_bare_digit_no_menu_is_chat(self):
        res = bs.handle_command(OWNER, "1")
        self.assertFalse(res["handled"])
        self.assertEqual(res["reason"], "chat")

    def test_stranger_zero_trigger(self):
        for text in ("帮助", "状态", "批准", "1"):
            res = bs.handle_command(STRANGER, text)
            self.assertFalse(res["handled"], text)

    def test_false_trigger_stays_chat(self):
        for text in ("指令体系是怎么做的？", "批准一下这个方案吧"):
            res = bs.handle_command(OWNER, text)
            self.assertFalse(res["handled"], text)


if __name__ == "__main__":
    unittest.main()
