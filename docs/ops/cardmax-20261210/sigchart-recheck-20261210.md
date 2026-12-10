# 复审报告:feat/sigchart-echarts-load-20261210(ff8da3db8, base=origin/main@191f613dc)

结论:**PASS,放行**。四点复审全部实测通过,尺子判别力关成立。另滤 3 个低分项(<80,见文末)。

实测环境:chromium 无痕 + serviceWorkers block + route 拦截 app.min.js→本分支源(/tmp/sigchart-recheck-20261210/branch-app.js = git show ff8da3db8:static-site/app.js,35153 行);本地 http.server 8953 serve 本仓 static-site(收工已 kill,SERVER-STOPPED)。

## 复审点1 修复实测 + 四象限 — PASS

**判别力关(尺子先验,§10.0)**:base@191f613dc 源同环境点同一格(cyb)精确复现原 bug「加载失败:echarts is not defined」canvas=0(/tmp/sigchart-recheck-20261210/t0-base-repro.cjs,输出 BASE-BUG-REPRODUCED)——证明测试环境真能测出 bug,分支版 PASS 非假绿。

| 象限 | 实测 | 结果 |
|---|---|---|
| 指数型+lite | A1(t1-main.cjs) | canvas=1 无错误态,恰好 1 次 echarts 请求(A0 首屏 0 次→点格后 1 次) |
| 值型+lite | C1/C3 | SVG=1 canvas=0 无错,**echReqs 零新增**(不白等下载) |
| 值型+非lite | D3(t3-nolite.cjs) | canvas=1 无错(echarts 回退路径) |
| 指数型+非lite | D1 | canvas=1 无错 |

代码逐象限核真:`_isValueType = g./s. 前缀`(L11748)与函数内图表分支判定(L11767/11781 startsWith 同前缀)**同源一致**;`_needsEch = !_isValueType || !siteCfg("charts.lightweight", true)` 与 valueChartWithSignals 内 lite 判定(L10117)**同参同源**;indexChart→mkCard L336-342 建卡即 echarts.init(非 lite-aware)——判定式覆盖四象限无一漏。

**echarts 拉取失败**:B1 abort → 弹窗开、非白屏、errText=「加载失败:echarts load failed」、重试按钮在位、canvas=0;B4 全程零 pageerror(无未捕获 rejection——`.catch(()=>{})` 防未处理 rejection 但不吞错,B1 错误文案仍出现证明 await 处真抛)。
**重试恢复(B3,失败重置 promise 关键证据)**:abort→点重试(此时恢复 fulfill)→canvas=1 无错,echReqs=2(首开+重试各一次)——`loadEcharts` L118 `onerror: _echartsScriptPromise = null` 重置逻辑实测有效,**不永久卡死**。

## 复审点2 举一反三清单高风险 4 类核真 — PASS

grep+读代码逐一核真(非采信报告):
1. **汪汪队弹窗**:openNtDetailOverlay 仅 2 调用点(L21160 热力行/L21201 卡片墙),均在汪汪队矩阵页渲染产物内;矩阵页必经 renderSentiment L22215 无条件 `await loadEcharts()` → renderNationalTeamDetail 内 5 处 mkCard(L21391/21418/21451/21490/21513)前提成立。✓
2. **_lw 家族兜底**:_lwSetup L20455-20476 三分支实读:lite→SVG / 非lite+已加载→echartsFn / 非lite+未加载→`loadEcharts().then(render)`(L20468-20473,P2-1 既有单点守卫,切 ⚡ 开关也能补拉)。✓
3. **KPI 弹窗**:openKpiDetailModal 内唯一图表创建 L12348 `_lwSetup(..., container => echarts.init(...))`,lite=SVG 零 echarts,非 lite 走 _lwSetup 兜底。✓
4. **tab 入口三组**:renderMarket L18926 / renderSentiment L22218 / renderFund L28390 均**无条件** `await loadEcharts()`(非 lite-gated),覆盖各自子 render。✓

## 复审点3 改动面 + loadEcharts 逻辑 — PASS

- `git diff 191f613dc..ff8da3db8 --stat` = 仅 `static-site/app.js` +18/-0,diff 全文逐行审:新增 4 行判定(L11748-11751 区域)+ 3 行 await(L11846-11848 区域)+ 11 行注释,无夹带;未碰 min/版本串/index.html/sw.js(机制 C 由 main-merge.sh 统一 bump,合规)。
- loadEcharts(L109-122)逻辑核:幂等(有 promise 直接返回 L110)+ 已加载立即 resolve(L112)+ 失败重置 null(L118)。B3 实测闭环。
- 新增行位置:`document.body.appendChild(modal)`(L11753,上一单置顶时序)与 await 均在其后,不改 DOM 时序;`_isValueType` 在 L11736 `indexIdToName` 之后(该行 pre-existing 就在 try 外,undefined 场景行为不变)。

## 复审点4 回归 — PASS(11+5+4 全 PASS,0 FAIL)

- 弹窗开关:A2 Esc 关→二开另一格,echReqs 保持 1(幂等),canvas=1。
- 周期切换:A3 切 6m/1y,canvas 保持 1、无错误态。
- **sigMaxModal 时序链(上一单 3933d2626 修的)**:R1 开最大化弹窗→弹窗内点常规格→#signalChartModal elementFromPoint 顶层=topId:signalChartModal(不被 sigMaxModal 盖)、canvas=1、无错——appendChild 置顶逻辑未被本单 await 改坏。
- A0/D0/C3:P2-1「轻量首屏零 echarts 下载」语义保持(首屏 echReqs=0)。
- A4/B4/D4 全程零 pageerror。

## 尺子验证行(§10.0)

- 探针=3 个 Playwright 脚本(t1/t2/t3)+ base 复现脚本(t0);判别力证据=t0 用 base 源同环境同格复现「echarts is not defined」(若环境假绿则 t0 不会红);样本=生产 static-site 真实数据(overview/global-extras-all/sentiment-all 本地真文件 + cyb/sw_801040 等真实 indexId),无人工构造样本;无业务脚本被 source/exec(纯只读浏览 + route 拦截),无外发。

## 低分项(<80,已滤)

1. (25)实施报告举一反三表 #4「入口 renderMarket L18922」为函数名引用瑕疵:汪汪队 renderNationalTeam 实际经 renderSentiment L22217(L22215 await);renderMarket 分支只有 a-stock/industry/hk/global。结论不受影响(两入口均无条件 await)。属报告笔误非代码缺陷。
2. (25)理论边界:indexId=undefined 时新增 startsWith 行在 try 外会变未捕获错误——但 L11736 indexIdToName(undefined) 改动前就先炸(同在 try 外,pre-existing 行为不变),且 _onSigCardClick 两个绑定容器(sigCard L18341/sigMaxModal L8025)内所有格子均有 data-idx,sig-sh-ice 无 data-idx 格在日历卡(自有委托 L18297 先拦截),无交集。无新风险。
3. (25)loadEcharts 失败重试会在 head 残留死 script 标签——pre-existing(本次未动 loadEcharts),无功能影响。

## 冒烟 P0 口径

本单纯前端 JS 加载时序修复,零数据产物/算法改动,smoke-checklist 数据层与改动无交集(不涉);影响面=走势图弹窗链路,已由 A/B/C/D/R 组全覆盖。§21 公示不触发(无算法/数值改动,diff 确认)。

DONE
