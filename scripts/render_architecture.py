"""生成 AgentLoom 架构总览图（SVG），零外部依赖。

用法：python scripts/render_architecture.py
输出：docs/assets/architecture.svg
"""
from __future__ import annotations

from html import escape
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "assets" / "architecture.svg"

W, H = 1680, 1200
FONT = "'Microsoft YaHei','Noto Sans SC','PingFang SC','Segoe UI',Arial,sans-serif"
MONO = "'Cascadia Code','Consolas','SFMono-Regular',monospace"

BG = "#F2F5F9"
INK = "#132238"
MUTED = "#586B82"
FAINT = "#8A9BB0"
LINE = "#DCE4EE"
TEAL = "#0C7775"
TEAL_BG = "#E8F5F4"
BLUE = "#245B9E"
BLUE_BG = "#EAF1FA"
AMBER = "#A85A16"
AMBER_BG = "#FCF2E4"
GREEN = "#167358"
GREEN_BG = "#E8F5EF"
RED = "#A8322A"

parts: list[str] = []


def add(s: str) -> None:
    parts.append(s)


def text(x: float, y: float, value: str, size: int = 15, color: str = INK,
         weight: int = 400, anchor: str = "start", mono: bool = False,
         spacing: float | None = None, opacity: float = 1.0) -> str:
    family = MONO if mono else FONT
    extra = f' letter-spacing="{spacing}"' if spacing else ""
    op = f' opacity="{opacity}"' if opacity != 1.0 else ""
    return (f'<text x="{x}" y="{y}" font-family="{family}" font-size="{size}" '
            f'font-weight="{weight}" fill="{color}" text-anchor="{anchor}"{extra}{op}>'
            f'{escape(value)}</text>')


def lines(x: float, y: float, values: list[str], size: int = 14, color: str = MUTED,
          weight: int = 400, gap: int = 23, anchor: str = "start", mono: bool = False) -> str:
    out = []
    for i, value in enumerate(values):
        out.append(text(x, y + i * gap, value, size=size, color=color, weight=weight,
                        anchor=anchor, mono=mono))
    return "".join(out)


def card(x: float, y: float, w: float, h: float, accent: str = TEAL,
         fill: str = "#FFFFFF", border: str = LINE, rx: int = 16, dashed: bool = False) -> str:
    dash = ' stroke-dasharray="7 6"' if dashed else ""
    return (f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{rx}" '
            f'fill="{fill}" stroke="{border}" stroke-width="1.4"{dash}/>'
            f'<rect x="{x}" y="{y + 18}" width="4" height="{h - 36}" rx="2" fill="{accent}"/>')


def badge(x: float, y: float, label: str, fg: str, bg: str, size: int = 12,
          pad_x: int = 10, h: int = 25, mono: bool = False) -> tuple[str, float]:
    # approximate width: CJK 1.0em, ASCII .56em
    width = 0
    for ch in label:
        width += size * (1.0 if ord(ch) > 127 else 0.58)
    bw = width + pad_x * 2
    out = (f'<rect x="{x}" y="{y}" width="{bw:.1f}" height="{h}" rx="{h / 2}" fill="{bg}"/>'
           + text(x + pad_x, y + h * 0.68, label, size=size, color=fg, weight=600, mono=mono))
    return out, bw


def arrow(x1: float, y1: float, x2: float, y2: float, color: str = "#7B8EA5",
          width: float = 2.0, dashed: bool = False, marker: str = "arrow") -> str:
    dash = ' stroke-dasharray="5 6"' if dashed else ""
    return (f'<path d="M {x1} {y1} L {x2} {y2}" fill="none" stroke="{color}" '
            f'stroke-width="{width}"{dash} marker-end="url(#{marker})"/>')


def label_pill(x: float, y: float, value: str, fg: str = MUTED, bg: str = "#FFFFFF",
               border: str = LINE, size: int = 11) -> str:
    bw = len(value) * size * 0.62 + 22
    return (f'<rect x="{x - bw / 2}" y="{y - 13}" width="{bw}" height="24" rx="12" '
            f'fill="{bg}" stroke="{border}" stroke-width="1"/>'
            + text(x, y + 4, value, size=size, color=fg, weight=500, anchor="middle"))


def section_no(x: float, y: float, no: str, label: str) -> str:
    return (f'<rect x="{x}" y="{y - 16}" width="30" height="22" rx="6" fill="{INK}"/>'
            + text(x + 15, y, no, size=11, color="#FFFFFF", weight=700, anchor="middle", mono=True)
            + text(x + 40, y, label, size=13, color=MUTED, weight=700, spacing=1.5))


# ---------------------------------------------------------------------------
# header
# ---------------------------------------------------------------------------
add(f'<rect width="{W}" height="{H}" fill="{BG}"/>')
# subtle dot grid
add('<defs><pattern id="dots" width="24" height="24" patternUnits="userSpaceOnUse">'
    '<circle cx="1" cy="1" r="1" fill="#D6DFEA"/></pattern></defs>')
add(f'<rect x="0" y="150" width="{W}" height="{H - 150}" fill="url(#dots)" opacity="0.55"/>')

add('<rect x="40" y="28" width="1600" height="128" rx="22" fill="#0D1E31"/>')
add('<rect x="40" y="28" width="1600" height="128" rx="22" fill="url(#hdr)" opacity="0.9"/>')
add('<defs><linearGradient id="hdr" x1="0" y1="0" x2="1" y2="0">'
    '<stop offset="0" stop-color="#0D1E31"/><stop offset="0.7" stop-color="#102A42"/>'
    '<stop offset="1" stop-color="#0D1E31"/></linearGradient>'
    '<marker id="arrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">'
    '<path d="M 0 0 L 10 5 L 0 10 z" fill="#7B8EA5"/></marker>'
    '<marker id="arrowteal" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">'
    '<path d="M 0 0 L 10 5 L 0 10 z" fill="#0C7775"/></marker>'
    '</defs>')

# woven-loom motif, right side of header
add('<g fill="none" stroke-linecap="round" opacity="0.55">')
for i in range(7):
    yy = 52 + i * 13
    col = ["#2FA7A0", "#63C7BF", "#E4B168", "#2F7DA8", "#2FA7A0", "#63C7BF", "#E4B168"][i]
    add(f'<path d="M 1260 {yy} C 1340 {yy - 28}, 1400 {yy + 36}, 1480 {yy + 2} S 1580 {yy - 20}, 1630 {yy + 6}" '
        f'stroke="{col}" stroke-width="2.2" opacity="{0.38 + (i % 3) * 0.12:.2f}"/>')
add('</g>')
for cx, cy, col in [(1280, 86, "#63C7BF"), (1380, 68, "#E4B168"), (1470, 108, "#2F7DA8"), (1570, 82, "#63C7BF")]:
    add(f'<circle cx="{cx}" cy="{cy}" r="5" fill="{col}"/>')
    add(f'<circle cx="{cx}" cy="{cy}" r="10" fill="none" stroke="{col}" stroke-width="1.2" opacity="0.45"/>')

add(text(76, 68, "AGENTLOOM  /  ARCHITECTURE BLUEPRINT", 12, "#77D5CE", 700, spacing=2.2, mono=True))
add(text(76, 110, "AgentLoom 架构总览", 36, "#FFFFFF", 700))
add(text(78, 137, "可观测 · 可干预 · 可移植的多智能体工作流控制面", 16, "#B8C8DB", 400))
add(text(1600, 78, "v0.1 参考实现", 14, "#DCE9F4", 600, anchor="end"))
add(text(1600, 103, "单机控制面  /  适配层可替换", 12, "#93ABC2", 400, anchor="end"))

# ---------------------------------------------------------------------------
# 01 entry
# ---------------------------------------------------------------------------
add(section_no(48, 194, "01", "入口与调用  ·  同一状态，三种触达方式"))

entries = [
    dict(x=48, w=492, title="开发者 · 实时控制台", tag="WEB / SSE", accent=TEAL, bg=TEAL_BG,
         lines=["看：图上游标 · 节点耗时 · 阻塞点 · 证据账本 · 事件流",
                "控：暂停 / 恢复 / 取消 · Steer 引导 · 审批 · 引导重试"],
         foot="不需要读日志或等任务结束；状态实时可见、随时可介入"),
    dict(x=556, w=584, title="宿主 Agent / Lead", tag="MCP · REST", accent=BLUE, bg=BLUE_BG,
         lines=["拆解任务 → 先复用模板，必要时生成并校验新工作流",
                "启动 → wait / 观察阻塞 → steer / 审批 / retry → 取结果与证据"],
         foot="MCP stdio：loom_validate / save / start / wait / steer / decide …"),
    dict(x=1156, w=476, title="CLI / CI / 公司平台", tag="CLI · HTTP", accent=AMBER, bg=AMBER_BG,
         lines=["validate · run · serve · mcp · doctor",
                "把工作流模板纳入代码评审、回归与发布流水线"],
         foot="无厂商锁定：任何能发 HTTP 或说 MCP 的宿主都能接入"),
]
for e in entries:
    add(card(e["x"], 208, e["w"], 148, accent=e["accent"]))
    add(text(e["x"] + 24, 246, e["title"], 20, INK, 700))
    b, bw = badge(e["x"] + e["w"] - 24 - 96, 226, e["tag"], e["accent"], e["bg"], size=11)
    add(b)
    add(lines(e["x"] + 24, 277, e["lines"][:2], 13, MUTED, gap=23))
    add(text(e["x"] + 24, 337, e["foot"], 12, e["accent"], 500))

# arrows entry -> control plane
add(arrow(294, 356, 294, 416, color="#7B8EA5"))
add(arrow(848, 356, 848, 416, color="#7B8EA5"))
add(arrow(1394, 356, 1394, 416, color="#7B8EA5"))
add(label_pill(294, 384, "REST / SSE", bg="#FFFFFF"))
add(label_pill(848, 384, "MCP bridge / REST", bg="#FFFFFF"))
add(label_pill(1394, 384, "CLI / HTTP", bg="#FFFFFF"))

# ---------------------------------------------------------------------------
# 02 control plane
# ---------------------------------------------------------------------------
add('<rect x="48" y="420" width="1584" height="448" rx="22" fill="#FFFFFF" stroke="#D2DDE9" stroke-width="1.6"/>')
add('<rect x="48" y="420" width="1584" height="58" rx="22" fill="#0F2A40"/>')
add('<rect x="48" y="454" width="1584" height="24" fill="#0F2A40"/>')
add('<rect x="72" y="438" width="30" height="22" rx="6" fill="#2FA7A0"/>')
add(text(87, 454, "02", 11, "#062A2A", 700, anchor="middle", mono=True))
add(text(116, 456, "AgentLoom 控制面", 18, "#FFFFFF", 700))
add(text(320, 456, "图执行 + 证据完整性 + 可观测控制  ·  Python 3.11 单进程 · SQLite WAL · 事件溯源 + 快照", 12, "#9FB7CB", 400))
add(text(1608, 455, "所有组件均为替换点", 11, "#7AD1C9", 600, anchor="end"))

row1 = [
    dict(x=72, w=352, title="工作流注册表", tag="DSL", accent=BLUE, bg=BLUE_BG,
         desc=["版本化工作流模板 · 静态校验 · 边编译", "entry / outcome / fork·join / 环护栏"], foot="validate → save(version) → run"),
    dict(x=440, w=368, title="运行管理器 + 调度器", tag="RUNTIME", accent=TEAL, bg=TEAL_BG,
         desc=["显式图调度 · 环回 · 结构化 fork/join", "单写者状态 · token 前沿 · 超时 / 重试"], foot="queued → running ↔ paused → blocked → terminal"),
    dict(x=824, w=352, title="策略与护栏", tag="GUARD", accent=AMBER, bg=AMBER_BG,
         desc=["步数 / 访问 / token / 墙钟 / 并发上限", "无进展检测 · 未匹配 outcome 不静默丢失"], foot="超限就停下并说明原因，等待人决策"),
    dict(x=1192, w=416, title="事件日志 + 快照", tag="AUDIT", accent=GREEN, bg=GREEN_BG,
         desc=["只追加事件（seq 递增）· 状态变更原子落盘", "重启恢复 · SSE 回放 · 可审计执行轨迹"], foot="事实源：快照可由事件重建，控制动作同样入账"),
]
for c in row1:
    add(card(c["x"], 492, c["w"], 112, accent=c["accent"]))
    add(text(c["x"] + 22, 523, c["title"], 16, INK, 700))
    add(badge(c["x"] + c["w"] - 86, 505, c["tag"], c["accent"], c["bg"], size=9)[0])
    add(lines(c["x"] + 22, 550, c["desc"], 12, MUTED, gap=20))
    add(text(c["x"] + 22, 591, c["foot"], 11, c["accent"], 600))

row2 = [
    dict(x=72, w=352, title="Context Builder", tag="CONTEXT", accent=TEAL, bg=TEAL_BG,
         desc=["每个 Agent 只拿最小任务包，不继承父对话", "verified 事实 / 待验证 / 假设 / 冲突 分区"], foot="ContextPacket + manifest：包含什么、裁掉了什么"),
    dict(x=440, w=368, title="证据账本 + 独立验证", tag="EVIDENCE", accent=GREEN, bg=GREEN_BG,
         desc=["claim 入账 → artifact/quote 确定性复核", "verify_claims 权限分离 · 不自证 · 可推翻"], foot="只有 verified 才能进入事实区与最终结论"),
    dict(x=824, w=352, title="工件库", tag="ARTIFACT", accent=BLUE, bg=BLUE_BG,
         desc=["sha256 内容寻址 · 来源节点 / attempt 可追溯", "正文预览受预算约束，完整内容按需读取"], foot="证据的锚点：artifact_id + locator + quote"),
    dict(x=1192, w=416, title="控制面 & 实时投影", tag="CONTROL", accent=AMBER, bg=AMBER_BG,
         desc=["SSE：状态、当前步骤、耗时、阻塞、预算", "pause / resume / cancel / steer / retry / decide"], foot="人机门与打断是一等状态，不是外挂脚本"),
]
for c in row2:
    add(card(c["x"], 618, c["w"], 112, accent=c["accent"]))
    add(text(c["x"] + 22, 649, c["title"], 16, INK, 700))
    add(badge(c["x"] + c["w"] - 94, 631, c["tag"], c["accent"], c["bg"], size=9)[0])
    add(lines(c["x"] + 22, 676, c["desc"], 12, MUTED, gap=20))
    add(text(c["x"] + 22, 717, c["foot"], 11, c["accent"], 600))

# row 3: shared capability catalog + human loop
add(card(72, 744, 748, 100, accent=BLUE))
add(text(94, 774, "共享能力目录", 15, INK, 700))
add(badge(200, 758, "SKILLS + MCP", BLUE, BLUE_BG, size=9)[0])
add(lines(94, 800, ["Skills：按需载入的知识与纪律（渐进披露）  ·  MCP：按节点白名单授权的可执行工具",
                    "同一技能库/工具网关服务所有 Agent；每次调用写入事件与工件来源"], 12, MUTED, gap=20))
add(text(720, 830, "所有 Agent 共享，但权限最小化", 11, BLUE, 600, anchor="end"))

add(card(836, 744, 772, 100, accent=AMBER, fill="#FFFDF9", border="#EAD9C2"))
add(text(858, 774, "人类在环与阻塞恢复", 15, INK, 700))
add(badge(988, 758, "HUMAN-IN-THE-LOOP", AMBER, AMBER_BG, size=9)[0])
add(lines(858, 800, ["human_gate → blocked（阻塞原因持久化）→ 批准 / 退回 / 意见 → 继续",
                    "非 gate 阻塞：补充引导 + 放宽预算 → retry；取消与引导全程审计、不会静默推进"], 12, MUTED, gap=20))
add(text(1586, 831, "可打断、可引导、可解释", 11, AMBER, 600, anchor="end"))

# internal label strip between the panel and adapters
add(arrow(360, 868, 360, 928, color="#7B8EA5"))
add(arrow(848, 868, 848, 928, color="#7B8EA5"))
add(arrow(1402, 868, 1402, 928, color="#7B8EA5"))
add(label_pill(360, 899, "AgentRequest / 信封回传", bg="#FFFFFF"))
add(label_pill(848, 899, "tools/call · artifacts", bg="#FFFFFF"))
add(label_pill(1402, 899, "skills · workflow templates", bg="#FFFFFF"))

# ---------------------------------------------------------------------------
# 03 execution & assets
# ---------------------------------------------------------------------------
add(section_no(48, 900, "03", "执行与能力适配"))
execs = [
    dict(x=48, w=492, accent=TEAL, tag="ADAPTER", title="Agent Provider 适配器",
         body=["请求：AgentRequest（ContextPacket + tools + cancel_event）",
               "适配：公司内部 LLM API / OpenAI-compatible / 确定性 Mock",
               "返回：outcome · data · claims · claim_verdicts · usage"],
         foot="只换 Provider，不需要改图引擎、证据账本或控制台"),
    dict(x=556, w=584, accent=BLUE, tag="MCP / TOOLS", title="MCP 工具与公司工具网关",
         body=["repo.read · log.timeline · code.find_symbol · build / test",
               "工具结果 → 工件 + 证据；工具调用失败 → 重试 / 阻塞，不伪造成功",
               "仓库、日志与工具返回一律按不可信数据处理"],
         foot="能力 ID：mcp:<server>/<tool>；按节点 capabilities 白名单授权"),
    dict(x=1156, w=476, accent=AMBER, tag="REUSABLE", title="Skills 与工作流模板资产",
         body=["firmware-evidence · uart-triage · evidence-review",
               "模板：参数化、版本化、可回归、可复用",
               "一次任务沉淀为模板 + 技能 + 验证样例"],
         foot="复用优先：先找已有模板，不匹配再让 Lead 编写新模板"),
]
for c in execs:
    add(card(c["x"], 932, c["w"], 158, accent=c["accent"]))
    add(text(c["x"] + 24, 968, c["title"], 17, INK, 700))
    add(badge(c["x"] + c["w"] - 100, 944, c["tag"], c["accent"], {"ADAPTER": TEAL_BG, "MCP / TOOLS": BLUE_BG, "REUSABLE": AMBER_BG}[c["tag"]], size=9)[0])
    add(lines(c["x"] + 24, 998, c["body"], 12, MUTED, gap=21))
    add(text(c["x"] + 24, 1068, c["foot"], 11, c["accent"], 600))

# ---------------------------------------------------------------------------
# footer legend
# ---------------------------------------------------------------------------
add('<rect x="48" y="1112" width="1584" height="58" rx="14" fill="#0D1E31"/>')
flows = [
    ("①", "编排", "Lead 拆解 → 校验 → 保存版本 → 启动"),
    ("②", "取证", "Agent 只拿上下文包 → 调 MCP → 产出工件与 claims"),
    ("③", "定事实", "quote 复核 + 独立 verifier → 只有 verified 进入事实区"),
    ("④", "看见与干预", "事件 → SSE → 控制台；控制动作再入事件日志"),
]
xs = [68, 456, 900, 1308]
for (num, title, desc), x in zip(flows, xs):
    add(text(x, 1138, num, 17, "#77D5CE", 700))
    add(text(x + 25, 1138, title, 12, "#FFFFFF", 700))
    add(text(x + 25, 1157, desc, 10.5, "#9FB7CB", 400))
add(text(1630, 1188, "AgentLoom v0.1  ·  独立实现  ·  灵感来自 DeepSeek Harness 的可组合多智能体与工作流机制  ·  详见 docs/architecture.md", 10, FAINT, 400, anchor="end"))

svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" '
       f'role="img" aria-label="AgentLoom 架构总览">'
       + "".join(parts) + '</svg>')

OUT.parent.mkdir(parents=True, exist_ok=True)
OUT.write_text(svg, encoding="utf-8")
print(f"wrote {OUT} ({len(svg.encode('utf-8'))} bytes)")
