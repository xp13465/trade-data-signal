# 执行器 timer 看门狗安装包(trade-exec-timer-watch)

> **状态(2026-12-06 核正):本包已装云上并启用(2026-12-05 01:46)。**
> 云上单元与本目录文件逐字节一致(sha256:service `f26ed760…f76f727` / timer
> `5f6597e9…d9ba4b1`),`trade-exec-timer-watch.timer` active,下次触发 2026-12-07 09:58;
> 早期「登记先行、安装未落地」期间的已知时间窗漂移告警窗口已随安装结束。
> 12-09 拍板:D10 的 `EXEC_ALERTS_ENABLED=1` 对**执行器服务**
> `trade-nextday-exec@.service` 已生效置 1(2026-12-09 用户拍板,原「12-08 另批」待办已闭环;
> 看门狗侧已是 1,详见 `docs/auto-trade/executor-systemd-sample.md` §6.1/§6.2)。

## 本包内容

| 文件 | 说明 |
|---|---|
| `trade-exec-timer-watch.service` | 只读 systemd 的 7-timer 看门狗(oneshot,`check_exec_timers_fresh.py --notify`,`TimeoutStartSec=600`) |
| `trade-exec-timer-watch.timer` | 交易日 09:58 / 15:15 / 23:15 三点触发(`AccuracySec=1s`,`Persistent=false`) |

两个文件从生成源 `docs/deploy/systemd-units-20260912.md` §2.46 的 ini 块**逐字节生成**
(`gen_systemd_units.parse_units` + `render_unit`),byte-parity 由
`scripts/tests/test_exec_timer_watch_install_20261204.py` 机检;**改字段请改生成源再重渲染**,
不要直接改本目录文件(否则 parity 测试红)。

## 安装/重装(云上;2026-12-05 01:46 已按此执行,本包不自动安装)

```bash
# 1. 云上代码仓同步到含本包的 main
cd /home/ubuntu/code/trade-data && git checkout main && git pull --ff-only
GIT_REPO=/home/ubuntu/code/trade-data-signal   # 生成源在代码仓
cp "$GIT_REPO/ops/auto-trade/install/trade-exec-timer-watch.service" /etc/systemd/system/
cp "$GIT_REPO/ops/auto-trade/install/trade-exec-timer-watch.timer" /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now trade-exec-timer-watch.timer
```

安装后首轮豁免(D5):`LastTriggerUSec` 为空且新装 24h 内不告警,首个 09:58/15:15/23:15
触发点起正常判定。

## 卸载

```bash
sudo systemctl disable --now trade-exec-timer-watch.timer
sudo rm /etc/systemd/system/trade-exec-timer-watch.{service,timer}
sudo systemctl daemon-reload
```

卸载必须同批回滚登记:`scripts/gen_schedule_stats.py` `CLOUD_MANAGED_UNITS` 去掉两条 +
生成源/快照 §2.46 移除 + 计数断言(17→15)同步,否则云上巡检报「登记表多/仅快照」漂移告警。

## 验收(2026-12-06 只读核已过一轮;重装后再跑)

```bash
systemctl show trade-exec-timer-watch.timer -p LoadState -p ActiveState -p LastTriggerUSec
# 期望:LoadState=loaded / ActiveState=active
systemctl list-timers trade-exec-timer-watch.timer --all
# 期望:3 个 OnCalendar 时点列全(09:58/15:15/23:15 Asia/Shanghai)
python3 scripts/check_exec_timers_fresh.py            # 手跑一轮判定(dry,健康应 exit 0)
sudo systemctl start trade-exec-timer-watch.service && systemctl status trade-exec-timer-watch.service --no-pager
# 期望:exit 0 / status inactive(dead,oneshot 正常)
```
