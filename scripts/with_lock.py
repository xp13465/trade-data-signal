#!/usr/bin/env python3
"""持锁执行命令（跨平台 fcntl.flock，macOS/Linux 通用）。

用法: python with_lock.py [--nb [--on-skip <cmd>]] [--block-timeout <秒> [--on-timeout <cmd>]]
                         [--exec-timeout <秒>] <lockfile> <cmd> [args...]
持独占锁(LOCK_EX)执行 cmd；进程退出（含崩溃/被杀）锁自动释放。

  --nb            非阻塞：锁已被占则不等待，直接 exit 0 跳过（用于"重复跑跳过"场景）。
                  默认阻塞等待（用于 deploy 串行化排队场景）。
  --on-skip <cmd> 仅与 --nb 配合：锁被占跳过时先执行 cmd（把锁路径作为参数传给
                  cmd：`cmd <lockpath>`），再 exit 0。用于"锁跳过触发通知"。
                  不影响原有 --nb 无 --on-skip 的行为（仍 stderr 输出 + exit 0）。
                  不影响阻塞模式（无 --nb 时本参数无效）。
  --block-timeout <秒>  仅阻塞模式（无 --nb）生效：排队等锁超时护栏。默认 0=无限阻塞
                  （完全向后兼容）。设为 N>0 时改用「非阻塞轮询 + 累计超时」等锁
                  （fcntl LOCK_NB 循环 + sleep 小间隔），累计等待超过 N 秒仍未拿到锁
                  → notify 告警 + 优雅跳过（exit 0，不当作崩溃、不触发 systemd failed，
                  但必须通知：数据可能缺失需补跑，防静默丢）。
  --on-timeout <cmd>  仅与 --block-timeout 配合：排队超时跳过时先执行 cmd
                  （把锁路径作为参数传给 cmd：`cmd <lockpath>`），再 exit 0。
                  与 --nb 的 --on-skip 对称：--on-skip 管"立即跳过"，--on-timeout 管
                  "等界内没拿到锁的跳过"。设置后替代内置 notify（调用方自定留痕钩子，
                  如 r2_upload_skip_notify.sh 写并发跳过标记供在跑实例收尾补跑）。
                  不影响未设置时的内置 notify 行为。
  --exec-timeout <秒>  持锁**执行段**（工作段）预算。计时起点 = **真正拿到锁之后**（不是
                  进程启动），故排队等锁时长不计入本预算（#258 口径：等锁 / 工作两预算各自
                  独立计时）。超时 → 先 SIGTERM 子进程组、宽限 5s 再 SIGKILL，退出码 124
                  （与 shell `timeout` / 各脚本 run_to 同码，调用方既有 rc 判据无需改）。
                  0 / 未设 = 不设（向后兼容：旧行为逐字不变，子进程不新建会话）。

用途：
  - 多 pipeline 并发时串行化 git commit+push（阻塞），避免 .git/index.lock
    冲突 + git add 把别 pipeline 正在写的半截 JSON stage 进来。
  - update_all.sh 进程互斥（--nb）：防止多个 update_all 并发跑撞 mootdx/
    stock_daily progress 原子写 + 通达信/东财并发限流全 empty 空转。
  - update_all.sh 进程互斥 + --on-skip：锁跳过时触发 notify.py 通知用户。
  - deploy 串行锁 + --block-timeout：防单点慢 deploy 拖垮整条盘后链
    （2026-09-18 事故：R2 慢 deploy 85min 占锁，下游 futures/etf/lhb/lab
    排队到各自 systemd TimeoutStartSec 90min 被硬杀 exit143 连环告警）。
  - 等锁 + 工作两段预算分离（--block-timeout + --exec-timeout，#258 A2/A3）：
    「等锁被算进工作预算、长等锁吃掉工作窗口」的根治（同 #258 E1 在 upload_r2.py 的
    两预算设计）。调用方把进程内工作预算交给本脚本，等锁时长不再挤占它。

为何不用 flock(1)：macOS 默认无 flock 命令（util-linux 工具），
fcntl.flock 是 POSIX 标准，Python 自带，无外部依赖。
"""
import fcntl
import os
import signal
import subprocess
import sys
import time

args = sys.argv[1:]
nonblock = False
on_skip = None
block_timeout = 0
on_timeout = None
exec_timeout = 0   # #258 A2/A3: 持锁执行段(工作段)预算; 计时起点 = 拿锁之后。0=不设(旧行为)

# 解析 --nb（无值开关）、--on-skip <cmd>（有值，取一个 token 作为命令名）、
# --block-timeout <秒>（有值，排队等锁超时护栏）、--on-timeout <cmd>（超时跳过钩子）、
# --exec-timeout <秒>（有值，#258 A2/A3：持锁执行段预算，计时起点＝拿锁之后）
# --on-skip / --on-timeout 后紧跟的 token 是要执行的命令（如 scripts/on_skip_notify.sh），
# 该命令自己解析后续参数。这里只取命令名，不吞其参数。
rest = []
i = 0
while i < len(args):
    a = args[i]
    if a == "--nb":
        nonblock = True
        i += 1
    elif a == "--on-skip":
        if i + 1 >= len(args):
            print("usage: with_lock.py [--nb [--on-skip <cmd>]] [--block-timeout <秒> [--on-timeout <cmd>]] [--exec-timeout <秒>] <lockfile> <cmd> [args...]", file=sys.stderr)
            sys.exit(2)
        on_skip = args[i + 1]
        i += 2
    elif a == "--block-timeout":
        if i + 1 >= len(args):
            print("usage: with_lock.py [--nb [--on-skip <cmd>]] [--block-timeout <秒> [--on-timeout <cmd>]] [--exec-timeout <秒>] <lockfile> <cmd> [args...]", file=sys.stderr)
            sys.exit(2)
        try:
            block_timeout = int(args[i + 1])
        except ValueError:
            print(f"with_lock.py: --block-timeout 需为整数秒，收到 '{args[i + 1]}'", file=sys.stderr)
            sys.exit(2)
        i += 2
    elif a == "--on-timeout":
        if i + 1 >= len(args):
            print("usage: with_lock.py [--nb [--on-skip <cmd>]] [--block-timeout <秒> [--on-timeout <cmd>]] [--exec-timeout <秒>] <lockfile> <cmd> [args...]", file=sys.stderr)
            sys.exit(2)
        on_timeout = args[i + 1]
        i += 2
    elif a == "--exec-timeout":
        if i + 1 >= len(args):
            print("usage: with_lock.py [--nb [--on-skip <cmd>]] [--block-timeout <秒> [--on-timeout <cmd>]] [--exec-timeout <秒>] <lockfile> <cmd> [args...]", file=sys.stderr)
            sys.exit(2)
        try:
            exec_timeout = int(args[i + 1])
        except ValueError:
            print(f"with_lock.py: --exec-timeout 需为整数秒，收到 '{args[i + 1]}'", file=sys.stderr)
            sys.exit(2)
        if exec_timeout < 0:
            print(f"with_lock.py: --exec-timeout 需 >= 0（0=不设），收到 '{args[i + 1]}'", file=sys.stderr)
            sys.exit(2)
        i += 2
    else:
        rest.append(a)
        i += 1
args = rest

if len(args) < 2:
    print("usage: with_lock.py [--nb [--on-skip <cmd>]] [--block-timeout <秒> [--on-timeout <cmd>]] [--exec-timeout <秒>] <lockfile> <cmd> [args...]", file=sys.stderr)
    sys.exit(2)

lockpath = args[0]
cmd = args[1:]


def _notify_block_timeout(waited_sec: int) -> None:
    """排队超时跳过告警：调 notify.py，带 lockpath + 已等待时长 + 需补跑提示。
    失败不阻塞跳过（best-effort，同 --on-skip 语义），但通常能发出去。
    """
    try:
        # REPO 定位：优先环境变量（pipeline.sh/update_all.sh 等调用方已 export REPO），
        # fallback realpath（脚本在 scripts/，父父级即项目根）。
        # #384 批4 判定: 代码型 —— 这里只为找 .venv 与 scripts/notify.py, 属代码根, 不套 data_root()。
        repo = os.environ.get("REPO")
        if not repo:
            repo = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
        py = os.path.join(repo, ".venv", "bin", "python")
        notify_py = os.path.join(repo, "scripts", "notify.py")
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        subject = f"[告警] 排队超时跳过 {lockpath}"
        body = (
            f"with_lock 排队等锁超时：等待锁 {lockpath} 超过 {block_timeout}s "
            f"（实际等待 {waited_sec}s），本次任务已优雅跳过（exit 0），命令未执行：{' '.join(cmd)}。<br>"
            f"时间：{now}<br>"
            f"⚠ 数据可能缺失需补跑（如 deploy 链某下游产物未生成）。"
        )
        # WITH_LOCK_NOTIFY_DRY_RUN=1 时走 --dry-run（不真发邮件/飞书，本地模拟自测用，
        # 对齐 on_skip_notify.sh 的 ON_SKIP_DRY_RUN 惯例）。生产不设该变量 → 真发告警。
        dry_flag = ["--dry-run"] if os.environ.get("WITH_LOCK_NOTIFY_DRY_RUN") == "1" else []
        # 2026-09-24 告警降噪 P2: dedup 30min->6h(排队超时=锁竞争瞬时, 已自愈, 8 封/周噪音)。
        # 2026-09-29 告警降噪(改动5): --severe → --tier warning。排队超时多为 deploy 主链
        # 在跑导致的瞬时竞争(09-28 21:05 排队超时, deploy 实际 21:08-22:16 exit=0 成功),
        # 任务被跳过但数据由 deploy 全量刷新/后续重跑兜底 → 不再即时 SEVERE 轰炸,
        # 入 warning buffer 由 schedule_monitor --flush-warnings 30min 聚合批发。
        # 真锁死(排队任务互相饿死)由 schedule_monitor exit/产物时效/进行中超时通道兜底不掩盖;
        # 被跳过任务的漏跑检查(schedule_monitor)按连续轮独立兜底。
        subprocess.run(
            [py, notify_py, subject, body, "--tier", "warning", "--from-prefix", "[告警]",
             "--dedup-key", f"with_lock_block_timeout:{lockpath}", "--dedup-window", "21600"] + dry_flag,
            timeout=60,
        )
    except Exception as e:  # noqa: BLE001
        print(f"[with_lock] 排队超时告警发送失败（不阻塞跳过）：{e}", file=sys.stderr)


f = open(lockpath, "w")
try:
    if nonblock:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(f"[with_lock] {lockpath} 已被占用，跳过", file=sys.stderr)
            if on_skip:
                try:
                    subprocess.run([on_skip, lockpath])
                except Exception as e:  # noqa: BLE001
                    print(f"[with_lock] --on-skip 执行失败（不阻塞跳过）：{e}", file=sys.stderr)
            sys.exit(0)
    elif block_timeout > 0:
        # 阻塞模式 + 排队超时护栏：非阻塞轮询 + 累计超时（fcntl LOCK_NB 循环 + sleep 小间隔）
        # 超时 → 告警 + 优雅跳过（exit 0，不当作崩溃；告警防数据缺失没人知道）
        poll_interval = 2  # 秒，小间隔轮询（锁一旦释放尽快拿到，又不空转打 CPU）
        waited = 0
        acquired = False
        while waited < block_timeout:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                time.sleep(poll_interval)
                waited += poll_interval
        if not acquired:
            print(f"[with_lock] {lockpath} 排队等锁超时（>{block_timeout}s），优雅跳过（exit 0）", file=sys.stderr)
            if on_timeout:
                try:
                    # --on-timeout 钩子替代内置 notify（调用方自定留痕/标记），语义同 --on-skip
                    subprocess.run([on_timeout, lockpath])
                except Exception as e:  # noqa: BLE001
                    print(f"[with_lock] --on-timeout 执行失败（不阻塞跳过）：{e}", file=sys.stderr)
            else:
                _notify_block_timeout(waited)
            sys.exit(0)
        # #258 A2/A3(2026-10-17): 拿到锁的**等锁时长**单独留痕 —— 让「等锁」与「工作」在日志里
        # 可分离观测(执行段预算 --exec-timeout 的计时起点是本行之后)。只在真等过(waited>0)时打印,
        # 不改变任何判定/退出码;纯观测行(旧调用方仅在「等过锁」时多一行 stderr)。
        if waited > 0:
            print(f"[with_lock] 取得锁 {lockpath}（排队等锁 {waited}s）", file=sys.stderr)
    else:
        fcntl.flock(f, fcntl.LOCK_EX)
except BlockingIOError:
    print(f"[with_lock] {lockpath} 已被占用，跳过", file=sys.stderr)
    sys.exit(0)
def _run_cmd_with_budget():
    """持锁执行命令。#258 A2/A3 执行段(工作段)预算:

    - `--exec-timeout N`(N>0): 计时起点 = **本函数调用时刻** = 已拿到锁之后(排队等锁已结束),
      故等锁时长不计入工作预算(两段预算各自独立计时)。超时 → 先 SIGTERM 整个子进程组、
      宽限 5s 再 SIGKILL(与各脚本既有 `pkill -TERM -P` 兜底同语义),返回 124
      (与 shell `timeout`/`run_to` 同码, 调用方既有 rc 判据与告警文案口径不变)。
    - 未设 / 0: 旧行为逐字不变 —— `subprocess.run(cmd)` 直跑、不新建会话、不设任何超时。
    """
    if exec_timeout <= 0:
        return subprocess.run(cmd).returncode
    p = subprocess.Popen(cmd, start_new_session=True)   # 独立会话/进程组 ⇒ 超时可整组回收
    try:
        return p.wait(timeout=exec_timeout)
    except subprocess.TimeoutExpired:
        print(
            f"[with_lock] 持锁执行段超 {exec_timeout}s（计时起点 = 拿到锁之后, 不含排队等锁）"
            f" —— 终止子进程组 pid={p.pid}, exit 124",
            file=sys.stderr, flush=True,
        )
        try:
            os.killpg(os.getpgid(p.pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        try:
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(p.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                print(f"[with_lock] 子进程组 pid={p.pid} SIGKILL 后仍未回收(残留进程)", file=sys.stderr)
        return 124


r = _run_cmd_with_budget()
sys.exit(r)
