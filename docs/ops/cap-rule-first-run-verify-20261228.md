# #458 同ETF累计买入上限2万 首次真实运行核验报告(2026-12-28)

- 核验人:tester agent(只读;sqlite 全部 SELECT,云上零文件改动)
- 核验时点:2026-12-28 17:17~17:30 CST(今早 09:50 buy_fill 之后)
- 背景:main 7b65d50b9(#458,#451 同批)昨晚 23:20 上线;今早 09:50 buy_fill 首次带新代码运行

## 结论总览(六项)

| # | 核验项 | 结论 |
|---|---|---|
| 1 | 云上代码真生效 | PASS(三重证据:git/常量/新日志字段)
|
| 2 | 今早 09:50 buy_fill 运行 | PASS(成功空跑;159059 阻断场景未触发=今日无新信号,非规则失效)
|
| 3 | 账本完整性 | PASS(孤儿x3=0/每order有效fill=1/159059持仓=20000顶满cap)
|
| 4 | D1-D3/看门狗 | PASS(今日零 sim_result 类告警;SIM_RESULT_OK 多轮)
|
| 5 | simtrade.json 导出字段 | 上版(12-25 22:55)无 buy_fill_rule 新字段名=符合预期;今晚 22:55 首次新代码导出
|
| 6 | 前端/数据层抽查 | 前端 PASS(三站+本地 md5 同值);数据层待今晚 22:55
|

## 1. 云上代码真生效:PASS

- ssh 只读:git HEAD=7b65d50b9,branch=main,工作区干净,HEAD==origin/main
- ETF_OPEN_CAP=20000.0 在 scripts/sim_trade_trigger.py:83、scripts/exec_risk.py:36;nextday_exec.py:75 引用并支持 auto_exec etf_open_cap 覆盖(:686 config.get('etf_open_cap') or ETF_OPEN_CAP)
- 运行证据(最硬):今早 09:50 buy_fill 的 sim_trade_systemd.log 行与 sim_trade_event trigger_run payload **首次出现新字段** duplicate_skipped=0 / catchup_inserted=0 / catchup_skipped_window=13 / catchup_already=0;12-25 及以前同 stage 行均无这些字段
- 生产 unit 真实路径:trade-sim-trade@buy_fill.service ExecStart 跑 trade-data-signal 树脚本(main@7b65d50b9),--db 指向 /home/ubuntu/code/trade-data/data/sim_trade.db(两棵均为真实目录非 symlink,以 unit 为准)

## 2. 今早 09:50 buy_fill 运行:成功空跑,159059 未触发

- journalctl:09:50:00 Starting -> Finished,Deactivated successfully(exit 0,0 脚本 stdout 因 unit 重定向到 sim_trade_systemd.log)
- 日志原文(摘):{stage: buy_fill, date: 20261228, signals: 0, orders: 0, fills: 0, fill_failed: 0, skipped: 0, triggers: 0, alerts: [], duplicate_skipped: 0, catchup_inserted: 0, catchup_skipped_window: 13, catchup_already: 0, exec_mode: quote_at_action}
- 13 条 backfill_catchup_skipped 事件(09:50,orig_date 20260903~20261217 的历史回填信号超窗未补)= 既有回填链行为,与 #458 无关
- 14:55 sell_order 同样成功:positions=0(D+10 未到,无到期持仓)
- **159059 今日无新信号为计划本来空(三源自证,非丢信号)**:
  - sim_trade_signal 表 signal_date/exec_date=20261228 均 0 行
  - auto_trade_steps.json date=20261228 全 action 0 条;nextday_plan.json 仍是 12-25 版(date=20261225)
  - 看门狗 SIM_RESULT_OK date=20261228 expected=0 signals=0 fills=0
- buy_skipped_duplicate_position 事件全历史 0 条(无触发点);159059 信号史仅两笔(20261222→exec 20261223、20261224→exec 20261225,各 amount=10000)

## 3. 账本完整性:PASS(实测 SQL)

- 孤儿:fill->order=0,order->signal=0,trigger->signal=0
- 重复:全部 order 有效 fill(confirmed/filled)恰 1 笔;有 2 笔 fill 的 order 均为 provisional->confirmed 的 supersedes 链,不重复计仓
- 159059 当前持仓 open_amount=20000.0(两笔 confirmed buy:12-23 recheck_bar_verified/feasibility=verified;12-25 backfill_etf_open/feasibility=unverified_no_bar,各 net=10000)——**恰好顶满 2 万 cap**,下次该标的出现买入信号时即首次真实触发阻断
- 待执行信号(exec_date>=20261228)=0 条;已平仓标的余额为历史盈亏残差(如 159103 -9915.19),非孤儿记录

## 4. D1-D3 一致性看门狗:PASS

- 今日 alert_ledger.jsonl 共 35 条记录,sim_result/仿真相关 0 条(仅盘中信号报告/异动类通知)
- schedule_monitor 每 15min 跑 check_sim_trade_result.py:SIM_RESULT_OK date=20261228 expected=0 signals=0 fills=0(10:05 起多轮均 OK);SIM_DAYS_OK runs_total=102 warn_history=0
- 配套在位:check_sim_trade_result.py 已把 buy_skipped_duplicate_position 列入 FAILURE_EVENT_TYPES 合法终态——未来阻断真实触发时**不会**误报 fill_missing 假 critical
- latest.md 最新 SEVERE=17:04 r2_upload_async 锁跳过(与本规则无关,既有环境告警,如实登记);前一次 SEVERE=12-26 云上 failed unit(同样无关)

## 5. simtrade.json 导出字段:上版无新字段名=符合预期

- 上一版 generated_at=2026-12-25T22:55:00(注:任务书'昨晚22:55'不准——12-26/27 为周末非交易日,导出 timer 未跑,上次实跑=周五 12-25)
- 实测该版 trades[] 含裸字段 fill_rule/feasibility_status(旧名);**buy_fill_rule / buy_feasibility_status(#451 新增名)未出现**——新代码 12-27 23:20 才上 main,首次新代码导出=今晚 22:55
- #458 本身不改导出字段(merge diff 无 export_sim_trade.py);发布闸门(fill feasibility + trigger consistency,staging 丢弃模式)今晚首次带 #458 代码跑

## 6. 前端/数据层抽查

- 前端(已上线):admin/ops.js :1041 新文案'2026-12-28 起同一 ETF 未平仓累计买入不超过 2 万元,超过后新信号跳过'
- 三站一致性:ss.fx8.store / sss.sugas.site / s.sugas.site admin/ops.js 与本地 git HEAD 版 md5 完全一致 53701de50b0e9becf51e52cebd5f83c6(均 123510B)
- exec 链:今早 09:15 place / 09:45 confirm 均 Finished 正常;auto_exec.json 无 etf_open_cap 键=用默认 20000(设计如此)
- 数据层:今晚 22:55 导出前无新 simtrade.json 可验,列入待验证清单

## 待今晚验证清单(22:30~23:05)

1. 22:30 nextday_plan 生成 20261229 计划:若含 159059 或其他持仓已顶 2 万标的的买入 → 明早 09:50 buy_fill 首次真实触发阻断,验证 trigger(status=skipped, reason=duplicate_position)+ event buy_skipped_duplicate_position(payload 含 held_amount=20000 / cap=20000 / incoming)且日志 duplicate_skipped>=1
2. 22:55 simtrade_export_publish(首次 #458 代码导出):simtrade.json trades[] 出现 buy_fill_rule/buy_feasibility_status 字段;发布闸门不 FAIL;R2 上传成功
3. 22:45 signal 阶段生成今日信号(159059 若再出信号,12-29 09:50 即触发)
4. 23:05 sim-reconcile 正常

## 异常与偏差登记

- 无本次改动相关异常
- 环境无关告警(如实):17:04 SEVERE r2_upload_async 锁跳过;13 条 backfill_catchup_skipped(既有回填链)
- 任务书描述偏差(不影响结论):simtrade.json 上一版生成时点实为 12-25 22:55(周末 timer 未跑),非'昨晚'

## 边界维度覆盖说明(§5.3.1 简记)

- 输入域:空信号日路径(exit 0 空跑)实测 ✓;159059 顶满 cap 边界状态在位待触发 ✓
- 状态组合:周末非交易日空跑 + 交易日空计划两种形态均观测 ✓
- 时序:存量 2 笔持仓(12-23/12-25)supersedes 链清晰无重复 ✓
- 上下游:看门狗/导出闸门/前端文案全链在位 ✓
- 回退路径:--etf-open-cap / auto_exec etf_open_cap 覆盖机制代码在位(本次无触发点未实测覆盖值,标注)
- 并发:今日单进程,无并发窗口
