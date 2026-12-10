# 复审报告:feat/techref-maximize-20261210 返修 3933d2626(reviewer 第二轮,只复审四点)

- 对象:3933d2626(fast-forward 59815108c,base=origin/main@1d09a9226)
- 尺子:Playwright chromium 无痕 + serviceWorkers block + route 拦截 min→源文件(冒烟环境 /tmp/techref-fix-smoke/,app.js/style.css md5 与 commit 逐位一致:4e24870f / 307988a5)
- 脚本:/tmp/techref-recheck.cjs(自写断言,不复用返修方脚本)+ /tmp/techref-recheck-ech.cjs(真 echarts 注入补测)+ /tmp/techref-recheck-pre.cjs(既有性探测)
- **判别力关(尺子先验)**:旧源 59815108c 跑 probe 模式,断言精确红 4 项(R1.2 top=sigMaxModal / R1.2b DOM序{sc:33,mx:34} / R2.1 max-height=300px / R2.2 ch=300,sh=1708)——尺子对两个 bug 均有判别力,非恒绿断言。
- 运行汇总:full(修复后源)39 PASS / 1 FAIL(唯一 FAIL=R1.3a canvas=0,经查为 main 既有 echarts 缺口,非本次改动引入,见「附带发现」;注入真 echarts 后同链路 10/10 PASS)

## 结论:PASS(两阻断项修复确认,放行)

### 复审点1 阻断①(走势图被盖):PASS
- 时序 A(卡片格→Esc→最大化→弹窗内点格):走势图 visible + elementFromPoint 视口中心顶层=signalChartModal(R1.2),DOM 序实证 {sc:34,mx:33} signalChartModal 已移到 sigMaxModal 之后(R1.2b)=appendChild 移动真实生效
- 可关+回最大化:关闭按钮关走势图(R1.4a)→最大化仍开(R1.4b)→顶层=sigMaxModal(R1.4c)
- appendChild 无副作用:
  - 多次开关:弹窗内重开 2 循环(R1.51/52)+全部关闭后卡片再直开(R1.7d)全 PASS
  - 周期切换:6m/1y 切换后图表重渲染(canvas=1)、6m 激活、仍在上层(E.3/E.4)
  - 真 echarts 注入补测 10/10 PASS(E.1-E.8):时序A真渲染在上、周期切换图表 dispose+重建正常、重开循环正常、移动后节点复用正常
  - 既有其他弹窗:帮助弹窗(另一懒创建 .rule-modal)开/关不受影响(R1.7b/c、R4.5b/c);两 context 零 JS 运行时错误
- 依据锚点自查属实:style.css L2091 .rule-modal{z-index:110} 全家族同 z-index、fixed inset:0,叠加纯靠 DOM 顺序;appendChild 位于 echarts dispose 之后、重建之前(app.js openSignalChartModal 内),顺序正确

### 复审点2 阻断②(grid 限高选择器永不匹配):PASS
- 弹窗内 grid computed max-height=none(R2.1;旧源=300px 红)
- 无内部裁切:grid clientHeight=1708 == scrollHeight=1708(R2.2;旧源 ch=300/sh=1708 红)
- 42 行全量:弹窗 42 行 == 卡片 42 行(R2.3)
- 卡片未误伤:卡片内 grid computed max-height 仍=300px(R2.4)
- 代码层核实:sigMaxModal 元素 class=rule-modal hidden(app.js _openSigMaxModal),无 sig-max-modal class,原类选择器确实永不匹配;#sigMaxModal .signal-grid(特异性 1-1-0)位于基础规则 .signal-grid(L894)之后,覆盖成立

### 复审点3 改动面:PASS
- git diff 59815108c..3933d2626 --stat = 仅 static-site/app.js(+7)+ static-site/style.css(+2-1),共 +9-1,与派单预期一致
- 逐行读 diff 全文:app.js 仅 openSignalChartModal 内 appendChild(modal) 一行+6行注释;style.css 仅选择器 .sig-max-modal→#sigMaxModal 一行改+注释扩行;无夹带、未碰 app.min.js/sw.js/index.html/__build.json/版本串
- 分支核:origin/feat/techref-maximize-20261210=3933d2626(已推)、59815108c 是其祖先(FF 成立)、merge-base(origin/main)=1d09a9226(base 新鲜)

### 复审点4 回归未改坏:PASS(上轮 PASS 项抽 3 复测)
- 三路关闭+overflow 恢复:Esc(R4.2a)+Esc后滚动恢复(R4.2b)、遮罩(R4.3)、关闭按钮(R4.4)、关最大化后 overflow=""(R1.6b)
- 两处筛选同步:弹窗内窗口筛选切换后两处标题同步(R4.1b)+两处行数同步 card=33 modal=33(R4.1c)
- E01 帮助弹窗:可开(R4.5b,open=1)+Esc 可关(R4.5c);时序A context 内复测同样通过(R1.7b/c)
- 两 context 零 JS 运行时错误(R1.8/R4.6)

## 附带发现(既有问题上报,§23.7⑤ 通道——非本分支引入,不阻断本单,建议另开修复单)

**走势图弹窗在 overview 轻量模式下报「加载失败:echarts is not defined」,live 生产站当前即存在**
- 现象:首页(overview tab,charts.lightweight=true)点信号格,走势图弹窗内容区=错误态「加载失败:echarts is not defined 重试」(弹窗本身正常开合)
- 根因链:openSignalChartModal(app.js L11727 起)→ indexChart(L9781)→ mkCard(L336-342)直接 echarts.init,**全程无 loadEcharts 调用**(grep 全文 10 处调用均在各 tab render 入口:L2821/12416/18096/18922/20472/22215/28387/34165,无一在弹窗链路);P2-1(2026-11-30)轻量模式后 overview 首屏零 echarts,点格即 ReferenceError 被 try/catch 吞成错误态
- 既有性双证:①main@1d09a9226 基线源实测同错(errCls=loading--error,echartsLoaded=false);②live 主站 ss.fx8.store 实测同错(echartsLoaded=false,errText=加载失败:echarts is not defined)——生产现在点首页信号格即报此错
- 修复方向(供另开单参考):openSignalChartModal 渲染图表前 await loadEcharts()(与各 tab render 入口同款一行级修法)
- 备注:本测中 ERR_EMPTY_RESPONSE 均为外部 eastmoney 行情接口在沙箱内不通,与本改动无关;返修报告 T1.6「周期切换正常」断言未含图表内容(其环境同样缺 echarts),口径偏浅——注入真 echarts 后周期切换真渲染正常,修复方结论侥幸成立

## 残留后台任务
无。三段长测均 nohup+短轮询收口;http.server(8942)已 kill 并 pgrep 复核 SERVER-STOPPED;无 `moved to the background (ID:` 事件。
DONE
