# demo_snapshots — 真实 run 快照样例（供 UI / 文档参考）

由 `scripts/run_demo.py --url` 驱动一个真实 AgentLoom server（`FirmwareMockProvider` + `examples/firmware/mcp_server.py`）后，通过 `GET /api/v1/runs/{id}` 与 `/events` 抓取；**不是手写 mock**。这是当前模板（报告约 14.6–15.1k 字符）下的点快照。

| 文件 | run_id | 状态 | 关键计数 | 说明 |
|---|---|---|---|---|
| `completed_run.json` | `run_91ccccfa8f83` | completed | verified 9 / rejected 2；synthesize×2、verify×2；events=124；17 artifacts；report=14597 chars | normal 场景：真实环回 1 次 → gate 批准 → report → finish。含 `run.result` 与 `kind=report` 最终报告。 |
| `blocked_gate_run.json` | `run_96596517ac33` | blocked | verified 9 / rejected 2；synthesize×2、verify×2 | 停在 `review_gate`（open human_gate，options=approve/reject）；无最终报告、`run.result=null`。 |
| `blocked_stuck_run.json` | `run_7daeb2231b43` | blocked | verified 7 / rejected 4；synthesize visits 3/3 | `scenario=stuck`：重复错误根因触发 `loop_limit_exceeded`（node=synthesize），等待 `/retry` + guidance 恢复。 |
| `completed_events.json` | 同 completed | — | 124 条事件，seq 1..124 | `GET /events?after_seq=0&limit=5000` 全量，可直接做事件流/审计 UI 的真数据。 |

## 字段提示

- `run.result` 只在终态出现（completed/failed）；blocked 的 run 为 `null`。
- `claims[].evidence[]` = `{artifact_id, locator, quote, state}`；verified claim 的证据全部 `grounded`。
- `reports/issue-247.md` 的 artifact `kind=note`；唯一 `kind=report` 的是最终报告（title 含「根因分析报告」）。
- `nodes.synthesize.attempts[].context_manifest` 含 `guidance_ids` / `guidance_applied` / `fact_counts` / `skills_loaded` / `tools` / `trimmed`（预算裁剪）等；`attempts[].data` 与 `attempts[].tool_calls` 记录每轮输出与工具调用。
- gate 的 blocker：`kind=human_gate`、`status=open`、`options=[approve, reject]`、`details.prompt` 为 gate 文案。
- `run.result.data.report_markdown` 为完整 Markdown（约 14.6–15.2k 字符；与 `kind=report` artifact 正文一致）。**注意**：快照 `nodes.report.attempts[].data.report_markdown` 被 `Attempt.data` 截断为前 4000 字符 + `…[truncated]`（runtime 的 `_truncate_data`），完整报告请读 `run.result.data.report_markdown` 或 `GET /artifacts/{report_artifact_id}`；`run.result.data` 本身不截断（`_cap_result_data` 仅深拷贝）。
- `run.result.verified_claims` 仅含 status=verified 的 9 条；`unverified_claims` 为空（本流程所有 supported 都被处理）；`rejected_claims` 含错误 root 与 fifo hypothesis（stuck 的 blocked 快照含 3 条重复错误 root + hypothesis）。

## 重跑（不改动已有 run，只新增）

```bash
# 终端 A：用已运行的 server，或自己起一个
python -m agentloom serve --config agentloom.yaml                # http://127.0.0.1:8765
# 或：python scripts/run_demo.py --serve-only --port 8765

# 终端 B：
python scripts/run_demo.py --url http://127.0.0.1:8765 --scenario all
python scripts/run_demo.py --url http://127.0.0.1:8765 --scenario blocked-at-gate
```

注：快照是时间点抓取（来自一个临时 data_dir 的 server，run id 不会出现在你本机 `.agentloom`）；实时数据请直接连 server 或重跑。`docs/demo-walkthrough.md` 有完整场景与验收说明。
