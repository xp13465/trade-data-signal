# HC22 手机端 lab 首屏「说明重复」现状清点与拟改清单

- 日期：2026-12-27
- 分支：`feat/hc22-inventory-20261227`（base = `origin/main` `3f61824f2`）
- 性质：**只读清点 + 拟改草案**；本文件提交时未改任何业务代码、未动数据、未动桌面布局。
- 服务对象：#448 / HC22 拍板。原文与验收口径见 `docs/ops/healthcheck-hc05-hc22-archive-20261226.md:51,71`：
  - 「核专属风险文案后折叠重复说明，保留操作计划、通知入口、紧凑控件。」
  - 「390×844 首屏可见内容入口或清楚导引，必要声明可展开且桌面不变。」
- 数据/环境：
  - 本地源码 `static-site/lab.js` / `lab.css` / `common.js` / `index.html`，本地导出数据 `static-site/data/`（`signal_kelly_backtest.json` 生成时间 2026-11-06 02:09:16；`auto_trade_steps.json` 最近计划日 2026-11-18）。
  - 同一视口对线上 `https://ss.fx8.store/#lab?sub=sigkelly` 与 `https://ss.fx8.store/#lab` 做了复核：关键区块 rect 与本地逐值一致（见 §6），说明本地源码结构与当前线上一致；线上真实数据值可能不同，不影响本清点的「结构/文案/占位」结论。
- 结论口径：所有数字均为 Playwright 390×844（isMobile、touch、serviceWorkers block）实测；折叠态高度由 CSS 决定，展开态文本由源码实文抽取；预估为「模拟注入 CSS 后复测」，已在文中标注为模拟。

## 0. 结论摘要（先看这 6 行）

1. **两套 lab 首屏都有「说明墙」，但内容不完全相同**：
   - `#lab?sub=sigkelly`（信号凯利回测，主功能页）：首屏 5 条说明/声明占 **332px / 783px 可用高度 = 42.4%**；16 卡数据网格 top=**926px**（视口底 844px 以下 82px；可用底 783px 以下 143px），首屏只看到「全信号表」标题的 13px 边。
   - `#lab`（默认策略列表页）：首屏说明/声明占 **605px（首屏内可见约 572px）= 73.1%**；「这板块有什么用」是 **116px 未折叠的普通 div**，`lab-warning-essay` 整块 **277px**（其中重复免责段 118px）；分区 tab 在 **828px**，首屏看不到数据入口。
2. **重复分三组**：
   - A 合规声明：全局 `risk-banner`（104px，全文）与 `lab-top-disclaimer`（58px，折叠）同讲「非持牌/非投资建议/过往表现/投资有风险」；展开后「投资有风险，决策需谨慎。」100% 逐字重复 2 次，另有 89% 近似句 2 处；列表页 `lab-warning-essay` 的免责段是第 3 份。
   - B「这页怎么用」：`lab-newbie-guide` 三步说明与 `purpose-note` 的「16 组/半凯利」段落同讲一件事；展开后「半凯利=凯利比例/2(更保守)」在 3 个区块出现（purpose/legend/newbie 变体）；`purpose-note` 自身 summary 与 body 第一段还是同一段（源码构造所致，见 §3）。
   - C 口径/建议：`全信号操作建议指南` 与「全信号表」里的 `回测口径说明`、`purpose-note` 反复讲「每日资金池等分+top-K / 买入口径 / H 主推」；展开全页后 `每日资金池等分+top-K` 10 次、`230.83%` 10 次、`满仓不买` 17 次、`K=1` 27 次、`先卖年轻仓` 11 次（逐区块计数见 §3）。
3. **推荐改动（P0+P1）**：移动端 lab 内把 A 组合并为「一条可展开声明」；把 B 组在 sigkelly 合成「一个新手引导入口（purpose 全文明细嵌在展开体内）」；默认列表页把 purpose-note 折叠、把 essay 里重复的免责段收掉（独有句并入 lab 声明）。**不动**操作计划、通知入口、紧凑参数控件。
4. **量化预期（模拟注入 CSS 实测）**：
   - sigkelly：说明条 332px → **170px（-162px）**；数据网格 top 926 → **736px**（首屏可见 47px）；「全信号表」组 580–697 完全进入首屏。
   - 默认列表页：说明条 605px → **约 311px**（-294px；banner -104px、essay 重复免责 -118px、purpose 116→44 即 -72px；若 purpose 完全不显示则再 -44px 至 267px，但不建议丢入口）；分区 tab 828 → **约 514px**（模拟隐藏 purpose 为 470px，折叠保留 44px 入口 +44px），首屏可看到分区 tab + 策略卡入口。
   - 若把 essay 整块也折叠成一行（P2 可选）：默认页再省约 111px，但属「折叠非重复说明」，本轮不必做。
5. **核心入口全部保留**：`.h5-notify-btn` 19–40px（21px，未动）；`.lab-sigkelly-bar` 83px、`#lab-kelly-params-toggle` 24px（未动）；`.auto-trade-steps` 97px、`查看全部计划`、`今天该干嘛`（未动）；参数面板展开/滚动/键盘适配（11-11 成果）不碰。
6. **桌面零变化**：所有改动只允许写在 `@media(max-width:760px)` 内，或 JS 用 `matchMedia('(max-width:760px)')` 分支；桌面分支返回与今天完全相同的 DOM/类/文案。验收用 1280×900（含 761×900 边界）对关键区块 rect + outerHTML 做改前/改后逐值 diff（§5.4）。

## 1. 渲染链路与移动端断点（首屏顺序从哪来）

### 1.1 页面骨架
- lab 是 tab 内的 SPA 渲染：`app.js:12678-12682`（`state.tab === "lab"` → `renderSignalLab()`）。
- `renderSignalLab()` 固定先插三段（`lab.js:6029-6035`）：
  1. `_labTopDisclaimerHTML()`：lab 专属合规声明（`lab.js:2452-2461`）。
  2. `_labNewbieGuideHTML(state.labSubMode)`：按子模式生成的新手引导（sigkelly 分支 `lab.js:2595-2613`）。
  3. `_renderLabSubNav()`：二级/三级导航（`lab.js:3816-3901`）。
- 之后按子模式分流：
  - sigkelly：`renderSigKellyLab()`（`lab.js:9605-9700`）→ purpose-note（`9614-9622`）、参数条（`11227+`）、实操步骤槽（`9634-9636`）、建议指南（`12317-12325`）、16 卡网格（`_renderSigKellyQuadrants` `12555+`，host `9712`）。
  - 默认 single：`renderSignalLab()` 列表页（`lab.js:6105-6138`）→ essay 黄块（`6105-6107`）、purpose-note（`common.js:606-614`，`lab.js:6128`）、分区 tab（`6130-6138`）。

### 1.2 断点
- lab.js 的移动端判定全部是 `matchMedia("(max-width:760px)")`：`2453`（顶部声明默认收起）、`11208`/`11236`/`11643`（参数面板、折叠态、Esc）、`12527`（全信号表说明折叠 `_labFold`）、`15155`（实操步骤折叠）。
- lab.css 的相关样式：
  - `@media(max-width:600px)`：吸顶条/参数/卡片/表格紧凑化（`lab.css:2021-2070` 等）。
  - `@media(max-width:760px)`：2026-09-19「数据优先+说明折叠」段，起于 `lab.css:2788`；其中 `2797-2799` 顶部声明、`2802-2814` purpose-note、`2816-2824` 建议指南、`2825-2832` 实操步骤、`2834-2842` 全信号表说明折叠、`2877-2881` 折叠 summary 44px 最小点击区。
  - **lab 页没有 480px 专属布局分支**；390 同时落在 600px（紧凑控件）与 760px（说明折叠）两段。`style.css:2376` 的 480px 段不作用于这些 lab 块。
- 现状不是「完全没做」：2026-09-19 已把 `lab-top-disclaimer` 改成 details、newbie 默认收起并记忆、purpose 摘要 2 行截断、建议指南只留 summary、实操步骤折叠；2026-11-11 只做了参数面板高度/滚动/键盘（`docs/codex-reviews/ops-backlog-20261111/mobile.md:7-11,30`）。**未做的正是 `risk-banner` 与 lab 声明的二合一、列表页 purpose 的折叠、以及 sigkelly 里 newbie/purpose 的同题合并**。`style.css:7606-7607` 注释明说全局 banner「仍可见」，`lab.css:2786-2788` 注释把 HC22 只关联到紧凑按钮——这两处是「说明去重未完成」的代码级证据。

## 2. 390×844 首屏实际可见区块（实测）

测量值：viewport 390×844；底部导航 fixed 783–844（61px），所以「首屏可用高度」= 783px。元素坐标是 `getBoundingClientRect().top/bottom`（文档坐标），高度含该元素自身的 margin 影响按区块外框计。

### 2.1 `#lab?sub=sigkelly`（主功能页，默认最常见的深链）

| top–bottom | 高度 | 区块（选择器） | 首屏可见文本摘要 | 性质 |
|---|---:|---|---|---|
| 0–60 | 60 | `header` | 🧪 策略实验 + 📤/🔔/👤；采集告警 1 项 | 导航（通知入口在此） |
| 68–171 | 104 | `.risk-banner` | 「本站为个人学习/研究工具，非持牌证券投资咨询机构，不荐股。所有数据与信号均为历史统计与技术分析参考，不构成任何投资建议或交易指令。过往表现不代表未来收益，数据可能存在延迟。投资有风险，决策需谨慎。」（全文） | 重复声明 A1 |
| 183–241 | 58 | `.lab-top-disclaimer` | summary「📚 教育研究工具声明」；body 收起（展开后含幸存者偏差/过拟合/实盘收益低于回测/非投资建议或收益承诺等） | 重复声明 A2（lab 专属） |
| 249–299 | 50 | `.lab-newbie-guide` | summary「🧭 新手引导 · 信号凯利回测三步」；body 收起（3 步：选周期/16 卡半凯利/AI 报告） | 说明 B1 |
| 313–366 | 53 | `.lab-subnav` | 信号扫描/信号实验/二次测试实验/自定义分析/术语词典 | 导航 |
| 372–406 | 34 | `.lab-subnav-child` | AI预警/AI评分/信号凯利回测（当前） | 导航 |
| 418–476 | 58 | `.purpose-note` | summary（2 行截断）「💡 这板块有什么用：……4 个维度分 16 组……半凯利=凯利比例/2(更保守)」；body 收起（32,512 字） | 说明 B2 |
| 496–579 | 83 | `.lab-sigkelly-bar` | 近1/3/5/10年/全部；买入口径 次日开盘/当日收盘；`费率:ETF主流 · 仓位K1 · GIH开`；⚙️ 参数 / 📈 演进 | **紧凑控件（必须保留）** |
| 591–688 | 97 | `#lab-autotrade-steps-slot` | 📋 实操步骤 + 📄 查看全部计划 + 「▶ 今天该干嘛 · 实操步骤明细」 | **操作计划（必须保留）** |
| 700–762 | 62 | `.lab-sigkelly-advice` | summary「🎯 全信号操作建议指南（v1.1.7 起默认基座=S06 动态 · G玩法P≤3d可操作）」；body 收起 | 说明 C1 |
| 770–887 | 117 | `.lab-sigkelly-all-group` | 「📌 全信号表（最后结果 · 全量信号融合）」；首屏仅露出 770–783 的 13px | 数据入口 |
| 926–2739 | 1813 | `.lab-sigkelly-grid` | 16 卡网格（视口底以下 82px；可用底以下 143px） | 数据本体 |
| 783–844 | 61 | `.h5-bottomnav` | 市场全景/指数表现/盘面温测/策略实验 | 固定底栏 |
| 19–40 | 21 | `.h5-notify-btn` | 🔔 通知设置 | **通知入口（必须保留）** |

- 首屏说明/声明条合计：104+58+50+58+62 = **332px**；占可用高度 332/783 = **42.4%**。
- 核心区合计：操作计划 97px + 紧凑控件 83px = 180px；导航（header+subnav+child）147px；底栏 61px。
- 首屏真正「数据」只有 all-signal 组标题的 13px；16 卡网格 top=926：比视口底 844 低 82px，比可用底 783 低 143px（926-783）。

### 2.2 `#lab`（默认策略列表页）

| top–bottom | 高度 | 区块 | 首屏可见文本摘要 | 性质 |
|---|---:|---|---|---|
| 0–60 | 60 | `header` | 同上 | 导航（通知入口） |
| 68–171 | 104 | `.risk-banner` | 同上全文 | 重复声明 A1 |
| 183–241 | 58 | `.lab-top-disclaimer` | 「📚 教育研究工具声明」收起 | 重复声明 A2 |
| 249–299 | 50 | `.lab-newbie-guide` | 「🧭 新手引导 · 不熟悉回测？先看这三步」收起 | 说明 B1（默认页版本） |
| 313–366 | 53 | `.lab-subnav` | 信号扫描/信号实验/二次测试/自定义分析/术语词典 | 导航 |
| 372–403 | 31 | `.lab-subnav-child` | 单一信号实验/融合信号实验 | 导航 |
| 415–531 | 116 | `.purpose-note.lab-sm` | **普通 div，全文直接展示**：「💡 这板块有什么用：逐个测试每条买卖信号单独触发的效果——看哪个信号真有用、胜率收益如何……怎么解读：……胜率高+PL 为正=信号有效。」 | 说明 B2（未折叠） |
| 539–816 | 277 | `.lab-warning-essay` | 头部「⚠ 候选/实验中策略非生产信号，仅供参考」+ 实验室介绍 + 抖音联系方式 + `lab-backtest-disclaimer`（683–801，118px） | 说明/声明混合 |
| — | 118 | `.lab-warning-essay .lab-backtest-disclaimer` | 「⚠ 回测非投资建议；过往表现不代表未来收益。以下为历史回测统计，含幸存者偏差与过拟合风险，实盘收益通常低于回测。回测基于历史数据理想化模拟，未考虑实盘滑点、流动性冲击与极端行情。所有收益/胜率/年化均为历史回测结果，非投资建议或收益承诺。」 | 重复声明 A3 |
| 828–900 | 72 | `.lab-zone-tabs` | 分区 tab（首屏以下 45px） | 数据入口 |
| 783–844 | 61 | `.h5-bottomnav` | 同上 | 底栏 |
| 19–40 | 21 | `.h5-notify-btn` | 🔔 | **通知入口（必须保留）** |

- 首屏说明/声明整块合计：104+58+50+116+277 = **605px**；其中 essay 底部 33px 被底栏遮住，首屏内可见约 **572px**；572/783 = **73.1%**。
- 分区 tab top=828，首屏完全看不到；策略卡入口同样在首屏以下。用户必须滚过整面说明才会看到可点的数据入口。

### 2.3 与 2026-09-18 评测的关系
- 9-18 评测 `docs/codex-reviews/site-review-sigkelly-mobile-ux-20260918.md:7-26` 当时测得：banner 104 + lab 声明 214（默认展开）+ newbie 319（默认展开）+ purpose 353（默认展开）+ advice 798；首屏非数据约 636px（75%）。
- 9-19 批次已把上述展开项折叠，所以现在 sigkelly 的 332px 是「折叠后残余」；本任务不是推翻 9-19，而是把 9-19 明确列出但没做的「免责二合一 / newbie+purpose 同题合并」补齐（9-18 实施规格 §0 第 3 条、§1 免责二合一、§3 purpose 收起；`docs/codex-reviews/site-review-sigkelly-mobile-ux-impl-20260918.md`）。

## 3. 重复文案量化（哪几句、几次、在哪）

### 3.1 逐字/近似重复句

数据口径：把各说明容器展开后取 `innerText`（390×844，全部 `details.open=true`），按 `。！？` 断句，规范化标点后比较；短语计数为整页展开后 `document.body.innerText` 的 `split().length-1`。

| # | 文本/事实 | 次数 | 所在区块（实测） | 类型 |
|---|---|---|---:|---|
| 1 | 「投资有风险，决策需谨慎。」 | 2 | `.risk-banner`、`.lab-top-disclaimer` body | 逐字重复（100%） |
| 2 | 「不构成任何投资建议或交易指令」 | 2 | `.risk-banner`、`.lab-top-disclaimer` body | 逐字子句重复 |
| 3 | 「非持牌证券投资咨询机构」 | 2 | `.risk-banner`、`.lab-top-disclaimer` body | 逐字子句重复 |
| 4 | 「所有数据与信号均为历史统计与技术分析参考，不构成任何投资建议或交易指令。」 vs 「所有策略与信号均为历史数据回测统计与技术分析参考，不构成任何投资建议或交易指令。」 | 2 | risk / lab 声明 | 近似 89% |
| 5 | 「回测非投资建议；过往表现不代表未来收益。……幸存者偏差与过拟合风险，实盘收益通常低于回测。……」 | 3 个区块 | `.lab-warning-essay .lab-backtest-disclaimer`、`.lab-top-disclaimer` body、`.risk-banner` | 同题、措辞近似；3 份免责 |
| 6 | 「半凯利=凯利比例/2(更保守)」 | 3 个区块 | `purpose-note` 第一段、`.lab-sigkelly-legend`；newbie 步骤 2 为「半凯利 = 凯利比例/2，更保守」变体 | 逐字子句 + 变体 |
| 7 | 「4 组 16 卡分组（评级3 + ETF归类4 + 信号类型4 + 指数大类5）」 vs 「4 个维度分 16 组(评级 高/中/低 + ETF 跟踪强度……)」 | 2 | `.lab-newbie-guide` 步骤 2、`.purpose-note` 第一段 | 同义、近逐字 |
| 8 | 「每日资金池等分+top-K」 | 10 | `purpose-note` 6 次、`.lab-sigkelly-advice` 4 次 | 口径重复 |
| 9 | 「230.83%」（H 主推） | 10 | `purpose-note` 4 次、`.lab-sigkelly-advice` 6 次 | 同数字重复 |
| 10 | 「满仓不买」 | 17 | `purpose-note` 8 次、advice 9 次 | 同结论重复 |
| 11 | 「K=1」 | 27 | `purpose-note` 23 次、advice 4 次 | 同参数重复 |
| 12 | 「先卖年轻仓」 | 11 | `purpose-note` 3 次、advice 8 次 | 同方法重复 |
| 13 | 「每日资金池」/「每日池」 | 16 / 29 | purpose 11/24、advice 5/5 | 同口径两种叫法 |
| 14 | 「费率」/「降亏过滤」/「AI仓位建议」 | 44 / 31 / 18 | 全页展开计数 | 高频同词（含卡片/参数） |

说明：
- 第 1–4 条是 `risk-banner` 与 `lab-top-disclaimer` 的同一份合规信息；第 5 条是列表页 essay 的第三份。
- 第 6–7 条是 newbie 与 purpose 的同题说明；第 8–13 条是 purpose（32,512 字，像百科）与 advice（4,459 字，像操作指南）互相重复，加上全信号表 `回测口径说明`（`lab.js:12534`）也讲同一口径。
- 计数包含「summary 文本 + body 文本」；因此 purpose 的计数偏高。这不是统计瑕疵，而是**同块自我重复**的直接证据：`lab.js:9616` 把 `PURPOSE_NOTES["lab.sigkelly"]` 的第一段设为 summary，`9618` 又把 `_pnParts` 全量（含第一段）放进 body，展开后第一段必然出现两次。实测 `purpose-note` 内「16 组」=2 次、「凯利比例/2」=2 次，正是这个构造。

### 3.2 各说明容器的体量（展开后文本长度）
| 容器 | 文本长度（字符） | 说明 |
|---|---:|---|
| `.risk-banner` | 101 | 全局合规全文 |
| `.lab-top-disclaimer` | 165 | lab 专属合规全文 |
| `.lab-newbie-guide`（sigkelly） | 256 | 3 步引导 |
| `.purpose-note`（sigkelly） | 32,512 | 含 summary+body；百科式长文 |
| `.lab-sigkelly-advice` | 4,459 | 操作建议指南 |
| `.lab-sigkelly-legend` | 301 | 色标 + 半凯利 1:1 举例 |
| `.auto-trade-steps` | 236 | 实操步骤（核心功能，不动） |

### 3.3 首屏「重复感」的结构原因
1. **同类入口并排**：合规 2 条（banner + lab 声明）、怎么用 2 条（newbie + purpose）、口径/建议 1 条（advice），5 条说明/声明连续占 332px；每条折叠 summary 因 44px 最小点击区无法再压，只能「减条数」。
2. **两条合规来源不同步**：全局 banner 是静态 HTML（`index.html:277`），lab 声明是 JS 模板（`lab.js:2452-2461`）；9-19 只把 lab 声明折叠，banner 仍全文展示（`style.css:7606-7607` 注释「仍可见」）。
3. **列表页 purpose 没折叠**：`renderPurposeNote()` 对 `lab-sm` 只创建 `div`（`common.js:606-614`），不是 details；9-19 的折叠只覆盖 sigkelly 自己创建的 purpose details（`lab.js:9614-9622`），默认列表页漏了。
4. **sigkelly 的 newbie 与 purpose 都在首屏**：newbie 是 3 步摘要，purpose summary 又把「16 组/半凯利」讲一遍；用户看到两个「怎么用」入口。
5. **advice 与 all-signal 口径说明**：`lab-sigkelly-advice` summary 讲「v1.1.7 基座/S06 动态/G玩法」，`全信号表` 里的 `_labFold('📏 回测口径说明（每日资金池+top-K / 买入口径 / 联动）')` 又讲同一套口径——虽然都在折叠态，但 summary 文案重复。

## 4. 拟改清单（草案，按优先级）

> 总原则：**只减重复副本，不删独有内容**；所有「折叠/合并」都保留正文全文与展开入口；操作计划、通知、紧凑控件三项零改动；桌面 >760px 零变化。P0/P1 为推荐本轮做，#448 拍板后可派实施；P2 可选（纯文案、无高度收益）。

### P0-1 合规声明二合一（移动端 lab）
- **位置**：
  - 现有全局条：`static-site/index.html:277`（`.risk-banner`）；移动端压缩规则 `static-site/style.css:7606-7607`。
  - lab 声明：`static-site/lab.js:2452-2461`（`_labTopDisclaimerHTML`）；移动端样式 `static-site/lab.css:2797-2799`。
  - 新增隐藏规则建议写在 `lab.css:2788` 的 `@media(max-width:760px)` 块内（紧跟 `2797-2799`）。
- **现状**：banner 104px 全文 + lab 声明 58px 折叠；两份都讲非持牌/非投资建议/过往表现/投资有风险；banner 独有「不荐股」「数据可能存在延迟」，lab 声明独有「幸存者偏差与过拟合」「实盘收益低于回测」「非投资建议或收益承诺」。
- **改后**：
  - 移动端且当前是 lab 时隐藏全局 banner：`body:has(.lab-top-disclaimer) .risk-banner { display:none; }`（只写在 `@media(max-width:760px)`）。
  - 把 banner 的两个独有子句并入 lab 声明 body（**仅移动端注入**，桌面 DOM 不变）：`不荐股；数据可能存在延迟。`
  - lab 声明保持 summary「📚 教育研究工具声明」+ 展开全文；所有其他 tab 的全局 banner 保持原样。
- **保留**：lab 声明全文、所有其他 tab 的 banner、通知入口、桌面布局。
- **预期**：首屏 -104px（sigkelly 332→228；列表页 605→501）。
- **风险/前置**：必须先做合规三源核对（用户原话/界面文案/产品文档，§23.13）；确认 lab 声明 body 承接 banner 独有句后，才允许隐藏；`:has` 不支持的旧浏览器自动回退为「banner 仍显示」，不会破版。若用户不接受隐藏全局条，备选 A3：把 banner 在移动端 lab 改成 details 折叠成一行（代码量更大，约 +10 行）。

### P0-2 列表页 essay 里重复免责段收掉（移动端 lab）
- **位置**：`static-site/lab.js:2436-2446`（`_labWarningEssayHTML` 的 `lab-backtest-disclaimer`）；调用点 `lab.js:2692`（详情）、`5332`（融合）、`6107`（列表页）；样式 `lab.css` 移动端块（建议 `2800` 附近）。
- **现状**：essay 内 118px 免责段「⚠ 回测非投资建议；过往表现不代表未来收益……」，与 lab 声明 90% 同义；其中唯一不重复的子句是「回测基于历史数据理想化模拟，未考虑实盘滑点、流动性冲击与极端行情」。
- **改后**：
  - 移动端隐藏 `.lab-warning-essay .lab-backtest-disclaimer`（`@media(max-width:760px)`），页面顶部 lab 声明仍保留全部合规文本；
  - 把上述唯一子句并入 lab 声明 body（仅移动端注入，与 P0-1 的独有句同一处）。
- **保留**：essay 头部「⚠ 候选/实验中策略非生产信号，仅供参考」、实验室介绍、抖音联系方式（155px 保留，不折叠）。
- **预期**：列表页再 -118px（P0-1 后 501px → **383px**；两步合计 605→383）；sigkelly 无 essay，不适用。
- **风险**：若把唯一子句漏并，属合规内容丢失；验收用全文关键词清单（滑点/流动性/极端行情）核。

### P1-1 列表页 purpose-note 移动端折叠（默认 `#lab`）
- **位置**：`static-site/common.js:606-614`（`renderPurposeNote`）；调用 `static-site/lab.js:6128`（`PURPOSE_NOTES["lab.single"]`，`variant:"lab-sm"`）；样式 `lab.css:945-957` + 移动端 `2802-2814`。
- **现状**：`renderPurposeNote` 永远返回 `div.purpose-note.lab-sm`，116px 全文直接展示（3 句话），不可折叠；桌面也是 div（桌面必须保持不变）。
- **改后**：
  - 只对 `variant === "lab-sm"` 且 `matchMedia('(max-width:760px)').matches` 时，返回 `<details class="purpose-note purpose-note-collapse lab-sm"><summary class="purpose-note-summary">💡 这板块有什么用（点开看）</summary><div class="purpose-note-body">原文全文</div></details>`；
  - 桌面分支仍返回原 `div`（同一个 class、同一段 innerHTML）。
  - 同一 helper 的 8 个 lab 调用点（`lab.js:3922/4693/5593/5714/5829/6128/6284/6506`）自动受益；home 调用（`app.js:17126` 等，variant 为空）不受影响。
- **保留**：purpose 全文（包含「怎么解读」与「胜率高+PL 为正」），展开即见；summary 44px 点击区（`lab.css:2880-2881`）。
- **预期**：列表页 116→44（-72px）；所有 lab 子页同模式降为一行。
- **风险**：`renderPurposeNote` 是共享函数（home + lab），必须按 `variant` 门控，禁止改默认分支；验收要加 home 页面 390/1280 的回归（home 的 purpose 仍是原 div）。

### P1-2 sigkelly newbie 与 purpose 合并成一个入口
- **位置**：`static-site/lab.js:2595-2613`（newbie sigkelly 三步）、`9614-9622`（sigkelly purpose details 创建）；样式 `lab.css:2802-2814`、`lab.css:43-62`。
- **现状**：首屏 newbie 50px + purpose 58px 两个「怎么用」入口；newbie 步骤 2 与 purpose 第一段同讲 16 组/半凯利；purpose 自身 summary=body 第一段，展开又重复一次。
- **改后（推荐「purpose 嵌套进 newbie」）**：
  - 移动端：把 `_pnEl`（purpose details）append 到 `.lab-newbie-guide-body` 内，summary 改为短标题「📖 完整说明：这板块是什么 / 口径 / 盘中说明（点开）」；顶级只留 `🧭 新手引导 · 信号凯利回测三步` 一个入口；
  - 桌面：仍在 wrapper 里以原 summary（长首段）独立展示，与今天逐字一致。
  - 若不想动 purpose 结构，备选：移动端只隐藏 newbie（`body:has(.lab-sigkelly-wrap) .lab-newbie-guide{display:none}`），purpose summary 改短；会丢 3 步速览，不推荐。
- **保留**：newbie 三步全文、purpose 全文（32,512 字）、展开入口、localStorage newbie 已读记忆；改后验收要断言 `purpose` 文本长度/关键词与改前一致。
- **预期**：sigkelly 顶级说明条 -58px（332→274），配合 P0-1 后 170px；首屏「全信号表」组完全进入。
- **风险**：嵌套 details 的点击/键盘事件要测（内层 summary 不应触发外层关闭）；`_labApplyNewbieGuideState` 仍绑定外层，不受影响；桌面 DOM 必须走原分支（不嵌套）。**重入注意**：`_labKellySetBuyBasis` 会再次调用 `renderSigKellyLab()`（`lab.js:8689`）、只移除 `.lab-sigkelly-wrap`，不会重建 newbie；实现前要先移除旧嵌套（如 `.lab-newbie-guide-body > .purpose-note` 先 remove），否则来回切买入口径会累积多个 purpose details。拿不到 newbie body 时回退为独立 append 到 wrapper。

### P2-1（可选，纯文案）建议指南 / 全信号表口径 summary 去重
- **位置**：`lab.js:12324`（advice 移动端 summary-short）、`lab.js:12534`（`_labFold('📏 回测口径说明（每日资金池+top-K / 买入口径 / 联动）')`）。
- **改后**：移动端 advice summary-short 改「🎯 全信号操作建议指南（主推 / 口径 / 操作，点开看）」；全信号表 fold summary 改「📏 回测口径（同上方操作建议指南，点开看）」；桌面 `summary-full` 与正文保持不变。
- **预期**：高度不变（44px 最小点击区），只减重复词；不下沉到首屏高度的收益。
- **风险**：纯文案，但涉及 `summary-full` 双 span 的 CSS（`lab.css:1703-1704`），改错会桌面/移动显隐反转；验收双视口。

### P2-2（不建议本轮动）legend / purpose body 的重复
- `.lab-sigkelly-legend` 的「半凯利=凯利比例/2(更保守)」与 purpose 重复（`lab.js:12603`），但它在页面底部、非首屏；改它会影响桌面文本（§23.7 桌面不变），本轮不动。
- purpose body 与 advice 的 230.83%/满仓不买/K=1 等重复属于「百科 vs 操作指南」的体量问题，非首屏；若后续要治，应单独做「移动端正文分节折叠」，不要在本轮顺手改。

### 4.1 拟改清单汇总表
| 项 | 页面 | 位置（文件:行/选择器） | 动作 | 省高（390） | 桌面 |
|---|---|---|---:|---|
| P0-1 | 全部 lab | `index.html:277` / `lab.css:2788+` / `lab.js:2452-2461` | 移动端 lab 隐藏 `.risk-banner`，独有句并入 lab 声明 body | -104px | 不变 |
| P0-2 | 默认列表 | `lab.js:2445` / `lab.css` 移动端块 | 隐藏 `.lab-warning-essay .lab-backtest-disclaimer`，唯一子句并入 lab 声明 | -118px | 不变 |
| P1-1 | 默认列表 + 8 个非 sigkelly lab 子页 | `common.js:606-614` / `lab.js:6128` / `lab.css:2802-2814` | `lab-sm` purpose 移动端 details 折叠，summary 短标题 | -72px | 不变（仍 div 全文） |
| P1-2 | sigkelly | `lab.js:2595-2613` / `9614-9622` / `lab.css:43-62` | purpose 嵌套进 newbie body，顶级只留一个入口 | -58px | 不变（两块仍独立） |
| P2-1 | sigkelly | `lab.js:12324` / `12534` | 两个 summary 文案去重，正文不动 | 0 | 不变 |
| P2-2 | sigkelly | `lab.js:12603` | legend 半凯利句 | 0 | 不动（本轮不建议） |

## 5. 改动量、风险、验收

### 5.1 改动行数估计（未实施，人工估算）
- P0-1：`lab.js` +1~2 行（移动端独有句）、`lab.css` +2~3 行（隐藏 banner + mobile-only class）→ 约 **4 行**。
- P0-2：`lab.js` +0~1 行（共用 P0-1 的独有句）、`lab.css` +1 行 → 约 **1~2 行**。
- P1-1：`common.js` +10~14 行（details/div 分支）、`lab.css` +3 行 → 约 **13~17 行**。
- P1-2：`lab.js` +8~10 行（移动端嵌套 + 短 summary）、`lab.css` +2 行 → 约 **10~12 行**。
- P2-1：`lab.js` +2 行 → 约 **2 行**。
- **生产代码合计约 30~37 行**（不含 min 产物；`lab.min.js`/`lab.min.css` 由 build_min 生成，版本串由 main-merge 统一 bump）。
- 验收脚本：在 `scripts/playwright-accept/accept_mobile_ux_sigkelly.mjs` 增加约 **100~150 行**断言（或新增 `accept_hc22_mobile_dedup.mjs`）；不改现有 158 断言语义。

### 5.2 风险点
| 风险 | 等级 | 说明/缓解 |
|---|---|---|
| 合规内容丢失 | 高 | 隐藏 banner/essay 免责前，必须做三源核对并把独有句并入 lab 声明；验收逐句关键词清单（非持牌/不荐股/不构成投资建议/过往表现/投资有风险/幸存者偏差/过拟合/实盘收益低于回测/滑点/流动性/极端行情/数据延迟）。**禁止把 lab 声明也隐藏**。 |
| 桌面被误改 | 中 | 所有 CSS 只写 `@media(max-width:760px)`；JS 用 `matchMedia` 分支，桌面返回原 DOM（common.js 仍返回 div；sigkelly 仍独立 append）；1280/761 逐值 diff。 |
| `renderPurposeNote` 波及 home | 中 | 只对 `variant==="lab-sm"` 生效；home 调用 variant 为空。验收 home（overview/market/sentiment/fund）390+1280 的 purpose 仍原样。 |
| 嵌套 details 交互 | 中 | 内层 summary 点击只开内层；Esc/键盘不误关外层；`_labApplyNewbieGuideState` 仍绑外层；移动端真机点一轮。 |
| `:has()` 兼容 | 低 | 不支持时 banner 仍显示（回退），不破版；可在验收里记录浏览器版本。 |
| 折叠后用户找不到口径 | 中 | purpose 全文、advice 正文、all-signal 口径说明都保留展开入口；summary 用「点开看」明确指引；不要 `display:none` 正文。 |
| 数据/算法误伤 | 低 | 本清单不碰 `signal_kelly_*` 数据、不碰计算/排序/事件；只动说明容器。 |
| 共享文件并发 | 中 | `lab.js`/`lab.css`/`common.js` 是高频改动文件；实施分支必须从 `3f61824f2` 起、开工先 `git log` 看同文件新批次，按 §23.4 对账 pending 索引。 |
| 只测本地数据 | 低 | 本地数据是 2026-11-06 快照；本次已用线上 `ss.fx8.store` 同视口复核结构 rect 一致；实施后仍要在线上真实数据下复测一次（尤其实操步骤空计划状态）。 |

### 5.3 移动端验收用例（建议写进实施单）
- **M1 sigkelly 390×844 默认态**：`.risk-banner` 不可见；`.lab-top-disclaimer` 可见（summary 一行、可展开）；`.lab-newbie-guide` 可见；`purpose` 不再作为顶级说明条（嵌套/隐藏，但全文在 DOM）；`.lab-sigkelly-bar` 高 ≤100px 且 `#lab-kelly-params-toggle` 高 ≤28px；`.auto-trade-steps` 可见且含「查看全部计划」「今天该干嘛」；`.h5-notify-btn` 可见可点（trial）；`.lab-sigkelly-grid` top < 844；无横向溢出。
- **M2 合规全文**：展开 lab 声明，断言关键词全在：非持牌、不荐股、不构成任何投资建议、过往表现不代表未来收益、投资有风险、幸存者偏差、过拟合、实盘收益低于回测、滑点、流动性冲击、极端行情、数据可能存在延迟。
- **M3 合并入口**：展开 newbie，断言 3 个 `.lab-newbie-step` 全在；展开嵌套 purpose，断言 `.purpose-note-body` 文本长度 ≥ 改前（或关键节标题「信号固化时点」「买入口径」「盘中增量回测档」「怎么解读」全在）；只出现一个顶级「怎么用」入口。
- **M4 advice/口径**：展开 advice 与「回测口径说明」，正文逐段与改前一致；移动端两个 summary 不再重复同一句口径（如仍保留则记录为可接受）。
- **M5 默认 `#lab` 390×844**：banner 不可见；lab 声明可见；newbie 可见；purpose 收起为一行（≤44px）且可展开全文；essay 头部/介绍/联系方式可见、重复免责段不可见；分区 tab top < 844；策略卡入口在首屏内；通知可见。
- **M6 断点**：390/375/320/430/760 移动端同上；**761×900** 与 **1280×900** 桌面端与改前 rect 逐值一致（见 5.4 表）；760→761 切换不得出现「移动端隐藏、桌面显示」的中间态错位。
- **M7 参数面板回归**：390 展开参数，面板高度 ≤46% 视口 / 内容内部滚动 / Esc 收起回焦 / 底栏 56px 留白；与 11-11 验收 158 断言一致。
- **M8 字体 150%**：summary 不截断重叠，44px 点击区仍可点，按钮不放大。
- **M9 其他 lab 子页**：single/fusion/retest/ablation/symmetry/paramscan/aiwarn/aiscore 的 purpose-note 在 390 上折叠为一行并可展开；桌面保持原 div。
- **M10 home 回归**：overview/market/sentiment/fund 的 purpose-note 在 390/1280 与改前一致（因为 common.js 是共享函数）。
- **M11 线上真实数据**：`ss.fx8.store` 390 复跑 M1/M5；实操步骤在「有计划/空计划」两种状态下都不消失（空计划显示原有空文案）。
- **M12 控制台**：0 pageerror / 0 CSP 违规 / 0 横向溢出。

### 5.4 桌面零变化的保证方式
1. **CSS 作用域**：所有新增/修改 CSS 必须在 `@media(max-width:760px)` 内；禁止改全局 `.risk-banner`、`.purpose-note`、`.lab-newbie-guide` 的顶层规则。`git diff` 自检每一条 CSS 的缩进块。
2. **JS 门控**：`renderPurposeNote` 用 `matchMedia('(max-width:760px)')` 分支；桌面返回**今天同款 div**（class/innerHTML 逐字相同）。sigkelly purpose 只在移动端嵌套；桌面仍 append 到 wrapper，summary 仍是长首段。
3. **不注入桌面隐藏节点**：需要移动端独有的文案用 JS 条件拼接（不是先拼再 `display:none`），保证桌面 DOM 逐字不变；CSS 隐藏只用于 `.risk-banner`/essay 免责段这类「桌面必须原样」的元素，且只在媒体查询内。
4. **改前基线（实测 1280×900）**：header 0–62；risk-banner 113–178（65）；lab-top-disclaimer 194–294（100，open）；newbie 308–472（164，open）；subnav 486–527（41）；child 533–567（34）；purpose 579–689（110，closed）；bar 711–949（238）；steps 961–1158（198）；advice 1170–1484（314）；all-group 1498–1621（123）；grid 1668–3542（1873）；bottomnav 隐藏。
5. **改后验收**：用同一脚本在 1280×900 与 761×900 输出上述选择器 rect + `outerHTML` 摘要，与基线逐值 diff；任何一项非 0 差异 = 桌面回归，判实施失败（§5.7）。
6. **现有脚本**：`accept_mobile_ux_sigkelly.mjs` 已断言 `.auto-trade-steps`/`.lab-top-disclaimer`/`.lab-sigkelly-advice` 可见、通知可点、参数按钮尺寸/面板边界；本改动应保持这些断言全绿，再追加 HC22 断言。

## 6. 复现方法与证据

### 6.1 本地源码 + 本地数据（主证据）
```bash
cd /Users/linhuichen/code/trade/static-site
python3 -m http.server 8765 --bind 127.0.0.1
# 另开：
NODE_PATH=/Users/linhuichen/code/trade/scripts/playwright-accept/node_modules \
BASE_URL=http://127.0.0.1:8765 \
SOURCE_ROOT=/Users/linhuichen/code/trade \
DATA_ROOT=/Users/linhuichen/code/trade/static-site/data \
node /tmp/hc22/probe2.mjs   # 390×844；W=1280 H=900 可跑桌面基线
```
- `probe2.mjs` 用 `mobile_source_harness.installSources`（把 `*.min.js/css` 映射回源码、数据从 `DATA_ROOT` 读），`dismissIntro` 跳过引导，然后对上述选择器取 rect/文本/展开状态。
- 首屏截图（私有证据，未入库）：`/tmp/hc22/first-390x844.png`（sigkelly）、`/tmp/hc22/default-390.png`（默认列表）、`/tmp/hc22/live-390.png`（线上）。

### 6.2 线上复核
```bash
# Playwright 390×844 iPhone UA；#lab?sub=sigkelly 与 #lab
# 关键 rect：banner 68–171 / disclaimer 183–241 / newbie 249–299 / purpose 418–476 /
# bar 496–579 / steps 591–688 / advice 700–762 / all 770–887 / grid 926–2739
# 与本地逐值一致（2026-12-27 实测）
```
- 线上 `#lab` 同样复现：purpose 415–531（116）、essay 539–816（277）、essay 免责 683–801（118）、zone 828–900。

### 6.3 模拟改动后的收益（CSS 注入实测）
- sigkelly：注入 `body:has(.lab-top-disclaimer) .risk-banner{display:none}` + `.purpose-note{display:none}`（模拟嵌套后从顶级消失）→ disclaimer 72–130、newbie 138–187、bar 306–389、steps 401–498、advice 510–572、all-group 580–697、grid 736–2550。说明条 332→170。
- 默认列表：注入 `risk-banner` 隐藏 + `purpose-note` 隐藏（模拟折叠为 0；实际折叠为 44px 时后续 +44）+ `.lab-warning-essay .lab-backtest-disclaimer{display:none}` → disclaimer 72–130、newbie 138–187、essay 303–458（155）、zone 470–542。若 purpose 保留 44px 入口，zone 约 514–586，仍在首屏内。
- 上述为「模拟」不是实现；实施后须以真实 DOM 复测（见 5.3）。

### 6.4 已验证方法/数据源清单
- 已核：`lab.js`/`lab.css`/`common.js`/`index.html` 源码行号；本地 390×844 DOM rect/文本；本地 1280×900 DOM rect/展开态；线上 390×844 两页 rect 对照；`docs/codex-reviews/site-review-sigkelly-mobile-ux-20260918.md` 与 `...impl-20260918.md`；`docs/codex-reviews/ops-backlog-20261111/mobile.md`；`docs/ops/healthcheck-hc05-hc22-archive-20261226.md:51,71`；分支 `origin/codex/healthcheck-20261110-evening` 的 HC-22 原文（`tasks.md:679` 段）。
- 未验证（诚实标注）：真实 iOS Safari/Android Chrome 的 `:has()`、地址栏动态高度、软键盘弹出时的视觉；实施后的实际行数与性能；purpose 32KB 文本在低端机的展开性能；线上真实数据下自动计划空/非空两种状态的首屏高度差（结构相近但需复测）。

## 7. 待拍板/建议
1. **是否按 P0-1 隐藏移动端 lab 的全局 banner**：推荐「隐藏 + 独有句并入 lab 声明 + lab 声明保持可展开」，因为 lab 声明更严、更 lab-specific；若用户要求「全局条任何页面都可见」，改用 A3（移动端 lab 折叠成一行，约 +10 行）。
2. **P0-2/P1-1**：推荐本轮做（列表页首屏收益最大：-118/-72）；P1-1 的 `renderPurposeNote` 共享改动必须按 variant 门控，reviewer 要重点看 home 回归。
3. **P1-2 合并方向**：推荐 purpose 嵌套进 newbie（保留 3 步 + 全文）；若嫌嵌套复杂，退而求其次「隐藏 newbie、purpose summary 改短」，但会丢 3 步速览，不建议。
4. **P2-1** 可作为同批文案微调；**P2-2（legend/正文大段）不建议本轮**，避免桌面文本变化与过度折叠。
5. **实施前**：按 §23.7 把「说明去重」登记为已发布功能行为变更（移动端范围），按 §5.9 三验（问题实测/根因行号/修复机制）齐后派 implementer；按 §23.3 同模式扫其余 lab 子页（P1-1 已覆盖 8 处调用）。

## 8. 关键证据锚点（便于 §0 单点验收）
- 首屏 5 条说明：`lab.js:6030`（声明）、`6033`（newbie）、`9614-9622`（purpose sigkelly）、`12317-12325`（advice）、`9634-9636`（steps slot）。
- 默认列表 purpose 未折叠：`common.js:606-614` + `lab.js:6128`。
- 全局 banner：`index.html:277`；移动端只压字未合并：`style.css:7599-7607`。
- 9-19 已折叠但未做二合一：`lab.css:2786-2788`、`2797-2799`、`2802-2814`、`2816-2824`。
- 11-11 只做参数面板：`docs/codex-reviews/ops-backlog-20261111/mobile.md:7-11,30`。
- HC22 原文/验收：`docs/ops/healthcheck-hc05-hc22-archive-20261226.md:51,71`。
- 首屏 332px / 605px、grid 926、zone 828、notify 19–40、bar 83、steps 97：本文件 §2 实测表（Playwright 390×844 + 线上复核）。
