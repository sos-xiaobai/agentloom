"""AgentLoom 命令行入口。

子命令：
  serve    [--config PATH] [--host H] [--port P] [--data-dir DIR]
  validate <file> [--json] [--file PATH] [--config PATH(忽略)]
  run      <workflow|file.yaml> [--inputs JSON] [--input k=v ...] [--config PATH]
           [--url URL] [--wait | --detach] [--timeout S] [--version N] [--json] [--token T]
  mcp      [--url URL] [--token TOKEN]      （stdio MCP 服务，stdout 只有 JSON-RPC）
  doctor   [--config PATH] [--url URL]

退出码：0 成功（validate 有效 / run completed 或 blocked / detach 成功 / serve 正常退出）；
1 工作流无效或 run 终态为 failed/cancelled；2 参数/配置/文件/网络/API 错误；3 等待超时（run 仍在跑）。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback
from pathlib import Path
from typing import Any

from .client import DEFAULT_BASE_URL, LoomAPIError, LoomClient
from .contracts import FRAMEWORK_NAME, FRAMEWORK_VERSION
from .errors import ConfigError, LoomError

TERMINAL_FAILED = frozenset({"failed", "cancelled"})
_HELP_EPILOG = """\
常见用法：
  python -m agentloom serve --config agentloom.yaml
  python -m agentloom validate workflows/firmware-defect-triage.workflow.yaml
  python -m agentloom run firmware-defect-triage --inputs '{"bug_report":"..."}' --wait
  python -m agentloom run workflows/minimal-review.workflow.yaml --input bug_report="..." --url http://127.0.0.1:8765
  python -m agentloom mcp            # 供宿主 Agent 以 stdio MCP 连接；env: AGENTLOOM_URL / AGENTLOOM_TOKEN
  python -m agentloom doctor --config agentloom.yaml
退出码：0 成功；1 工作流无效 / run failed 或 cancelled；2 参数/配置/网络/API 错误；3 等待超时（run 仍在运行）。
"""


# ---------------------------------------------------------------------------
# 输出辅助
# ---------------------------------------------------------------------------


def _configure_streams() -> None:
    """统一 stdout/stderr 为 UTF-8（管道/重定向时 Windows 默认是 GBK，会让中文乱码或
    在个别字符上抛 UnicodeEncodeError）；控制台场景 Python 自身也按 UTF-8 输出。"""

    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except Exception:
            try:
                stream.reconfigure(errors="replace")  # type: ignore[union-attr]
            except Exception:
                pass


def _eprint(message: str = "") -> None:
    print(message, file=sys.stderr)


def _print_api_error(exc: LoomAPIError) -> None:
    prefix = f"HTTP {exc.status} " if exc.status is not None else ""
    _eprint(f"[error] AgentLoom API 调用失败：{prefix}[{exc.code}] {exc.message}")
    if exc.details is not None:
        try:
            text = json.dumps(exc.details, ensure_ascii=False, default=str)
        except Exception:
            text = str(exc.details)
        if len(text) > 1200:
            text = text[:1200] + "…"
        _eprint(f"        详情：{text}")
    if exc.code in ("NETWORK_ERROR", "TIMEOUT"):
        _eprint("        提示：确认已运行 `python -m agentloom serve --config agentloom.yaml`，或用 --url 指定正确地址。")
    elif exc.status == 401:
        _eprint("        提示：该服务启用了 auth_token_env；请设置对应环境变量或传 --token。")


def _api_error_exit(exc: LoomAPIError) -> int:
    """把 API 错误映射为 CLI 退出码。"""

    if exc.status == 422 and exc.code in ("WORKFLOW_INVALID", "VALIDATION_ERROR"):
        return 1
    return 2


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _status_of(snapshot: dict[str, Any]) -> str:
    run = _as_dict(snapshot.get("run"))
    status = run.get("status")
    return str(status) if status is not None else "unknown"


def _fmt_seconds(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if value >= 1000:
            return f"{value / 1000:.2f}s"
        return f"{value:.2f}s"
    return "-"


def _load_config_cli(path: str | None):
    """CLI 的配置加载封装。

    当前冻结版 ``config.find_config_path`` 对显式文件路径会返回其父目录，导致
    ``load_config("/tmp/x/custom.yaml")`` 去加载同目录的 agentloom.yaml（而不是
    custom.yaml）。这里在不修改 config.py 的前提下对显式文件路径做最小 workaround：
    当路径存在且是文件（或显式不存在）时，临时让 find_config_path 返回该路径本身。
    """

    from . import config as config_mod

    if path is None:
        return config_mod.load_config(None)
    candidate = Path(path).expanduser()
    if candidate.is_dir():
        return config_mod.load_config(path)
    original = config_mod.find_config_path

    def _find(start=None):
        if start is not None:
            probe = Path(start).expanduser()
            if not probe.is_dir():
                # 文件（或不存在）→ 原样返回，由 load_config 读取/报错
                return probe
        return original(start)

    config_mod.find_config_path = _find  # type: ignore[assignment]
    try:
        return config_mod.load_config(str(candidate))
    finally:
        config_mod.find_config_path = original  # type: ignore[assignment]


def _resolve_target(args: Any) -> tuple[str, str | None]:
    """解析 CLI 的目标 URL 与 token（--url > --config server；--token > auth_token_env > AGENTLOOM_TOKEN）。"""

    config = _load_config_cli(getattr(args, "config", None))
    server = _as_dict(getattr(config, "server", None))
    host = str(server.get("host", "127.0.0.1"))
    if host in ("0.0.0.0", "::", ""):
        host = "127.0.0.1"
    port = server.get("port", 8765)
    config_url = f"http://{host}:{port}"
    url = getattr(args, "url", None) or config_url

    token = getattr(args, "token", None)
    if token is None:
        token_env = server.get("auth_token_env")
        if isinstance(token_env, str) and token_env.strip():
            token = os.environ.get(token_env.strip()) or None
        if token is None:
            token = os.environ.get("AGENTLOOM_TOKEN") or None
    elif token == "":
        token = None
    return url, token


# ---------------------------------------------------------------------------
# validate（离线）
# ---------------------------------------------------------------------------


def _to_dict_error(item: Any) -> dict[str, Any]:
    if isinstance(item, dict):
        out = dict(item)
        out.setdefault("path", "")
        out.setdefault("code", "VALIDATION_ERROR")
        out.setdefault("message", str(item))
        return out
    return {
        "path": getattr(item, "path", "") or "",
        "code": str(getattr(item, "code", "VALIDATION_ERROR") or "VALIDATION_ERROR"),
        "message": str(getattr(item, "message", item)),
    }


def _normalize_validation_result(result: Any) -> dict[str, Any]:
    """把 runtime 的校验结果归一化为 ``{valid, errors, warnings, normalized?, edges?}``。"""

    if isinstance(result, dict):
        data = dict(result)
    elif hasattr(result, "to_dict") and callable(getattr(result, "to_dict")):
        data = dict(result.to_dict())
    elif hasattr(result, "__dict__"):
        data = dict(vars(result))
    else:
        raise TypeError(f"校验器返回值类型无法识别：{type(result).__name__}")

    errors = data.get("errors")
    warnings = data.get("warnings")
    errors = [_to_dict_error(e) for e in errors] if isinstance(errors, (list, tuple)) else []
    warnings = [_to_dict_error(w) for w in warnings] if isinstance(warnings, (list, tuple)) else []
    valid = data.get("valid")
    if valid is None:
        valid = bool(data.get("ok", False)) and not errors
    out: dict[str, Any] = {"valid": bool(valid), "errors": errors, "warnings": warnings}
    if data.get("normalized") is not None:
        out["normalized"] = data["normalized"]
    if data.get("edges") is not None:
        out["edges"] = data["edges"]
    return out


def _validate_offline(spec: Any) -> dict[str, Any]:
    """调用 runtime spec 模块做离线校验（不启动 server）。"""

    try:
        from . import spec as spec_mod
    except Exception as exc:  # pragma: no cover - 运行时缺失时的清晰报错
        raise RuntimeError(f"无法导入校验模块 agentloom.spec：{type(exc).__name__}: {exc}") from exc

    for fn_name in ("validate_spec", "validate_workflow", "validate", "validate_workflow_spec", "compile_workflow"):
        fn = getattr(spec_mod, fn_name, None)
        if not callable(fn):
            continue
        result = fn(spec)
        return _normalize_validation_result(result)
    raise RuntimeError(
        "agentloom.spec 未提供可用的校验函数（期望 validate_spec(spec) 或 validate_workflow(spec)）"
    )


def _load_yaml_spec(path: Path) -> Any:
    import yaml

    text = path.read_text(encoding="utf-8-sig")
    return yaml.safe_load(text)


def _cmd_validate(args: argparse.Namespace) -> int:
    raw_file = args.file or getattr(args, "file_opt", None)
    if not raw_file:
        _eprint("[error] validate 需要工作流文件路径：python -m agentloom validate <file>")
        return 2
    path = Path(raw_file).expanduser()
    if not path.is_file():
        _eprint(f"[error] 找不到工作流文件：{path}")
        return 2
    try:
        spec = _load_yaml_spec(path)
    except UnicodeDecodeError as exc:
        _eprint(f"[error] 文件不是 UTF-8 文本：{path}（{exc}）")
        return 2
    except Exception as exc:
        if args.json:
            print(json.dumps({"valid": False, "errors": [{"path": "$", "code": "YAML_INVALID", "message": str(exc)}], "warnings": []}, ensure_ascii=False, indent=2))
        else:
            _eprint(f"[error] YAML 解析失败：{type(exc).__name__}: {exc}")
            _eprint(f"        文件：{path}")
        return 1

    if not isinstance(spec, dict):
        message = f"工作流文件顶层必须是 YAML 映射（map），实际是 {type(spec).__name__}"
        if args.json:
            print(json.dumps({"valid": False, "errors": [{"path": "$", "code": "MISSING_FIELD", "message": message}], "warnings": []}, ensure_ascii=False, indent=2))
        else:
            _eprint(f"[invalid] {message}")
            _eprint(f"          文件：{path}")
        return 1

    try:
        result = _validate_offline(spec)
    except LoomError as exc:
        _eprint(f"[error] 校验失败：{exc}")
        return 2
    except Exception as exc:
        _eprint(f"[error] 校验器内部错误：{type(exc).__name__}: {exc}")
        if os.environ.get("AGENTLOOM_DEBUG"):
            traceback.print_exc()
        return 2

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return 0 if result.get("valid") else 1

    errors = result.get("errors") or []
    warnings = result.get("warnings") or []
    normalized = _as_dict(result.get("normalized"))
    name = normalized.get("name") or spec.get("name") or "?"
    version = normalized.get("version", spec.get("version", 1))
    title = normalized.get("title") or spec.get("title") or ""
    if result.get("valid"):
        print(f"[valid] {name}@{version}" + (f" - {title}" if title else ""))
        for warning in warnings:
            print(f"  [warn] {warning.get('code', 'WARNING')} @ {warning.get('path', '')}: {warning.get('message', '')}")
        if warnings:
            print(f"校验通过（{len(warnings)} 条警告）。")
        else:
            print("校验通过。")
        return 0
    print(f"[invalid] {name}@{version}" + (f" - {title}" if title else ""))
    for err in errors:
        print(f"  [error] {err.get('code', 'ERROR')} @ {err.get('path', '')}: {err.get('message', '')}")
    for warning in warnings:
        print(f"  [warn] {warning.get('code', 'WARNING')} @ {warning.get('path', '')}: {warning.get('message', '')}")
    print(f"校验未通过：{len(errors)} 个错误，{len(warnings)} 条警告。")
    return 1


# ---------------------------------------------------------------------------
# run
# ---------------------------------------------------------------------------


def _parse_inputs(args: argparse.Namespace) -> dict[str, Any] | None:
    merged: dict[str, Any] = {}
    provided = False
    raw_json = getattr(args, "inputs", None)
    if raw_json:
        try:
            parsed = json.loads(raw_json)
        except json.JSONDecodeError as exc:
            raise ValueError(f"--inputs 不是合法 JSON：{exc}") from None
        if not isinstance(parsed, dict):
            raise ValueError(f"--inputs 必须是 JSON 对象（如 '{{\"bug_report\":\"...\"}}'），收到 {type(parsed).__name__}")
        merged.update(parsed)
        provided = True
    for item in getattr(args, "input", None) or []:
        if "=" not in item:
            raise ValueError(f"--input 需要 key=value 形式，收到 {item!r}")
        key, raw_value = item.split("=", 1)
        key = key.strip()
        if not key:
            raise ValueError(f"--input 的 key 不能为空：{item!r}")
        value: Any = raw_value
        stripped = raw_value.strip()
        if stripped.startswith(("{", "[", '"')) or stripped in ("true", "false", "null"):
            try:
                value = json.loads(stripped)
            except json.JSONDecodeError:
                value = raw_value
        else:
            try:
                value = json.loads(stripped)
            except json.JSONDecodeError:
                value = raw_value
        merged[key] = value
        provided = True
    return merged if provided else None


def _print_run_summary(snapshot: dict[str, Any], *, prefix: str = "") -> None:
    run = _as_dict(snapshot.get("run"))
    workflow = _as_dict(snapshot.get("workflow"))
    run_id = run.get("id", "?")
    name = run.get("workflow") or workflow.get("name") or "?"
    version = run.get("workflow_version", workflow.get("version", "?"))
    status = run.get("status", "unknown")
    title = run.get("title") or workflow.get("title") or ""
    if prefix:
        print(prefix)
    print(f"运行: {run_id}  工作流: {name}@{version}  状态: {status}")
    if title:
        print(f"标题: {title}")
    usage = _as_dict(run.get("usage"))
    if usage:
        parts = []
        for label, key in (("steps", "steps"), ("agent_calls", "agent_calls"), ("tool_calls", "tool_calls"), ("tokens", "tokens")):
            if key in usage:
                parts.append(f"{label}={usage.get(key)}")
        wall_ms = usage.get("wall_ms")
        if isinstance(wall_ms, (int, float)) and not isinstance(wall_ms, bool):
            parts.append(f"wall={wall_ms / 1000:.2f}s")
        if parts:
            print("用量: " + ", ".join(parts))
    result = _as_dict(run.get("result"))
    if status in ("completed", "failed"):
        summary = result.get("summary")
        if isinstance(summary, str) and summary.strip():
            print(f"结果摘要: {summary.strip()}")
        outcome = result.get("outcome")
        if outcome is not None:
            print(f"结果 outcome: {outcome}")
        for key in ("verified_claims", "unverified_claims", "rejected_claims"):
            items = result.get(key)
            if isinstance(items, list):
                print(f"  {key}: {len(items)}")
    claims = snapshot.get("claims")
    if isinstance(claims, list) and claims and not result:
        counts: dict[str, int] = {}
        for claim in claims:
            if isinstance(claim, dict):
                key = str(claim.get("status", "unknown"))
                counts[key] = counts.get(key, 0) + 1
        if counts:
            print("claims: " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    artifacts = snapshot.get("artifacts")
    if isinstance(artifacts, list) and artifacts:
        print(f"工件: {len(artifacts)} 个（完整正文可用 loom_get_artifact 或 GET /api/v1/artifacts/<id> 读取）")

    blockers = [b for b in (snapshot.get("blockers") or []) if isinstance(b, dict) and b.get("status") == "open"]
    if status == "blocked" or blockers:
        print("阻塞（blocked）：")
        for blocker in blockers:
            print(
                f"  - {blocker.get('id', '?')} [{blocker.get('kind', '?')}] "
                f"{blocker.get('title', '')}"
            )
            message = blocker.get("message")
            if isinstance(message, str) and message.strip():
                for line in message.strip().splitlines():
                    print(f"      {line}")
            options = blocker.get("options")
            if isinstance(options, list) and options:
                opts = ", ".join(
                    f"{o.get('id')}({o.get('label', '')})" for o in options if isinstance(o, dict)
                )
                print(f"      可选项：{opts}")
            print(
                f"      处理：human_gate 用 loom_decide_gate(run_id={run_id}, blocker_id={blocker.get('id')}, decision=<option>)；"
                "其他 blocker 用 loom_retry_run / loom_steer_run。"
            )
        if not blockers:
            print("  （无 open blocker；请查看 snapshot.run.status 与事件日志）")
    error = run.get("error")
    if error:
        if isinstance(error, dict):
            print(f"错误: [{error.get('code', 'ERROR')}] {error.get('message', '')}")
        else:
            print(f"错误: {error}")
    cancel_reason = run.get("cancel_reason")
    if cancel_reason:
        print(f"取消原因: {cancel_reason}")


def _resolve_workflow_argument(client: LoomClient, target: str) -> tuple[str, int | None]:
    """返回 ``(workflow_name, version_or_None)``。

    * target 是已存在的 .yaml/.yml 文件：读取 → 校验 → 保存（冲突则复用已有版本）；
    * target 看起来像路径但不存在：报错；
    * 否则视为服务端已保存的 workflow name。
    """

    path = Path(target).expanduser()
    looks_like_path = target.endswith((".yaml", ".yml")) or "/" in target or "\\" in target
    if not path.is_file():
        if looks_like_path:
            raise FileNotFoundError(f"找不到工作流文件：{target}")
        return target, None

    import yaml

    try:
        spec = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        raise ValueError(f"读取/解析工作流文件失败：{type(exc).__name__}: {exc}") from None
    if not isinstance(spec, dict):
        raise ValueError(f"工作流文件顶层必须是 YAML 映射（map）：{path}")

    validation = client.validate_workflow(spec)
    if isinstance(validation, dict) and not validation.get("valid", True):
        errors = validation.get("errors") or []
        print(f"[invalid] 工作流校验未通过（{len(errors)} 个错误）：", file=sys.stderr)
        for err in errors:
            if isinstance(err, dict):
                print(f"  [error] {err.get('code', 'ERROR')} @ {err.get('path', '')}: {err.get('message', '')}", file=sys.stderr)
        raise SystemExit(1)

    name = spec.get("name")
    try:
        saved = client.save_workflow(spec, overwrite=False)
        if isinstance(saved, dict):
            return str(saved.get("name") or name), saved.get("version")
        return str(name), None
    except LoomAPIError as exc:
        if exc.status == 409 and isinstance(name, str) and name:
            # 同名同版本已存在：复用已有版本（提示到 stderr，不污染 --json 的 stdout）。
            print(f"[info] 工作流 {name} 的该版本已存在，复用已有版本。", file=sys.stderr)
            version = spec.get("version")
            return name, version if isinstance(version, int) and not isinstance(version, bool) else None
        raise


def _cmd_run(args: argparse.Namespace) -> int:
    try:
        url, token = _resolve_target(args)
    except ConfigError as exc:
        _eprint(f"[error] 配置错误：{exc.message}")
        return 2
    try:
        inputs = _parse_inputs(args)
    except ValueError as exc:
        _eprint(f"[error] {exc}")
        return 2

    timeout_s = args.timeout
    try:
        timeout_s = float(timeout_s)
    except (TypeError, ValueError):
        _eprint(f"[error] --timeout 必须是数字（秒），收到 {args.timeout!r}")
        return 2
    if timeout_s < 0:
        _eprint("[error] --timeout 不能为负数")
        return 2

    client = LoomClient(url, token=token, timeout=30)
    try:
        try:
            workflow_name, version = _resolve_workflow_argument(client, args.workflow)
        except SystemExit as exc:
            return int(exc.code or 1)
        except FileNotFoundError as exc:
            _eprint(f"[error] {exc}")
            return 2
        except ValueError as exc:
            _eprint(f"[error] {exc}")
            return 2

        # 显式 --version 优先（对文件目标：保存后仍按指定版本启动；一般文件目标用其自身 version）
        if getattr(args, "workflow_version", None) is not None:
            version = args.workflow_version

        start_kwargs: dict[str, Any] = {}
        if inputs is not None:
            start_kwargs["inputs"] = inputs
        if version is not None:
            start_kwargs["version"] = int(version)
        if args.metadata:
            try:
                metadata = json.loads(args.metadata)
            except json.JSONDecodeError as exc:
                _eprint(f"[error] --metadata 不是合法 JSON：{exc}")
                return 2
            if not isinstance(metadata, dict):
                _eprint("[error] --metadata 必须是 JSON 对象")
                return 2
            start_kwargs["metadata"] = metadata
        if args.idempotency_key:
            start_kwargs["idempotency_key"] = args.idempotency_key

        snapshot = client.start_run(workflow_name, **start_kwargs)
        snapshot = _as_dict(snapshot)
        run_id = _as_dict(snapshot.get("run")).get("id")
        if not run_id:
            _eprint("[error] 服务端返回的 RunSnapshot 缺少 run.id")
            return 2

        if args.detach:
            if args.json:
                print(json.dumps(snapshot, ensure_ascii=False, indent=2, default=str))
            else:
                _print_run_summary(snapshot, prefix="已启动（detach，不等待）：")
                print(f"查看状态：python -m agentloom run 不会跟踪；请用 MCP loom_wait_run / GET /api/v1/runs/{run_id}")
            return 0

        # 默认等待到终态或 blocked
        try:
            snapshot = client.wait_run(run_id, timeout_s=timeout_s, poll_interval=0.5)
        except LoomAPIError as exc:
            _print_api_error(exc)
            return _api_error_exit(exc)
        snapshot = _as_dict(snapshot)
        timed_out = bool(snapshot.get("timed_out", False))
        status = _status_of(snapshot)

        if args.json:
            print(json.dumps(snapshot, ensure_ascii=False, indent=2, default=str))
        else:
            _print_run_summary(snapshot)

        if timed_out:
            _eprint(
                f"[warn] 等待超时（{timeout_s:g}s）：run {run_id} 仍在后台运行（当前状态：{status}）。"
                f"可增大 --timeout 后重试，或通过 MCP loom_wait_run / GET /api/v1/runs/{run_id} 继续查看。"
            )
            return 3
        if status in TERMINAL_FAILED:
            return 1
        return 0
    except LoomAPIError as exc:
        _print_api_error(exc)
        return _api_error_exit(exc)


# ---------------------------------------------------------------------------
# serve
# ---------------------------------------------------------------------------


def _close_runtime(httpd: Any, runtime: Any) -> None:
    for target in (runtime, httpd):
        if target is None:
            continue
        for method_name in ("close", "stop", "shutdown"):
            method = getattr(target, method_name, None)
            if callable(method):
                try:
                    method()
                except Exception:
                    pass
                break


def _start_http_server(server_mod: Any, config: Any) -> int:
    """按 runtime-dev 暴露的入口启动 HTTP 服务（create_server 优先，其次 run_server/serve）。"""

    create = getattr(server_mod, "create_server", None)
    if callable(create):
        created = create(config)
        httpd = created
        runtime = None
        if isinstance(created, tuple):
            httpd = created[0]
            runtime = created[1] if len(created) > 1 else None
        elif not hasattr(created, "serve_forever") and hasattr(created, "httpd"):
            runtime = created
            httpd = created.httpd
        if not hasattr(httpd, "serve_forever"):
            raise RuntimeError("agentloom.server.create_server 未返回可 serve_forever 的 HTTP server")
        address = getattr(httpd, "server_address", None) or ("127.0.0.1", "?")
        host, port = address[0], address[1]
        display_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
        print(f"AgentLoom server listening on http://{display_host}:{port}", flush=True)
        try:
            httpd.serve_forever(poll_interval=0.2)
        except KeyboardInterrupt:
            _eprint("\n收到中断，正在关闭 AgentLoom 服务...")
        finally:
            # 先让 runtime 收尾，再关闭 HTTP 监听；任何一步失败都不影响退出。
            try:
                _close_runtime(httpd, runtime)
            except Exception:
                pass
            for method_name in ("server_close",):
                method = getattr(httpd, method_name, None)
                if callable(method):
                    try:
                        method()
                    except Exception:
                        pass
        return 0

    for fn_name in ("run_server", "serve", "main"):
        fn = getattr(server_mod, fn_name, None)
        if callable(fn):
            result = fn(config)
            return int(result) if isinstance(result, int) and not isinstance(result, bool) else 0
    raise RuntimeError("agentloom.server 未提供 create_server(config) / run_server(config) 入口")


def _cmd_serve(args: argparse.Namespace) -> int:
    try:
        config = _load_config_cli(args.config)
    except ConfigError as exc:
        _eprint(f"[error] 配置错误：{exc.message}")
        return 2
    if args.host is not None:
        config.server["host"] = args.host
    if args.port is not None:
        if not (1 <= args.port <= 65535):
            _eprint(f"[error] --port 必须在 1..65535 之间，收到 {args.port}")
            return 2
        config.server["port"] = args.port
    if getattr(args, "data_dir", None):
        config.data_dir = Path(args.data_dir).expanduser().resolve()

    try:
        from . import server as server_mod
    except Exception as exc:
        _eprint(f"[error] 无法导入运行时服务模块 agentloom.server：{type(exc).__name__}: {exc}")
        if os.environ.get("AGENTLOOM_DEBUG"):
            traceback.print_exc()
        return 2
    return _start_http_server(server_mod, config)


# ---------------------------------------------------------------------------
# mcp
# ---------------------------------------------------------------------------


def _cmd_mcp(args: argparse.Namespace) -> int:
    from .mcp_server import serve_stdio

    return serve_stdio(url=getattr(args, "url", None), token=getattr(args, "token", None))


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------


def _cmd_doctor(args: argparse.Namespace) -> int:
    issues = 0
    warnings = 0

    def ok(msg: str) -> None:
        print(f"[ok]    {msg}")

    def warn(msg: str) -> None:
        nonlocal warnings
        warnings += 1
        print(f"[warn]  {msg}")

    def bad(msg: str) -> None:
        nonlocal issues
        issues += 1
        print(f"[error] {msg}")

    try:
        config = _load_config_cli(args.config)
    except ConfigError as exc:
        bad(f"配置加载失败：{exc.message}")
        print(f"\ndoctor 结果：{issues} 个错误，{warnings} 条警告")
        return 1
    ok(f"配置：{config.path}")
    print(f"       base_dir={config.base_dir}  data_dir={config.data_dir}")
    for label, path, required in (
        ("workflows_dir", config.workflows_dir, False),
        ("skills_dir", config.skills_dir, False),
        ("data_dir", config.data_dir, False),
    ):
        if Path(path).exists():
            ok(f"{label} 存在：{path}")
        elif required:
            bad(f"{label} 不存在：{path}")
        else:
            warn(f"{label} 不存在（首次 serve 会创建或可忽略）：{path}")

    # providers
    try:
        from .providers import load_provider_registry

        providers, default = load_provider_registry(config)
        ok(f"Provider：{', '.join(sorted(providers)) or '(无)'}；default={default!r}")
        for pname, provider in providers.items():
            for attr in ("url", "model"):
                value = getattr(provider, attr, None)
                if isinstance(value, str) and value:
                    print(f"       {pname}: {attr}={value}")
    except Exception as exc:
        bad(f"Provider 加载失败：{type(exc).__name__}: {exc}")

    # capabilities（首次访问会启动 MCP server 并做 tools/list 发现）
    registry = None
    try:
        from .capabilities import build_capability_registry

        registry = build_capability_registry(config)
        catalog = registry.catalog()
        skills = catalog.get("skills") or []
        mcp_servers = catalog.get("mcp_servers") or []
        catalog_errors = catalog.get("errors") or []
        ok(f"Skills：{len(skills)} 个" + (f"（{', '.join(s.get('name', '?') for s in skills[:12])}）" if skills else ""))
        for server in mcp_servers:
            status = server.get("status")
            name = server.get("name", "?")
            if status == "ready":
                ok(f"MCP server '{name}' 就绪，工具 {server.get('tool_count', 0)} 个：{', '.join(t.get('name', '?') for t in server.get('tools', []))}")
            elif status == "disabled":
                print(f"[info]  MCP server '{name}' 已禁用（enabled: false）")
            else:
                bad(f"MCP server '{name}' 状态={status}：{server.get('error') or '(未知)'}")
        for err in catalog_errors:
            message = err.get("message") if isinstance(err, dict) else str(err)
            if isinstance(err, dict) and err.get("severity") == "warning":
                warn(f"{err.get('scope', '?')}/{err.get('name', '?')}: {message}")
            else:
                bad(f"{err.get('scope', '?') if isinstance(err, dict) else 'catalog'}/{err.get('name', '?') if isinstance(err, dict) else ''}: {message}")
        if not mcp_servers:
            print("[info]  未配置 MCP servers")
    except Exception as exc:
        bad(f"能力层检查失败：{type(exc).__name__}: {exc}")
    finally:
        if registry is not None:
            try:
                registry.close()
            except Exception:
                pass

    # HTTP 服务（不在线只算警告：doctor 可在 serve 之前运行）
    try:
        url, token = _resolve_target(args)
    except Exception as exc:
        bad(f"无法解析服务地址：{exc}")
        url, token = (args.url or DEFAULT_BASE_URL), None
    endpoint = url.rstrip("/") + "/api/v1/health"
    client = LoomClient(url, token=token, timeout=3)
    try:
        health = client.health()
        ok(f"HTTP 服务在线：{endpoint}（framework={_as_dict(health).get('framework')}, version={_as_dict(health).get('version')}）")
        try:
            meta = client.meta()
            counts = _as_dict(meta)
            print(f"       meta：{', '.join(f'{k}={v}' for k, v in list(counts.items())[:8] if not isinstance(v, (dict, list)))}")
        except Exception as exc:
            warn(f"GET /meta 失败：{type(exc).__name__}: {exc}")
    except LoomAPIError as exc:
        if exc.status in (401, 403):
            warn(f"HTTP 服务在线但认证失败（HTTP {exc.status}）：请设置 auth_token_env 对应环境变量或 --token")
        else:
            warn(f"HTTP 服务未就绪（{endpoint}）：{exc.message}")
            print(f"       启动：python -m agentloom serve --config {config.path}")
    except Exception as exc:
        warn(f"HTTP 服务检查失败：{type(exc).__name__}: {exc}")

    print(f"\ndoctor 结果：{issues} 个错误，{warnings} 条警告")
    return 1 if issues else 0


# ---------------------------------------------------------------------------
# argparse / main
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agentloom",
        description="AgentLoom：可观测、可干预、可移植的多智能体工作流控制面。",
        epilog=_HELP_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"{FRAMEWORK_NAME} {FRAMEWORK_VERSION}")
    sub = parser.add_subparsers(dest="command", metavar="{serve,validate,run,mcp,doctor}")

    # serve
    p_serve = sub.add_parser("serve", help="启动 HTTP/SSE 控制面服务（含静态 Web 控制台）")
    p_serve.add_argument("--config", default=None, help="agentloom.yaml 路径（缺省：AGENTLOOM_CONFIG 或当前目录）")
    p_serve.add_argument("--host", default=None, help="覆盖 server.host（默认 127.0.0.1）")
    p_serve.add_argument("--port", type=int, default=None, help="覆盖 server.port（默认 8765）")
    p_serve.add_argument("--data-dir", default=None, help="覆盖 data_dir（SQLite 与 artifacts 目录）")
    p_serve.set_defaults(func=_cmd_serve)

    # validate
    p_validate = sub.add_parser("validate", help="离线校验工作流 YAML（不启动服务、不保存）")
    p_validate.add_argument("file", nargs="?", default=None, help="工作流 YAML 文件路径")
    p_validate.add_argument("--file", dest="file_opt", default=None, help="工作流 YAML 文件路径（与位置参数二选一）")
    p_validate.add_argument("--json", action="store_true", help="以 JSON 输出校验结果")
    p_validate.add_argument("--config", default=None, help="兼容参数；validate 离线校验，不使用配置")
    p_validate.set_defaults(func=_cmd_validate)

    # run
    p_run = sub.add_parser("run", help="启动工作流并等待到终态或 blocked，打印摘要")
    p_run.add_argument("workflow", help="已保存的工作流 name，或工作流 YAML 文件路径（会先校验/保存）")
    p_run.add_argument("--inputs", default=None, help="输入 JSON 对象，例如 '{\"bug_report\":\"...\"}'")
    p_run.add_argument("--input", action="append", default=None, metavar="KEY=VALUE", help="单个输入（可重复）；值会尝试 JSON 解析，否则按字符串")
    p_run.add_argument("--config", default=None, help="agentloom.yaml 路径（用于推导服务 URL 与 token 环境变量名）")
    p_run.add_argument("--url", default=None, help="控制面地址（默认按 config 的 server.host/port，如 http://127.0.0.1:8765）")
    p_run.add_argument("--token", default=None, help="API token（默认取 auth_token_env 环境变量或 AGENTLOOM_TOKEN）")
    wait_group = p_run.add_mutually_exclusive_group()
    wait_group.add_argument("--wait", action="store_true", help="等待到终态或 blocked（默认行为）")
    wait_group.add_argument("--detach", action="store_true", help="只启动并打印初始快照，不等待")
    p_run.add_argument("--timeout", default=60.0, type=float, metavar="S", help="等待超时秒数（默认 60；超时退出码 3）")
    p_run.add_argument("--version", dest="workflow_version", type=int, default=None, metavar="N", help="指定工作流版本（缺省 latest；文件路径启动时忽略）")
    p_run.add_argument("--metadata", default=None, help="run metadata JSON 对象（可选）")
    p_run.add_argument("--idempotency-key", default=None, help="幂等键（可选）")
    p_run.add_argument("--json", action="store_true", help="向 stdout 输出 JSON（快照/校验结果），不打印人类摘要")
    p_run.set_defaults(func=_cmd_run)

    # mcp
    p_mcp = sub.add_parser("mcp", help="启动对宿主 Agent 的 stdio MCP 服务（stdout 仅 JSON-RPC）")
    p_mcp.add_argument("--url", default=None, help="控制面地址（默认取 AGENTLOOM_URL，否则 http://127.0.0.1:8765）")
    p_mcp.add_argument("--token", default=None, help="API token（默认取 AGENTLOOM_TOKEN）")
    p_mcp.set_defaults(func=_cmd_mcp)

    # doctor
    p_doctor = sub.add_parser("doctor", help="自检：配置 / providers / skills / MCP 发现 / HTTP 服务连通性")
    p_doctor.add_argument("--config", default=None, help="agentloom.yaml 路径")
    p_doctor.add_argument("--url", default=None, help="控制面地址（默认按 config 的 server.host/port）")
    p_doctor.add_argument("--token", default=None, help="API token（默认取 auth_token_env 或 AGENTLOOM_TOKEN）")
    p_doctor.set_defaults(func=_cmd_doctor)
    return parser


def main(argv: list[str] | None = None) -> int:
    _configure_streams()
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None) or not hasattr(args, "func"):
        parser.print_help(sys.stderr)
        return 2
    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:
        _eprint("\n已中断。")
        return 130
    except LoomAPIError as exc:
        _print_api_error(exc)
        return _api_error_exit(exc)
    except ConfigError as exc:
        _eprint(f"[error] 配置错误：{exc.message}")
        return 2
    except LoomError as exc:
        _eprint(f"[error] {exc.__class__.__name__}: {exc}")
        return 2
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 - CLI 最外层给出可读错误
        _eprint(f"[error] {type(exc).__name__}: {exc}")
        if os.environ.get("AGENTLOOM_DEBUG"):
            traceback.print_exc()
        return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
