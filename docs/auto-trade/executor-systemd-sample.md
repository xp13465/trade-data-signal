# 自动执行器 / 到期提醒 systemd 单元样本(批 3b 建立,批 6 补安装清单;**2026-12-04 00:00 已安装**)

> 用途:批 3b 产出样本与安装步骤;**2026-12-04 00:00 已在云上安装**(安装实况见 §0.0,
> 本节以下 §0.1/§3/§4/§5 的「未安装/未执行/不装」描述为安装前历史状态,现已被 §0.0 覆盖)。
> **红线(安装期仍守)**:不接真实券商客户端、不发真实通知;`data/auto_exec.json`
> `enabled` 保持 false,AUTO_EXEC 未启用时执行器只打印将执行动作(零写入/零下单)。
> 生产定时任务全在云上 systemd timer,本地 mac 不跑定时任务(见 CLAUDE.md §14)。

## 0.0 安装实况(2026-12-04 00:00,云上实测)

- **已安装 7 个 timer**(均 enable + active,service 未启动):
  `place` 09:15 / `confirm` 09:45 / `tail` 14:57 / `sell` 14:58 / `summary` 15:05 /
  `trade-sim-reconcile` 23:05(mock 对账)/ `trade-sell-due-reminder` 14:50。

**时点调整(2026-12-04 10:00,云上已实际生效)**:`confirm` 09:26 → **09:45**、
`tail` 14:55 → **14:57**、`sell` 14:56 → **14:58**。
调整原因:原 `confirm` 09:26 与既有 `trade-nextday-gap-check.timer` 同点,且 gap-check 失败会按
09:28/09:31/09:35/09:40 重试,整段是它的重试窗;原 `tail` 14:55 与既有
`trade-sim-trade-sell-order.timer` 同点。挪到 09:45 / 14:57 / 14:58 即绕开这两处同点,
并恢复「tail 之后 1 分钟再 sell」的先后顺序。

**实际执行顺序(14:55 起)**:`trade-sim-trade-sell-order` 14:55 → `tail` 14:57 → `sell` 14:58。

**gap-check 实测(2026-12-04)**:`trade-nextday-gap-check.timer` 实际 09:26:00 启动、09:26:01 结束,
**耗时 1 秒**,远早于 `confirm` 09:45,与 confirm 不构成重叠。

| timer | 当前时点(2026-12-04 10:00 起) | 原时点 | 说明 |
|---|---|---|---|
| `place` | 09:15 | 09:15 | 未变 |
| `confirm` | **09:45** | 09:26 | 避开 `trade-nextday-gap-check` 09:26 及其 09:28/31/35/40 重试窗 |
| `tail` | **14:57** | 14:55 | 避开 `trade-sim-trade-sell-order` 14:55 |
| `sell` | **14:58** | 14:56 | 随 tail 后移,恢复「tail 之后 1 分钟」先后顺序 |
| `summary` | 15:05 | 15:05 | 未变 |
| `trade-sim-reconcile` | 23:05 | 23:05 | 未变(mock 对账) |
| `trade-sell-due-reminder` | 14:50 | 14:50 | 未变 |

> 「启用 AUTO_EXEC 前仍须实测 tail/sell-order 实际耗时,确认不重叠」
> ——gap-check 已于 2026-12-04 实测 **09:26:00→09:26:01(1 秒)**,与 confirm 09:45 不重叠;
> 上表的 14:57 / 14:58 是按当前已知时点避让,sell-order 的实际耗时仍须在切 `enabled=true` 前记下来对一遍。
- **AUTO_EXEC=false**:`data/auto_exec.json` 的 `enabled` 为 false;干跑实测 rc=0、
  只输出「将执行动作」,执行前后关键文件 sha256 无变化。
- **service 未启动**:7 个 service 全部 inactive/dead,`ExecMainStartTimestamp=n/a`,
  `journalctl --since 23:45` 对这 7 个 unit 为 `-- No entries --`。
- **注意①(时点重叠,已于 2026-12-04 10:00 调整;启用前仍须实测耗时)**:原 `confirm` 09:26 与
  `trade-nextday-gap-check.timer` 同点(gap-check 失败会按 09:28/31/35/40 重试)、原 `tail` 14:55 与
  `trade-sim-trade-sell-order.timer` 同点,现分别后移到 **09:45 / 14:57**,`sell` 同步后移到 **14:58**
  (云上已生效)。gap-check 实测 09:26:00→09:26:01(1 秒),与 confirm 不重叠。
  「启用 AUTO_EXEC 前仍须实测 tail/sell-order 实际耗时,确认不重叠」
  ——避让只解决「同点」,不解决「前一个跑太久压到后一个」;实测通过后再切 `enabled=true`。
- **注意②(「零写」须按行/按文件区分)**:`nextday_reconcile.py --dry-run` 的**数据行零写成立**
  (无 reconcile 行入库),但 `db.init_db()` 内部的 DROP/CREATE VIEW + commit 会重写 DB 文件页,
  实测 `sim_trade.db` sha256 由 `cf10d3a5…` 变 `15647c9a…`(mtime=运行时刻)。
  故文档里的「--dry-run 零写」按**数据行**口径成立,按**文件字节**不完全成立。
>
> 路径按云上真实布局(2026-12-03 审查只读实测):
> - 数据根 / WorkingDirectory:`/home/ubuntu/code/trade-data`
> - 代码仓(脚本真身):`/home/ubuntu/code/trade-data-signal`(`trade-data/scripts` 是指向它的符号链接)
> - Python 虚拟环境:`/home/ubuntu/code/trade-data/.venv`
> - 云上**不存在** `/home/ubuntu/code/trade`(那是本机 mac 代码仓路径)。

## 0. 安装前检查清单(主控 ops 步骤,未执行)

1. `static-site/data/nextday_plan.json` / `auto_trade_steps.json` 数据就绪(22:30 计划生成成功)。
2. `data/auto_exec.json` 内容人工确认:`enabled` 仍为 `false` 时**只干跑**,确认足够后再切 true。
   配置示例:

   ```json
   {
     "enabled": false,
     "executor": "sim",
     "daily_amount_cap": 10000,
     "max_orders_per_day": 1,
     "breaker_days": 3,
     "min_balance": 1000,
     "sell_cutoff": "20261203"
   }
   ```

   `sell_cutoff` 是**持久配置**(YYYYMMDD):启用日写入一次,**每次 sell 都生效**,不是启用日一次性参数。
   早于该日的卖出行永不执行/不改写;写模式 sell 若缺该配置会 fail-closed(exit 2)。
3. 先跑历史过期卖出行基线:
   `python3 scripts/nextday_exec.py --baseline-report --date <启用日>`
   按输出把 `sell_cutoff` 写入 `data/auto_exec.json`(基线报告会给出建议);
   该参数只作一次性覆盖,日常不要依赖命令行传。
4. 首次接真实券商前:`--executor real` 需配置 `EXECUTOR_BROKER_URL/TOKEN/ACCOUNT`,未配置会 fail-closed(exit 2)。
5. 通知默认关闭:需要真实告警时显式 `EXEC_ALERTS_ENABLED=1`(见 `scripts/exec_alerts.py`)。
6. 装 timer 前核对与盘后任务时点不撞(§14:15:35/16:00/17:50/20:35/22:00 等),并跑
   `systemd-analyze verify` 逐单元校验。

### 0.1 安装前检查清单(逐项打勾;2026-12-03 安装前历史,已于 2026-12-04 00:00 安装 7 timer;状态列保留当时真值,现况见 §0.0)

| # | 检查项 | 命令 / 证据 | 期望 | 本次状态 |
|---|---|---|---|---|
| 1 | 代码已合 main 且云上已同步 | `git log origin/main -1`;云上 `git rev-parse HEAD` | 含执行器/适配层/对账/合规代码 | 待主控 merge |
| 2 | 计划/步骤数据就绪 | `ls -l static-site/data/nextday_plan.json auto_trade_steps.json`;22:30 生成成功 | 当日文件存在且日期正确 | 未安装,未核 |
| 3 | readiness mock 全绿 | `python3 scripts/check_exec_ready.py --mode mock` | rc=0,ready=True | 已有单测;装载前复跑 |
| 4 | readiness real 缺项 fail-closed | `python3 scripts/check_exec_ready.py --mode real` | rc=2 并列缺项(未接线前必须失败) | 预期 rc=2 |
| 5 | mock 5 日全链演练 PASS | `exec-dryrun-report.md` §2 命令 | `all_ok=True` | 2026-12-03 PASS |
| 6 | 总开关默认关 | `data/auto_exec.json` `enabled=false` | 干跑零 order/零写入 | 样本期保持 false |
| 7 | 卖出划断日持久配置 | 基线报告建议值写入 `sell_cutoff` | 写模式 sell 不缺配置 | 装载前写入 |
| 8 | 告警默认关闭 / 演练打桩 | `EXEC_ALERTS_ENABLED=0` 或 `--notify-dry-run` | 无真实通知 | 样本保持 0 |
| 9 | 时点不撞 + 单元语法 | `systemd-analyze verify`;对照 §14 时点 | 无冲突、verify PASS | 未执行(不装) |
| 10 | 回滚预案可执行 | 见 §5 | 关开关/停 timer/删单元三步可逆 | 见 §5 |

## 1. 执行器单元模板(`trade-nextday-exec@.service`,按 stage 实例)

```ini
# /etc/systemd/system/trade-nextday-exec@.service
[Unit]
Description=Nextday auto-trade executor (%i)
After=network-online.target

[Service]
Type=oneshot
User=ubuntu
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
Environment=TZ=Asia/Shanghai
# AUTO_EXEC 总开关在 data/auto_exec.json 内,enabled=false 时本单元零写入
Environment=SIM_TRADE_ENABLED=1
Environment=EXEC_ALERTS_ENABLED=0
# 日期由脚本内部取当天(--date 缺省 = 今天),不依赖未定义的 ${EXEC_DATE}
ExecStart=/home/ubuntu/code/trade-data/.venv/bin/python /home/ubuntu/code/trade-data/scripts/nextday_exec.py --stage %i
TimeoutStartSec=600
```

### 1.1 各 stage timer(模板实例 + 显式 `Unit=` 映射)

```ini
# /etc/systemd/system/trade-nextday-exec@place.timer
[Unit]
Description=09:15 挂单(限价=昨收)
[Timer]
Unit=trade-nextday-exec@place.service
OnCalendar=Mon-Fri 09:15 Asia/Shanghai
AccuracySec=1s
Persistent=false
[Install]
WantedBy=timers.target
```

```ini
# /etc/systemd/system/trade-nextday-exec@confirm.timer
[Unit]
Description=09:45 成交确认 + 昨日 submitted 持仓对账
[Timer]
Unit=trade-nextday-exec@confirm.service
OnCalendar=Mon-Fri 09:45 Asia/Shanghai
AccuracySec=1s
Persistent=false
[Install]
WantedBy=timers.target
```

```ini
# /etc/systemd/system/trade-nextday-exec@tail.timer
[Unit]
Description=14:57 尾盘兜底(撤单+市价)
[Timer]
Unit=trade-nextday-exec@tail.service
OnCalendar=Mon-Fri 14:57 Asia/Shanghai
AccuracySec=1s
Persistent=false
[Install]
WantedBy=timers.target
```

```ini
# /etc/systemd/system/trade-nextday-exec@sell.timer
[Unit]
Description=14:58 D+10 到期市价卖出(tail 14:57 之后 1 分钟,共用 steps 写锁,见 §1.1)
[Timer]
Unit=trade-nextday-exec@sell.service
OnCalendar=Mon-Fri 14:58 Asia/Shanghai
AccuracySec=1s
Persistent=false
[Install]
WantedBy=timers.target
```

```ini
# /etc/systemd/system/trade-nextday-exec@summary.timer
[Unit]
Description=15:05 当日汇总 + 熔断记账
[Timer]
Unit=trade-nextday-exec@summary.service
OnCalendar=Mon-Fri 15:05 Asia/Shanghai
AccuracySec=1s
Persistent=false
[Install]
WantedBy=timers.target
```

| 实例 | 时点 | 说明 |
|---|---|---|
| `place` | 09:15 | 限价挂单 + 失败重试/市价兜底骨架 |
| `confirm` | 09:45 | 查 today_entrusts/today_trades → filled/submitted;含昨日 submitted 持仓对账补写(仅最近 2 个交易日) |
| `tail` | 14:57 | decision C/C2 撤单+市价兜底(撤单失败写 cancel_failed 待对账) |
| `sell` | 14:58 | 到期市价卖出(`sell_cutoff` 来自持久配置,无需命令行参数) |
| `summary` | 15:05 | 汇总 done/failed + 熔断记账 + 对账不一致告警 |

**同一 steps 文件写锁互斥**:tail 与 sell 共用 `auto_trade_steps.json.lock`,执行器锁是
**非阻塞**的(抢不到直接 exit 3,不交错写)。**2026-12-04 10:00 时点调整后,tail 14:57、
sell 14:58,sell 保持「tail 之后 1 分钟」的先后顺序**(14:55 起实际顺序:
sim sell-order 14:55 → tail 14:57 → sell 14:58)。若某天 tail 超过 1 分钟未结束,
sell 会打印失败并 exit 3 —— 这是**有意的互斥**,不是故障:
等对方结束后手工补跑 `sudo systemctl start trade-nextday-exec@<stage>.service` 即可,
不要改成同一分钟双跑。

## 2. 到期卖出提醒单元样本(`trade-sell-due-reminder`)

```ini
# /etc/systemd/system/trade-sell-due-reminder.service
[Unit]
Description=D+10 到期卖出提醒
[Service]
Type=oneshot
User=ubuntu
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
Environment=TZ=Asia/Shanghai
# EXEC_ALERTS_ENABLED=1 才真发;首次演练用 --notify-dry-run
Environment=EXEC_ALERTS_ENABLED=1
ExecStart=/home/ubuntu/code/trade-data/.venv/bin/python /home/ubuntu/code/trade-data/scripts/check_sell_due_reminder.py
TimeoutStartSec=120
```

```ini
# /etc/systemd/system/trade-sell-due-reminder.timer
[Unit]
Description=14:50 到期卖出提醒
[Timer]
Unit=trade-sell-due-reminder.service
OnCalendar=Mon-Fri 14:50 Asia/Shanghai
AccuracySec=1s
Persistent=false
[Install]
WantedBy=timers.target
```

## 3. 手工安装步骤(2026-12-03 安装前历史,已于 2026-12-04 00:00 执行;保留供换机/重装复跑)

```bash
# 1) 路径存在性(云上只读核对,凡不存在即停)
ls -ld /home/ubuntu/code/trade-data /home/ubuntu/code/trade-data-signal
ls -l  /home/ubuntu/code/trade-data/.venv/bin/python
ls -l  /home/ubuntu/code/trade-data/scripts/nextday_exec.py

# 2) 写入单元文件(按 §1/§2 内容;模板 1 个 + timer 5 个 + 提醒 service/timer 各 1 个)

# 3) 语法/依赖校验(reload 前)
sudo systemd-analyze verify \
  /etc/systemd/system/trade-nextday-exec@.service \
  /etc/systemd/system/trade-nextday-exec@place.timer \
  /etc/systemd/system/trade-sell-due-reminder.service \
  /etc/systemd/system/trade-sell-due-reminder.timer

# 4) 生效(仍不 enable 也不 start)
sudo systemctl daemon-reload

# 5) 干跑核验:先手工触发一次,确认 enabled=false 时零 order/零写入
sudo systemctl start trade-nextday-exec@place.service
sudo journalctl -u trade-nextday-exec@place.service -n 50 --no-pager

# 6) 确认无异常后,再按 ops 流程 enable --now(本批不做)
```

## 4. 逐行自检表(样本提交前核对,2026-12-03)

| 检查项 | 期望 | 状态 |
|---|---|---|
| WorkingDirectory | `/home/ubuntu/code/trade-data` 存在(云上实测) | PASS |
| ExecStart 解释器 | `/home/ubuntu/code/trade-data/.venv/bin/python` 存在 | PASS |
| ExecStart 脚本路径 | `/home/ubuntu/code/trade-data/scripts/nextday_exec.py`(symlink→trade-data-signal) | PASS |
| 日期来源 | 脚本内部 `--date` 缺省今天,unit 无 `${EXEC_DATE}` 未定义变量 | PASS |
| 模板→实例 | timer 均显式 `Unit=trade-nextday-exec@<stage>.service` | PASS |
| 时点互斥 | tail 14:57 / sell 14:58(见 §1.1 时点调整说明);锁非阻塞 exit 3 已在 §1.1 说明处置 | PASS |
| 时区 | 每个 timer `OnCalendar=... Asia/Shanghai` + `TZ=Asia/Shanghai` | PASS |
| `sell_cutoff` | 持久配置(§0.2),不出现在 ExecStart,避免漏传 | PASS |
| 安装 | 2026-12-04 00:00 已写云上 `/etc/systemd/system`、daemon-reload、enable 7 timer;service 未启用 | 已执行 |

## 5. 回退(安装后按此执行;2026-12-04 00:00 已安装,以下为当前有效回退步骤)

```bash
# 1) 先关总开关(最快止血,只干跑不下单)
python3 scripts/nextday_exec.py --toggle off
# 或直接编辑 data/auto_exec.json: "enabled": false

# 2) 停并禁用执行器 timer(保留单元文件,便于回切)
sudo systemctl disable --now \
  trade-nextday-exec@place.timer trade-nextday-exec@confirm.timer \
  trade-nextday-exec@tail.timer trade-nextday-exec@sell.timer \
  trade-nextday-exec@summary.timer
sudo systemctl disable --now trade-sell-due-reminder.timer

# 3) 需要彻底移除时(可逆:样本在 git 里,重新 cp 即可)
sudo rm /etc/systemd/system/trade-nextday-exec@.service \
        /etc/systemd/system/trade-nextday-exec@*.timer \
        /etc/systemd/system/trade-sell-due-reminder.service \
        /etc/systemd/system/trade-sell-due-reminder.timer
sudo systemctl daemon-reload
```

- 只关执行:把 `data/auto_exec.json` 的 `enabled` 改回 `false`(或 `--toggle off` 写审计)。
- 只关通知:去掉 `EXEC_ALERTS_ENABLED`(或置 0),告警退化为 `[alert][off]` 日志。
- 恢复路径:单元文件全文在本文件 §1/§2,重新 `cp` + `daemon-reload` 即可;账本/步骤数据不受停 timer 影响。