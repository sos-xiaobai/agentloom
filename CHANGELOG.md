# Changelog

All notable changes to AgentLoom are documented here. The project follows [Semantic Versioning](https://semver.org/).

## [v0.1.0] — 2026-12-20

First public release: a runnable, portable reference implementation of the AgentLoom multi-agent workflow control plane, plus the design package behind it.

### Added

- **Explicit cyclic workflow graph** (`agent` / `tool` / `human_gate` / `fork` / `join` / `end`) with static validation, outcome transitions, flat fork/join concurrency, and runtime guards (`max_steps`, per-node visits, agent calls, tokens, wall time, no-progress).
- **Evidence ledger & context firewall**: `ContextPacket` + manifest; claim evidence grounding (`artifact_id` + `locator` + `quote`), supported/verified/rejected states, conflict detection (history in snapshot, active-only in context), independent verifier permissions (no self-verification by `author_node`), promotion/downgrade/overturn rules; only `verified` enters the facts zone and `verified_claims`.
- **Durable run control**: SQLite WAL + event log + snapshots + content-addressed artifacts; pause/resume/cancel/steer (queue + interrupt-and-rerun)/retry/decide-gate; SSE live projection; restart recovery (`engine_restart` → explicit blocker → retry).
- **Shared capability layer**: Skills registry with progressive disclosure; MCP stdio client with allowlists and wildcard scopes; tool calls produce artifacts/evidence; real `loom_*` MCP server (17 tools) for host/Lead agents; REST API and CLI (`serve`, `validate`, `run`, `mcp`, `doctor`).
- **Provider adapters**: OpenAI-compatible Provider with tool-calling loop, module-loaded providers, deterministic `FirmwareMockProvider` demo provider, Echo provider.
- **Zero-build Web console**: Chinese developer control room with graph, attempts, Context manifest, evidence ledger, artifact preview, event stream, gate decisions, steer (incl. interrupt), retry, pause/resume/cancel, new-run form, SSE + polling fallback, optional token auth.
- **Embedded demo**: fictional USART1 / DMA issue #247 fixture with real MCP tools (`repo.read`, `repo.search`, `log.timeline`, `code.find_symbol`), three skills, five reproducible scenarios (`resolved`, `blocked-at-gate`, `stuck-then-guide`, `steer`, `minimal`) and a `run_demo.py` driver. Normal run performs a real rework loop and rejects an attractive-but-wrong FIFO hypothesis.
- **Design package**: architecture, frozen contracts/API, anti-hallucination threat model, porting guide, DSL reference, authoring playbook, demo walkthrough, DSH mechanism research, verification report (172/172 acceptance tests, 211/211 demo checks, real Chrome UI UAT), screenshots, architecture/evidence diagrams.
- **Open-source project files**: MIT license, NOTICE, CONTRIBUTING, SECURITY, CHANGELOG, `.gitattributes`, GitHub Actions CI.

### Verified

- 172/172 independent black-box acceptance tests (0 failed / 0 error / 0 skipped), including 3 demo/UI tests with real Chrome CDP.
- 5/5 demo scenarios / 211 checks; resolved: 9 verified / 2 rejected, 124 events, 17 artifacts, 14,597-char report; stuck: `loop_limit_exceeded` → guidance + retry → recovery.
- Two real defects found during independent verification and fixed: retry `last_error` feedback loss; join-to-downstream `branch_results` propagation.
- Explicit known limits: real LLM not live-tested (Mock + fake OpenAI HTTP only), prompt-injection defense is prompt/permission-level, at-least-once side effects, single-machine control plane without OIDC/RBAC/HA, flat fork/join v1. See [docs/verification-report.md §9](docs/verification-report.md) and [docs/architecture.md §10](docs/architecture.md).

[v0.1.0]: https://github.com/sos-xiaobai/agentloom/releases/tag/v0.1.0
