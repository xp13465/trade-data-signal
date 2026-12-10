# 独立审查报告:feat/techref-maximize-20261210(首页「近期技术分析参考点」最大化按钮+全屏弹窗)

- 审查对象:commit 59815108c(base=origin/main@1d09a9226)
- 审查人:reviewer agent(独立 fresh context,未采信实施方自述)
- 日期:2026-12-10
- **结论:FAIL(2 个阻断项,不建议合入 main;修复后复审 C01b/A08 两点即可,其余全过)**

## 0. 尺子验证(§10.0,测量手段自身先验)
- 静态环境:git archive 59815108c static-site 抽出(/tmp/techref-smoke/)+ 主仓 data 目录真实数据(193 文件 2.0G)→ 内容即分支真实代码+真实数据层
- min 替换:本机无 terser 不跑 build_min,Playwright route 拦截 app.min.js*→ 源文件(浏览器 UA + DecompressionStream 场景下 `**/app.min.js*` glob 实测匹配);base 对照同法(git show 1d09a9226 导出)
- 顶层弹窗判据:document.elementFromPoint(点击坐标)——非"visible class 存在"这种弱判据(两个弹窗都 visible 时它能分辨谁真在顶层)
- 抽样与覆盖:冒烟 32 断言(28 PASS/3 FAIL/1 E02 对照),覆盖桌面主链路 A01-A16、时序 A/B、既有弹窗 E01/E02、移动端 M01-M06;3 个 browser context 全部收集 pageerror(零 JS 运行时错误)

## 1. 阻断项(2 条)

### 阻断项①:C01b 时序 bug——走势图被最大化弹窗盖住,点击无可见反应
- **复现路径(Playwright 无痕实测)**:先点任一格子(走势图 #signalChartModal 建立并 append 到 body)→ 关闭 → 点最大化按钮(#sigMaxModal 建立并 append,排在其后)→ 在弹窗内点任一格子 → openSignalChartModal 打开但 **elementFromPoint 顶层=sigMaxModal**——走势图 visible=true 却被盖住,用户点击"无反应"。
- **trace**:
  - static-site/style.css `.rule-modal { position:fixed; inset:0; z-index:110 }`(L2064-2071)——所有弹窗同 z-index,叠加顺序纯靠 DOM 顺序(后 append 者在上)
  - `_signalChartModalEl()`(新版 app.js L11661)懒创建 append body 后**永久留存**(close 只加 hidden 不 remove);`_openSigMaxModal()`(L8005 起)每次点按钮时**新建** sigMaxModal append 到 body 尾部
  - 时序:走势图先建 → 最大化后建(盖走势图)→ 弹窗内点格子 → 走势图只是移除 hidden,**DOM 位置不变仍被盖住**
- **触发面广**:任何"先点过走势图再看最大化"的用户(首页默认引导顺序大概率如此)。
- **实测反证(时序 B)**:先开最大化再点格子(走势图后 append)→ 走势图在上层,正常显示——同一份代码仅 DOM 顺序差异,证明是叠加顺序缺陷而非内容渲染缺陷。
- 修复方向(供 implementer 参考,非指定):开走势图时把 #signalChartModal appendChild 到 body 尾(重排到顶层),或弹窗打开前对已存在走势图做处理;与站点既有嵌套范式对齐。

### 阻断项②:A08 CSS 选择器永不匹配——弹窗内网格限高未解除,「最大化看全」打折
- **trace**:`git show 59815108c:static-site/style.css` 新增段 `.sig-max-modal .signal-grid { max-height:none }`——但 modal 元素 class 为 `rule-modal hidden`(JS 里 `modal.className = "rule-modal hidden"`,`modal.id = "sigMaxModal"`),**没有 `sig-max-modal` 这个 class**,选择器永零匹配。
- **实测**:弹窗打开后 `#sigMaxModal .signal-grid` computed max-height=300px、clientHeight=300、scrollHeight=1708——网格仍被压在 300px 内部滚动,弹窗下方大片空白;滚轮可滚(内部滚动),但"最大化"核心价值(一屏看全 42 行)未达成。
- **与实施报告不符**:实施方报告声称"解除 300px 限高",实测不成立(自验未实测该断言)。
- 修复方向:`#sigMaxModal .signal-grid { max-height:none }`(ID 选择器,或给 body 元素补 sig-max-modal class)。

## 2. E02(既有弹窗「模拟回测」打开超时)归属:环境问题,剔除
- new 版点 `.sig-card [data-k="sim"]` 15s 内 `.trade-sim-overlay` 未出现,页面 ERR_EMPTY_RESPONSE 指向 ss.fx8.store R2(trade_sim stats)与 eastmoney 外部行情源。
- **base 对照实锤**:base 1d09a9226 同环境同操作,15s 等待 overlay 同样不出现(REQFAIL 同为外部源);curl 直测 R2 stats 端点 http=200 但 2.7s(慢)。
- 结论:模拟回测链路代码不在本分支 diff 内 + base 同现 → **pre-existing/环境(网络慢+外部源不可达),非本改动引入,不计入 finding**。建议主控另派 tester 在正常网络窗口复核 sim 链路(不在本单范围)。
- 既有弹窗回归要求由 E01(❓帮助弹窗 open/close/JS 零错)覆盖,PASS。

## 3. 回归四查(逐项)
1. **卡片原有功能(改动提取共享函数后行为保持)**:PASS
   - 标题:`_sigCardTitle()`(L~7905)与原 renderOverview 内联拼接逐字一致(对照 base 导出源码逐行核对)
   - 盘中提示条:`_sigIntradayHintHtml(snap, items)` 条件 `snap && snap.is_closed===false && Array.isArray(items) && items.length` 与原逻辑一致;卡片插入点 beforeend 保持
   - 点格子弹走势图:`_onSigCardClick(e)` 与原内联 handler 逐字一致(含筛选 toggle 分支);卡片与弹窗内容各绑一份,`_bindSigSwitchRow` 防重绑标记挂容器元素(`sigCard._sigSwitchBound`),弹窗新元素正常绑定
   - 窗口筛选/K 档/「仅显示可用」开关:操作统一走 `_rerenderSigCardContent` → 末尾 `_refreshSigMaxModal()` 同步弹窗,实测两处同值(窗口筛选切换后弹窗内 selected 一致)
   - 冰点卡(freeze kind 渲染分支)不走新弹窗逻辑,`_renderSignalGrid` 调用方全集核对(卡片初始/卡片增量/冰点卡/新弹窗)无泄漏
2. **同组件还被谁用**:`.sig-card h3 { padding-right:42px }` 中 `.sig-card` 下 h3 全仓唯一用户(按钮让位);sig-max 相关符号 lab.js/other js/scripts/tests grep=0(无形状守卫、无副本漏改);`rule-modal` 范式复用是新增 id 实例,不影响既有弹窗(实测❓帮助弹窗正常)
3. **版本串/防撕裂(机制 C)**:分支 diff 不含 app.min.js/sw.js/index.html 版本串——worktree agent 不自行 bump,由 main-merge.sh 统一 build_min+bump,PASS(注意:合入时 main-merge 必跑,不可跳过)
4. **CSS 特异性/覆盖**:桌面 `.sig-max-modal-body`(0-1-0)定义在 `.rule-modal-body` 基础规则之后,实测 1229×736 生效;移动端 `#sigMaxModal .sig-max-modal-body`(1-1-0)+!important 压制 L4133 `94vw!important`,实测 375×720 全屏占满、触控区 44×40、字号≥11px——除阻断项②外全过

## 4. 改动面核对
`git diff 1d09a9226..59815108c --stat` = static-site/app.js(192+/63-)+ static-site/style.css(41+)仅两文件,逐段读 diff 无夹带;无 js/ 副本、无 scripts/ 改动、无数据层改动。PASS。

## 5. 冒烟 P0 结果(32 断言:28 PASS / 3 FAIL,FAIL 中 2 阻断+1 环境剔除)
- PASS 明细:按钮存在+aria-label、弹窗打开、桌面 1229×736 居中、行数 42=42(卡片↔弹窗一致)、标题单源一致、body overflow 滚动锁定、窗口筛选两处同步、K 评级 hoverpop 弹层、Esc/遮罩/关闭按钮三路关闭+overflow 恢复、时序 B 走势图在顶层、E01 帮助弹窗开关正常、移动端全占满(ID 压制生效)、触控目标 44×40、字号≥11px、3 个 context 零 JS 运行时错误
- FAIL:C01b(阻断①)、A08(阻断②)、E02(环境,剔除,见 §2)

## 6. 边界对账差集(§10.8:reviewer 先独立推清单,再与实施方对账)
独立推的边界(D1-D7)vs 实施方七轴清单:**差集=D1/D2/D3/D4/D5/D6 六条均是我有、实施方没有**;实施方"遗留与说明"仅提"卡片内点走势图的叠加与站点既有嵌套一致"——实测真路径是**弹窗内**点格子,且该结论本身不成立(见阻断①:与既有嵌套并不一致,既有嵌套是后开者在上,本例是后开者反而被盖)。

| 编号 | 边界 | 我方实测 | 实施方清单 | 级别 |
|---|---|---|---|---|
| D1 | 双弹窗 DOM 叠加(同 z-index 110) | 时序 A 走势图被盖住(阻断①);时序 B 正常 | 无(仅提"卡片内"且结论不成立) | **阻断** |
| D2 | Esc 双弹窗同开时两个同时关 | 实测确认(两 document keydown 均触发) | 无 | 低危(站点既有嵌套弹窗同病,非新增恶化,INFO) |
| D3 | 双弹窗同开时关一个恢复 body overflow,另一个还开着(滚动锁失效) | 静态分析+单弹窗场景实测恢复正常 | 无 | 低危 INFO |
| D4 | s06 槽 id=home-sig-s06-state-slot 双实例(卡片+弹窗),getElementById 挂最后一个 | 实测 2 实例,弹窗内显示、卡片内空 | 无 | 低危 INFO(展示位一致性口径,卡片内该状态位丢失;因卡片与弹窗同时可见,建议修复时关注) |
| D5 | 弹窗内筛选/K 档切换重渲后 scrollTop=0 丢失 | 实测确认 | 无 | 低危 UX |
| D6 | 移动端 `.rule-modal-body{94vw!important}` 需 ID 压制 | 实测已正确压制(375 全占满) | 无(但做对了) | PASS |
| D7 | hoverpop/AI 开关重绑幂等性 | `_bindAiPoscapRatePop` 幂等+防重绑标记,实测正常 | 提及 | PASS |

D4 说明:s06 状态位(_mountHomeS06State 用 getElementById)在双实例下挂弹窗,卡片内该槽为空——若卡片与弹窗同屏可见,两处展示不一致(§22 口径)。属新增展示位,建议随阻断项修复一并处理,单列不阻断(功能可用)。

## 7. 给主控的合入建议
- FAIL:修复阻断①(叠加顺序)+阻断②(CSS 选择器)后,仅复审这两点+对应冒烟项(C01b/A08)即可,其余维度(改动面/回归四查/既有弹窗/移动端)均已过
- 低危 D2/D3/D4/D5 建议登记待办(不阻断)
- E02(模拟回测)建议另派 tester 网络正常窗口复核(不在本单范围)
DONE
