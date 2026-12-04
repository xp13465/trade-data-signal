# 执行器 timer 看门狗安装包(trade-exec-timer-watch)

> **状态(2026-12-05):本包只进仓,尚未装云上。**
> 云上安装批必须在 **12-08 开 AUTO_EXEC 前同批落地**(D10:`EXEC_ALERTS_ENABLED=1` 必须与
> AUTO_EXEC 同批置 1;详见 `docs/auto-trade/executor-systemd-sample.md` §6.1/§6.2)。
> 登记已先行(`scripts/gen_schedule_stats.py` 的 `CLOUD_MANAGED_UNITS` 含本对 service+timer,
> 15→17),故云上安装落地前,云上 `trade-cloud-unit-patrol` 会报「仅快照 2 unit / 登记表多 2」
> 类漂移告警——属已知时间窗告警,安装即自愈,勿当故障处置(生成源说明见
> `docs/deploy/systemd-units-20260912.md` §2.46)。

## 本包内容

| 文件 | 说明 |
|---|---|
| `trade-exec-timer-watch.service` | 只读 systemd 的 7-timer 看门狗(oneshot,`check_exec_timers_fresh.py --notify`,`TimeoutStartSec=600`) |
| `trade-exec-timer-watch.timer` | 交易日 09:58 / 15:15 / 23:15 三点触发(`AccuracySec=1s`,`Persistent=false`) |

两个文件从生成源 `docs/deploy/systemd-units-20260912.md` §2.46 的 ini 块**逐字节生成**
(`gen_systemd_units.parse_units` + `render_unit`),byte-parity 由
`scripts/tests/test_exec_timer_watch_install_20261204.py` 机检;**改字段请改生成源再重渲染**,
不要直接改本目录文件(否则 parity 测试红)。

## 安装(云上,由安装批执行;本包不自动安装)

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

## 验收(安装批装完跑)

```bash
systemctl show trade-exec-timer-watch.timer -p LoadState -p ActiveState -p LastTriggerUSec
# 期望:LoadState=loaded / ActiveState=active
systemctl list-timers trade-exec-timer-watch.timer --all
# 期望:3 个 OnCalendar 时点列全(09:58/15:15/23:15 Asia/Shanghai)
python3 scripts/check_exec_timers_fresh.py            # 手跑一轮判定(dry,健康应 exit 0)
sudo systemctl start trade-exec-timer-watch.service && systemctl status trade-exec-timer-watch.service --no-pager
# 期望:exit 0 / status inactive(dead,oneshot 正常)
```
