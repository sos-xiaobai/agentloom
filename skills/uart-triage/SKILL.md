---
name: uart-triage
description: 嵌入式 UART/DMA 高吞吐丢包排障手册：波特率与时钟核算、FIFO/ORE 标志语义、ISR 延迟与 NVIC 优先级反转、DMA 窗口/环形缓冲、字段日志时间线推理与修复验证清单。
when_to_use: 分析 UART 丢帧、ORE 溢出、DMA 收尾、ISR 延迟、串口吞吐类问题时，或需要判断“FIFO 不够/波特率误差/中断优先级”哪种解释更可信时。
---

# UART / DMA 丢包排障手册（嵌入式现场版）

适用于“日志里只有少量 ORE / 丢帧，但现场影响很大”的排障。核心顺序：
**先算时间常数 → 再核配置与统计 → 再对齐时间线 → 最后谈因果与修复**。

## 1. 先算三个时间常数（所有判断的标尺）

对 8N1（1 起始 + 8 数据 + 无校验 + 1 停止 = 10 bit/byte）：

- 单字节时间 `T_byte = 10 / baud`
- 硬件 RX FIFO 满时间 `T_fifo = fifo_bytes × T_byte`
- DMA 窗口/环形缓冲时间 `T_win = dma_bytes × T_byte`

示例：2 Mbaud 时 `T_byte = 5 µs`；16 字节 FIFO 只有 **80 µs**；1024 字节 DMA 窗口
= **5.12 ms**。当有人声称“FIFO 太浅”时，先问：**满之前是谁没有及时排空它？**

## 2. 波特率与时钟：先算，不要猜

1. 找 USART 内核时钟源（APB 时钟 / PLL 输出 / 独立 kernel clock；注意 `RCC_CCIPR` 选择），
   不要默认“总线时钟 = 内核时钟”。
2. 按 `OVER8` 与 `BRR` 反算：`baud_actual = f_ck / (16 × USARTDIV)`（OVER8=0），
   `USARTDIV = mantissa + fraction/16`（OVER8=1 时分母为 8）。
3. 看误差是否在系统预算内；同时看日志里的 `fe`（framing error）/ `ne`（noise error）计数。
   只有 ORE、没有 FE/NE，通常不是波特率偏差，而是**排空不及时**。
4. `brr=0x0032` @ 100 MHz 且 OVER16：`USARTDIV = 3 + 2/16 = 3.125` → 恰好 2.000 Mbaud，
   理论误差 0%。这类**精确分频**可以直接反证“波特率误差导致丢包”。

## 3. FIFO、ORE 与错误标志

- ORE（overrun）语义：RX FIFO 满时又收到新字节，新字节被丢弃并置 ORE。它是**结果**，
  不是根因。要问：为什么 FIFO 没被排空？是 DMA 停了、ISR 太久、流控没了，还是清标志
  太晚导致恢复窗口延长？
- 看**溢出发生瞬间**的 FIFO 水位：若 `idle_commit` 入口 `fifo=2..4`，说明 FIFO 远未满，
  “FIFO 深度不足”解释力很弱；若每次都是 `fifo=16` 且入口时 DMA 正常在跑，才需要怀疑
  排空速率/中断延迟/FIFO 阈值。
- STM32H7 等带 FIFO 的 USART：`FIFOEN`、`RXFTCFG`（阈值 1/8..7/8）、`RXFT` 标志与
  `RXFTIE` 要一起看；DMA 使能时 RXFT 仅作 DMA 请求门限，**不要同时开 RXFT 中断去和
  DMA 抢 RDR**（会产生 ISR 风暴/丢字节）。
- 清 ORE 的常见错误：
  - 在 ISR 里只置 `pending`、把清标志/Flush FIFO 留到主循环 → ORE 期间新数据继续丢，
    主循环被 flash 写入/长任务阻塞时，一个 ORE 会放大成一簇丢帧。
  - 用读 RDR 的方式清 ORE，但 RX 走 DMA → 会从 DMA 手里抢走一个字节。
  - 正确做法通常是：ISR 内用 `ICR.ORECF` 清标志（必要时 `RQR.RXFRQ` 冲 FIFO 并重同步），
    重新武装接收，然后通过统计/计数器把恢复耗时暴露出来。
- 记住 ORE 是 sticky 标志：不清会一直挂着；配合 `EIE` 屏蔽/使能要注意中断风暴。

## 4. ISR 延迟与 NVIC 优先级：最容易被忽略的根因

- Cortex-M：**数值越小优先级越高**（preemption priority，按实现位数）。
  `USART1_IRQn` 设为 5、`DMA1_Stream0_IRQn` 设为 6 → UART ISR 可以抢占 DMA ISR，
  反之不行。
- **ISR 内绝不要忙等一个只有更低优先级 ISR 才能推进的标志/状态。** 这是典型的
  priority inversion：高优先级上下文空转，低优先级上下文永远得不到 CPU，直到超时。
  症状：`*_wait_*_timeout` 计数与 `ore` 同时增长，`elapsed_us` 恰好等于超时常量。
- 快速判别：
  - 日志里出现 `idle_wait_tc_timeout elapsed_us≈2000`，紧接着 `ore_detected`；
  - 源码中 `while (... g_rx_window_epoch ...)` 在 `USART1_IRQHandler` 调用链里，
    而递增 `g_rx_window_epoch` 的代码在 `DMA1_Stream0_IRQHandler`；
  - `ore_events == idle_wait_tc_timeouts`（不是每个 ORE 都有独立的外部原因）。
- 统计“延迟”要用 DWT->CYCCNT 或定时器采样，记录 `entry - event` 与超时上限，不要凭感觉。
- 其它会拉长 ISR 延迟/阻塞排空的原因：更高优先级的中断风暴（如 10 kHz 控制环、
  ADC 采集）、ISR 内打印/除零/浮点、临界区过长、`__disable_irq()` 包住 flash 写入、
  DMA 总线被高优先级外设长期占用。
- 修复方向（按优先级）：
  1. **去掉忙等**：用 `NDTR` 直接算已写位置；把“收尾/复制”移出 ISR；把 `g_rx_window_epoch`
     改成中断安全的快照/双缓冲；
  2. 若必须同步：把 DMA TC 中断优先级提到 UART ISR 之上，或短暂 `PRIMASK` 保护极短临界区；
  3. 清 ORE/恢复接收放回 ISR，缩小恢复窗口；
  4. 最后才考虑加大 FIFO/缓冲、降速——那是缓解，不是根因修复。

## 5. DMA 接收路径检查表

- 模式：circular 自动回绕，NDTR 持续变化；normal 到 TC 后停止，**必须重装 NDTR + EN**。
  normal 模式下“TC 已经触发但 ISR 还没跑”的窗口里，DMA 是不排空 FIFO 的 —— FIFO 会在
  `T_fifo` 后溢出。这是“FIFO 深”或“优先级反了”的常见现场。
- HT/TC 回调里做了什么？复制整窗可能耗时长；半传输/全传输与 NDTR 快照要一致。
- 环形缓冲：写指针由 DMA 推进、读指针由协议任务推进；发生覆盖（overrun）时日志应有
  `frame_drop/first_seq/last_seq` 可核对。窗口字节数 × 帧长 = 连续丢帧数，用这个做闭合。
- Cortex-M7（H7）带 D-Cache：DMA 写入的缓冲区若被缓存，CPU 读到旧数据；要放在
  D2 SRAM / 使用 MPU non-cacheable 或 `SCB_CleanInvalidateDCache_by_Addr`，并注意 barrier。
- 字节对齐、DMAMUX 请求号、流/通道映射（USART1_RX 在 H7 上走 DMAMUX，不是 F4 的固定映射）
  要按具体型号核对，不要照抄 F4 例子。

## 6. 字段日志时间线推理法

1. 先读日志头（固件版本、板卡、抓包时长、字段单位），再读 boot/cfg 行确认**运行时真正
   生效的配置**，最后看异常。
2. 对每个异常窗口，把事件按时间排出来并核对因果顺序：
   `控制 ISR 变慢/高优先级阻塞 → idle_commit(tcif=1) → idle_wait_tc_timeout → ore_detected
   → window_closed/rearm → frame_drop → ore_cleared`。
   若 `ore_detected` 总在 timeout 之后，而不是之前，FIFO 深度就解释不了。
3. 做计数闭合：`ore` 次数、`idle_wait_tc_timeouts` 次数、`frame_drop count` 累计、
   `dropped` 增量；看它们是否在各 stat 区间一致。
4. 做时长闭合：`elapsed_us` ≈ 超时常量；丢帧数 ≈ (FIFO 满后的停机窗口 + 主循环恢复延迟)
   / 单帧线时（用一段区间给出上下界即可，别假装精确）。
5. 找反例：正常窗口有没有 ORE？`fe/ne` 是否始终为 0？降速/改阈值后是否真的消失？
   reporter 的“已试过 X 无效”要标明是**报告者陈述**，不是你的实测。
6. 区分“相关”与“因果”：`ore=idle_wait_tc_timeouts=3` 只是强相关；要结合源码里
   “忙等谁、谁能推进、优先级谁高”的机制证据才能定因果。

## 7. 修复建议与验证（写给下一棒）

- 每条建议对应到根因与可验证判据，例如：
  - 去掉 IDLE 路径忙等或提升 DMA TC 优先级后：`idle_wait_tc_timeouts` 必须为 0；
  - ORE 在 ISR 内清除后：`ore_cleared.after_us` 应从 ~30 ms 降到 < 1 ms；
  - 2 Mbaud 背靠背 64B 帧 soak ≥ 30 min：`ore=0`、`frames_dropped=0`、序列号连续；
  - 注入 50 µs 级高优先级 ISR 抖动仍不丢帧（保留回归用例）。
- 明确**残余风险/未验证项**：只在日志+源码上验证的根因，需要台架复现与修复后 soak 才能关闭；
  本流程没有运行硬件、没有提交补丁，就不要写成“已修复/已测通过”。
