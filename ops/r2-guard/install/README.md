# R2 免费额度护栏 安装包(2026-12-10)

`trade-r2-capacity-guard.service/.timer` 的**唯一权威生成源** =
`docs/deploy/systemd-units-20260912.md` §2.47 的 ini 块;本目录文件由
`gen_systemd_units.render_unit` 从生成源逐字节渲染,**禁手改**(改字段请改 doc §2.47
再重渲染)。三方 byte-parity(doc 生成源 / 云上快照 `docs/deploy/systemd-units-cloud-snapshot.txt`
/ 本安装包)由 `scripts/tests/test_r2_capacity_guard.py` 机检。

## 云上安装/更新流程(手动,unit 文件 git pull 不自动更新)

```bash
# 1) 从本目录拷到云上(scp 经跳板,密钥见 memory ssh-cloud-uses-tdsignal-pem)
scp -i ~/tdsignal.pem ops/r2-guard/install/trade-r2-capacity-guard.{service,timer} \
  ubuntu@122.51.111.173:/tmp/
# 2) 云上落位 + 重载 + 启用
ssh -i ~/tdsignal.pem ubuntu@122.51.111.173 '
  sudo install -m 644 /tmp/trade-r2-capacity-guard.service /tmp/trade-r2-capacity-guard.timer /etc/systemd/system/
  sudo systemctl daemon-reload
  sudo systemctl enable --now trade-r2-capacity-guard.timer
  systemctl list-timers | grep r2-capacity'
# 3) 手动跑一次验证(journal + data/logs/r2_capacity_guard_*.log)
sudo systemctl start trade-r2-capacity-guard.service && journalctl -u trade-r2-capacity-guard -n 30 --no-pager
```

改超时/时点/阈值:改 `scripts/r2_capacity_guard.py` 顶部常量(阈值)或 doc §2.47 ini 块
(时点/超时)→ 重渲染安装包 → 按上面流程同步云上 → 快照 txt 同批重生成(L55 四副本纪律)。

## 2026-12-24 变更(#429 D2):timer 增第二时点 20:55

本目录 timer 现为 `OnCalendar=*-*-* 08:07:00` + `*-*-* 20:55:00` 两个时点(20:55 = 21:00
备份换轮前测日内峰值)。**云上必须重装一次**(照上面 1)~3) 流程;重装后核对
`systemctl list-timers | grep r2-capacity` 出现两个 NEXT 时点,`systemctl show -p
OnCalendar trade-r2-capacity-guard.timer` 含两行。D1 保留期收紧(代码侧 pre-upload 2→1 /
state 14→7)随云上 `git pull` 后既有备份 timer 自动生效,**无 unit 改动**。
