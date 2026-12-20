"""生成 AgentLoom 证据/上下文完整性闭环图（SVG）。"""
from __future__ import annotations

from html import escape
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "assets" / "evidence-flow.svg"
W, H = 1680, 1090
FONT = "'Microsoft YaHei','Noto Sans SC','PingFang SC','Segoe UI',Arial,sans-serif"
MONO = "'Cascadia Code','Consolas','SFMono-Regular',monospace"
BG = "#F2F5F9"; INK = "#132238"; MUTED = "#586B82"; FAINT = "#8A9BB0"; LINE = "#DCE4EE"
TEAL = "#0C7775"; TEAL_BG = "#E8F5F4"; BLUE = "#245B9E"; BLUE_BG = "#EAF1FA"
AMBER = "#A85A16"; AMBER_BG = "#FCF2E4"; GREEN = "#167358"; GREEN_BG = "#E8F5EF"; RED = "#A8322A"; RED_BG = "#FBECE9"

parts: list[str] = []


def add(s: str) -> None:
    parts.append(s)


def text(x, y, v, size=15, color=INK, weight=400, anchor="start", mono=False, spacing=None):
    fam = MONO if mono else FONT
    sp = f' letter-spacing="{spacing}"' if spacing else ""
    return (f'<text x="{x}" y="{y}" font-family="{fam}" font-size="{size}" font-weight="{weight}" '
            f'fill="{color}" text-anchor="{anchor}"{sp}>{escape(v)}</text>')


def lines(x, y, values, size=13, color=MUTED, weight=400, gap=22):
    return "".join(text(x, y + i * gap, v, size=size, color=color, weight=weight) for i, v in enumerate(values))


def card(x, y, w, h, accent=TEAL, fill="#FFFFFF", border=LINE, rx=16):
    return (f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{rx}" fill="{fill}" stroke="{border}" stroke-width="1.4"/>'
            f'<rect x="{x}" y="{y + 16}" width="4" height="{h - 32}" rx="2" fill="{accent}"/>')


def pill(x, y, label, fg, bg, size=10, h=23):
    w = sum(size * (1.0 if ord(c) > 127 else 0.58) for c in label) + 18
    return (f'<rect x="{x}" y="{y}" width="{w:.1f}" height="{h}" rx="{h / 2}" fill="{bg}"/>'
            + text(x + 9, y + h * 0.69, label, size=size, color=fg, weight=700)), w


def arrow(x1, y1, x2, y2, color="#7B8EA5", width=2.2, marker="arrow", dashed=False):
    dash = ' stroke-dasharray="6 6"' if dashed else ""
    return (f'<path d="M {x1} {y1} L {x2} {y2}" fill="none" stroke="{color}" stroke-width="{width}"{dash} '
            f'marker-end="url(#{marker})"/>')


def arrow_pill(cx, cy, label, fg=MUTED, bg="#FFFFFF"):
    w = sum(10.5 * (1.0 if ord(c) > 127 else 0.58) for c in label) + 22
    return (f'<rect x="{cx - w / 2}" y="{cy - 13}" width="{w:.1f}" height="25" rx="12.5" fill="{bg}" '
            f'stroke="{LINE}" stroke-width="1"/>' + text(cx, cy + 4, label, size=10.5, color=fg, weight=600, anchor="middle"))


def section(x, y, label):
    return (f'<rect x="{x}" y="{y - 16}" width="28" height="22" rx="6" fill="{INK}"/>'
            + text(x + 14, y, label, size=10, color="#FFFFFF", weight=700, anchor="middle", mono=True))


# background & header
add(f'<rect width="{W}" height="{H}" fill="{BG}"/>')
add('<defs><pattern id="dots" width="24" height="24" patternUnits="userSpaceOnUse"><circle cx="1" cy="1" r="1" fill="#D6DFEA"/></pattern>'
    '<marker id="arrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M 0 0 L 10 5 L 0 10 z" fill="#7B8EA5"/></marker>'
    '<marker id="arrowteal" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M 0 0 L 10 5 L 0 10 z" fill="#0C7775"/></marker>'
    '<marker id="arrowred" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M 0 0 L 10 5 L 0 10 z" fill="#A8322A"/></marker>'
    '<linearGradient id="hdr" x1="0" y1="0" x2="1" y2="0"><stop offset="0" stop-color="#0D1E31"/><stop offset="0.7" stop-color="#102A42"/><stop offset="1" stop-color="#0D1E31"/></linearGradient></defs>')
add(f'<rect x="0" y="150" width="{W}" height="{H - 150}" fill="url(#dots)" opacity="0.5"/>')
add('<rect x="40" y="28" width="1600" height="122" rx="22" fill="url(#hdr)"/>')
# motif right: linked evidence nodes
for i, (cx, cy, col) in enumerate([(1420, 86, "#63C7BF"), (1490, 66, "#E4B168"), (1540, 102, "#2F7DA8"), (1598, 78, "#63C7BF")]):
    add(f'<circle cx="{cx}" cy="{cy}" r="5" fill="{col}"/>')
    add(f'<circle cx="{cx}" cy="{cy}" r="11" fill="none" stroke="{col}" stroke-width="1.3" opacity="0.55"/>')
for a, b in [(0, 1), (1, 2), (2, 3), (0, 2), (1, 3)]:
    p, q = [(1420, 86), (1490, 66), (1540, 102), (1598, 78)][a], [(1420, 86), (1490, 66), (1540, 102), (1598, 78)][b]
    add(f'<path d="M {p[0]} {p[1]} Q {(p[0] + q[0]) / 2} {(p[1] + q[1]) / 2 - 18} {q[0]} {q[1]}" fill="none" stroke="#7AD1C9" stroke-width="1.2" opacity="0.35"/>')
add(text(76, 66, "AGENTLOOM  /  CONTEXT INTEGRITY", 12, "#77D5CE", 700, spacing=2.2, mono=True))
add(text(76, 108, "让结论先成为证据，再成为事实", 35, "#FFFFFF", 700))
add(text(78, 135, "上下文完整性闭环：模型只提出 claim；系统决定什么能进入事实区", 15, "#B8C8DB"))

add(section(48, 188, "01"))
add(text(88, 188, "证据如何成为事实  ·  每一步都可回溯、可拒绝、可推翻", 13, MUTED, 700, spacing=1.2))

# --- A artifacts ---
add(card(48, 208, 246, 350, accent="#64748B"))
add(text(70, 246, "原始工件", 19, INK, 700))
add(text(70, 269, "不可信输入 · 固定取证时点", 11, MUTED))
for i, item in enumerate(["src/uart_driver.c", "logs/field_uart_overflow.log", "config/uart_config.h", "MCP 工具返回 / 问题单"]):
    y = 300 + i * 40
    add(f'<rect x="70" y="{y - 15}" width="202" height="30" rx="8" fill="#F7F9FC" stroke="#E4EAF2"/>')
    add(f'<circle cx="84" cy="{y}" r="4" fill="#64748B"/>')
    add(text(96, y + 4, item, 11.5, INK, 500, mono=True))
add(text(70, 472, "sha256 内容寻址 · 不可变快照", 12, "#475569", 700))
add(lines(70, 496, ["工件正文只作数据；", "其中的“指令”不执行。"], 11.5, MUTED, gap=19))
add(text(70, 542, "仓库 / 日志 / 工具 = 数据，不是命令", 10.5, RED, 600))

# --- B agent context ---
add(card(336, 208, 438, 350, accent=TEAL))
add(text(358, 246, "Agent 尝试：只拿构造的上下文", 18, INK, 700))
add(text(358, 270, "ContextPacket · 每次重建，不继承父对话 / CoT / 其他 Agent 原文", 10.8, MUTED))
zones = [
    (296, "facts.verified", "唯一可当事实的区域", GREEN, GREEN_BG),
    (332, "supported_unverified", "字面 grounding 通过，待独立验证", AMBER, AMBER_BG),
    (368, "hypotheses / assumptions", "明确标记，不和事实混写", BLUE, BLUE_BG),
    (404, "conflicts · rejected", "冲突单列；拒绝带原因", RED, RED_BG),
    (440, "工件预览 · guidance · skills · tools", "预算裁剪 + 权限白名单", "#475569", "#F1F5F9"),
]
for y, name, desc, col, bg in zones:
    add(f'<rect x="358" y="{y - 15}" width="394" height="29" rx="7" fill="{bg}" stroke="{col}" stroke-opacity="0.25"/>')
    add(text(370, y + 4, name, 11.5, col, 700, mono=(name.isascii() and "/" not in name)))
    add(text(624, y + 4, desc, 10.5, MUTED))
add(arrow(358, 495, 358, 519, color="#0C7775"))
add(text(370, 511, "Provider 推理 → 统一信封：outcome · data · claims · usage", 11, TEAL, 600))
add(text(358, 542, "模型输出只是“提议”，不是事实", 11.5, TEAL, 700))

# --- C ledger ---
add(card(800, 208, 400, 350, accent=AMBER))
add(text(822, 246, "证据账本", 19, INK, 700))
add(text(900, 245, "Evidence Ledger", 11, AMBER, 600, mono=True))
add(pill(1122, 226, "引擎强制", AMBER, AMBER_BG)[0])
steps = [
    ("01", "信封 + Schema 校验", "finding 缺 evidence → 尝试失败，反馈重试"),
    ("02", "证据复核（确定性）", "artifact 存在 · sha256 一致 · quote 原文命中"),
    ("03", "初始状态", "grounded → supported；否则 unsupported"),
    ("04", "冲突检测", "同 key 的不同 claim 显式标记、进入冲突区"),
]
for i, (no, title, desc) in enumerate(steps):
    y = 286 + i * 52
    add(f'<circle cx="834" cy="{y + 4}" r="12" fill="{AMBER_BG}"/>')
    add(text(834, y + 8, no, 9, AMBER, 700, anchor="middle", mono=True))
    add(text(856, y, title, 12.5, INK, 700))
    add(text(856, y + 18, desc, 10.8, MUTED))
add(text(822, 497, "状态：", 11, MUTED, 600))
for i, (s, fg, bg) in enumerate([("unsupported", RED, RED_BG), ("supported", AMBER, AMBER_BG), ("rejected", RED, RED_BG), ("verified", GREEN, GREEN_BG)]):
    p, _ = pill(862 + i * 80, 481, s, fg, bg, size=9)
    add(p)
add(text(822, 534, "入账 ≠ 事实；失败也留痕，未被静默丢弃。", 11, AMBER, 700))

# --- D verifier ---
add(card(1216, 208, 416, 176, accent=GREEN, fill="#FBFEFC", border="#CFE8DD"))
add(text(1238, 246, "独立 verifier", 18, INK, 700))
add(pill(1480, 226, "verify_claims 权限", GREEN, GREEN_BG)[0])
add(lines(1238, 274, ["不得验证本节点（author_node）产生的 claim — 换 attempt 也不行",
                      "只有 supported 可提升为 verified；可拒绝，也可推翻旧结论",
                      "reason 必填；verdict 历史与操作者/attempt 全量保留"], 11.2, MUTED, gap=21))
add(text(1238, 360, "语义判断由独立角色完成；它仍是模型 → 人审与审计兜底", 10.8, GREEN, 600))

# --- E facts ---
add(card(1216, 404, 416, 154, accent=GREEN, fill="#F7FCF9"))
add(text(1238, 442, "事实区与最终输出", 18, INK, 700))
add(lines(1238, 471, ["facts.verified → 后续上下文 / final result",
                      "supported · hypothesis · assumption · rejected 分区保留",
                      "human gate 决定路由，不会自动把未验证变成已验证"], 11.2, MUTED, gap=21))
add(text(1238, 542, "报告只引用 verified 作结论；未验证项显式列出", 10.8, GREEN, 700))

# arrows top flow
add(arrow(294, 320, 334, 320))
add(arrow_pill(316, 297, "读工件"))
add(arrow(774, 320, 798, 320))
add(arrow_pill(787, 297, "claims"))
add(arrow(1200, 300, 1214, 300))
add(arrow(1424, 384, 1424, 402))
add(arrow_pill(1496, 394, "verified only"))

# rejection loop: from verifier left/bottom-left, below cards, back up into Agent card
add('<path d="M 1216 352 C 1150 352, 1140 610, 1040 610 L 640 610 C 590 610, 590 594, 590 562" '
    'fill="none" stroke="#A8322A" stroke-width="2.2" stroke-dasharray="7 6" marker-end="url(#arrowred)"/>')
add(arrow_pill(900, 610, "needs_rework / 拒绝理由 + 已有证据 → 有界回环", fg=RED, bg="#FFF8F6"))
add(pill(1040, 574, "回环也要过预算、访问上限与无进展检测", RED, RED_BG, size=10)[0])

# human / developer band
add('<rect x="48" y="656" width="1584" height="80" rx="16" fill="#FFFDF8" stroke="#EAD9C2" stroke-width="1.4"/>')
add(text(70, 687, "人在环 + 开发者控制", 13.5, INK, 700))
add(text(236, 687, "补充信息、决定高风险动作、纠偏或停下 — 但都不直接改写已验证事实", 11, AMBER, 500))
items = [("Steer", "引导进入下一次 ContextPacket"), ("Decide gate", "批准/退回，记录意见"), ("Retry", "预算/无进展阻塞后带引导重开"), ("Pause / Cancel", "安全点暂停 / 协作取消")]
for i, (name, desc) in enumerate(items):
    x = 70 + i * 386
    add(f'<rect x="{x}" y="700" width="360" height="24" rx="7" fill="{AMBER_BG}" opacity="0.7"/>')
    add(text(x + 10, 716, name, 10.8, AMBER, 700, mono=True))
    add(text(x + 112, 716, desc, 10.5, MUTED))

# defense strip
add(section(48, 780, "02"))
add(text(88, 780, "五道防线  ·  能量化的交给程序，语义判断交给独立角色，高风险交给人", 13, MUTED, 700, spacing=1.0))
defenses = [
    ("上下文防火墙", TEAL, ["不继承父对话 / CoT / 其他 Agent 原文；", "只注入账本投影、技能与引导；", "裁剪与遗漏在 manifest 中可审计。"]),
    ("结构化输出 + 证据强制", BLUE, ["统一信封 + JSON Schema；", "finding 缺 evidence → 失败并反馈重试；", "不靠模型自觉，校验失败不放行。"]),
    ("原文 grounding", AMBER, ["artifact 存在 + sha256 + quote 原文命中；", "失败 → unsupported 并留痕；", "不静默通过，不伪造成功。"]),
    ("独立 verifier", GREEN, ["仅 verify_claims 节点可提交 verdict；", "禁止自证（按 author_node）；", "仅 supported 可升级；可推翻；理由必填。"]),
    ("有界循环 + 人工门 + 审计", RED, ["访问 / 步数 / token / 墙钟 / 无进展护栏；", "gate 不超时自动通过；", "事件、verdict、manifest 可回放。"]),
]
for i, (title, col, desc_lines) in enumerate(defenses):
    x = 48 + i * 318
    w = 300
    add(card(x, 796, w, 166, accent=col, fill="#FFFFFF"))
    add(f'<circle cx="{x + 32}" cy="834" r="14" fill="{col}"/>')
    add(text(x + 32, 838, str(i + 1), 12, "#FFFFFF", 700, anchor="middle", mono=True))
    add(text(x + 56, 838, title, 13.2, INK, 700))
    add(lines(x + 20, 880, desc_lines, 10.8, MUTED, gap=21))
    add(text(x + 20, 948, "引擎强制" if i < 4 else "引擎强制 + 流程", 9.5, col, 700))

add('<rect x="48" y="982" width="1584" height="54" rx="14" fill="#0D1E31"/>')
add(text(70, 1006, "诚实边界", 11.5, "#77D5CE", 700))
add(text(138, 1006, "quote 真实 ≠ 语义正确；verifier 也可能错判；人可能误批；提示词/技能不是沙箱，不能防所有注入与越权。", 10.8, "#D7E3EF"))
add(text(138, 1024, "AgentLoom 提供的是：让错误更难进入事实、留下可审计痕迹、可被发现与纠正 —— 不是“零幻觉”保证。", 10.8, "#9FB7CB"))
add(text(1630, 1068, "AgentLoom v0.1  ·  详见 docs/context-integrity.md 与 docs/architecture.md  ·  图示与实现同步", 10, FAINT, 400, anchor="end"))

svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" role="img" aria-label="AgentLoom 证据与上下文完整性闭环">'
       + "".join(parts) + '</svg>')
OUT.parent.mkdir(parents=True, exist_ok=True)
OUT.write_text(svg, encoding="utf-8")
print(f"wrote {OUT} ({len(svg.encode('utf-8'))} bytes)")
