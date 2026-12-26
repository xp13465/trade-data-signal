#!/usr/bin/env python3
"""notify.py - update_all 监控通知工具（多渠道：邮件 + Telegram + 飞书 + alerts 文件）。

多渠道分发（send()）：先邮件后 Telegram 再飞书，各渠道独立失败不互相阻塞，返回聚合结果
{"email": bool, "telegram": bool, "feishu": bool}。

- 邮件：复用 config/email.json（字段：smtp/port/user/password/to，SMTP SSL，163->QQ）。
- Telegram：读 config/telegram.json（bot_token/chat_id/api_base，POST Bot API sendMessage；
  国内 GFW 不可达时 api_base 设 CF Workers 反代 URL，详见 telegram.json.example）。
- 飞书：读 config/feishu.json（app_id/app_secret 从 .env 读 FEISHU_APP_ID/FEISHU_APP_SECRET，
  四群 chat_id 映射 alert=运维群/agent_done=开发群/report=报告群/follow=跟单群，tenant_access_token +
  im/v1/messages API，详见 feishu.json.example 与 docs/feishu-bot-integration-plan.md）。
- 严重告警额外写 data/alerts/latest.md（覆盖式记最新一次严重），供下轮 Claude 开工优先排查。
  （--dry-run 下该写入被 write_alert 内部 guard 挡下，零落盘，#184 2026-10-07）
- 邮件兜底保留：飞书失败不阻塞邮件（best-effort），SEVERE 告警邮件始终发（防飞书故障无通知）。

用法（CLI）:
  notify.py <subject> <body> [--severe] [--alert-issue <issue> [--alert-log <path>]]
             [--from-prefix <prefix>] [--dry-run] [--feishu-group <key>] [--feishu-only]
             [--reply-to-message-id <id>]
  notify.py --agent-done <name> <summary> [--dry-run]
             （agent 完成通知：发邮件直达用户绕过主控队列，5min 去重防轰炸；飞书固定发开发群）

  --reply-to-message-id  飞书引用回复：body 加 reply_to_message_id，把消息作为对指定
                    消息 ID 的引用回复发送（回复挂靠在原消息下方，任务状态可挂靠追踪）。
                    仅飞书应用模式（im/v1/messages）生效，email/telegram 忽略此参数。

  --severe          2026-07-20 改造：仅用于 write_alert 语义标记（SEVERE_PREFIX 已置空串，
                    subject 前缀由调用方控制，统一 [告警]/[完成]/[恢复] 模板）。
  --alert-issue     写 data/alerts/latest.md（issue 一句话 + 详情=body + 日志路径）
  --alert-log       配合 --alert-issue，记录日志文件路径
  --from-prefix     邮件发件人名前缀（如 [告警] -> "From: [告警] 信号实验室 <user>"）。
                    默认 None 时用 "信号实验室监控"。
  --feishu-group    飞书群 key 显式覆盖（alert/agent_done/report/follow）
  --feishu-only     只发飞书（跳过邮件/Telegram），调试用
  --dry-run         不真发，只 print 到 stderr（自验用）；#184：**也不写 latest.md**
                    （--alert-issue 在本模式下由 write_alert 内部 guard 挡下，零落盘）

各渠道发送失败只 print 警告不抛异常（不阻塞调用方，update_all 末尾 || true 双保险）。
"""
from __future__ import annotations

import argparse
try:
    import certifi
except ImportError:  # launchd/裸系统 python 无 certifi: _ssl_cafile() 回退系统 CA 路径
    certifi = None  # (rebase 冲突解决: main 侧 certifi 回退 + 本分支 hashlib 指纹, 两边全保留)
import functools
import hashlib
import html
import json
import os
import re
import smtplib
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate
from pathlib import Path

# #123 R4(2026-10-01): staticdata 备份失败分级判定纯函数(scripts/alert_denoise_rules.py,
# 与 schedule_monitor.sh 共享同一实现; 本文件在同目录, import 直接可用)。
import alert_denoise_rules as adr  # noqa: E402
from pick_repo import data_root  # noqa: E402  (#384 批4: 数据根唯一权威入口)


def _ssl_cafile() -> str | None:
    """SMTP_SSL 等 TLS 场景的 CA 证书路径: 优先 certifi; launchd/裸系统 python 无
    certifi 时回退系统 CA 路径(openssl 默认 cafile → macOS /etc/ssl/cert.pem →
    Linux 常规路径), 全缺则 None(交回 openssl 默认行为)。"""
    if certifi is not None:
        return certifi.where()
    try:
        default_cafile = ssl.get_default_verify_paths().cafile
    except Exception:  # noqa: BLE001 - 探测失败不致命, 继续走候选路径
        default_cafile = None
    candidates = [default_cafile, "/etc/ssl/cert.pem",
                  "/etc/ssl/certs/ca-certificates.crt"]
    for cand in candidates:
        if cand and Path(cand).exists():
            return cand
    return None


# #245 L3e(2026-10-10): REPO 接 env —— 云上 41/41 systemd units 均已设
#   Environment=REPO=<运行树>, 本行改为 env 优先(沿用本文件既有 env 先例:
#   :118 台账路径 / :163 tree 字段 / :2406·:2446·:2496 升级档), 使下列**全部派生量**
#   (EMAIL_CONFIG/TELEGRAM_CONFIG/FEISHU_CONFIG、ALERTS_DIR/ALERTS_FILE、DEDUP_FILE、
#   WARNING_BUFFER_FILE/INFO_LOG_FILE/各 lock)单点化到同一棵树。
# 根因(1009-real-faults §C): 代码树 trade-data/scripts 是 symlink → trade-data-signal/scripts,
#   py 侧 `Path(__file__).resolve()` 穿透 symlink 落**代码树**、sh 侧字面路径落**运行树** ⇒
#   dedup/latest/buffer 双树分裂(37% 键窗仅存单树)、运行树读侧判据对 py 告警失明。
# 无 env 时回退 absolute()(保持 symlink 字面路径) = 现行为, 零回归。
# #384 批4: 该回退已收敛为 pick_repo.data_root()(env REPO 读侧守卫 → 按调用侧布局派生,
# 内部即 absolute() 字面路径语义), notify 不再自解析脚本祖先。
REPO = Path(os.environ.get("REPO") or data_root())
EMAIL_CONFIG = REPO / "config" / "email.json"
TELEGRAM_CONFIG = REPO / "config" / "telegram.json"
FEISHU_CONFIG = REPO / "config" / "feishu.json"
ALERTS_DIR = REPO / "data" / "alerts"
ALERTS_FILE = ALERTS_DIR / "latest.md"
# notify.py 去重文件(独立于 schedule_monitor 的 alert_state.json,互不污染)。
# 结构: {"<dedup_key>": {"last_alerted": "YYYY-MM-DD HH:MM:SS"}}。
# 不进 git(运行时数据,与 alert_state.json 同级 .gitignore 忽略)。
DEDUP_FILE = REPO / "data" / "notify_dedup.json"

# Optional operations contract. No title heuristics: legacy business messages
# retain their routing. These fields are merged by schedule under the same lock.
OPS_RECEIPT_FIELDS = (
    "notified_event_id", "notified_at", "notified_channels",
    "last_recovery_notified_event_id", "last_recovery_notified",
    "last_escalation_notified_event_id", "last_escalation_notified",
    "last_recovery_notified_channels", "last_escalation_notified_channels",
    "last_notification_attempt", "notification_claim",
)
OPS_CHANNELS = ("email", "telegram", "feishu")
OPS_CLAIM_SECONDS = 180
_OPS_LOCAL = threading.local()


def _ops_refs(refs):
    if isinstance(refs, str):
        refs = json.loads(refs)
    if not isinstance(refs, list) or len(refs) != 1:
        raise ValueError("ops_event_refs requires one event and its complete payload")
    r = refs[0]
    if not isinstance(r, dict) or set(r) != {"key", "event_id", "phase", "source_run"}:
        raise ValueError("ops_event_refs requires key,event_id,phase,source_run")
    if any(not isinstance(r[k], str) or not r[k].strip() for k in ("key", "event_id", "phase")):
        raise ValueError("empty event identity")
    if r["phase"] not in ("active", "escalation", "recovery"):
        raise ValueError("invalid event phase")
    if r["source_run"] is not None and (not isinstance(r["source_run"], str) or not r["source_run"].strip()):
        raise ValueError("source_run must be a real run or null")
    return [dict(r)]


def _ops_read_state():
    state = json.loads((REPO / "data/alert_state.json").read_text())
    if not isinstance(state, dict):
        raise ValueError("alert_state must be an object")
    return state


@contextmanager
def _ops_state_lock():
    import fcntl
    path = REPO / "data/.alert_state.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as fh:
        if not _flock_ex_wait(fh, timeout_s=5, label="alert_state"):
            raise TimeoutError("alert_state lock busy")
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _ops_write_state(state):
    path = REPO / "data/alert_state.json"
    tmp = path.with_name(path.name + ".notify." + uuid.uuid4().hex)
    try:
        mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        with os.fdopen(fd, "w") as fh:
            json.dump(state, fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _ops_audit(refs, decision, detail=""):
    # Existing internal info outlet, no body/config secrets and no new ledger.
    rec = {"ts": datetime.now().isoformat(), "subject": "ops notification " + decision,
           "ops_event_refs": refs, "decision": decision, "detail": detail}
    print("[notify][ops] " + json.dumps(rec, ensure_ascii=False), file=sys.stderr)
    return _append_jsonl(INFO_LOG_FILE, rec)


def _ops_phase_channels(refs, state):
    phase, event = refs[0]["phase"], refs[0]["event_id"]
    prefix = "notified" if phase == "active" else "last_" + phase + "_notified"
    channels = state.get(prefix + "_channels")
    if phase != "active" and not isinstance(channels, dict):
        # 0687 already kept the actual channels of its last attempt. Preserve
        # that evidence when adding phase totals; never infer channels from a flag.
        attempt = state.get("last_notification_attempt") or {}
        if attempt.get("phase") == phase:
            channels = attempt.get("channels")
    if state.get(prefix + "_event_id") != event or not isinstance(channels, dict):
        return dict.fromkeys(OPS_CHANNELS, False)
    return {c: channels.get(c) is True for c in OPS_CHANNELS}


def _ops_decision(refs, state=None, continuing=False):
    r = refs[0]
    try:
        st = (state if state is not None else _ops_read_state()).get(r["key"])
    except (OSError, ValueError):
        st = None
    if not isinstance(st, dict) or not st.get("event_id"):
        return "unknown", {}, "state unavailable or event identity missing"
    if st["event_id"] != r["event_id"]:
        return "superseded", st, "key now belongs to another event; health unknown"
    phase = r["phase"]
    accepted = _ops_phase_channels(refs, st)
    targets = (set(OPS_CHANNELS) if phase != "recovery" else
               {c for c in OPS_CHANNELS if (st.get("notified_channels") or {}).get(c) is True})
    if targets and all(accepted[c] for c in targets) and not continuing:
        return "suppressed", st, "event phase already accepted"
    if (phase != "active" and st.get("last_" + phase + "_notified_event_id") == r["event_id"]
            and not any(accepted.values())):
        return "unknown", st, "legacy phase channels unknown"
    if phase == "recovery":
        if st.get("status") != "recovered" or st.get("requires_action") is not False:
            return "unknown", st, "recovery not verified"
        channels = st.get("notified_channels")
        if (st.get("notified_event_id") == r["event_id"] and isinstance(channels, dict)
                and any(channels.get(c) is True for c in OPS_CHANNELS)):
            return "send", st, "paired recovery"
        # A missing receipt with an active/orphaned attempt is not proof of no send.
        attempt = st.get("last_notification_attempt") or {}
        if st.get("notification_claim") or attempt.get("status") in ("unknown", "partial"):
            return "unknown", st, "first delivery outcome unknown"
        return "suppressed", st, "no accepted first notification"
    if st.get("requires_action") is False and st.get("status") in ("pending", "recovered"):
        return "suppressed", st, "verified no action required"
    if st.get("requires_action") is True and st.get("status") == "active":
        return "send", st, "action required"
    return "unknown", st, "action evidence unknown; do not hide fault"


def _ops_result(status, refs, detail="", **extra):
    return {**dict.fromkeys(OPS_CHANNELS, False), "status": status,
            "delivery_status": status, "ops_event_refs": refs,
            "event_results": [{**refs[0], "status": status, "detail": detail}], **extra}


def _ops_gate(refs, dry_run=False, continuing=False):
    decision, st, reason = _ops_decision(refs, continuing=continuing)
    if decision in ("superseded", "suppressed") or (decision == "unknown" and (
            refs[0]["phase"] == "recovery" or reason == "legacy phase channels unknown")):
        if not dry_run:
            _ops_audit(refs, decision, reason)
        return _ops_result(decision, refs, reason)
    return None


def _ops_claim(refs, continuing=False):
    """Atomic claim; no lock crosses a transport call. Missing state fails visible.

    Unknown active faults still send when identity/state exists. Missing/corrupt
    state cannot safely claim: keep the queued payload and return unknown to its
    producer, rather than invent health or overwrite the broken state.
    """
    r = refs[0]
    with _ops_state_lock():
        state = _ops_read_state()
        decision, st, reason = _ops_decision(refs, state, continuing)
        if decision in ("superseded", "suppressed") or (decision == "unknown" and (not st or r["phase"] == "recovery")):
            return None, _ops_result(decision, refs, reason)
        if decision == "unknown":
            _ops_audit(refs, decision, reason)
        old = st.get("notification_claim")
        now = time.time()
        if isinstance(old, dict) and old.get("event_id") == r["event_id"]:
            if float(old.get("expires_at", 0)) > now:
                return None, _ops_result("deferred", refs, "another sender owns event claim")
            _ops_audit(refs, "unknown", "expired claim; prior external acceptance may be lost")
        claim = {"event_id": r["event_id"], "phase": r["phase"], "attempt_id": uuid.uuid4().hex,
                 "claimed_at": now, "expires_at": now + OPS_CLAIM_SECONDS}
        st["notification_claim"] = claim
        _ops_write_state(state)
        return claim, None


def _ops_receipt(refs, claim, results, attempted, status, final=True, confirmed_channels=None):
    """Fresh merge only, preserving business facts and ACK. Return persistence proof."""
    r = refs[0]
    try:
        with _ops_state_lock():
            state = _ops_read_state()
            st = state.get(r["key"])
            if not isinstance(st, dict) or st.get("event_id") != r["event_id"]:
                _ops_audit(refs, "superseded", "late receipt; new event untouched")
                return False
            current = st.get("notification_claim") or {}
            if (current.get("attempt_id") != claim["attempt_id"] or
                    current.get("phase") != r["phase"] or current.get("expires_at", 0) <= time.time()):
                _ops_audit(refs, "unknown", "stale claim receipt rejected; current attempt untouched")
                return False
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            channels = {c: results.get(c, False) for c in OPS_CHANNELS}
            if attempted:
                st["last_notification_attempt"] = {"attempt_id": claim["attempt_id"], "phase": r["phase"],
                    "source_run": r["source_run"], "status": status, "channels": channels,
                    "attempted_channels": list(attempted)}
            confirmed = confirmed_channels if confirmed_channels is not None else channels
            if any(confirmed.get(c) is True for c in OPS_CHANNELS):
                phase = r["phase"]
                if phase in ("active", "escalation"):
                    old = st.get("notified_channels", {}) if st.get("notified_event_id") == r["event_id"] else {}
                    old = old if isinstance(old, dict) else {}
                    st.update(notified_event_id=r["event_id"], notified_at=now,
                              notified_channels={c: confirmed.get(c) is True or old.get(c) is True for c in OPS_CHANNELS})
                if phase in ("escalation", "recovery"):
                    old = _ops_phase_channels(refs, st)
                    st["last_" + phase + "_notified_event_id"] = r["event_id"]
                    st["last_" + phase + "_notified"] = now
                    st["last_" + phase + "_notified_channels"] = {
                        c: confirmed.get(c) is True or old[c] for c in OPS_CHANNELS}
            current = st.get("notification_claim") or {}
            if current.get("attempt_id") == claim["attempt_id"]:
                if final:
                    st.pop("notification_claim", None)
                else:
                    current["expires_at"] = time.time() + OPS_CLAIM_SECONDS
            _ops_write_state(state)
        return True
    except (OSError, ValueError, TimeoutError) as exc:
        _ops_audit(refs, "unknown", "receipt persistence failed: " + type(exc).__name__)
        return False


def _ops_attempted(channel):
    attempt = getattr(_OPS_LOCAL, "attempt", None)
    fence = getattr(_OPS_LOCAL, "fence", None)
    if fence is not None and not fence():
        raise _OpsClaimLost("claim no longer owned before " + channel)
    if attempt is not None and channel not in attempt:
        attempt.append(channel)


class _OpsClaimLost(RuntimeError):
    pass


def _ops_uncertain(channel):
    unknown = getattr(_OPS_LOCAL, "unknown", None)
    if unknown is not None:
        unknown.add(channel)


def _ops_fence(refs, claim):
    if claim.get("outbox_fallback"):
        return True  # serialized by the existing digest lock, no invented state
    try:
        with _ops_state_lock():
            state = _ops_read_state()
            st = state.get(refs[0]["key"], {})
            current = st.get("notification_claim") or {}
            if (st.get("event_id") != refs[0]["event_id"] or
                    current.get("attempt_id") != claim["attempt_id"] or
                    current.get("phase") != refs[0]["phase"] or
                    current.get("expires_at", 0) <= time.time()):
                return False
            current["expires_at"] = time.time() + OPS_CLAIM_SECONDS
            try:
                _ops_write_state(state)
            except OSError:
                # The verified on-disk lease is still valid; don't turn a
                # receipt disk failure into duplicate delivery. Never send past it.
                _ops_audit(refs, "unknown", "claim renewal not persisted; existing lease only")
            return True
    except (OSError, ValueError, TimeoutError):
        return False


def _ops_transmit(subject, body, refs, *, from_prefix=None, feishu_only=False,
                  pending=None, checkpoint=None, only_channels=None):
    """One event, existing transports/outbox, full-content channel receipts only."""
    from alert_digest_delivery import split_posts
    continuing = pending is not None and pending.get("first_attempted", False)
    gate = _ops_gate(refs, continuing=continuing)
    if gate:
        return gate
    try:
        claim, blocked = _ops_claim(refs, continuing=continuing)
    except TimeoutError:
        return _ops_result("deferred", refs, "state lock busy; retry without external attempt")
    except (OSError, ValueError) as exc:
        _ops_audit(refs, "unknown", "claim unavailable: " + type(exc).__name__)
        claim, blocked = None, _ops_result("unknown", refs, "claim unavailable")
    if blocked and blocked["status"] == "unknown" and refs[0]["phase"] != "recovery":
        if pending is None:
            # Do not lose real faults while shared state is broken. The existing
            # durable outbox serializes their eventual unknown-state attempt.
            queued = _absorb_to_digest(subject, body, key=None, category="ops",
                                      from_prefix=from_prefix, ops_event_refs=refs)
            return _ops_result("unknown", refs, "state unavailable; retained for digest retry",
                               retained_in_outbox=queued)
        # Called only under the existing digest delivery lock. No fabricated
        # state/health/receipt: this fallback's durable proof stays in the outbox
        # and outbound ledger. State repair is still required for lifetime dedup.
        claim = {"attempt_id": uuid.uuid4().hex, "outbox_fallback": True}
        blocked = None
        _ops_audit(refs, "unknown", "state unavailable; outbox-serialized fault delivery")
    if blocked:
        _ops_audit(refs, blocked["status"], blocked["event_results"][0]["detail"])
        return blocked
    _, st, _ = _ops_decision(refs, continuing=True)
    targets = {c for c in OPS_CHANNELS if not feishu_only or c == "feishu"}
    if only_channels is not None:
        targets &= set(only_channels)
    if refs[0]["phase"] == "recovery":
        targets &= {c for c in OPS_CHANNELS if (st.get("notified_channels") or {}).get(c) is True}
    cumulative = _ops_phase_channels(refs, st)
    if pending is not None:
        for c in ("email", "telegram"):
            cumulative[c] |= pending["other_success"][c]
        cumulative["feishu"] |= len(pending["confirmed_parts"]) == len(pending["parts"])
    # Wire/ledger results are per attempt. Cumulative receipts only decide what
    # still needs delivery; they must not count as a second email/TG acceptance.
    results = dict.fromkeys(OPS_CHANNELS, False)
    attempted, unknown = [], set()
    previous = {k: getattr(_OPS_LOCAL, k, None) for k in ("attempt", "unknown", "fence")}
    _OPS_LOCAL.attempt, _OPS_LOCAL.unknown = attempted, unknown
    _OPS_LOCAL.fence = lambda: _ops_fence(refs, claim)
    _LEDGER_LOCAL.depth = _ledger_depth() + 1
    status, lost = "failed", False

    def before_channel():
        if _ops_gate(refs, continuing=True) or not _ops_fence(refs, claim):
            raise _OpsClaimLost("event/claim changed before next side effect")

    def save_progress():
        _ops_receipt(refs, claim, results, attempted, "unknown" if unknown else "partial",
                     final=False, confirmed_channels=cumulative)

    try:
        for channel in ("email", "telegram"):
            if channel not in targets or cumulative[channel]:
                continue
            before_channel()
            if channel == "email":
                ok = _send_email(subject, body, from_prefix=from_prefix)
            else:
                text = _html_to_text(body)
                size = max(1, TG_TEXT_LIMIT - len(subject) - 100)
                parts = [text[i:i + size] for i in range(0, len(text), size)] or [""]
                accepted = []
                for part in parts:
                    before_channel()
                    accepted.append(send_telegram(subject, html.escape(part)))
                    if not accepted[-1]:
                        break
                ok = len(accepted) == len(parts) and all(accepted)
            results[channel] = None if channel in unknown else bool(ok)
            cumulative[channel] |= results[channel] is True
            if pending is not None:
                pending["other_success"][channel] = cumulative[channel]
                pending["other_attempted"] = True
                pending["first_attempted"] |= cumulative[channel]
                checkpoint()
            save_progress()
        if "feishu" in targets and not cumulative["feishu"]:
            before_channel()
            if pending is None:
                cfg = load_feishu_config() or {}
                chat_id = (cfg.get("chat_ids") or {}).get("alert", "")
                parts = split_posts(subject, [_html_to_text(body)], chat_id)
                confirmed = []
            else:
                parts, confirmed = pending["parts"], pending["confirmed_parts"]
            for i, part in enumerate(parts):
                if i in confirmed:
                    continue
                before_channel()
                if not send_feishu(subject, body, chat_key="report" if pending is not None else "alert",
                                   feishu_post=part, from_prefix=from_prefix):
                    break
                confirmed.append(i)
                if pending is not None:
                    pending["first_attempted"] = True
                    checkpoint()
                save_progress()
            results["feishu"] = None if "feishu" in unknown else len(confirmed) == len(parts)
            cumulative["feishu"] |= results["feishu"] is True
        status = ("unknown" if unknown else "sent" if targets and all(cumulative[c] for c in targets)
                  else "partial" if any(cumulative.values()) else "failed")
        if not attempted and status == "sent":
            status = "suppressed"
    except _OpsClaimLost as exc:
        lost, status = True, "unknown"
        _ops_audit(refs, status, str(exc))
    except Exception as exc:
        status = "unknown"
        _ops_audit(refs, status, "delivery interrupted: " + type(exc).__name__)
    finally:
        _LEDGER_LOCAL.depth = max(0, _ledger_depth() - 1)
        for k, value in previous.items():
            setattr(_OPS_LOCAL, k, value)
    persisted = _ops_receipt(refs, claim, results, attempted, status, confirmed_channels=cumulative)
    if attempted:
        _record_ledger(subject, results, tier="ops", key=refs[0]["key"], group="report" if pending is not None else "alert",
                       ops_event_refs=refs, attempt_id=claim["attempt_id"], attempted_channels=attempted)
    return _ops_result(status, refs, receipt_persisted=persisted, **results,
                       cumulative_channels=cumulative, claim_lost=lost,
                       attempt_id=claim["attempt_id"], attempted_channels=attempted)


def _ops_feishu_config_event(missing):
    """Notification infrastructure's own incident, never recursive send()."""
    key = "feishu_config_missing"
    try:
        # Healthy business sends do not create files/locks or new event state.
        if not missing:
            st = _ops_read_state().get(key)
            if not isinstance(st, dict) or st.get("status") != "active":
                return None
        with _ops_state_lock():
            try:
                state = _ops_read_state()
            except FileNotFoundError:
                state = {}
            st = state.get(key)
            if missing:
                if not isinstance(st, dict) or st.get("status") != "active":
                    st = {"event_id": uuid.uuid4().hex, "source_run": None,
                          "status": "active", "requires_action": True,
                          "first_seen": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                          "keyword": "feishu_config_missing"}
                    state[key] = st
                    _ops_write_state(state)
                elif not st.get("event_id"):
                    # Adopt an already-open legacy monitor incident once; no
                    # receipt or ACK is fabricated for its unverified history.
                    st.update(event_id=uuid.uuid4().hex, source_run=None, requires_action=True)
                    _ops_write_state(state)
                return [{"key": key, "event_id": st["event_id"], "phase": "active", "source_run": st.get("source_run")}]
            if isinstance(st, dict) and st.get("status") == "active":
                st.update(status="recovered", requires_action=False)
                _ops_write_state(state)
    except FileNotFoundError:
        pass
    except (OSError, ValueError, TimeoutError) as exc:
        _ops_audit([], "unknown", "Feishu config incident state unavailable: " + type(exc).__name__)
    return None


def _ops_defer_warning(subject, body, refs, from_prefix=None, dry_run=False):
    import fcntl
    refs = _ops_refs(refs)
    if dry_run:
        return "dry_run"
    gate = _ops_gate(refs)
    if gate:
        return gate["status"]
    payload = {"ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
               "rid": uuid.uuid4().hex, "subject": subject, "body": body,
               "from_prefix": from_prefix, "ops_event_refs": refs}
    try:
        WARNING_BUFFER_FILE.parent.mkdir(parents=True, exist_ok=True)
        with WARNING_BUFFER_FILE.open("a+") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            fh.seek(0)
            entries, _ = _parse_buffer_lines(fh.read().encode())
            identity = lambda r: tuple(r[k] for k in ("key", "event_id", "phase"))
            if not any(e.get("ops_event_refs") and identity(e["ops_event_refs"][0]) == identity(refs[0]) for e in entries):
                fh.write(json.dumps(payload, ensure_ascii=False) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
        return "enqueued"
    except (OSError, ValueError, KeyError, TypeError):
        return "failed"




def _ops_flush_digest(dry_run=False):
    """Use the existing pending_delivery for exactly one ops payload at a time.

    Old opaque/no-ref snapshots remain with the legacy delivery implementation.
    Superseded/quiet entries are removed whole, with internal audit, never marked
    sent. Unknown recovery stays visible in the buffer; other entries can proceed.
    """
    from alert_digest_delivery import remove_snapshot, signature, split_posts, validate_pending
    try:
        entries, bad = _parse_buffer_lines(ALERT_DIGEST_FILE.read_bytes()) if ALERT_DIGEST_FILE.exists() else ([], [])
        try:
            state = json.loads(ALERT_DIGEST_STATE_FILE.read_text()) if ALERT_DIGEST_STATE_FILE.exists() else {}
        except (OSError, ValueError):
            return None  # preserve the original reader diagnostic and retention
        if not isinstance(state, dict):
            return None  # legacy reader reports malformed state and retains all
        pending = state.get("pending_delivery")
        if pending and not any("ops_event_refs" in e for e in pending.get("entries", [])):
            return None  # historical unverified payload: no inference from titles
        if dry_run:
            return {"sent": False, "n": 0, "n_remaining": len(entries)} if pending or any("ops_event_refs" in e for e in entries) else None
        dropped, eligible = [], []
        for e in entries:
            if "ops_event_refs" not in e:
                continue
            try:
                refs = _ops_refs(e["ops_event_refs"])
                # An in-progress outbox can finish unconfirmed parts, not re-send
                # full-content channels already accepted in this exact snapshot.
                continuing = bool(pending and e in pending["entries"] and pending.get("first_attempted"))
                gate = _ops_gate(refs, continuing=continuing)
                if gate:
                    if gate["status"] in ("suppressed", "superseded"):
                        dropped.append(e)
                else:
                    eligible.append(e)
            except (ValueError, TypeError):
                _ops_audit(e.get("ops_event_refs"), "unknown", "invalid digest reference retained")
        if pending:
            # 0687 froze HTML bodies with stripped-text lines before validation,
            # so these journals could never leave the queue. Repair only that
            # exact, signed, wholly unattempted shape; preserve the original body.
            old_lines = pending.get("lines")
            canonical_lines = [html.unescape(pending.get("body", "").replace("<br>", "\n"))]
            if (old_lines != canonical_lines and old_lines == [_html_to_text(pending.get("body", ""))]
                    and not pending.get("first_attempted") and not pending.get("other_attempted")
                    and not pending.get("confirmed_parts") and not pending.get("complete")
                    and not any((pending.get("other_success") or {}).values())
                    and pending.get("signature") == signature([pending.get("entries"), pending.get("subject"),
                        pending.get("body"), old_lines, pending.get("n")])
                    and pending.get("parts_signature") == signature([pending.get("signature"), pending.get("parts")])):
                _, _, chat_id = _digest_delivery_route()
                pending["lines"] = canonical_lines
                pending["signature"] = signature([pending["entries"], pending["subject"], pending["body"],
                                                  canonical_lines, pending["n"]])
                pending["parts"] = split_posts(pending["subject"], canonical_lines, chat_id)
                pending["parts_signature"] = signature([pending["signature"], pending["parts"]])
                validate_pending(pending)
                _write_digest_delivery_state(state)
            validate_pending(pending)
            if len(pending["entries"]) != 1:
                raise ValueError("mixed ops pending payload cannot be safely split")
            ref = _ops_refs(pending["entries"][0]["ops_event_refs"])
            gate = _ops_gate(ref, continuing=pending["first_attempted"])
            if gate:
                if gate["status"] not in ("suppressed", "superseded"):
                    return {"sent": False, "n": 0, "status": "unknown", "n_remaining": len(entries)}
                dropped += pending["entries"]
                state.pop("pending_delivery")
                _write_digest_delivery_state(state)
                pending = None
        if dropped:
            entries = remove_snapshot(entries, dropped)
            _atomic_write_digest(entries, bad)
            eligible = [e for e in eligible if e in entries]
        if pending is None:
            if not eligible or datetime.now().strftime("%H:%M") < ALERT_DIGEST_HM:
                return None
            # Per-event snapshot deliberately excludes all unrelated bodies.
            e = eligible[0]
            subject, body = e["subject"], e["body"]
            lines = [html.unescape(body.replace("<br>", "\n"))]
            required, route_hash, chat_id = _digest_delivery_route()
            pending = {"version": 1, "entries": [e], "subject": subject, "body": body,
                       "lines": lines, "n": 1, "signature": signature([[e], subject, body, lines, 1]),
                       "parts": split_posts(subject, lines, chat_id), "route_hash": route_hash,
                       "feishu_required": required, "confirmed_parts": [], "other_attempted": False,
                       "other_success": {"email": False, "telegram": False},
                       "first_attempted": False, "complete": False}
            pending["parts_signature"] = signature([pending["signature"], pending["parts"]])
            state["pending_delivery"] = pending
            _write_digest_delivery_state(state)
        validate_pending(pending)
        refs = _ops_refs(pending["entries"][0]["ops_event_refs"])
        if not pending["complete"]:
            # Do not reset accepted parts onto a changed destination silently.
            _, route_hash, _ = _digest_delivery_route()
            if route_hash != pending["route_hash"]:
                _ops_audit(refs, "unknown", "pending destination changed; needs operator review")
                return {"sent": False, "n": 0, "status": "unknown", "n_remaining": len(entries)}
            result = _ops_transmit(pending["subject"], pending["body"], refs, pending=pending,
                                   checkpoint=lambda: _write_digest_delivery_state(state))
            # Completion keeps the old outbox rules; recovery may target email
            # only, so do not falsely mark excluded Feishu parts as accepted.
            _, st, _ = _ops_decision(refs, continuing=True)
            needs_feishu = pending["feishu_required"]
            if refs[0]["phase"] == "recovery":
                needs_feishu = (st.get("notified_channels") or {}).get("feishu") is True
                pending["feishu_required"] = needs_feishu
            cumulative = result.get("cumulative_channels", {})
            selected = set(OPS_CHANNELS)
            if refs[0]["phase"] == "recovery":
                selected = {c for c in OPS_CHANNELS if (st.get("notified_channels") or {}).get(c) is True}
            complete = bool(selected) and all(cumulative.get(c) is True for c in selected)
            if not complete:
                return {"sent": any(result.get(c) is True for c in OPS_CHANNELS), "n": 1,
                        "status": result["status"], "n_remaining": len(entries)}
            pending["complete"] = True
            _write_digest_delivery_state(state)
        current, bad = _parse_buffer_lines(ALERT_DIGEST_FILE.read_bytes())
        kept = remove_snapshot(current, pending["entries"])
        _atomic_write_digest(kept, bad)
        state.pop("pending_delivery")
        # Ops deliveries cannot consume the legacy business digest's daily slot.
        _write_digest_delivery_state(state)
        return {"sent": True, "n": 1, "n_remaining": len(kept)}
    except Exception as exc:
        print("[notify][ops] digest retained: " + type(exc).__name__, file=sys.stderr)
        return {"sent": False, "n": 0, "status": "unknown"}


def _ops_route(subject, body, refs, *, tier=None, dry_run=False, digest=False,
               from_prefix=None, feishu_only=False):
    refs = _ops_refs(refs)
    if dry_run:
        return _ops_result("dry_run", refs)
    gate = _ops_gate(refs)
    if gate:
        return gate
    if tier == "info":
        _ops_audit(refs, "noop", "producer selected info")
        return _ops_result("noop", refs)
    if tier == "warning":
        status = defer_warning(subject, body, from_prefix, ops_event_refs=refs)
        return _ops_result("deferred" if status == "enqueued" else status, refs)
    if digest:
        ok = _absorb_to_digest(subject, body, key=None, category="ops", from_prefix=from_prefix,
                               ops_event_refs=refs)
        return _ops_result("digested" if ok else "failed", refs)
    return _ops_transmit(subject, body, refs, from_prefix=from_prefix, feishu_only=feishu_only)

# ---------------------------------------------------------------------------
# 结构化发送结果(--result-file, 2026-10-21, 告警黑洞根因修)
# 病灶: 调用方靠解析 stderr 字符串(「汇总: 已发出」)判断是否真发出 ⇒ 通道全失败/
#   被静默 suppress 时字符串缺失, 调用方无法区分「抑制」与「发送失败」, 只能每轮重试。
# 修法: 调用方显式传 --result-file <path>, notify 把本次真实路由结果原子写入 JSON:
#   {"status": "sent"|"suppressed"|"failed"|"digested"|"noop"|"dry_run", "detail": "...",
#    "tier": "critical"|..., "channels": {"email": bool, ...}, "dedup_key": "..."}
# status 口径: sent=至少一个真实渠道发出; suppressed=去重窗内主动抑制(设计行为, 非故障);
#   failed=走到了发送但全渠道未发出 / 内部异常; digested=已并入当日摘要 buffer(由 23:25 摘要
#   统一交付 = 已处置, 与「未送达」区分开; 2026-10-22 审查 BLOCK-2); noop=本轮没有真正外发
#   (含 flush 无到期条目/无内容可发; #309 F2 2026-10-26 起 flush 真发出时 status=sent);
#   dry_run=--dry-run 模拟。写入失败只打 stderr, 绝不影响发送主链路。
_RESULT_FILE: str | None = None
_OUTCOME: dict = {"status": "failed", "detail": "未走到任何发送/抑制路径",
                  "tier": None, "channels": {}}


def _reset_outcome() -> None:
    global _OUTCOME
    _OUTCOME = {"status": "failed", "detail": "未走到任何发送/抑制路径",
                "tier": None, "channels": {}}


def _mark_outcome(status: str, detail: str = "", tier: str | None = None,
                  channels: dict | None = None, dedup_key: str | None = None) -> None:
    """记录本次 notify 的真实路由结果(供 --result-file 与调用方机器判定)。"""
    global _OUTCOME
    _OUTCOME = {"status": status, "detail": detail, "tier": tier,
                "channels": dict(channels or {}),
                "dedup_key": dedup_key}

    _OUTCOME["delivery_status"] = ("deferred" if (channels or {}).get("deferred") else "noop" if (channels or {}).get("info_logged") else status)


def _finish(rc: int, status: str, detail: str = "", tier: str | None = None,
            channels: dict | None = None, dedup_key: str | None = None) -> int:
    """标记结果并返回退出码(替换 main 内各分支 `return rc`)。"""
    _mark_outcome(status, detail, tier=tier, channels=channels, dedup_key=dedup_key)
    return rc


def _chmod_like_target(tmp_path, target_path) -> None:
    """tmp+replace 写路径权限保持(P2-A 同类, 2026-11-05): target 存在则取其
    st_mode & 0o7777, 对已存在的 tmp_path 做 os.chmod, 使 os.replace 后最终文件
    权限逐位保持; target 不存在则不动(新文件走各路径默认权限: 普通 open 0644 /
    mkstemp 0600, 不擅自改)。

    必须在 tmp 已写入、replace 之前调用。strict 语义(P2-01, 2026-11-05 引入 /
    2026-12-26 #444 移植回 main): target 不存在(FileNotFoundError)是合法的「新
    文件创建」情形 → 直接 return; 其余 OSError(stat 读权限失败 / chmod 写权限
    失败)一律上抛, 由调用方现有 best-effort except 接管 → 跳过 tmp.replace →
    旧 bytes + 旧 mode 原样保持, 发送主链路不阻塞。旧版 stat/chmod 双双
    `except OSError: pass/return` 吞错后仍执行 replace, 导致原文件 mode 静默漂移
    (如 0600→0644)且旧内容被新内容覆盖——P2-01 真实缺陷。

    调用方须 best-effort 包裹(OSError 可能上抛): _write_result_file /
    _write_state_obj / _save_warning_dedup_state 均已有 try/except Exception 接管;
    _replace_latest 无外层 handler(OSError 会向上冒泡, 由 _update_latest 的调用方
    _mirror_latest_entry 等 best-effort except 兜住)。

    与 _atomic_write_digest 的 fchmod(fd) 同精神; 此处统一用 os.chmod(path) 是
    因为 4 条调用路径中 3 条用 Path.write_text 创建 tmp(无 fd 可用), 改写为 open()
    会漂移各路径业务语义(任务约束: 不允许整体改写), 故走路径形态。mkstemp 路径
    在 fdopen with 块外调用(tmp 文件已落盘存在)。
    """
    try:
        mode = os.stat(target_path).st_mode & 0o7777
    except FileNotFoundError:
        return  # 目标不存在 → 新文件走默认权限, 不改
    # 其余 OSError(如 EACCES 读 stat 失败)上抛: 调用方 best-effort 接管 → 跳过 replace
    os.chmod(tmp_path, mode)  # 失败上抛(不吞 OSError), 同 best-effort 接管契约


def _write_result_file(path: str | None = None) -> None:
    """把 _OUTCOME 原子写入 --result-file(写失败只 stderr, 不阻塞发送主链路)。"""
    target = path or _RESULT_FILE
    if not target:
        return
    try:
        p = Path(target)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps(_OUTCOME, ensure_ascii=False), encoding="utf-8")
        _chmod_like_target(tmp, p)  # P2-A 同类: 保持原文件权限
        tmp.replace(p)
    except Exception as e:  # noqa: BLE001
        print(f"[notify][result] 结果文件写入失败(不影响发送): {e}", file=sys.stderr)


# ---------------------------------------------------------------------------
# W1 L1 度量层（2026-10-10，告警系统性收敛第一波；用户已拍板触碰本冻结面）
# 单点台账 data/alerts/alert_ledger.jsonl —— 记录每一封**实际外发**的通知。
#   · 纯新增追加写、零现有行为变更；best-effort（写失败绝不阻塞发送，同 _mirror_severe）
#   · --dry-run 不写台账（同 latest.md / write_alert 的既有契约）
#   · 路径解析沿用本文件既有 env 先例 Path(os.environ.get("REPO") or REPO)
#     （L2227/L2267/L2317 同款）—— 是既有模式的推广，不是新发明
#   · 出口覆盖：send()/send_to() 记「消息级」一条；_send_email/send_feishu/send_telegram
#     在**被直接调用**（非经 send 分发）时记「单渠道」一条。两级用 _ledger_depth()
#     重入计数器去重（send 分发时置 1，底层渠道看到 depth>0 即跳过），保证
#       ① 覆盖全部真实外发（含 upload_r2 等 in-process 直调 send、brief_push 直调
#          send_feishu/_send_email、send_feishu_post_segmented 等旁路出口）
#       ② 同一消息只记一条（不因 邮件+飞书 双通道记两条）
#   · 台账机制自身绝不告警（防元噪声）
LEDGER_FILENAME = "alert_ledger.jsonl"


def _ledger_path() -> Path:
    """台账文件路径（沿用 env 先例：REPO env 覆盖 > 文件位置推导）。"""
    return Path(os.environ.get("REPO") or REPO) / "data" / "alerts" / LEDGER_FILENAME


# 重入计数（thread-local，防多线程下 send() 分发与底层直调互相误判）：
# >0 = 当前处于某次 send()/send_to() 分发内部 ⇒ 底层渠道不再单独记账。
_LEDGER_LOCAL = threading.local()


def _ledger_depth() -> int:
    return getattr(_LEDGER_LOCAL, "depth", 0)


def _ledger_key_of(subject: str, key: str | None) -> str:
    """台账 key：显式 dedup_key 优先，否则 subject 的 sha1 前 12 位（稳定、跨树可归并）。"""
    if key:
        return str(key)
    return hashlib.sha1(str(subject).encode("utf-8")).hexdigest()[:12]


# 升级提醒主题标记(发送侧 noise_class="escalation" 判据, 覆盖两处模板):
#   · #196 / R7: "[告警] ... 连续 N 天, 升级 critical)"
#   · schedule_monitor._active_escalate: "[告警] 【持续故障升级】{label}"
_ESCALATION_SUBJECT_MARKERS = ("升级 critical", "【持续故障升级】")


def _noise_class_of(subject: str) -> str | None:
    """发送侧噪音标签（告警降噪批次3-B，2026-10-28）：按主题判定，只打四类。

    值域与 `scripts/alert_noise_count.py` docstring 的映射表逐字一致：
      digest / warning_batch / recovery / escalation；其余（普通告警/业务通知）→ None。
    「只打标不改行为」：本函数只喂 `_record_ledger(noise_class=...)`，不参与任何路由/
    抑制判定；重复类(repeat)与 routine_notice 由尺子读侧按谓词计算，不在发送侧打标。
    """
    s = str(subject or "").strip()
    if s.startswith("[告警·摘要]"):
        return "digest"
    if s.startswith("[告警·聚合]"):
        return "warning_batch"
    if _RECOVERY_PREFIX_RE.match(s):
        return "recovery"
    if any(m in s for m in _ESCALATION_SUBJECT_MARKERS):
        return "escalation"
    return None


def _record_ledger(subject: str, results: dict, *, tier: str | None = None,
                   key: str | None = None, source: str | None = None,
                   group: str | None = None, merged_count: int = 0,
                   noise_class: str | None = None,
                   dry_run: bool = False, ops_event_refs=None, attempt_id=None, attempted_channels=None,
                   part: str | None = None) -> None:
    """向单点台账追加一行 JSONL（best-effort，任何失败不影响通知主链路）。

    results：{"email": bool, "telegram": bool, "feishu": bool}——仅当**至少一个真实
      渠道发出**时才记账（「实际外发」口径；全渠道失败=未外发，不记）。
    tier：critical / warning / info / notice / agent_done / subscribe（缺省 notice）。
    key ：dedup_key 或 subject 哈希；source：显式 > NOTIFY_SOURCE > sys.argv[0]。
    group：飞书群 key（alert/report/...），供查询面区分告警群 vs 报告群功能输出口径。
    merged_count：本条聚合消息「被并入的条目数」（L2 预算/摘要层预留，默认 0）。
    noise_class：**发送侧噪音标签**（告警降噪批次3-B，2026-10-28；可选，默认 None）。
      发送侧打标值域（单一事实源，与 scripts/alert_noise_count.py 模块 docstring
      逐字一致）= digest / warning_batch / recovery / escalation；routine_notice 是尺子
      预测值、不在发送侧打标；repeat 由读侧按 24h 谓词算出、不发标签。
      只影响 `alert_noise_count.py` 的归因口径，不改变任何发送行为；旧行无此字段=None，
      读侧一律 `.get()` 兼容。
    dry_run=True 直接短路（不写台账，与 latest.md 同契约）。
    """
    # Ops failures share this ledger; status is not a channel receipt.
    if dry_run or os.environ.get("ALERT_LEDGER_DISABLE") == "1":
        return  # dry-run 不记；ALERT_LEDGER_DISABLE=1 = 一键回滚开关（字节级零副作用）
    try:
        ch = {"email": bool(results.get("email")), "feishu": bool(results.get("feishu"))}
        if telegram_configured():
            ch["telegram"] = bool(results.get("telegram"))
        if not any(ch.values()) and not attempt_id:
            return  # 全渠道未发出 = 未实际外发，不记
        src = source or os.environ.get("NOTIFY_SOURCE") or (
            Path(sys.argv[0]).name if sys.argv and sys.argv[0] else "unknown")
        rec = {
            "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "tree": str(Path(os.environ.get("REPO") or REPO)),
            "tier": tier or "notice",
            "key": _ledger_key_of(subject, key),
            "subject": re.sub(r"\s+", " ", str(subject)).strip(),
            "channels": ch,
            "source": src,
            "group": group,
        }
        if attempt_id:
            rec.update(ops_event_refs=ops_event_refs, attempt_id=attempt_id,
                       attempted_channels=list(attempted_channels or []), ops_category="operations")
            rec["channels"] = {c: results.get(c, False) for c in OPS_CHANNELS}
        if merged_count:
            rec["merged_count"] = int(merged_count)
        if noise_class:
            # 批次3-B：只打四类（见 docstring 值域）；None 不写字段（=旧行形态，读侧兼容）
            rec["noise_class"] = str(noise_class)
        if part:
            # 2026-11-30 体检 P2-4: 长摘要分片(飞书 80 行/16KB 上限)会按同一 subject
            # 写多行台账(第 2+ 片 feishu-only)。加显式分片号 i/n, 让审计能把「同一封摘要
            # 的分片」与「真的重复推送」区分开(旧行为只有 subject, 无法区分)。
            rec["part"] = str(part)
        line = json.dumps(rec, ensure_ascii=False) + "\n"
        p = _ledger_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        import fcntl
        with open(p, "a", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)  # 多进程并发追加串行化，防交错半行
            f.write(line)
            f.flush()
            fcntl.flock(f, fcntl.LOCK_UN)
        print(f"[notify][ledger] 台账登记 {p}", file=sys.stderr)
    except Exception as e:  # noqa: BLE001  台账失败绝不阻塞通知主链路
        print(f"[notify][ledger] 台账写入失败(不影响发送): {e}", file=sys.stderr)


# email.json.example 中的占位密码，识别后跳过实际发送

# email.json.example 中的占位密码，识别后跳过实际发送
PLACEHOLDER_PASSWORD = "<填163邮箱SMTP授权码，非登录密码>"

# telegram.json.example 中的占位值，识别后跳过实际发送
PLACEHOLDER_TG_TOKEN = "YOUR_BOT_TOKEN"
PLACEHOLDER_TG_CHAT = "YOUR_CHAT_ID"

# feishu.json.example 中的占位值，识别后跳过实际发送（app_id/app_secret 优先从 .env 读）
PLACEHOLDER_FEISHU_ID = "cli_xxx"
PLACEHOLDER_FEISHU_SECRET = "YOUR_APP_SECRET"

# Telegram Bot API sendMessage 单条文本上限 4096 字符
TG_TEXT_LIMIT = 4096

# 飞书 text 消息单条长度上限（约 1-2K 量级，取保守 2000；超长截断）
FEISHU_TEXT_LIMIT = 2000

# 飞书 post 富文本（msg_type=post）每段行数上限（2026-08-16 用户定：放开行数+超长分段连发）。
#   - 旧：20 行即截断省略尾部（信息量优先），超长会丢「细讲/风险项/辩论/四角色」。
#   - 新：单条 post 真实上限约 30KB（样式标签占体积），80 行≈5.6K 字符离上限很远；
#         20→80 放宽让 AI预测/买卖点等日常内容完整落一条，不省略。
#   - 仍可能超 80 行（如买卖点全量触发）时，send_feishu 内部按此值每段切分、多段连发
#     （标题带 N/M 序号），绝不省略行（和页面一致）。由此跳过 20 行截断省略逻辑。
FEISHU_POST_MAX_ROWS = 80

# P1-1（2026-08-11 稳定性修复）：飞书发送有限重试 3 次（指数退避 1s/3s/7s）。
# 网络瞬时错误（URLError/HTTP 5xx）与飞书服务端瞬时错误码重试；确定性错误（4xx/
# token 无效/内容非法等）不重试。防止偶发网络抖动/服务端瞬时错误导致消息永久不发。
_FEISHU_SEND_ATTEMPTS = 3
_FEISHU_RETRYABLE_CODES = {99999, 9999, 10001, 10002}

# ── 告警三级分级（2026-08-24，codex 审计降噪改造）─────────────────────────────
# 背景：alert_state.json 59 条告警 54 条 recovered（91.5% 自愈率），大部分推送是瞬时网络
# 抖动而非真实故障，轰炸稀释真故障敏感度。三级路由（冻结契约：只减假警报，critical 真故
# 障仍即时可达用户，行为对照表见 docs/alert-tier-refactor-20260824.md）：
#   critical = 真故障（服务宕/数据丢失/卡死/最终失败）→ 立即邮件+飞书 alert 群（=原 severe 行为）
#   warning  = 高概率自愈类（瞬时超时抖动/rebase 中间态/smoke curl 抖动/监控交接类）
#              → 写 buffer，30min 聚合一批由 flush_warning_batch 发出（schedule_monitor/
#              monitor_72h 每轮尾部调用；满窗口条目合并一封，绝不丢条目）
#   info     = 单次瞬时抖动自愈/已确认项的重复提醒 → 只记 dashboard（info_log.jsonl），不推送
TIER_CRITICAL = "critical"
TIER_WARNING = "warning"
TIER_INFO = "info"
WARNING_BUFFER_FILE = ALERTS_DIR / "warning_buffer.jsonl"
INFO_LOG_FILE = ALERTS_DIR / "info_log.jsonl"
WARNING_BATCH_WINDOW = 1800  # 30min 聚合窗口（秒）
# flush 全生命周期互斥锁（2026-08-26 B1，codex 外审 P1）：snapshot→send→cleanup 整个
# 周期持锁串行化多个 flusher（schedule_monitor 15min 与 monitor_72h 30min 撞车、人工触发
# 与定时重叠）。独立于 buffer 文件本身的 flock——append 方（_append_jsonl）只抢文件锁
# 毫秒级写一行，flusher 抢 flushlock 秒级全程持有，两级锁不冲突。持锁含发送是有意的：
# flush 本就该串行，防两进程基于同一快照重复推送/错位截尾。
WARNING_FLUSH_LOCK_FILE = ALERTS_DIR / "warning_buffer.flushlock"

# ── L2 预算+摘要层(#245 批2, 2026-10-10) ──────────────────────────────────────
# 日预算: 每类别当日直发上限(adr.ALERT_BUDGET); 超预算的 SEVERE 不再即时外发, 改并入
# 当日摘要 buffer(data/alerts/alert_digest.jsonl), 23:25 后首轮 --flush-digest 发 1 条
# [告警·摘要](severe=False, tier=digest, merged_count=N)。计数单一事实源 = W1 台账
# (adr.ledger_day_direct_counts); 未映射类别 exempt(不限预算, 直发)。
# 回滚开关(零代码改动): ALERT_BUDGET_DISABLE=1 = master(gate 全停, 完全回滚);
#   ALERT_DIGEST_DISABLE=1 = flush 全停，send 自动聚合入口 fail-open 直发；
#   显式 --defer-digest/存储 writer 的契约不变。
#   ⚠️ 例外(★2, 2026-10-28 审查 F2): failed-units 停摆通道的 `_defer_digest` 见到
#   ALERT_DIGEST_DISABLE=1 会**主动 fail-open 直发**,不把该通道告警吸进永不外发的 buffer
#   (同集合跨日 = 真故障信号, 宁多勿吞)。即: 摘要关停期间该通道直发照常。
ALERT_DIGEST_FILE = ALERTS_DIR / "alert_digest.jsonl"
ALERT_DIGEST_LOCK_FILE = ALERTS_DIR / "alert_digest.flushlock"
ALERT_DIGEST_STATE_FILE = ALERTS_DIR / "alert_digest_state.json"
ALERT_DIGEST_HM = "23:25"
# ── P1-2(2026-12-24, RCA alert-gap-rca-20261223 §7): warning 积压守卫 ──────────────
# 病灶(12-22 实测): 23:00 的 warning 到 23:30 才并入摘要, 错过 23:25 窗口 ⇒ 压到次日
# 23:25 才可能出线(last_sent_day 每日只前进一次)。守卫在 flush_digest 每轮先判一次:
# 条目已过「其 day 的 23:25 + 2h」且当日摘要未发 → 发一条 critical, 键含最早 day, 6h 去重。
DIGEST_BACKLOG_GRACE_SECONDS = 2 * 3600   # 摘要到期窗口后再等 2h 才算积压(给 23:25 发送留宽限)
DIGEST_BACKLOG_DEDUP_WINDOW = 21600       # 6h 同键抑制(积压未消失最坏 4 封/日, 有界不轰炸)
DIGEST_BACKLOG_KEY_PREFIX = "digest_backlog|"

# ── #264 件C 故障域聚合层 + 件E 非 critical 重复类预算(2026-10-15) ──────────────
# 依据: RCA docs/ops/alert-noise-rca-20261015.md §4.1 C/E(10-15 单日 83 条里, 一个真实
# R2 故障被 7~8 个脚本各自播报 = 同一故障域 28 条; merged_in_digest 仅 3 条/日 ⇒ 预算几乎
# 不挡; 被吸收事件跨日重新计数再发; 恢复类闭合信号无痕迹)。
# 三层结构(与既有 L2 日预算层**正交**, 互不改计数口径):
#   ① 域聚合(C): 同一故障域静默窗(默认 2h)内的派生告警 ⇒ 并入当日摘要, 域首条/跨日首条直发;
#   ② 非 critical 重复类预算(E): notice/warning 的同签名重复 ⇒ 并入摘要, 首现必直发;
#   ③ rollover 记忆(E): 已并入过的签名在 3 天窗内再次出现 ⇒ 仍并入, 不再当新事件重发。
# 不变式(逐条机检, 见 scripts/tests/test_264_alert_domain_budget_20261015.py):
#   · critical 永不因本层被吞: 件E 分支只在 not severe 时可达(结构性豁免);
#   · 首报必达: 域首条/跨日首条/未映射域/新签名 一律直发;
#   · 被并入条目 100% 进摘要正文(逐条 key/来源/正文), 可检索(降噪铁律 L10);
#   · 各层独立回滚开关(ALERT_DOMAIN_DISABLE / ALERT_NOTICE_BUDGET_DISABLE)+
#     既有总开关 ALERT_BUDGET_DISABLE=1(置 1 ⇒ 本层与 L2 一起逐字节回现状)。
ALERT_DOMAIN_STATE_FILE_NAME = adr.ALERT_DOMAIN_STATE_FILENAME
ALERT_DIGEST_SEEN_FILE_NAME = adr.ALERT_DIGEST_SEEN_FILENAME
ALERT_AGGREGATE_SUBJECT_RE = re.compile(r"^\[告警·(?:摘要|聚合)\]")   # 聚合/摘要消息自身绝不入聚合
DIGEST_RECOVERY_TRACE_REASON = "recovery_closure"       # 恢复类「已直发」留痕条目的 reason
# 批次3-B(2026-10-28): 恢复类「只入摘要、未即时直发」条目的 reason(与上面「已直发」区分,
# 摘要正文措辞不得把未外发写成已外发)。
DIGEST_RECOVERY_ABSORB_REASON = "recovery_digest_only"
# 批次3-B(2026-10-28): warning 聚合批「并入摘要」条目的 reason(与超预算/域聚合区分)。
DIGEST_WARNING_BATCH_REASON = "warning_batch_digest_only"
# 批次3-D(2026-10-28, #321 出口分层): 持续故障升级档「并入摘要、未即时直发」的 reason。
# 升级档原为每 24h 直发一封建警(带 --severe), 现改为非 severe + digest_only ⇒ 并入当日
# 摘要(report 群 + 邮件), 摘要里以「同日升级 N 次」计次留痕。**critical 不受影响**:
# 本吸收块要求 not severe, check_failed_units 的「升级 critical」走 --severe 不可达。
DIGEST_ESCALATION_REASON = "escalation_digest_only"

# 批次3-D(2026-10-28, #321 出口分层): 例行提示(如 kelly 冻结表孤儿买、R2 锁跳过)经
# CLI `--digest-only` 并入摘要的 reason。与升级档分开记: 升级=真故障持续未处置(要显眼),
# 例行=数据/作业提示(带 category="routine"), 摘要与账本语义不得混为一谈。
DIGEST_ROUTINE_REASON = "routine_digest_only"
# 摘要**单条**正文字符上限(原有 3000 字截断的单一实现)。批次3-B(2026-10-28)起:
# 汇聚类正文(warning 聚合批/恢复批, 可能 20+ 条明细)一律走 `_absorb_split_to_digest`
# **按行拆成多段**分别入摘要 —— 保证每段都在本上限内, 明细一条不少(§23.10 内容保真:
# 超长只能拆段, 不许截断/省略/「等 N 条」)。禁在别处重复写 3000 字面量。
DIGEST_ENTRY_BODY_LIMIT = 3000
# 「成批」条目的 reason：摘要正文必须把**明细逐条**展开(内容保真 §23.10)。
# 单条告警条目的 body 是告警正文, 摘要里只列标题即可; 但 warning 聚合批/恢复批的**全部
# 信息都在 body 的逐条明细里**(20 条 warning / 20 条恢复), 只列 subject 等于丢内容
# ⇒ flush_digest 对这些 reason 额外展开明细行(见 _split_body_lines)。
_DIGEST_DETAIL_REASONS = (DIGEST_WARNING_BATCH_REASON, DIGEST_RECOVERY_ABSORB_REASON,
                          DIGEST_ESCALATION_REASON, DIGEST_ROUTINE_REASON)
# 摘要正文里的人读原因标签(§6 说人话: 用户可见文案不暴露英文标识; jsonl 里仍是原标识符)
DIGEST_REASON_LABELS = {
    "over_budget": "超当日类别预算",
    "notice_over_budget": "非 critical 重复类超预算",
    "domain_inhibited": "同一故障域静默窗内派生",
    "rollover_digested": "前日已并入的同一重复",
    # 批次3-C(2026-10-28): 近 N 天同签名已直发过 ⇒ 本次并入(跨日收敛)。
    adr.REPEAT_RECENT_ABSORB_REASON: "近 N 天同签名已直发过(跨日重复)",
    DIGEST_RECOVERY_TRACE_REASON: "闭环信号留痕(已直发)",
    DIGEST_RECOVERY_ABSORB_REASON: "恢复信号(本次并入摘要, 未即时单独外发)",
    DIGEST_WARNING_BATCH_REASON: "warning 聚合批(本次并入摘要, 未单独外发)",
    DIGEST_ESCALATION_REASON: "持续故障升级(本次并入摘要, 未单独外发)",
    DIGEST_ROUTINE_REASON: "例行提示(本次并入摘要, 未单独外发)",
    "unmapped": "未映射类别(兜底)",
}

# ── warning 同源指纹降噪（2026-08-26 B1/B2/B3，docs/feishu-aggregate-spam-rootcause-20260826.md §5）──
# 背景：聚合链路"防丢不防噪"——同源告警反复入队 → 每 30min 一封聚合轰炸。
# B1 同源指纹窗口：defer_warning 入队时算归一化指纹，同指纹 4h 内不再入队只累计次数；
# B2 重复计数合并：flush 发送时同源条目显示「[第N次] subject」而非逐条罗列；
# B3 恢复即静默清零：[恢复] 消息到达时清除对应指纹状态，下次再触发从第 1 次重新计。
# 穿透硬门槛（降噪绝不吞真告警）：①窗口内同源新增量达上次通知量的 2 倍（且≥2 条）
#   → 立即穿透入队；②tier 升级到 critical 的告警走 send_tiered critical 分支直发，
#   全程不经 buffer/指纹状态，天然绕过本机制（穿透通道②零改动）。
WARNING_DEDUP_STATE_FILE = ALERTS_DIR / "warning_dedup_state.json"
# 结构: {"<fp16>": {"norm_subject": str, "first_seen": ts, "window_start": ts,
#         "last_seen": ts, "repeat_count": int, "notified_repeat": int,
#         "last_subject": str}}  （ts 均为 "YYYY-MM-DD HH:MM:SS"）
WARNING_DEDUP_WINDOW = 4 * 3600  # 同源指纹静默窗口（秒），固定窗=从首次入队起算，
# 过期后状态清除重新计——持续中的同源告警最多每 4h 可见一封增量批次，永不永久静默
WARNING_DEDUP_BURST_MIN = 2  # 翻倍穿透的最低新增量（上次通知后再积累 ≥max(2,2×通知量) 即穿透）
# 指纹状态专用短锁（codex007 F2 / codex009 P1① 收紧）：串行化 defer/恢复清零/flush
# 快照+清理三类周期，防 os.replace 原子写挡不住的丢更新与 TOCTO（首条预约竞态）。
# ⚠️ 全局锁序（codex009 修订版，单向链，任何路径不得反向嵌套）：
#     WARNING_FLUSH_LOCK_FILE → WARNING_DEDUP_LOCK_FILE（本锁） → buffer 文件 flock
#   · defer_warning：dedup 锁内完成「判定+buffer append+登记」（临界区内取 buffer flock）
#   · _flush_warning_batch_locked 收尾：flush 锁全程持有，快照在 dedup 锁内，
#     cleanup 的 buffer flock 作为 dedup 临界区**内层锁**
#   · clear_warning_dedup_for_recovery：只持 dedup 锁（不碰 buffer）
#   无任何「持 buffer flock 等 dedup 锁」的反向路径（2026-08-26 全调用点核查：
#   _append_jsonl 仅 defer 临界区与 info 日志（独立文件无嵌套）调用；flush 头部两次
#   buffer flock 均即取即放不嵌套）。锁获取失败 fail-open 无锁继续=退化为旧并发行为
#   （可能少计一次/偶发重复条目），方向宁多发不吞，绝不因锁问题阻塞告警链路。
WARNING_DEDUP_LOCK_FILE = ALERTS_DIR / "warning_dedup.lock"


def _feishu_backoff(attempt: int) -> float:
    """指数退避：attempt=0->1s, 1->3s, 2->7s。返回 sleep 秒数。"""
    secs = float(2 ** attempt + attempt)  # 1, 3, 7
    time.sleep(secs)
    return secs

# ⚠️ 飞书 post 文本色实测结论（2026-08-11）：im/v1/messages 的 post text 标签**不支持**
# style.color（任何色名/hex 都报 230001 invalid message content，实测验证）。
# 彩色语义改用【彩色 emoji 前缀 + md 加粗表头】实现（🔴买/🟢卖/⚪持有，A股红涨绿跌与平台信号灯一致，md 支持 **加粗**）。
# 后续若飞书 API 开放 style 支持，再恢复 post_text 的 color 参数。

# 飞书 tenant_access_token 缓存（2h 有效，过期前 120s 刷新复用）
_FEISHU_TOKEN_CACHE: dict = {"token": None, "expire_at": 0.0}
# 飞书 open.feishu.cn（中国版域名）
FEISHU_API_BASE = "https://open.feishu.cn"

# SEVERE_PREFIX 保留空串（2026-07-20 改造：由调用方在 subject 表达严重程度，统一 [告警] 前缀）。
# --severe 标记仍用于 write_alert 写 data/alerts/latest.md（独立于 subject 前缀）。
SEVERE_PREFIX = ""

# 邮件移动端适配 CSS（@media max-width:600px）：表格转块级（thead 隐藏、tr 卡片、td 全宽）
# + 字号缩 + 列宽弹性 + 长文本换行。修手机预览错位（build_email 原 body max-width:720px +
# 固定列宽 48/56/130px 在窄屏溢出）。check_signals.py / check_nt_signals.py 的 build_email
# <head> 里引用本常量（同一段 CSS 两脚本共用，改一处生效）。
MOBILE_EMAIL_CSS = """<style>
@media (max-width:600px){
  body{max-width:100% !important;padding:10px !important;font-size:13px !important;}
  table{width:100% !important;font-size:12px !important;}
  thead{display:none !important;}
  tr{display:block !important;margin:0 0 10px 0 !important;border:1px solid #e5e6eb !important;border-radius:8px !important;}
  td{display:block !important;width:100% !important;box-sizing:border-box !important;padding:5px 10px !important;text-align:left !important;border:none !important;word-wrap:break-word !important;overflow-wrap:break-word !important;white-space:normal !important;}
}
</style>"""


def load_email_config() -> dict | None:
    """读 config/email.json。不存在/解析失败返回 None。"""
    if not EMAIL_CONFIG.exists():
        print(f"[notify] config/email.json 不存在，跳过邮件", file=sys.stderr)
        return None
    try:
        return json.loads(EMAIL_CONFIG.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        print(f"[notify] config/email.json 解析失败：{e}", file=sys.stderr)
        return None


def load_telegram_config() -> dict | None:
    """读 config/telegram.json。不存在/解析失败返回 None。

    文件不存在视为"未配置"（静默跳过，与 email.json 不存在同口径）。
    """
    if not TELEGRAM_CONFIG.exists():
        return None
    try:
        return json.loads(TELEGRAM_CONFIG.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        print(f"[notify] config/telegram.json 解析失败：{e}", file=sys.stderr)
        return None


def telegram_configured() -> bool:
    """telegram 是否已真正配置（配置文件存在且 bot_token/chat_id 非占位符非空）。

    告警噪音根治 2026-09-11(docs/alerts/alert-noise-rootfix-20260910.md B4):
    telegram.json 是 YOUR_BOT_TOKEN 占位符从未配置, 之前每条告警都带 telegram=FAIL(视觉放大器)。
    本函数供告警汇总/镜像用——未配置的通道不应显示 FAIL(那是"发送失败", 未配置是"跳过")。
    判定口径与 send_telegram L387-402 对齐: 文件缺失/解析失败/占位符/空 → 未配置。
    """
    cfg = load_telegram_config()
    if cfg is None:
        return False
    token = str(cfg.get("bot_token", "")).strip()
    chat = str(cfg.get("chat_id", "")).strip()
    return bool(token and chat and token != PLACEHOLDER_TG_TOKEN and chat != PLACEHOLDER_TG_CHAT)


def _html_to_text(html: str) -> str:
    """简易 HTML -> 纯文本（Telegram 不支持 table 等富 HTML，转纯文本发送）。

    <br>/<p>/<div>/<tr>/<li>/<h*> -> 换行，<td>/<th> -> ' | ' 分隔，其余标签剥离，
    HTML 实体反转义，多余空行折叠。
    """
    text = re.sub(r"<br\s*/?>", "\n", html, flags=re.I)
    text = re.sub(r"</?(p|div|tr|li|h[1-6])\b[^>]*>", "\n", text, flags=re.I)
    text = re.sub(r"</?(td|th)\b[^>]*>", " | ", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)  # 剥离剩余标签
    text = (text.replace("&amp;", "&").replace("&lt;", "<")
                .replace("&gt;", ">").replace("&nbsp;", " "))
    text = re.sub(r"\n{3,}", "\n\n", text)  # 折叠多余空行
    return text.strip()


# ── 飞书 post 富文本（msg_type=post，报告群信号消息用）──────────────────────────
# 飞书官方规范：post 消息 content（app 模式 im/v1/messages）= {"zh_cn": {"title": ...,
# "content": [...]}}（实测无 post 外层包；webhook 模式才需 {"post": ...} 外层）。
# content 为二维数组：外层=行，内层=该行的 tag 列表（text/md/a/at/img 等）。
# - text 标签：纯文本，可选 un_escape（\n 换行生效）；**不支持 style.color**（见上方实测注释）。
# - md 标签：markdown（**加粗**/`行内码`/[链接](url)，表头/高亮用）。
# - a 标签：链接。
# 对比 text 消息：post 支持分组/加粗表头/链接/彩色 emoji，表格不再被 _html_to_text
# 拍平成 ' | ' 纯文本（用户反馈"毫无格式、冗长、可读性差"的根因）。


def post_text(text: str, href: str | None = None, un_escape: bool = False) -> dict:
    """构建飞书 post 富文本的一个 text 标签（见 build_feishu_post）。

    注意：本 API 的 post text 标签不支持 style.color（实测 230001），彩色语义用
    彩色 emoji 前缀（如 🔴 买入/🟢 卖出/⚪ 持有，A股红涨绿跌与平台信号灯一致）实现，见 build_feishu_post 调用方。
    href: 非空时输出 a 链接标签（{tag:a, text, href}）。
    un_escape: True 时 text 内 \\n 换行生效（post 默认按字面渲染，\\n 不换行）。
    """
    if href:
        return {"tag": "a", "text": str(text), "href": href}
    tag = {"tag": "text", "text": str(text)}
    if un_escape:
        tag["un_escape"] = True
    return tag


def post_md(text: str) -> dict:
    """构建飞书 post 富文本的一个 md（markdown）标签：支持 **加粗**/`行内码`/[链接](url)。

    分组表头用（如 "🟢 **买入信号**（主买1 辅买1）"），渲染比 text 醒目。
    """
    return {"tag": "md", "text": str(text)}


def build_feishu_post(title: str, lines: list[list[dict]]) -> dict:
    """构建飞书 post 富文本 content（zh_cn 版，app 模式直接作 content 传 im/v1/messages）。

    结构（飞书官方规范）：
      {"zh_cn": {"title": <标题>, "content": [[{tag:...}, ...], ...]}}
    - title: 消息标题（顶部大字，建议 ≤200 字符）
    - lines: 行列表，每行 = tag 列表（post_text()/post_md() 产出），行内可多 tag 混排

    send_feishu(feishu_post=本返回值) 即以 post 富文本发送（仅 report 群生效）。
    """
    return {"zh_cn": {"title": str(title), "content": [list(line) for line in lines]}}


def _split_post_segments(post_dict: dict, max_rows: int | None = None) -> list[dict]:
    """把 build_feishu_post 产物按 max_rows 每段切分成多个 post dict（标题带 N/M 序号）。

    - 不超过 max_rows 时返回 [post_dict]（一条原样发送，内容不变）。
    - 超过时每段最多 max_rows 行，段标题追加「N/M」序号标识分段连发（第 1 段也带，
      让多段消息清楚可辨），行内容原样保留不进省略行。
    - max_rows 默认 FEISHU_POST_MAX_ROWS（80）。每一行不会被截断、不丢失任何内容。
    """
    if max_rows is None:
        max_rows = FEISHU_POST_MAX_ROWS
    zh = post_dict.get("zh_cn", {}) or {}
    title = str(zh.get("title", ""))
    content = zh.get("content", []) or []
    rows_total = len(content)
    if rows_total <= max_rows:
        return [post_dict]
    n_seg = (rows_total + max_rows - 1) // max_rows
    out: list[dict] = []
    for i in range(n_seg):
        chunk = content[i * max_rows:(i + 1) * max_rows]
        out.append({
            "zh_cn": {
                "title": f"{title} {i + 1}/{n_seg}",
                "content": [list(line) for line in chunk],
            }
        })
    return out


def send_feishu_post_segmented(subject: str, lines: list[list[dict]],
                               max_rows: int | None = None,
                               reply_to_message_id: str | None = None,
                               dry_run: bool = False, from_prefix: str | None = None
                               ) -> bool:
    """逐条连发飞书 post 富文本，超行数自动分段不省略（2026-08-16 用户定放开行数+分段）。

    - lines: build_feishu_post 的行列表（每行 = tag 列表，post_text()/post_md() 产出）。
    - 单次通知内分段连发：≤max_rows(默认 80) 一条发；超过按每段 max_rows 切分，标题带
      「N/M」序号连续发送（每段一个 post 消息），绝不省略行（和页面一致）。
    - 只发飞书 report 群这一个渠道，不走 notify.send 的邮件/Telegram 分发（适合调用方
      已另行处理邮件、仅需飞书分段连发的场景）。用 send()/send_to() 传 feishu_post= 时，
      send_feishu 内部也会自动分段（见 send_feishu），无需显式调本函数。
    - dry_run=True 只 print 不真发。返回 True 表示发出（或 dry_run 模拟成功）。
    - 分段只在单次通知内连发；「同日只发一次」的 dedup 由调用方在 send 前统一做一次
      （本函数不重复检查 dedup，首条后各段不再检查）。
    """
    post = build_feishu_post(subject, lines)
    segments = _split_post_segments(post, max_rows)
    if len(segments) == 1:
        return send_feishu(subject, "", dry_run=dry_run, from_prefix=from_prefix,
                           chat_key="report",
                           reply_to_message_id=reply_to_message_id,
                           feishu_post=post)
    n = len(segments)
    ok = True
    for i, pd in enumerate(segments, 1):
        seg_title = pd.get("zh_cn", {}).get("title", subject)
        print(f"[notify] 分段 {i}/{n} 发出：{seg_title}（{len(pd['zh_cn']['content'])} 行），"
              f"同一通知连发，dedup 只由调用方查一次", file=sys.stderr)
        if not send_feishu(subject, "", dry_run=dry_run, from_prefix=from_prefix,
                           chat_key="report",
                           reply_to_message_id=reply_to_message_id,
                           feishu_post=pd):
            ok = False
    return ok


def send_telegram(subject: str, body: str, dry_run: bool = False,
                  chat_id: str | None = None) -> bool:
    """发 Telegram 消息（POST Bot API sendMessage）。

    读 config/telegram.json（bot_token/chat_id/api_base）。失败只 print 警告不抛异常
    （不阻塞调用方/不阻塞邮件）。

    config/telegram.json 字段：
      - bot_token: BotFather 创建 bot 后给的 token（Telegram 找 @BotFather -> /newbot）
      - chat_id:   目标 chat id。私聊数字 id 或 @channelusername；获取方式：给 bot 发
                   任意消息后访问 https://api.telegram.org/bot<TOKEN>/getUpdates
                   （result.message.chat.id）
      - api_base:  可选，默认 https://api.telegram.org。国内 GFW 不可达时设为
                   CF Workers 反代 URL（复用 ss.fx8.store 域名做 Telegram API 反代，
                   详见 config/telegram.json.example 帮助文本）

    chat_id 参数（A12 订阅推送用）：指定接收方 chat_id，覆盖 config 的 chat_id。
      bot_token/api_base 仍用 config 全局配置（单一 bot 给多用户推送）。None 时用 config 默认。

    返回 True 表示发出（或 dry_run 模拟成功），False 表示未发（配置缺失/占位符/发送失败）。
    """
    cfg = load_telegram_config()
    if cfg is None:
        # 配置文件不存在=未配置，静默跳过（非失败）
        return False

    token = str(cfg.get("bot_token", "")).strip()
    default_chat = str(cfg.get("chat_id", "")).strip()
    # A12 订阅推送：chat_id 参数优先于 config 默认
    target_chat = str(chat_id).strip() if chat_id else default_chat
    api_base = str(cfg.get("api_base", "https://api.telegram.org")).strip().rstrip("/")

    if (not token or token == PLACEHOLDER_TG_TOKEN
            or not target_chat or target_chat == PLACEHOLDER_TG_CHAT):
        print(f"[notify] telegram bot_token/chat_id 占位符或缺失，跳过发送（subject={subject}）",
              file=sys.stderr)
        return False

    # Telegram 不支持 HTML table，转纯文本；subject + body 拼接
    text = f"{subject}\n\n{_html_to_text(body)}"
    if len(text) > TG_TEXT_LIMIT:
        text = text[: TG_TEXT_LIMIT - 30] + "\n…(已截断)"

    if dry_run:
        print(f"[notify][dry-run] telegram chat={target_chat} api_base={api_base}", file=sys.stderr)
        print(f"[notify][dry-run] telegram text(前200)=\n{text[:200]}", file=sys.stderr)
        return True

    url = f"{api_base}/bot{token}/sendMessage"
    payload = json.dumps(
        {"chat_id": target_chat, "text": text, "parse_mode": ""},
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(
        url, data=payload, method="POST",
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    try:
        _ops_attempted("telegram")
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp_data = json.loads(resp.read().decode("utf-8", "replace"))
        if resp_data.get("ok"):
            print(f"[notify] Telegram 已发送至 {target_chat}：{subject}", file=sys.stderr)
            return True
        print(f"[notify] Telegram API 返回非 ok：{resp_data}", file=sys.stderr)
        return False
    except _OpsClaimLost:
        raise
    except Exception as e:
        if not isinstance(e, urllib.error.HTTPError) or e.code >= 500:
            _ops_uncertain("telegram")
        # 不抛异常，不阻塞调用方/不阻塞邮件
        print(f"[notify] Telegram 发送失败（不阻塞）：{e}", file=sys.stderr)
        return False


# ── 飞书渠道（自建应用 tenant_access_token + im/v1/messages API）────────────────
# 配置 config/feishu.json（gitignore，feishu.json.example 模板）。app_id/app_secret 默认从
# .env 读（FEISHU_APP_ID/FEISHU_APP_SECRET，存 /Users/linhuichen/code/trade-data/.env），
# 也可在 config/feishu.json 显式覆盖。四群映射：alert=运维群(SEVERE告警+计划任务异常) /
# agent_done=开发群(agent完成+用户提需求) / report=报告群(收盘分析+盘中信号+小时级节点) /
# follow=跟单群(次日买入计划 nextday_plan，--feishu-group follow 显式指定，不参与自动路由)。
# 邮件兜底保留：飞书失败不阻塞邮件（best-effort），SEVERE 告警邮件始终发（防飞书故障无通知）。


def load_feishu_config() -> dict | None:
    """读 config/feishu.json。不存在/解析失败返回 None（=未配置，静默跳过）。

    2026-08-17 三件套②：缺失/解析失败在 stderr 补恢复指引（cp example -> 重启 listener），
    便于运维/告警排查时一键恢复。send_feishu 会在「缺失但 .env 有凭证」时发邮件告警（见
    _alert_feishu_config_missing）。"""
    if not FEISHU_CONFIG.exists():
        print("[notify] config/feishu.json 不存在（飞书未配置或配置丢失）。恢复："
              "cp config/feishu.json.example config/feishu.json 后重启 com.trade.feishu-listener",
              file=sys.stderr)
        return None
    try:
        return json.loads(FEISHU_CONFIG.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        print(f"[notify] config/feishu.json 解析失败：{e}。恢复：检查 JSON 格式后重启 "
              f"com.trade.feishu-listener（cp config/feishu.json.example config/feishu.json 重置）",
              file=sys.stderr)
        return None


def _load_feishu_credentials() -> tuple[str, str]:
    """返回 (app_id, app_secret)。优先 config/feishu.json 显式字段（非占位符），
    否则读 .env 的 FEISHU_APP_ID/FEISHU_APP_SECRET（trade-data/.env 优先，trade/.env 兜底）。
    不 echo 凭证值。"""
    app_id, app_secret = "", ""
    cfg = load_feishu_config()
    if cfg:
        app_id = str(cfg.get("app_id", "") or "").strip()
        app_secret = str(cfg.get("app_secret", "") or "").strip()
        if (app_id and app_secret
                and PLACEHOLDER_FEISHU_ID not in app_id
                and PLACEHOLDER_FEISHU_SECRET not in app_secret):
            return app_id, app_secret
    # .env 候选路径（FEISHU 凭证在 trade-data/.env；trade/.env 兜底）
    candidates = [
        Path("/Users/linhuichen/code/trade-data/.env"),
        REPO.parent / "trade-data" / ".env",
        REPO / ".env",
    ]
    found_id, found_secret = "", ""
    for env_path in candidates:
        if not env_path.exists():
            continue
        try:
            lines = env_path.read_text(encoding="utf-8").splitlines()
        except Exception:  # noqa: BLE001
            continue
        for line in lines:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            if k == "FEISHU_APP_ID":
                found_id = v.strip()
            elif k == "FEISHU_APP_SECRET":
                found_secret = v.strip()
        if found_id and found_secret:
            break
    return found_id, found_secret


def _feishu_http_post_json(url: str, payload: bytes, headers: dict,
                           timeout: int = 20) -> dict:
    """POST JSON 到飞书 API。本地环境 MITM 代理自签证书致默认校验失败，
    遇到 CERTIFICATE_VERIFY_FAILED 退化为不校验重试一次（仅飞书 API 调用）。"""
    req = urllib.request.Request(url, data=payload, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.URLError as e:
        reason = getattr(e, "reason", None)
        if not isinstance(reason, ssl.SSLCertVerificationError):
            raise
        print("[notify] feishu SSL 校验失败，退化为不校验重试一次（本地 MITM 代理）",
              file=sys.stderr)
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            raw = resp.read().decode("utf-8", "replace")
    return json.loads(raw)


def _get_tenant_access_token() -> str | None:
    """获取飞书 tenant_access_token（带缓存，2h 有效，过期前 120s 刷新复用）。

    失败返回 None（调用方跳过飞书，不阻塞）。"""
    now = time.time()
    if _FEISHU_TOKEN_CACHE["token"] and _FEISHU_TOKEN_CACHE["expire_at"] > now:
        return _FEISHU_TOKEN_CACHE["token"]
    app_id, app_secret = _load_feishu_credentials()
    if (not app_id or not app_secret
            or PLACEHOLDER_FEISHU_ID in app_id
            or PLACEHOLDER_FEISHU_SECRET in app_secret):
        print("[notify] feishu app_id/app_secret 缺失或占位符，跳过发送"
              "（.env 无 FEISHU_APP_ID/FEISHU_APP_SECRET）", file=sys.stderr)
        return None
    url = f"{FEISHU_API_BASE}/open-apis/auth/v3/tenant_access_token/internal"
    payload = json.dumps({"app_id": app_id, "app_secret": app_secret},
                         ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json; charset=utf-8"}
    try:
        data = _feishu_http_post_json(url, payload, headers)
    except Exception as e:  # noqa: BLE001
        print(f"[notify] Feishu 获取 token 失败（跳过发送，不阻塞）：{e}", file=sys.stderr)
        return None
    if data.get("code") != 0:
        print(f"[notify] Feishu token API 返回非 0：code={data.get('code')} "
              f"msg={data.get('msg')}（跳过发送）", file=sys.stderr)
        return None
    token = str(data.get("tenant_access_token", "") or "")
    if not token:
        print("[notify] Feishu token 响应为空，跳过发送", file=sys.stderr)
        return None
    expire = int(data.get("expire", 7200) or 7200)
    _FEISHU_TOKEN_CACHE["token"] = token
    _FEISHU_TOKEN_CACHE["expire_at"] = now + max(60, expire - 120)
    return token


def _send_feishu_api(chat_id: str, subject: str, text: str,
                     reply_to_message_id: str | None = None,
                     msg_type: str = "text",
                     content: dict | None = None) -> bool:
    """飞书应用模式发送：POST im/v1/messages?receive_id_type=chat_id。

    默认 msg_type=text（content=None 时用 text 构建 {"text": text}，向后兼容）；
    msg_type="post" 时 content 传 build_feishu_post 的 {"zh_cn": ...}（富文本，直接作
    content，实测加 {"post": ...} 外层会报 230001 invalid message content）。
    content 是消息内容 dict，序列化成 JSON 字符串放 body["content"]（im/v1/messages 规范）。

    reply_to_message_id 非空时 body 加 "reply_to_message_id"（飞书引用回复，回复挂靠在
    指定原消息下方，任务状态可挂靠追踪；参数名与 feishu_ws_listener.send_receipt 同款）。

    P1-1（2026-08-11 稳定性修复）：有限重试（3 次指数退避 1s/3s/7s）——网络瞬时错误
    （URLError/HTTP 5xx）与飞书服务端瞬时错误码（99999/9999/10001/10002）重试；
    确定性错误（4xx / token 无效 / 内容非法等）不重试直接返回失败。
    对外签名保持不变（hooks 抄送 agent 可能复用）。
    """
    token = _get_tenant_access_token()
    if not token:
        return False
    url = f"{FEISHU_API_BASE}/open-apis/im/v1/messages?receive_id_type=chat_id"
    if content is None:
        content = {"text": text}
    content_json = json.dumps(content, ensure_ascii=False)
    body = {"receive_id": chat_id, "msg_type": msg_type, "content": content_json}
    if reply_to_message_id:
        body["reply_to_message_id"] = reply_to_message_id
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json; charset=utf-8",
               "Authorization": f"Bearer {token}"}
    last_err = ""
    for attempt in range(_FEISHU_SEND_ATTEMPTS):
        try:
            _ops_attempted("feishu")
            data = _feishu_http_post_json(url, payload, headers)
        except _OpsClaimLost:
            raise
        except urllib.error.HTTPError as e:
            if e.code >= 500 and getattr(_OPS_LOCAL, "unknown", None) is not None:
                _ops_uncertain("feishu")
                return False
            if e.code >= 500 and attempt < _FEISHU_SEND_ATTEMPTS - 1:
                last_err = f"HTTP {e.code}"
                wait = float(2 ** attempt + attempt)
                print(f"[notify] Feishu 发送 HTTP {e.code}（第{attempt + 1}/{_FEISHU_SEND_ATTEMPTS}次，"
                      f"{wait}s 后重试）：{subject}", file=sys.stderr)
                time.sleep(wait)
                continue
            print(f"[notify] Feishu 发送失败（HTTP {e.code}，不重试）：{subject}", file=sys.stderr)
            return False
        except Exception as e:
            if getattr(_OPS_LOCAL, "unknown", None) is not None:
                _ops_uncertain("feishu")
                return False
            last_err = str(e)
            if attempt < _FEISHU_SEND_ATTEMPTS - 1:
                wait = float(2 ** attempt + attempt)
                print(f"[notify] Feishu 发送失败（第{attempt + 1}/{_FEISHU_SEND_ATTEMPTS}次，"
                      f"{wait}s 后重试）：{e}", file=sys.stderr)
                time.sleep(wait)
                continue
            print(f"[notify] Feishu 发送失败重试耗尽（不阻塞）：{e}", file=sys.stderr)
            return False
        code = data.get("code")
        if code == 0:
            print(f"[notify] Feishu 已发送至 {chat_id}：{subject}", file=sys.stderr)
            return True
        if code in _FEISHU_RETRYABLE_CODES and attempt < _FEISHU_SEND_ATTEMPTS - 1:
            last_err = f"code={code} msg={data.get('msg')}"
            wait = float(2 ** attempt + attempt)
            print(f"[notify] Feishu 瞬时错误码 {code}（第{attempt + 1}/{_FEISHU_SEND_ATTEMPTS}次，"
                  f"{wait}s 后重试）：{subject}", file=sys.stderr)
            time.sleep(wait)
            continue
        print(f"[notify] Feishu API 返回非 0：code={code} msg={data.get('msg')}"
              f"（subject={subject}，不重试）", file=sys.stderr)
        return False
    print(f"[notify] Feishu 发送失败（重试耗尽）：{last_err}（subject={subject}）", file=sys.stderr)
    return False


def _send_feishu_webhook(url: str, subject: str, text: str,
                         msg_type: str = "text",
                         content: dict | None = None) -> bool:
    """飞书 webhook 模式发送（阶段1自定义机器人备用）：POST 群机器人 webhook。

    默认 msg_type=text（content=None 时用 text 构建 {"text": text}）。
    msg_type="post" 时 content 传 build_feishu_post 的 {"zh_cn": ...}，webhook 规范要求
    外层包 {"post": ...}（与 app 模式 im/v1/messages 的 content=直接 zh_cn 不同，
    见 send_feishu 注释）；webhook 的 content 是对象非 JSON 字符串。
    """
    if content is None:
        content = {"text": text}
    if msg_type == "post":
        content = {"post": content}
    payload = json.dumps({"msg_type": msg_type, "content": content},
                         ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json; charset=utf-8"}
    try:
        _ops_attempted("feishu")
        data = _feishu_http_post_json(url, payload, headers)
    except _OpsClaimLost:
        raise
    except Exception as e:
        if not isinstance(e, urllib.error.HTTPError) or e.code >= 500:
            _ops_uncertain("feishu")
        print(f"[notify] Feishu webhook 发送失败（不阻塞）：{e}", file=sys.stderr)
        return False
    if data.get("code") == 0 or data.get("StatusCode") == 0:
        print(f"[notify] Feishu webhook 已发送至 {url[:60]}…：{subject}", file=sys.stderr)
        return True
    print(f"[notify] Feishu webhook API 返回非 0：{data}（subject={subject}）",
          file=sys.stderr)
    return False


_EMAIL_GATE_DISABLE_WARNED = False


def _email_group_gate_disabled() -> bool:
    """邮件按群分流门控的逃生门（2026-10-27 批次1 审查加固 H3）。

    `EMAIL_GROUP_GATE_DISABLE=1` / `=true`（大小写不敏感）⇒ 门控失效，恢复
    「所有群都发邮件」的旧行为；其余值（含 `0`/未设置）⇒ 门控照常生效。
    读法照抄 `ALERT_BUDGET_DISABLE` 的零代码回滚思路（云上改环境变量即可回滚，
    不用等发版），只是额外接受 `true` 写法，防运维习惯写成 true 却静默不生效。

    首次读到禁用时打一行 WARNING（进程内只一次）：门控失效是「临时排障态」，
    必须留痕，且不能每条消息刷一行把日志淹掉。
    """
    global _EMAIL_GATE_DISABLE_WARNED
    raw = (os.environ.get("EMAIL_GROUP_GATE_DISABLE") or "").strip().lower()
    if raw not in ("1", "true"):
        return False
    if not _EMAIL_GATE_DISABLE_WARNED:
        _EMAIL_GATE_DISABLE_WARNED = True
        print("[notify][WARNING] EMAIL_GROUP_GATE_DISABLE=%s → 邮件按群分流门控已禁用,"
              " 恢复全群发邮件(临时排障态, 记得排障后删掉该环境变量)"
              % (raw,), file=sys.stderr)
    return True


def _resolve_feishu_chat_key(subject: str, from_prefix: str | None,
                             severe: bool) -> str:
    """按通知类别路由飞书群：severe/[告警]/[恢复]/[监控] -> alert 群；[完成] -> agent_done 群；
    其余（收盘分析/盘中信号/小时级节点/买卖点信号等）-> report 群。

    [恢复] 与 [告警] 成对（异常发生/恢复闭环），同走 alert 告警群，让运维看到完整闭环。
    ⚠️ #321(2026-10-28): `[告警·摘要]` 虽命中本函数的 告警 词根，但 flush_digest **显式**
    传 feishu_group="report" ⇒ 不受本兜底影响（摘要移业务群是用户拍板，见该处注释）。
    2026-08-11 修复：改为方括号内词根匹配（正则 [Xxx告警]/[Xxx恢复]/[Xxx监控] 均命中），
    覆盖 monitor_72h.sh 的 [72h恢复]/[72h监控]——原精确串 [告警]/[恢复] 匹配失败，
    致 [72h恢复] 恢复通知误落 report 报告群（用户反馈"监控消息应发运维群"）。"""
    if severe:
        return "alert"
    hay = f"{from_prefix or ''} {subject}"
    # 方括号内词根匹配：覆盖 [告警]/[恢复]/[监控] 及复合词 [72h恢复]/[72h监控] 等
    # （只匹配方括号内，subject 正文含"监控"等词不误伤）
    if re.search(r"\[[^\]]*(告警|恢复|监控)[^\]]*\]", hay):
        return "alert"
    if "[完成]" in hay:
        return "agent_done"
    return "report"


def _alert_feishu_config_missing(dry_run: bool = False) -> None:
    if dry_run:
        return
    refs = _ops_feishu_config_event(missing=True)
    if refs is None:
        return
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    subject = "[告警] 飞书配置缺失 feishu.json 已丢失"
    body = f"""<div style="font-family: monospace; white-space: pre-wrap;">
<b>[告警] 飞书配置缺失</b>
时间：{now}

现象：config/feishu.json 不存在，但 .env 已有 FEISHU_APP_ID/FEISHU_APP_SECRET
      （说明配置本该存在，异常丢失）。飞书通知已静默停摆。

根因：config/feishu.json 被删除/丢失（gitignore 不随 git 恢复）。

恢复指引：
1. 复制模板恢复：cp config/feishu.json.example config/feishu.json
   （example 已含真实四群 chat_id，凭证走 .env 不填）
2. 确认 chat_ids 四项非空（alert/agent_done/report/follow）
3. 重启 listener：launchctl kickstart -k gui/$(id -u)/com.trade.feishu-listener
4. 校验：python scripts/notify.py --dry-run 测试发送

---
本告警由 notify.py send_feishu 配置缺失触发，同一配置缺失事件不重复首报。
</div>"""
    _ops_transmit(subject, body, refs, from_prefix="[告警]", only_channels={"email"})


def _host_tag_subject(subject: str) -> str:
    """告警来源机器标注（#12）：TRADE_HOST_TAG=mac/cloud 时给 subject 加 [mac]/[cloud] 来源标签。

    云迁移后用户收到告警邮件/飞书看不出是哪台机器（本机 mac vs 云服务器）发出的，
    统一在 subject 处理入口加来源标签。TRADE_HOST_TAG 缺失/其他值 -> 无前缀（向后兼容，
    不破坏现有告警格式）。挂在 _send_email（邮件）与 send_feishu（飞书）各自入口，
    保证所有调用方（send/send_to/send_feishu_post_segmented/brief_push/codex_notify_bridge
    直调 send_feishu 等）都生效，不漏链路。

    2026-09-21 修复：【来源标签插到 subject 开头的方括号标识之后，不顶掉标识首位】。
    用户邮件客户端按「主题以标识开头」分拣邮件文件夹，原实现把 [cloud]/[mac] 加在最前，
    使 [72h监控]/[72h恢复]/[告警·聚合]/[买卖点信号] 等开头标识被顶到第二位、分拣规则失效
    （用户反馈「【恢复】【告警】会丢失」）。修复后：
      - "[72h监控] 到期停止" -> "[72h监控] [cloud] 到期停止"（标识仍首位）
      - "[买卖点信号] xxx"   -> "[买卖点信号] [cloud] xxx"
      - "普通标题"（无方括号开头）-> "[cloud] 普通标题"（保持原行为）
    """
    tag = os.environ.get("TRADE_HOST_TAG", "").strip().lower()
    if tag in ("mac", "cloud"):
        m = re.match(r"^(\[[^\]]+\])\s*(.*)$", subject)
        if m:
            return f"{m.group(1)} [{tag}] {m.group(2)}"
        return f"[{tag}] {subject}"
    return subject


def send_feishu(subject: str, body: str, chat_key: str | None = None,
                dry_run: bool = False, severe: bool = False,
                from_prefix: str | None = None,
                reply_to_message_id: str | None = None,
                feishu_post: dict | None = None) -> bool:
    """发飞书群消息（自建应用 im/v1/messages 或 webhook 模式）。

    chat_key 显式指定（alert/agent_done/report/follow）；None 时按 _resolve_feishu_chat_key
    自动映射。配置缺失/enabled=false/占位符 -> 静默跳过（同 Telegram 未配置口径）。
    发送失败只 print 警告不抛异常（不阻塞调用方/不阻塞邮件）。
    返回 True 表示发出（或 dry_run 模拟成功），False 表示未发/失败。

    feishu_post（分群差异化）：仅 report 群生效——非空时用 post 富文本发送
      （build_feishu_post 产出，买卖点/汪汪队信号消息用，买红/卖绿/持有灰分组+彩色标题，A股红涨绿跌约定）。
      alert/agent_done/follow 群忽略 feishu_post 保持简短 text（可读性已够，不破坏现有格式）。

    reply_to_message_id（引用回复）：非空时应用模式 body 加 reply_to_message_id，
    把消息作为对指定消息 ID 的引用回复发送（挂靠原消息下追踪）。webhook 模式不支持
    引用回复（im/v1/messages 专属能力），忽略此参数。email/telegram 忽略此参数。
    """
    subject = _host_tag_subject(subject)  # #12 告警来源机器标注(邮件+飞书双链路统一入口)
    cfg = load_feishu_config()
    if cfg is None:
        # 三件套①：配置缺失但 .env 有 FEISHU 凭证 = 配置本该存在却异常丢失 -> 发邮件告警。
        # 全新环境未配置（.env 无凭证）则静默跳过，避免误报。
        _app_id, _app_secret = _load_feishu_credentials()
        if _app_id and _app_secret:
            _alert_feishu_config_missing(dry_run=dry_run)
        else:
            print("[notify] config/feishu.json 缺失且 .env 无 FEISHU 凭证（全新环境未配置），静默跳过",
                  file=sys.stderr)
        return False
    if not cfg.get("enabled", True):
        return False
    if chat_key is None:
        chat_key = _resolve_feishu_chat_key(subject, from_prefix, severe)
    chat_ids = cfg.get("chat_ids") or {}
    chat_id = str(chat_ids.get(chat_key, "") or "").strip()
    if not chat_id:
        print(f"[notify] feishu 群 {chat_key} 未配置 chat_id，跳过发送", file=sys.stderr)
        return False
    # 消息内容：report 群 + feishu_post 非空 -> post 富文本；否则 text（_html_to_text 拍平）。
    # 注意：im/v1/messages（app 模式）的 post content = {"zh_cn": {...}} 直接传（无 post 外层包，
    # 实测加 {"post": ...} 外层会报 230001 invalid message content）；webhook 模式才需 post 外层包
    # （_send_feishu_webhook 内部处理）。build_feishu_post 已返回 {"zh_cn": ...}。
    msg_type, content = "text", None
    post_segments: list[dict] | None = None  # 分段 post（仅 report 群 + 超行数时非 None）
    if feishu_post and (chat_key == "report" or getattr(_OPS_LOCAL, "attempt", None) is not None):
        # 超 FEISHU_POST_MAX_ROWS 行时按每段切分、多段连发（标题带 N/M 序号），绝不省略行
        # （2026-08-16 用户定：放开行数+超长分段连发，和页面一致，不丢细讲/风险/辩论/角色）。
        decoded = feishu_post.get("zh_cn", {})
        rows = decoded.get("content", [])
        if len(rows) > FEISHU_POST_MAX_ROWS:
            post_segments = _split_post_segments(feishu_post, FEISHU_POST_MAX_ROWS)
            log_text = (f"{subject}\n\n[post 富文本 {len(rows)} 行超上限，"
                        f"分段 {len(post_segments)} 条连发]")
        else:
            msg_type, content = "post", feishu_post
            log_text = f"{subject}\n\n[post 富文本 {len(rows)} 行]"
    else:
        log_text = f"{subject}\n\n{_html_to_text(body)}"
        if len(log_text) > FEISHU_TEXT_LIMIT:
            # 保留头部（信息量优先：subject+正文开头），截尾部
            log_text = log_text[: FEISHU_TEXT_LIMIT - 30] + "\n…(已截断)"
    if dry_run:
        print(f"[notify][dry-run] feishu group={chat_key} chat_id={chat_id}", file=sys.stderr)
        if reply_to_message_id:
            print(f"[notify][dry-run] feishu reply_to_message_id={reply_to_message_id}",
                  file=sys.stderr)
        print(f"[notify][dry-run] feishu msg_type={msg_type} text(前200)=\n{log_text[:200]}",
              file=sys.stderr)
        return True
    mode = str(cfg.get("mode", "app") or "app").lower()
    if mode == "webhook":
        url = str((cfg.get("webhook_urls") or {}).get(chat_key, "") or "").strip()
        if not url:
            print(f"[notify] feishu webhook 模式但群 {chat_key} 未配置 webhook_urls，跳过",
                  file=sys.stderr)
            return False
        # webhook 模式不支持引用回复（im/v1/messages 专属能力），忽略 reply_to_message_id
        # 分段：每段一个 webhook 消息连发
        if post_segments is not None:
            ok = True
            for i, pd in enumerate(post_segments, 1):
                if not _send_feishu_webhook(url, subject,
                                            f"[post 第{i}/{len(post_segments)}段]",
                                            msg_type="post", content=pd):
                    ok = False
            return ok
        return _send_feishu_webhook(url, subject, log_text,
                                    msg_type=msg_type, content=content)
    # 分段：每段一次 im/v1/messages 调用连发（首条带原 subject，后续 post 标题已含 N/M）
    if post_segments is not None:
        ok = True
        for i, pd in enumerate(post_segments, 1):
            if not _send_feishu_api(chat_id, subject, f"[post 第{i}/{len(post_segments)}段]",
                                    reply_to_message_id=reply_to_message_id,
                                    msg_type="post", content=pd):
                ok = False
        return ok
    return _send_feishu_api(chat_id, subject, log_text,
                            reply_to_message_id=reply_to_message_id,
                            msg_type=msg_type, content=content)


def _send_email(subject: str, body: str, dry_run: bool = False,
                to: str | None = None, from_prefix: str | None = None) -> bool:
    """发邮件（内部，由 send()/send_to() 调用）。dry_run=True 只 print 不真发。

    发送失败只 print 警告不抛异常。返回 True 表示发出（或 dry_run 模拟成功），
    False 表示未发（配置缺失/占位符/发送失败）。

    to 参数（A12 订阅推送用）：指定收件人邮箱，覆盖 config 的 to。
      SMTP user/password 仍用 config 全局配置（单一发件邮箱给多收件人推送）。None 时用 config 默认。

    from_prefix 参数（2026-07-20 改造）：发件人名前缀。
      - None/空：用默认 "信号实验室监控"
      - 非空（如 "[告警]"）：用 "<prefix> 信号实验室"（前缀后加空格）
    """
    subject = _host_tag_subject(subject)  # #12 告警来源机器标注(邮件+飞书双链路统一入口)
    if dry_run:
        print(f"[notify][dry-run] email subject={subject} to={to or '(config默认)'}", file=sys.stderr)
        print(f"[notify][dry-run] email body=\n{body}", file=sys.stderr)
        return True

    cfg = load_email_config()
    if cfg is None:
        return False

    smtp = cfg.get("smtp", "smtp.163.com")
    port = int(cfg.get("port", 465))
    user = cfg.get("user", "")
    password = cfg.get("password", "")
    # 发件人地址：优先用 from 字段（如 Resend 已验证域 hi@fx8.store），
    # 缺省回退到 user（163 场景 user=发件邮箱）。认证仍用 user/password（Resend=resend/API key）。
    from_addr = cfg.get("from") or user
    default_to = cfg.get("to", user)
    # A12 订阅推送：to 参数优先于 config 默认
    to_addr = to if to else default_to

    if not user or not password or password == PLACEHOLDER_PASSWORD:
        print(f"[notify] SMTP password 占位符或缺失，跳过发送（subject={subject}）", file=sys.stderr)
        return False

    # 发件人名：from_prefix 非空 -> "<prefix> 信号实验室"；None/空 -> "信号实验室监控"（默认）
    if from_prefix:
        from_name = f"{from_prefix} 信号实验室"
    else:
        from_name = "信号实验室监控"

    msg = MIMEText(body, "html", "utf-8")
    msg["Subject"] = subject
    msg["From"] = formataddr((from_name, from_addr))
    msg["To"] = to_addr
    msg["Date"] = formatdate(localtime=True)

    data_started = False
    try:
        # 本地 python 默认 SSL 证书链缺失会 CERTIFICATE_VERIFY_FAILED，用 certifi 证书
        # (launchd 裸环境无 certifi 时 _ssl_cafile 回退系统 CA 路径, 不再 ImportError)
        ctx = ssl.create_default_context(cafile=_ssl_cafile())
        _ops_attempted("email")
        with smtplib.SMTP_SSL(smtp, port, timeout=30, context=ctx) as srv:
            srv.login(user, password)
            _ops_attempted("email")
            data_started = True
            srv.sendmail(from_addr, [to_addr], msg.as_string())
        print(f"[notify] 邮件已发送至 {to_addr}：{subject}", file=sys.stderr)
        return True
    except _OpsClaimLost:
        raise
    except Exception as e:
        if data_started and not isinstance(e, (smtplib.SMTPResponseException, smtplib.SMTPRecipientsRefused)):
            _ops_uncertain("email")
        # 不抛异常，不阻塞调用方
        print(f"[notify] 邮件发送失败（不阻塞）：{e}", file=sys.stderr)
        return False


# ---------------------------------------------------------------------------
# W1 L1 度量层（2026-10-10）：底层渠道「直调」记账包装（纯包装，不改原函数体/行为）
# send()/send_to() 分发期间 _ledger_depth()>0 ⇒ 包装层跳过（该消息已由 send/send_to
# 记「消息级」一条，防双记）；外部**直接**调用 send_feishu/_send_email（旁路出口：
# brief_push / codex_notify_bridge / agent_inbox_watcher / feishu_ws_listener /
# send_feishu_post_segmented / _alert_feishu_config_missing）时 depth==0 ⇒ 记「单渠道」
# 一条，保证台账覆盖**全部真实外发**。返回原函数返回值（语义零变化）。
# 注：包装体调用**模块级全局** `_send_feishu_core` / `_send_email_core`（非闭包捕获），
# 使测试可 patch 这两个 core 名（§18 L49 真实样本自测需要）。
_send_feishu_core = send_feishu
_send_email_core = _send_email


@functools.wraps(_send_feishu_core)
def _ledger_feishu_dispatch(subject: str, body: str, chat_key: str | None = None,
                            dry_run: bool = False, severe: bool = False,
                            from_prefix: str | None = None,
                            reply_to_message_id: str | None = None,
                            feishu_post: dict | None = None) -> bool:
    ok = _send_feishu_core(subject, body, chat_key=chat_key, dry_run=dry_run,
                           severe=severe, from_prefix=from_prefix,
                           reply_to_message_id=reply_to_message_id, feishu_post=feishu_post)
    if ok and not dry_run:
        _ops_feishu_config_event(missing=False)
    if ok and not dry_run and _ledger_depth() == 0:
        _record_ledger(subject, {"email": False, "telegram": False, "feishu": True},
                       group=chat_key)
    return ok


@functools.wraps(_send_email_core)
def _ledger_email_dispatch(subject: str, body: str, dry_run: bool = False,
                           to: str | None = None, from_prefix: str | None = None) -> bool:
    ok = _send_email_core(subject, body, dry_run=dry_run, to=to, from_prefix=from_prefix)
    if ok and not dry_run and _ledger_depth() == 0:
        _record_ledger(subject, {"email": True, "telegram": False, "feishu": False})
    return ok


_send_telegram_core = send_telegram


@functools.wraps(_send_telegram_core)
def _ledger_telegram_dispatch(subject: str, body: str, dry_run: bool = False,
                              chat_id: str | None = None) -> bool:
    ok = _send_telegram_core(subject, body, dry_run=dry_run, chat_id=chat_id)
    if ok and not dry_run and _ledger_depth() == 0:
        _record_ledger(subject, {"email": False, "telegram": True, "feishu": False})
    return ok


send_feishu = _ledger_feishu_dispatch
_send_email = _ledger_email_dispatch
send_telegram = _ledger_telegram_dispatch


def send(subject: str, body: str, severe: bool = False, dry_run: bool = False,
         from_prefix: str | None = None, feishu_group: str | None = None,
         feishu_only: bool = False,
         reply_to_message_id: str | None = None,
         feishu_post: dict | None = None,
         source: str | None = None,
         ledger_tier: str | None = None, ledger_key: str | None = None,
         ledger_group: str | None = None, merged_count: int = 0,
         budget_exempt: bool = False, dedup_window: int | None = None,
         digest_only: bool = False, ops_event_refs=None,
         ledger_part: str | None = None) -> dict:
    """多渠道分发通知（邮件 + Telegram + 飞书）。各渠道独立失败不互相阻塞。

    先邮件后 Telegram 再飞书，任一渠道失败不影响其他。返回聚合结果：
      {"email": bool, "telegram": bool, "feishu": bool}，True 表示该渠道发出
      （或 dry_run 模拟成功），False 表示未发（配置缺失/占位符/发送失败）。

    severe=True 时写 data/alerts/latest.md（--alert-issue 配合）。
      2026-07-20 改造：subject 前缀由调用方控制（统一 [告警]/[完成]/[恢复] 模板），
      SEVERE_PREFIX 已置空串，--severe 不再修改 subject。
      L46④(2026-08-27 数据源韧性批)：severe 发送完成后统一镜像登记到 latest.md
      尾部流水区（_mirror_severe，追加式防旁路出口——17:56 baostock 封禁熔断这类
      管道内直发的 severe 此前在 latest.md 完全沉默）；dry_run 冒烟不落盘（P2④ 同口径）。
    source：镜像登记的来源通道标注（None=NOTIFY_SOURCE env > 调用脚本名 > unknown）。
    dry_run=True 所有渠道都只 print 不真发。
    from_prefix：邮件发件人名前缀（None=默认 "信号实验室监控"，非空如 "[告警]" -> "[告警] 信号实验室"）。
    feishu_group：飞书群 key 显式覆盖自动路由（alert/agent_done/report/follow）；None=按
      severe/[告警]/[完成]/[恢复] 自动映射（见 _resolve_feishu_chat_key）。
    feishu_only：True 时只发飞书（跳过邮件/Telegram），调试用。
    reply_to_message_id（引用回复）：仅飞书应用模式生效，透传给 send_feishu -> _send_feishu_api，
      body 加 reply_to_message_id 回复挂靠原消息；email/telegram 忽略此参数。
    feishu_post（2026-08-11 飞书格式模板）：post 富文本数据（build_feishu_post 产出）。
      仅 report 群生效（买卖点/汪汪队信号消息用），alert/agent_done/follow 群忽略保持 text。
    邮件兜底保留：飞书失败不阻塞、邮件照发（SEVERE 告警邮件始终发，防飞书故障无通知）。
    digest_only（告警降噪批次3-B，2026-10-28）：True ⇒ 本消息**默认只并入当日摘要**
      （23:25 一条出线），不即时外发。仅对「非 severe + 告警群 + 非停摆通道」生效；
      摘要链路不可用（ALERT_DIGEST_DISABLE=1 / ALERT_BUDGET_DISABLE=1 / buffer 追加失败）
      ⇒ **fail-open 退回即时直发**（宁多发不吞）。恢复类前缀自动开启本开关（见下方
      「恢复留痕并入摘要」段），调用方无需改；返回体在吸收成功时为
      {"email": False, "telegram": False, "feishu": False, "digested": True}。
    """
    # B3 恢复即静默清零（2026-08-26）：恢复类消息（[恢复]/[72h恢复] 等）到达时清除
    # warning 同源指纹的去重状态，下次同源告警从第 1 次重新计（防「已恢复→复发却被旧
    # 窗口压制」。best-effort：清零失败不影响本次发送；非恢复前缀的消息零开销直接跳过）。
    # 挂在 send() 入口=CLI 直调/send_tiered/notify_agent_done 全路径统一生效。
    # P2④（codex007）：dry_run 冒烟/测试全路径只读——不触碰真实 dedup state 文件；
    # 同时把 body 传下去，聚合恢复消息靠正文明细行逐源清零（泛化 subject 匹配不全）。
    if ops_event_refs is not None:
        return _ops_route(subject, body, ops_event_refs, dry_run=dry_run, digest=digest_only, from_prefix=from_prefix, feishu_only=feishu_only)
    _is_recovery = bool(_RECOVERY_PREFIX_RE.match(str(subject)))
    # 批次3-D(2026-10-28, #321): 恢复类「摘要链路不可用」fail-open 落 report 群时,
    # 主题不是 [告警] 也不在 _EMAIL_KEEP_PREFIXES 里 ⇒ 会被邮件按群分流机制掐掉。
    # 恢复闭环是必须可达的信号(§23.10 邮件/飞书内容一致), 故用本开关显式保留邮件。
    _keep_email = False
    if not dry_run and _is_recovery:
        try:
            clear_warning_dedup_for_recovery(subject, body)
        except Exception as e:  # noqa: BLE001
            print(f"[notify][dedup] 恢复清零异常（不影响发送）：{e}", file=sys.stderr)
    # #264 件E(2026-10-15): 恢复类闭合信号**照发**, 同时在当日摘要里留一条痕迹
    # (修 RCA §4.1 E「恢复类消息无痕迹」⇒ 摘要单列【闭环信号(恢复)】段)。
    # R2 修(2026-10-16, 审查 R2): 留痕**移出本处、改在真发出之后写**(见下方 sends 之后)——
    #   原实现发送前预写 ⇒ 全渠道失败时摘要仍自称「已即时直发」= 不实。
    #   与设计口径「恢复消息照发后留存」+ P1-1「发送成功才占窗」一致 ⇒ 措辞恒真。
    # ── L2 日预算 gate(#245 批2, 2026-10-10; B1+B2 订正 2026-10-13)────────────
    # 类别内当日「同签名」的第 2+ 条 SEVERE 不再即时外发, 改并入当日摘要 buffer(23:25 摘要
    # 统一出); 首条/新签名/未映射/critical+升级档/恢复/手动预算外 行为=直发。
    # B1(2026-10-13): 计数只数 severe 直发行(台账 tier=="critical", 见 _budget_today_count)
    #   —— notice(转发/买卖点/恢复)/warning 行不再吃 severe 额度(10-12 22:35 公募 severe
    #   被同日 notice 行挤掉即此病灶)。
    # B2(2026-10-13): **新签名必达** —— 仅「同签名(_ledger_key_of)当日已直发」的重复才并入;
    #   新故障签名(首现)永远直发(复用 #240②「added→立即报」方法论)。
    # 反例保证: 台账缺失/坏行 → 计数 0/签名空 → 直发; digest append 失败 → fail-open 直发;
    # ALERT_BUDGET_DISABLE=1 → gate 全停; budget_exempt=True(critical 升级档) → 直发。
    # ── 停摆级独立通道(A, #282, 2026-10-22)────────────────────────────────────
    # 铁律: 停摆级必须 2h 内独立直发, **在日预算/域聚合 gate 之前短路**, 不进摘要、不占额度;
    # 只保留同键 2h 去重(通知级, 防 15min 一轮重复轰炸)。判定键在
    # scripts/alert_denoise_rules.py:STALL_KEYS(报告 §7.3 点名的 5 类: deploy 连续失败 /
    # staticdata 备份失败停摆 / R2 上传失败超时 / D1 同步连续失败 / unit 连续失败)。
    # 依据: 10-20 15 条 deploy/R2 停摆告警被域静默窗埋进 23:30 摘要(报告 §4.1/§5 盲区 5/14)。
    _grp = feishu_group or _resolve_feishu_chat_key(subject, from_prefix, severe)
    _stall_key = (adr.stall_canonical_key(ledger_key, subject)
                  if severe and not dry_run and _grp == "alert" else None)
    _stall = bool(_stall_key)
    if _stall:
        # 窗径见 adr.stall_dedup_window(): 调用方传 0(脚本自管闸门)保留 0;
        # 非零取 max(调用方, 2h) —— 不吞「新增立即报」, 也不缩短 deploy 现网 6h 窗。
        _stall_win = adr.stall_dedup_window(dedup_window)
        if check_dedup(_stall_key, _stall_win):
            print(f"[notify][stall] 停摆通道 {_stall_win}s 窗口内已发, suppress key={_stall_key}",
                  file=sys.stderr)
            adr.record_suppression(
                mechanism="stall_dedup", key=_stall_key,
                reason=f"同键停摆通道去重窗 {_stall_win}s 内",
                source=source, event_id=_ledger_key_of(subject, ledger_key), repo=REPO)
            return {"email": False, "telegram": False, "feishu": False,
                    "suppressed": True, "stall": True}
        _sctx = adr.stall_context(_stall_key, REPO)
        subject = adr.stall_prefix_for(_stall_key) + subject
        body = adr.format_stall_body(body, _sctx, _stall_key)
        print(f"[notify][stall] 独立直发(绕过预算/域聚合, 前缀={adr.stall_prefix_for(_stall_key)!r}) "
              f"key={_stall_key} 首现={_sctx.get('first_seen')} 连续={_sctx.get('consecutive')}",
              file=sys.stderr)
    # ── 批次3-B(2026-10-28): 恢复留痕「改为并入摘要」而非即时直发 ─────────────
    # 口径: 恢复类 = 闭环信号, 但现网每天 ~11 条各自一封邮件+飞书, 信息价值低于打扰成本
    # ⇒ 默认并入当日摘要【闭环信号(恢复)】段(23:25 一条出线), 使「恢复即静默清零」的
    # 语义保留、外发收敛。三条硬边界:
    #   ① B3 清零在上面**已经执行**(本段不改它、也不绕开 send() 直接吸收 ⇒ CLI/恢复留痕
    #      各调用点一条路径统一生效, 旧调用点不会漏)。
    #   ② 停摆通道(critical/stall)在上面已短路 ⇒ 绝不被本段吸收(停摆必须 2h 内独立直发)。
    #   ③ 摘要链路不可用(ALERT_DIGEST_DISABLE=1 / ALERT_BUDGET_DISABLE=1 / append 失败)
    #      ⇒ **fail-open 退回即时直发**(宁多发不吞, 与预算/域 gate 同取舍)。
    # 选「改 send() 默认值」而非「逐个改调用方」的理由: 恢复类前缀的发送点分散在 CLI 直调
    # (schedule_monitor.sh / monitor_72h.sh / check_data_gap_alerts.py)与 send_tiered 等多处,
    # 改调用方 = 新增恢复点必漏; 挂在 send() 内按 _RECOVERY_PREFIX_RE 自动识别, 一条规则
    # 覆盖全部现有与未来恢复点。digest_only=True 供调用方显式声明同类「只入摘要」消息。
    _digest_only = bool(digest_only or _is_recovery)
    if _digest_only and not dry_run and not severe and not _stall and _grp == "alert":
        _dg_ok, _dg_why = _digest_chain_available()
        _absorbed = False
        if not _dg_ok:
            print(f"[notify][digest] 并入摘要跳过({_dg_why}) → fail-open 直发: "
                  f"{str(subject)[:80]}", file=sys.stderr)
        elif _is_recovery:
            _absorbed = _absorb_split_to_digest(
                subject, body,
                # 键 = 恢复类去重键 + **内容哈希**：schedule_monitor 的全部恢复批共用
                # dedup_key="schedule_monitor_recovery"，若只用它，当日多批不同恢复会被
                # 幂等并成 1 行而丢掉后续批次的正文明细(内容保真 §23.10)。
                key=(f"recovery|{_ledger_key_of(subject, ledger_key)}|"
                     f"{hashlib.sha1((str(subject) + chr(10) + str(body)).encode('utf-8')).hexdigest()[:8]}"),
                category="recovery", source=source, from_prefix=from_prefix,
                reason=DIGEST_RECOVERY_ABSORB_REASON)
            if not _absorbed:
                print(f"[notify][digest] 恢复留痕并入失败(buffer append) → fail-open 直发: "
                      f"{str(subject)[:80]}", file=sys.stderr)
        else:
            # 批次3-D(2026-10-28, #321): 调用方显式 digest_only=True 的消息并入当日摘要。
            #   ① 升级档(#196 每 24h 重复提醒, 主题含「升级 critical / 持续故障升级」):
            #      同键幂等 + bump_hits ⇒ 摘要里显示「x N(最近 HH:MM)」, 不丢「同日升级几次」。
            #   ② 其他例行提示(kelly 孤儿买 / R2 锁跳过): category=routine + 独立 reason,
            #      不得借用「升级」语义(摘要里两件事可区分)。
            # 硬边界: 本块要求 not severe ⇒ check_failed_units 的「升级 critical」(--severe)
            # 物理不可达, 真故障即时可达的冻结契约不变。
            _is_esc = any(_m in str(subject) for _m in _ESCALATION_SUBJECT_MARKERS)
            _absorbed = _absorb_to_digest(
                subject, body, key=ledger_key,
                category=("escalation" if _is_esc else "routine"),
                source=source, from_prefix=from_prefix,
                reason=(DIGEST_ESCALATION_REASON if _is_esc else DIGEST_ROUTINE_REASON),
                bump_hits=True)
            if not _absorbed:
                print(f"[notify][digest] digest-only 并入失败(buffer append) → fail-open 直发: "
                      f"{str(subject)[:80]}", file=sys.stderr)
        if _absorbed:
            print(f"[notify][digest] 已并入当日摘要 buffer(23:25 出线, 不即时直发): "
                  f"{str(subject)[:80]}", file=sys.stderr)
            # latest.md 留痕(L46④): 吸收=不外发, 但「当日有信号」仍要在流水里可查,
            # 不占通道口径(results 传 None ⇒ 不渲染通道行, 防误读成「已发出又失败」)。
            _mirror_latest_entry("notice", subject, body, results=None, source=source)
            return {"email": False, "telegram": False, "feishu": False,
                    "digested": True}
        if _is_recovery:
            # STEP0-1 实文核对(2026-10-28): 原 fail-open 既不 return 也不改群 ⇒ 继续
            # send_feishu(chat_key=None) 按主题推断, [恢复] 主题落 alert 群。
            # #321 出口分层口径: 恢复类与摘要同属报告口径 ⇒ 显式落 report 群,
            # 并强制保留邮件(_keep_email), 不让闭环信号在 fail-open 时静默丢失。
            # 升级档 fail-open 保持 alert 群直发(真故障必须即时可见), 故只对恢复类改群。
            feishu_group = "report"
            _grp = "report"
            _keep_email = True
            print(f"[notify][digest] 恢复类 fail-open 改落 report 群(邮件保留): "
                  f"{str(subject)[:80]}", file=sys.stderr)
    if (severe and not dry_run and not budget_exempt and not _stall
            and _digest_chain_available()[0]):
        _cat = adr.category_of(ledger_key, subject)
        if _cat:
            _n = _budget_today_count(_cat)
            _k = _ledger_key_of(subject, ledger_key)
            if _n >= adr.ALERT_BUDGET.get(_cat, 1) and _k in _budget_today_keys(_cat):
                if _absorb_to_digest(subject, body, key=ledger_key, category=_cat,
                                     source=source, from_prefix=from_prefix,
                                     bump_hits=True):
                    adr.record_suppression(
                        mechanism="budget", key=_k, domain=None,
                        reason=f"日预算 {_cat} 已用 {_n}/{adr.ALERT_BUDGET[_cat]}, 同签名重复",
                        source=source, repo=REPO)
                    print(f"[notify][budget] 并入当日摘要 "
                          f"key={ledger_key or '<subject>'} sig={_k} category={_cat} "
                          f"(今日 {_cat} 直发 {_n}/{adr.ALERT_BUDGET[_cat]}, 同签名重复)",
                          file=sys.stderr)
                    return {"email": False, "telegram": False, "feishu": False,
                            "digested": True}
                # append 失败 → fail-open 落直发(宁多发不吞, 不 return)
    # ── #264 件C 故障域聚合 gate(2026-10-15)──────────────────────────────────
    # 语义 = Alertmanager「分组静默窗」: 同一故障域(adr.domain_of)距上一条同域告警 < 2h
    # ⇒ 本条是该事件的派生播报, 并入当日摘要(23:25 出 1 条, 正文逐条列全量明细); 否则
    # 直发(域首条/跨日首条/静默窗外复发 = 新事件)。依据 RCA §4.1 C(10-15 一个真 R2 故障
    # 被 7~8 个脚本各发 = 28 条)。
    # 豁免(逐条 = 不聚合, 照发; 宁多勿吞): 非告警群消息(业务流 report 群等) / 恢复类
    # (闭环信号必须即时) / 摘要+聚合消息自身(防元噪声) / budget_exempt(critical 升级档) /
    # dry-run / 域未映射 / 总开关 ALERT_BUDGET_DISABLE=1 或 ALERT_DOMAIN_DISABLE=1 /
    # **关键告警键**(adr.DOMAIN_AGGREGATE_EXEMPT_KEYS: deploy 连续失败停摆, 迟到=没告警)。
    # 状态写盘在「真发出/真并入」之后(发送成功才占窗, 对齐 P1-1), 写失败只是不占窗。
    _dom, _dom_action, _dom_entry = None, None, None
    _agg_exempt = (
        bool(ALERT_AGGREGATE_SUBJECT_RE.match(str(subject)))
        or bool(_RECOVERY_PREFIX_RE.match(str(subject)))
        or (ledger_key in adr.DOMAIN_AGGREGATE_EXEMPT_KEYS)  # D3: 停摆级关键告警直发
        # B: 升级提醒键前缀豁免(active_escalate|...)
        or str(ledger_key or "").startswith(adr.DOMAIN_AGGREGATE_EXEMPT_PREFIXES)
    )
    if (not dry_run and not budget_exempt and not _agg_exempt and not _stall
            and _grp == "alert"
            and os.environ.get("ALERT_DOMAIN_DISABLE") != "1"
            and _digest_chain_available()[0]):
        _dom = adr.domain_of(ledger_key, subject)
        if _dom:
            _dom_action, _dom_entry = adr.domain_inhibit_judge(
                _domain_state(), _dom, datetime.now())
            if _dom_action == "absorb":
                _dcat = adr.category_of(ledger_key, subject) or _dom
                if _absorb_to_digest(subject, body, key=ledger_key, category=_dcat,
                                     source=source, from_prefix=from_prefix,
                                     reason=adr.DOMAIN_ABSORB_REASON, domain=_dom,
                                     bump_hits=True):
                    _commit_domain_state(_dom, _dom_entry)
                    adr.record_suppression(
                        mechanism="domain_aggregate", key=ledger_key, domain=_dom,
                        reason=f"同域 {adr.ALERT_DOMAIN_GROUP_INTERVAL}s 静默窗内派生",
                        source=source, repo=REPO)
                    print(f"[notify][domain] 并入当日域摘要 domain={_dom} "
                          f"key={ledger_key or '<subject>'} "
                          f"(同域 2h 静默窗内派生, 本日该域已并入 "
                          f"{_dom_entry['n_absorbed_today']} 条 / 累计 {_dom_entry['n_absorbed']} 条)",
                          file=sys.stderr)
                    return {"email": False, "telegram": False, "feishu": False,
                            "digested": True}
                # append 失败 → fail-open 落直发(宁多发不吞, 不 return)
    # ── #264 件E 非 critical 重复类预算 gate(2026-10-15)────────────────────────
    # 依据 RCA §4.1 E(merged_in_digest 仅 3 条/日 ⇒ 预算几乎不挡; 被吸收事件跨日重新计数
    # 再发)。口径: **只咬非 severe(notice/warning) 的重复类** —— 同签名今日已直发过, 或
    # 在 3 天 rollover 记忆窗内已并入过, 且该类别当日 notice 直发额度已用尽 ⇒ 并入摘要。
    # ①结构性保证 critical 不被本层吞: 分支前置 `not severe`(物理不可达);
    # ②计数走 tier∈{notice,warning} 独立台账口径 ⇒ 不与 critical 额度互相挤占(B1 不破);
    # ③首现必直发(新签名/无历史 ⇒ 照发), 跨日重复不再重发(rollover 记忆);
    # ④只咬告警群(`_grp == "alert"`): 本层咬的是**非 severe** 消息, 没有 severe⇒alert
    #   的结构保证, 故必须显式限群 —— 否则 report 群的业务订阅流(买卖点/汪汪队信号/
    #   异动)一旦同签名重复就会被并入「告警摘要」而**从报告群消失** = 丢业务信号。
    #   (report/follow 群消息不属「告警重复播报」问题面, 与域 gate 同口径。)
    if (not severe and not dry_run and not budget_exempt and not _agg_exempt and not _stall
            and _grp == "alert"
            and os.environ.get("ALERT_NOTICE_BUDGET_DISABLE") != "1"
            and os.environ.get("ALERT_BUDGET_DISABLE") != "1"):
        _ncat = adr.category_of(ledger_key, subject)
        if _ncat:
            _nsig = _ledger_key_of(subject, ledger_key)
            # 批次3-C(2026-10-28): 本条**将要落台账**的 tier —— 显式 ledger_tier 优先
            # (与 _record_ledger 同式)。critical ⇒ 本门永不吸收(硬约束1: 首报必达)。
            _cur_tier = ledger_tier or ("critical" if severe else "notice")
            _dup_today = _nsig in _budget_today_notice_keys(_ncat)
            _roll, _ = adr.rollover_absorb_judge(_rollover_seen(), _nsig, datetime.now())
            # 批次3-C: 判据由「当日重复」扩为「**近 N 天同签名已直发**」(默认 7 天, env
            # ALERT_REPEAT_ABSORB_DAYS 可配)。两个判据**并列 OR**, 绝不因「当日计数=0」
            # 短路放行绕过近 N 天检查(病根本身: 调用方 6h/24h 前置 dedup ⇒ 当日不可能有
            # 第 2 条, 旧判据恒判首条 ⇒ 每天各发一封永不收敛)。新签名不在集合内 ⇒ 直发。
            _ndays = adr.repeat_absorb_days()
            _repeat_recent = adr.repeat_recent_absorb_judge(
                _cur_tier, _nsig,
                _budget_recent_direct_keys(("notice", "warning"), _ndays))
            _over_today = (
                _budget_today_notice_count(_ncat) >= adr.ALERT_NOTICE_BUDGET.get(_ncat, 1)
                and (_dup_today or _roll))
            if _repeat_recent or _over_today:
                _chain_ok, _chain_why = _digest_chain_available()
                if not _chain_ok:
                    # fail-open(复用 3B 口径与 helper): 摘要链路不可用 ⇒ 直发;
                    # 绝不把条目写进「永远不会 flush」的 buffer(那才是真吞)。
                    print(f"[notify][notice-budget] 跳过并入({_chain_why}) → fail-open 直发: "
                          f"key={ledger_key or '<subject>'} sig={_nsig} category={_ncat}",
                          file=sys.stderr)
                else:
                    # reason 标注**沿用既有优先级**(跨日重复排最后): 当日超额度/换挡
                    # 这两个 2026-10-10 起的既有并入原因, 其文案已被既有用例与摘要渲染
                    # 依赖(§23.7 冻结契约: 新增判据不改老路径的可见标注); 只有「当日
                    # 两条老判据都不成立、纯靠近 N 天同签名」才标 repeat_recent_direct。
                    _nreason = (adr.ROLLOVER_ABSORB_REASON if (_roll and not _dup_today)
                                else adr.NOTICE_OVER_BUDGET_REASON if _over_today
                                else adr.REPEAT_RECENT_ABSORB_REASON)
                    if _absorb_to_digest(subject, body, key=ledger_key, category=_ncat,
                                         source=source, from_prefix=from_prefix,
                                         reason=_nreason, mark_seen=True, bump_hits=True):
                        adr.record_suppression(
                            mechanism="notice_budget", key=_nsig, reason=_nreason,
                            source=source, repo=REPO)
                        print(f"[notify][notice-budget] 并入当日摘要 "
                              f"key={ledger_key or '<subject>'} sig={_nsig} category={_ncat} "
                              f"reason={_nreason} (非 critical 重复类; critical 额度不动)",
                              file=sys.stderr)
                        return {"email": False, "telegram": False, "feishu": False,
                                "digested": True}
                    # append 失败 → fail-open 落直发

    if severe:
        subject = SEVERE_PREFIX + subject
    # ── 邮件按群分流（2026-10-27 用户拍板，告警降噪批次1 ★1）──────────────────
    # 拍板口径：**邮件只发告警和真故障**；业务报告（买卖点/盘中异动/速递/完成通知
    # agent_done/跟单）只走飞书对应群，不再进管理员邮箱。
    # 依据：RCA2 §1（近 7 天 391 条外发里 384 条有 email 通道 = 54.9 封/天，其中
    #   report/follow/agent_done 192 条全是业务播报），详见 docs/ops/alert-noise-rca2-20261027.md
    #   与 docs/ops/alert-denoise-spec-20261027.md §★1。
    # 群变量 _grp（L1272 算出）到此处无重算/覆盖，直接复用。
    # [状态说明] 白名单 = 防假绿保险：它是「监控自判异常、但本轮没有任何告警邮件」的
    #   兜底可见性（#309 F2，schedule_monitor.sh），路由在 report 群但属真故障通道，
    #   **必须保留邮件**；新增非 alert 群的真故障要么主题含 [告警]/[恢复]/[监控]（自动进
    #   alert 群），要么加进本白名单。
    _EMAIL_GROUPS = frozenset({"alert"})
    # 批次3-D(2026-10-28, #321): `[告警·摘要]` 加入白名单 —— 摘要从 alert 群移到
    # report 群后, 若不显式保留, 邮件会跟着业务播报一起被掐掉(§23.10 要求摘要这条
    # 「当日全量告警的汇总」必须双通道可达; 用户拍板口径 = digest 移群但邮件保留)。
    _EMAIL_KEEP_PREFIXES = ("[状态说明]", "[告警·摘要]")
    # H2（2026-10-27 批次1 审查加固）：`or severe` 兜底。上面按群分流的前提是「群路由
    #   如实反映严重度」，但群是调用方可显式覆盖的（feishu_group="report"），一旦显式
    #   指错群，真故障就会跟着业务播报一起掉邮件 —— 这属于「路由失误」而非「业务播报」，
    #   必须让 severe 兜住：**严重度是最高优先判据，群名再显式也压不过它**。
    # H3（同批加固）：EMAIL_GROUP_GATE_DISABLE=1/true ⇒ 门控整体失效，恢复旧行为（全群发
    #   邮件）。出问题时云上改环境变量即回滚，不用等发版（读法同 ALERT_BUDGET_DISABLE）。
    # 逃生门先求值（不走 or 短路）：否则告警群消息命中前几项就短路，WARNING 可能
    #   永远不打 —— 首次真正「用上」门控的进程必须留痕。
    _email_gate_disabled = _email_group_gate_disabled()
    _email_wanted = (_grp in _EMAIL_GROUPS
                     or str(subject).lstrip().startswith(_EMAIL_KEEP_PREFIXES)
                     or bool(severe)
                     or _keep_email          # 恢复类摘要 fail-open 改落 report 群时保留邮件
                     or _email_gate_disabled)
    # W1 台账重入守卫：分发期间 depth>0，令底层 _send_email/send_feishu/send_telegram
    # 不各自单独记账（本消息在下方按「消息级」记一条，含全渠道结果）。
    _LEDGER_LOCAL.depth = _ledger_depth() + 1
    try:
        email_ok = (_send_email(subject, body, dry_run=dry_run, from_prefix=from_prefix)
                    if (not feishu_only and _email_wanted) else False)
        tg_ok = send_telegram(subject, body, dry_run=dry_run) if not feishu_only else False
        fs_ok = send_feishu(subject, body, chat_key=feishu_group, dry_run=dry_run,
                            severe=severe, from_prefix=from_prefix,
                            reply_to_message_id=reply_to_message_id,
                            feishu_post=feishu_post)
    finally:
        _LEDGER_LOCAL.depth = _ledger_depth() - 1
    # 停摆通道: 只有真发出才占 2h 去重窗(发送失败不占窗 ⇒ 下一轮重试, 对齐 P1-1)
    if _stall and any((email_ok, tg_ok, fs_ok)):
        update_dedup(_stall_key)
    # L46④:告警群消息统一镜像 latest.md 追加流水(所有出口留痕防旁路沉默);
    # #218-⑥-K1(2026-10-17):镜像面由「仅 severe」扩到**非 severe 告警群消息** ——
    #   「凡当日有告警产生, latest.md 必有痕迹」, 堵住 standalone_stale/mass_mismatch
    #   这类非 severe 管道告警不进 latest.md ⇒ 沉默被误读为「全局无告警」的 L46④ 残留。
    #   仅限告警群(_grp=="alert": 告警/恢复/监控/摘要/聚合);业务报告群(report)/完成
    #   通知(agent_done)不入(非告警, 旧行为不变)。
    # dry_run 冒烟只读不落盘;镜像失败 best-effort 不影响发送结果。
    # #321(2026-10-28): 摘要本身虽已移 report 群, 但它承载「当日被吸收的全部告警条目」,
    #   若因此不镜像, latest.md 就只剩真故障行 ⇒ 被吸收的告警在订货面彻底消失(L46④回退)。
    #   故按主题显式保留摘要镜像(与邮件白名单同一前缀, 两处必须同步)。
    if not dry_run and (severe or _grp == "alert" or _keep_email
                        or str(subject).lstrip().startswith("[告警·摘要]")):
        _mirror_level = "severe" if severe else (
            ledger_tier if ledger_tier in _LATEST_ENTRY_LEVELS else "notice")
        _mirror_latest_entry(_mirror_level, subject, body,
                             results={"email": email_ok, "telegram": tg_ok,
                                      "feishu": fs_ok},
                             source=source)
    # #264 件C: 域「首报」只有在**真发出**后才占窗(发送成功才占窗, 对齐 P1-1)——
    # 发送失败不占窗 ⇒ 下次同域告警仍是 first 重试, 绝不因一次发送失败静默 2h。
    if _dom and _dom_action == "first" and any((email_ok, tg_ok, fs_ok)):
        _commit_domain_state(_dom, _dom_entry)
    # #264 件E 恢复类留痕: **只在真发出之后**才写(设计口径「恢复消息照发后留存」+ P1-1
    # 「发送成功才占窗」)。R2 修(2026-10-16, 审查 R2): 原在发送前预写 ⇒ 全渠道失败时
    # 摘要【闭环信号(恢复)】段仍自称「已即时直发」= 不实; 移到发送结果已知处、仅任一
    # 渠道成功才登痕 ⇒ 措辞恒真, 且不丢「已发出的恢复」这一本意(设计报告 §① 明示
    # 「本包留痕是『已发出』的恢复」)。语义不变: reason=recovery_closure, 不计入「被合并
    # N 条」; 写失败 best-effort 不影响发送; flush 停用(ALERT_DIGEST_DISABLE)时不写防积压。
    if (_is_recovery and not dry_run and any((email_ok, tg_ok, fs_ok))):
        try:
            if (not ALERT_AGGREGATE_SUBJECT_RE.match(str(subject))
                    and _digest_chain_available()[0]
                    and _grp == "alert"):
                _absorb_to_digest(
                    subject, body,
                    key=f"recovery-trace|{_ledger_key_of(subject, ledger_key)}",
                    category="recovery", source=source, from_prefix=from_prefix,
                    reason=DIGEST_RECOVERY_TRACE_REASON, bump_hits=True)
        except Exception as e:  # noqa: BLE001
            print(f"[notify][digest] 恢复留痕异常（不影响发送）：{e}", file=sys.stderr)
    # W1 L1 度量层（纯新增，best-effort）：消息级台账一条（仅实际外发时 = 至少一个真实渠道发出）。
    # #264D(2026-10-17): 台账 group 记**实际落群**，取值优先级 = ledger_group(CLI 传入) >
    # feishu_group(显式渠道声明) > 主题文本推断。原式漏了 feishu_group ⇒ 直调 send() 且显式
    # 声明渠道时(如 feishu_group="alert" 而主题无 [告警] 字样)，实际发 alert 群却记 report，
    # 台账与真实落群不一致(§22)。CLI 路径 ledger_group=args.feishu_group 本就不受影响。
    _record_ledger(subject, {"email": email_ok, "telegram": tg_ok, "feishu": fs_ok},
                   tier=ledger_tier or ("critical" if severe else "notice"),
                   key=ledger_key, source=source,
                   group=(ledger_group or feishu_group
                          or _resolve_feishu_chat_key(subject, from_prefix, severe)),
                   merged_count=merged_count,
                   noise_class=_noise_class_of(subject), dry_run=dry_run,
                   part=ledger_part)
    return {"email": email_ok, "telegram": tg_ok, "feishu": fs_ok}


def send_to(subject: str, body: str, email: str | None = None,
            chat_id: str | None = None, dry_run: bool = False,
            from_prefix: str | None = None, feishu_group: str | None = None,
            feishu_only: bool = False,
            feishu_post: dict | None = None) -> dict:
    """A12 订阅推送：指定收件人（email/chat_id）多渠道分发。

    与 send() 区别：send() 用 config 全局 to/chat_id（单一管理员）；
    send_to() 接收 email/chat_id 参数，给订阅者独立推送（SMTP user/password、
    bot_token/api_base 仍用 config 全局配置，单一发件方给多收件人）。

    email/chat_id 任一为 None/空则跳过该渠道。各渠道独立失败不互相阻塞。
    返回 {"email": bool, "telegram": bool, "feishu": bool}。
    from_prefix：邮件发件人名前缀（None=默认 "信号实验室监控"）。
    feishu_group：飞书群 key（None=按前缀自动映射，订阅信号推送默认进 report 报告群）。
      业务出口请显式传 report/follow（#264D 2026-10-17 业务/故障分渠道：业务不再靠主题文本
      推断落群，显式声明后台账 group 记实际落群而非空值）。
    feishu_post（2026-08-11 飞书格式模板）：post 富文本数据（build_feishu_post 产出），
      仅 report 群生效，alert/agent_done/follow 群忽略保持 text。
    """
    _LEDGER_LOCAL.depth = _ledger_depth() + 1
    try:
        email_ok = _send_email(subject, body, dry_run=dry_run, to=email, from_prefix=from_prefix) if email and not feishu_only else False
        tg_ok = send_telegram(subject, body, dry_run=dry_run, chat_id=chat_id) if chat_id and not feishu_only else False
        fs_ok = send_feishu(subject, body, chat_key=feishu_group, dry_run=dry_run,
                            severe=False, from_prefix=from_prefix,
                            feishu_post=feishu_post)
    finally:
        _LEDGER_LOCAL.depth = _ledger_depth() - 1
    # W1 L1 度量层（纯新增，best-effort）：消息级台账一条（订阅推送通道）。
    # #264D(2026-10-17): group 记**实际落群**——feishu_group 未显式传时按 send_feishu 同一
    # 口径解析（原样记 None 致台账 5 行 group 空值，用户/对账侧看不出实发 report 群）。
    _record_ledger(subject, {"email": email_ok, "telegram": tg_ok, "feishu": fs_ok},
                   tier="subscribe",
                   group=feishu_group or _resolve_feishu_chat_key(subject, from_prefix, False),
                   dry_run=dry_run)
    return {"email": email_ok, "telegram": tg_ok, "feishu": fs_ok}


def write_alert(issue: str, detail: str, log_path: str | None = None,
                dry_run: bool = False) -> None:
    """覆盖式写 data/alerts/latest.md 头部「最新详单区」(CLI --alert-issue 场景)。

    内容含时间、问题、详情、日志路径、提示 Claude 开工排查。
    L46④(2026-08-27):重写详情区时保留尾部 severe 发送流水条目(_parse_latest/
    _compose_latest),不再整文件抹掉——流水是管道内 severe 的唯一留痕(防旁路出口),
    被 --alert-issue 覆盖冲掉 = 同型旁路盲区复发。写入走 _update_latest(锁内读改写+原子)。

    #184(2026-10-07):dry_run=True 在函数最前短路返回,**绝不触碰 latest.md**——
    与 --dry-run 自带契约「不真发」(L35) 及 send(severe=True) 的 _mirror_severe
    (`if severe and not dry_run`, L998) 同口径。此前 dry_run 只挡外发、不挡本写入
    (write_alert 不收 dry_run 参数),CLI --alert-issue 配 --dry-run 仍会落真实
    latest.md,与契约相悖。门控收在**唯一写入函数内**=根因单点守卫(§6.5),所有
    调用点自动覆盖,未来新增调用点也无需各自补守卫。
    """
    if dry_run:
        print(f"[notify][dry-run] write_alert 跳过写 {ALERTS_FILE}（issue={issue}）",
              file=sys.stderr)
        return
    try:
        ALERTS_DIR.mkdir(parents=True, exist_ok=True)
    except Exception as e:  # noqa: BLE001
        print(f"[notify] alerts 目录创建失败：{e}", file=sys.stderr)
        return

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    log_line = f"- **日志路径**：`{log_path}`\n" if log_path else ""
    try:
        kept_count = [0]

        def _rewrite(head: str, entries: list[str]) -> tuple[str, list[str]]:
            # 覆盖头部详单区为新 content, 流水条目(severe + 非 severe #218-⑥-K1)原样保留
            kept_count[0] = len([e for e in entries if e.strip()])
            # P0-4（2026-10-03）：覆盖区固定保留「最近一次 SEVERE」引用——普通告警/恢复
            # 消息覆盖头部时不再把严重告警从用户视线里静默盖掉（D3 §5 双区结构风险：
            # 最新 monitor 事件永远压过最严重告警）。引用=流水区最新一条 `## [severe]`，
            # 处理完并删除/清空本文件后引用随之消失。strict 只增不改：判定仍是流水区
            # 原样保留（_mirror_severe 追加），本行只是让「最近 severe 仍显形」。
            severe_ref = _latest_severe_ref(entries)
            severe_line = f"- **最近一次 SEVERE**：{severe_ref}\n" if severe_ref else ""
            content = f"""# 严重告警（最新一次）

> ⚠ 本区域由 --alert-issue 覆盖式记录最新一次严重告警，Claude 开工时优先排查；
> 下方流水为 send() 告警群消息的追加式登记（防旁路出口；`## [severe]` 最多 {_LATEST_MAX_ENTRIES} 条，
> 非 severe 留痕最多 {_LATEST_MAX_NONSEVERE} 条）。
> 处理完后可删除/清空详情区（流水会随容量上限滚动）。

- **告警时间**：{now}
{severe_line}- **问题**：{issue}

## 详情

{detail}

{log_line}
## 处理提示

Claude 开工时排查此告警：对照日志路径定位根因，修复后删除本文件。
"""
            return content, entries

        _update_latest(_rewrite)
        print(f"[notify] 告警已写入 {ALERTS_FILE}（保留流水 "
              f"{kept_count[0]} 条）", file=sys.stderr)
    except Exception as e:  # noqa: BLE001
        print(f"[notify] 告警写入失败：{e}", file=sys.stderr)


# ── L46④ severe 统一镜像注册表(2026-08-27 数据源韧性批)────────────────────────
# 为什么存在:17:56 baostock 封禁熔断严重邮件走 notify 管道内直发,而 latest.md 此前
# 只由 CLI --alert-issue(write_alert,覆盖式)写入 -> 管道内直发的 severe 在 latest.md
# 完全沉默,L46 排查时被误读为「全局无告警」(教训:任何单一登记点沉默≠全局无告警)。
# 本组函数让 send() 的**告警群**出口统一追加留痕到 latest.md 尾部流水区
# (防旁路出口),同时 write_alert 的覆盖式「最新详单区」保留原语义、不再抹掉流水。
# #218-⑥-K1(2026-10-17):镜像面由「仅 severe」扩到「severe + 非 severe 告警群消息」
#   (notice/warning/digest/recovery) —— 「凡当日有告警产生, latest.md 必有痕迹」,
#   堵住「非 severe 管道告警(standalone_stale / mass_mismatch 类)不进 latest.md ⇒
#   latest.md 沉默被误读为全局无告警」这条 L46④ 残留盲区。
#   硬约束(不破 severe 区语义):两级**各自独立容量、独立区段**,非 severe 再多也不挤掉
#   severe 流水;条目级别标记走**闭合集**(防正文里偶然出现的 `---\n## [x]` 被误当条目)。
_LATEST_MAX_ENTRIES = 50       # severe 流水容量上限(段内最新在尾,超出丢最旧)——不变
_LATEST_MAX_NONSEVERE = 30     # 非 severe 留痕容量上限(#218-⑥-K1;独立段,不挤 severe 区)
# 闭合集:条目级别标记白名单(只认这些 `## [x]` 才算流水条目,防正文偶然出现的
# `---\n## [任意标题]` 被误切)。"recovery"/"alert" 两 label 当前**无生产调用点**赋值
# (S2 复查注:`[恢复]` 组消息实际落 notice/ledger tier)——防守性保留:级别来源是
# ledger tier 字段,未来新增 tier 名时不至于因白名单过窄被当成非条目而吞掉。
_LATEST_ENTRY_LEVELS = ("severe", "notice", "warning", "digest", "recovery", "alert")
_LATEST_ENTRY_SPLIT_RE = re.compile(
    r"\n-{3,}\n(?=## \[(?:" + "|".join(_LATEST_ENTRY_LEVELS) + r")\])")
_LATEST_ENTRY_LEVEL_RE = re.compile(r"^## \[(" + "|".join(_LATEST_ENTRY_LEVELS) + r")\]")


def _latest_entry_level(entry: str) -> str:
    """取流水条目的级别标记(severe/notice/warning/digest/recovery/alert);非条目返回 ""。"""
    m = _LATEST_ENTRY_LEVEL_RE.match(entry.strip())
    return m.group(1) if m else ""


def _latest_severe_ref(entries: list[str]) -> str:
    """取流水区最新一条 `## [severe]` 的「时间 · 主题(摘要截断)」引用串。

    P0-4（2026-10-03）：write_alert 覆盖头部区时用它做「最近一次 SEVERE」引用行——
    普通告警/恢复消息覆盖头部时，严重告警不再从用户视线里静默消失（D3 §5 双区结构
    风险：最新 monitor 事件永远压过最严重告警）。返回空串=流水区无 severe 条目
    （无需引用行）。条目格式见 _mirror_severe（`## [severe] {ts} · {subj}` 开头）。
    """
    for e in reversed(entries):
        e = e.strip()
        if not e:
            continue
        # _mirror_severe 条目形如 `## [severe] {YYYY-MM-DD HH:MM:SS} · {subject}`——
        # 时间戳含空格, 不能用 (\S+); 非贪婪取第一个 ` · ` 前段为时间
        m = re.match(r"## \[severe\] (.+?) · (.+)", e)
        if not m:
            continue
        ts, subj = m.group(1), m.group(2).strip()
        sm = re.search(r"- \*\*摘要\*\*: (.+)", e)
        summary = sm.group(1).strip() if sm else ""
        if len(summary) > 90:
            summary = summary[:87] + "..."
        return f"{ts} · {subj}" + (f"（{summary}）" if summary else "")
    return ""


def _parse_latest(content: str) -> tuple[str, list[str]]:
    """拆 latest.md 为(头部区文本, 流水条目列表[不含 --- 分隔线])。

    条目识别 = 「--- 行后紧跟 `## [级别]`」(级别∈_LATEST_ENTRY_LEVELS 闭合集, 含
    severe 与非 severe 两类, #218-⑥-K1)。兼容旧纯 write_alert 文件(无条目, 整体当头部)。"""
    parts = _LATEST_ENTRY_SPLIT_RE.split(content)
    return parts[0], parts[1:]


def _compose_latest(head: str, entries: list[str]) -> str:
    """头部区 + 条目列表拼回完整 latest.md 文本。

    P0-1(#218-⑥-K1):severe 与非 severe 两级**各自独立容量**(severe 50 / 非 severe 30)
    —— 非 severe 再多也不挤掉 severe 流水(旧行为:单池 50 条, 全是 severe;现 severe
    仍独立 cap 50 ⇒ severe 区语义逐字不变)。
    """
    h = head.rstrip("\n")
    if not h.strip():
        h = ("# 告警发送流水(all 级)\n\n"
             f"> 下部为 send() 告警群消息的追加式流水,分两段:先 `## [severe]` 段"
             f"(最多 {_LATEST_MAX_ENTRIES} 条),后非 severe 留痕段"
             f"(最多 {_LATEST_MAX_NONSEVERE} 条);"
             "段内按时间升序(段内最新在下),超出各段容量丢该段最旧;\n"
             "> `--alert-issue` 显式详情会写在本注释上方区域。")
    sev, other = [], []
    for e in entries:
        if not e.strip():
            continue
        (sev if _latest_entry_level(e) == "severe" else other).append(e)
    # S1(复查建议):x[-N:] 在 N=0 时 Python 语义陷阱(x[-0:] == x[0:] ⇒ 容量 0 反而
    # 不截断,留全量)。显式判 N:0 ⇒ 空列表(= 该级不保留),语义与「容量 0」直觉一致。
    sev_kept = sev[-_LATEST_MAX_ENTRIES:] if _LATEST_MAX_ENTRIES else []
    other_kept = other[-_LATEST_MAX_NONSEVERE:] if _LATEST_MAX_NONSEVERE else []
    kept = sev_kept + other_kept
    chunks = [h] + ["---\n" + e.rstrip("\n") for e in kept]
    return "\n\n".join(chunks) + "\n"


def _read_parse_latest() -> tuple[str, list[str]]:
    """读 latest.md 拆 (头部区文本, severe 流水条目列表);文件不存在/读坏当空。

    ⚠ 必须在 _update_latest 的锁段内调用——锁外 read 再锁内 write 会丢并发条目
    (P2-1 内审修复 2026-08-27)。"""
    try:
        if ALERTS_FILE.exists():
            return _parse_latest(ALERTS_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001  读坏当作空重建(流水以本次写入方为准)
        pass
    return "", []


def _replace_latest(text: str) -> None:
    """latest.md 原子替换(latest.md.tmp + os.replace);须持 .latest.lock 调用。

    注意(P2-01, 2026-11-05 引入 / 2026-12-26 #444 移植): 本函数无外层 best-effort
    except; _chmod_like_target 现为 strict(OSError 上抛)。OSError 会向上冒泡到
    _update_latest → 调用方(_mirror_latest_entry / _mirror_severe 等)的
    try/except Exception 接管, 跳过 replace → 旧 latest.md bytes+mode 保持,
    发送主链路不阻塞。
    """
    tmp = ALERTS_DIR / "latest.md.tmp"
    tmp.write_text(text, encoding="utf-8")
    _chmod_like_target(tmp, ALERTS_FILE)  # P2-A 同类: 保持原文件权限(strict, P2-01)
    tmp.replace(ALERTS_FILE)


def _update_latest(mutate) -> None:
    """latest.md 读-改-写单一入口:fcntl 排他锁临界区覆盖 read+parse+compose+替换。

    P2-1 内审修复(2026-08-27):旧版 _mirror_severe/_atomic_write_latest 把
    read-parse 放锁外、只有 write 进锁,两条 severe 并发时后写者基于旧快照整体
    覆盖 -> 先写者条目丢失(lost update)。现 parse/compose 全在同一锁段,
    多进程/多线程串行化,追加流水不再互抹。fcntl 缺失环境退化为无锁序
    (单进程仍正确,best-effort 与旧行为一致)。
    mutate(head, entries) -> (head, entries);失败由调用方兜(best-effort)。
    """
    ALERTS_DIR.mkdir(parents=True, exist_ok=True)

    def _rmw() -> None:
        head, entries = _read_parse_latest()
        head2, entries2 = mutate(head, entries)
        _replace_latest(_compose_latest(head2, entries2))

    try:
        import fcntl
        with open(ALERTS_DIR / ".latest.lock", "w") as lockf:
            fcntl.flock(lockf, fcntl.LOCK_EX)
            _rmw()
    except ImportError:  # 极端环境无 fcntl:退化为无锁原子替换(仍一气呵成)
        _rmw()


def _mirror_latest_entry(level: str, subject: str, body: str,
                         results: dict | None = None,
                         source: str | None = None) -> None:
    """send() 告警消息统一镜像登记(latest.md 尾部流水,追加式)。

    条目含 时间戳/[级别] 标记/来源通道/送达结果/摘要(body 去 HTML 标签压缩
    空白取前 500 字符)。来源优先级:显式 source 参数 > NOTIFY_SOURCE env >
    调用脚本名(sys.argv[0]) > unknown。任何失败 best-effort 不阻塞通知主链路。
    写入经 _update_latest(锁内 read-modify-write,P2-1)。

    #218-⑥-K1(2026-10-17):由「仅 severe」推广到**任意告警级别** —— severe 仍走
    `## [severe]`(格式与旧版逐字同构, 供 _latest_severe_ref / 现有消费方不变),
    非 severe(notice/warning/digest/recovery)走对应级别标记 ⇒ 非 severe 管道告警
    也在 latest.md 留痕(防「latest.md 沉默≠全局无告警」旁路盲区, §18 L46④)。
    level 须∈_LATEST_ENTRY_LEVELS(闭合集);越界值退回 "notice"(防条目标记不为
    _parse_latest 识别致条目被吞)。
    """
    try:
        if level not in _LATEST_ENTRY_LEVELS:
            level = "notice"
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        src = source or os.environ.get("NOTIFY_SOURCE") or (
            Path(sys.argv[0]).name if sys.argv and sys.argv[0] else "unknown")
        summary = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", str(body))).strip()
        if len(summary) > 500:
            summary = summary[:497] + "...(截断)"
        subj_line = re.sub(r"\s+", " ", str(subject)).strip()
        ch_line = ""
        if isinstance(results, dict):
            def _ok(k: str) -> str:
                return "OK" if results.get(k) else "FAIL"
            # 告警噪音根治 2026-09-11: telegram 未配置(占位符)不显示该通道字段(不标 FAIL,
            # FAIL 语义=发送失败; 未配置=跳过)。配置生效后自动恢复显示。
            ch_parts = [f"email={_ok('email')}"]
            if telegram_configured():
                ch_parts.append(f"telegram={_ok('telegram')}")
            ch_parts.append(f"feishu={_ok('feishu')}")
            ch_line = f"- **通道**: {' '.join(ch_parts)}\n"
        entry = (f"## [{level}] {now} · {subj_line}\n"
                 f"- **级别**: {level}\n"
                 f"- **来源**: {src}\n"
                 f"{ch_line}"
                 f"- **摘要**: {summary}")

        def _append(_head: str, entries: list[str]) -> tuple[str, list[str]]:
            entries.append(entry)
            return _head, entries

        _update_latest(_append)
        print(f"[notify][latest-mirror] 已镜像登记 {ALERTS_FILE} level={level}",
              file=sys.stderr)
    except Exception as e:  # noqa: BLE001  镜像失败绝不阻塞通知主链路
        print(f"[notify][latest-mirror] 镜像登记失败(不影响发送): {e}", file=sys.stderr)


def _mirror_severe(subject: str, body: str, results: dict | None = None,
                   source: str | None = None) -> None:
    """兼容旧签名:severe 镜像 = level="severe"(现委托 _mirror_latest_entry)。"""
    _mirror_latest_entry("severe", subject, body, results=results, source=source)


def check_dedup(key: str, window: int) -> bool:
    """检查去重：dedup_key 在 window 秒内已告警过则返回 True（suppress 不重发）。

    读 data/notify_dedup.json（独立于 schedule_monitor 的 alert_state.json，互不污染）。
    文件不存在/解析失败/key 不存在/last_alerted 缺失 -> 返回 False（不 suppress，正常发送）。
    用于 intraday_snapshot.sh upload-index R2 失败告警去重：
    R2 偶发 HTTP 500 自愈但单文件失败已致 ok!=total -> 每轮 intraday(15min)发一次告警邮件轰炸，
    加 --dedup-key intraday_upload_index_r2_fail --dedup-window 1800 实现 30min 内不重发。
    """
    if not key or window <= 0:
        return False
    try:
        if not DEDUP_FILE.exists():
            return False
        with open(DEDUP_FILE, encoding="utf-8") as f:
            state = json.load(f)
        info = state.get(key)
        if not info:
            return False
        last = info.get("last_alerted")
        if not last:
            return False
        last_dt = datetime.strptime(last, "%Y-%m-%d %H:%M:%S")
        age = (datetime.now() - last_dt).total_seconds()
        if age < window:
            print(f"[notify][dedup] suppress key={key} last_alerted={last} "
                  f"age={int(age)}s < window={window}s, 不重发", file=sys.stderr)
            return True
    except Exception as e:  # noqa: BLE001
        # 去重检查失败不影响发送（fail-open，宁可多发不漏发）
        print(f"[notify][dedup] 检查失败(不 suppress，正常发送)：{e}", file=sys.stderr)
    return False


def update_dedup(key: str) -> None:
    """发送**成功**后更新 dedup_key 的 last_alerted 为当前时间。

    P1-1（2026-08-11 稳定性修复）：语义改为"发送成功才更新"——调用方须在确认至少一个
    渠道发送成功后才调用本函数；发送失败不更新 dedup，下次调用可重发（原"无论成败已尝试
    即更新"在偶发发送失败时会导致该消息永久不发，已改）。本函数只管写状态，成功与否由
    调用方判定。
    """
    if not key:
        return
    try:
        DEDUP_FILE.parent.mkdir(parents=True, exist_ok=True)
        # 2026-09-29 告警降噪(改动6): update_dedup 读-改-写加 fcntl.flock 串行化,
        # 防多进程并发 update_dedup 读改写互相丢 key(09-28 同 key 24h 内 2 次根因之一;
        # 双树 rsync 覆盖已由 deploy.sh --exclude 隔离, 本锁防同 REPO 内并发写竞态)。
        # 写回用 a+ + seek + truncate(flock 需要文件句柄持锁期间完成读改写,
        # 裸 write_text 另开句柄无法持锁)。锁内失败仍 fail-open(不 suppress, 宁多勿漏)。
        import fcntl as _fcntl
        _now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(DEDUP_FILE, "a+", encoding="utf-8") as _f:
            _fcntl.flock(_f, _fcntl.LOCK_EX)
            try:
                _f.seek(0)
                _raw = _f.read()
                state = json.loads(_raw) if _raw.strip() else {}
                if not isinstance(state, dict):
                    state = {}
            except Exception:  # noqa: BLE001
                state = {}
            state[key] = {"last_alerted": _now_str}
            _f.seek(0)
            _f.truncate()
            _f.write(json.dumps(state, ensure_ascii=False, indent=2))
            _f.flush()
            os.fsync(_f.fileno())
            _fcntl.flock(_f, _fcntl.LOCK_UN)
        print(f"[notify][dedup] 更新 key={key} last_alerted=now", file=sys.stderr)
    except Exception as e:  # noqa: BLE001
        print(f"[notify][dedup] 更新失败(不影响本次发送)：{e}", file=sys.stderr)


# ── 2026-11-30 体检 P1-3: critical 事件恢复闭环(并入摘要, 不单独发邮件) ──────────
# 背景: 30 天 272 条 critical 对应 87 个键, 用户只看到故障看不到恢复; alert_state 的
# recovered 只服务 schedule_monitor 自己跟踪的键, 而大批 critical 由独立脚本直发
# (failed_units_patrol / R2 上传族 / 部署校验族), 这些脚本没有恢复信号。
# 方案(不改现有框架): notify 是全部 critical 的单一出口 —— 在 critical 直发时登记
# "open 事件"; 生产脚本的成功路径调 `notify.py --recover-key KEY`, 本模块把一条
# [恢复] 消息交给既有 send()(B3 会把 [恢复] 并入当日摘要), 因此不新增邮件、不加噪声。
# 只登记白名单键(与各脚本 --recover-key 一一对应), 防把 schedule_monitor 自有键灌进来。
CRITICAL_EPISODE_MAX_OPEN_DAYS = 30
RECOVERABLE_CRITICAL_KEYS = frozenset({
    "failed_units_patrol",
    "failed_units_patrol_escalated",
    "cloud_unit_patrol_drift",
    "unit_registry_drift",
    "deploy_r2_upload_fail",
    "fund_nav_async_upload_fail",
    "intraday_upload_intraday_r2_fail",
    "intraday_upload_index_r2_fail",
    "intraday_schedule_stats_r2_fail",
    "schedule_stats_r2_fail",
    "deploy_check_data_integrity_fail",
    "board_etf_map_stale",
})


def _episode_path() -> Path:
    """按当前 REPO 动态派生(测试 setenv REPO=tmp 时自动隔离, 不污染仓库 data/)。"""
    return Path(os.environ.get("REPO") or REPO) / "data" / "alerts" / "critical_episode_state.json"


def _episode_int(value, default: int = 0) -> int:
    """F2(审查): 状态字段类型坏(字符串/None)不得抛 ValueError, 坏值按 default。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _episode_disabled() -> bool:
    """F7(审查/L48): 测试/沙箱一键关死 episode 状态读写与恢复发送。"""
    return os.environ.get("ALERT_EPISODE_DISABLE") == "1"


def _episode_lock():
    """F3(低分项): 状态文件读改写串行化(并行流水线防丢 open/recovered)。"""
    from contextlib import contextmanager
    import fcntl

    @contextmanager
    def _ctx():
        path = _episode_path().with_suffix(".lock")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fh = open(path, "a+")
        except OSError as e:
            print(f"[notify][episode] 锁打开失败(继续无锁): {e}", file=sys.stderr)
            yield
            return
        with fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)
    return _ctx()


def _episode_load() -> dict:
    try:
        state = json.loads(_episode_path().read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            return {}
    except FileNotFoundError:
        return {}
    except Exception as e:  # noqa: BLE001
        print(f"[notify][episode] 状态读取失败(按空处理): {e}", file=sys.stderr)
        return {}
    # 过期清理: 长期 open 且无恢复的事件丢弃, 防状态文件无限增长/永久误恢复
    cutoff = datetime.now() - timedelta(days=CRITICAL_EPISODE_MAX_OPEN_DAYS)
    for k in list(state):
        ep = state.get(k)
        if not isinstance(ep, dict) or ep.get("status") != "open":
            continue
        try:
            opened = datetime.strptime(str(ep.get("last_opened") or "")[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            opened = cutoff
        if opened < cutoff:
            state.pop(k, None)
    return state


def _episode_save(state: dict) -> None:
    try:
        path = _episode_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except Exception as e:  # noqa: BLE001
        print(f"[notify][episode] 状态写失败(不阻塞发送): {e}", file=sys.stderr)


def mark_critical_episode_open(key: str, subject: str) -> None:
    """critical 直发时登记 open 事件; 只认白名单键(恢复探测已接线的键)。"""
    if not key or key not in RECOVERABLE_CRITICAL_KEYS or _episode_disabled():
        return
    with _episode_lock():
        state = _episode_load()
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        prev = state.get(key) if isinstance(state.get(key), dict) else {}
        # 新事件(上一轮已 recovered)重新从当前时间计时, 不继承上一段的 first_opened。
        prev_open = prev.get("status") == "open"
        state[key] = {
            "status": "open",
            "subject": str(subject)[:200],
            "first_opened": prev.get("first_opened") if prev_open else now_str,
            "last_opened": now_str,
            "open_count": _episode_int(prev.get("open_count")) + 1,
            "last_recovered": prev.get("last_recovered"),
        }
        _episode_save(state)


def _recover_episode_cli(args) -> int:
    """CLI --recover-key: open 事件才补 [恢复]; 交给 send() 并入当日摘要。"""
    key = args.recover_key
    if key not in RECOVERABLE_CRITICAL_KEYS:
        print(f"[notify][episode] {key} 不在可恢复键白名单, 拒绝", file=sys.stderr)
        return _finish(1, "failed", f"unknown recover key {key}", dedup_key=key)
    if _episode_disabled():
        print(f"[notify][episode] ALERT_EPISODE_DISABLE=1, 不补恢复({key})", file=sys.stderr)
        return _finish(0, "noop", "episode disabled", dedup_key=key)
    with _episode_lock():
        state = _episode_load()
        ep = state.get(key)
        if not isinstance(ep, dict) or ep.get("status") != "open":
            print(f"[notify][episode] {key} 无 open 事件, 不补恢复", file=sys.stderr)
            return _finish(0, "noop", "no open critical episode", dedup_key=key)
        subject = args.subject or f"[恢复] {key} 告警条件已消失"
        body = args.body or (
            f"{key} 已恢复。此前 critical 告警: {ep.get('subject', '')}<br>"
            f"首次告警: {ep.get('first_opened')} / 最近告警: {ep.get('last_opened')}<br>"
            "本行并入当日摘要，不单独发送恢复邮件。"
        )
        if args.dry_run:
            print(f"[notify][episode][dry-run] 将补恢复: {subject}", file=sys.stderr)
            return _finish(0, "dry_run", "recover dry-run", dedup_key=key)
        results = send(subject, body, severe=False, dry_run=False, from_prefix="[恢复]")
        if not any(results.get(ch) for ch in ("email", "telegram", "feishu")) and not results.get("digested"):
            print(f"[notify][episode] {key} 恢复消息未处置(保留 open 下轮重试): {results}",
                  file=sys.stderr)
            return _finish(1, "failed", "recovery delivery failed", dedup_key=key)
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        ep["status"] = "recovered"
        ep["last_recovered"] = now_str
        ep["last_recovered_day"] = now_str[:10]
        state[key] = ep
        _episode_save(state)
    print(f"[notify][episode] {key} 已恢复(并入当日摘要)", file=sys.stderr)
    status = "digested" if results.get("digested") else "sent"
    return _finish(0, status, "critical recovery routed", dedup_key=key, channels=results)


def notify_agent_done(agent_name: str, summary: str, dry_run: bool = False,
                      feishu_group: str | None = None,
                      reply_to_message_id: str | None = None) -> dict:
    """agent 完成通知：发邮件(+Telegram+飞书 若配置)直达用户，绕过主控消息队列。

    主控消息队列瓶颈（680 enqueue 仅 313 dequeue=54% 丢失）致 SendMessage/
    task-notification 丢失率高。本函数直接调 send() 发邮件/TG/飞书到用户，不经过主控队列。
    飞书固定发到 agent_done 群（开发群，feishu_group 可显式覆盖）。

    去重：同一 agent 5 分钟(300s)内不重复发（dedup_key=agent_done_<name>），
    防 agent 反复 came to rest 多次完成通知轰炸。

    参数：
      agent_name: agent 名称（如 "notify-research"）
      summary: 完成结论摘要（纯文本，会转 HTML 发送）
      dry_run: True 只 print 不真发
      feishu_group: 飞书群 key 覆盖（默认 agent_done 开发群）

    返回 {"email": bool, "telegram": bool, "feishu": bool}
          （suppress 时额外含 "suppressed": True）。
    """
    dedup_key = f"agent_done_{agent_name}"
    dedup_window = 300  # 5 分钟内同一 agent 不重复发

    # 去重检查
    if not dry_run and check_dedup(dedup_key, dedup_window):
        print(f"[notify][agent-done] suppress {agent_name} 5min 内已发过", file=sys.stderr)
        return {"email": False, "telegram": False, "feishu": False, "suppressed": True}

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    subject = f"\U0001f916 agent {agent_name} 完成"
    body = f"""<div style="font-family: monospace; white-space: pre-wrap;">
<b>\U0001f916 Agent 完成通知</b>
时间：{now}
Agent：{agent_name}

结论摘要：
{summary}

---
本通知由 notify.py notify_agent_done() 直发，绕过主控消息队列。
</div>"""

    results = send(subject, body, dry_run=dry_run, from_prefix="[完成]",
                   feishu_group=feishu_group or "agent_done",
                   reply_to_message_id=reply_to_message_id,
                   ledger_tier="agent_done", ledger_key=dedup_key)

    # P1-1：发送成功才更新 dedup（失败不标记，下次可重发——避免偶发失败致该消息永久不发）
    if not dry_run and any(results.values()):
        update_dedup(dedup_key)

    return results


def _flock_ex_wait(fh, timeout_s: float = 10.0, label: str = "alert_digest") -> bool:
    """带超时上限的排他锁获取(LOCK_EX | LOCK_NB 轮询 + 短 sleep)。

    临界区内操作都是毫秒级(读小 JSON + 写回), 10s 超时只在真死锁/进程卡死时触发;
    超时 → 打 stderr 日志 + 返回 False(调用方 fail-open 直发, 不静默吞)。
    复用 fcntl.flock 同一套机制, 不造第二套锁。"""
    import fcntl as _fcntl
    import time as _time
    _deadline = _time.monotonic() + timeout_s
    while True:
        try:
            _fcntl.flock(fh, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
            return True
        except (BlockingIOError, OSError):
            if _time.monotonic() >= _deadline:
                print(f"[notify][digest] {label} 排他锁等待超时({timeout_s}s)→ fail-open 直发",
                      file=sys.stderr)
                return False
            _time.sleep(0.05)


def _append_jsonl(path: Path, rec: dict) -> bool:
    """jsonl 追加（flock 防并发交错；schedule_monitor 15min / monitor_72h 30min 错峰，
    同刻概率低但 flock 保险）。返回是否成功——defer_warning 靠它做「先 buffer 后状态」
    的事务序（codex007 F1：buffer 写失败绝不登记指纹状态，防后续同源被压制到窗过期）；
    失败只 print 不抛（分级降噪绝不反噬主告警链路）。"""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        import fcntl
        with open(path, "a", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
            fcntl.flock(f, fcntl.LOCK_UN)
        return True
    except Exception as e:  # noqa: BLE001
        print(f"[notify] jsonl 写入失败 {path.name}：{e}", file=sys.stderr)
        return False


def _read_jsonl(path: Path) -> list[dict]:
    """读 jsonl 全部行；文件不存在/解析失败返回 []（fail-open 不丢推送）。"""
    if not path.exists():
        return []
    out = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    except Exception as e:  # noqa: BLE001
        print(f"[notify] jsonl 读取失败 {path.name}：{e}", file=sys.stderr)
    return out


def _budget_today_count(cat: str) -> int:
    """类别当日「已直发(severe)」条数(单一事实源 = adr.ledger_day_direct_counts, 读 W1 台账)。

    B1(2026-10-13): 只数 tier=="critical" 行(severe 直发登记口径, notify.py L1210),
    notice/warning 行不吃 severe 额度。
    读不到/坏行 → 0(自然直发 = 现状, fail-open 宁多发不吞)。"""
    _repo = Path(os.environ.get("REPO") or REPO)
    return int(adr.ledger_day_direct_counts(_repo).get(cat, 0))


def _budget_today_keys(cat: str) -> set:
    """类别当日「已直发(severe)」的故障签名集合(B2「新签名必达」判据)。

    单一事实源同 _budget_today_count(同一台账 critical 行); 读不到 → 空集
    (⇒ 本条视为新签名 → 直发, fail-open 宁多发不吞)。"""
    _repo = Path(os.environ.get("REPO") or REPO)
    return set(adr.ledger_day_direct_keys(_repo).get(cat, ()))


def _budget_today_notice_count(cat: str) -> int:
    """类别当日「非 critical 直发(notice/warning)」条数(#264 件E; 独立台账口径)。

    与 _budget_today_count(只数 critical)**并行且隔离** ⇒ 两套额度互不挤占(不破 B1 修)。
    读不到/坏行 → 0(自然直发 = 现状, fail-open 宁多发不吞)。"""
    _repo = Path(os.environ.get("REPO") or REPO)
    _idx = adr.ledger_day_notice_index(_repo)
    return len(_idx.get(cat, ()))


def _budget_today_notice_keys(cat: str) -> set:
    """类别当日「非 critical 直发(notice/warning)」的签名集合(#264 件E 重复判据)。"""
    _repo = Path(os.environ.get("REPO") or REPO)
    return set(adr.ledger_day_notice_index(_repo).get(cat, ()))


def _budget_recent_direct_keys(tiers, days: int | None = None) -> set:
    """类别无关的「近 N 天已直发」签名集合(批次3-C, 单一实现 = adr.ledger_recent_direct_keys)。

    tiers 由调用方按「本门管哪套额度」指定(notice 门传 {"notice","warning"} —— critical 行
    不进本集合 ⇒「critical 永不吸收」结构性成立, 也不与 severe 额度互相挤占)。
    读不到/坏行 → 空集 ⇒ 条款视为新签名 ⇒ 直发(fail-open 宁多发不吞)。
    """
    _repo = Path(os.environ.get("REPO") or REPO)
    return adr.ledger_recent_direct_keys(_repo, days=days, tiers=tiers)


def _state_path(name: str) -> Path:
    """data/alerts/ 下状态文件路径(经 ALERTS_DIR 间接 ⇒ 测试 monkeypatch 生效)。"""
    return ALERTS_DIR / name


def _read_state_obj(path: Path) -> dict:
    """读 JSON 状态对象; 不存在/坏内容 → {}(fail-open: 状态读不到当「无历史」处理)。"""
    try:
        if not path.exists():
            return {}
        _o = json.loads(path.read_text(encoding="utf-8"))
        return _o if isinstance(_o, dict) else {}
    except Exception as e:  # noqa: BLE001
        print(f"[notify][state] 状态读取失败 {path.name}: {e}", file=sys.stderr)
        return {}


def _write_state_obj(path: Path, obj: dict) -> bool:
    """原子写 JSON 状态对象(tmp + os.replace); 失败只 print 不抛(best-effort)。"""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        _tmp = path.with_name(path.name + ".tmp")
        _tmp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
        _chmod_like_target(_tmp, path)  # P2-A 同类: 保持原文件权限
        os.replace(_tmp, path)
        return True
    except Exception as e:  # noqa: BLE001
        print(f"[notify][state] 状态写入失败 {path.name}: {e}", file=sys.stderr)
        return False


def _domain_state() -> dict:
    """读故障域状态(域 → last_seen/计数)。"""
    return _read_state_obj(_state_path(ALERT_DOMAIN_STATE_FILE_NAME))


def _commit_domain_state(domain: str, entry: dict) -> bool:
    """写回单域状态(读-改-写; 只覆盖该域键, 不动其他域)。"""
    _st = _domain_state()
    _st[domain] = entry
    return _write_state_obj(_state_path(ALERT_DOMAIN_STATE_FILE_NAME), _st)


def _rollover_seen() -> dict:
    """读「已被并入摘要的签名 → 最后并入日」记忆表(#264 件E rollover 层)。"""
    return _read_state_obj(_state_path(ALERT_DIGEST_SEEN_FILE_NAME))


def _commit_rollover_seen(sig: str, now=None) -> None:
    """登记签名已并入摘要(+ 裁剪过期项)。best-effort, 失败不影响发送。"""
    _now = now or datetime.now()
    try:
        _st = _rollover_seen()
        _st[str(sig)] = _now.strftime("%Y-%m-%d")
        _write_state_obj(_state_path(ALERT_DIGEST_SEEN_FILE_NAME),
                         adr.rollover_prune(_st, _now))
    except Exception as e:  # noqa: BLE001
        print(f"[notify][state] rollover 记忆写入失败: {e}", file=sys.stderr)


def _digest_chain_available() -> tuple[bool, str]:
    """摘要链路是否可用（告警降噪批次3-B 的 fail-open 判据，单一实现防两份漂移）。

    不可用的两种显式状态：`ALERT_DIGEST_DISABLE=1`（摘要 flush 全停）与
    `ALERT_BUDGET_DISABLE=1`（预算/吸收总开关）。返回 (可用?, 不可用原因)。
    append 失败由调用方各自按返回值 fail-open，不在本函数内探测。
    """
    if os.environ.get("ALERT_DIGEST_DISABLE") == "1":
        return False, "ALERT_DIGEST_DISABLE=1"
    if os.environ.get("ALERT_BUDGET_DISABLE") == "1":
        return False, "ALERT_BUDGET_DISABLE=1"
    return True, ""


def _atomic_write_digest(entries: list[dict], bad_lines: list[str]) -> None:
    """原子替换 ALERT_DIGEST_FILE: 临时文件 + fsync + os.replace。

    F03-R1(2026-11-04) 根治版写路径。**调用方必须已持有 ALERT_DIGEST_LOCK_FILE
    侧车锁**(它是为「文件会被 replace 换 inode」这种情况准备的稳定锁, 不依赖数据
    文件 inode)。原文件在 os.replace 成功之前一个字节都不动 ⇒ 「部分写入」「ENOSPC」
    「fsync 失败」「replace 失败」四种情况下原文件**必然完好**, 不需要「恢复原字节」
    这一步(结构上消除 Codex 开放边界)。

    临时文件建在同一目录(保证 os.replace 同文件系统原子)。失败时 best-effort 删除
    残留 .tmp, **不吞原始异常**(向上抛, 由调用方按语义决定返回值)。

    旧取舍(已废弃): 原来用 seek/write/truncate 原地重写, 担心 tmp+rename 换 inode
    会撕裂「以数据文件 inode 为锁」的契约。改用侧车锁后该担心不成立——所有写方都
    抢同一把 ALERT_DIGEST_LOCK_FILE, 数据文件 inode 谁换都行, 旧 inode 的持有者
    早就因为拿不到侧车锁而阻塞, 不会在旧 inode 上交错写。
    """
    _path = ALERT_DIGEST_FILE
    _path.parent.mkdir(parents=True, exist_ok=True)
    _tmp = _path.with_name(f"{_path.name}.tmp.{os.getpid()}.{time.time_ns()}")
    # P2-A(2026-11-05): os.replace 用 tmp 的 inode/权限替换原文件, umask 022 下 tmp 建出
    # 0644, 会把原文件显式设的 0600 等权限换掉。替换前若目标已存在, 取原 mode 对已打开
    # tmp fd 做 fchmod(在 fsync 前生效), replace 后权限逐位保持; 目标不存在时保持新文件
    # 默认行为(0644, 与改前一致, 不擅自改 0600)。所有权同用户不需处理。
    _keep_mode = None
    try:
        _keep_mode = os.stat(_path).st_mode & 0o7777
    except FileNotFoundError:
        _keep_mode = None  # 目标不存在 → 新文件走默认 umask, 不改
    try:
        with open(_tmp, "wb") as f:
            for e in entries:
                f.write(json.dumps(e, ensure_ascii=False).encode("utf-8") + b"\n")
            for ln in bad_lines:
                f.write(ln.encode("utf-8", errors="replace") + b"\n")
            f.flush()
            if _keep_mode is not None:
                os.fchmod(f.fileno(), _keep_mode)
            os.fsync(f.fileno())
        os.replace(_tmp, _path)
    except Exception:
        # best-effort 清理残留 tmp; 不吞原始异常
        try:
            if _tmp.exists():
                _tmp.unlink()
        except Exception:  # noqa: BLE001
            pass
        raise


def _absorb_to_digest(subject: str, body: str, *, key: str | None, category: str,
                      source: str | None = None,
                      from_prefix: str | None = None,
                      reason: str = "over_budget",
                      domain: str | None = None,
                      mark_seen: bool = False,
                      bump_hits: bool = False, ops_event_refs=None) -> bool:
    """把「不即时直发」的告警并入当日摘要 buffer(幂等: 同日同 key 只 1 行)。

    返回 True=已并入(或当日同 key 已在 buffer, 幂等命中); False=append 失败
    (调用方 fail-open 落直发, 宁多发不吞, 与 warning defer 的「先 buffer 后状态」取舍一致)。

    F03-R1(2026-11-04) 失败语义(与 Codex 验收矩阵一致):
      - 新条目追加失败 ⇒ return False(调用方 fail-open 直发); 原有记录逐字节未变。
      - 既有条目只更新 hits 失败 ⇒ return True(保持「已并入」语义, 零渠道外发),
        stderr 打一行明确标记; mark_seen 等后续逻辑照旧。
      - 读失败 / 侧车锁等待超时 ⇒ return False(无法证明幂等时宁可直接发, 不吞)。
    写路径 = _atomic_write_digest(临时文件+fsync+os.replace 原子替换), 原文件在 replace
    成功前一字节不动 ⇒ 部分写入/ENOSPC/fsync/replace 任一失败原文件都必然完好。
    条目字段与 defer_warning 同构(ts/rid 供 _stable_rid 精确清理; body 截
    DIGEST_ENTRY_BODY_LIMIT=3000)。**汇聚类多明细正文不要直接塞本函数**——先用
    `_absorb_split_to_digest` 按行拆段, 否则明细尾部会被本函数截掉(§23.10 内容保真)。

    #264(2026-10-15)新增参数(全部**默认值 = 老行为**, L2 既有调用方逐字节不变):
      reason     并入原因标记(域聚合 domain_inhibited / 非 critical 重复 notice_over_budget
                 / 跨日 rollover_digested / 缺省 over_budget = L2 超预算)
      domain     故障域(域聚合条目用; 摘要按域分段 + 「涉及 N 个来源脚本」)
      mark_seen  并入后登记 rollover 记忆表(仅件E 非 critical 路径开; 默认关 ⇒ 不产生额外状态文件)
      bump_hits  幂等命中时把该行 hits+1 并记最近时刻(而非静默 no-op)⇒ 摘要里可见
                 「同一签名被并了 N 次(最近 HH:MM)」, 不丢「合并了多少条」的计数事实。
                 #253-d2(2026-10-17): **全部调用点均传 True**(L2 超预算 / 域 / 非 critical
                 重复 / 恢复留痕 / CLI 直并)⇒ 任何「同日第二次同形事件」都留痕, 不再有
                 被幂等静默吞掉的路径(原仅件E 路径传, L2/CLI 缺 ⇒ #253 trade-sim 场景无痕)。
    """
    # F03-R1(2026-11-04): 读-判-算-原子替换 全程在 ALERT_DIGEST_LOCK_FILE 侧车锁
    # 临界区内完成。原 F03 在数据文件 rb+ 句柄上 LOCK_EX 原地重写(seek/write/truncate),
    # 有两个硬伤: ① 写到一半失败时原文件可能已被 truncate/写脏, 无恢复步骤; ② 与
    # flush_digest 的侧车锁是两套互斥机制(两条写路径两把锁 = 本次根治对象)。
    # 现统一到侧车锁 + _atomic_write_digest(tmp+fsync+os.replace): 原文件在 replace
    # 成功前一字节不动, 部分写入/ENOSPC/fsync/replace 任一失败原文件都必然完好。
    if ops_event_refs is not None:
        ops_event_refs = _ops_refs(ops_event_refs)
        key = "ops|" + hashlib.sha256(json.dumps([ops_event_refs[0][k] for k in ("key", "event_id", "phase")]).encode()).hexdigest()
    import fcntl
    _now = datetime.now()
    _day = _now.strftime("%Y-%m-%d")
    _k = _ledger_key_of(subject, key)
    try:
        ALERT_DIGEST_LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(ALERT_DIGEST_LOCK_FILE, "a+") as lock_f:
            if not _flock_ex_wait(lock_f, label="alert_digest_absorb"):
                print(f"[notify][digest] 侧车锁等待超时→ fail-open 直发(key={_k})",
                      file=sys.stderr)
                return False  # 锁等待超时 → fail-open 直发, 不吞
            try:
                # 读源(不存在→空)
                try:
                    _raw = ALERT_DIGEST_FILE.read_bytes() if ALERT_DIGEST_FILE.exists() else b""
                except OSError as re_:
                    print(f"[notify][digest] buffer 读取失败(转直发): {re_}",
                          file=sys.stderr)
                    return False
                _entries, _bad = _parse_buffer_lines(_raw)
                _found = False
                for _e in _entries:
                    if str(_e.get("day")) == _day and str(_e.get("key")) == _k:
                        _found = True
                        if bump_hits:
                            _e["hits"] = int(_e.get("hits") or 1) + 1
                            _e["hits_ts"] = _now.strftime("%Y-%m-%d %H:%M:%S")
                        break
                _is_new = not _found
                if _is_new:
                    _rec = {
                        "ts": _now.strftime("%Y-%m-%d %H:%M:%S"),
                        "rid": f"d{time.time_ns()}",
                        "day": _day,
                        "key": _k,
                        "category": category,
                        "subject": re.sub(r"\s+", " ", str(subject)).strip()[:200],
                        "body": str(body) if ops_event_refs else str(body)[:DIGEST_ENTRY_BODY_LIMIT],
                        "from_prefix": from_prefix,
                        "source": source or os.environ.get("NOTIFY_SOURCE") or "notify.py",
                        "reason": reason,
                        "hits": 1,
                    }
                    if ops_event_refs is not None:
                        _rec["ops_event_refs"] = ops_event_refs
                    if domain:
                        _rec["domain"] = domain
                    _entries.append(_rec)
                # 原子替换; 原文件在 replace 成功前一字节不动
                try:
                    _atomic_write_digest(_entries, _bad)
                except Exception as we:
                    # 写失败: 原文件必然完好(原子替换语义), 按条目新旧分流返回值
                    if _is_new:
                        # 新条目追加失败 → fail-open 直发(调用方直发, 宁多不吞)
                        print(f"[notify][digest] 新条目写入失败(原文件未改,转直发): {we}",
                              file=sys.stderr)
                        return False
                    # 既有条目 hits 更新失败 → 保持「已并入」语义, 零渠道外发
                    print(f"[notify][digest] 计数写回失败(原文件未改,已并入,hits 未累加): {we}",
                          file=sys.stderr)
                    if mark_seen:
                        _commit_rollover_seen(_k, _now)
                    return True
            finally:
                fcntl.flock(lock_f, fcntl.LOCK_UN)
        if mark_seen:
            _commit_rollover_seen(_k, _now)
        return True
    except Exception as e:  # noqa: BLE001
        print(f"[notify][digest] 并入异常(转直发)：{e}", file=sys.stderr)
        return False


# 明细里认作「排版标签」的 HTML 元素(去掉标签本身, 保留文字)。**白名单制**:
# 不在表里的尖括号内容原样保留 —— 告警正文里 `<kw>` / `<YYYYMMDD>` / `<path>` 这类
# 是**业务占位符/关键词**, 不能当标签吃掉(§23.10 内容保真, 实测踩过: 关键词<kw00> 被删)。
_HTML_LAYOUT_TAGS = (
    "b", "i", "u", "s", "strong", "em", "span", "div", "p", "a", "code", "pre",
    "table", "thead", "tbody", "tfoot", "tr", "td", "th", "ul", "ol", "li",
    "font", "small", "big", "blockquote", "section", "article", "header", "footer",
)
_HTML_LAYOUT_TAG_RE = re.compile(
    r"</?(?:" + "|".join(_HTML_LAYOUT_TAGS) + r")(?:\s[^<>]*)?/?>", re.IGNORECASE)


def _split_body_lines(body) -> list[str]:
    """把告警正文拆成「一行一条」的纯文本明细(`<br>`/`<hr>` 当换行, 排版标签去掉)。

    HTML 实体还原(生产方对明细里的 < > 已做过转义)。空行丢弃。
    **不截断条数、不加省略号** —— 内容保真 §23.10(20 条明细必须逐条可见)。
    """
    txt = re.sub(r"<hr\s*/?>", "\n", str(body or ""), flags=re.IGNORECASE)
    txt = re.sub(r"<br\s*/?>", "\n", txt, flags=re.IGNORECASE)
    txt = _HTML_LAYOUT_TAG_RE.sub(" ", txt)
    txt = html.unescape(txt)
    out: list[str] = []
    for part in txt.split("\n"):
        line = re.sub(r"\s+", " ", part).strip()
        if line:
            out.append(line)
    return out


def _absorb_split_to_digest(subject: str, body: str, *, key: str | None, category: str,
                            reason: str, from_prefix: str | None = None,
                            source: str | None = None) -> bool:
    """把**可能很长**的正文按行拆段并入当日摘要(每段 ≤ DIGEST_ENTRY_BODY_LIMIT)。

    用途 = 汇聚类正文(warning 聚合批 / 恢复批, 可能 20+ 条明细)。§23.10 内容保真:
    超长只许「拆条/分段落」,**不许截断、省略号、「等 N 条」**; 每段是独立摘要条目
    (key = `<key>#<段号>`), 明细一条不少, 且同批重试自动幂等(同段 key 命中即不重复写,
    但按 #253-d2 传 `bump_hits=True` ⇒ 同日同段再吸收会 hits+1 并记最近时刻, 不静默吞)。

    返回 True = 全部并入(含幂等命中); False = 任一段 append 失败, 或**单行本身超上限**
    (无法再按行拆) ⇒ 调用方 fail-open 直发全文, 绝不截断。极端下(前几段已写、后面失败)
    直发内容会与已并入段重复 —— 宁重复不丢(与既有 fail-open 取舍一致)。
    """
    lines = _split_body_lines(body)
    if not lines:
        lines = [re.sub(r"\s+", " ", str(subject or "")).strip() or "-"]
    parts: list[str] = []
    cur: list[str] = []
    cur_len = 0
    for ln in lines:
        if len(ln) > DIGEST_ENTRY_BODY_LIMIT:
            return False  # 单行超上限: 不能再拆 ⇒ 交给调用方直发全文
        if cur and cur_len + len(ln) + 1 > DIGEST_ENTRY_BODY_LIMIT:
            parts.append("\n".join(cur))
            cur, cur_len = [], 0
        cur.append(ln)
        cur_len += len(ln) + 1
    if cur:
        parts.append("\n".join(cur))
    _base = _ledger_key_of(subject, key)
    for _i, _part in enumerate(parts):
        if not _absorb_to_digest(subject if len(parts) == 1 else f"{subject} [{_i + 1}/{len(parts)}]",
                                 _part, key=f"{_base}#{_i}", category=category,
                                 source=source, from_prefix=from_prefix, reason=reason,
                                 # 2026-10-28 审查返工: 本处曾漏传, 违反 #253-d2「全部调用点
                                 # 均传 True」不变式 ⇒ 同日同组同正文第二次吸收被幂等静默吞掉
                                 # (摘要只显示 x1、无最近时刻)。补上后同段重试照旧幂等, 但留痕。
                                 bump_hits=True):
            print(f"[notify][digest] 拆段并入失败(第 {_i + 1}/{len(parts)} 段) → 调用方直发全量",
                  file=sys.stderr)
            return False
    return True


def _bump_digest_hits(key: str, day: str, rid: str = "") -> bool:
    """幂等命中时给当日同 key 的摘要条目 hits+1 并记「最近一次并入时刻」。

    注: F03(2026-11-04)后本函数已被 _absorb_to_digest 内联取代(原子临界区内直接
    bump hits), 当前无调用方(grep 确认零引用, 仅 docstring/注释提及); 保留并同步
    改写为同一原子口径, 以免日后有人独立调用时踩到旧的「原地重写」地雷。

    目的(#264 件E「被合并 N 条」可核 / #253-d2「同日第二次同形事件留痕」):
    同签名重复并入时不静默 no-op, 计数 + **最近时刻**(hits_ts)留在条目上, 摘要正文
    渲染成 `xN(最近 HH:MM)`(仍 1 行, 不新增条目 = 不破坏摘要收敛)。
    旧行无 hits/hits_ts 字段按 1 计(hits_ts 缺则渲染不带时刻)。
    失败 → 不改文件(返回 False, 调用方仍当「已并入」)。

    写入方式 F03-R1(2026-11-04) 根治: 在 ALERT_DIGEST_LOCK_FILE 侧车锁临界区内
    _atomic_write_digest(tmp+fsync+os.replace)。旧「原地重写」取舍已废弃——原担心
    tmp+rename 换 inode 会撕裂「以数据文件 inode 为锁」的契约, 但改用侧车锁后该
    担心不成立(所有写方抢同一把侧车锁, 数据文件 inode 谁换都行)。
    """
    import fcntl
    try:
        _now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        ALERT_DIGEST_LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(ALERT_DIGEST_LOCK_FILE, "a+") as lock_f:
            if not _flock_ex_wait(lock_f, label="alert_digest_bump"):
                print("[notify][digest] 侧车锁等待超时(hits 累加放弃, 不影响并入)",
                      file=sys.stderr)
                return False
            try:
                try:
                    _raw = ALERT_DIGEST_FILE.read_bytes() if ALERT_DIGEST_FILE.exists() else b""
                except OSError as re_:
                    print(f"[notify][digest] hits 读取失败(不影响并入): {re_}",
                          file=sys.stderr)
                    return False
                _cur, _bad = _parse_buffer_lines(_raw)
                _touched = False
                for _e in _cur:
                    if (str(_e.get("day")) == day and str(_e.get("key")) == key
                            and (not rid or str(_e.get("rid") or "") == rid)):
                        _e["hits"] = int(_e.get("hits") or 1) + 1
                        _e["hits_ts"] = _now
                        _touched = True
                if not _touched:
                    return False
                _atomic_write_digest(_cur, _bad)
            finally:
                fcntl.flock(lock_f, fcntl.LOCK_UN)
        return True
    except Exception as e:  # noqa: BLE001
        print(f"[notify][digest] hits 累加失败(不影响并入): {e}", file=sys.stderr)
        return False


def log_info(subject: str, detail: str = "", dry_run: bool = False) -> bool:
    """info 级：只记 dashboard（data/alerts/info_log.jsonl），不推送任何渠道。

    用途：单次瞬时抖动自愈 / acknowledged 窗口内的重复提醒。供排查与页面展示；
    文件增长控制：>2000 行时截断保留最近 1000 行（dashboard 是滚动日志非审计账本）。

    #229（2026-10-11）：dry_run=True 在函数最前短路返回，**绝不写 info_log.jsonl**——
    与 #184 write_alert 同口径（唯一写入函数内单点守卫 §6.5）。此前 send_tiered 的 info
    分支未透传 dry_run，CLI `--tier info --dry-run` 仍真落 dashboard，与 --dry-run
    「不真发/不落盘」契约相悖。返回 False 表示未落盘（供 _tier_send_ok 判 info_logged）。
    """
    if dry_run:
        print(f"[notify][dry-run] log_info 跳过写 {INFO_LOG_FILE}"
              f"（subject={subject}）", file=sys.stderr)
        return False
    rec = {"ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "subject": subject}
    if detail:
        rec["detail"] = str(detail)[:500]
    _append_jsonl(INFO_LOG_FILE, rec)
    # 截断防无限增长（best-effort）
    try:
        lines = INFO_LOG_FILE.read_text(encoding="utf-8").splitlines()
        if len(lines) > 2000:
            INFO_LOG_FILE.write_text(
                "\n".join(lines[-1000:]) + "\n", encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    print(f"[notify][info] 记 dashboard 不推送：{subject}", file=sys.stderr)
    return True


# 标识/计量数字分离（codex007 F6 平衡实现）：连续词字符段（字母数字及 _ . - / + 连接符）
# 按段处理——字母开头的混合 token（sh510300/sz159915/host12/v2.3.1/worker-7）视为
# 「身份标识」整体保留，防不同标的/实例的告警互相吞；其余段的数字（纯数字时间戳/
# pid/计数/百分比/错误码、117min 这类「数字+单位」）视为「计量值」归一为 #。
_FP_TOKEN_RE = re.compile(r"[A-Za-z0-9_./+\-]+")


def _norm_fp_text(s: str) -> str:
    """指纹归一化：标识 token 保留 + 计量数字→# + 空白压缩。

    口径取舍（docs/feishu-aggregate-spam-rootcause-20260826.md §5-B1 + codex007 F6）：
    仅差计量数字（耗时 117min vs 200min、错误码 10001011 vs 10001012、pid 序号）视为
    同源——这类重复是降噪主目标；仅差身份标识（ETF 代码 sh510300 vs sz159915、
    worker-3 vs worker-7）判异源不吞——代价是此类重复不去重（可见 [本批N条合并] 与
    翻倍/critical 穿透兜底真恶化）。body 不参与指纹（U1 教训：同源 body 微调常见）。"""
    def _norm_seg(m):
        seg = m.group(0)
        if seg[0].isalpha() and any(c.isdigit() for c in seg):
            return seg  # 字母开头的混合 token = 身份标识，保留原样
        return re.sub(r"\d+", "#", seg)  # 其余段数字 = 计量值，归一

    s = _FP_TOKEN_RE.sub(_norm_seg, str(s))
    return re.sub(r"\s+", " ", s).strip()


def warning_fingerprint(subject: str, body: str = "") -> str:
    """同源告警指纹：归一化 subject（数字→# + 空白压缩）后 md5 前 16 位。

    body 不参与指纹（2026-08-26 U1 测试揪出的口径修正）：同源告警的 body 细节每次
    常变（计数值/措辞微调，如「覆盖率持续不足」vs「覆盖率仍不足」），掺入会把同源
    误判为新源致去重失效；subject 才是调用方的结构化稳定键（{task} {keyword} 模板）。
    body 差异的信息不丢——flush 显示取最新一条 body，频次以 [第N次] 标注保留，
    真恶化由翻倍/critical 穿透硬门槛兜底（宁多发不吞）。body 参数保留仅为签名兼容。"""
    norm = _norm_fp_text(subject)[:200]
    return hashlib.md5(norm.encode("utf-8", errors="replace")).hexdigest()[:16]


def _load_warning_dedup_state() -> dict:
    """读指纹状态文件；不存在/坏 JSON/结构非法 → 当空状态重建（损坏容错 fail-open，
    最坏后果=少计一次 repeat 多发一封，方向宁多发不吞告警）。"""
    try:
        if not WARNING_DEDUP_STATE_FILE.exists():
            return {}
        with open(WARNING_DEDUP_STATE_FILE, encoding="utf-8") as f:
            state = json.load(f)
        return state if isinstance(state, dict) else {}
    except Exception as e:  # noqa: BLE001
        print(f"[notify][dedup] 状态文件读取失败（当空重建）：{e}", file=sys.stderr)
        return {}


def _save_warning_dedup_state(state: dict) -> bool:
    """原子+durable 写指纹状态文件：tmp 落盘 fsync 后 os.replace（防读到半 JSON，
    且 replace 前内容已持久化——codex009 P4④兑现 durable 承诺）；replace 后 best-effort
    fsync 目录（macOS/Linux 尽力保证 rename 本身可见，失败不致命：最坏少快照=多发）。
    返回是否成功——调用方按场景决定失败策略：defer 计数丢失=下次多发一封（fail-open
    可接受）；flush 快照失败必须显式处理（codex007 F3：基线未落盘则保留 due 条目重发，
    不当作已对齐）。"""
    import os as _os
    import tempfile as _tf
    try:
        WARNING_DEDUP_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_path = _tf.mkstemp(dir=str(WARNING_DEDUP_STATE_FILE.parent),
                                   suffix=".tmp")
        try:
            with _os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False, indent=2)
                f.flush()
                _os.fsync(f.fileno())  # P4④：tmp 内容落盘后才 rename，snapshot_ok≈durable
            _chmod_like_target(tmp_path, WARNING_DEDUP_STATE_FILE)  # P2-A 同类: mkstemp 0600 反向收紧 → 保持原权限
            _os.replace(tmp_path, WARNING_DEDUP_STATE_FILE)
            try:  # 目录 fsync best-effort（Windows 无此语义，本项目 macOS/Linux）
                dfd = _os.open(str(WARNING_DEDUP_STATE_FILE.parent), _os.O_RDONLY)
                try:
                    _os.fsync(dfd)
                finally:
                    _os.close(dfd)
            except OSError:
                pass
        finally:
            if _os.path.exists(tmp_path):
                _os.unlink(tmp_path)
        return True
    except Exception as e:  # noqa: BLE001
        print(f"[notify][dedup] 状态文件写入失败：{e}", file=sys.stderr)
        return False


from contextlib import contextmanager


@contextmanager
def _dedup_state_lock():
    """指纹状态专用短锁（codex007 F2）：包住所有 load-modify-save 周期串行化生产方
    （defer/恢复清零）与 flush 快照，防丢更新。锁获取失败 fail-open 无锁继续
    （退化为旧并发行为=可能少计一次，方向宁多发不吞；绝不因锁问题阻塞告警链路）。"""
    import fcntl
    f = None
    try:
        WARNING_DEDUP_LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
        f = open(WARNING_DEDUP_LOCK_FILE, "a+")
        fcntl.flock(f, fcntl.LOCK_EX)
    except OSError as e:
        print(f"[notify][dedup] 状态锁获取失败（无锁继续，fail-open）：{e}",
              file=sys.stderr)
        if f is not None:
            try:
                f.close()
            except OSError:
                pass
        f = None
    try:
        yield
    finally:
        if f is not None:
            try:
                import fcntl as _fcntl
                _fcntl.flock(f, fcntl.LOCK_UN)
                f.close()
            except OSError:
                pass


def _gc_warning_dedup_state(state: dict, now: datetime) -> bool:
    """清理过期窗口条目（固定窗：window_start + WARNING_DEDUP_WINDOW 过期即删，
    下次同源触发从第 1 次重新计——持续告警最多每 4h 可见一封，永不永久静默）。
    就地修改，返回是否删过条目。坏结构条目一并清除。"""
    deadline = now.timestamp() - WARNING_DEDUP_WINDOW
    changed = False
    for fp in list(state.keys()):
        rec = state.get(fp)
        if not isinstance(rec, dict):
            del state[fp]
            changed = True
            continue
        try:
            ws = datetime.strptime(str(rec.get("window_start") or rec.get("first_seen") or ""),
                                   "%Y-%m-%d %H:%M:%S").timestamp()
        except ValueError:
            ws = 0  # 时间戳坏 → 视为早已过期清掉（重建成本≈一封多发，fail-open）
        if ws < deadline:
            del state[fp]
            changed = True
    return changed


def _dedup_window_active(rec: dict, now: datetime) -> bool:
    """该指纹的静默窗口是否仍活跃（未过期）。"""
    try:
        ws = datetime.strptime(str(rec.get("window_start") or rec.get("first_seen") or ""),
                               "%Y-%m-%d %H:%M:%S")
        return (now - ws).total_seconds() < WARNING_DEDUP_WINDOW
    except ValueError:
        return False


# 恢复类消息前缀（B3）：兼容 schedule_monitor 的 [恢复] 与 monitor_72h 的 [72h恢复]
# （举一反三：两处恢复邮件模板前缀不同，只匹配字面 [恢复] 会漏掉 72h 链路的清零）
_RECOVERY_PREFIX_RE = re.compile(r"^\[\s*(?:\d+h)?\s*恢复\s*\]")
# 恢复 subject 尾部时间戳（两个监控模板均为「{task} {keyword} {MM-DD HH:MM}」形态），
# 归一化前剥掉：日期「08-26」+可选时间「 15:00(:30)」。防「恢复核心词尾部残留计量段
# （#-# #:）」导致与告警侧 norm_subject 的包含关系错位（codex007 F5）。
# 只在恢复清零路径使用（非指纹主路径），误剥最坏=核心词变短→由 ≥6 字符门槛兜底。
_TRAILING_TS_RE = re.compile(
    r"\s+\d{1,2}[-/.]\d{1,2}(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?\s*$"
)


def _recovery_core_texts(subject: str, body: str = "") -> list[str]:
    """从恢复消息提取待清零的同源核心词列表（归一化后）。

    来源两路：①subject 去 [恢复]/[72h恢复] 前缀+剥尾部时间戳；②body 逐条明细
    （聚合恢复场景：schedule_monitor/monitor_72h 的多恢复模板 subject 是泛化的
    「N项异常恢复」，单条明细在各 body 行 `[恢复] {task} ... 已消失`——逐行枚举
    才能精确清掉每个源的指纹，堵 codex007 F5 的 aggregate gap）。"""
    cores: list[str] = []

    def _push(txt: str) -> None:
        t = _RECOVERY_PREFIX_RE.sub("", txt.strip(), count=1)
        t = _TRAILING_TS_RE.sub("", t).strip()
        if t:
            cores.append(_norm_fp_text(t))

    subj_txt = _RECOVERY_PREFIX_RE.sub("", str(subject), count=1)
    subj_txt = _TRAILING_TS_RE.sub("", subj_txt).strip()
    if subj_txt:
        cores.append(_norm_fp_text(subj_txt))
    # 聚合恢复的 body 是 <br> 分隔 HTML，剥标签后逐行找恢复明细
    for part in re.split(r"<br\s*/?>", str(body or ""), flags=re.IGNORECASE):
        plain = re.sub(r"<[^>]+>", "", part)
        if "已消失" in plain or _RECOVERY_PREFIX_RE.match(plain.strip()):
            _push(plain.replace("已消失", "", 1))
    return cores


def _fp_matches(core: str, ns: str) -> bool:
    """收严后的同源判定（codex007 F5）：去掉旧的「公共前缀 ≥12 字符」宽松规则
    （会误清仅共享长前缀的不同告警），只认全串包含关系 + 最短长度门槛。"""
    if not core or not ns or min(len(core), len(ns)) < 6:
        return False
    return ns == core or ns.startswith(core) or core.startswith(ns)


def clear_warning_dedup_for_recovery(subject: str, body: str = "") -> list[str]:
    """B3 恢复即静默清零：恢复类消息到达时清除对应指纹状态，下次同源再触发从第 1 次
    重新计（与既有 [恢复] 语义闭环，防「恢复→复发却被旧窗口压制」）。

    匹配规则（codex007 F5 收严）：候选核心词来自 subject（去恢复前缀+剥尾部时间戳）
    与 body 明细行（聚合恢复逐条枚举）；对状态中各 norm_subject 只认**全串包含关系**
    （相等/一方以另一方开头），最短 ≥6 归一化字符——不再用宽松公共前缀，误清面收敛到
    「语义确为同一告警源」的包含关系。漏匹配最坏=该源旧窗走完自然过期（多发一封，
    fail-open 方向安全）。dry_run 下调用方不进入本函数（F4）。
    并发语义（codex009 P1②）：整个 load-modify-save 包进 dedup 锁——与 flush 快照/
    defer 登记互斥，消灭「恢复删完、flush 旧快照写回复活」「恢复慢保存覆盖 defer 新计数」
    两类交错。已知边界（诚实标注，成本取舍=不上 tombstone/版本号）：若恢复消息到达时
    buffer 里还有该指纹恢复前已入队、即将随本批发出的条目，flush 会照发并把快照写回
    （该批告警确实发生过，发出合理）；此后复发在该 4h 窗内可能被压到翻倍穿透或窗过期。
    触发条件窄（恢复须与前批发送几乎同时+立即复发），方向=fail-open 多发不吞；
    若实战出现「恢复后仍被压制」反馈，再评估 tombstone 最小实现。
    返回被清除的指纹列表（供测试与日志）。"""
    cores = _recovery_core_texts(subject, body)
    if not cores:
        return []
    hit: list[str] = []
    try:
        with _dedup_state_lock():
            # codex009 P1②：读改写全程持锁，与 flush 快照（同锁）互斥，无交错复活窗口
            state = _load_warning_dedup_state()
            for fp, rec in list(state.items()):
                if not isinstance(rec, dict):
                    continue
                ns = str(rec.get("norm_subject", ""))
                if any(_fp_matches(c, ns) for c in cores):
                    del state[fp]
                    hit.append(fp)
            if hit:
                _save_warning_dedup_state(state)
    except Exception as e:  # noqa: BLE001
        print(f"[notify][dedup] 恢复清零异常（不影响发送，最坏多发一封）：{e}",
              file=sys.stderr)
        return []
    if hit:
        print(f"[notify][dedup] 恢复清零 {len(hit)} 条指纹状态：{hit}", file=sys.stderr)
    return hit


def defer_warning(subject: str, body: str, from_prefix: str | None = None,
                  dry_run: bool = False, ops_event_refs=None) -> str:
    """warning 级：写入聚合 buffer（warning_buffer.jsonl），等 flush_warning_batch 批发。

    不直接推送——由 schedule_monitor/monitor_72h 每轮尾部调 flush_warning_batch()，
    满 WARNING_BATCH_WINDOW(30min) 的条目聚合成一封发出（高概率自愈类延迟可达用户可接受，
    换取瞬时抖动不轰炸）。每条记录带唯一 rid（flush 清理按 ID 精确移除，2026-08-26 B1）。

    B1 同源指纹降噪（2026-08-26）：入队前算归一化指纹，WARNING_DEDUP_WINDOW(4h) 固定窗内
    同指纹已在 buffer/近期已发 → 不再入队，只把状态文件里该指纹 repeat_count+1（flush 发送
    时合并显示「[第N次]」，频次信息不丢）。穿透硬门槛（降噪绝不吞真告警）：
      ①翻倍穿透：上次随聚合通知后新增 repeat 达 max(2, 2×通知量) → 本条照常入队；
      ②critical 升级走 send_tiered critical 分支直发，不经本函数，天然绕过去重。

    可靠性序（codex007 F1/F2 + codex009 P1① 修复，2026-08-26）：
      · 「去重判定 + buffer 追加 + 状态登记」整体包进**同一个 dedup 临界区**原子完成
        （codex009 P1①：旧两段式在首条登记前释放锁，N 进程并发同指纹会同时判「需入队」
        各写一条 buffer（TOCTO），U11 偶发失败的根因）。事务方向不变=只有 buffer 追加
        成功才落状态；追加失败绝不登记（否则一次瞬时写失败制造「无代表条目的 4h 静默窗」，
        当前+后续同源全被压制到窗过期）。方向=宁可重复尝试入队，绝不静默压制。
      · 全局锁序单向：WARNING_FLUSH_LOCK_FILE → dedup 锁 → buffer flock（详见
        WARNING_DEDUP_LOCK_FILE 常量注释）；锁获取失败 fail-open 无锁继续（退化为可能
        少计一次，方向多发，绝不因锁问题阻塞告警链路）。
    指纹/状态异常一律 fail-open 直接入队（宁可多发不吞告警）。返回三态字符串
    （见下 dry_run 段），既有调用方不消费返回值（全 truthy 兼容）；send_tiered
    warning 分支消费它决定是否占 dedup 窗。

    dry_run=True（#132 复审 C-2 修复，2026-10-01）：不写 buffer、不落 dedup 状态、
    不外发，仅模拟走一遍——放函数最前短路，确保 dry-run 绝不触碰任何状态文件
    （P2④ 同口径：dry_run 全路径只读）。

    #132 复审 2 P0 修复（2026-10-01）：返回**可区分三态字符串**（全部 truthy，
    兼容既有 assertTrue 断言与「方向宁多发」fail-open 精神），调用方据此判断
    是否允许占窗：
      "enqueued"      = buffer 追加成功（真入队，flush 有保证送达路径）
      "suppressed"    = 内部指纹 4h 窗命中（真抑制，消息本就不该再发）
      "append_failed" = buffer 追加失败（未入队、未登记状态，调用方**不得**占窗，
                        下轮同源继续尝试）
      "dry_run"       = dry_run 短路（不写 buffer/状态/外发，仅模拟）
    关键：只有「真入队 / 真抑制」才是真已处理，才允许 update_dedup 占窗；
    「追加失败」绝不占窗——否则 buffer 写失败也假成功占窗，check_dedup 在
    send_tiered 之前拦截下轮重试，真告警被静默吞（#123 R4 同款翻版，本函数与其
    内部 4h 指纹窗是两套独立窗，勿混为一谈）。
    """
    if ops_event_refs is not None:
        return _ops_defer_warning(subject, body, ops_event_refs, from_prefix, dry_run)
    if dry_run:
        print(f"[notify][warning][dry-run] 模拟入聚合 buffer（不写盘）：{subject}",
              file=sys.stderr)
        return "dry_run"
    now = datetime.now()
    fp = ""
    try:
        fp = warning_fingerprint(subject, body)
    except Exception as e:  # noqa: BLE001
        print(f"[notify][dedup] 指纹计算失败（跳过去重直接入队）：{e}", file=sys.stderr)
    payload = {
        "ts": now.strftime("%Y-%m-%d %H:%M:%S"),
        "rid": f"{time.time_ns()}-{id(body):x}-{abs(hash((subject, body))) % 10**10}",
        "fp": fp,
        "subject": subject,
        "body": str(body)[:3000],
        "from_prefix": from_prefix or "[告警·聚合]",
    }
    if not fp:
        # 指纹不可用：跳过去重直接入队（fail-open 宁多发）
        if _append_jsonl(WARNING_BUFFER_FILE, payload):
            print(f"[notify][warning] 入聚合 buffer（30min 批发）：{subject}", file=sys.stderr)
            return "enqueued"
        print(f"[notify][warning] buffer 追加失败（未入队）：{subject}", file=sys.stderr)
        return "append_failed"
    appended = False
    try:
        with _dedup_state_lock():
            # P1①（codex009）：判定 + append + 登记单临界区原子化。全局锁序在本临界区
            # 为 dedup → buffer flock（_append_jsonl 内层），与 flush 收尾同向无死锁。
            state = _load_warning_dedup_state()
            _gc_warning_dedup_state(state, now)
            now_str = payload["ts"]
            rec = state.get(fp)
            if isinstance(rec, dict) and _dedup_window_active(rec, now):
                total = int(rec.get("repeat_count", 0)) + 1
                notified = int(rec.get("notified_repeat", 0))
                burst = total - notified
                if notified > 0 and burst >= max(WARNING_DEDUP_BURST_MIN, notified * 2):
                    # 穿透①翻倍：真恶化信号，照常入队让 flush 尽快带出增量批次
                    print(f"[notify][dedup] 穿透(窗口内新增 {burst}≥2×已通知 "
                          f"{notified})，照常入队：{subject}", file=sys.stderr)
                    rec.update({"last_seen": now_str, "repeat_count": total,
                                "last_subject": str(subject)[:200]})
                else:
                    # 抑制：不入 buffer，只累计次数（flush 发送时显示「[第N次]」保留频次信息）
                    rec.update({
                        "last_seen": now_str,
                        "repeat_count": total,
                        "last_subject": str(subject)[:200],
                    })
                    state[fp] = rec
                    _save_warning_dedup_state(state)
                    print(f"[notify][dedup] 同源抑制(窗口内第 {total} 次，已通知 "
                          f"{notified} 次，4h 窗)：{subject}", file=sys.stderr)
                    return "suppressed"
            else:
                # 首次入队 / 旧窗已过期（U2 回归修复）：重建全新窗口从第 1 次重新计。
                # 不能沿用旧 rec 增量——否则过期复发继承陈年计数且 window_start 不刷新
                # （窗停在过期态，后续轮次反复「过期重建」）。
                rec = {
                    "norm_subject": _norm_fp_text(subject)[:200],
                    "first_seen": now_str,
                    "window_start": now_str,
                    "last_seen": now_str,
                    "repeat_count": 1,
                    "notified_repeat": 0,
                    "last_subject": str(subject)[:200],
                }
            # 入队路径：只有 buffer 追加成功才落状态（F1 事务序；追加失败绝不动状态，
            # 后续同源仍会逐次尝试入队，「状态说已代表、buffer 里却没人」的静默窗不存在）
            appended = _append_jsonl(WARNING_BUFFER_FILE, payload)
            if not appended:
                print(f"[notify][warning] buffer 追加失败（不入队、不登记指纹状态，"
                      f"后续同源将继续尝试）：{subject}", file=sys.stderr)
                return "append_failed"
            state[fp] = rec
            if not _save_warning_dedup_state(state):
                print(f"[notify][dedup] 入队后状态登记失败（下次同源可能多发一封，fail-open）",
                      file=sys.stderr)
    except Exception as e:  # noqa: BLE001
        # 临界区整体异常 fail-open：未入队则补入队（绝不因去重机制自身故障吞掉告警；
        # 已入队则不再重复写，只丢计数=方向宁多发）
        print(f"[notify][dedup] 去重临界区异常（fail-open 直接入队，不推计数）：{e}",
              file=sys.stderr)
        if not appended:
            try:
                appended = _append_jsonl(WARNING_BUFFER_FILE, payload)
            except Exception:  # noqa: BLE001
                appended = False
    if appended:
        print(f"[notify][warning] 入聚合 buffer（30min 批发）：{subject}", file=sys.stderr)
        return "enqueued"
    print(f"[notify][warning] buffer 追加失败（未入队，不占窗，后续同源继续尝试）：{subject}",
          file=sys.stderr)
    return "append_failed"



def _stable_rid(e: dict) -> str:
    """取条目稳定 ID：优先显式 rid（新条目 defer_warning 生成）；存量无 rid 的旧条目
    以 ts+subject 组合兜底。已知边界（reviewer 备注 2026-08-26）：极端下「同 ts+subject
    不同 body」的存量条目共享同一 ID，清理每轮每 ID 只删一条 → 同批多条时下一轮会多推
    剩余条目一次——方向=宁重发不丢告警，可接受；存量条目滚动消费快、新条目全有纳秒级
    rid，实际暴露窗口极短。任何情况下返回非空串。"""
    rid = str(e.get("rid") or "").strip()
    if rid:
        return rid
    return "f" + str(e.get("ts", "")) + "|" + str(e.get("subject", ""))


def _parse_buffer_lines(raw: bytes) -> tuple[list[dict], list[str]]:
    """解析 buffer 原始字节 → (合法条目列表, 坏行原文列表)。坏行不静默：由调用方
    打印带序号的告警日志（fail-open 跳过但不无声吞掉，2026-08-26 B1 要求）。"""
    entries, bad_lines = [], []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            bad_lines.append(line)
    return entries, bad_lines


def flush_warning_batch(dry_run: bool = False) -> dict:
    """把 buffer 中满 30min 窗口的 warning 条目聚合成一封发出（未满窗口的留下轮）。

    返回 {"sent_batch": bool, "n_due": int, "n_remaining": int, "digested": bool}。
    - **批次3-B(2026-10-28)**：默认先并入当日摘要（category="warning_batch"，23:25 随
      摘要一条出线），成功 = 视为「已处置」⇒ `sent_batch=True` + `digested=True`（清 buffer
      语义与真发出相同）；摘要链路不可用（ALERT_DIGEST_DISABLE=1 / ALERT_BUDGET_DISABLE=1 /
      append 失败 / 单行本身超摘要单条上限无法拆段）⇒ fail-open 退回直发
      （同 subject+body），此时 `digested=False`。既有两字段语义不变（新增字段只做说明）。
      并入是**一组一条摘要条目**（拆条，不把整批塞一条），明细逐条保留（§23.10）。
    - due 条目全部合并为一条消息（标题 N 条聚合 + 正文逐条列出，内容一条不少——
      与 §23.10「拆条拼接不精简」同精神），走 critical 同款渠道（邮件+飞书 alert 群），
      from_prefix 默认 [告警·聚合]。
    - 发送成功才清掉已发条目（失败留下轮重试，宁可重发不丢告警）。
    - dry_run=True 只打印不发不清（自验用）。
    - 竞态安全（2026-08-26 B1 根治，codex 外审 P1）：flush 全生命周期（snapshot→send→
      cleanup）持 WARNING_FLUSH_LOCK_FILE 专用锁串行化多个 flusher。旧实现只在读/清两段
      各自 flock，发送阶段裸奔——两个 flusher 撞车时基于同一 pre_offset 快照重复推送，
      且后完成者按自己的旧字节偏移切尾会把对方写入的内容截成非法 JSON 致条目永久丢失。
      新实现清理改为按稳定 ID（rid / 存量无 rid 条目 ts+subject 兜底）精确移除已发条目，
      不再依赖任何字节偏移；发送前锁内二次确认这批条目仍在文件中（不在=已被别的 flusher
      发走，放弃本批防重复）。append 方（_append_jsonl）继续用 buffer 文件自身 flock，
      与 flush 锁互不干扰：flusher 重写文件也在 buffer 文件 flock 内做，append 不会被截在半行。
    """
    import fcntl
    # #230（2026-10-11）：dry_run 不落任何盘——跳过 flushlock 的 mkdir+open。此前无条件
    # `mkdir+open("a+")` 会留下 0 字节 warning_buffer.flushlock，与 --dry-run「不落盘」
    # 契约相悖。dry-run 全路径只读（send dry_run=True 短路、cleanup 由 `sent and not
    # dry_run` 挡），无任何写入故无需互斥锁，直接进锁内主体即可。
    if dry_run:
        return _flush_warning_batch_locked(dry_run=True)
    try:
        WARNING_FLUSH_LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
        lock_f = open(WARNING_FLUSH_LOCK_FILE, "a+")
    except OSError as e:
        print(f"[notify] warning flush lock 打开失败（放弃本轮 flush）：{e}", file=sys.stderr)
        return {"sent_batch": False, "n_due": 0, "n_remaining": 0}
    with lock_f:
        fcntl.flock(lock_f, fcntl.LOCK_EX)  # 全生命周期互斥（含发送秒级，有意串行）
        return _flush_warning_batch_locked(dry_run=dry_run)


def _flush_warning_batch_locked(dry_run=False):
    """Move single-event payloads intact. Legacy entries keep their old batch."""
    import fcntl
    from alert_digest_delivery import remove_snapshot
    moved = []
    digested = False
    try:
        entries, _ = _parse_buffer_lines(WARNING_BUFFER_FILE.read_bytes())
        for e in entries:
            if "ops_event_refs" not in e:
                continue
            try:
                refs = _ops_refs(e["ops_event_refs"])
                gate = _ops_gate(refs, dry_run=dry_run)
                due = (datetime.now() - datetime.strptime(e["ts"], "%Y-%m-%d %H:%M:%S")).total_seconds() >= WARNING_BATCH_WINDOW
                if dry_run:
                    continue
                if gate:
                    if gate["status"] in ("suppressed", "superseded"):
                        moved.append(e)
                    continue
                if due and _absorb_to_digest(e["subject"], e["body"], key=None,
                        category="ops", from_prefix=e.get("from_prefix"), ops_event_refs=refs):
                    moved.append(e)
                    digested = True
            except (ValueError, KeyError, TypeError) as exc:
                if not dry_run:
                    _ops_audit(e.get("ops_event_refs"), "unknown", "invalid warning entry: " + type(exc).__name__)
        if moved:
            with WARNING_BUFFER_FILE.open("r+b") as fh:
                fcntl.flock(fh, fcntl.LOCK_EX)
                current, bad = _parse_buffer_lines(fh.read())
                kept = remove_snapshot(current, moved)
                raw = "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in kept) + "".join(l + "\n" for l in bad)
                fh.seek(0)
                fh.write(raw.encode())
                fh.truncate()
                fh.flush()
                os.fsync(fh.fileno())
    except FileNotFoundError:
        pass
    except OSError as exc:
        print("[notify][ops] warning retained: " + str(exc), file=sys.stderr)
    result = _flush_warning_batch_legacy_locked(dry_run)
    if moved:
        result["digested"] = bool(result.get("digested") or digested)
        result["ops_processed"] = len(moved)
    return result



def _flush_warning_batch_legacy_locked(dry_run: bool = False) -> dict:
    """flush_warning_batch 的持锁主体（调用方必须已持有 WARNING_FLUSH_LOCK_FILE 锁）。"""
    import fcntl
    try:
        with open(WARNING_BUFFER_FILE, "rb") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            raw = f.read()
            fcntl.flock(f, fcntl.LOCK_UN)
    except FileNotFoundError:
        return {"sent_batch": False, "n_due": 0, "n_remaining": 0}
    except OSError as e:
        print(f"[notify] warning buffer 读取失败：{e}", file=sys.stderr)
        return {"sent_batch": False, "n_due": 0, "n_remaining": 0}
    entries, bad_lines = _parse_buffer_lines(raw)
    entries = [e for e in entries if "ops_event_refs" not in e]
    for i, bl in enumerate(bad_lines, 1):
        print(f"[notify][warning] buffer 坏行跳过（第{i}条，前80字符）：{bl[:80]!r}",
              file=sys.stderr)
    if not entries:
        return {"sent_batch": False, "n_due": 0, "n_remaining": 0}
    now = datetime.now()
    due, keep = [], []
    for e in entries:
        try:
            ts = datetime.strptime(str(e.get("ts", "")), "%Y-%m-%d %H:%M:%S")
            (due if (now - ts).total_seconds() >= WARNING_BATCH_WINDOW else keep).append(e)
        except ValueError:
            due.append(e)  # 时间戳坏行按到期处理（不静默积压）
    if not due:
        return {"sent_batch": False, "n_due": 0, "n_remaining": len(keep)}
    # 防重复发送兜底：发送前按稳定 ID 二次确认这批条目仍在文件中。极端下（如未来某路径
    # 绕过 flush 锁）别的进程已把这批发走并清掉时，这里查不到 → 放弃本批不重发。
    due_rids = {_stable_rid(e) for e in due}
    try:
        with open(WARNING_BUFFER_FILE, "rb") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            cur_raw = f.read()
            fcntl.flock(f, fcntl.LOCK_UN)
        cur_entries, _ = _parse_buffer_lines(cur_raw)
        present = {_stable_rid(e) for e in cur_entries}
        gone = due_rids - present
        if gone and not dry_run:
            print(f"[notify][warning] {len(gone)} 条已不在 buffer（疑被他方发走），"
                  f"放弃本批防重复发送", file=sys.stderr)
            return {"sent_batch": False, "n_due": len(gone), "n_remaining": len(present)}
    except OSError:
        pass  # 二次确认读失败不阻断主流程（主流程刚读过，此处 best-effort）
    n = len(due)
    subject = f"[告警·聚合] {n}条 warning 汇总 {now.strftime('%m-%d %H:%M')}"
    # B2 同源合并显示（2026-08-26）：due 条目按指纹分组（新条目自带 fp；存量旧条目无
    # fp 字段现算，向后兼容），同指纹多条合并为一行只展示最新 body（正文紧凑），窗口内
    # 有累计重复的标「[第N次]」（N=状态文件 repeat_count，含被 B1 抑制的次数——频次信息
    # 不丢，用户可判断恶化程度；状态缺失时退化为本批实际条数）。
    groups: dict[str, list[dict]] = {}
    group_order: list[str] = []
    for e in due:
        fp = str(e.get("fp") or "").strip() or warning_fingerprint(
            str(e.get("subject", "")), str(e.get("body", "")))
        if fp not in groups:
            groups[fp] = []
            group_order.append(fp)
        groups[fp].append(e)
    dedup_state = _load_warning_dedup_state()
    esc = lambda s: str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")  # noqa: E731
    rows = []
    # 批次3-B(2026-10-28): 逐组留存「并入摘要」用的明细(组标题 + 该条正文)。
    # 并入摘要时**一组一条**摘要条目(而不是整批塞一条), 正文短且不会被 3000 字上限截断。
    group_digests: list[tuple[str, str, str]] = []   # (fp, label, body)
    for fp in group_order:
        grp = groups[fp]
        latest = grp[-1]
        rec = dedup_state.get(fp)
        rc_state = int(rec.get("repeat_count", 0)) if isinstance(rec, dict) else 0
        # 两类标签语义互斥分工：[第N次]=窗口内含被 B1 抑制的历史重复（rc_state 超出本批
        # 实际条数时）；[本批M条合并]=同指纹多条同时到期挤在一行（无抑制史也可能出现，
        # 如存量旧条目）。两者都缺=普通单条，保持原格式零噪音。
        tags = []
        if rc_state > len(grp):
            tags.append(f"[第{rc_state}次]")
        if len(grp) > 1:
            tags.append(f"[本批{len(grp)}条合并]")
        subj_txt = esc(latest.get("subject", ""))
        label = f"{''.join(tags)} {subj_txt}" if tags else subj_txt
        rows.append(
            f"<b>{esc(latest.get('ts', ''))} {label}</b><br>{esc(latest.get('body', ''))}"
        )
        # 摘要并入用的纯文本明细(时间 + 组标题 + 正文), 一条一组、不省略任何内容。
        group_digests.append((
            fp,
            f"{latest.get('ts', '')} {label}",
            str(latest.get("body", "")),
        ))
    body = "<hr>".join(rows)
    prefix = str(due[0].get("from_prefix") or "[告警·聚合]")
    # ── 批次3-B(2026-10-28): 聚合批次「先并入当日摘要」，失败才 fail-open 直发 ────
    # 口径: warning 聚合批与 23:25 摘要内容同质(都是「未即时外发/等待汇总」的信息),
    # 每天 ~3-4 封各自一封 ⇒ 改为并入当日摘要(category="warning_batch")。
    # 成功 = 视为「已处置」(清 buffer, 与 sent 同语义, 下面清理段原样复用)。
    # 不可用(ALERT_DIGEST_DISABLE=1 / ALERT_BUDGET_DISABLE=1 / append 失败)
    # ⇒ fail-open 退回现直发(同 subject+body, 下面 send 调用逐字节保留)。
    # **一组一条摘要条目**(拆条): 每组的标题+正文各自入摘要, 明细一条不少且单条不超
    # 摘要单条上限(§23.10 内容保真: 超长只拆段不截断)。幂等键 = 组指纹 + **正文哈希**:
    # 同批重试幂等不重复; 同日后面的新批次即使同指纹但正文不同也各留一条(不丢新明细)。
    _wb_ok, _wb_why = _digest_chain_available()
    _digested = False
    if dry_run:
        pass  # dry-run 只模拟「若真跑会走哪条路」, 仍走直发打印(不写 buffer)
    elif not _wb_ok:
        print(f"[notify][digest] warning 聚合批并入摘要跳过({_wb_why}) → fail-open 直发: "
              f"n={n}", file=sys.stderr)
    else:
        _digested = True
        for _fp, _label, _gbody in group_digests:
            _gkey = ("wbatch|" + hashlib.sha1(
                (_fp + "|" + _gbody).encode("utf-8")).hexdigest()[:16])
            if not _absorb_split_to_digest(
                    f"{subject} · {_label}", _gbody, key=_gkey,
                    category="warning_batch", from_prefix=prefix,
                    reason=DIGEST_WARNING_BATCH_REASON):
                _digested = False
                break
        if _digested:
            print(f"[notify][digest] warning 聚合批已并入当日摘要 buffer(23:25 出线, "
                  f"不即时直发): n={n} 组数={len(group_digests)}", file=sys.stderr)
        else:
            print(f"[notify][digest] warning 聚合批并入失败(buffer append) → fail-open 直发: "
                  f"n={n}", file=sys.stderr)
    if _digested:
        results = {"email": False, "telegram": False, "feishu": False, "digested": True}
    else:
        results = send(subject, body, severe=False, dry_run=dry_run,
                       from_prefix=prefix, feishu_group="alert",
                       ledger_tier="warning", merged_count=n)
    # 「已处置」= 真发出 或 已并入摘要(两者都要清 buffer; 下面清理段按 sent 判定复用)
    sent = _digested or any(results.get(ch) for ch in ("email", "telegram", "feishu"))
    snapshot_ok = False
    did_clean = False
    if sent and not dry_run:
        # P1③（codex007）+ 锁序统一（codex009 P1①配套）：先在 dedup 锁内落
        # notified_repeat 快照，持久化成功后在**同一 dedup 临界区内**清 due 行（内层
        # buffer flock）。旧版两处问题：①先清 buffer 后写快照，两步间崩溃/_save 失败 →
        # notified_repeat 停旧值而 buffer 行已删，后续同源以旧基准判翻倍穿透，极端整窗被压制；
        # ②cleanup 在 dedup 锁释放后的独立 buffer flock 里跑，「快照+清理相对 defer/恢复
        # 原子」的承诺失实、全局锁序不成单向链（codex009 探针复活已恢复指纹即此缝）。
        # 现在：全局锁序单向 flushlock → dedup 锁 → buffer flock；快照失败则整个跳过
        # cleanup，due 行留在 buffer 下轮重发（宁重发不吞，与 buffer 清理失败取舍一致）。
        try:
            with _dedup_state_lock():
                now_str = now.strftime("%Y-%m-%d %H:%M:%S")
                st = _load_warning_dedup_state()
                for fp in group_order:
                    grp = groups[fp]
                    latest = grp[-1]
                    old = st.get(fp)
                    old = old if isinstance(old, dict) else {}
                    rc = max(int(old.get("repeat_count", 0)), len(grp))
                    st[fp] = {
                        "norm_subject": _norm_fp_text(str(latest.get("subject", "")))[:200],
                        "first_seen": str(old.get("first_seen") or now_str),
                        "window_start": str(old.get("window_start") or now_str),
                        "last_seen": now_str,
                        "repeat_count": rc,
                        "notified_repeat": rc,
                        "last_subject": str(latest.get("subject", ""))[:200],
                    }
                _gc_warning_dedup_state(st, now)
                snapshot_ok = _save_warning_dedup_state(st)
                if snapshot_ok:
                    # 发送且快照落盘后才清已发条目：仍在 buffer 文件 flock 内原地重写同一 inode
                    # （不用 tmp+rename，防 append 方阻塞在旧 inode 孤儿 fd 上写入丢失），但
                    # **不再按字节偏移切尾**——重新解析全文件逐行 json.loads，按稳定 ID 移除本批
                    # 已发 rid，其余（未满窗口 + 发送期间其他进程新追加的全部条目）原样保留。
                    # 写序=先写后缩（2026-08-26 codex006 P1）：①seek(0)+write(out)（新内容比旧短时
                    # 尾部留旧字节残影=下轮解析出多余条目，宁重发不丢）→ ②flush+os.fsync 落盘 →
                    # ③truncate(len(out)) 只在 write 成功后收缩。write 失败时原内容完好无损。
                    try:
                        with open(WARNING_BUFFER_FILE, "rb+") as f:
                            fcntl.flock(f, fcntl.LOCK_EX)
                            cur_raw = f.read()
                            cur_entries, cur_bad = _parse_buffer_lines(cur_raw)
                            out_entries = []
                            seen_drop = set()
                            for ce in cur_entries:
                                rid = _stable_rid(ce)
                                if rid in due_rids and rid not in seen_drop:
                                    seen_drop.add(rid)  # 同内容重复行只删一条（宁留勿多删）
                                    continue
                                out_entries.append(ce)
                            # 坏行原样回写（可能是并发 append 半行，下轮可解析；不静默吞）
                            out = b"".join(
                                json.dumps(e, ensure_ascii=False).encode("utf-8") + b"\n"
                                for e in out_entries
                            )
                            out += b"".join(ln.encode("utf-8", errors="replace") + b"\n"
                                            for ln in cur_bad)
                            import os as _os
                            f.seek(0)
                            f.write(out)          # 先写：失败则原文件完好（except 兜住只告警）
                            f.flush()
                            _os.fsync(f.fileno())  # 落盘后再缩，缩完即使断电也是完整合法 JSONL
                            f.truncate(len(out))   # 后缩：只收缩 write 已成功覆盖的长度，消灭残影
                            fcntl.flock(f, fcntl.LOCK_UN)
                        did_clean = True
                    except Exception as e:  # noqa: BLE001
                        print(f"[notify] warning buffer 清理失败（下轮可能重发）：{e}",
                              file=sys.stderr)
        except Exception as e:  # noqa: BLE001
            print(f"[notify][dedup] 发送后快照/清理临界区异常：{e}", file=sys.stderr)
            snapshot_ok = False
        if sent and not dry_run and not snapshot_ok:
            print("[notify][dedup] 快照未落盘：保留本批 due 条目待下轮重发（宁重发不吞）",
                  file=sys.stderr)
    remaining = max(0, len(entries) - n) if not did_clean else None
    if did_clean:
        try:
            with open(WARNING_BUFFER_FILE, "rb") as f:
                n_remaining = len(_parse_buffer_lines(f.read())[0])
        except OSError:
            n_remaining = remaining or 0
    else:
        # 未清理路径（发送失败 / dry_run / 快照失败）：buffer 内容未被删改，按全量计
        n_remaining = max(len(entries), remaining or 0)
    _disp = ("已并入摘要(23:25 出线)" if _digested
             else ("已发" if sent else "发送失败留待下轮"))
    print(f"[notify][warning] 批发 {n} 条（剩余 {n_remaining} 条）：{_disp}", file=sys.stderr)
    return {"sent_batch": sent, "n_due": n, "n_remaining": n_remaining,
            "digested": _digested}


def _digest_backlog_deadline(entry: dict) -> datetime | None:
    """条目「该发但没发」的截止时刻 = 其 day 的 ALERT_DIGEST_HM(23:25); day 坏则退回 ts。"""
    day = str(entry.get("day") or "").strip()
    if len(day) == 10:
        try:
            return datetime.strptime(day + " " + ALERT_DIGEST_HM, "%Y-%m-%d %H:%M")
        except ValueError:
            pass
    ts = str(entry.get("ts") or "").strip()
    try:
        return datetime.strptime(ts[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def check_digest_backlog(dry_run: bool = False, now: datetime | None = None) -> dict:
    """业务 warning 积压守卫(P1-2, 2026-12-24; RCA alert-gap-rca-20261223 §7 P1-2)。

    病灶(12-22 实测): 23:00 的 warning 在 23:30 才满 30min 窗口并并入摘要, 已错过当日
    23:25 摘要窗口 ⇒ 该条 `category=warning_batch` 在 buffer 里躺到**次日 23:25** 才可能出线
    (alert_digest_state.last_sent_day 每日只前进一次)。用户在那 24h 里收不到任何业务信号。

    判据(任一 warning_batch 条目同时满足):
      ① 已过「其 day 的 ALERT_DIGEST_HM + 2h」(给 23:25 那次发送留宽限);
      ② 当日摘要未发(`last_sent_day < today`), 即不是「今天的还没到点」;
      ③ 当前没有进行中的摘要投递(state.pending_delivery 为空 —— 在投递/重试就不算积压)。
    → 发一条 critical「业务 warning 积压未送达」, 稳定键 `digest_backlog|{最早 day}`,
      dedup 21600s(6h)同键抑制; 发送成功才落 dedup 窗(未发出下轮重试)。
    时间戳坏行按「积压」处理(不静默积压, 与 flush_warning_batch 同口径)。
    dry_run 只打印不发不落盘。由 flush_digest 每轮(约 15min)先判一次。
    """
    if os.environ.get("ALERT_DIGEST_DISABLE") == "1":
        return {"alerted": False, "n": 0, "reason": "disabled"}
    try:
        raw = ALERT_DIGEST_FILE.read_bytes() if ALERT_DIGEST_FILE.exists() else b""
        entries, _bad = _parse_buffer_lines(raw)
    except OSError as exc:
        return {"alerted": False, "n": 0, "reason": f"read_error:{exc}"}
    entries = [e for e in entries
               if "ops_event_refs" not in e and str(e.get("category") or "") == "warning_batch"]
    if not entries:
        return {"alerted": False, "n": 0, "reason": "no_warning_batch"}
    state: dict = {}
    try:
        raw_state = json.loads(ALERT_DIGEST_STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(raw_state, dict):
            state = raw_state
    except FileNotFoundError:
        pass
    except Exception as exc:  # noqa: BLE001 - state 坏不能静默吞掉积压判断
        print(f"[notify][digest] 积压守卫 state 读取失败(按空处理): {exc}", file=sys.stderr)
    if state.get("pending_delivery"):
        return {"alerted": False, "n": len(entries), "reason": "delivery_in_progress"}
    now = now or datetime.now()
    today = now.strftime("%Y-%m-%d")
    if str(state.get("last_sent_day") or "") >= today:
        return {"alerted": False, "n": len(entries), "reason": "sent_today"}
    grace = timedelta(seconds=DIGEST_BACKLOG_GRACE_SECONDS)
    overdue = []
    for e in entries:
        deadline = _digest_backlog_deadline(e)
        if deadline is None or now >= deadline + grace:
            overdue.append(e)
    if not overdue:
        return {"alerted": False, "n": 0, "reason": "within_grace"}
    days = sorted({str(e.get("day") or "?") for e in overdue})
    key = f"{DIGEST_BACKLOG_KEY_PREFIX}{days[0]}"
    sample = [str(e.get("subject") or "")[:80] for e in overdue[:5]]
    detail_lines = [
        f"摘要 buffer 中 {len(overdue)} 条 category=warning_batch 已过「当日 {ALERT_DIGEST_HM} "
        f"摘要窗口 + {DIGEST_BACKLOG_GRACE_SECONDS // 3600}h」仍未外发。",
        f"- 涉及 day: {', '.join(days)}",
        f"- alert_digest_state.last_sent_day: {state.get('last_sent_day') or '(空)'}",
        "- 代表条目: " + " | ".join(s for s in sample if s),
        "影响: 业务级 warning(含仿真缺日/回补滞后等)卡在摘要里 = 用户收不到, 等于静默。",
        "处置: ① 查 data/alerts/alert_digest.jsonl 与 alert_digest_state.json "
        "② 手工触发 python3 scripts/notify.py --flush-digest ③ 核实摘要发送渠道(邮件/飞书 report 群)。",
        f"dedup_key={key}",
    ]
    body = "<br>".join(detail_lines)
    subject = f"[告警] 业务 warning 积压未送达: {len(overdue)} 条已超 {DIGEST_BACKLOG_GRACE_SECONDS // 3600}h 未出摘要"
    if dry_run:
        print(f"[notify][digest][dry-run] 积压守卫将告警 key={key} n={len(overdue)}(不发不落盘)",
              file=sys.stderr)
        return {"alerted": False, "n": len(overdue), "reason": "dry_run", "key": key}
    if check_dedup(key, DIGEST_BACKLOG_DEDUP_WINDOW):
        return {"alerted": False, "n": len(overdue), "reason": "dedup", "key": key}
    results = send(subject, body, severe=True, from_prefix="[告警]", feishu_group="alert",
                   ledger_tier="critical", ledger_key=key)
    sent = any(results.get(ch) for ch in ("email", "telegram", "feishu"))
    if sent:
        update_dedup(key)
    return {"alerted": sent, "n": len(overdue), "key": key, "channels": results}


def flush_digest(dry_run: bool = False) -> dict:
    """把摘要 buffer 中「当日到期(>=23:25 且当日未发)」或「隔日 stale」条目聚合 1 条发出。

    返回 {"sent": bool, "n": int, "n_remaining": int}。结构 mirror flush_warning_batch:
    - 抢 ALERT_DIGEST_LOCK_FILE 全生命周期锁(抢不到=另一 flusher 在处理, return 静默)。
    - 触发 = now >= ALERT_DIGEST_HM(23:25) 且 (stale 非空 或 due 非空) 且 state.last_sent_day
      < today(水位线语义: 今日尚未发送才发, 防 23:25 后连续轮次重复发)。不满足 → 原样保留 return。
      ★5a(2026-10-28): 旧版 stale 不分时点立即发 ⇒ 23:30 后的遗留条目会在 00:00 又发一条;
      现统一只在 23:25 窗口发, 前日遗留顺延并入下一个 23:30。
    - state.last_sent_day = 「**已发条目所属最大 day**」(水位线), **不是发送时刻的日期**
      (#264b 时序修复 2026-10-17 选项②): 旧语义把 00:00 的 stale 兜底 flush 记成"新一日已发",
      致该日 23:25 被 `!= today` 永久挡住(10-13~10-16 摘要连续滑到次日 00:00 的根因)。
    - 成功(真实发出)→ 按 _stable_rid 精确清理已发条目 + 写 state(**只在发送成功后做**);
      失败 → 条目全保留, 下轮/次日重试(「绝不丢条目」与 warning flush 同契约)。
    - ALERT_DIGEST_DISABLE=1 → 直接 return(flush 全停)；send 自动聚合入口在该
      上下文 fail-open 直发，显式入队 writer 不受本函数改写。
    """
    if os.environ.get("ALERT_DIGEST_DISABLE") == "1":
        return {"sent": False, "n": 0, "n_remaining": 0}
    # P1-2(2026-12-24): 先跑 warning 积压守卫(只读 buffer/state + 至多一条 critical 直发;
    # severe 在摘要吸收闸门结构性豁免, 不会被本函数后续的摘要逻辑吞掉)。异常不阻断摘要主流程。
    try:
        backlog = check_digest_backlog(dry_run=dry_run)
        if backlog.get("alerted"):
            print(f"[notify][digest] warning 积压告警已发出 key={backlog.get('key')} "
                  f"n={backlog.get('n')}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001
        print(f"[notify][digest] 积压守卫异常(不影响摘要主流程): {exc}", file=sys.stderr)
    # #230 同模式面（2026-10-11，§23.3 举一反三）：dry_run 不落任何盘——跳过 digest lock 的
    # mkdir+open。与 flush_warning_batch #230 病灶逐字同型（此前 `--flush-digest --dry-run`
    # 也会留下 0 字节 alert_digest.lock + 建 ALERTS_DIR）。dry-run 全路径只读
    # （_flush_digest_locked 在 `if dry_run:` 处 return，不清理/不写 state），无需互斥锁，
    # 直接进锁内主体即可。
    if dry_run:
        return _flush_digest_locked(dry_run=True)
    import fcntl
    try:
        ALERT_DIGEST_LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
        lock_f = open(ALERT_DIGEST_LOCK_FILE, "a+")
    except OSError as e:
        print(f"[notify][digest] flush lock 打开失败（放弃本轮 flush）：{e}", file=sys.stderr)
        return {"sent": False, "n": 0, "n_remaining": 0}
    with lock_f:
        fcntl.flock(lock_f, fcntl.LOCK_EX)  # 全生命周期互斥（含发送秒级，有意串行）
        return _flush_digest_locked(dry_run=dry_run)


def _digest_delivery_route() -> tuple[bool, str, str]:
    """Completion policy + opaque destination fingerprint (never persist secrets)."""
    from alert_digest_delivery import signature
    cfg = load_feishu_config()
    if not isinstance(cfg, dict):
        if FEISHU_CONFIG.exists():
            return True, signature(["malformed"]), ""
        app_id, app_secret = _load_feishu_credentials()
        required = bool(app_id and app_secret)
        return required, signature(["missing", required]), ""
    required = bool(cfg.get("enabled", True))
    mode = str(cfg.get("mode", "app") or "app").lower()
    ids = cfg.get("chat_ids", {})
    urls = cfg.get("webhook_urls", {})
    if not isinstance(ids, dict) or not isinstance(urls, dict):
        raise ValueError("digest Feishu chat_ids/webhook_urls must be objects")
    chat_id = str(ids.get("report", "") or "").strip()
    target = str(urls.get("report", "") or "").strip() if mode == "webhook" else chat_id
    return required, signature([required, mode, chat_id, target, cfg.get("app_id", "")]), chat_id


def _write_digest_delivery_state(state: dict) -> None:
    """Sidecar-lock protected atomic checkpoint; chmod/fsync errors must propagate.

    Uses the same write/fsync/fchmod/replace convention as _atomic_write_digest.
    Independent of _chmod_like_target so Claude's strict-error hunk stays disjoint.
    """
    path = ALERT_DIGEST_STATE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}.{time.time_ns()}")
    try:
        try:
            mode = path.stat().st_mode & 0o7777
        except FileNotFoundError:
            mode = None
        # Frozen entries/body contain full alert text: new checkpoints are private.
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fh:
            if mode is not None:
                os.fchmod(fh.fileno(), mode)
            fh.write(json.dumps(state, ensure_ascii=False).encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _render_digest_delivery(send_entries, stale, now):
    """Freeze the existing digest display once, shared by email and post text."""
    # #264 件E(2026-10-15)分段: 真被并入的(merged) vs 恢复类**已直发**的留痕(traces)。
    # 计数「被合并 N 条」只算 merged —— 留痕条不是被合并, 只是可见性(闭环信号), 单列一段。
    merged = [e for e in send_entries
              if str(e.get("reason")) != DIGEST_RECOVERY_TRACE_REASON]
    traces = [e for e in send_entries
              if str(e.get("reason")) == DIGEST_RECOVERY_TRACE_REASON]
    n = len(merged)
    _cats: dict[str, int] = {}
    _rcnt: dict[str, int] = {}
    for e in merged:
        _c = str(e.get("category") or "?")
        _cats[_c] = _cats.get(_c, 0) + 1
        _r = str(e.get("reason") or "?")
        _rcnt[_r] = _rcnt.get(_r, 0) + 1
    _cat_txt = "/".join(f"{c} {v}" for c, v in _cats.items())
    _stale_note = f"(含前日遗留 {len(stale)} 条)" if stale else ""
    _trace_note = f"(恢复留痕 {len(traces)} 条)" if traces else ""
    if n:
        subject = (f"[告警·摘要] 当日合并 {n} 条 {_stale_note}{_trace_note}"
                   f"({_cat_txt}) {now.strftime('%m-%d %H:%M')}")
    else:
        subject = (f"[告警·摘要] 当日无合并告警 {_trace_note} "
                   f"{now.strftime('%m-%d %H:%M')}")

    def esc(s):  # noqa: E731
        return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    def _hm_of(e) -> str:  # noqa: E731
        try:
            return datetime.strptime(str(e.get("ts", "")), "%Y-%m-%d %H:%M:%S").strftime("%H:%M")
        except ValueError:
            return "--:--"

    def _row(e, tag="") -> str:  # noqa: E731
        _d = str(e.get("domain") or "")
        _scope = f"{_d}|" if _d else ""
        _src = str(e.get("source") or "")
        _hits = int(e.get("hits") or 1)
        _x = f" x{_hits}" if _hits > 1 else ""
        if _x:
            # #253-d2: 同签名第二次及以后的并入 → 行内附「最近 HH:MM」(旧行无 hits_ts 则省)
            try:
                _hhm = datetime.strptime(
                    str(e.get("hits_ts") or ""), "%Y-%m-%d %H:%M:%S").strftime("%H:%M")
            except ValueError:
                _hhm = ""
            if _hhm:
                _x += f"(最近 {_hhm})"
        _reason = DIGEST_REASON_LABELS.get(str(e.get("reason") or ""),
                                           str(e.get("reason") or ""))
        return (f"[{_hm_of(e)}][{_scope}{e.get('category')}] {tag}{_src}:{e.get('key')}{_x} — "
                f"{e.get('subject')} (原因: {_reason})")

    # intro: 必含「被合并 N 条」(件E 验收口径) + 按原因构成 + 全量可检索承诺
    _reason_txt = ("; 构成: " + "、".join(
        f"{DIGEST_REASON_LABELS.get(_k, _k)} {_v} 条" for _k, _v in _rcnt.items())) if _rcnt else ""
    intro = (f"以下 {n} 条告警未即时直发, 已并入本摘要(被合并 {n} 条{_reason_txt})"
             f"{_stale_note}; 条目全量可检索(逐条含来源脚本/去重键), "
             f"台账 data/alerts/alert_ledger.jsonl / 监控日志。")
    rows = []
    # ① 故障域汇总段(#264 件C「多少通道/脚本受影响」判别维度必须保留, 不做逐域静默)
    _dom_agg = adr.domain_aggregate_summary(merged)
    for _d, _g in _dom_agg.items():
        _lbl = adr.DOMAIN_LABELS.get(_d, _d)
        rows.append(f"【故障域 {_lbl}】共 {_g['n']} 条, 涉及 {len(_g['sources'])} 个来源脚本: "
                    f"{'、'.join(_g['sources']) or '-'}(域内首条 {_g['first_hm']})")
    # ② 逐条明细(可逐条检索; 恢复类条目按来源标注, 措辞不得把未外发写成已外发)
    #    批次3-B(2026-10-28): send() 恢复默认吸收(reason=recovery_digest_only) ⇒
    #    「本次并入摘要, 未即时单独外发」; monitor 行级 --defer-digest 的恢复补列沿用旧标。
    #    成批条目(warning 聚合批/恢复批)的全部信息在 body 明细里 ⇒ 逐条展开(不截断、不省略)。
    for e in merged:
        if str(e.get("category")) == "recovery":
            _tag = ("[恢复·并入摘要] "
                    if str(e.get("reason")) == DIGEST_RECOVERY_ABSORB_REASON
                    else "[恢复补列] ")
        else:
            _tag = ""
        rows.append(_row(e, _tag))
        if str(e.get("reason")) in _DIGEST_DETAIL_REASONS:
            for _ln in _split_body_lines(e.get("body")):
                rows.append(f"    · {_ln}")
    # ③ 闭环信号段(#264 件E「恢复类入摘要且可见」): 已直发的恢复只留痕, 不计入被合并数
    if traces:
        rows.append(f"【闭环信号(恢复)】以下 {len(traces)} 条恢复消息**已即时直发**, "
                    f"此处仅留痕(闭环信号可见):")
        for e in traces:
            rows.append(_row(e, "[恢复留痕·已直发] "))
    body = esc(intro) + "<br>" + "<br>".join(esc(r) for r in rows)
    # Keep explicit newlines inside each node: joining nodes reconstructs display
    # text exactly, even when one giant row is split over multiple requests.
    lines = [intro + "\n"] + [str(r) + ("\n" if i < len(rows) - 1 else "")
                              for i, r in enumerate(rows)]
    return subject, body, lines, n


def _flush_digest_locked(dry_run: bool = False) -> dict:
    """Resume a frozen delivery under the existing sidecar lock, then exact-clean.

    A durable complete receipt precedes cleanup. Incomplete deliveries never move
    the watermark; retries bypass the daily gate, including across midnight.
    """
    ops_result = _ops_flush_digest(dry_run)
    if ops_result is not None:
        return ops_result
    from alert_digest_delivery import remove_snapshot, signature, split_posts, validate_pending
    try:
        raw = ALERT_DIGEST_FILE.read_bytes()
    except FileNotFoundError:
        raw = b""
    except OSError as exc:
        print(f"[notify][digest] buffer 读取失败：{exc}", file=sys.stderr)
        return {"sent": False, "n": 0, "n_remaining": 0}
    entries, bad_lines = _parse_buffer_lines(raw)
    entries = [e for e in entries if "ops_event_refs" not in e]
    for i, line in enumerate(bad_lines, 1):
        print(f"[notify][digest] buffer 坏行跳过（第{i}条，前80字符）：{line[:80]!r}", file=sys.stderr)
    state = {}
    try:
        state = json.loads(ALERT_DIGEST_STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            raise ValueError("digest state must be an object")
    except FileNotFoundError:
        pass
    except Exception as exc:  # noqa: BLE001
        print(f"[notify][digest] state 读取失败（保留条目）：{exc}", file=sys.stderr)
        return {"sent": False, "n": 0, "n_remaining": len(entries)}
    pending = state.get("pending_delivery")
    n = 0
    try:
        if pending is None:
            now = datetime.now()
            today = now.strftime("%Y-%m-%d")
            if (not entries or now.strftime("%H:%M") < ALERT_DIGEST_HM
                    or str(state.get("last_sent_day") or "") >= today):
                return {"sent": False, "n": 0, "n_remaining": len(entries)}
            stale = [e for e in entries if str(e.get("day")) != today]
            due = [e for e in entries if str(e.get("day")) == today]
            snapshot = stale + due
            subject, body, lines, n = _render_digest_delivery(snapshot, stale, now)
            required, route_hash, chat_id = _digest_delivery_route()
            pending = {"version": 1, "entries": snapshot, "subject": subject,
                       "body": body, "lines": lines, "n": n,
                       "signature": signature([snapshot, subject, body, lines, n]),
                       "parts": split_posts(subject, lines, chat_id),
                       "route_hash": route_hash, "feishu_required": required,
                       "confirmed_parts": [], "other_attempted": False,
                       "other_success": {"email": False, "telegram": False},
                       "first_attempted": False, "complete": False}
            pending["parts_signature"] = signature([pending["signature"], pending["parts"]])
            state["pending_delivery"] = pending
        validate_pending(pending)
        n = pending["n"]
        if dry_run:
            print(f"[notify][digest][dry-run] 摘要 {n} 条，不发送/落盘", file=sys.stderr)
            return {"sent": False, "n": n, "n_remaining": len(entries)}
        # Even a completed delivery retained after cleanup failure must be
        # accepted at the current destination before its snapshot can be deleted.
        required, route_hash, chat_id = _digest_delivery_route()
        if pending["route_hash"] != route_hash:
            pending.update(route_hash=route_hash, confirmed_parts=[], complete=False,
                           parts=split_posts(pending["subject"], pending["lines"], chat_id))
            pending["parts_signature"] = signature([pending["signature"], pending["parts"]])
        pending["feishu_required"] = required
        if not pending["complete"]:
            # Checkpoint before any external send, including every retry round.
            _write_digest_delivery_state(state)
            for index, part in enumerate(pending["parts"]):
                if index in pending["confirmed_parts"]:
                    continue
                first = not any(pending["other_success"].values())
                logical_first = not pending["first_attempted"]
                _write_digest_delivery_state(state)
                results = send(pending["subject"], pending["body"], severe=False,
                               from_prefix="[告警·摘要]", feishu_group="report",
                               feishu_only=not first, feishu_post=part,
                               ledger_tier="digest", ledger_key="alert_digest",
                               merged_count=n if logical_first else 0,
                               ledger_part=f"{index + 1}/{len(pending['parts'])}")
                pending["other_attempted"] = True
                if any(results.get(ch) for ch in ("email", "telegram", "feishu")):
                    pending["first_attempted"] = True
                if results.get("feishu"):
                    pending["confirmed_parts"].append(index)
                for channel in ("email", "telegram"):
                    pending["other_success"][channel] |= bool(results.get(channel))
                _write_digest_delivery_state(state)
                # One attempt per segment per flush, underlying transport keeps its
                # bounded retries. Stop at the first failure for ordered delivery.
                if required and not results.get("feishu"):
                    break
                if not required and any(pending["other_success"].values()):
                    break
            all_parts = len(pending["confirmed_parts"]) == len(pending["parts"])
            complete = all_parts if required else (all_parts or any(pending["other_success"].values()))
            if not complete:
                return {"sent": False, "n": n, "n_remaining": len(entries)}
            pending["complete"] = True
            _write_digest_delivery_state(state)
        # Complete receipts are durable. A failed cleanup keeps this pending record
        # so the next flush only cleans, even if buffer was already replaced.
        current, current_bad = _parse_buffer_lines(ALERT_DIGEST_FILE.read_bytes())
        kept = remove_snapshot(current, pending["entries"])
        _atomic_write_digest(kept, current_bad)
        final_state = {k: v for k, v in state.items() if k != "pending_delivery"}
        # Keep the scheduled once/day cadence; retained late rows or changed hits
        # wait for the next daily window. Only pending retries bypass that gate.
        final_state["last_sent_day"] = max(str(e.get("day") or "") for e in pending["entries"])
        _write_digest_delivery_state(final_state)
        return {"sent": True, "n": n, "n_remaining": len(kept)}
    except Exception as exc:  # noqa: BLE001
        print(f"[notify][digest] delivery 未完成（保留回执/条目）：{exc}", file=sys.stderr)
        return {"sent": False, "n": n, "n_remaining": len(entries)}


def send_tiered(subject: str, body: str, tier: str = TIER_CRITICAL,
                dry_run: bool = False, from_prefix: str | None = None,
                feishu_group: str | None = None,
                reply_to_message_id: str | None = None,
                ledger_key: str | None = None,
                dedup_window: int | None = None, ops_event_refs=None) -> dict:
    """三级分级统一入口（2026-08-24）。按 tier 路由：

    - critical：立即全渠道（=send(severe=True)，真故障即时可达用户，冻结契约不变）
    - warning：defer_warning 入 buffer，30min 聚合批发（调用方须在其监控循环尾部
      定期调 flush_warning_batch() 完成实际发送）
    - info：log_info 只记 dashboard 不推送

    返回 dict 含 tier 字段便于调用方日志。未知 tier 按 critical 处理（fail-critical：
    分级配置错误时宁多勿漏，绝不因降级逻辑吞掉真故障）。
    """
    if ops_event_refs is not None:
        return _ops_route(subject, body, ops_event_refs, tier=tier, dry_run=dry_run, from_prefix=from_prefix)
    if tier not in (TIER_CRITICAL, TIER_WARNING, TIER_INFO):
        # fail-critical（2026-08-24 reviewer P2 兑现本 docstring 承诺）：tier 不在
        # 白名单一律按 critical 立即全渠道发送，并 log 一行便于暴露拼写错误调用方；
        # 空/None 视为缺省 critical 不打告警（与旧「缺省走 send()」向后兼容语义一致）。
        if tier:
            print(f"[notify][tier] 未知 tier={tier!r} 按 critical 处理"
                  f"(fail-critical 宁多勿漏)", file=sys.stderr)
        tier = TIER_CRITICAL
    if tier == TIER_INFO:
        # #229（2026-10-11）：透传 dry_run——dry-run 时 log_info 短路不落 dashboard，
        # info_logged 如实反映（dry_run ⇒ False），与 --dry-run「不落盘」契约一致。
        logged = log_info(subject, body, dry_run=dry_run)
        return {"tier": tier, "email": False, "telegram": False, "feishu": False,
                "info_logged": logged}
    if tier == TIER_WARNING:
        # C-2 透传 dry_run（2026-10-01）：defer_warning 最前短路，dry-run 不写 buffer/状态
        # P0 复审（2026-10-01 第二轮）：defer_warning 返回三态，deferred 只在「真入队/真抑制」
        # 为 True；「追加失败」为 False 即不占 dedup 窗，让下次同 key 调用还能重试（#123 R4
        # 同款尺子：不是真发送就不占窗）。
        status = defer_warning(subject, body, from_prefix=from_prefix, dry_run=dry_run)
        return {"tier": tier, "email": False, "telegram": False, "feishu": False,
                "deferred": status in ("enqueued", "suppressed"), "defer_status": status}
    res = send(subject, body, severe=(tier == TIER_CRITICAL), dry_run=dry_run,
               from_prefix=from_prefix, feishu_group=feishu_group,
               reply_to_message_id=reply_to_message_id,
               ledger_tier=tier, ledger_key=ledger_key, ledger_group=feishu_group,
               budget_exempt=(tier == TIER_CRITICAL), dedup_window=dedup_window)
    # 2026-11-30 体检 P1-3: in-process critical 调用方同样登记 open 事件。
    if (tier == TIER_CRITICAL and not dry_run and not res.get("suppressed")
            and ledger_key
            and any(res.get(ch) for ch in ("email", "telegram", "feishu"))):
        mark_critical_episode_open(ledger_key, subject)
    return {"tier": tier, **res}


def _tier_send_ok(res: dict, tier: str) -> bool:
    """#132 审 C-1（2026-10-01）tier 分支「发送成功才占窗」判定，对齐通用路径 and ok 契约。

    - critical：send() 真实渠道发出（任一 email/telegram/feishu True）；dry_run 由
      调用方 guard（not args.dry_run）挡在外面，传进来 res 也带 tier 键需排除。
    - warning：defer_warning 返回三态——「enqueued」（真入 buffer）/「suppressed」（内部
      4h 指纹窗抑制，计数已累计）视为已成功路由=可占窗；「append_failed」（buffer 写失败）
      视为未发送成功=绝不占窗（#123 R4 同款：不是真发送就不占窗，让下次同 key 重试）。
      注：defer_warning 内部 4h 指纹窗 与 main 层通用 notify_dedup.json 窗是两套独立窗，
      「占窗只压制重试轰炸不吞本轮到 buffer 条目」的旧措辞已被实测证伪（append 失败也
      占窗会让后续同 key 调用在 check_dedup 被挡，消息既没进 buffer 也无送达路径），
      故以 defer_status 为准而非恒 True。
    - info：log_info 已落 dashboard。
    """
    if tier == TIER_CRITICAL:
        return any(res.get(ch) for ch in ("email", "telegram", "feishu"))
    if tier == TIER_WARNING:
        return res.get("defer_status") in ("enqueued", "suppressed")
    if tier == TIER_INFO:
        return bool(res.get("info_logged"))
    return True


def _main_impl(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="update_all 监控通知（邮件 + Telegram + alerts 文件）"
    )
    parser.add_argument("subject", nargs="?", default="",
                        help="主题（--agent-done 模式下为结论摘要；--flush-warnings 模式可省略）")
    parser.add_argument("body", nargs="?", default="", help="正文（HTML，邮件原样发送；Telegram 转纯文本）。"
                        "--agent-done 模式下可省略")
    parser.add_argument("--severe", action="store_true",
                        help="严重标记：用于 write_alert 语义（2026-07-20 改造：不再修改 subject 前缀）")
    parser.add_argument("--tier", choices=[TIER_CRITICAL, TIER_WARNING, TIER_INFO], default=None,
                        help="告警三级分级（2026-08-24）：critical=立即邮件+飞书 alert 群；"
                             "warning=入 buffer 由 --flush-warnings 30min 聚合批发；"
                             "info=只记 dashboard(data/alerts/info_log.jsonl) 不推送。"
                             "缺省=走原 send() 行为（向后兼容，既有调用方零改动）")
    parser.add_argument("--flush-warnings", action="store_true",
                        help="批发 warning 聚合 buffer 中满 30min 窗口的条目（schedule_monitor/"
                             "monitor_72h 每轮尾部调用），发送成功才清已发条目")
    parser.add_argument("--flush-digest", action="store_true",
                        help="批发摘要 buffer 中当日到期(>=23:25, 当日未发)或隔日 stale 的条目"
                             "（schedule_monitor 每轮尾部调用，自门控：非 23:25 且无 stale 即静默）")
    parser.add_argument("--defer-digest", action="store_true",
                        help="把 positional subject/body 并入当日摘要 buffer"
                             "（monitor 行级预算吸收 / 恢复补列用；成功 rc=0，失败 rc=1 供回批）")
    parser.add_argument("--digest-only", action="store_true",
                        help="非 severe 消息默认只并入当日摘要（23:25 一条出线，report 群+邮件），"
                             "不即时外发；摘要链路不可用/并入失败 ⇒ fail-open 直发 alert 群。"
                             "仅对告警群生效（主题含 [告警]/[恢复]/[监控] 或显式 --feishu-group alert）。"
                             "配合 --result-file 时 status=digested 表示已并入（调用方据此落状态，"
                             "防每轮重试刷 buffer）。")
    parser.add_argument("--escalation-only", action="store_true",
                        help="只跑 #196 升级档判定（连续 N 天仍异常 → critical），**不直发**首报；"
                             "供停摆通道「跨日同集合」轮复用（★2 批次2, 2026-10-28）："
                             "该轮谜面走摘要并档，升级档仍必须有机会发出。"
                             "非升级命中 ⇒ status=noop, rc=0")
    parser.add_argument("--digest-category", default=None, metavar="CAT",
                        help="配合 --defer-digest：吸收条目的类别标注（如 r2/deploy/recovery）")
    parser.add_argument("--alert-issue", help="写 data/alerts/latest.md，值为问题一句话")
    parser.add_argument("--alert-log", help="配合 --alert-issue，日志文件路径")
    parser.add_argument("--agent-done", metavar="NAME", default=None,
                        help="agent 完成通知模式：NAME=agent 名，subject=结论摘要。"
                             "发邮件(+TG)直达用户绕过主控队列，5min 去重防轰炸。"
                             "用于解决 SendMessage/task-notification 丢失率高的问题")
    parser.add_argument("--dedup-key", help="去重 key：同 key 在 --dedup-window 秒内不重发（suppress 静默退出 0）。"
                        "用于 intraday 等 15min 周期任务防 R2 偶发失败轰炸（写入 data/notify_dedup.json）")
    parser.add_argument("--dedup-window", type=int, default=1800, help="去重窗口秒数（默认 1800=30min）")
    parser.add_argument("--dry-run", action="store_true",
                        help="不真发，只 print 到 stderr（#184：也不写 latest.md）")
    parser.add_argument("--from-prefix", default=None,
                        help="邮件发件人名前缀（如 [告警]/[完成]/[恢复]）；"
                             "None/空=默认 '信号实验室监控'，非空 -> '<prefix> 信号实验室'")
    parser.add_argument("--feishu-group", default=None, metavar="KEY",
                        help="飞书群 key 显式覆盖自动路由：alert=运维群 / agent_done=开发群"
                             " / report=报告群 / follow=跟单群。默认按 severe/[告警]/[完成]/[恢复] 自动映射")
    parser.add_argument("--feishu-only", action="store_true",
                        help="调试用：只发飞书（跳过邮件/Telegram）")
    parser.add_argument("--reply-to-message-id", default=None, metavar="ID",
                        help="飞书引用回复：把消息作为对指定消息 ID 的引用回复发送"
                             "（body 加 reply_to_message_id，回复挂靠在原消息下方，"
                             "任务状态可挂靠追踪）。仅飞书应用模式生效，email/telegram 忽略")
    parser.add_argument("--result-file", default=None, metavar="PATH",
                        help="把本次真实发送结果写成 JSON（status=sent/suppressed/failed/"
                             "noop/dry_run + detail + tier + channels + dedup_key）。"
                             "调用方据此判「真发出」, 不再解析 stderr 字符串（2026-10-21）")
    parser.add_argument("--ops-event-refs", default=None, help="Single operations event JSON reference; source_run nullable")
    parser.add_argument("--recover-key", default=None, metavar="KEY",
                        help="critical 事件恢复: open 事件才补一条 [恢复](并入当日摘要, 不单独发邮件);"
                             "生产脚本成功路径调用, 无 open 事件则 noop rc=0")
    args = parser.parse_args(argv)
    global _RESULT_FILE
    _RESULT_FILE = args.result_file

    if args.recover_key:
        return _recover_episode_cli(args)

    # warning 聚合批发模式（schedule_monitor/monitor_72h 每轮尾部调用）
    if args.ops_event_refs is not None:
        try:
            if args.flush_warnings or args.flush_digest or args.agent_done or args.escalation_only:
                raise ValueError("ops refs require a single source payload")
            res = _ops_route(args.subject, args.body, args.ops_event_refs, tier=args.tier,
                             dry_run=args.dry_run, digest=args.defer_digest or args.digest_only,
                             from_prefix=args.from_prefix, feishu_only=args.feishu_only)
        except (ValueError, TypeError) as exc:
            return _finish(1, "failed", str(exc))
        rc = _finish(0, res["status"], "ops event routing", tier=args.tier, channels=res,
                     dedup_key=args.dedup_key)
        _OUTCOME.update({k: v for k, v in res.items() if k not in OPS_CHANNELS})
        print("[notify][ops] result: " + json.dumps(_OUTCOME, ensure_ascii=False), file=sys.stderr)
        return rc
    if args.flush_warnings:
        r = flush_warning_batch(dry_run=args.dry_run)
        print(f"[notify] flush-warnings: {r}", file=sys.stderr)
        # #309 F2 P1(2026-10-26): status 如实上报「这批批发邮件到底发没发出」
        # (sent/noop) —— 只改结果文件的状态标注, **不碰任何发送语义**; 调用方据此
        # 把批发的 1 封计入「本轮告警邮件数」(旧版恒 noop ⇒ 漏计 ⇒ 同轮重复发信)。
        # 批次3-B(2026-10-28): 并入摘要成功亦为「已处置」但**没有邮件发出** ⇒ status
        # 单独报 "digested"(schedule_monitor 的 _flush_alert_mail_delta 只认 sent ⇒
        # 本批不计入「本轮告警邮件数」, 与事实一致)。
        _st = ("digested" if r.get("digested")
               else ("sent" if r.get("sent_batch") else "noop"))
        return _finish(0, _st, f"flush-warnings: {r}")

    # 摘要批发模式（#245 批2；schedule_monitor 每轮尾部调用，自门控静默 no-op）
    if args.flush_digest:
        r = flush_digest(dry_run=args.dry_run)
        print(f"[notify] flush-digest: {r}", file=sys.stderr)
        # 同上(#309 F2 P1): 摘要批发真发出 1 封 ⇒ status=sent, 供调用方计数。
        return _finish(0, "sent" if r.get("sent") else "noop",
                       f"flush-digest: {r}")

    # 摘要吸收模式（#245 批2）：monitor 行级预算吸收 / 恢复补列直接入 buffer
    if args.defer_digest:
        _dg_cat = args.digest_category or "unmapped"
        # #245 批2 F1 订正(2026-10-10): ALERT_BUDGET_DISABLE=1 = L2 全链总开关 ⇒ 本 CLI
        # 亦 no-op(不写 buffer), 回滚时 buffer 逐字节回现状(空)。rc=0=调用方不重试。
        if os.environ.get("ALERT_BUDGET_DISABLE") == "1":
            print(f"[notify][digest] ALERT_BUDGET_DISABLE=1 → 已停用, 不并入摘要 buffer "
                  f"category={_dg_cat}: {args.subject[:80]}", file=sys.stderr)
            return _finish(0, "noop", "defer-digest: ALERT_BUDGET_DISABLE=1")
        if args.dry_run:
            print(f"[notify][digest][dry-run] 模拟并入摘要 buffer category={_dg_cat}: "
                  f"{args.subject[:80]}", file=sys.stderr)
            return _finish(0, "dry_run", "defer-digest dry-run")
        if _absorb_to_digest(args.subject, args.body, key=None, category=_dg_cat,
                             from_prefix=args.from_prefix, bump_hits=True):
            print(f"[notify][digest] 已并入摘要 buffer category={_dg_cat}: "
                  f"{args.subject[:80]}", file=sys.stderr)
            # ★2 批次2(2026-10-28, 2d): 成功并入 = `digested`(与 gate 路径 L3541 对齐)。
            # 旧 `noop` 会被 _send_notify(只认 sent/digested) 判成「未送达」⇒ rc=4 假 SEVERE
            # + 签名不落盘 ⇒ 每 15min 重试。影响面已全量 grep(defer-digest 调用方=monitor
            # 两处 + 测试, 均只判 rc/落 buffer, 无人依赖 status=="noop")。
            return _finish(0, "digested", "defer-digest: 已并入摘要 buffer")
        print(f"[notify][digest] 并入失败 category={_dg_cat}: {args.subject[:80]}", file=sys.stderr)
        return _finish(1, "failed", "defer-digest: 并入失败")

    # 三级分级路由（--tier 显式指定时走分级入口；缺省保持原 send() 行为向后兼容）
    # #132 审 C-1（2026-10-01）：此前 tier 分支在通用 check_dedup 之前 return 0，
    # --dedup-key/--dedup-window 被静默丢弃（假降噪）。既有调用方 with_lock.py L114 /
    # staticdata_sync.sh L248 / staticdata_backup_async.sh L394 均显式传 --tier+--dedup-key
    # 组合且语义=期望去重生效，无任何调用方依赖「--tier 不去重」。修复=tier 分支内补
    # 上与通用路径一致的 dedup 语义：发送前 check_dedup（窗口内 suppress 返回 0 不阻塞
    # 调用方），发送成功后 update_dedup（占窗）。dry-run 不走去重（与通用路径 L2140 同
    # 口径，自测需看到发送日志）。
    if args.tier:
        # 停摆级通道: 窗径统一走 stall_dedup_window() —— 2h 地板; 调用方显式 0
        # (脚本自管闸门, 新集合立即报)原样保留, 否则会吞真故障判别维度。
        _tier_win = adr.stall_dedup_window(args.dedup_window) \
            if adr.is_stall_key(args.dedup_key) else args.dedup_window
        if args.dedup_key and not args.dry_run and check_dedup(args.dedup_key, _tier_win):
            print(f"[notify][tier={args.tier}] dedup 窗口内 suppress "
                  f"key={args.dedup_key}", file=sys.stderr)
            adr.record_suppression(mechanism="dedup", key=args.dedup_key,
                                   reason=f"tier 路径 dedup 窗 {_tier_win}s 内",
                                   repo=Path(os.environ.get("REPO") or REPO))
            return _finish(0, "suppressed", "tier dedup 窗口内 suppress",
                           tier=args.tier, dedup_key=args.dedup_key)
        res = send_tiered(args.subject, args.body, tier=args.tier, dry_run=args.dry_run,
                          from_prefix=args.from_prefix, feishu_group=args.feishu_group,
                          reply_to_message_id=args.reply_to_message_id,
                          ledger_key=args.dedup_key)
        print(f"[notify][tier={args.tier}] 路由完成：{res}", file=sys.stderr)
        # P1-1 契约（发送成功才占窗，失败不占下次可重发）：tier 分支按 tier 判定成功
        #（critical=真实渠道发出；warning/info=已本地处理）。不动通用路径 L2157 的 and ok。
        _tier_ok = _tier_send_ok(res, args.tier)
        if args.dedup_key and not args.dry_run and _tier_ok:
            update_dedup(args.dedup_key)
        # critical 且带 --alert-issue 仍写 latest.md（与原 severe 语义对齐）；dry-run 由
        # write_alert 内部守卫挡下（#184，不落盘）
        if args.tier == TIER_CRITICAL and args.alert_issue:
            write_alert(args.alert_issue, args.body or args.subject, log_path=args.alert_log,
                        dry_run=args.dry_run)
        _tier_status = "dry_run" if args.dry_run else ("sent" if _tier_ok else "failed")
        return _finish(0, _tier_status, f"tier={args.tier} 路由完成",
                       tier=args.tier, channels=res, dedup_key=args.dedup_key)

    # agent 完成通知模式：subject=结论摘要，直达用户绕过主控队列
    if args.agent_done:
        results = notify_agent_done(args.agent_done, args.subject, dry_run=args.dry_run,
                                    feishu_group=args.feishu_group,
                                    reply_to_message_id=args.reply_to_message_id)
        if results.get("suppressed"):
            return _finish(0, "suppressed", "agent-done 5min 窗口内 suppress",
                           tier="info", channels=results)
        ok = [ch for ch, v in results.items() if v]
        # 告警噪音根治 2026-09-11: telegram 未配置不计入"未发出"(未配置=跳过非失败), 与 _mirror_severe 同口径
        fail = [ch for ch, v in results.items()
                if not v and ch != "suppressed" and (ch != "telegram" or telegram_configured())]
        if ok:
            # dry-run 模拟成功不当真发(2026-12-05): 标注只加在 dry-run 分支;
            # 真发路径字符串逐字冻结, 且必须保留连续子串「已发出」(notify_sent.py 判据)。
            _sim = "(dry-run 模拟,未真发)" if args.dry_run else ""
            print(f"[notify][agent-done] 汇总：已发出{_sim} {'/'.join(ok)}"
                  + (f"（未发出：{'/'.join(fail)}）" if fail else ""), file=sys.stderr)
        else:
            print(f"[notify][agent-done] 汇总：全部渠道未发出（{'/'.join(fail) or '无渠道'}）", file=sys.stderr)
        return _finish(0, "dry_run" if args.dry_run else ("sent" if ok else "failed"),
                       "agent-done 路由完成", tier="info", channels=results)

    # #123 R4(2026-10-01): staticdata 备份失败分级——staticdata_backup_async.sh 被并发
    # 改动占用, 分级落在 notify.py 调用侧(dedup_key=staticdata_backup_fail 时拦截)。
    # 原逻辑: 任何 STATICDATA_FAIL -> --severe 全渠道直发(dedup 3600=1h); 09-30 预算
    # 耗尽单日 fail 仍轰炸邮件。新逻辑: 强制 dedup 21600(6h, 晚间备份每轮 ~30min 内不再
    # 逐轮轰炸) + r4_staticdata_grade 分级——连续 >=2 天未追平(真 R2 备份缺口) -> SEVERE
    # 直发; 单日预算耗尽已追平(心跳 ok)/单日未追平(迁移期一次性) -> info 只记 dashboard
    # 不推送。判定函数 scripts/alert_denoise_rules.py:r4_staticdata_grade。
    if args.dedup_key == "staticdata_backup_fail":
        _r4_repo = Path(os.environ.get("REPO") or REPO)
        _r4_hb = _r4_repo / "data" / "staticdata_backup_heartbeat.json"
        _r4_st = _r4_repo / "data" / "staticdata_backup_fail_state.json"
        _r4_tier, _r4_reason = adr.r4_staticdata_grade(_r4_hb, _r4_st, datetime.now())
        # #282 审查 MF(2026-10-22): `staticdata_backup_fail` 虽是停摆级键, 但它是**低频高危**
        # 事件(连续 >=2 天未追平才到 severe 档), 2h 地板只会把提醒量从 4 条/天推到 12 条/天,
        # 与降噪目标相反 ⇒ 本键**保持原 6h 窗(21600s)**, 不跟停摆通道的 2h 地板走。
        # 其他停摆键的 2h 直发不受影响(它们在通用路径, 不走 R4 分支)。
        # 去重仍必须做: R4 提前 return, 不走后面的通用 dedup, 不在这里判就等于每次调用都重发。
        _r4_win = 21600
        if not args.dry_run and check_dedup(args.dedup_key, _r4_win):
            print(f"[notify][r4] staticdata_backup_fail {_r4_win}s 窗口内已发, suppress",
                  file=sys.stderr)
            adr.record_suppression(
                mechanism="stall_dedup",
                key=args.dedup_key,
                reason=f"R4 staticdata {_r4_win}s 窗口内已发",
                repo=Path(os.environ.get("REPO") or REPO))
            return _finish(0, "suppressed", f"R4 staticdata {_r4_win}s 窗口内 suppress",
                           tier=_r4_tier, dedup_key=args.dedup_key)
        print(f"[notify][r4] staticdata_backup_fail 分级={_r4_tier}: {_r4_reason}", file=sys.stderr)
        if _r4_tier == "severe":
            results = send_tiered(args.subject, args.body, tier=TIER_CRITICAL,
                                  dry_run=args.dry_run, from_prefix=args.from_prefix,
                                  feishu_group=args.feishu_group,
                                  reply_to_message_id=args.reply_to_message_id,
                                  ledger_key=args.dedup_key,
                                  dedup_window=args.dedup_window)
        else:
            results = send_tiered(args.subject, args.body, tier=TIER_INFO,
                                  dry_run=args.dry_run, from_prefix=args.from_prefix,
                                  feishu_group=args.feishu_group,
                                  reply_to_message_id=args.reply_to_message_id)
        # P1-1 契约(2026-10-01 R4 补审修复): 发送成功才更新 dedup——severe 任一渠道真发出
        # 才占 21600s 窗(与通用路径 L2150 `and ok` 同构); 全渠道失败不更新, 下次调用可重试
        # (防 staticdata 备份失败告警在发送故障时被静默 suppress 吞掉)。info 级只记 dashboard
        # 不推送, 渠道全 False 不占窗(也不占 severe 窗)。按渠道字段过滤 send_tiered 返回里的
        # 非渠道键(tier/info_logged/deferred), 防 `any(results.values())` 被 info_logged 误判。
        _r4_sent = [ch for ch, v in results.items()
                    if v and ch in ("email", "telegram", "feishu")]
        if args.dedup_key and not args.dry_run and _r4_sent:
            update_dedup(args.dedup_key)
        if args.alert_issue:
            write_alert(args.alert_issue, args.body, log_path=args.alert_log,
                        dry_run=args.dry_run)
        if args.dry_run:
            _r4_status = "dry_run"
        elif results.get("suppressed"):
            # #282(A): 停摆通道 2h 窗内 suppress = 已处置, 不是失败(否则调用方日志误报)
            _r4_status = "suppressed"
        elif _r4_sent:
            _r4_status = "sent"
        elif _r4_tier == "info":
            _r4_status = "noop"  # info 级只记 dashboard, 不外发=设计行为
        else:
            _r4_status = "failed"
        return _finish(0, _r4_status, f"R4 staticdata 分级={_r4_tier}: {_r4_reason}",
                       tier=_r4_tier, channels=results, dedup_key=args.dedup_key)

    # #160 收口 R7①(2026-10-05, 用户拍板「连续 2 天 FAIL 升 critical」): r2_consistency
    # (§22 三站一致性巡检, check_r2_consistency.sh 包装器) 连续失败天数分级。分级落在
    # notify.py 调用侧(同上方 R4 staticdata_backup_fail 先例, 包装器只管照常调用):
    #   首日失败  → 本块不拦截, 落回下方通用 --severe 路径(与历史行为一字不差)
    #   连续>=2天 → 拦截改发 critical(独立 dedup key, 不被首日 6h 窗吞; 邮件 + 飞书 alert 群
    #               = severe 同渠道, subject 显式标注「连续 N 天」防被单次噪音淹没)
    #   成功日不调用 notify → 「连续」按自然日间隔判定, 见 r7_r2_consistency_escalate。
    if args.dedup_key == adr.R2_CONSISTENCY_DEDUP_KEY and not args.dry_run:
        _r7_repo = Path(os.environ.get("REPO") or REPO)
        _r7_state = _r7_repo / "data" / "r2_consistency_fail_state.json"
        _r7_tier, _r7_days, _r7_reason = adr.r7_r2_consistency_escalate(_r7_state, datetime.now())
        print(f"[notify][r7] r2_consistency 连续失败分级={_r7_tier}({_r7_days}天): {_r7_reason}",
              file=sys.stderr)
        if _r7_tier == TIER_CRITICAL:
            if check_dedup(adr.R2_CONSISTENCY_ESCALATED_DEDUP_KEY, args.dedup_window):
                # 2026-10-21 告警黑洞根因修: 升级档抑制窗**只抑制「同一对象的重复升级」**,
                # 不得 `return 0` 吞掉普通首报通道。此前此处直接返回 ⇒ 升级窗内新对象/首报
                # 全被吞(病灶同 #196 下方)。现改为落回普通路径: 普通路径按 args.dedup_key +
                # args.dedup_window 自行判重, 语义由对象自己的窗决定(通常与原行为一致)。
                print("[notify][r7] 升级档窗口内已发, 本次不重复升级; 落回普通路径自行判重",
                      file=sys.stderr)
                adr.record_suppression(
                    mechanism="escalation_window", key=adr.R2_CONSISTENCY_ESCALATED_DEDUP_KEY,
                    reason="R7 升级档窗口内, 落回普通路径",
                    repo=Path(os.environ.get("REPO") or REPO))
            else:
                _r7_subject = f"[告警] §22 三站一致性校验失败(连续 {_r7_days} 天, 升级 critical)"
                _r7_body = (f"<b>连续失败升级</b>: {_r7_reason} —— 单次失败已升级为持续缺口, "
                            f"需人工排查(问题明细见下)。<br>" + (args.body or ""))
                results = send_tiered(_r7_subject, _r7_body, tier=TIER_CRITICAL,
                                      dry_run=args.dry_run, from_prefix=args.from_prefix,
                                      feishu_group=args.feishu_group,
                                      reply_to_message_id=args.reply_to_message_id)
                print(f"[notify][r7] 升级档路由完成：{results}", file=sys.stderr)
                _r7_ok = _tier_send_ok(results, TIER_CRITICAL)
                if _r7_ok:
                    # 升级档占独立窗 + 同步占首日窗: 让 schedule_monitor 的同实例去重
                    # (r7_r2_consistency_wrapper_alerted 读 r2_consistency_fail)也看到
                    # 「包装器通道本次已发」, 防 monitor 汇总通道在升级日再复述一封。
                    update_dedup(adr.R2_CONSISTENCY_ESCALATED_DEDUP_KEY)
                    update_dedup(args.dedup_key)
                if args.alert_issue:
                    write_alert(args.alert_issue, _r7_body, log_path=args.alert_log,
                                dry_run=args.dry_run)
                return _finish(0, "dry_run" if args.dry_run else ("sent" if _r7_ok else "failed"),
                               f"R7 升级档(连续{_r7_days}天)路由完成", tier=TIER_CRITICAL,
                               channels=results, dedup_key=args.dedup_key)

    # #196(F1 族「巡检/链路自身死亡」, 2026-10-05, 用户拍板 #196③): 两个新通道同样上
    # 「连续 3 天仍异常 → 升 critical」档(口径同上方 R7, 先例 R7/R4, 只是阈值 3 天而非 2)。
    #   首日/单次  → 本块不拦截, 落回下方通用 --severe 路径(与历史行为一字不差)
    #   连续>=3天  → 拦截改发 critical(独立 dedup key, 不被首日 6h 窗吞; 邮件 + 飞书 alert 群,
    #               subject 显式标注「连续 N 天」防被单次噪音淹没)
    #   成功日不调用 notify → 「连续」按自然日间隔判定, 见 alert_denoise_rules.consecutive_days_escalate。
    # ⚠️ memory alert-denoise-keep-fault-discriminator: 升级的是**真故障判别维度**——
    #    ①云上 unit 巡检漂移连续 3 天未清(=人工处置超时) ②云上 failed unit 连续 3 天未清
    #    (=某守护链路持续死亡)。两者都是「巡检/链路自身死亡」真故障, 非噪音。
    # 每通道带自己的升档天数常量(#202 P3-a: 此前两通道都硬传 FAILED_UNITS_ESCALATE_DAYS,
    # PATROL_DRIFT_ESCALATE_DAYS 定义悬空; 现值同为 3 故行为逐位不变, 改后各引用各的常量防漂移)。
    # 每通道带**自己的升级档抑制窗**(#264 收口 2026-10-16, 审查边界差集①): failed-unit 用
    # adr.ESCALATED_DEDUP_WINDOW_SECONDS(72h, 件A 实测锚定); patrol_drift 保持其原 6h 窗
    # (adr.PATROL_DRIFT_ESCALATED_DEDUP_WINDOW_SECONDS = cloud_unit_patrol.sh 的 21600) ——
    # 该通道不在 RCA 病灶范围且现网零升级流量, 不并入 72h 统一档(见 adr 常量注释)。
    _ESCALATE_CHANNELS = {
        adr.PATROL_DRIFT_DEDUP_KEY: (
            adr.PATROL_DRIFT_ESCALATED_DEDUP_KEY, "cloud_unit_patrol_drift_state.json",
            "#191 云上 unit 巡检漂移持续未清", adr.PATROL_DRIFT_ESCALATE_DAYS,
            adr.PATROL_DRIFT_ESCALATED_DEDUP_WINDOW_SECONDS),
        adr.FAILED_UNITS_DEDUP_KEY: (
            adr.FAILED_UNITS_ESCALATED_DEDUP_KEY, "failed_units_patrol_state.json",
            "云上 failed unit 持续未清", adr.FAILED_UNITS_ESCALATE_DAYS,
            adr.ESCALATED_DEDUP_WINDOW_SECONDS),
    }
    # ★2 批次2(2026-10-28): `--escalation-only --dry-run` 也必须跑到「分级=critical」这行,
    # 否则「升级档没被杀」无法离线取证(E2-3)。dry-run 分支只打印、不发不占窗, 见下。
    if args.dedup_key in _ESCALATE_CHANNELS and (not args.dry_run or args.escalation_only):
        (_esc_escalated_key, _esc_state_name, _esc_label,
         _esc_escalate_days, _esc_window) = _ESCALATE_CHANNELS[args.dedup_key]
        _esc_repo = Path(os.environ.get("REPO") or REPO)
        # #264 件B: 有界滚动窗口「近 N 天出现天数」(判据事件化) —— 判据原挂 systemd 持久
        # failed 状态, 条件挂着不消时「连续天数」单调递增无上界(实测 8 天仍在涨)。
        _esc_tier, _esc_days, _esc_first = adr.consecutive_days_escalate(
            _esc_repo / "data" / _esc_state_name, datetime.now(),
            _esc_escalate_days, log_prefix="[notify][196]",
            rolling_window_days=adr.ESCALATE_ROLLING_WINDOW_DAYS,
            persist=not args.dry_run)
        print(f"[notify][196] {args.dedup_key} 近{adr.ESCALATE_ROLLING_WINDOW_DAYS}天异常分级="
              f"{_esc_tier}({_esc_days}天)", file=sys.stderr)
        if _esc_tier == TIER_CRITICAL:
            # #264 件A: 升级档改判**该通道自己的独立抑制窗**(_esc_window), 不再复用调用方的
            # 首报窗。病灶: failed_units 首报窗=0(为「集合有变立即报」), 升级档沿用它
            # ⇒ check_dedup(key, 0) 恒放行 ⇒ 升级 critical 永不被抑制(10-15 单日 6 封, 6 天 19 封)。
            # 改后: 同档 ≤1 封/_esc_window(failed-unit=72h 实测锚定; patrol_drift=原 6h, 收口见上);
            # 首报「新增立即报」不受影响(仍走 window=0 的普通路径)。
            if args.dry_run:
                # dry-run: 只证明「升级档判定跑到了 critical」, 绝不发送、绝不占窗。
                print(f"[notify][196] dry-run: 升级档将发 critical(subject 略), "
                      f"未真发、未占窗(近 {adr.ESCALATE_ROLLING_WINDOW_DAYS} 天出现 "
                      f"{_esc_days} 天)", file=sys.stderr)
                return _finish(0, "dry_run", f"#196 升级档({_esc_days}天) dry-run",
                               tier=TIER_CRITICAL, dedup_key=args.dedup_key)
            if check_dedup(_esc_escalated_key, _esc_window):
                # 2026-10-21 告警黑洞根因修(云上 7 天零 failed-unit 告警,P0):
                # 病灶: 升级档 72h 窗内 suppress 直接 `return 0`, 位于普通首报路径**之前**
                #   ⇒ 72h 内任何**新增 failed unit 的首报**都被吞(10-19 11:00 后彻底黑洞)。
                # 语义边界: 72h 窗只能抑制「同一对象的重复升级」, 不能抑制首报/新对象。
                # 修法: 升级档抑制时**落回普通路径**, 由 args.dedup_key + args.dedup_window
                #   (failed_units 调用方显式传 0=集合有变立即报)自行判重 ⇒ 首报立即恢复,
                #   重复升级仍被 _esc_window 抑制(不会多打一封)。
                print("[notify][196] 升级档窗口内已发, 本次不重复升级; 落回普通路径自行判重",
                      file=sys.stderr)
                adr.record_suppression(
                    mechanism="escalation_window", key=_esc_escalated_key,
                    reason="#196 升级档窗口内, 落回普通路径",
                    repo=Path(os.environ.get("REPO") or REPO))
            else:
                _esc_subject = (f"[告警] {_esc_label}(近 {adr.ESCALATE_ROLLING_WINDOW_DAYS} 天出现 "
                                f"{_esc_days} 天, 升级 critical)")
                _esc_body = (f"<b>持续异常升级</b>: 该异常自 {_esc_first} 起, 近 "
                             f"{adr.ESCALATE_ROLLING_WINDOW_DAYS} 天里已出现 {_esc_days} 天未清除"
                             f"(首日已严重告警, 今升 critical —— 说明人工处置超时, 需立即介入)。<br>"
                             + (args.body or ""))
                results = send_tiered(_esc_subject, _esc_body, tier=TIER_CRITICAL,
                                      dry_run=args.dry_run, from_prefix=args.from_prefix,
                                      feishu_group=args.feishu_group,
                                      reply_to_message_id=args.reply_to_message_id,
                                      ledger_key=args.dedup_key,
                                      dedup_window=args.dedup_window)
                print(f"[notify][196] 升级档路由完成：{results}", file=sys.stderr)
                _esc_ok = _tier_send_ok(results, TIER_CRITICAL)
                if _esc_ok:
                    # 升级档占独立窗 + 同步占首日窗(与 R7 同构: 让 schedule_monitor 的同实例去重
                    # patrol_wrapper_alerted 也看到「包装器通道本次已发」, 防汇总通道升级日再复述)
                    update_dedup(_esc_escalated_key)
                    update_dedup(args.dedup_key)
                if args.alert_issue:
                    write_alert(args.alert_issue, _esc_body, log_path=args.alert_log,
                                dry_run=args.dry_run)
                return _finish(0, "dry_run" if args.dry_run else ("sent" if _esc_ok else "failed"),
                               f"#196 升级档({_esc_days}天)路由完成", tier=TIER_CRITICAL,
                               channels=results, dedup_key=args.dedup_key)

    # ★2 批次2(2026-10-28): `--escalation-only` —— 只跑升级判定, 不直发。
    # 位置硬约束: 必须在 `_ESCALATE_CHANNELS` 块**之后**(升级档有机会发出)、通用 dedup
    # **之前**(不得让首报窗把只跑升级的调用静默成「已告警」)。走到这里 = 升级档没命中/
    # 被升级窗抑制/非升级通道 ⇒ 本轮不直发, rc=0。
    if args.escalation_only:
        print("[notify][escalation-only] 仅跑升级判定, 未直发", file=sys.stderr)
        return _finish(0, "noop", "escalation-only: 仅跑升级判定, 未直发",
                       dedup_key=args.dedup_key)

    # 去重检查：window 内已告警过则 suppress 静默退出（返回 0，不阻塞调用方）
    # dry-run 不走去重（测试用，需看到发送日志）
    # #282(A): 停摆级键窗径统一走 stall_dedup_window() —— 非零窗给 2h 地板
    # (传更大窗口如 deploy_consecutive_fail 6h 保持原样不缩短); 调用方显式 0
    # (check_failed_units.py / d1_sync_state.py 脚本自管闸门)原样保留, 不吞「新增立即报」。
    _eff_win = adr.stall_dedup_window(args.dedup_window) \
        if adr.is_stall_key(args.dedup_key) else args.dedup_window
    if args.dedup_key and not args.dry_run and check_dedup(args.dedup_key, _eff_win):
        adr.record_suppression(mechanism="dedup", key=args.dedup_key,
                               reason=f"通用 dedup 窗 {_eff_win}s 内",
                               repo=Path(os.environ.get("REPO") or REPO))
        return _finish(0, "suppressed", "普通路径 dedup 窗口内 suppress",
                       tier=("critical" if args.severe else "notice"),
                       dedup_key=args.dedup_key)

    results = send(args.subject, args.body, severe=args.severe, dry_run=args.dry_run,
                   from_prefix=args.from_prefix, feishu_group=args.feishu_group,
                   feishu_only=args.feishu_only,
                   reply_to_message_id=args.reply_to_message_id,
                   ledger_tier=("critical" if args.severe else "notice"),
                   ledger_key=args.dedup_key, ledger_group=args.feishu_group,
                   dedup_window=args.dedup_window, digest_only=args.digest_only)
    # 2026-11-30 体检 P1-3: critical 事件登记 open, 供生产脚本成功路径 --recover-key 闭环。
    if (not args.dry_run and args.severe and not results.get("suppressed")
            and args.dedup_key
            and any(results.get(ch) for ch in ("email", "telegram", "feishu"))):
        mark_critical_episode_open(args.dedup_key, args.subject)
    # #245 批2: gate 已把本条并入摘要 buffer(digested=True) → 不打印「已发出」、不 update_dedup、
    # 不 write_alert(未外发消息不该占窗/不该在最新告警页); rc 恒 0 契约不变。
    # 2026-10-22 审查 BLOCK-2: 独立态 `digested`(不再借用 noop) —— 摘要吸收 = 已处置(23:25 摘要
    # 交付), 调用方(check_failed_units)据此落签名、不判 rc=4, 修「假 SEVERE + 滑动窗永不过期」。
    if results.get("suppressed"):
        # 停摆通道在 send() 内部兜底抑制(直调 send() 的调用方也会走到这里)
        return _finish(0, "suppressed", "停摆通道 dedup 窗内 suppress",
                       tier=("critical" if args.severe else "notice"),
                       dedup_key=args.dedup_key)
    if results.get("digested"):
        return _finish(0, "digested", "已并入摘要 buffer(digested)",
                       tier=("critical" if args.severe else "notice"),
                       dedup_key=args.dedup_key)
    ok = [ch for ch, v in results.items() if v]
    # 告警噪音根治 2026-09-11: telegram 未配置不计入"未发出"(未配置=跳过非失败), 与 _mirror_severe 同口径
    fail = [ch for ch, v in results.items() if not v and (ch != "telegram" or telegram_configured())]
    if ok:
        # dry-run 模拟成功不当真发(2026-12-05): 标注只加在 dry-run 分支;
        # 真发路径字符串逐字冻结, 且必须保留连续子串「已发出」(notify_sent.py 判据)。
        _sim = "(dry-run 模拟,未真发)" if args.dry_run else ""
        print(f"[notify] 汇总：已发出{_sim} {'/'.join(ok)}"
              + (f"（未发出：{'/'.join(fail)}）" if fail else ""), file=sys.stderr)
    else:
        print(f"[notify] 汇总：全部渠道未发出（{'/'.join(fail) or '无渠道'}）", file=sys.stderr)

    # P1-1：发送成功才更新 dedup（失败不标记，下次可重发——避免偶发失败致该消息永久不发）
    if args.dedup_key and not args.dry_run and ok:
        update_dedup(args.dedup_key)

    if args.alert_issue:
        write_alert(args.alert_issue, args.body, log_path=args.alert_log,
                    dry_run=args.dry_run)

    return _finish(0, "dry_run" if args.dry_run else ("sent" if ok else "failed"),
                   "普通路径发送完成", tier=("critical" if args.severe else "notice"),
                   channels=results, dedup_key=args.dedup_key)


def main(argv: list[str] | None = None) -> int:
    """CLI 入口: 跑真实实现 + 把本次发送结果写 --result-file(调用方机器判定用)。

    2026-10-21 告警黑洞根因修: 调用方(check_failed_units / schedule_monitor)不得再解析
    stderr 字符串判断「是否真发出」——字符串匹配会把「抑制」「全渠道失败」都判成未发出。
    """
    _reset_outcome()
    global _RESULT_FILE
    _RESULT_FILE = None
    try:
        rc = _main_impl(argv)
    except Exception as e:  # noqa: BLE001
        _mark_outcome("failed", f"notify 内部异常: {type(e).__name__}: {e}")
        _write_result_file()
        raise
    _write_result_file()
    return rc


if __name__ == "__main__":
    sys.exit(main())
