"""AgentLoom 项目配置加载（YAML）。"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .errors import ConfigError

_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
DEFAULT_CONFIG_NAMES = ("agentloom.yaml", "agentloom.yml")

# 敏感字段不进入 /api/v1/meta
_SECRET_KEYS = {"api_key", "token", "auth_token", "password", "secret"}


@dataclass
class LoomConfig:
    """解析后的运行配置。所有相对路径已按配置文件所在目录展开。"""

    path: Path
    base_dir: Path
    data_dir: Path
    workflows_dir: Path
    skills_dir: Path
    web_dir: Path
    server: dict[str, Any] = field(default_factory=dict)
    mcp_servers: dict[str, Any] = field(default_factory=dict)
    providers: dict[str, Any] = field(default_factory=dict)
    default_provider: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    def public_summary(self) -> dict[str, Any]:
        """不含密钥、可安全展示给 UI 的配置摘要。"""

        def scrub(value: Any) -> Any:
            if isinstance(value, dict):
                return {
                    k: ("***" if k.lower() in _SECRET_KEYS else scrub(v))
                    for k, v in value.items()
                }
            if isinstance(value, list):
                return [scrub(v) for v in value]
            return value

        return {
            "config_path": str(self.path),
            "data_dir": str(self.data_dir),
            "workflows_dir": str(self.workflows_dir),
            "skills_dir": str(self.skills_dir),
            "default_provider": self.default_provider,
            "providers": scrub(self.providers),
            "mcp_servers": {
                k: {"enabled": v.get("enabled", True), "transport": v.get("transport", "stdio")}
                for k, v in self.mcp_servers.items()
            },
        }


def _interpolate(value: Any) -> Any:
    if isinstance(value, str):
        def repl(match: re.Match[str]) -> str:
            name = match.group(1)
            if name not in os.environ:
                raise ConfigError(f"配置引用了未设置的环境变量：{name}")
            return os.environ[name]

        return _ENV_RE.sub(repl, value)
    if isinstance(value, list):
        return [_interpolate(v) for v in value]
    if isinstance(value, dict):
        return {k: _interpolate(v) for k, v in value.items()}
    return value


def find_config_path(start: str | Path | None = None) -> Path | None:
    if start is not None:
        p = Path(start)
        # 显式传入的路径保持原样：是文件就加载它，是目录则交给 load_config 查找
        # 目录内的 agentloom.yaml；不存在的路径也原样返回，由 load_config 报错。
        # （不能把文件路径折叠成其父目录，否则 custom.yaml 会被同目录的
        # agentloom.yaml 静默替换。）
        return p
    env = os.environ.get("AGENTLOOM_CONFIG")
    if env:
        return Path(env)
    cur = Path.cwd()
    for name in DEFAULT_CONFIG_NAMES:
        candidate = cur / name
        if candidate.is_file():
            return candidate
    return None


def default_config(base_dir: str | Path | None = None) -> LoomConfig:
    """零配置文件也能运行（用于 validate 或注入式测试）。"""

    base = Path(base_dir or Path.cwd()).resolve()
    return LoomConfig(
        path=base / "agentloom.yaml",
        base_dir=base,
        data_dir=base / ".agentloom",
        workflows_dir=base / "workflows",
        skills_dir=base / "skills",
        web_dir=Path(__file__).resolve().parent.parent / "web",
        server={"host": "127.0.0.1", "port": 8765},
        raw={},
    )


def load_config(path: str | Path | None = None) -> LoomConfig:
    """读取并校验 agentloom.yaml；缺省时在当前目录查找，找不到则用默认配置。"""

    explicit = path is not None or bool(os.environ.get("AGENTLOOM_CONFIG"))
    resolved = find_config_path(path)
    if resolved is None:
        if explicit:
            raise ConfigError(f"找不到配置文件：{path or os.environ.get('AGENTLOOM_CONFIG')}")
        return default_config()
    if resolved.is_dir():
        for name in DEFAULT_CONFIG_NAMES:
            candidate = resolved / name
            if candidate.is_file():
                resolved = candidate
                break
        else:
            raise ConfigError(f"目录中没有 agentloom.yaml：{resolved}")
    if not resolved.is_file():
        raise ConfigError(f"找不到配置文件：{resolved}")

    try:
        raw = yaml.safe_load(resolved.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"agentloom.yaml 不是合法 YAML：{exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError("agentloom.yaml 顶层必须是映射（map）")

    raw = _interpolate(raw)
    base = resolved.parent.resolve()

    def path_value(key: str, default: str) -> Path:
        value = raw.get(key, default)
        if not isinstance(value, (str, Path)):
            raise ConfigError(f"{key} 必须是路径字符串")
        p = Path(value)
        return p.resolve() if p.is_absolute() else (base / p).resolve()

    server = raw.get("server") or {}
    if not isinstance(server, dict):
        raise ConfigError("server 必须是映射")
    server = {
        "host": server.get("host", "127.0.0.1"),
        "port": int(server.get("port", 8765)),
        **{k: v for k, v in server.items() if k not in {"host", "port"}},
    }

    mcp_servers = raw.get("mcp_servers") or {}
    if not isinstance(mcp_servers, dict):
        raise ConfigError("mcp_servers 必须是映射")
    for name, spec in mcp_servers.items():
        if not isinstance(spec, dict):
            raise ConfigError(f"mcp_servers.{name} 必须是映射")
        if "command" not in spec and spec.get("transport", "stdio") == "stdio":
            raise ConfigError(f"mcp_servers.{name} 缺少 command")

    providers = raw.get("providers") or {}
    if not isinstance(providers, dict):
        raise ConfigError("providers 必须是映射")
    for name, spec in providers.items():
        if not isinstance(spec, dict) or "type" not in spec:
            raise ConfigError(f"providers.{name} 必须是含 type 的映射")

    default_provider = raw.get("default_provider")
    if default_provider is None and providers:
        default_provider = "mock" if "mock" in providers else next(iter(providers))
    if default_provider is not None and providers and default_provider not in providers:
        raise ConfigError(f"default_provider={default_provider!r} 不在 providers 中")

    web_default = Path(__file__).resolve().parent.parent / "web"
    web_raw = raw.get("web_dir")
    web_dir = (
        (Path(web_raw).resolve() if Path(web_raw).is_absolute() else (base / web_raw).resolve())
        if web_raw
        else web_default
    )

    return LoomConfig(
        path=resolved.resolve(),
        base_dir=base,
        data_dir=path_value("data_dir", ".agentloom"),
        workflows_dir=path_value("workflows_dir", "workflows"),
        skills_dir=path_value("skills_dir", "skills"),
        web_dir=web_dir,
        server=server,
        mcp_servers=mcp_servers,
        providers=providers,
        default_provider=default_provider,
        raw=raw,
    )
