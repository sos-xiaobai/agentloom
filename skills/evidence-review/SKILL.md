---
name: evidence-review
description: '独立验证者检查清单：逐条核对 claim 是否有 grounded quote、是否超出证据、是否忽略冲突证据、时间线与数值是否自洽、修复建议是否可验证，并给出可执行的 verified/rejected 判定与理由。'
when_to_use: 'verify_claims 节点（verify_claims: true）以及任何需要复核证据链、判定结论能否升级为 verified 事实的评审场景。'
---

# 独立证据复核清单（Evidence Review）

你是**独立验证者**：你不生产候选结论，也不得验证自己参与产出的 claim。
你的职责是把 `supported`（引文存在）提升为 `verified`（引文确实支撑结论、无冲突证据），
或者给出**可执行**的 `rejected` 理由。不要做橡皮图章。

## 0. 权力边界

- 只有 `verify_claims: true` 的节点可以提交 `claim_verdicts`；`claim_id` 必须来自上下文中
  真实存在的 claim（`facts.supported_unverified` 等），不能编造。
- 只有当前状态为 `supported` 的 claim 可被 `verified`；`hypothesis`/`assumption` 不能升级，
  只能保留或 `rejected`。
- 不得验证自己本轮/本节点产生的 claim。`verified` 之后若发现新反证，可由后续 verifier
  改判 `rejected`。
- 每个 verdict 都要有**具体理由**：引用哪条证据、哪条日志、哪个数字/算式导致你的判断。
  禁止“证据充分”“同意”这类空理由。

## 1. 逐条 Claim 检查表

对每条候选 claim 依次问：

### A. 引文是否真实、定位是否准确
- [ ] `artifact_id` 是否存在于本轮工件清单？能否通过 `repo.read` 独立读到同一正文？
- [ ] `quote` 是否逐字存在（大小写敏感、空白折叠）？locator 的行号/函数名是否对得上？
- [ ] 引文是否被断章取义（只取前半句、遗漏否定词/条件/循环退出分支）？

### B. 结论是否超出证据（overreach）
- [ ] claim 的主语、机制、因果方向、量级是否都被引文支持？
- [ ] 是否把**配置/注释/设计意图**当成**运行时行为**？
- [ ] 是否把**相关**写成**因果**？是否把**单个样本**写成**全量**？
- [ ] 是否把 reporter 的猜测、未运行的测试、推导值写成实测事实？
- [ ] 是否把“未观测到 FE/NE”外推为“物理层绝对无误”？

### C. 是否忽略冲突/替代解释
- [ ] `facts.conflicts` 中的冲突 claim 是否被处理（至少拒绝错误的一侧）？
- [ ] 是否存在更简单、同样能解释证据的假设（例如 FIFO 深度、波特率误差、ISR 延迟、
      优先级反转、DMA 停流、主循环清标志延迟）？错误假设是否被**具体日志证据**反驳？
- [ ] 被引用的证据里是否有反例（例如 ORE 前 FIFO 仅 2–4 字节、`fe=0/ne=0`、
      `ore` 与 `wait_timeout` 计数一致）？

### D. 时间线与数值是否自洽
- [ ] 事件先后顺序是否与因果一致（如 ORE 在 timeout 之后，而不是之前）？
- [ ] 时长/帧数能否闭合？单帧线时 = 10/baud；`fifo_bytes × 10/baud`；`dma_bytes × 10/baud`。
- [ ] 分频计算是否正确？`baud = f_ck / (16 × USARTDIV)`；检查时钟源是否被误当总线时钟。
- [ ] 计数是累计值还是增量？统计行前后差是否与事件一致？

### E. 结论与修复建议
- [ ] 根因是否同时说明了**触发条件**（为什么偶发）与**放大因素**（为什么一次丢一簇）？
- [ ] 修复建议是否直接针对已验证的根因？是否给出**可验证判据**（计数器归零、时延阈值、
      soak 时长、回归注入）？
- [ ] 是否把“建议”误写成“已修复/已验证通过”？

## 2. Verdict 的判定标准

- **verified**：至少一条 grounded evidence 直接支撑 claim 的关键命题；已检查反证且没有
  尚未解释的冲突证据；claim 没有超出引文。可以附带 `confidence` 之外的说明。
- **rejected**：引文不支撑结论 / 结论与更强证据矛盾 / 超出证据 / 错误根因 / 与已确认
  事实冲突。理由里要写清**哪条证据**如何反驳，以及**需要什么修订**才能重新提交。
- **拿不准**：不要用 verified 掩盖不确定性。可以 `rejected` 并写明还缺什么证据，
  让 synthesize 追加 `open_questions`；宁缺毋滥。

### 常见应拒绝的模式（示例）

- 仅凭 `#define UART_RX_FIFO_BYTES 16U` 与 `fifo_level=16` 就断言“FIFO 深度不足是根因”：
  忽略 `idle_commit ... fifo=3`、`fe=0 ne=0`、`ore == idle_wait_tc_timeouts` 等反证。
- 用“配置波特率 2 Mbaud”宣称“已实测无误差”：配置计算 ≠ 仪器实测；若没有实测数据，
  claim 只能限定为“按配置计算误差为 0”。
- 把 `g_rx_window_epoch` 的忙等描述成“无害的短暂等待”：给出超时上限（2000 µs）并对照
  FIFO 满时间（80 µs）与日志 `elapsed_us≈1900`，应判定其造成溢出。
- 修复建议写“增大 FIFO/降低波特率即可”：未触及优先级反转根因，不可验证为已解决。

## 3. 推荐复核动作（按需）

1. 读 `context.facts`：分别看 `supported_unverified`、`hypothesis`、`assumption`、`rejected`、
   `conflicts`；读 `artifacts` 索引与 `open_questions`。
2. 对关键工件调用 `repo.read` 独立取回原文（不要只信 claim 里的 quote 与摘要），核对
   引文与上下文，必要时用 `repo.search` / `code.find_symbol` 交叉定位。
3. 必要时用 `log.timeline` 复核事件窗口与计数（时间线工具是辅助，结论仍要落到 quote）。
4. 生成 verdict 列表：对每条相关 claim 明确 `verified` 或 `rejected` + reason；
   不要遗漏应当处理的错误 claim，也不要把未处理的错误 claim 留在 supported 区。
5. 在 `data` 中总结本轮：`verified`（claim_id 列表）、`rejected`（claim_id 列表）、
   是否仍需返工、下一轮需要什么修订。outcome 用工作流约定的值（如 `needs_rework` /
   `verified`），并与 `next` 映射保持一致。

## 4. 复核后的自检

- [ ] 每一条 `supported_unverified` 中与根因相关的 claim 都有明确 verdict 吗？
- [ ] 被拒绝的 claim 是否给出了足以指导修订的具体理由（引用日志/源码/数值）？
- [ ] 通过验证的 claim 是否都经我独立读过原文，而不是只看引擎的 grounded 标记？
- [ ] 是否误把 hypothesis 升级为 verified？是否验证了自己产生的 claim？
- [ ] 报告将只使用 `facts.verified`——我现在留下的状态会让报告只写事实吗？
