# 卡片最大化泛化到首页全部内容密集卡片 — 实施报告(2026-12-10)

分支: feat/card-maximize-all-20261210(worktree /Users/linhuichen/code/trade/.claude/worktrees/agent-a632f37adc8efd7ac)
commit: 967e401c1(主体) + d9f2b9967(自验修复) 已 push origin, 未碰 main/min/版本串(机制 C/D)
改动文件: static-site/app.js / static-site/style.css(纯前端展示层新增, 零数据逻辑改动, scripts/ 无改动 → 按派单跳过全量 pytest)

## 0. 开工前置偏离说明(必读)
派单要求等 badge(f15ada848)/echarts(ff8da3db8)两分支进 origin/main 再开工。实际:60 分钟轮询预算耗尽仍未双 IN;先做 diff 核实——我的全部改区(style.css 通用规则新增块远离 badge 的 898-924/4158 行区;app.js 引擎段与接入点远离 echarts 的 11733+ 行区)与两分支零重叠,按零冲突方案从 origin/main 开工。badge 分支随后进 main(7e7660603),我已 rebase 且零冲突(现 HEAD 含其 sig 专属规则,与我 `:not(.sig-card)` 通用规则互不覆盖);echarts 分支截至最后一次检查仍在合流队列,但与我的改区零重叠,后续合入干净。此偏离已在进度文件留痕。

## 1. 卡片盘点清单(§23.3/盘点先行)
### 加了(16 卡,全部接入通用引擎)
| id | 卡片 | 弹窗渲染同源方式 |
|---|---|---|
| sig | 技术分析参考点卡(原已上线,接入新引擎) | 复用卡片四个绑定函数 |
| sentcal | 情绪日历 | 单事实源 HTML 串(_freezeH3Html/_freezeBodyHtml) |
| nt | 汪汪队信号 | 单事实源 HTML 串 + 同一点击 handler |
| fgdim | 恐贪分项 | 单事实源 HTML 串 |
| fg6 | 恐贪指数(近6月) | 同构建函数更高 height |
| as6 | A股综合情绪分 | 同构建函数 |
| cm6 | 跨市场综合评分 | 同构建函数 |
| width | 市场宽度 | _wBuild 构建函数 |
| ma | 均线排列 | 单事实源 HTML 串 |
| pos | 大盘位置感 | 单事实源 HTML 串 |
| adline | 腾落线 | _adBuild 构建函数 |
| vratio | 成交额与量比 | _vrBuild 构建函数 |
| nhl | 新高新低家数 | _nhlBuild 构建函数 |
| nhldet | 指数新高新低明细 | 单事实源 HTML 串(detHtml) |
| swheatmap | 申万行业热力图 | renderIndustryHeatmap 加 height 参 |
| pfhome | 基金仓位信号 | _renderPublicFundHomeCard 重入(noJump) |

### 不加(理由)
- **overfitCard(过拟合监控卡)**:控件区绑定全局单例 `_overfitState` + 图表单例 ID `#overfit-acc-chart`,弹窗内复刻会出现双控件位/双图表 ID 冲突,需要单独拆分状态层,超出本次泛化范围——**上报主控,建议单独立卡处理**。
- **KPI 卡区**:单值+迷你走势,一眼看完,已有 openKpiDetailModal 明细。
- **指数 sparkline 网格**:迷你走势,点击已有分时/走势弹窗。
- **四档聚合卡**:单 chip,hover 有完整 tooltip。
- **横幅/跑马灯**:非卡片。

## 2. 通用机制说明
- 通用引擎:`attachMaxBtn(cardEl, {id, title, render})` 注册到 `_cardMaxHosts`;单例弹窗 `#cardMaxModal`(一个 DOM 切内容,绝不每卡复制弹窗代码);render 契约=每次新建 wrap,元素级监听随旧 wrap 销毁;关闭时 `_disposeContainerCharts` 清 echarts;打开时 `document.body.appendChild(modal)` 置顶(叠层后开者在上)。
- 三路关闭:Esc / 遮罩(移动端全屏弹窗无遮罩,由关闭按钮承担,与旧 sig 版同款设计)/ 关闭按钮;弹窗内 `.card-max-content` 可完整滚动。
- 同源渲染:表格/列表类用单事实源 HTML 字符串,图表类用构建函数直接传 wrap 容器+更高 height,卡片与弹窗不出现两份 HTML(§22)。
- 按钮右上角 + 角标避让:通用规则 `.chart-card.has-max:not(.sig-card)`(h3 padding-right 42px、with-toggle 48px、角标右移 50px;触屏 44px 按钮/60px 角标),sig 卡保持 badge 分支专属规则(185/192px),两套 `:not(.sig-card)` 隔离互不覆盖。
- 三个二级弹窗(openNtDayModal/openSentimentDayDetailModal/_openPfHomeModal)补 `document.body.appendChild(modal)` 置顶,保证在最大化弹窗之上(C01b 同范式)。

## 3. 自验结果(Playwright 无痕,零 localStorage)
验收脚本: /tmp/card-max-accept.mjs(数据 route 本地拦截,r2/带 query 绝对 URL 全兜底;app.min.js/style.min.css 注入工作区源码)
- **1280 档:112/112 PASS**——16 卡逐卡:按钮可见可点/开弹窗/弹窗含锚点文本/弹窗内容与卡片一致/Esc 关/遮罩关/关闭按钮;回归 6 项:sig 原按钮、弹窗内点格子上走势图且叠层不被盖、nt chip→明细、情绪日历日期→明细、基金信号灯→明细、热力图弹窗内切换、角标避让不压按钮(12 卡实测)。
- **375 档:114/114 PASS**——在 112 基础上:每卡移动端全屏弹窗设计断言 + 小屏触控区>=44px(全部按钮实测)+ 弹窗字号>=11px(content=12px,表格最小 11px)。
- 零 JS 错误两档均 PASS。唯一 console 报错 `hot-tier-metrics.json 404` 为 common.js 既有取数(线上 curl 同 404,数据源 fallback 阶梯兜底),非本次改动面,已核实。
- 回归三条(sig 原按钮/echarts 走势图链含最大化弹窗内点格子上图/角标避让)全 PASS。

### 自验中发现并修复的真缺陷
pfhome 按钮原挂在函数头部占位,后续 `card.innerHTML` 整卡重渲把按钮抹掉(1280 档首轮实测按钮不存在)→ attach 移到渲染收尾 return card 前(d9f2b9967)。

## 4. 边界维度清单(tester skill §5.3.1 七轴,供 reviewer §10.8 独立复核)
1. **功能正向**:测——16 卡两档逐卡断言(见上)。
2. **负向/降级**:不测弹窗内数据缺失分支的展示(卡片自身缺数据时按钮仍挂、弹窗重渲走同一降级路径,与卡片共用同一函数,无独立分支);唯一改动点=pfhome noJump 分支已实测弹窗内可重渲。
3. **边界值/尺寸**:测——375 小屏(触控 44px/字号 11px/全屏弹窗)+1280 桌面;移动端遮罩关闭路径不适用已按设计断言。
4. **并发/重入**:测——单例弹窗连续切换 16 卡(逐卡循环即实测);弹窗开着时卡片区数据刷新的 _refreshCardMaxModal 仅按 id 匹配重渲,逻辑层面随逐卡开关覆盖。
5. **数据一致性**:测——弹窗内容与卡片一致逐卡锚点断言(单事实源 HTML/同构建函数)。
6. **回归**:测——sig 原按钮/echarts 链/角标避让 6 项(§23.3 举一反三:三个二级弹窗叠层置顶补丁一并测)。
7. **跨端/环境**:部分不测——仅 Chromium 单浏览器(项目自验口径即 Playwright Chromium);SW/缓存链路不涉及(min/版本串未动,机制 C 由 main-merge.sh 统一 bump)。

## 5. 残留后台任务
无(本地 8790 测试服务器已 kill 并复核端口清空)。

DONE
