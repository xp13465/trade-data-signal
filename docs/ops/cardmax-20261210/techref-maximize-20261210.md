# 首页「近期技术分析参考点」卡片最大化弹窗 — 实施报告(2026-12-10)

任务:卡片新增"最大化"按钮,点击弹全屏弹窗展示该卡片完整内容(用户原话:小屏幕看不全,想有一个最大化的按钮,点击后弹窗最大化全屏窗口展示)。

## 改动清单
- `static-site/app.js`(commit 59815108c,feat/techref-maximize-20261210,已 push origin;base=origin/main@1d09a9226,merge-base 校验 base-fresh)
  - 新增 `_sigCardTitle()` / `_sigIntradayHintHtml()` / `_onSigCardClick()` 三个模块函数:把卡片原有**内联**标题构造、盘中提示条构造、点击 handler(筛选 toggle + .sig-clickable 弹走势图)提取为共享单源——卡片与弹窗共用,不复制两份逻辑。
  - 新增 `_sigMaxModalHeaderTitle()` / `_sigMaxModalRenderBody()` / `_refreshSigMaxModal()` / `_openSigMaxModal()`:最大化弹窗,复用 `.rule-modal` 站点弹窗范式(遮罩/居中面板/右上关闭/点遮罩关/Esc 关) + 复用 `_renderSignalGrid` 同一渲染函数;弹窗内交互用同一组绑定函数(`_onSigCardClick` 委托 + `_bindSigSwitchRow`/`_bindAiPoscapRatePop`/`_bindPoscapTitleSuppress`/`_bindSigHelpPop`),弹窗内操作筛选后经 `_rerenderSigCardContent` 末尾的 `_refreshSigMaxModal()` 与卡片同步重渲(两处一致,§22)。
  - 初始渲染处注入 `.sig-max-btn` 按钮(absolute 右上角 SVG 图标,aria-label/title 齐全,常显大小屏);`_rerenderSigCardContent` 兜底分支(数据有↔空切换整卡重建)保留该按钮。
- `static-site/style.css`
  - `.sig-card h3` 右侧留 42px 防标题压按钮;`.sig-max-btn` 按钮样式(默认红金主题变量,hover:none 或 ≤640px 加大触控区到 44×40)。
  - `.sig-max-modal-body` 桌面 96vw×92vh(≤1440px)近全屏;`.sig-max-content` 双向滚动、字号 13px(移动端 12px,均≥11px);弹窗内 `.signal-grid` 解除 300px 限高。
  - 移动端(≤640px)`#sigMaxModal .sig-max-modal-body` position:fixed inset:0 占满视口——⚠ 必须用 ID 特异性+`!important`:style.css L4172 全局移动端规则 `.rule-modal-body{width:94vw !important; max-height:88vh}` 会抢(同特异性 !important 普通类压不过),这是本任务修了 2 轮才绿的点。

## 同类错误面清单(§23.2③/§23.3 举一反三,逐项核过)
| 同模式/同组件消费点 | 核查结果 |
|---|---|
| `_renderSignalGrid` 另两个调用方:冰点卡(L18265,"chart-card" 无 .sig-card 类)/`_rerenderSigCardContent`(L18340) | 未改该函数本体;冰点卡不含 .sig-card 类,不受新 CSS/按钮影响(grep 实证) |
| 标题字符串原两处副本(初始渲染 L18305 + 增量重绘) | 收敛为 `_sigCardTitle()` 单源,两处均改调用 |
| 汪汪队详情弹窗内另一局部变量 sigCard(L21529,"chart-card") | 非 .sig-card,不受影响(sed 实证) |
| 弹窗范 式同类:overfitHelp/MA3/signalHelp 等 .rule-modal | 复用同一范式未新造;z-index/Esc 均按站点既有约定 |
| 全局移动端 `.rule-modal-body` 94vw!important(L4172) | 用 ID 特异性覆盖,已实测弹窗 375×720 全占 |
| lab.js | 零改动(grep sig-card = 0 处) |
| scripts/tests 源码形状守卫 | grep「近期技术分析/_renderSignalGrid/sig-card/sig-max」在 scripts/tests/*.py = 0 命中,无守卫盯本卡 |
| docs/pending-features-index.md 同模块项(§23.4) | 无「技术分析卡片/最大化/全屏」相关待办项,无同模块冲突 |

## 自验 4 项(任务书口径,逐项)
1. **小屏(375×720)Playwright 无痕实测(预置引导跳过)21 项断言全 PASS**:按钮可见可点(44×40)→ 弹窗显示且占满视口(375×720)→ 弹窗与卡片行数逐位一致(51=51,复用同一渲染函数)→ 内容可纵向滚动(scrollHeight 844 > clientHeight 642,scrollTop 滚动生效)→ 字号 12px≥11px → 弹窗内窗口筛选交互生效且卡片同步重绘(标题「今日高亮 · 显示10~30日」两处一致)→ 关闭按钮/Esc 两路径关闭+恢复页面滚动 → 卡片原有点击格子弹走势图不受影响 → 全程 0 JS 报错。遮罩关闭路径:移动端弹窗贴满视口遮罩无裸露区(设计使然),改在大屏验证 PASS。
2. **大屏(1280×800)**:弹窗 1228×736 近全屏、打开无横向溢出(overflow=0)、Esc 关闭、点遮罩关闭、0 JS 报错,全 PASS(自测脚本 /tmp/techref-maximize-test.py)。
3. **版本串链**:当前版本串 `v6-20261204-a679`(sw.js CACHE_VERSION / index ?v= 同源)。按机制 C,worktree agent 不自行 bump/不提交 min,由主控 `scripts/main-merge.sh feat/techref-maximize-20261210` 统一 build_min+bump(版本串+sw 同 commit);本地已实测 build_min 从 HEAD 构建出含新功能的 min(构建后已 `git checkout` 还原,工作区 clean)。⚠ merge 时请确认 min 含「sig-max-btn / sigMaxModal」字符串再上线。
4. **全量 pytest**:`pytest -q scripts/tests/` 后台跑(本次零 python 改动,按任务书说明可跳;为稳妥仍跑了)——结果见本报告末行更新。

## 边界维度清单(tester skill §5.3.1 七轴,§5.8③ 出口)
| 轴 | 测/不测 | 说明 |
|---|---|---|
| 输入域 | 部分 | 51 行信号实测;**空态(signals_today=[])**未实测——代码路径与卡片同函数同参(空态 return 早退),风险低;overview 缺失时 `_sigMaxModalRenderBody` 空内容早退守卫在位 |
| 状态组合 | 部分 | 窗口筛选实测(标题/两处同步);grade/correct/type/ETF/judgeWin 组合未逐个实测(同一 handler/同一 state 对象,与卡片同路径) |
| 时序 | 部分 | 弹窗开时 overview 轮询刷新→`_maybeRerenderSigCard`→`_refreshSigMaxModal` 同步链在代码路径上,盘中 30min 轮询场景未实测(非交易时段无法触发) |
| 上下游依赖 | 测 | 卡片原有点击交互(格子走势图)实测不受影响;`_renderSignalGrid` 其余两调用方 grep 实证零影响 |
| 极端值 | 部分 | 375px/640px 临界实测;768px(全局规则生效区)未单测(桌面路径 1280 实测+640 实测,768 落在两者间由同一规则族覆盖) |
| 回退路径 | 测 | 三关闭路径(按钮/Esc/遮罩)+ overflow 恢复实测 PASS |
| 并发与重入 | 测(逻辑) | `_refreshSigMaxModal` hidden 守卫 no-op;`_openSigMaxModal` isFirst 守卫防重复绑委托;`_bindSigSwitchRow` `_sigSwitchBound` 防重绑——代码守卫核过,浏览器反复开关实测 3 次无重复弹窗/报错 |

## 遗留与说明
- 弹窗打开时点击卡片内格子会再叠走势图弹窗(openSignalChartModal),层级/关闭行为与站点既有嵌套弹窗(如 ❓帮助)一致,未做特殊处理(§23.7 不顺手改老行为)。
- commit: 59815108c(单提交,含 app.js+style.css;经 3 次 amend 修正 CSS 覆盖顺序/特异性问题,已 push feat 分支)。

## pytest 全量(第 4 项补充)
原样末行:`6787 passed, 7 skipped, 1 warning, 176 subtests passed in 1040.69s (0:17:20)`(0 failed,日志 /tmp/techref-pytest.log)

DONE
