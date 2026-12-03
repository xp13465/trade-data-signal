# 自动交易「切真实券商」上线 checklist(G20)

> 建立:2026-12-03(批 4b)。**本批不接真券商、不装 timer、不启 AUTO_EXEC**;本文是未来真切的核对单。
> 口径诚实标注:15 笔/秒、15% 撤单率、50ms 间隔是**项目自设更严内控**,不是交易所官方阈值
> (官方程序化交易高频线常见口径为 300 笔/秒 或 20000 笔/日;项目为了留余量设更严数字)。

## 一、一键自检

```bash
python3 scripts/check_exec_ready.py            # 默认 mock:代码侧 readiness(只读,不触网)
python3 scripts/check_exec_ready.py --mode real  # 真切前:7 项全核,缺项 exit 2 并列出
```

`check_exec_ready.py` 红线:**绝不构造 `EasyTraderClient`、零写入、不触网**;「客户端健康」
只核 URL/Token 配置是否齐全,不发起探测。真实登录态靠执行器 `prepare()` 在运行时核验。

## 二、7 项(real 模式全必过)

| # | 项 | 怎么核 | 缺项后果 |
|---|---|---|---|
| 1 | 报备号/策略ID | `EXECUTOR_FILING_NO`、`EXECUTOR_STRATEGY_ID` 已填(非 TODO/待填) | real fail-closed 拒绝启动;不写 token 到任何文件 |
| 2 | 账户 | `EXECUTOR_BROKER_ACCOUNT` 已填 + `data/auto_exec.json` 存在且 `daily_amount_cap > 0`、`max_orders_per_day >= 1`、`min_balance >= 0` 均合法 | 拒绝启动 |
| 3 | 客户端配置 | `EXECUTOR_BROKER_URL` + `EXECUTOR_BROKER_TOKEN` 已配(仅配置层) | 拒绝启动 |
| 4 | 限速 | `exec_compliance` 可加载;默认 1/秒,硬上限 15/秒(>=15 需 `--allow-hf`) | 拒绝启动 |
| 5 | 日志留存 | 月度归档 + 留存巡检已纳入 `exec_audit_*.jsonl` | 合规缺口 |
| 6 | 对账 | `nextday_reconcile.py` 在位 + 公开导出已过滤 `stage='reconcile'` + **真实调用一次 `--dry-run`(内存空账本烟测)blocking=0、零写入**。⚠️ 烟测不含真实账户数据,真切当天必须再用 live 账本跑一次 `--date <今天> --executor real --dry-run` 确认 blocking=0 | 对账差异可能外泄 / 真实数据未对账 |
| 7 | 风控/熔断 | `exec_risk` 纯函数自测通过(金额 1 正 1 负,熔断默认关) | 无刹车 |

## 三、真切前的人工动作(不在本脚本自动做)

1. 券商侧确认已报备程序化交易,账户已登录、资金/持仓与本地账本对平。
2. `data/auto_exec.json`:`enabled` 先保持 `false`,灰度期每日 1 笔、最小 100 股。
3. 先 `EXECUTOR=real` 跑一次 `--dry-run` 的 `nextday_exec`(只读券商、不下单),核对 `prepare`/账户读回。
4. 观察 5 个交易日:挂单成功/回报/记账闭环、资金与持仓逐笔一致、无漏成交。
5. 手动切 `enabled=true` 前,确认 `data/exec_compliance_state.json` 无残留 stop(`--reset-stop`)。

## 四、回退(任一异常立即执行)

```bash
# 1) 一键退回「只生成计划不执行」
python3 scripts/nextday_exec.py --toggle off      # 写审计
# 或直接改 data/auto_exec.json enabled=false
# 2) 撤销当日全部挂单(执行器 --cancel-all 走券商撤单)
python3 scripts/nextday_exec.py --cancel-all --date <今天>
# 3) 合规 stop 人工恢复(撤单率误伤/自锁排查后)
python3 scripts/exec_compliance.py --reset-stop
# 4) 对账确认无漂移
python3 scripts/nextday_reconcile.py --date <今天> --executor real --dry-run
```

> 真实下单的停手优先级:**总开关 off > 一键全撤 > 合规 reset**。任何一步失败都要人工介入,
> 不允许「继续跑看看」(见 CLAUDE.md §23.11 冲突/覆盖绝不静默、§5.9 实施前三验)。