#!/usr/bin/env python3
"""feishu_ws_listener.py - 飞书长连接常驻监听进程（接收群消息，落盘供主控整理待办）。

订阅 im.message.receive_v1 事件（长连接 WebSocket，免公网回调）。白名单需求群内消息
免前缀直接当需求接收；其他群保留关键词前缀过滤（全角/半角冒号都认）。合法需求落盘
data/feishu_requests/<ts>-<message_id>.json（含 ts/sender/chat_id/msg_type/content
明文）。launchd KeepAlive 常驻（com.trade.feishu-listener）。

- 凭证：config/feishu.json（gitignore）的 receive 段 + .env 的 FEISHU_APP_ID/FEISHU_APP_SECRET
  （存 /Users/linhuichen/code/trade-data/.env，从 .env 读不硬编码不 echo）。
- SDK：官方 lark-oapi（pip 已装，python3.11 需 >=1.1 才有 lark_oapi.ws）。探测
  lark_oapi.ws / lark_oapi.adapter.ws 两路径。
- 本地 MITM 代理自签证书：启动时把 macOS 系统信任证书导出 PEM（security 命令），设
  SSL_CERT_FILE + REQUESTS_CA_BUNDLE 指向它（requests/websockets 均读），解决
  CERTIFICATE_VERIFY_FAILED（不关闭证书校验，用系统信任链）。
- 落盘后主控侧 cron 轮询整理进 TASKS（见 docs/feishu-bot-integration-plan.md「接收落盘格式」）。
- 需求自动进待办 + 即时回执（2026-08-11 起主控零轮询）：合法需求落盘成功后，listener
  自己完成 ①追加待办到 TASKS.md `#### 待办` 小节（一行 `- [ ] (飞书 YYYY-MM-DD HH:MM) <摘要>`，
  git 落档持久化，主控开工/compact 恢复读 TASKS 即看到）②调 notify.py 发即时回执到开发群
  （agent_done=用户提需求所在群，**引用回复**用户那条具体消息 body 带
  reply_to_message_id=msg.message_id，文案「✅ 已收到你的需求：…，已纳入待办，主控将跟进
  处理」）。两动作均 best-effort：失败仅 log 不阻塞监听/落盘；notify 不可用时回执退化用
  send_receipt 直接回用户所在群。防重复：同一 message_id 只自动处理一次（进程内 Set +
  jsonl + 启动时载入历史 *.processed.json，SDK at-least-once 重推不重复进 TASKS/回执）。
- 跨群转发：报告群（report）的**人类用户**消息自动抄送一份到开发群（agent_done），带
  [转自报告群] 标记，且**同时按需求落盘进待办+回执**（2026-08-11 fix：报告群用户回复此前
  仅转发未进 TASKS，用户感知"回复未被处理"）；告警群（alert）的**人类用户**消息默认**不抄送**
  开发群（多为计划任务执行告警/恢复类问询，应留运维群），仅当带需求前缀（需求:/t:，全角/
  半角冒号都认，复用 _match_prefix）才抄送并带 [转自告警群] 标记。防循环铁律：只转发
  sender_type=='user'（人类用户），bot 自己（sender_type=='app'）发的告警/回执/转发消息
  一律不转发；取不到 sender_type 宁可不转发。message_id 进程内 Set + jsonl 落盘去重，
  SDK 重推不重复转发。转发 best-effort，失败仅 log 不阻塞落盘。
- 稳定性修复（2026-08-11，P0/P1/P2）：①P0-1 处理异常分级——可重试（瞬时 IO）退避重试，
  不可重试/重试耗尽落盘 *.pending.json + notify 告警运维群（severe），绝不静默丢消息；
  ②P0-2 启动自动补拉断线/重启窗口漏收消息（scripts/feishu_missed_fetch.py，TASKS㉟）；
  ③P1-4 防循环护栏：全链路只处理 sender_type=='user'（含白名单免前缀落盘路径）；
  ④P1-2 报告群纯闲聊转发开发群但不落盘不进待办（保守：不确定按真需求）；
  ⑤P2 回执有限重试 + TASKS.md append 文件锁（fcntl.flock）。

用法:
  python scripts/feishu_ws_listener.py [--once] [--no-ssl-workaround]
    --once        收到一条合法请求后退出（测试用）
    --no-ssl-workaround  跳过系统证书导出（纯净网络环境用）
"""
from __future__ import annotations

import fcntl
import json
import os
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).absolute().parent))
from pick_repo import data_root, code_root  # noqa: E402  (#384 批5: 两根唯一权威入口)
REPO = data_root()  # #384 批5: 布局派生数据根
CONFIG_PATH = REPO / "config" / "feishu.json"
# 日志进 trade-data/data/logs（与现有 launchd 任务一致；trade/data/logs 是历史 symlink 等价）
LOG_PATH = REPO / "data" / "logs" / "feishu_listener.log"  # #384 批5: 数据根派生, 不写死机器路径
# 系统信任证书导出 PEM（本地 MITM 代理自签证书信任用，runtime 文件不进 git）
CACERT_PATH = REPO / "data" / "feishu_cacert.pem"  # #384 批5: 同上
# 接收侧静默假死心跳戳（researcher #25 缺口 A；2026-08-24 语义升级=「WS 帧活性」）：
# listener 收到任意 WS 帧（服务端 PING/PONG 往返/事件，见 run_listener 的 _handle_message
# 包装 + handle 入口前置 touch）即更新 mtime。证明的是「连接活性」而非「需求消息流」——
# 健康连接每 120s ping 必有 PONG 回帧，安静期（群里无需求）心跳照常前进。schedule_monitor
# 维度⑨据此检测"进程在+连接在但收不到任何帧"的半死态——KeepAlive 和 auto_reconnect 都
# 发现不了 TCP 半开僵尸（用户群消息没回执没落盘且无告警）。阈值 24h（原注释"需求群低频，
# 夜间/周末无消息正常"的顾虑已随埋点前移消解：现在安静期心跳也前进，24h 无帧=真断）。
WS_LAST_EVENT_FILE = Path("/tmp/feishu_ws_last_event")
# 收到回执：飞书 open.feishu.cn（中国版域名）+ tenant_access_token 缓存（2h 有效，过期前 120s 刷新复用）
FEISHU_API_BASE = "https://open.feishu.cn"
_FEISHU_TOKEN_CACHE: dict = {"token": None, "expire_at": 0.0}
# 跨群转发去重：进程内 Set + 落盘 jsonl（SDK 长连接 at-least-once 可能重推，防重复转发）
FORWARD_DEDUP_PATH = REPO / "data" / "feishu_requests" / "forwarded_message_ids.jsonl"
_FORWARDED_IDS: set = set()


def log(msg: str) -> None:
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, file=sys.stderr)
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass


def load_env() -> dict:
    """读 .env 的 FEISHU_APP_ID/FEISHU_APP_SECRET（trade-data/.env 优先，trade/.env 兜底）。不 echo。"""
    env: dict = {}
    candidates = [
        REPO / ".env",         # 数据根
        code_root() / ".env",  # 代码根(单仓/无数据树时)
    ]
    for p in candidates:
        if not p.exists():
            continue
        try:
            for line in p.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
        except Exception:  # noqa: BLE001
            continue
        if env.get("FEISHU_APP_ID") and env.get("FEISHU_APP_SECRET"):
            break
    return env


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        log(f"config/feishu.json 不存在：{CONFIG_PATH}（跳过监听）。恢复："
            "cp config/feishu.json.example config/feishu.json 后重启 com.trade.feishu-listener")
        sys.exit(1)
    try:
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        log(f"config/feishu.json 解析失败：{e}。恢复：cp config/feishu.json.example "
            "config/feishu.json 重置后重启 com.trade.feishu-listener")
        sys.exit(1)


def _feishu_http_post_json(url: str, payload: bytes, headers: dict,
                           timeout: int = 5) -> dict:
    """POST JSON 到飞书 API。本地 MITM 代理自签证书致默认校验失败时，
    遇到 CERTIFICATE_VERIFY_FAILED 退化为不校验重试一次（仅飞书 API 调用）。"""
    req = urllib.request.Request(url, data=payload, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.URLError as e:
        reason = getattr(e, "reason", None)
        if not isinstance(reason, ssl.SSLCertVerificationError):
            raise
        log("回执：飞书 SSL 校验失败，退化为不校验重试一次（本地 MITM 代理）")
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            raw = resp.read().decode("utf-8", "replace")
    return json.loads(raw)


def _get_tenant_access_token() -> str | None:
    """获取飞书 tenant_access_token（带缓存，2h 有效，过期前 120s 刷新复用）。
    凭证从 .env 读（FEISHU_APP_ID/FEISHU_APP_SECRET，不 echo 不硬编码）。
    失败返回 None（调用方跳过回执，不阻塞）。"""
    now = time.time()
    if _FEISHU_TOKEN_CACHE["token"] and _FEISHU_TOKEN_CACHE["expire_at"] > now:
        return _FEISHU_TOKEN_CACHE["token"]
    env = load_env()
    app_id = env.get("FEISHU_APP_ID", "")
    app_secret = env.get("FEISHU_APP_SECRET", "")
    if not app_id or not app_secret:
        log("回执：未找到 FEISHU_APP_ID/FEISHU_APP_SECRET（.env），跳过回执")
        return None
    url = f"{FEISHU_API_BASE}/open-apis/auth/v3/tenant_access_token/internal"
    payload = json.dumps({"app_id": app_id, "app_secret": app_secret},
                         ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json; charset=utf-8"}
    try:
        data = _feishu_http_post_json(url, payload, headers, timeout=5)
    except Exception as e:  # noqa: BLE001
        log(f"回执：获取 tenant_access_token 失败（跳过回执，不阻塞）：{e}")
        return None
    if data.get("code") != 0:
        log(f"回执：token API 返回非 0：code={data.get('code')} msg={data.get('msg')}（跳过回执）")
        return None
    token = str(data.get("tenant_access_token", "") or "")
    if not token:
        log("回执：token 响应为空，跳过回执")
        return None
    expire = int(data.get("expire", 7200) or 7200)
    _FEISHU_TOKEN_CACHE["token"] = token
    _FEISHU_TOKEN_CACHE["expire_at"] = now + max(60, expire - 120)
    return token


# 发送/落盘有限重试（P0-1/P2）：3 次指数退避（1s/3s/7s），重试瞬时错误不重试确定性错误
_SEND_ATTEMPTS = 3
# 落盘/文件 IO 可重试异常（瞬时磁盘/权限类；解析类 TypeError/ValueError 为确定性错误不重试）
_RETRYABLE_SAVE_EXC = (OSError, IOError, TimeoutError, ConnectionError)


def send_receipt(chat_id: str, text: str, message_id: str | None = None) -> bool:
    """向 chat_id 回一条文本消息（收到回执）。best-effort：失败仅 log 不抛异常。
    POST im/v1/messages?receive_id_type=chat_id，body {"receive_id","msg_type","content"}。
    传入 message_id 时 body 加 "reply_to_message_id"（飞书引用回复，回复用户发的那条具体消息，
    用户连续发多条时每条都能看到对应「收到」回执）。
    P2：发送失败有限重试（3 次指数退避，重试瞬时网络/服务端错误，不重试确定性错误）。"""
    if not chat_id or not text:
        return False
    token = _get_tenant_access_token()
    if not token:
        return False
    url = f"{FEISHU_API_BASE}/open-apis/im/v1/messages?receive_id_type=chat_id"
    content = json.dumps({"text": text}, ensure_ascii=False)
    body = {"receive_id": chat_id, "msg_type": "text", "content": content}
    if message_id:
        body["reply_to_message_id"] = message_id
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json; charset=utf-8",
               "Authorization": f"Bearer {token}"}
    # 服务端瞬时错误码（可重试）：飞书网关/服务端系统错误
    retryable_codes = {99999, 9999, 10001, 10002}
    last_err = ""
    for attempt in range(_SEND_ATTEMPTS):
        try:
            data = _feishu_http_post_json(url, payload, headers, timeout=5)
        except Exception as e:  # noqa: BLE001
            last_err = str(e)
            if attempt < _SEND_ATTEMPTS - 1:
                wait = float(2 ** attempt + attempt)
                log(f"回执：发送失败（第{attempt + 1}/{_SEND_ATTEMPTS}次，{wait}s 后重试）：{e}")
                time.sleep(wait)
                continue
            log(f"回执：发送失败重试耗尽（不阻塞落盘）：{e}")
            return False
        if data.get("code") == 0:
            log(f"已回执 {chat_id}（reply_to={message_id or '否'}）：{text[:40]}")
            return True
        code = data.get("code")
        if code in retryable_codes and attempt < _SEND_ATTEMPTS - 1:
            last_err = f"code={code} msg={data.get('msg')}"
            wait = float(2 ** attempt + attempt)
            log(f"回执：API 瞬时错误（第{attempt + 1}/{_SEND_ATTEMPTS}次，{wait}s 后重试）："
                f"code={code} msg={data.get('msg')}")
            time.sleep(wait)
            continue
        last_err = f"code={code} msg={data.get('msg')}"
        log(f"回执：API 返回非 0：code={code} msg={data.get('msg')}（subject 不重试）")
        return False
    log(f"回执：发送失败（重试耗尽）：{last_err}")
    return False


# ── 需求自动进待办 + 即时回执（2026-08-11 起主控零轮询）─────────────────────────
# TASKS.md 待办锚点：`#### 待办` 小节（插入点=锚点行后）。TASKS.md 含 42KB 超长行，
# 禁止 grep/打印超长行——本模块用 python 逐行读写，超长行原样透传不解析。
TASKS_PATH = REPO / "TASKS.md"
TASKS_TODO_ANCHOR = "#### 待办"
# 需求自动进待办+回执去重：进程内 Set + jsonl 落盘（SDK 长连接 at-least-once 可能重推，
# 防同一消息重复进 TASKS/重复回执；启动时同时载入历史 *.processed.json 防重复处理旧消息）
AUTODONE_DEDUP_PATH = REPO / "data" / "feishu_requests" / "autodone_message_ids.jsonl"
_AUTODONE_IDS: set = set()
# notify.py（统一通知出口）懒加载：import 失败不中断监听（回执退化为 send_receipt 直接回）
_NOTIFY: object | None = None
_NOTIFY_IMPORT_TRIED = False


def _get_notify():
    """懒加载 notify.py（统一通知出口，与 check_signals.py 同款 import notify）。
    失败返回 None（回执退化为 send_receipt 直接回用户所在群，不中断监听）。"""
    global _NOTIFY, _NOTIFY_IMPORT_TRIED
    if _NOTIFY_IMPORT_TRIED:
        return _NOTIFY
    _NOTIFY_IMPORT_TRIED = True
    try:
        sys.path.insert(0, str(REPO / "scripts"))
        import notify  # noqa: PLC0415
        _NOTIFY = notify
    except Exception as e:  # noqa: BLE001
        log(f"回执：import notify 失败（退化 send_receipt 直接回用户群）：{e}")
        _NOTIFY = None
    return _NOTIFY


def summarize(content: str, limit: int = 80) -> str:
    """需求原文摘要：压平换行/多余空白为单行，截断到 limit 字符（超长加省略号）。"""
    text = " ".join((content or "").split())
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def append_todo_to_tasks(excerpt: str, ts: int | None = None) -> bool:
    """在 TASKS.md `#### 待办` 小节锚点行后插入一行 `- [ ] (飞书 YYYY-MM-DD HH:MM) <摘要>`。

    只追加不破坏：逐行读文件（42KB 超长行不解析不打印，原样透传），定位锚点行索引后在其
    后面插入新行，临时文件 + os.replace 原子写回。best-effort：失败仅 log 不抛异常。
    返回 True=成功插入。"""
    # TASKS.md append 文件锁（P2：并发竞态防护）：fcntl.flock 独占锁串行化"读-改-写-原子替换"，
    # 防主控/其他 agent 并发编辑 TASKS.md 时读旧版覆盖丢行。锁文件用固定路径（不同进程同一把锁）。
    lock_path = Path("/tmp/tasks_append_feishu.lock")
    try:
        with open(lock_path, "w", encoding="utf-8") as lock_f:
            fcntl.flock(lock_f, fcntl.LOCK_EX)
            if not TASKS_PATH.exists():
                log(f"进待办：TASKS.md 不存在（{TASKS_PATH}），跳过")
                return False
            ts_iso = (datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
                      if ts else datetime.now().strftime("%Y-%m-%d %H:%M"))
            new_line = f"- [ ] (飞书 {ts_iso}) {excerpt}"
            lines = TASKS_PATH.read_text(encoding="utf-8").splitlines()
            anchor_idx = next((i for i, ln in enumerate(lines)
                               if ln.strip() == TASKS_TODO_ANCHOR), None)
            if anchor_idx is None:
                log(f"进待办：TASKS.md 未找到锚点 {TASKS_TODO_ANCHOR!r}，跳过（不往文件末尾乱插）")
                return False
            new_lines = lines[: anchor_idx + 1] + [new_line] + lines[anchor_idx + 1:]
            tmp = TASKS_PATH.with_name(TASKS_PATH.name + ".tmp")
            tmp.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
            os.replace(tmp, TASKS_PATH)
            log(f"进待办：已插入 -> {new_line}")
            return True
    except Exception as e:  # noqa: BLE001
        log(f"进待办：写入 TASKS.md 失败（不阻塞监听）：{e}")
        return False


def _load_autodone_ids(inbox_dir: Path) -> set:
    """启动时载入已自动处理 message_id 去重集合：autodone jsonl + 历史 *.processed.json。
    防止 SDK 重推重复进 TASKS，也防止旧 cron 已整理过的消息（*.processed.json）被重复整理。"""
    ids: set = set()
    if AUTODONE_DEDUP_PATH.exists():
        try:
            for line in AUTODONE_DEDUP_PATH.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    mid = json.loads(line).get("message_id")
                except Exception:  # noqa: BLE001
                    mid = line
                if mid:
                    ids.add(str(mid))
        except Exception as e:  # noqa: BLE001
            log(f"自动处理去重加载失败（不阻塞）：{e}")
    if inbox_dir and inbox_dir.exists():
        try:
            for p in inbox_dir.glob("*.processed.json"):
                try:
                    rec = json.loads(p.read_text(encoding="utf-8"))
                    mid = rec.get("message_id")
                except Exception:  # noqa: BLE001
                    mid = ""
                if not mid:
                    # 文件名 <ts>-<mid>.processed.json 兜底取 mid
                    name = p.name
                    mid = name.rsplit("-", 1)[-1].replace(".processed.json", "")
                if mid:
                    ids.add(str(mid))
        except Exception as e:  # noqa: BLE001
            log(f"自动处理去重：扫描 *.processed.json 失败（不阻塞）：{e}")
    return ids


def _mark_autodone(message_id: str, path: Path | None = None,
                   autodone_ids: set | None = None, max_size: int = 20000) -> None:
    """自动处理成功标记去重（进程内 Set + 追加 jsonl），防 SDK 重推重复进 TASKS/回执。
    集合超上限时清最旧一半防无限增长。"""
    if not message_id:
        return
    if autodone_ids is None:
        autodone_ids = _AUTODONE_IDS
    if message_id in autodone_ids:
        return
    autodone_ids.add(message_id)
    try:
        path = path or AUTODONE_DEDUP_PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"message_id": message_id, "ts": int(time.time())},
                               ensure_ascii=False) + "\n")
    except Exception as e:  # noqa: BLE001
        log(f"自动处理去重落盘失败（不影响本次处理）：{e}")
    if len(autodone_ids) > max_size:
        for old in list(autodone_ids)[: max_size // 2]:
            autodone_ids.discard(old)


def send_requirement_receipt(chat_id: str, excerpt: str,
                             message_id: str | None = None) -> bool:
    """需求即时回执：notify.py 发飞书到开发群（agent_done=用户提需求所在群），引用回复用户消息。

    文案「✅ 已收到你的需求：<摘要>，已纳入待办，主控将跟进处理」。best-effort：失败仅 log
    不抛异常；notify 不可用/发送失败时退化为现有 send_receipt 直接回用户所在群（双保险）。"""
    text = f"✅ 已收到你的需求：{excerpt}，已纳入待办，主控将跟进处理"
    ntf = _get_notify()
    if ntf is not None:
        try:
            ok = ntf.send_feishu("需求已收到(飞书)", text, chat_key="agent_done",
                                 reply_to_message_id=message_id)
            if ok:
                log(f"回执：notify 发开发群 agent_done 成功（reply_to={message_id or '否'}）")
                return True
            log("回执：notify 飞书发送失败，退化用 send_receipt 直接回用户群")
        except Exception as e:  # noqa: BLE001
            log(f"回执：notify 调用异常（退化 send_receipt 直接回用户群）：{e}")
    return send_receipt(chat_id, text, message_id=message_id)


def export_system_cacert() -> bool:
    """把 macOS 系统信任证书导出为 PEM，供 requests/websockets 信任本地 MITM 代理。
    成功设置 SSL_CERT_FILE + REQUESTS_CA_BUNDLE 返回 True。"""
    try:
        CACERT_PATH.parent.mkdir(parents=True, exist_ok=True)
        chunks = []
        for keychain in ["/System/Library/Keychains/SystemRootCertificates.keychain",
                         "/Library/Keychains/System.keychain",
                         f"{Path.home()}/Library/Keychains/login.keychain-db"]:
            r = subprocess.run(["security", "find-certificate", "-a", "-p", keychain],
                               capture_output=True, text=True, timeout=30)
            if r.returncode == 0 and r.stdout.strip():
                chunks.append(r.stdout)
        if not chunks:
            log("导出系统证书失败：security 无输出，跳过 ssl 证书 workaround")
            return False
        CACERT_PATH.write_text("\n".join(chunks), encoding="utf-8")
        os.environ["SSL_CERT_FILE"] = str(CACERT_PATH)
        os.environ["REQUESTS_CA_BUNDLE"] = str(CACERT_PATH)
        log(f"已导出系统证书 {len(chunks)} 段 -> {CACERT_PATH}，设 SSL_CERT_FILE/REQUESTS_CA_BUNDLE")
        return True
    except Exception as e:  # noqa: BLE001
        log(f"导出系统证书异常：{e}（跳过 ssl 证书 workaround）")
        return False


def sender_id(data) -> str:
    try:
        sid = data.event.sender.sender_id
        if sid is None:
            return ""
        return (getattr(sid, "user_id", None) or getattr(sid, "open_id", None) or "")
    except Exception:  # noqa: BLE001
        return ""


def content_plain(content_json: str, msg_type: str) -> str:
    """事件 content（JSON 字符串）转明文。text: {"text":...}；post: {"title":..,"content":[[{tag,text}]]}。"""
    if not content_json:
        return ""
    try:
        c = json.loads(content_json)
    except Exception:  # noqa: BLE001
        return str(content_json)
    if msg_type == "text":
        return str(c.get("text", ""))
    if msg_type == "post":
        parts = []
        for line in c.get("content", []) or []:
            for node in line or []:
                if isinstance(node, dict) and node.get("tag") == "text":
                    parts.append(str(node.get("text", "")))
        return "\n".join(parts)
    # 其他消息类型（image/audio 等）落盘原始 JSON 供排查
    return json.dumps(c, ensure_ascii=False)


def build_ws_client(app_id: str, app_secret: str, handler) -> object | None:
    """构造 lark-oapi 长连接 Client（探测 lark_oapi.ws / lark_oapi.adapter.ws 两路径）。"""
    try:
        import lark_oapi as lark  # noqa: PLC0415
        dispatcher = (lark.EventDispatcherHandler.builder("", "")
                      .register_p2_im_message_receive_v1(handler).build())
        try:
            from lark_oapi.ws import Client as WsClient  # noqa: PLC0415
        except ImportError:
            try:
                from lark_oapi.adapter.ws import Client as WsClient  # noqa: PLC0415
            except ImportError:
                log("lark_oapi 无 ws Client（需 pip install 'lark-oapi>=1.1'），无法用 SDK 长连接")
                return None
        log(f"使用 lark-oapi {getattr(lark, '__version__', 'n/a')} ws.Client（{WsClient.__module__}）")
        return WsClient(app_id, app_secret, event_handler=dispatcher,
                        log_level=lark.LogLevel.INFO, auto_reconnect=True)
    except Exception as e:  # noqa: BLE001
        log(f"构造 lark-oapi ws.Client 失败：{e}")
        return None


def _match_prefix(content: str, prefixes: list[str]) -> bool:
    """宽松前缀匹配：全角/半角冒号都认（需求:/需求：/t:/t： 均命中）。"""
    text = content.strip()
    for p in (prefixes or []):
        p = p.strip()
        if not p:
            continue
        if text.startswith(p):
            return True
        # 全角/半角冒号变体互换再匹配
        if ":" in p:
            if text.startswith(p.replace(":", "：")):
                return True
        elif "：" in p:
            if text.startswith(p.replace("：", ":")):
                return True
    return False


def _sender_type(data) -> str:
    """取事件发送者类型（lark-oapi EventSender.sender_type：user=人类用户 / app=应用(bot 自己) /
    system=系统）。取不到返回 ''（宁可不转发，防循环）。"""
    try:
        return str(getattr(data.event.sender, "sender_type", "") or "")
    except Exception:  # noqa: BLE001
        return ""


def _load_forwarded_ids(path: Path) -> set:
    """启动时从 jsonl 加载已转发 message_id 去重集合（进程重启不重发）。"""
    ids: set = set()
    if not path or not path.exists():
        return ids
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                mid = json.loads(line).get("message_id")
            except Exception:  # noqa: BLE001
                mid = line
            if mid:
                ids.add(str(mid))
    except Exception as e:  # noqa: BLE001
        log(f"转发去重加载失败（不阻塞）：{e}")
    return ids


def _mark_forwarded(message_id: str, path: Path, forwarded_ids: set,
                    max_size: int = 20000) -> None:
    """转发成功后标记去重（进程内 Set + 追加 jsonl）。集合超上限时清最旧一半防无限增长。"""
    if not message_id or message_id in forwarded_ids:
        return
    forwarded_ids.add(message_id)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"message_id": message_id, "ts": int(time.time())},
                               ensure_ascii=False) + "\n")
    except Exception as e:  # noqa: BLE001
        log(f"转发去重落盘失败（不影响转发）：{e}")
    if len(forwarded_ids) > max_size:
        # 防无限增长：清最旧一半（jsonl 已持久化，进程内只作热查）
        for old in list(forwarded_ids)[:max_size // 2]:
            forwarded_ids.discard(old)


def maybe_forward_user_message(data, chat_id: str, content: str,
                               chat_map: dict | None = None,
                               forwarded_ids: set | None = None,
                               dedup_path: Path | None = None,
                               prefixes: list | None = None) -> bool:
    """跨群转发：报告群用户消息抄送开发群；告警群仅带需求前缀的用户消息抄送开发群。

    - 只转发 sender_type=='user'（人类用户）；bot 自己（sender_type=='app'）、系统消息、其他
      应用一律不转发（防循环——bot 发到告警/报告群的告警/回执/转发也会触发 receive_v1 事件）。
    - 告警群（alert）来源的人类用户消息默认**不转发**开发群——告警群里用户消息几乎都是
      "计划任务执行告警/恢复"类问询（如"处理好了吗/自愈了吗"），应留运维群不抄送开发群；
      **仅当**消息带需求前缀（需求:/t:，全角/半角冒号都认，复用 _match_prefix）才转发开发群
      （带 [转自告警群] 标记）。
    - 报告群（report）来源的人类用户消息照常转发开发群（带 [转自报告群] 标记）。
    - 开发群消息不转发（已在群里）；其他群不转发。
    - 取不到 sender_type 宁可不转发（防循环优先）。
    - message_id 去重（进程内 Set + jsonl 落盘），SDK 重推不重复转发。
    - best-effort：转发失败仅 log 不抛异常不阻塞落盘。
    返回 True=已转发成功。"""
    if chat_map is None:
        chat_map = {}
    if forwarded_ids is None:
        forwarded_ids = _FORWARDED_IDS
    if dedup_path is None:
        dedup_path = FORWARD_DEDUP_PATH
    alert_id = str(chat_map.get("alert") or "")
    report_id = str(chat_map.get("report") or "")
    dev_id = str(chat_map.get("agent_done") or "")
    if not dev_id:
        log("转发：未配置 agent_done 开发群 chat_id，跳过转发")
        return False
    if chat_id == alert_id:
        source_name = "告警群"
    elif chat_id == report_id:
        source_name = "报告群"
    else:
        return False  # 开发群/其他群不转发（开发群消息已在群里）
    if _sender_type(data) != "user":
        log(f"转发：sender_type={_sender_type(data)!r} 非人类用户，不转发（防循环）chat_id={chat_id}")
        return False
    # 告警群来源的人类用户消息默认不抄送开发群（多为计划任务执行告警/恢复类问询）；
    # 仅当带需求前缀（需求:/t:，全角/半角冒号都认，复用 _match_prefix）才转发开发群
    if chat_id == alert_id and not _match_prefix(content, list(prefixes or [])):
        log(f"转发：告警群用户消息无需求前缀，不抄送开发群（计划任务执行告警/恢复类留运维群）"
            f"chat_id={chat_id} content={content[:60]}")
        return False
    msg_id = str(getattr(data.event.message, "message_id", "") or "")
    if msg_id and msg_id in forwarded_ids:
        log(f"转发：message_id={msg_id} 已转发过，去重跳过")
        return False
    text = f"[转自{source_name}] {content}"
    ok = send_receipt(dev_id, text)
    if ok:
        _mark_forwarded(msg_id, dedup_path, forwarded_ids)
        log(f"转发成功：{source_name} -> 开发群 message_id={msg_id} content={content[:60]}")
    else:
        log(f"转发失败（best-effort 不阻塞）：{source_name} -> 开发群 message_id={msg_id}")
    return ok


# ── P1-2 报告群轻量意图过滤 + P0-1 异常分级（2026-08-11 稳定性修复）───────────────
# 报告群纯闲聊（转发开发群但不落盘不进待办）判定：保守——只有明确"无需求信号 + 超短句"才判闲聊，
# 不确定一律按真需求处理（宁可多记不丢真需求）。
_CHITCHAT_WORDS = ("哈哈", "呵呵", "好的", "好滴", "收到", "明白", "了解了", "是的", "嗯嗯",
                   "哦哦", "知道了", "感谢", "谢谢", "辛苦", "没问题", "搞定", "了解")
_QUESTION_WORDS = ("怎么", "如何", "为什么", "为啥", "啥", "什么", "哪", "是否", "能不能",
                   "可不可以", "能不能帮", "帮忙", "帮我", "需要", "希望", "请", "要", "做",
                   "修", "查", "看", "更新", "加", "优化", "处理", "支持", "同步", "回执",
                   "待办", "问题", "报错", "失败", "异常", "漏", "丢", "没", "不能", "不行",
                   "回复", "看看", "分析", "总结", "写", "发", "测", "试", "验证", "补")


def is_chitchat(content: str) -> bool:
    """轻量意图判断：返回 True=纯闲聊（不落盘不进待办，仍可转发开发群）。

    规则（保守，不确定一律按真需求）：
    - 空/超短句（<=4 字符）且无任何需求信号 → 闲聊
    - 含疑问/祈使/具体诉求词（？/?/疑问词/关键词）→ 真需求
    - 其余不确定 → 非闲聊（按真需求处理）
    """
    text = (content or "").strip()
    if not text:
        return True
    if "？" in text or "?" in text:
        return False
    if any(w in text for w in _QUESTION_WORDS):
        return False
    if len(text) <= 4:
        return True
    return False


def _save_record_with_retry(msg, chat_id: str, msg_type: str, content: str,
                            inbox_dir: Path, sender: str = ""):
    """解析消息元数据 + 落盘（P0-1：异常绝不静默丢）。

    - 可重试异常（文件 IO 瞬时失败）→ 有限次退避重试（3 次）
    - 不可重试异常（解析类 TypeError/ValueError 等确定性错误）或重试耗尽
      → 落盘 *.pending.json 标记待补处理 + notify 告警运维群（severe）
    返回 (record, filename)；异常已 fallback 时返回 (None, None)。"""
    attempts = 3
    for attempt in range(attempts):
        try:
            ts_ms = int(msg.create_time) if getattr(msg, "create_time", None) else int(time.time() * 1000)
            ts = int(ts_ms / 1000) if ts_ms > 1e12 else int(ts_ms)
            filename = f"{ts}-{msg.message_id or 'x'}.json"
            record = {
                "ts": ts,
                "ts_iso": datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S"),
                "sender": sender,
                "chat_id": chat_id,
                "msg_type": msg_type,
                "content": content,
                "message_id": msg.message_id,
                "raw_content": str(msg.content or ""),
            }
            inbox_dir.mkdir(parents=True, exist_ok=True)
            (inbox_dir / filename).write_text(
                json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
            return record, filename
        except _RETRYABLE_SAVE_EXC as e:
            if attempt < attempts - 1:
                backoff = 1 + 2 * attempt
                log(f"落盘可重试异常（第{attempt + 1}/{attempts}次，{backoff}s 后重试）：{e}")
                time.sleep(backoff)
                continue
            _persist_pending(msg, chat_id, msg_type, content, inbox_dir, str(e))
            return None, None
        except Exception as e:  # noqa: BLE001
            _persist_pending(msg, chat_id, msg_type, content, inbox_dir, str(e))
            return None, None
    return None, None


# 异常告警限频：同进程 10min 内最多 1 条，防异常风暴轰炸运维群
_PENDING_ALERT_LOCK: dict = {"ts": 0.0}


def _persist_pending(msg, chat_id: str, msg_type: str, content: str,
                     inbox_dir: Path, error: str) -> None:
    """异常消息不静默丢：落盘 *.pending.json（pending 标记+错误信息）+ 告警运维群。

    pending 文件是证据 + 补拉线索：feishu_missed_fetch.py 会从飞书 API 按 message_id 补拉
    该消息（因为长连接丢的消息 API 拉回可找），落盘为正常记录。"""
    try:
        ts = int(time.time())
        mid = str(getattr(msg, "message_id", "") or "x")
        filename = f"{ts}-{mid}.pending.json"
        rec = {
            "ts": ts,
            "ts_iso": datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S"),
            "chat_id": chat_id,
            "msg_type": msg_type,
            "content": content,
            "message_id": mid,
            "raw_content": str(getattr(msg, "content", "") or ""),
            "pending": True,
            "pending_reason": "process_event_exception",
            "error": str(error)[:500],
        }
        inbox_dir.mkdir(parents=True, exist_ok=True)
        (inbox_dir / filename).write_text(
            json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
        log(f"⚠ 处理消息异常已落盘 pending（待 missed_fetch 补拉）：{filename} error={error}")
    except Exception as e2:  # noqa: BLE001
        log(f"⚠ 异常消息落盘 pending 也失败（仅日志兜底）：{e2}")
    _alert_process_failure(error, content)


def _alert_process_failure(error: str, content: str) -> None:
    """异常消息告警运维群（severe），10min 限频防风暴。best-effort：失败仅 log。"""
    now = time.time()
    if now - _PENDING_ALERT_LOCK["ts"] < 600:
        return
    _PENDING_ALERT_LOCK["ts"] = now
    ntf = _get_notify()
    if ntf is None:
        log(f"⚠ 处理消息异常（notify 不可用，仅日志+pending 落盘）：{error} content={content[:50]}")
        return
    try:
        ntf.send_feishu(
            "[告警] 飞书消息处理异常",
            f"listener process_event 异常：{error}\n\n消息内容：{content[:200]}\n\n"
            f"已落盘 pending，feishu_missed_fetch 将自动补拉，不丢消息。",
            chat_key="alert",
        )
        log("已告警运维群：飞书消息处理异常（10min 限频）")
    except Exception as e:  # noqa: BLE001
        log(f"⚠ 异常消息告警失败（不阻塞）：{e}")


def _touch_ws_last_event() -> None:
    """成功处理事件后更新接收侧心跳戳 mtime（#25 缺口 A）。flock 防并发 touch 竞态，
    best-effort：失败仅 log 不阻塞监听（心跳文件缺失由 schedule_monitor 维度⑨兜底告警）。"""
    try:
        import fcntl
        with open(WS_LAST_EVENT_FILE, "a+", encoding="utf-8") as _f:
            fcntl.flock(_f, fcntl.LOCK_EX)
            WS_LAST_EVENT_FILE.touch(exist_ok=True)
            fcntl.flock(_f, fcntl.LOCK_UN)
    except Exception as _e_hb:  # noqa: BLE001
        log(f"写接收侧心跳戳失败(忽略，schedule_monitor 维度⑨会告警)：{_e_hb}")


def process_event(data, whitelist: set, prefixes: list[str],
                  inbox_dir: Path, once: bool = False,
                  chat_map: dict | None = None,
                  forwarded_ids: set | None = None,
                  dedup_path: Path | None = None,
                  autodone_ids: set | None = None,
                  autodone_path: Path | None = None) -> str | None:
    """处理一条 im.message.receive_v1 事件（模块级，便于测试）。

    白名单需求群：免前缀直接当需求落盘；其他群：保留前缀过滤（全角/半角冒号都认）。
    合法需求落盘 inbox_dir/<ts>-<message_id>.json。
    落盘后追加两个动作（2026-08-11 起主控零轮询，不再等 cron 扫描整理）：
      ① append_todo_to_tasks：追加一行 `- [ ] (飞书 YYYY-MM-DD HH:MM) <摘要>` 到
         TASKS.md `#### 待办` 小节（git 落档持久化）
      ② send_requirement_receipt：notify.py 发即时回执到开发群（引用回复用户消息）
    跨群转发：报告群用户消息抄送开发群；告警群用户消息仅带需求前缀才抄送开发群（见
    maybe_forward_user_message）。报告群人类用户消息（已转发）同时落盘进待办+回执——
    用户回复反馈不丢（2026-08-11 fix）；告警群无前缀用户消息除外（计划任务执行告警/恢复
    类问询留运维群）。bot 自己的消息不转发（防循环）。
    防重复：同一 message_id 只自动处理一次（autodone_ids 进程内 Set + jsonl +
    历史 *.processed.json 载入），SDK at-least-once 重推不重复进 TASKS/回执。
    返回落盘文件名（未落盘返回 None）。once=True 且落盘后调用方退出。"""
    if autodone_ids is None:
        autodone_ids = _AUTODONE_IDS
    if autodone_path is None:
        autodone_path = AUTODONE_DEDUP_PATH
    try:
        msg = data.event.message
        chat_id = str(msg.chat_id or "")
        msg_type = str(msg.message_type or "")
        content = content_plain(str(msg.content or ""), msg_type)
        if not content:
            log("跳过空内容消息")
            return None
        # P1-4 防循环护栏：只处理人类用户消息（bot 自己/系统/其他应用消息一律不落盘不转发）。
        # 转发路径原有 sender_type=='user' 护栏，白名单（开发群）免前缀落盘路径补上同款护栏。
        if _sender_type(data) != "user":
            log(f"跳过非人类用户消息（防循环护栏）：chat_id={chat_id} "
                f"sender_type={_sender_type(data)!r} content={content[:50]}")
            return None
        # 跨群转发（best-effort，失败不阻塞落盘）：在前缀过滤之前执行，保证用户问询（无前缀）也转发
        # （告警群无前缀用户消息除外：计划任务执行告警/恢复类问询不抄送开发群，见 maybe_forward_user_message）
        forwarded = maybe_forward_user_message(
            data, chat_id, content, chat_map=chat_map,
            forwarded_ids=forwarded_ids, dedup_path=dedup_path,
            prefixes=prefixes)
        # P1-2 报告群意图过滤（2026-08-11）：报告群纯闲聊→仍转发开发群但不落盘不进待办；
        # 保守——不确定一律按真需求处理（宁可多记不丢真需求）。带需求前缀的永远接收。
        report_id = str((chat_map or {}).get("report") or "")
        is_report = (chat_id == report_id and chat_id not in whitelist)
        if is_report and not _match_prefix(content, prefixes) and is_chitchat(content):
            log(f"报告群闲聊不落盘（已转发开发群，不进待办）：chat_id={chat_id} content={content[:60]}")
            return None
        # 非白名单群必须带需求前缀才接收（白名单需求群免前缀直接落盘）；
        # 报告群人类用户消息已由上面意图过滤接管（转发+真需求落盘进待办+回执，不丢反馈）
        if (chat_id not in whitelist and not _match_prefix(content, prefixes)
                and not is_report and not forwarded):
            log(f"跳过非需求消息（非白名单群且无需求前缀）：chat_id={chat_id} content={content[:60]}")
            return None
        # P0-1 核心落盘：解析+写入带有限重试/异常分级（可重试瞬时 IO 错误→退避重试；
        # 不可重试/重试耗尽→落盘 pending + 告警运维群，绝不静默丢）。返回 None 表示已 fallback。
        record, filename = _save_record_with_retry(
            msg, chat_id, msg_type, content, inbox_dir, sender=sender_id(data))
        if record is None:
            return None
        log(f"收到需求已落盘：{filename} sender={record['sender']} content={content[:80]}")
        # #25 缺口 A：需求落盘兜底 touch（主 touch 已前移到 handle 入口/_handle_message 包装，
        # 此处保留双保险幂等无害——2026-08-24 误报根修：原版只在这里 touch，前面 5 个
        # early-return（空内容/非人类/闲聊/非需求）全不 touch → 安静期心跳停更 → 看门狗
        # 每 2h 自杀重启空转 12 轮 + schedule_monitor 误报 stale。详见 run_listener 内注释。）
        _touch_ws_last_event()
        ts = int(record["ts"])
        # 需求自动进待办 + 即时回执（2026-08-11 起主控零轮询）：listener 收到需求自己完成
        # 落盘+进TASKS+回执，不再等主控 cron 扫描整理。best-effort，失败仅 log 不阻塞监听。
        msg_id_str = str(msg.message_id or "")
        if msg_id_str and msg_id_str in autodone_ids:
            log(f"自动处理：message_id={msg_id_str} 已处理过，去重跳过（不重复进 TASKS/回执）")
        else:
            excerpt = summarize(content)
            append_todo_to_tasks(excerpt, ts)            # 1) 追加待办到 TASKS.md 待办小节
            send_requirement_receipt(chat_id, excerpt,   # 2) 即时回执（notify 发开发群，引用回复）
                                     message_id=msg_id_str or None)
            _mark_autodone(msg_id_str, path=autodone_path, autodone_ids=autodone_ids)
        if once:
            log("--once 模式收到合法请求，退出")
            os._exit(0)  # 从 asyncio 回调直接退出，绕过 SDK 清理
        return filename
    except Exception as e:  # noqa: BLE001
        # P0-1 最终兜底：任何漏网异常（核心逻辑已各自分级处理，此处兜底）绝不静默丢——
        # 落盘 pending + 告警，与 _persist_pending 同款行为
        try:
            _persist_pending(data.event.message, str(getattr(data.event.message, "chat_id", "") or ""),
                             str(getattr(data.event.message, "message_type", "") or ""),
                             content_plain(str(getattr(data.event.message, "content", "") or ""),
                                           str(getattr(data.event.message, "message_type", "") or "")),
                             inbox_dir, str(e))
        except Exception as e2:  # noqa: BLE001
            log(f"⚠ 最终兜底落盘 pending 失败：{e2}")
        return None


def _run_startup_missed_fetch(inbox_dir: Path) -> None:
    """启动时自动补拉漏收消息（P0-2/TASKS㉟）。best-effort：失败仅 log 不阻塞监听。

    调用 feishu_missed_fetch.run_fetch 拉断线/重启窗口（上次检查点→现在，默认上限 24h）
    丢失的群消息，补落盘+进 TASKS 待办。启动场景不发回执（避免大窗口批量回执轰炸开发群；
    主控看到 TASKS 待办会跟进回复用户）。"""
    try:
        sys.path.insert(0, str(REPO / "scripts"))
        import feishu_missed_fetch as _mf  # noqa: PLC0415
        summary = _mf.run_fetch(repo=REPO, default_window_h=2, dry_run=False,
                                with_receipt=False, inbox_dir_override=inbox_dir)
        if summary:
            recovered = sum(v.get("recovered", 0) for v in summary.values())
            if recovered:
                log(f"启动补拉漏收消息：共补拉 {recovered} 条（{summary}）")
            else:
                log(f"启动补拉漏收消息：无新漏收（{summary}）")
        else:
            log("启动补拉漏收消息：未执行（无可用群/无权限/异常），不阻塞监听")
    except Exception as e:  # noqa: BLE001
        log(f"启动补拉漏收消息异常（best-effort 不阻塞监听）：{e}")


# 接收侧假死自愈看门狗（2026-08-19 修复：8-19 告警 feishu 实时事件流断 48h+ 根因根治）。
# 背景：lark-oapi ws.Client(auto_reconnect=True) 的 _receive_message_loop 阻塞在
#   `self._conn.recv()`。当 WS 连接"半死/僵尸"（TCP 仍 ESTABLISHED、服务器停止推事件，
#   但 recv() 不抛 ConnectionClosed）时，auto_reconnect 永不触发（它只在 recv 抛异常时重连），
#   client.start() 的 loop.run_until_complete(_select()) 永远阻塞 -> 外层 while True 也不走，
#   -> 整个 listener 假死，用户群发"需求:"既不落盘也不回执，且无任何告警。
# 修复：进程内起一个 daemon 看门狗线程，monitor ws_last_event 心跳戳（2026-08-24 起语义=
#   「WS 帧活性」：run_listener 包装 client._handle_message，任意帧（服务端 PING/PONG 往返/
#   事件）到达即 touch；健康连接每 120s ping 必有 PONG 回帧，安静期心跳照常前进），若
#   "心跳戳持续 N 分钟不再前进"（说明连 PONG 都收不到=TCP 半开僵尸），主动 os._exit(2)
#   退出整个进程 -> launchd KeepAlive=true 自动拉起 -> 重启时 RunAtLoad
#   + _run_startup_missed_fetch 补拉漏收窗口 -> 全新 WS 连接 + 补拉，自愈闭环。
#   ⚠ 2026-08-24 前 bug：touch 只在 process_event 合法需求落盘后调 → 群里没需求时心跳停更
#   → 看门狗每 2h 自杀重启空转 12 轮（8-20 起 feishu_listener.log 实证）。根修=埋点前移，
#   心跳证明「连接活性」而非「需求消息流」，安静期不再误杀。
def _start_liveness_watchdog(stale_limit: int) -> threading.Event:
    """启动接收侧假死看门狗。stale_limit：心跳戳停止前进后判定死亡的秒数。
    返回 Event，供正常退出时 set() 取消看门狗（不进 os._exit）。"""
    stop_evt = threading.Event()

    def _now_mtime() -> float:
        try:
            return WS_LAST_EVENT_FILE.stat().st_mtime
        except OSError:
            return -1.0  # 文件缺失=从未有事件，交给"不前进"再等一轮

    def _watcher() -> None:
        last_mtime = _now_mtime()
        stale_since = time.time()
        # 1s 小步节拍轮询：既要及时捕捉心跳前进（reset 停更计时），也要在停更超阈值时
        #   尽量准点触发（生产 default 7200s 阈值下有 1s 粒度足够；测试小阈值也能验证）。
        while True:
            if stop_evt.wait(1.0):
                return  # 正常退出取消，不误杀
            m = _now_mtime()
            if m > last_mtime:
                # 心跳前进：接收侧活着，重置"停更计时"
                last_mtime = m
                stale_since = time.time()
            elif time.time() - stale_since > stale_limit:
                log(f"接收侧假死看门狗触发：ws_last_event({WS_LAST_EVENT_FILE}) 已 {stale_limit}s "
                    f"无事件，判定 WS 假死（TCP 半开 recv 不抛异常致 auto_reconnect 失效），"
                    f"os._exit(2) 触发 launchd KeepAlive 重启 + 补拉漏收")
                os._exit(2)

    watchdog = threading.Thread(target=_watcher, daemon=True,
                                name="feishu-liveness-watchdog")
    watchdog.start()
    return stop_evt


def run_listener(app_id: str, app_secret: str, cfg: dict, once: bool = False) -> int:
    """启动长连接监听。once=True 收到一条合法请求后退出（测试用）。"""
    receive = cfg.get("receive") or {}
    whitelist = set(receive.get("chat_id_whitelist") or [])
    prefixes = [str(p) for p in (receive.get("keyword_prefixes") or [])]
    inbox_dir = Path(str(receive.get("inbox_dir", "data/feishu_requests")))
    if not inbox_dir.is_absolute():
        inbox_dir = REPO / inbox_dir
    # 跨群转发：三群 chat_ids（alert/report/agent_done）+ 启动时加载去重集合
    chat_map = {str(k): str(v) for k, v in (cfg.get("chat_ids") or {}).items() if v}
    dedup_path = FORWARD_DEDUP_PATH
    forwarded_ids = _load_forwarded_ids(dedup_path)
    autodone_ids = _load_autodone_ids(inbox_dir)
    log(f"监听配置：白名单群 {len(whitelist)} 个，前缀 {prefixes}，落盘 {inbox_dir}")
    log(f"跨群转发配置：alert={chat_map.get('alert')} report={chat_map.get('report')} "
        f"agent_done={chat_map.get('agent_done')}，已载入去重 {len(forwarded_ids)} 条")
    log(f"需求自动处理：已载入去重 {len(autodone_ids)} 条（含历史 *.processed.json），"
        f"合法需求将自动进 TASKS.md 待办 + notify 即时回执开发群")
    # P0-2（TASKS㉟）：启动时自动补拉断线/重启窗口漏收消息（best-effort，不阻塞监听）。
    # 长连接断线/重启窗口内飞书不补推，本步用 API 拉回窗口消息对比已落盘去重，补落盘+进TASKS。
    _run_startup_missed_fetch(inbox_dir)

    def handle(data) -> None:  # P2ImMessageReceiveV1
        # 2026-08-24 心跳语义前移（误报根修）：收到**任意** im.message.receive_v1 事件即 touch，
        # 不再等"合法需求落盘"——心跳证明的是「连接活性」而非「需求消息流」。原版只在
        # process_event 深处落盘后 touch，前面 5 个 early-return 路径全不 touch → 群里没需求
        # 时心跳停更 → 看门狗 2h 自杀重启空转 12 轮 + schedule_monitor 维度⑨误报 stale。
        _touch_ws_last_event()
        process_event(data, whitelist, prefixes, inbox_dir, once=once,
                      chat_map=chat_map, forwarded_ids=forwarded_ids,
                      dedup_path=dedup_path,
                      autodone_ids=autodone_ids, autodone_path=AUTODONE_DEDUP_PATH)

    client = build_ws_client(app_id, app_secret, handle)
    if client is None:
        log("SDK 长连接不可用，无法启动监听（需手动联调，见 docs/feishu-bot-integration-plan.md）")
        return 1

    # ── 2026-08-24 连接活性埋点前移到 WS 帧层（区分「连接活性」与「需求消息流」的闭环）──
    # SDK lark_oapi.ws.Client._handle_message 是所有 WS 帧的总入口：CONTROL 帧（服务端 PING /
    # 对我方 ping 的 PONG 应答）+ DATA 帧（事件）都经过它，但 CONTROL 不走用户 event 回调。
    # 客户端 _ping_loop 每 120s 发一次 PING；连接健康时服务端必回 PONG → _handle_message 被
    # 调用 → 心跳最多 2min 前进一次。TCP 半开僵尸时 recv() 挂死收不到任何帧（含 PONG）→
    # 心跳停更 → 看门狗 stale_limit 触发 os._exit 重启自愈——这才是看门狗注释想要的
    # 「本应有帧流证明活着、却停更」的正确实现（安静期不再误杀：健康连接总有 PONG 往返）。
    # 包装实例方法不改 SDK 文件（venv 只读），_receive_message_loop 经 self._handle_message
    # 动态查找调用，实例属性覆盖生效。
    _orig_handle_message = client._handle_message

    async def _touch_then_handle_message(msg):  # noqa: ANN001
        _touch_ws_last_event()
        await _orig_handle_message(msg)

    client._handle_message = _touch_then_handle_message

    log("启动飞书长连接监听（im.message.receive_v1）…")
    # 2026-08-19 假死自愈：起 daemon 看门狗，WS 半死（recv 不抛异常 auto_reconnect 失效）时
    #   心跳戳 ws_last_event 停更超阈值 -> os._exit(2) -> launchd KeepAlive 重启 + 补拉自愈。
    #   阈值默认 7200s(2h) 可经环境变量 FEISHU_LIVENESS_STALE_LIMIT 覆盖。
    stop_wd = None
    try:
        stale_limit = int(os.environ.get("FEISHU_LIVENESS_STALE_LIMIT", "7200"))
        stale_limit = max(stale_limit, 300)  # 下限 5min 防误配过小狂重启
        stop_wd = _start_liveness_watchdog(stale_limit)
        log(f"接收侧假死看门狗已启动（心跳戳停更 {stale_limit}s 判定假死 -> 重启自愈）")
    except Exception as e:  # noqa: BLE001
        log(f"接收侧假死看门狗启动失败（不阻塞监听）：{e}")
    try:
        while True:
            try:
                client.start()  # 内部自带断线重连（auto_reconnect=True）
            except KeyboardInterrupt:
                log("收到 Ctrl-C，退出")
                return 0
            except Exception as e:  # noqa: BLE001
                log(f"长连接异常退出（launchd KeepAlive 或本循环兜底重连）：{e}")
            time.sleep(30)
    finally:
        if stop_wd is not None:
            stop_wd.set()


def main(argv: list[str] | None = None) -> int:
    once = "--once" in (argv or sys.argv[1:])
    no_ssl = "--no-ssl-workaround" in (argv or sys.argv[1:])
    if not no_ssl:
        export_system_cacert()
    cfg = load_config()
    env = load_env()
    app_id = env.get("FEISHU_APP_ID", "")
    app_secret = env.get("FEISHU_APP_SECRET", "")
    if not app_id or not app_secret:
        log("未找到 FEISHU_APP_ID/FEISHU_APP_SECRET（.env），退出")
        return 1
    return run_listener(app_id, app_secret, cfg, once=once)


if __name__ == "__main__":
    sys.exit(main())
