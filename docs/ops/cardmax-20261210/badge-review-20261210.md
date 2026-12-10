# sig-card 角标让位修复 独立审查报告(2026-12-10)

审查对象: feat/sigcard-badge-position-20261210 @ f15ada848(base=origin/main@191f613dc,仅 static-site/style.css,+13/-2,其中代码 4 行其余为注释)
审查方式: 静态审查(cascade/特异性/DOM 生成链)+ critical-css 双源机检预跑 + 本机临时服务 Playwright 无痕三档实测(git archive 导出 f15ada848 树 + 主仓 data 副本,端口 8931,已停)

## 结论: FAIL(阻断项 1 条,主诉求本身已达成)

## 一、改动面核实(要点 1)PASS
- 仅 style.css 3 条规则:926 行 `.sig-card .card-time-badge{right:50px}`(桌面);930 行触屏块内 `{right:60px}` + 按钮 min-height 40→44;4120 行 768 媒体块内副本 `{top:5px;right:60px}`。无夹带、未碰 min/版本串(机制 C 由 main-merge 统一 bump,核 build_min.py PAIRS 含 style.min.css,正确)。
- 上线链核验: index.html 引 `style.min.css?v=`,本 commit 只改源;main-merge.sh SRC_FILES 含 style.css → merge 时统一重建 min,链完整(我在临时树用同库 rcssmin 重建后实测让位规则三处均进入 min 且生效)。
- critical-css 双源机检预跑(check_dual_src_sync.py): **PASS 77/77**,merge 不会被阻断。
- 并跑分支冲突面: echarts 分支只改 app.js 不改 style.css(git diff f15ada848..HEAD 的 style.css 差异恰为本改动之逆),merge 零冲突。

## 二、冒烟 P0 实测(要点 4)
环境对齐说明(尺子验证行,§10.0): 第一轮实测三档让位规则全部未生效(right=6/6/8px)——因页面加载 style.min.css 而导出树 min 是旧版;按 merge 后形态重建 min 后复测才有效。此教训同时印证「min 不重建则改动不生效」由机制 C 兜住。elementFromPoint 初版脚本有视口外坐标缺陷+新手引导弹窗污染(无痕环境首访引导全屏遮罩),修正(滚动后测+循环清引导)后终测。
min 重建后三档实测(Playwright 无痕,375 触屏/768 桌面/1280 桌面,恰好覆盖三条让位规则路径):

| 档 | 角标 computed | 按钮∩角标 | 水平间隙 | 弹窗开/关/重开/Esc | 角标中心命中 | 按钮中心命中 |
|---|---|---|---|---|---|---|
| 375-touch(hover:none) | right=60px, top=5px | 无交集 | 6px | 全 true(内容1320元素) | 自身 ✓ | 自身(命中内部svg,contains成立)✓ |
| 768-desktop | right=60px, top=5px | 无交集 | 16px | 全 true | 自身 ✓ | 同上 ✓ |
| 1280-desktop | right=50px, top=6px | 无交集 | 6px | 全 true | 自身 ✓ | 同上 ✓ |
- 触屏按钮 44×44 实测(minW/minH=44px,盒 44×44)✓
- 长文案模拟(⏳待20:35更新·12-10,宽126.2):三档均不碰按钮 ✓(max-width:60%+ellipsis 机制在基础规则 371-388 行确认存在)
- JS 错误:零 pageerror/零 uncaught;9 条 console.error 全为 push2delay.eastmoney.com 外部行情 API 离线失败,与本改动无关
- 主诉求(按钮与角标错开)三档达成,与实施报告第三节数字一致(gap 6/16/6)

## 三、阻断项(要点 2 命中,本次修复引入的新回归)
**F1(置信 100,复现过+前后对照):768 档角标左移后压住 h3 标题行右侧窗口切换按钮组,重叠区点击被角标拦截**
- trace: static-site/style.css:930 与 4120(`.sig-card .card-time-badge{right:60px}`);linkage=不满足(修复引入回归)。user_request=reviewer_own(派单要点 2 明确要求实测项)。
- verifier: Playwright 768 档,角标盒 x617.2..696.0/y4059.1..4079.6,h3 内 `.sig-acc-window` 按钮组容器 x367.1..641.7/y4064.5..4083.7 → 「昨日~30日」按钮(x585.3..641.7)与角标重叠 **24.5×15.1px**;重叠区中心 `document.elementFromPoint` 实测命中 `SPAN.card-time-badge`(z-index:5 + pointer-events:auto)= 按钮右侧约 40% 点击区被挡(按钮中心仍可点)。修复前对照(旧 min 复测):角标 x671.2..750 > 按钮右缘 641.7,**无重叠**——回归为本次引入,非 pre-existing。
- expected(修后应达到): 角标不与 h3 行内任何可交互元素(窗口按钮组)/标题文字相交,或 h3 padding-right 同步扩到让位边界(现 42px < 让位右锚 50/60px,矛盾)。
- observed: 相交且挡点击。
- 附带(375 档,pre-existing 恶化,置信 95): 角标压标题文字 `.sig-title-text` 重叠从修复前 30.8px 宽扩大到 78.8px 宽(半透明标签盖标题第一行尾部文字);1280 档干净(标题短,文字右缘 995.1 < 角标左缘 1123.2)。
- 实施报告第三节只测了「按钮 vs 角标」,**漏测了派单要点 2 明确点名的「角标左移是否压到卡片标题/其他元素」**;其稳定性论证只覆盖"不碰最大化按钮"未覆盖"不碰标题行内容"。
- 处置建议(供返工参考): h3 的 padding-right 从 42px 扩到 ≥ 让位右锚+角标典型宽(或触屏档≥150px/桌面≥140px),或窗口按钮组在窄档换行;需同时回归 768 档标题+按钮组+角标三者互不遮挡。

## 四、举一反三核真(要点 3)PASS
- `.card-time-badge` 全部 42 条规则逐一核:改动只新增 3 条 `.sig-card` 特例;其他载体(chart-card 非 sig/kpi/spark/us-futures/industry/hm-badge-bottom)选择器不命中,角标不凭空左移,零影响。
- `.pf-sig-card`(公募筛选卡)类名不同,CSS 类匹配不误伤。
- DOM 链核真: sigCard.className="chart-card sig-card"(app.js:18312),让位规则(源序 926/4120 后位)正确盖过 `.chart-card .card-time-badge`(472/4116);`hm-badge-bottom` 仅 app.js:25634 一处且不带 sig-card,更高特异性(0,3,0)不构成覆盖冲突(独立推的边界,已排除)。
- 全站「右上角标+右上按钮」独立扫描: sig-max-btn 是唯一同角组合;sim-close/theme-check/theme-modal-close/nt-detail-close 均在弹窗内(弹窗 header 无角标,实测 modalBadge=null);`.card.kpi .card-title .term-tip`(KPI 右上❓)与 kpi 右下角标不同角;`.card-realtime-badge` 实文确认 top:30px 第二行先例。实施方清单核真无漏网。

## 五、边界独立复核对账(要点 5,§10.8)
独立推导 12 项,与实施方七轴清单对账:
- 两边都有(4): cascade 768 副本同步/文案态变体/弹窗时序回归/触屏尺寸 —— 判定合理,均已实测复核。
- 实施方有我没有(1): 回退路径(revert 即回原状)—— 接受。
- **我有实施方没有(差集 7)**,逐条处置:
  1. **角标 vs h3 标题行内容重叠**(实施方输入域/极端值轴只论证"不碰按钮")→ 实测命中,升为阻断 F1。
  2. hm-badge-bottom 特异性冲突 → 已核 DOM 排除,无需处置。
  3. min 重建上线链(改动不生效风险)→ 已核机制 C 覆盖+实测,无需处置。
  4. hover:none 且 >768 宽设备(iPad 横屏)right=60+按钮44 间隙 6px → CSS 推演安全,**显式声明未实机测**(规则路径与 375-touch 同)。
  5. 641-768 hover:hover 档 → 768-desktop 实测即此路径 ✓。
  6. 与并跑 echarts 分支同文件冲突 → 已核零冲突 ✓。
  7. 触屏按钮 44 高下探后与 h3 下方窗口按钮行余量仅 3px(375 档按钮底 4599.8 vs 窗口按钮行顶 4602.8)→ 实测无交集,不构成 finding,记观察项:返工时若再动按钮高度需留意。
- 差集已逐条处置并报主控(本报告即上报)。

## 六、低分滤项声明
另 2 个 <80 分项已滤: (1) 768 块 4115 行全类 `.card-time-badge{bottom:5px}` 与 sig-card top 覆盖的阅读混乱(纯注释层,75 分但无功能影响);(2) 实施报告行数口径"+9-2"与 stat +13/-2 的注释计数差异(表述精度,50 分)。

## 七、修复建议给主控(不阻断本报告结论,返工后复验)
最小返工: style.css 926 行让位规则同批把 `.sig-card h3{padding-right:42px}`(style.css:899 区)扩到覆盖角标(桌面~140px/触屏~150px,或按实测角标最大宽 60% 卡宽折算),并在 768 块 4119-4120 区同步;复验口径 = 三档「角标/按钮/标题行按钮组/标题文字」两两无交集 + 重叠区 elementFromPoint 命中自身。
DONE
