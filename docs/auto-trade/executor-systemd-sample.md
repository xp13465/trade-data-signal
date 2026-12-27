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
- **注意②(「零写」须按行/按文件区分;2026-12-05 修复后按文件也成立)**:修复前
  `nextday_reconcile.py --dry-run` 仅**数据行零写**(无 reconcile 行入库),但 `db.init_db()`
  内部的 DROP/CREATE VIEW + commit 会重写 DB 文件页,实测 `sim_trade.db` sha256 由
  `cf10d3a5…` 变 `15647c9a…`(mtime=运行时刻)。**2026-12-05 修复**:dry-run 改为
  `db.connect`(跳过 ensure_schema)+ 不隐式创建 mock 状态文件(缺失 exit 2)+ 禁用 broker
  IO 日志——对已初始化库**逐字节零写**(连跑两轮 md5 不变);dry-run 打未初始化/不存在的库
  → exit 2 干净报错,不再静默建库。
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
     "etf_open_cap": 20000,
     "sell_cutoff": "20261203"
   }
   ```

   `etf_open_cap` 是单 ETF 未平仓累计买入金额上限(元,默认 20000 = 2 笔×1 万;2026-12-28 #458):
   同一 ETF 已持有 1 万可再买 1 万,累计超过 2 万才拒绝加仓(`duplicate_position`)。省略即用默认值。
   `sell_cutoff` 是**持久配置**(YYYYMMDD):启用日写入一次,**每次 sell 都生效**,不是启用日一次性参数。
   早于该日的卖出行永不执行/不改写;写模式 sell 若缺该配置会 fail-closed(exit 2)。
3. 先跑历史过期卖出行基线:
   `python3 scripts/nextday_exec.py --baseline-report --date <启用日>`
   按输出把 `sell_cutoff` 写入 `data/auto_exec.json`(基线报告会给出建议);
   该参数只作一次性覆盖,日常不要依赖命令行传。
4. 首次接真实券商前:`--executor real` 需配置 `EXECUTOR_BROKER_URL/TOKEN/ACCOUNT`,未配置会 fail-closed(exit 2)。
5. 通知默认关闭:需要真实告警时显式 `EXEC_ALERTS_ENABLED=1`(`day_unfilled` / `sell_due` 业务结果直达例外,见第 8 项;见 `scripts/exec_alerts.py`)。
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
| 8 | 告警开关 / 演练打桩 | `EXEC_ALERTS_ENABLED=0` 或 `--notify-dry-run` | 除 `day_unfilled`(#426)、`sell_due`(#430 到期卖出提醒;两者均业务结果直达,**不受该开关约束**)外无真实通知 | 生产 12-09 已置 1,样本同步 |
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
Environment=EXEC_ALERTS_ENABLED=1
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
# #430:到期卖出提醒已业务结果直达,不受 EXEC_ALERTS_ENABLED 约束(云上实测 0 仍真发);
# 该开关对本脚本已无静音作用,静音请停 timer;首次演练用 --notify-dry-run
Environment=EXEC_ALERTS_ENABLED=0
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
- 只关通知:去掉 `EXEC_ALERTS_ENABLED`(或置 0),**执行器 7 类故障告警**退化为 `[alert][off]` 日志。
- **例外(业务结果直达,不受 `EXEC_ALERTS_ENABLED` 约束)**:
  - `day_unfilled`(#426 当日买入未成交):云上 summary 现置 1;要静音它必须停 `trade-nextday-exec@summary.timer` 或关 AUTO_EXEC(关 AUTO_EXEC 后 summary 非写模式不发)。
  - `sell_due`(#430 到期卖出提醒):云上 `trade-sell-due-reminder.service` 实测 `EXEC_ALERTS_ENABLED=0` 仍会真发;要静音它必须停 `trade-sell-due-reminder.timer`(12-23 曾因此开关=0 变成哑告警)。注意:停 timer 会触发 `trade-exec-timer-watch` 看门狗告警(=漏跑安全网,属预期;`scripts/check_exec_timers_fresh.py` 覆盖 sell-due-reminder 14:50)。
- 历史日期手动重跑 `--stage summary` 会按该日期发 `day_unfilled`(dedup 键带日期);不该外发时加 `--notify-dry-run`。
- **不要在 09:15 买阶段(place)前手动跑 `--stage summary`**:summary 会把当日 pending 买入行标成「15:05 汇总: 未执行」(带 `summary_skipped_no_exec` 标记),后续 place 会按幂等跳过该标的、当天就不再买;该动作只应在 15:05 之后跑。
- 恢复路径:单元文件全文在本文件 §1/§2,重新 `cp` + `daemon-reload` 即可;账本/步骤数据不受停 timer 影响。

## 6. 静默停止看门狗(2026-12-04 设计;**2026-12-05 01:46 已装云上并启用**,12-07 09:58 首跑)

病灶:上面 7 个 timer 全部 `Persistent=false`,漏跑不自动补;而 ops_monitor 只比「unit 集合
> + 调度态」、schedule_monitor 的 47 个任务清单不含它们 ⇒ **timer 被停/计划点没触发**只有人
> 肉发现。AUTO_EXEC 打开后漏跑 = 漏挂单/漏撤单/漏卖,必须有独立数据级告警。
> **2026-12-24(#424 P1-2)扩围**:监控范围 7→11 timer,新增 4 个 sim stage timer
> (`trade-sim-trade-{signal,buy-fill,sell-order,settle}.timer`,22:45/09:50/14:55/22:50);
> 单次 notify 超时 30→20s(最坏 22 次发送×20s + 11×systemctl 10s = 550s < 外层 600s)。
> 脚本:`scripts/check_exec_timers_fresh.py`;用例:`scripts/tests/test_exec_timers_freshness.py`。
> **2026-12-04 交付批次红线**:当轮只交代码 + 本文样本 + 单元测试,不安装、不改云上、不启 AUTO_EXEC。
> **2026-12-06 状态核正**:云上已于 2026-12-05 01:46 安装并启用本对单元(与仓库 `ops/auto-trade/install/`
> 逐字节 sha256 一致,timer active,下次触发 2026-12-07 09:58);AUTO_EXEC 已于 2026-12-09 01:08 启用,`EXEC_ALERTS_ENABLED`
> 侧状态见 §6.2 状态更新。

### 6.1 判据与宽限(与脚本 `DEFAULT_TIMERS` 逐条对齐;改时点必须两处一起改)

| 脚本 timer | 计划(Asia/Shanghai) | 宽限 | 说明 |
|---|---|---|---|
| `trade-nextday-exec@place.timer` | 09:15 | 10 分钟 | 挂单 |
| `trade-nextday-exec@confirm.timer` | 09:45 | 10 分钟 | 成交确认 |
| `trade-sell-due-reminder.timer` | 14:50 | 10 分钟 | 到期卖出提醒 |
| `trade-nextday-exec@tail.timer` | 14:57 | 10 分钟 | 尾盘兜底 |
| `trade-nextday-exec@sell.timer` | 14:58 | 10 分钟 | 到期卖出 |
| `trade-nextday-exec@summary.timer` | 15:05 | 10 分钟 | 当日汇总 |
| `trade-sim-reconcile.timer` | 23:05 | 10 分钟 | 模拟账本对账 |
| `trade-sim-trade-signal.timer` | 22:45 | 10 分钟 | 仿真信号定格(#424 纳入) |
| `trade-sim-trade-buy-fill.timer` | 09:50 | 10 分钟 | 仿真买入成交落账(#424 纳入) |
| `trade-sim-trade-sell-order.timer` | 14:55 | 10 分钟 | 仿真到期卖出(#424 纳入) |
| `trade-sim-trade-settle.timer` | 22:50 | 10 分钟 | 仿真结算确认(#424 纳入) |

> **宽限统一 10 分钟(2026-12-04 复审 F2)**:原 summary/reconcile 给 20 分钟会让 15:15 / 23:15
> 两个检查点看到的是「上一交易日」的期望,与本表不符。LastTriggerUSec 是**触发时刻**(正常 1s 内),
> 不需要为任务耗时留宽限;10 分钟足够覆盖 systemd 调度抖动,且 15:05+10=15:15、23:05+10=23:15
> 正好卡在检查点(判据用 `<= now`,含等号才算 due)。

判定(只读 `systemctl show <timer> -p LoadState -p ActiveState -p SubState -p LastTriggerUSec
-p ActiveEnterTimestamp`):
- **非交易日/周末/节假日**:直接退出 0,不判定、不告警(日历源 `data/trade_dates.txt`);
- **交易日历最新日期 < 今天**:退出 2(日历陈旧/取不到,不当休市静默放过);
- **timer 不存在/未加载**(LoadState≠loaded):告警「unit 不存在/未加载」;
- **timer 被停**(ActiveState∉active/activating/reloading,含 failed):告警「timer 已停止」;
- **到点+宽限后仍未触发**(LastTriggerUSec 为空或早于应触发点):告警「静默未触发」;
- **LastTriggerUSec 在未来 > 5 分钟**:告警「触发时刻异常」(时钟/属性被写坏,不当健康);
- **首轮豁免(D5)**:LastTrigger 为空且 ActiveEnterTimestamp 在 24h 内(新装 timer 还没赶上首个
  应触发点)→ 判 not_due,不告警、不判健康、不发假恢复;装完满 24h 仍从未触发才告警。
「最近应触发点」= 过去 5 个交易日内已过 `计划点+宽限` 的最大者(支持跨周末回看,如周一
09:58 回看上周五 23:05 的 reconcile)。

### 6.2 timer 样本(非交易关键点 09:58 / 15:15 / 23:15;**2026-12-05 01:46 已装云上并启用**)

> **状态更新(2026-12-05 入库,2026-12-06 核正安装态)**:安装包已入库 `ops/auto-trade/install/`
> (`trade-exec-timer-watch.service/.timer` + README,从生成源
> `docs/deploy/systemd-units-20260912.md` §2.46 逐字节生成,byte-parity 由
> `scripts/tests/test_exec_timer_watch_install_20261204.py` 机检);`CLOUD_MANAGED_UNITS`
> 已同批登记(15→17)。**云上已于 2026-12-05 01:46 安装并启用**:云上单元与仓库安装包逐字节
> sha256 一致,`trade-exec-timer-watch.timer` active、下次触发 2026-12-07 09:58(周一);
> 此前「登记先行到安装落地」的已知时间窗漂移告警窗口已随安装结束。
> **D10 提示仍有效**:安装与 `EXEC_ALERTS_ENABLED=1` 成对——看门狗侧该键已随安装生效
> (云上 service Environment 实测含 `EXEC_ALERTS_ENABLED=1`);执行器服务
> `trade-nextday-exec@.service` 侧已按 2026-12-09 用户拍板由 0 置 1(生产与样本同步;
> `trade-sell-due-reminder.service` 保持 0 —— #430 起该服务的到期卖出提醒已业务结果直达,
> 0 不再静音它,静音请停 `trade-sell-due-reminder.timer`),本对看门狗单元不动它。

时点理由:09:58 避开 `trade-intraday-snapshot` 的 09:55 档(原任务书建议 09:55,与它同点,故后移 3 分钟);
15:15 无既有任务;23:15 与 reconcile 23:05 可能同窗,但本检查只读 systemd、不写任何业务数据,
且 reconcile 是否触发在 23:05 当下就写入 LastTriggerUSec,不需要等它跑完。

`trade-exec-timer-watch.service`(仓库安装包 `ops/auto-trade/install/`;云上已装,2026-12-05 01:46):
```ini
[Unit]
Description=Executor 7 timer silent-stop watchdog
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
# D10: 必须与 AUTO_EXEC 同批置 1。若装 timer 时这里仍为 0, 脚本走 dry 分支: 发现异常会 exit 1,
# 被 check_failed_units 当「单元失败」再报一次(且拿不到本脚本正文)——装 timer 与开 AUTO_EXEC 同批。
Environment=EXEC_ALERTS_ENABLED=1
ExecStart=/home/ubuntu/code/trade-data/.venv/bin/python /home/ubuntu/code/trade-data/scripts/check_exec_timers_fresh.py --notify
# D12 最坏路径: 7 条都异常最多 7 次告警 + 同日可能还有 7 次恢复 = 14 次发送; 单次 notify 超时 30s
# ⇒ 14×30=420s, 加 7×systemctl 10s=70s, 约 490s < 外层 600s(留 110s 梯度)。改内层超时必须同步改外层。
TimeoutStartSec=600
```

`trade-exec-timer-watch.timer`(仓库安装包 `ops/auto-trade/install/`;云上已装,2026-12-05 01:46):
```ini
[Unit]
Description=09:58/15:15/23:15 executor timer freshness watchdog

[Timer]
Unit=trade-exec-timer-watch.service
OnCalendar=Mon..Fri 09:58 Asia/Shanghai
OnCalendar=Mon..Fri 15:15 Asia/Shanghai
OnCalendar=Mon..Fri 23:15 Asia/Shanghai
AccuracySec=1s
Persistent=false

[Install]
WantedBy=timers.target
```

> 注意:这 3 个时点写成一行一个 `OnCalendar=`(systemd 允许多行,等价于三次)。
> 安装属于启 AUTO_EXEC 的前置批次:仓库侧安装包+登记已完成,云上安装也已于 2026-12-05 01:46
> 落地(timer active,2026-12-07 09:58 首跑)。执行器服务 `trade-nextday-exec@.service`
> 侧的 `EXEC_ALERTS_ENABLED` 已于 2026-12-09 按用户拍板置 1(D10;看门狗侧已是 1),
> 无剩余动作。

**接线备选与取舍**:
- ①**独立 timer(默认采用)**:09:58/15:15/23:15 三次/天,覆盖盘中与夜间关键点;只读 systemctl,零业务写。
- ②**挂 `schedule_monitor.sh` 尾部每 15 分钟**(与 `check_sim_trade_days.py` 同款):漏跑检测延迟
  ≤15min,但多 96 次/天 systemctl 读、且把「执行器专有告警」混进全站监控链;不采用。
- ③**挂 `cloud_unit_patrol.sh`(08:27 一天一次)**:它只跑早上,覆盖不到 14:50~23:05 的下午/夜间
  执行器;要在它里面补 15:15/23:15 就变成新增时点副本(与①②等价但更隐晦),不采用。

### 6.3 告警文案 / 静音 / 恢复

- 告警 subject:`[告警][执行器] {阶段} timer 异常(stale|inactive|missing|clock_skew) MM-DD HH:MM`;
  正文含 timer 名、计划点+宽限、应触发点、实际 LastTriggerUSec、ActiveEnterTimestamp、
  LoadState/ActiveState、处置命令(`systemctl status` / `journalctl -u <service> --since today`)、
  `dedup_key`。
- 去重:key = `exec_timer_{kind}|{unit}|{应触发时点}|g{代数}`,24h 内同 key 不重复;跨日换新 key。
  **代数(F1)**:每次恢复后该 unit 代数 +1 ⇒ 恢复后同日再异常用新 key,不被恢复前 24h 窗吞;
  恢复消息键(`..._recovery`)同样带代数,也不被旧窗吞。
- 恢复:同一 unit 下一轮判定健康 → 发一次 `[恢复][执行器] ...`,清掉该 unit 的告警键,代数 +1。
- **临时静音**:timer 环境加 `EXEC_TIMER_WATCH_MUTE=1`(或手动跑加 `--mute`),整轮不判定/不告警/不写状态。
- 状态文件:`data/alerts/exec_timer_watch_state.json`(运行时数据,不进 git;30 天未恢复的键自动清理;
  `_generations{unit:n}` 保存恢复代数)。
- 退出码:0=本轮完成(健康,或异常已交 notify 发出/被 24h 窗抑制;非交易日/静音同);
  1=仅 dry 模式发现异常(手跑/CI 可见);2=无法判定(systemd/日历读不到/单条读不到)或告警未确认发出。
  **真实运行不因「发现故障」而 exit 非 0**——否则本 service 会被 `check_failed_units` 当单元失败
  再报一次,与自身告警重复;与 `check_monitor_heartbeat.py` 同口径(0=已处置 / 2=未确认)。
  **D10 连带**:装 timer 时若 `EXEC_ALERTS_ENABLED=0`,脚本走 dry 分支 → 发现异常 exit 1 →
  仍会被 `check_failed_units` 二次告警(且拿不到本脚本正文);所以装 timer 必须与开 AUTO_EXEC 同批,
  并把样本里的 `EXEC_ALERTS_ENABLED` 一起置 1(当前生产与样本均已置 1,2026-12-09 拍板)。