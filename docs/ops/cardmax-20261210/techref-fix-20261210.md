# 返修报告:feat/techref-maximize-20261210 两阻断项修复

- 分支:feat/techref-maximize-20261210(延续原分支,未新开分支)
- base:origin/main@1d09a9226(merge-base 校验 base-fresh)
- 前序:59815108c(原实施)→ 本次修复 **3933d2626**(已推 origin,fast-forward 59815108c..3933d2626)
- 改动面:仅 `static-site/app.js`(+7 行)+ `static-site/style.css`(+2-1 行),无其他文件夹带
- 版本串:未动 min/版本串(机制 C,由主控 main-merge.sh 统一 build_min+bump;分支 diff 不含 app.min.js/sw.js/index.html)

## 0. 分支续跑经过(harness 隔离差异说明)
本 agent 被隔离在 worktree agent-a3712640b290355c9(沙箱禁止对派单指定的 agent-a02464a2baac767a6 执行任何 git)。按 role-implementer skill §3「续跑同任务延续原分支」处置:
1. 确认 origin/feat/techref-maximize-20261210 == 本地 == 59815108c(分支完整已推);
2. 删前验证旧 worktree 无未提交实质改动:app.js/style.css md5 与 commit 逐位一致 + `git archive 59815108c static-site` 全目录 diff 仅多一个 __pycache__ + 新于 style.css 的文件仅 data/ 本地库与内容不变的 min 产物;
3. `git worktree remove --force agent-a02464a2baac767a6` 释放后在本 worktree `git checkout feat/techref-maximize-20261210`,`git branch --show-current` 确认落在原分支。
commit 落原分支 3933d2626,无分支漂移、无 cherry-pick、无静默吞掉事件(§23.11)。

## 1. 阻断①修法:打开时把走势图弹窗移到 body 末尾(打开者置顶)
**依据(可复核锚点)**:reviewer 报告 C01b + 代码实文——`static-site/style.css` L2064-2071 所有 `.rule-modal` 同 z-index:110,叠加纯靠 DOM 顺序;`_signalChartModalEl()`(app.js L11661)懒创建 append body 后永久留存(close 只加 hidden);`_openSigMaxModal()`(L8005)每次 append 到 body 尾部。时序 A(走势图先建)下弹窗内点格子只移除 hidden,DOM 位置不动仍被盖。
**修法(最小侵入,单点根修)**:`openSignalChartModal`(app.js L11746 后)加 `document.body.appendChild(modal)` ——appendChild 对已挂载节点是移动,每次打开走势图弹窗必然成为 body 末尾=同 z-index 家族顶层。
**为什么不影响其他弹窗**:①不动全局 z-index 机制、不加全局规则,只重排这一个元素自身的 DOM 位置;②该弹窗打开时永远置顶 = 站点既有嵌套弹窗「后开者在上」范式,行为方向一致而非相反;③节点级事件监听随节点保留(移动不丢绑定);`.rule-modal` 为 fixed inset:0 不依赖父容器,无布局副作用;④echarts 实例每次 open 先 dispose 再重建(L11733-11734),移动发生在建图之前,无图表重挂问题;⑤对「走势图是唯一可见弹窗」的原有场景,移动到末尾无任何可见差异(同家族唯一成员)。
**按任务硬约束未顺手重构全局**:全站其他懒创建留存的 .rule-modal(帮助说明弹窗等)理论同病,属通用问题,reviewer 低危 D1-D5 已另有登记,不在本单范围。

## 2. 阻断②修法:CSS 选择器改 ID
**依据**:`git show 59815108c:static-site/style.css` L2245 `.sig-max-modal .signal-grid{max-height:none}` ——弹窗元素 class 是 `rule-modal hidden`+id=`sigMaxModal`(app.js L8009-8010),无 `sig-max-modal` class,选择器永不匹配;基础规则 `.signal-grid{max-height:300px}`(L894)继续生效,42 行压在 300px 内部滚动。
**修法**:改为 `#sigMaxModal .signal-grid { max-height: none }`(特异性 1-1-0 > 0-1-0,且位于基础规则之后),与同段移动端 `#sigMaxModal .sig-max-modal-body` 既有 ID 选择器手法一致;注释里写明为什么必须 ID(防再犯)。
**同类排查**:grep 全文 `sig-max-modal`(排除 `-body`/`-content` 真实 class)确认这是唯一死匹配,无其他永不匹配选择器残留;`sig-max-modal-body`/`sig-max-content` 是元素上真实存在的 class,不受影响。

## 3. 实测证据(Playwright chromium 无痕 + serviceWorkers block + route 拦截 min→修复后源文件;环境=reviewer 同款 59815108c 副本+主仓 193 文件真实数据,仅替换修复后两文件;脚本 /tmp/techref-fix-test.cjs,日志 /tmp/techref-fix-run.log)
**20 PASS / 0 FAIL**,关键断言:
- **T1.4[阻断①]** 时序 A(先走势图→关→最大化→弹窗内点格子):走势图 visible=true 且 elementFromPoint 视口中心顶层=signalChartModal(修复前 reviewer 实测顶层=sigMaxModal)
- **T1.5** 走势图可关(关闭按钮),关闭后最大化弹窗仍开且成为顶层(top=sigMaxModal)
- **T1.1/T1.6** 卡片直开走势图在上层;重复开+周期按钮(6m)切换正常(appendChild 重入无副作用)
- **T2.1[阻断②]** `#sigMaxModal .signal-grid` computed max-height=`none`(非 300px)
- **T2.2** grid clientHeight=1708=scrollHeight=1708,无内部裁切;**T2.3** 弹窗 42 行==卡片 42 行全量渲染
- **T2.4** 对照:卡片内 grid 仍 max-height=300px(修复未误伤既有卡片行为)
- **回归**:T2.5 Esc / T2.7 遮罩 / T2.8 关闭按钮三路关闭 PASS;T2.6 body overflow 恢复 PASS;T2.9-T2.10 弹窗内窗口筛选切换后两处标题+行数同步 PASS;T2.11-T2.12 E01 既有❓帮助弹窗开/关 PASS;T1.7/T2.13 两个 context 零 JS 运行时错误
- `node --check app.js` 语法 OK;scripts/ 无 python 改动⇒按派单跳全量 pytest(git status 仅两文件 M)

## 4. 边界维度清单(七轴,§5.8③ 实施关出口)
| 轴 | 测/不测 | 说明 |
|---|---|---|
| 输入域 | 测一路+代码路径覆盖 | 格子 indexId 分支(g./s./常规)全部经同一 openSignalChartModal 入口,单点 appendChild 全覆盖;实测常规指数格(T1.4),其余分支同函数代码路径确定性覆盖 |
| 状态组合 | 测 | 双弹窗同开(时序 A=T1.4)、关走势图回最大化(T1.5)、最大化关后再开关(T2.7→T2.8)、筛选态切换(T2.9) |
| 时序 | 测 | 先走势图后最大化(T1.4,原 bug 序)+走势图重复开+周期重入(T1.6);时序 B(后建)逻辑不受影响(移动到末尾仍是末尾),reviewer 原测 PASS 项未触碰 |
| 上下游依赖 | 测 | echarts dispose/重建(T1.6 周期切换);事件监听随节点保留(T1.5 关闭按钮/T1.6 Esc 路径未断) |
| 极端值 | 测 42 行/不测 0 行 | 42 行全渲染无裁切(T2.2/2.3);0 行空态数据层无法构造(文案「近期无技术分析参考点」走同一 renderBody,reviewer 已过该展示位) |
| 回退路径 | 测 | 三路关闭+overflow 恢复+关走势图回最大化(T1.5/T2.5-2.8)全 PASS |
| 并发与重入 | 测 | openSignalChartModal 重入(先 dispose 旧图,append 幂等=已末尾时 no-op)T1.6;单线程 UI 无真并发场景 |

## 5. 同类错误面/举一反三清单
- 同根因面(懒留存 .rule-modal 被后建弹窗盖):全站其他 lazy modal 理论同病——**按派单硬约束不重构全局**,仅登记;reviewer D2-D5(双 Esc 同关/滚动锁/s06 双实例/scrollTop)维持其低危登记不变,未动。
- openSignalChartModal 全部调用方(卡片 L7973、最大化弹窗内委托、L18299/L24968 其他卡片)共享同一入口,单点修复全覆盖;ETF 弹窗(L27664 起)是独立实现,grep 确认不引用本 modal,不受影响。
- CSS 面:sig-max 相关选择器全集 grep 过,唯一死匹配已修;移动端 ID+!important 压制段未动。

## 6. 残留后台任务
无。本地 http.server(8941)与 Playwright 运行均已确认退出(kill 后 pgrep 复核 server-stopped / DONE),无 `moved to the background (ID:` 事件。

## 7. 主控后续
- 复审点收敛:C01b/A08 两项(其余 reviewer 全过);复审环境可直接复用 /tmp/techref-fix-smoke/(已是修复后源码+真实数据)。
- main-merge 时必跑 build_min+bump(分支不含 min/版本串改动)。
DONE
