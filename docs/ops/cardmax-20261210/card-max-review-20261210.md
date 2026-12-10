# 卡片最大化泛化(feat/card-maximize-all-20261210)独立审查报告 — 2026-12-11

残留后台任务:无(测试 node 进程已全部退出;本地 8806 静态服务已 kill 并复核端口关闭)。

## 结论:PASS(1 个 P3 finding 报主控不阻断;初始 3 FAIL 已全部定性为测试环境/pre-existing,非本次改动缺陷)

## 一、合并干净性(实测)
- feat 基点=7e7660603(badge 分支已含,**不含 echarts 合入**),origin/main=a4dc0be82(多出 e612a50e2+a4dc0be82)
- `git merge-tree --write-tree origin/main feat/card-maximize-all-20261210` exit=0,无冲突标记,合并树 901767ed 已导出 /tmp/cardmax-review-tree 做全部测试(测试基于合并后状态)

## 二、改动面逐行审
- 仅 app.js+style.css 两文件(511+/257-);`git diff -- app.min.js/style.min.css/index.html/sw.js` = 0 行(未碰 min/版本串,机制 C 归 main-merge)✓
- 旧 #sigMaxModal 单卡版干净迁移为 #cardMaxModal 通用版;_openSigMaxModal/_refreshSigMaxModal 兼容包装保留(app.js:8069-8070),_rerenderSigCardContent 末尾同步调用链在位(app.js:8164)✓
- 无夹带:全部改动块带 2026-12-10 最大化泛化注释,均与需求相关
- **两套 CSS 规则互斥(badge 复审口径)**:通用规则全部 `.chart-card.has-max:not(.sig-card)` / `.chart-card:not(.sig-card) .card-max-btn`,badge 分支全部 `.sig-card` 前缀(style.css:898-924 桌面 185px + 4158-4168 移动端 192px 副本)——选择器层面元素集不相交;实测 16 卡几何避让零冲突(见 §四)
- sig 兜底分支按钮存活:主路径 replaceWith 不动卡级按钮,兜底路径显式保活 badge+hint+maxBtn(app.js:8130-8135)✓

## 三、通用机制正确性(Playwright 无痕实测,独立断言)
- **单例弹窗切内容**:#cardMaxModal 唯一;fgdim→nt→swheatmap→回开 fgdim,内容锚点正确且无前卡残留(无 .fg-dim-rows/.nt-signal-grid 交叉残留);content 恒单 wrap(wrap1=1 wrap2=1,切换不累积)
- **后开者置顶(三个二级弹窗)**:sentcal 弹窗内点日期→sentimentDayDetailModal TOP;nt chip→ntDayModal TOP;pfhome 信号灯→pfHomeModal TOP(elementFromPoint 实测,不被 cardMaxModal 盖)
- **三路关闭**:Esc(fgdim)/遮罩(nt)/关闭按钮(sig)逐卡抽验全过
- **委托不重复弹**:明细弹窗单实例(count=1)
- 16 卡按钮面:count=16,与实施报告盘点清单逐卡标题对照零缺失(missing=[])

## 四、回归 P0(实测)
- **sig 原最大化按钮行为不变**:双类 .card-max-btn.sig-max-btn(复用 badge 分支 .sig-card .sig-max-btn 样式),弹窗标题"⛶ 近期技术分析参考点(近 30 交易日 · 今日高亮)",弹窗内开关行 17 按钮可点零 pageerror
- **弹窗内点格子上走势图(echarts 修复链 3933d2626+ff8da3db8 两级叠加)**:lite 与 liteOff(echarts 按需加载链)双路实测——卡上直点与弹窗内点**对照**,图表均渲染(CANVAS)+ top=TOP 不被盖(喂本地 index 数据后;线上 index URL 被本测试环境 CF 拦截导致初始空图,分辨脚本证伪为环境问题,非产品缺陷)
- **echarts 实例清理**:liteOff 下 fg6 弹窗开→charts 45→46,关→46→45(_disposeContainerCharts 生效,dispose+splice 出全局数组,实测数字)
- nt chip→明细、日历日期→明细、基金信号灯→明细、热力图切换(卡上+**弹窗内** 1d/5d/all 均 active 生效)、overfitCard 原位(无按钮+控件行在+K档 5 按钮)全过
- **375 档**:16 卡按钮触控区≥44px(small=[])、弹窗内容字号 12px(≥11px 整改线)、全屏弹窗 fixed inset0 精确占满(375×812)
- 零 pageerror(1280/375/liteOff 三环境)

## 五、判别力关(尺子先验,§10.0)
- 注入 `window.__DISABLE_MAX`(attachMaxBtn 首行 return)对照跑:按钮计数=0、.has-max 类=0——核心断言按预期变红,尺子有判别力
- 初始 3 个 FAIL(走势图空×2+Esc 后 cardMax 状态)全部用对照实测定性:T5d/TE4=线上 index 数据被拦的环境问题(分辨脚本本地数据双路全过);T5f=Esc 叠加双关(见 O1)——不误报、不漏报
- 样本=真实主仓 data(静态树导出+主仓 data),route 白名单仅拦 app.min.js/style.min.css/线上绝对 URL 数据重定向,未跑业务脚本

## 六、§10.8 边界独立复核对账
| 维度 | 实施方清单 | 我独立推导 | 处置 |
|---|---|---|---|
| 正向 16 卡/尺寸/回归/一致性/单例切换 | 有 | 有 | 实测过 |
| 负向降级分支 | 显式不测+理由(同源函数共享降级) | 接受 | — |
| pfhome 无数据分支无按钮 | 未提 | 发现:数据失败分支不挂按钮(实测) | 合理设计(无数据无弹窗意义),观察项 O2 |
| **_lwRenderers Map 残留** | **未提(差集)** | **发现 F1(实测)** | 报主控,P3 |
| swheatmap 弹窗内切换 | 测过 | 我独立补测过(active5d/activeAll+图表在) | 等价,记录 |
| Esc 叠加双关 | 未提 | 发现(pre-existing) | 观察项 O1 |

**F1(P3,报主控)**:弹窗图表卡开关一次即向 `_lwRenderers`(强引用 Map,app.js:20652)残留一个 detached 容器 entry;实测 fg6 开关×3 → detached=3(Map size 11→14)。关闭时 `_disposeContainerCharts` 清了 echarts 实例(lite 下无 echarts、数组恒定,ch 0→0),但 Map entry 只在皮肤开关 `_reRenderHomeCharts` 时清。旧 sig 单卡弹窗无图表,属本次新引入的内存驻留;量级小(每 entry 一个 detached 图表 DOM+render 闭包),建议 `_closeCardMaxModal` 对 content 内容器做断连 delete(一行循环),可并入下批。
**O1(pre-existing)**:走势图叠 cardMaxModal 之上按一次 Esc → 两层全关(实测 cardMax:false+sigChart:false)。旧 sig 单卡版(#sigMaxModal)与 signalChartModal 的 document 级 Esc 监听同模式双触发,非本次引入;后续可统一弹窗栈管理(关最上层)。
**O2**:pfhome"暂无公募基金数据"分支不挂按钮(网络失败实测路径),数据恢复随下次 renderOverview 重挂。

## 七、overfitCard 不加论断独立核(读代码实文)
**论断成立**,同意"单独立卡处理"建议,供用户拍板。证据:
- app.js:1660-1662:模块级全局 `_overfitAccEl`/`_overfitRiskEl`(图表容器引用)+`_overfitState`(win/roll/grade/sigType/k 状态单例)
- app.js:2828-2829:每次渲染 `_overfitAccEl = card.querySelector("#overfit-acc-chart")` **覆写全局引用**——弹窗内复刻第二份卡时后渲者覆写,原卡图表失联(resize/重渲作用于弹窗容器)
- 固定 ID `#overfit-acc-chart`/`#overfit-risk-chart`:弹窗复刻即 HTML ID 重复,getElementById 只取文档序第一份
- 控件(降亏开关/模式下拉/MA3/K 档按钮组)按 class/attr 定位卡内元素,但状态读写共享 `_overfitState` → 双控件位 UI 不同步(弹窗点 K2,卡片按钮 active class 不重渲)
三重冲突(全局引用覆写+固定 ID+全局状态单例)均实证,单独立卡拆状态层后接入是正确路径。

## 八、§5.2 前端四查 + §21 公示
1. 版本串:feat 未碰 min/版本串(diff=0 行)✓,bump 归 main-merge 机制 C(合入时统一)
2. worktree agent 未自行 bump ✓(无 min 改动可证)
3/4. 哈希==引用校验、备站数据:归 main-merge/deploy 流程(本次纯前端,不涉及)
§21:纯 UI 泛化,无算法/口径/数值改动,公示文案无需同步 ✓

## 九、冒烟 P0(影响面视角;数据校验归 tester 不重复)
- 改动纯前端展示层,数据产物零接触(本仓 grep 确认 scripts/ 无改动)
- 本地:16 卡数据链全渲染(overview/nt/public_fund/heatmap 全加载)
- 线上主站:overview.json 200,date=20261210,signals_today=707,sentiment_calendar=33,industry_heatmap=31,nt 信号在位

## 十、测试覆盖声明
- 实施方自验:1280 档 112/112、375 档 114/114(报告自述)
- 本审查独立:44 项断言(41 PASS+3 FAIL 定性环境/pre-existing)+ 分辨对照 6 项(双路走势图)+ 热力图弹窗 3 项,合计 54 项,结论与实施方一致
- 环境局限(如实):仅 Chromium(与项目自验口径一致);Playwright 无痕 context 访问 ss.fx8.store 被 CF 拦(线上绝对 URL 走本地 route 重定向测试),已用本地同源数据分辨,不影响结论

DONE
