# -*- coding: utf-8 -*-
"""真实客户端配置(批 7 A:只存地址 + token 环境变量名)。

设计
----
未来用户只提供两样东西:客户端地址(base_url)和「token 放在哪个环境变量里」
(token_env)。配置文件 ``data/exec_real_config.json``(私密,已在 .gitignore 覆盖)
**只存环境变量名,绝不存 token / 密码**;读到文件里出现 token 类字段直接拒绝。

配置优先级(逐字段)
------------------
1. 环境变量 ``EXECUTOR_BROKER_URL`` / ``EXECUTOR_BROKER_TOKEN`` / ``EXECUTOR_BROKER_ACCOUNT``
   (旧方式,完整可用,保持向后兼容);
2. 配置文件 ``EXEC_REAL_CONFIG`` 指向的 JSON(缺省 ``<数据根>/data/exec_real_config.json``);
   token 再经 ``token_env`` 指定的环境变量解析。

``EXECUTOR=real`` 下缺 base_url / token / account 任一项 → ``BrokerError(config_missing)``
列出缺项(fail-closed,调用方 exit 2);配置非法 → ``BrokerError(config_invalid)``。

文件权限(批 7b)
----------------
配置文件含账户号/报备号等半敏感信息,读到时**必须 0600**(仅属主可读写);
``stat().st_mode`` 出现任何 group/other 位(``mode & 0o077``)→ ``config_invalid`` 拒绝,
错误消息给出实际权限与修复命令 ``chmod 600 <path>``,但**不回显文件内容**。
选 fail-closed 而非仅告警的依据:EXECUTOR=real 整条链已是 fail-closed 口径(缺配置即
拒绝启动),权限过宽属于「配置不安全」而非「可继续降级运行」;只告警会让「某次 umask
放宽写出的 644 文件」长期带着账号/报备裸奔。本文件目前无代码创建路径(用户手工创建),
所以「创建时 0600」以 runbook 指令为准,代码侧在读取入口兜底。

样例(不含任何密钥)::

    {
      "base_url": "http://192.0.2.10:1430",
      "token_env": "EXEC_BROKER_TOKEN",
      "account_id": "1234567",
      "filing_no": "报备号",
      "strategy_id": "策略ID",
      "timeout_sec": 10
    }
"""
from __future__ import annotations

import json
import os
import re
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from . import io_log
from .base import BrokerError

CONFIG_PATH_ENV = "EXEC_REAL_CONFIG"
DEFAULT_CONFIG_NAME = "exec_real_config.json"
DEFAULT_TOKEN_ENV = "EXECUTOR_BROKER_TOKEN"
DEFAULT_TIMEOUT_SEC = 10.0
MIN_TIMEOUT_SEC = 1.0
MAX_TIMEOUT_SEC = 120.0
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# 配置文件里出现密钥类键(子串口径:my_token/api_key/apiKey/pwd/authorization 等)
# = 把密钥写进文件,直接拒绝(不静默丢弃,防"以为存好了")。token_env 是变量名,放行。
_ALLOWED_SECRET_LIKE_KEY = "token_env"


@dataclass(frozen=True)
class RealExecConfig:
    path: Path
    base_url: str = ""
    token_env: str = ""
    account_id: str = ""
    filing_no: str = ""
    strategy_id: str = ""
    timeout_sec: float = DEFAULT_TIMEOUT_SEC

    def __repr__(self) -> str:  # 防误把 token_env 的值当 token 打出来(本类不含 token)
        return (
            f"RealExecConfig(path={self.path!s}, base_url={self.base_url!r}, "
            f"token_env={self.token_env!r}, account_id={io_log.mask_account(self.account_id) if self.account_id else ''}, "
            f"timeout_sec={self.timeout_sec})"
        )


@dataclass(frozen=True)
class RealCredentials:
    base_url: str
    token: str
    account_id: str
    timeout_sec: float = DEFAULT_TIMEOUT_SEC
    filing_no: str = ""
    strategy_id: str = ""
    token_env: str = ""
    source: str = "env"
    config_path: Path | None = None

    def __repr__(self) -> str:
        return (
            f"RealCredentials(base_url={self.base_url!r}, token={REDACTED_TOKEN!r}, "
            f"account_id={io_log.mask_account(self.account_id) if self.account_id else ''}, timeout_sec={self.timeout_sec})"
        )


REDACTED_TOKEN = "***REDACTED***"


def default_config_path() -> Path:
    try:
        from pick_repo import data_root  # noqa: PLC0415

        return Path(data_root()) / "data" / DEFAULT_CONFIG_NAME
    except Exception:  # noqa: BLE001 - 数据根解析失败时回落本仓
        return Path(__file__).resolve().parents[2] / "data" / DEFAULT_CONFIG_NAME


def _config_candidates(source: Mapping[str, str]) -> list[Path]:
    explicit = str(source.get(CONFIG_PATH_ENV) or "").strip()
    if explicit:
        return [Path(explicit).expanduser()]
    # 显式指定路径只认那一个;缺省路径同时看数据根与代码根(本机双仓布局)。
    paths = [default_config_path()]
    code_root_path = Path(__file__).resolve().parents[2] / "data" / DEFAULT_CONFIG_NAME
    if code_root_path != paths[0]:
        paths.append(code_root_path)
    return paths


def _as_str(value: Any, key: str, path: Path) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise BrokerError(
            "config_invalid",
            f"{path} 字段 {key} 必须是字符串,收到 {type(value).__name__}",
            raw={"path": str(path), "field": key, "value": repr(value)},
        )
    return value.strip()


def _require_private_mode(path: Path) -> None:
    """配置文件必须 0600(group/other 任一位可读/可写即拒绝,fail-closed)。

    只报权限数字与修复命令,不读也不回显文件内容(避免坏文件把内容带进错误日志)。
    stat 失败(权限不足等)同样按配置不可信拒绝。
    """
    try:
        mode = path.stat().st_mode & 0o777
    except OSError as exc:
        raise BrokerError(
            "config_invalid",
            f"真实客户端配置无法检查权限: {path}: {exc}",
            raw={"path": str(path)},
        ) from exc
    if mode & 0o077:
        raise BrokerError(
            "config_invalid",
            f"{path} 权限 {mode:04o} 过宽:含账号/报备信息,必须 0600"
            f"(执行 chmod 600 {path})",
            raw={"path": str(path), "mode": f"{mode:04o}"},
        )


def load_real_config(source: Mapping[str, str] | None = None) -> RealExecConfig | None:
    """读配置文件;不存在返回 None(不报错);JSON/类型非法抛 config_invalid。"""
    env = os.environ if source is None else source
    for path in _config_candidates(env):
        if not path.exists():
            continue
        _require_private_mode(path)
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except OSError as exc:
            raise BrokerError(
                "config_invalid",
                f"真实客户端配置读失败: {path}: {exc}",
                raw={"path": str(path)},
            ) from exc
        except ValueError as exc:
            raise BrokerError(
                "config_invalid",
                f"真实客户端配置不是合法 JSON: {path}: {exc}",
                raw={"path": str(path)},
            ) from exc
        if not isinstance(payload, dict):
            raise BrokerError(
                "config_invalid",
                f"真实客户端配置应为 JSON 对象: {path}",
                raw={"path": str(path)},
            )
        forbidden = sorted({
            str(key).strip()
            for key in payload
            if str(key).strip().lower().replace("-", "_") != _ALLOWED_SECRET_LIKE_KEY
            and io_log.is_sensitive_key(key)
        })
        if forbidden:
            raise BrokerError(
                "config_invalid",
                f"{path} 出现密钥类字段 {forbidden}:只允许存环境变量名 token_env,禁止把 token/密码写进文件",
                raw={"path": str(path), "forbidden": forbidden},
            )
        token_env = _as_str(payload.get("token_env"), "token_env", path)
        if token_env and not _ENV_NAME_RE.match(token_env):
            raise BrokerError(
                "config_invalid",
                f"{path} token_env={token_env!r} 不是合法环境变量名",
                raw={"path": str(path), "field": "token_env", "value": token_env},
            )
        timeout_raw = payload.get("timeout_sec", DEFAULT_TIMEOUT_SEC)
        try:
            timeout = float(timeout_raw)
        except (TypeError, ValueError) as exc:
            raise BrokerError(
                "config_invalid",
                f"{path} timeout_sec 非数字: {timeout_raw!r}",
                raw={"path": str(path), "field": "timeout_sec", "value": repr(timeout_raw)},
            ) from exc
        if timeout < MIN_TIMEOUT_SEC or timeout > MAX_TIMEOUT_SEC:
            raise BrokerError(
                "config_invalid",
                f"{path} timeout_sec={timeout} 越界(允许 {MIN_TIMEOUT_SEC}~{MAX_TIMEOUT_SEC} 秒)",
                raw={"path": str(path), "field": "timeout_sec", "value": timeout},
            )
        return RealExecConfig(
            path=path,
            base_url=_as_str(payload.get("base_url"), "base_url", path),
            token_env=token_env,
            account_id=_as_str(payload.get("account_id"), "account_id", path),
            filing_no=_as_str(payload.get("filing_no"), "filing_no", path),
            strategy_id=_as_str(payload.get("strategy_id"), "strategy_id", path),
            timeout_sec=timeout,
        )
    return None


def resolve_real_credentials(
    source: Mapping[str, str] | None = None,
    *,
    config: RealExecConfig | None = None,
) -> RealCredentials:
    """把「环境变量 + 配置文件」合成一份可直接构造客户端的凭据(fail-closed)。"""
    env = os.environ if source is None else source
    cfg = config if config is not None else load_real_config(env)

    base_url = str(env.get("EXECUTOR_BROKER_URL") or "").strip() or (cfg.base_url if cfg else "")
    if base_url:
        parts = urllib.parse.urlsplit(base_url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise BrokerError(
                "config_invalid",
                "base_url 必须是完整的 http(s) 地址(含主机,如 http://host:1430);"
                "为防泄漏具体值不回显",
                raw={"field": "base_url"},
            )
        if parts.username or parts.password:
            raise BrokerError(
                "config_invalid",
                "base_url 不应包含用户名/密码(userinfo);token 请放环境变量,不要拼进地址",
                raw={"field": "base_url"},
            )
    base_url = base_url.rstrip("/")

    token_env = str(env.get("EXECUTOR_BROKER_TOKEN_ENV") or "").strip() or (cfg.token_env if cfg else "")
    direct_token = str(env.get("EXECUTOR_BROKER_TOKEN") or "").strip()
    token = ""
    if direct_token:
        token = direct_token
    elif token_env:
        token = str(env.get(token_env) or "").strip()

    account_id = str(env.get("EXECUTOR_BROKER_ACCOUNT") or "").strip() or (cfg.account_id if cfg else "")

    missing: list[str] = []
    # 顺序与 REAL_REQUIRED_ENV 对齐(旧调用方/测试依赖该顺序)。
    if not base_url:
        missing.append("EXECUTOR_BROKER_URL")
    if not token:
        missing.append(token_env or DEFAULT_TOKEN_ENV)
    if not account_id:
        missing.append("EXECUTOR_BROKER_ACCOUNT")
    if missing:
        raw: dict[str, Any] = {"missing": missing, "required": [
            "EXECUTOR_BROKER_URL", "EXECUTOR_BROKER_TOKEN", "EXECUTOR_BROKER_ACCOUNT",
        ]}
        if cfg is not None:
            raw["config_path"] = str(cfg.path)
        hint = ""
        if token_env:
            hint = f";token 请导出到环境变量 {token_env}"
        raise BrokerError(
            "config_missing",
            "EXECUTOR=real 缺少必填配置: " + ", ".join(missing) + hint,
            retryable=False,
            raw=raw,
        )

    timeout = cfg.timeout_sec if cfg is not None else DEFAULT_TIMEOUT_SEC
    return RealCredentials(
        base_url=base_url,
        token=token,
        account_id=account_id,
        timeout_sec=timeout,
        filing_no=(cfg.filing_no if cfg else ""),
        strategy_id=(cfg.strategy_id if cfg else ""),
        token_env=token_env,
        source="config" if (cfg is not None and not direct_token) else "env",
        config_path=(cfg.path if cfg is not None else None),
    )