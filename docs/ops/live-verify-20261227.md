# 上线验证 2026-12-27(main `057ced343`:仿真禁同标的重叠守卫 + HC22 手机首屏去重)

- 验证时点:2026-12-27 14:35–14:46 CST(周日,休市)
- 性质:**只读实测**。本机 git/curl + Playwright 线上站 + 云上只读 SSH/SQL;未改线上、未写生产数据。
- 线上地址:`https://ss.fx8.store`(主站,CF);备站 `sss.sugas.site` / `s.sugas.site` 抽查版本串一致。
- Playwright:Chromium headless,无痕 context(`serviceWorkers: 'block'`),390×844(isMobile+hasTouch)与 1280×900。

## 0. 结论摘要

| # | 检查项 | 结论 | 关键证据 |
|---|---|---|---|
| 1 | 链上(本机 origin/main + 云上 HEAD) | **PASS** | 两处同为 `057ced343a898e26b84d76bfd55f0d084806ae18`;云上 branch=main |
| 2 | 前端展示层上线(字符串/版本串/SW) | **PASS** | 三站 build_id=`20261227-a696`;`lab-mobile-extra`、`这板块有什么用`、`#content` 规则均在线上 min/源文件;SW `v6-20261227-a696` |
| 3 | HC22 真浏览(线上,390/1280) | **PASS** | 24/24 断言通过(脚本可复跑) |
| 4 | 仿真守卫云上生效(代码+静态闸门) | **PASS** | 云上代码 4 处锚点齐全;一致性闸门 exit 0;D1/D2/D3 全 0 |
| 5 | 数据层观察点 | **部分待观察** | `simtrade.json` 尚无 `buy_fill_rule/feasibility_status`(生成于 12-25 22:55,下一次 export=12-28 22:55);159059 两笔为不同 signal,历史保留口径 **PASS** |
| 6 | 守卫真实触发 | **待观察(第二数据点)** | 下一次 buy_fill=12-28 09:50、settle=22:50 |

## 1. 链上(§8 三查①)

```bash
git -C /Users/linhuichen/code/trade fetch origin
git log origin/main -1 --format=%H
# -> 057ced343a898e26b84d76bfd55f0d084806ae18

ssh -i ~/tdsignal.pem ubuntu@122.51.111.173 \
  'cd /home/ubuntu/code/trade-data-signal && echo BRANCH=$(git branch --show-current) && echo HEAD=$(git rev-parse HEAD) && echo ORIGIN=$(git rev-parse origin/main) && git status --porcelain | head -5'
# -> BRANCH=main
# -> HEAD=057ced343a898e26b84d76bfd55f0d084806ae18
# -> ORIGIN=057ced343a898e26b84d76bfd55f0d084806ae18
# -> git status --porcelain 无输出(工作区干净)
```

**PASS**:本机 origin/main、云上 HEAD、云上 origin/main 三者同 hash;云上在 main 分支且工作区干净。

## 2. 前端展示层上线(§8 三查③ + §22 版本串一致)

### 2.1 首页与构建号

```bash
UA='Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36'
curl -s -A "$UA" https://ss.fx8.store/
# -> HTTP=200 SIZE=45690
# -> <meta name="build-id" content="20261227-a696">
# -> 6 处 ?v=20261227-a696(app.min.js / echarts.min.js / lab.min.js / lab.min.css / style.min.css)

curl -s -A "$UA" https://ss.fx8.store/__build.json
# -> {"build_id":"20261227-a696","built_at":"2026-12-27T14:05:24.690885+08:00"}

curl -s -A "$UA" https://ss.fx8.store/sw.js
# -> CACHE_VERSION = 'v6-20261227-a696'
```

- index 引用版本串 == `__build.json` build_id == `20261227-a696`;**SW CACHE_VERSION 已换新**(`v6-20261227-a696`,按项目约定归一化 v6- 前缀)。**PASS**
- 三站抽查:`ss.fx8.store` / `sss.sugas.site` / `s.sugas.site` 的 `__build.json` build_id 均 `20261227-a696`,`lab.min.js?v=` / `lab.min.css?v=` 均 `20261227-a696`。**PASS**

### 2.2 新功能字符串(线上实下文件)

下载均带浏览器 UA,`?v=20261227-a696`:

| 文件 | 字节 | 关键字符串命中 |
|---|---:|---|
| lab.js | 1,035,001 | `lab-mobile-extra` ×2 |
| lab.min.js | 577,915 | `lab-mobile-extra` ×1 |
| lab.css | 166,606 | `lab-mobile-extra` ×3 |
| lab.min.css | 119,811 | `lab-mobile-extra` ×1(桌面 `display:none` + `@media(max-width:760px)` 内 `display:inline`) |
| common.js | 160,720 | `这板块有什么用` ×1 |
| common.min.js | 76,915 | `这板块有什么用` ×1 + `purpose-note-collapse` ×1 |
| sw.js | 66,372 | `CACHE_VERSION = 'v6-20261227-a696'` |

隐藏规则(min 版原文,证明已上线):

```css
body:has(.lab-top-disclaimer) .risk-banner{display:none}
body:has(.lab-top-disclaimer) #content .lab-warning-essay .lab-backtest-disclaimer{display:none}
```

源码版对应 `static-site/lab.css:2815-2817`(S1:essay 隐藏规则 scope 到 `#content`,弹窗详情在 `#content` 外仍保留免责段)。**PASS**

## 3. HC22 线上真实浏览(Playwright,无痕)

脚本(已落仓,可复跑):`scripts/playwright-accept/accept_live_hc22_20261227.mjs`

```bash
cd scripts/playwright-accept && node accept_live_hc22_20261227.mjs
# -> LIVE HC22: 24 passed / 0 failed / total 24
```

### 3.1 390×844

| 断言 | 结果 |
|---|---|
| sigkelly:全局 `risk-banner` 隐藏 | PASS(`display:none,height:0`) |
| sigkelly:lab 声明存在且默认收起 | PASS(`details`,open=false,H=58) |
| sigkelly:展开后含「数据可能存在延迟」 | PASS |
| sigkelly:展开后含「理想化模拟」 | PASS(全句:回测基于历史数据理想化模拟,未考虑实盘滑点、流动性冲击与极端行情) |
| sigkelly:操作计划可见且含「查看全部计划」「今天该干嘛」 | PASS(H=97) |
| sigkelly:通知入口可见 | PASS(H=21) |
| sigkelly:无横向溢出 / 无脚本错误 | PASS(0 / []) |
| list:全局 `risk-banner` 隐藏 | PASS |
| list:purpose 折叠为 details 一行(收起) | PASS(H=58;展开后含「怎么解读」) |
| list:分区 tab 进入可见首屏 | PASS(top=536.1 < 可用高度 783) |
| list:通知入口可见 | PASS(H=21) |
| list:无横向溢出 / 无脚本错误 | PASS(0 / []) |

### 3.2 1280×900

| 断言 | 结果 |
|---|---|
| sigkelly:`risk-banner` 可见 | PASS(`display:block,height=64.5`) |
| sigkelly:`.lab-mobile-extra` 桌面 `display:none` | PASS(display:none,height=0,可见文本为空) |
| sigkelly:无横向溢出 / 无脚本错误 | PASS(0 / []) |
| list:`risk-banner` 可见 | PASS(`display:block,height=64.5`) |
| list:purpose 未被折叠(div + 全文可见) | PASS(`div`,H=132.5,文本长度 148,含「怎么解读」) |
| list:无横向溢出 / 无脚本错误 | PASS(0 / []) |

- 合计 **24 条断言全 PASS**,覆盖任务要求的 ①banner 隐藏 ②声明可展开+承接句 ③purpose 折叠与分区 tab 进首屏 ④操作计划/通知可见 ⑤桌面零回归(mobile-extra 不可见/purpose 不折叠)。
- 截图(临时证据,未随仓提交):`/tmp/lv-390-sigkelly.png`、`/tmp/lv-390-sigkelly-expanded.png`、`/tmp/lv-390-list.png`、`/tmp/lv-390-list-expanded.png`、`/tmp/lv-1280-sigkelly.png`、`/tmp/lv-1280-list.png`;机器可读结果 `/tmp/lv-hc22-result.json`。
- 诚实标注:首轮跑出 23/24,唯一 FAIL 是**自验断言取错字段**(probe 返回 `height`,断言读了 `h`),同条 detail 已显示 `display:block,height:64.5`(banner 实际可见);修正断言后 24/24。属尺子问题,非产品缺陷。
- 只验事实层(结构/几何/文本),观感仍需用户确认(role-tester §1 ③)。

## 4. 仿真守卫云上生效(静态 + 闸门)

云上仓库 HEAD = `057ced343`(见 §1),以下均为云上实文:

```bash
cd /home/ubuntu/code/trade-data-signal
grep -n "buy_skipped_duplicate_position" scripts/sim_trade_trigger.py
# -> 1235(买入口径 buy_fill 阶段 record_event)、1947(settle_backfill 阶段 record_event)
grep -n "FAILURE_EVENT_TYPES" scripts/check_sim_trade_result.py
# -> 196: FAILURE_EVENT_TYPES = ("fill_failed", "limit_pending", "buy_skipped_duplicate_position")
grep -n "buy_fill_id IS NOT NULL" scripts/check_sell_due_reminder.py
# -> 69(只提醒真的买到的持仓;63-68 注释说明 skipped 信号不是可卖持仓)
grep -n "v_sim_signal_executor" scripts/check_sim_trade_trigger_consistency.py
# -> 164、173(D1 按 active executor 过滤,防合法双执行器误判)
```

一致性闸门(为严格保证只读,先把 DB 复制到 /tmp 再跑,源库 md5 前后比对):

```bash
DB_MD5_BEFORE=$(md5sum /home/ubuntu/code/trade-data/data/sim_trade.db)
cp /home/ubuntu/code/trade-data/data/sim_trade.db /tmp/lv_sim_trade.db
DB_MD5_AFTER=$(md5sum /home/ubuntu/code/trade-data/data/sim_trade.db)
python3 scripts/check_sim_trade_trigger_consistency.py \
  --db /tmp/lv_sim_trade.db --log-dir /home/ubuntu/code/trade-data/data/logs
# -> {"db":"lv_sim_trade.db","log_dir":"logs","pass":true,"failures":[]}
# -> SCRIPT_EXIT=0
# -> DB_MD5_BEFORE=DB_MD5_AFTER=82e0edb82d69d2ce76509f31b35326c6
```

只读 SQL 复算(RO URI `file:...?mode=ro`):

| 检查 | 结果 |
|---|---:|
| D1 同日同 ETF 多笔有效买入 | 0 |
| D2 同 exec_date 同 ETF 多条有效 signal | 0 |
| D3 同一 order 多笔有效买入 | 0 |
| sim_trade_trigger 行数 | 36 |

**PASS**:守卫代码在云上(买入+结算回填两阶段都记 skip 事件)、失败归类含该事件、催卖只算真有买入、一致性闸门与 D1-D3 全绿。

## 5. 数据层观察点

### 5.1 线上 `simtrade.json`(观察中)

```bash
curl -s -A "$UA" https://ss.fx8.store/data/simtrade.json
# -> HTTP=200 SIZE=69471
# -> generated_at = 2026-12-25T22:55:00+08:00
# -> positions = 2 / summary.calc.n_open = 2
# -> 任一 position 含 buy_fill_rule?  False
# -> 任一 position 含 feasibility_status?  False
```

判定:**尚未出现新字段 = 符合预期**。该 JSON 生成于本次合并前的 12-25 22:55;导出侧已就绪(`scripts/export_sim_trade.py:152-190` 在 2026-12-27 #451 加了对 `fill_rule/feasibility_status` 的回查与输出)。下一次 export 定时器 = 12-28 22:55,故标注为**待观察**,不判 FAIL。

### 5.2 云上账本 159059 两笔(历史保留口径)

只读 URI 查询 `sim_trade.db`(云上权威库,md5 `82e0edb8…`,size 258048):

| signal_id | signal_date | exec_date | sell_due_date | buy_fill_id |
|---|---|---|---|---|
| `71d1f2ca4916e35f34afd76ca7ff2119` | 20261222 | 20261223 | 20270106 | `1c020000426cd8acb41794ce0f6f8dfd` |
| `cef96e87d8e24e16a9218dd33f79570a` | 20261224 | 20261225 | 20270108 | `3d1fa6d9428a2c501677c57234291a17` |

- 两笔 `signal_id / signal_date / exec_date / sell_due_date / buy_fill_id` 全部不同;`k_cap=1,k_rank=1`,source=log,无 supersede/backfill 标记。
- `v_sim_trade_position` 中 `etf_code='159059' AND closed=0` 计数 = **2**;与线上 JSON positions=2、n_open=2 一致。
- **PASS**:两条独立信号日各一笔,不是同一信号重复写账;历史持仓保留口径正确。

## 6. 待观察项(第二数据点,2026-12-28 周一)

`systemctl list-timers --all`(云上)实测下次运行时点:

| 时点 | unit | 观察什么 |
|---|---|---|
| 12-28 09:50 | trade-sim-trade-buy-fill | 若出现「新 signal 指向已持有同 ETF」→ 应记录 `buy_skipped_duplicate_position`(payload.stage=buy_fill)、不建 order;`stats.duplicate_skipped` 递增 |
| 12-28 22:50 | trade-sim-trade-settle | 结算回填阶段同样守卫生效(stage=settle_backfill) |
| 12-28 22:55 | trade-simtrade-export | 线上 `simtrade.json` 的 positions 应开始带 `buy_fill_rule` / `feasibility_status` |

- **条件性诚实标注**:skip 事件只在「同 ETF 已有未平仓持仓且又出现新买入信号」时产生;若周一没有该形态,当天不出现 skip 事件**不代表守卫失效**(代码路径+闸门已验,见 §4)。判定「真实生效」需以事件出现或确定性代码路径复核为准(E31:不能拿"日志没出现"当失效证据)。
- 守卫**不回补**已存在的两笔 159059 持仓,持仓仍为 2 笔,属预期。

## 7. 本轮未覆盖

1. skip 事件的实际产生(等 12-28 定时任务自然跑,第二数据点,§5.5)。
2. `simtrade.json` 新字段实际出现(等 12-28 22:55 export)。
3. 视觉观感/真机(iOS Safari 等)未验;Playwright 只验事实层;`:has` 不支持的旧浏览器按代码注释回退为「横幅仍显示」,未实测。
