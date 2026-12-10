# 修复报告:首页信号格走势图弹窗「echarts is not defined」(feat/sigchart-echarts-load-20261210)

- commit:`ff8da3db8`(已 push origin/feat/sigchart-echarts-load-20261210)
- base commit:`191f613dc`(= 开工时 origin/main,base-fresh 校验 PASS;3933d2626 已确认 in main 后才开分支)
- 改动:仅 `static-site/app.js` +18 行(单文件,零删除);版本串改动前 `app.min.js?v=20261210-a680`,本分支不碰 min/版本串(机制 C,main-merge.sh 统一 bump)
- 触发前确认:主仓 main-merge(feat/techref-maximize)已完成(191f613dc),未撞车

## 一、修法与依据(§5.7 三件套)

- 依据:①问题真实=线上主站实测复现(reviewer 报告 /tmp/techref-recheck-20261210.md「附带发现」段:轻量模式点格 errText=加载失败:echarts is not defined,echartsLoaded=false,live 与 main@191f613dc 双证)②根因锚点=`openSignalChartModal(app.js L11729 起)→ indexChart(L9781)→ mkCard(L336-342) 建卡即 echarts.init`,全仓 `grep loadEcharts` 10 处调用均在各 tab render 入口(L2821/12416/18096/18922/20472/22215/28387/34165),无一在弹窗链路③修复机制可达=在弹窗函数单点(根因点)补加载,覆盖全部 5 个入口(overview 网格点击 L18306/_onSigCardClick L7973/sentiment 信号列表 L24975/周期切换 L11676/错误重试 L11947),不在 N 个 caller 打补丁(§6.5 根因修复)。
- 修法(openSignalChartModal 内两处,共 18 行含注释):
  1. 入口(renderLoadingState 后)按需启动下载:`_needsEch = !值型 || !轻量模式` 才调 `loadEcharts()`(幂等);`.catch(()=>{})` 只防「先于 await 抛错时未处理的 rejection」,不吞真错误。
  2. `body.innerHTML=""` 前 `if (_needsEch) await _echReady;`——echarts 就绪前保持 loading 态(白屏防护),失败在此抛出走既有 catch → renderErrorState(错误文案+重试按钮)。
- 实现预期(可观测):轻量模式点常规指数格,弹窗从「错误态 echarts is not defined」→「canvas 渲染」;首开网络面板恰好 1 次 echarts 请求;二次开零新增请求。
- 证据用例:A0-A9/B1-B4/C1-C3/D1-D3(见下),全部事先写定后实测。
- 精度收窄(自纠一轮):初版无条件 await 会让 s./g. 值型格(lite 走轻量 SVG 本不需 echarts,`valueChartWithSignals` L10112 起 lite-aware)白等 1MB 下载,属行为回退;已收窄为「常规指数(indexChart 恒用 echarts)或非轻量模式(回退 mkCard)才需要」,值型+轻量保持 P2-1「零 echarts 下载」语义。

## 二、举一反三清单(§23.3:全部「画 echarts 但不在 tab render 入口链上」的调用面)

方法:`grep -n "echarts\.init"` 全量 27 处命中 + `indexChart(/valueChartWithSignals(/mkCard(/lineChart(` 全部调用点,逐个映射到所属函数(行号→函数名脚本对账),再核触发链是否有 loadEcharts 覆盖。

| # | 调用面 | 触发链 | 结论 |
|---|---|---|---|
| 1 | openSignalChartModal(L11729,信号格走势图弹窗) | 首页/情绪 tab 点格+周期切换+重试,5 入口 | **本单修复点**(单点修覆盖全部入口) |
| 2 | openKpiDetailModal(L12250,KPI 卡弹窗) | overview 点 KPI 卡 | 无需修:走 `_lwSetup`(L12348),lite=SVG 零 echarts;非 lite 时 _lwSetup 内建 loadEcharts 兜底(L20468-20473, P2-1 单点守卫) |
| 3 | 分时图 _renderIntradayChart(L14799)/_renderSnapMinuteSeries(L14673)/_renderIntradayInSparkCells(L14934)/renderIntradaySection(L14948)/_doIntradayRefresh(L15117) | overview spark 格/角标/自动刷新 | 无需修:全部经 `_lwSetup` 渲染(实测代码 L14726/14878 均在 _lwSetup 回调内),兜底同上 |
| 4 | openNtDetailOverlay(L33455,汪汪队单只详情弹窗,renderNationalTeamDetail L21286 用 mkCard 直建图) | 汪汪队矩阵页点击(L21160/21201) | 无需修:入口 renderMarket L18922 `await loadEcharts()` 无条件(非 lite-gated),能进矩阵页则 echarts 必已加载 |
| 5 | _renderOverfitAcc/_renderOverfitRisk(L1797/L1933) | overview 调教卡 | 无需修:走 `_lwSetup`;且 _appendOverfitCard L2821 非 lite 时自行 await |
| 6 | _lwHeatmapSetup/_lwLineCard/_lwCardShell(L20120/20614/20603) | 各处 lite 图 | 无需修:_lwSetup 家族,兜底同上 |
| 7 | _openSimBacktestModal(L4458)/_openSimEtfTrendPinModal(L5228) | 点击模拟回测/ETF 趋势 pin | 无需修:函数全范围 grep `echarts\.|mkCard|_lwSetup` = 0,纯文字/表格弹窗 |
| 8 | initThemeSwitcher L34165(皮肤切换重渲染) | 皮肤弹窗 | 无需修:已自调 `loadEcharts().then(...)` |
| 9 | tab 子 render(renderAStock/renderGlobal/renderFutures/renderPublicFund/renderSentimentHeatmap/renderEtfScore/renderOffshoreFund/renderSentimentMarketTemp/_renderTierTimelinePanel/renderFuturesSection/renderNationalTeam*) | tab render | 无需修:renderMarket(L18922)/renderSentiment(L22215)/renderFund(L28387)入口 await 覆盖 |
| 10 | lineChart(L373) | — | 无需修:全仓零活跃调用(仅注释提及,死代码) |
| 11 | lab.js / common.js / trade_sim.html | lab tab/单页 | 无需修:lab.js/common.js 零 echarts.init;lab tab 经 app.js renderTab L12416 await;trade_sim.html 不引用 echarts |

结论:唯一缺口即 openSignalChartModal,已修;其余 11 类调用面均有机制覆盖,依据如上(文件:行号)。

## 三、Playwright 实测证据(chromium 无痕 + serviceWorkers block + route 拦截 app.min.js→本分支源;环境=/tmp/techref-fix-smoke/static-site + 本地 http.server 8951,收工已 kill)

A/B 组(/tmp/sigchart-ech-test.cjs)14 PASS / 0 FAIL:
- A0 轻量模式首屏零 echarts 请求(P2-1 语义保持)
- A1-A4 点首格(常规指数)→弹窗开、恰好 1 次 echarts 请求、canvas=1、无错误态
- A5/A6 Esc 关→二开另一格,echarts 请求仍=1(幂等不重复拉)、canvas=1
- A7/A8 周期切 6月/1年 → canvas 重渲染
- A9 全程零 JS 运行时错误
- B1-B4(route abort echarts)→弹窗开非白屏、错误文案「加载失败:echarts load failed」、重试按钮在位、零未捕获错误

C 组(/tmp/sigchart-ech-test-c.cjs,直接调 openSignalChartModal 走值型分支)4 PASS / 0 FAIL:
- C1 s.fear_greed / g.gold 值型分支图表渲染(轻量 SVG,rendered=1)
- C2 零 JS 错误
- C3 值型+轻量模式零 echarts 下载(echReqs=0,精度收窄后不白等)

D 组(/tmp/sigchart-ech-test-nolite.cjs,sitecfg:charts.lightweight=false)3 PASS / 0 FAIL:
- D1 非轻量模式值型分支 canvas(echarts)渲染
- D2 非轻量模式触发 echarts 下载(_needsEch 判定正确)
- D3 零 JS 错误

合计 21 PASS / 0 FAIL。附:首版 C1 断言把「canvas≥1」当口径曾红 2 项,实测查明值型 lite 分支本就走 SVG(svgCount=1,chartDivHtml=9KB)非代码缺陷,修正断言口径后全绿(诊断脚本 /tmp/sigchart-ech-dbg.cjs,口径修正过程已留痕)。

## 四、自验对账(派单自验 4 项)

1. 本机静态服务+Playwright 无痕实测:完成(A-D 组 21 PASS)。
2. 弹窗关闭/重复开/周期切换(6m/1y)回归:A5-A8 PASS。
3. 举一反三清单:见上表 11 项逐条结论。
4. scripts/ 无 python 改动(本单仅 static-site/app.js)⇒ 跳全量 pytest;改的是前端源文件 ⇒ 不碰 min/版本串(机制 C,main-merge.sh 统一 build_min+bump)。

## 五、边界维度清单(七轴,§5.8① 实施关出口,供 reviewer §10.8 独立复核对账)

| 维度 | 测/不测 | 说明(来源) |
|---|---|---|
| 输入域(格类型) | 测 | 常规指数(A)/s. 值型(C)/g. 值型(C)三分支(改动点 1 的 _needsEch 判定按 indexId 前缀分) |
| 状态组合(轻量开关×echarts 已否) | 测 | 轻量开+未加载(A2)/轻量开+已加载(A6)/轻量关(D)/值型轻量零依赖(C3) |
| 时序(开关/叠加顺序) | 测(本单相关部分) | Esc 关-重开(A5/A6)/周期切换(A7/A8);3933d2626 的 appendChild 置顶逻辑零改动(逐行 diff 未触及) |
| 上下游依赖(网络/数据) | 测(echarts 腿) | echarts 拉取失败(B 组 abort);数据空态分支/滞后提示分支零改动不测(diff 未触及) |
| 极端值 | 不测 | 改动不含数值逻辑(仅加载时序);echarts 请求 abort 已属网络极端(B 组) |
| 回退路径 | 测 | 错误文案+重试按钮(B2/B3);重试闭包重入 openSignalChartModal 与首开同链路 |
| 并发与重入 | 部分测 | 重开/重试重入覆盖(A6/B3);并发双击未专门测,理由=入口 dispose+幂等 promise 机制与既有数据 fetch 竞争面相同且未改动 |

## 六、收尾

- 分支:feat/sigchart-echarts-load-20261210 @ ff8da3db8 已 push,禁 push main 已守(merge 归主控 main-merge.sh)。
- 本地服务(8951)已 kill 并 pgrep 复核 SERVER-STOPPED;无 `moved to the background (ID:` 事件,无残留后台任务。
- 同模块待办对账(§23.4):pending #12(走势图统一组件化,未派待用户确认)与本修复无冲突,不预留(方案未定型);其余项无 openSignalChartModal 交集。
- §21 公示:纯加载时序 bug 修复,零算法/数值改动,grep purpose-notes.js 无走势图加载相关公示点,不触发。
- §23.2 同类错误面清单=上文举一反三表(11 类),根因层面单点修(openSignalChartModal 内),非逐 caller 补丁。

DONE
