# 自动执行器 / 到期提醒 systemd 单元样本(批 3b,**不安装**)

> 用途:批 3b 只产出样本与安装步骤,供主控验收后单独走 ops 步骤安装。
> **本批红线**:不装生产 timer、不接真实券商客户端、不发真实通知;`data/auto_exec.json`
> `enabled` 默认 false,AUTO_EXEC 未启用时执行器只打印将执行动作(零写入/零下单)。
> 生产定时任务全在云上 systemd timer,本地 mac 不跑定时任务(见 CLAUDE.md §14)。

## 0. 安装前检查清单(主控 ops 步骤,未执行)

1. `static-site/data/nextday_plan.json` / `auto_trade_steps.json` 数据就绪(22:30 计划生成成功)。
2. `data/auto_exec.json` 内容人工确认:`enabled` 仍为 `false` 时**只干跑**,确认足够后再切 true。
3. 先跑历史过期卖出行基线:
   `python3 scripts/nextday_exec.py --baseline-report --date <启用日>`
   启用日执行 sell 时带 `--sell-cutoff <启用日>`,把 dry-run 期遗留过期行留在历史里(不改写)。
4. 首次接真实券商前:`--executor real` 需配置 `EXECUTOR_BROKER_URL/TOKEN/ACCOUNT`,未配置会 fail-closed(exit 2)。
5. 通知默认关闭:需要真实告警时显式 `EXEC_ALERTS_ENABLED=1`(见 `scripts/exec_alerts.py`)。
6. 装 timer 前核对与盘后任务时点不撞(§14:15:35/16:00/17:50/20:35/22:00 等)。

## 1. 执行器单元样本(`trade-nextday-exec@.service`,模板按 stage 实例)

```ini
[Unit]
Description=Nextday auto-trade executor (%i)
After=network-online.target

[Service]
Type=oneshot
User=ubuntu
WorkingDirectory=/home/ubuntu/code/trade
# AUTO_EXEC 总开关在 data/auto_exec.json 内,enabled=false 时本单元零写入
Environment=SIM_TRADE_ENABLED=1
Environment=EXEC_ALERTS_ENABLED=0
ExecStart=/home/ubuntu/code/trade-data/.venv/bin/python scripts/nextday_exec.py --stage %i --date ${EXEC_DATE}
TimeoutStartSec=600
```

```ini
# trade-nextday-exec-place.timer
[Unit]
Description=09:15 挂单(限价=昨收)
[Timer]
OnCalendar=Mon-Fri 09:15 Asia/Shanghai
Persistent=false
[Install]
WantedBy=timers.target
```

| 实例 | 时点 | 说明 |
|---|---|---|
| `place` | 09:15 | 限价挂单 + 失败重试/市价兜底骨架 |
| `confirm` | 09:26 | 查 today_entrusts/today_trades → filled/submitted;含昨日 submitted 持仓对账补写 |
| `tail` | 14:55 | decision C/C2 撤单+市价兜底(撤单失败写 cancel_failed 待对账) |
| `summary` | 15:05 | 汇总 done/failed + 熔断记账 + 对账不一致告警 |
| `sell` | D+10 14:55 | 到期市价卖出(启用日带 `--sell-cutoff <启用日>`) |

## 2. 到期卖出提醒单元样本(`trade-sell-due-reminder`)

```ini
# trade-sell-due-reminder.service
[Unit]
Description=D+10 到期卖出提醒
[Service]
Type=oneshot
User=ubuntu
WorkingDirectory=/home/ubuntu/code/trade
# EXEC_ALERTS_ENABLED=1 才真发;首次演练用 --notify-dry-run
Environment=EXEC_ALERTS_ENABLED=1
ExecStart=/home/ubuntu/code/trade-data/.venv/bin/python scripts/check_sell_due_reminder.py
TimeoutStartSec=120
```

```ini
# trade-sell-due-reminder.timer
[Unit]
Description=14:50 到期卖出提醒
[Timer]
OnCalendar=Mon-Fri 14:50 Asia/Shanghai
Persistent=false
[Install]
WantedBy=timers.target
```

## 3. 回退

- 只关执行:把 `data/auto_exec.json` 的 `enabled` 改回 `false`(或 `--toggle off` 写审计)。
- 只关通知:去掉 `EXEC_ALERTS_ENABLED`(或置 0),告警退化为 `[alert][off]` 日志。
- 停 timer:`systemctl disable --now <unit>.timer`(安装后由主控 ops 步骤执行,本批不涉及)。