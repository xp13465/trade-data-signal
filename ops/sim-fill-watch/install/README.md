# 仿真交易成交看门狗 安装包(2026-12-14, #391)

`trade-sim-fill-watch.service/.timer` 的**唯一权威生成源** =
`docs/deploy/systemd-units-20260912.md` §2.48 的 ini 块;本目录文件由
`gen_systemd_units.render_unit` 从生成源逐字节渲染,**禁手改**(改字段请改 doc §2.48
再重渲染)。doc 生成源 / 本安装包 / 云上快照三方 byte-parity 由
`scripts/tests/test_sim_fill_watch_install_20261214.py` 机检(快照已先行入库照
exec-timer-watch 先例 commit 5d4284164,云上真实 unit 安装后由云上巡检
`--check-snapshot` 对账,L55 四副本纪律)。

## 云上安装/更新流程(手动,unit 文件 git pull 不自动更新)

```bash
# 1) 从本目录拷到云上(scp 经跳板,密钥见 memory ssh-cloud-uses-tdsignal-pem)
scp -i ~/tdsignal.pem ops/sim-fill-watch/install/trade-sim-fill-watch.{service,timer} \
  ubuntu@122.51.111.173:/tmp/
# 2) 云上落位 + 重载 + 启用
ssh -i ~/tdsignal.pem ubuntu@122.51.111.173 '
  sudo install -m 644 /tmp/trade-sim-fill-watch.service /tmp/trade-sim-fill-watch.timer /etc/systemd/system/
  sudo systemctl daemon-reload
  sudo systemctl enable --now trade-sim-fill-watch.timer
  systemctl list-timers | grep sim-fill-watch'
# 3) 手动跑一次验证: 首跑会发一封「状态初始化」告警(稳定键
#    sim_fill_watch_state|missing, 一次性), 之后无新成交零输出
sudo systemctl start trade-sim-fill-watch.service && journalctl -u trade-sim-fill-watch -n 30 --no-pager
```

改超时/时点/上限:改 `scripts/check_sim_trade_fills.py` 顶部常量或 doc §2.48 ini 块
→ 重渲染安装包 → 快照 txt 同批重生成 → 按上面流程同步云上(L55 四副本纪律)。
