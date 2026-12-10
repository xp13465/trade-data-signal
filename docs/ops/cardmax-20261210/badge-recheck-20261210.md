# sig-card 角标避让返工(F1 修复)独立复验报告(2026-12-10)

残留后台任务:无(本地 http.server 8941/8942 已停,端口已验证关闭,pgrep 无残留;无 `moved to the background (ID:` 事件)。

复验对象: feat/sigcard-badge-position-20261210 @ 3b3081fc1(基于 f15ada848),仅审返工一笔;原 f15ada848 首轮审查过的改动面/举一反三不重审。
复验方式: git archive 导出 3b3081fc1(返工)与 f15ada848(base,判别力关)两树至 /tmp/badge-recheck-{fix,base},data 目录以符号链接指向主仓 static-site/data(只读,主仓全程未动,git status clean);两树 style.min.css 用与 scripts/build_min.py 相同库 rcssmin 本地临时重建(导出树内,主仓 min 未动;min 上线由机制 C 统一);本地 http.server 8941(fix)/8942(base);Playwright 无痕(系统 Chrome headless)三档实测,判定逻辑全部自写,不采信实施方脚本与结论。

## 结论: PASS(四点复验口径全部达成;实施报告返工段数据经独立重测全部复现)

## 尺子验证行(§10.0)
- 判别力关(详下):同一把尺子在 base 上红、在返工上绿,数字与首轮审查 F1 逐位一致(24.5×15.1px),证明尺子有效。
- 探针自身三次修正均在正式测量前完成,不污染结论:①elementFromPoint 对视口外坐标恒返回 null(375 档卡高 951>视口 812,卡顶元素在视口外)→ 改为每元素单独 scrollIntoView 后测;②脚本 adj 块误用 DOMRect 的 .w/.h(DOMRect 只有 width/height,NaN 比较恒 false 造成假重叠 w:nan)→ 统一转换后重测,三档卡底与邻卡顶实际间隙均为 12px 无重叠;③ovHits(重叠区命中)查询须与 rects 同帧,放到滚动后会命中错位元素 → 移到滚动前重测 base,命中角标本尊。
- 页面渲染成功性由 measure 数据产出证明;JS 运行错误 pageerror=0(fix/base 两树),console.error 全为外部域(push2delay.eastmoney.com 行情轮询 27 条 / hm.baidu.com / 线上 R2 资源 fetchJSON failed)与本纯 CSS 改动无关。

## 要点 1: F1 消除 —— PASS
三档四元素(标题文字 .sig-title-text / 窗口切换按钮组 .sig-acc-window.sig-title-window / t0 角标 .card-time-badge / 最大化按钮 .sig-max-btn)两两交集 6 对全 False(含长文案态另 6 对),Playwright boundingClientRect 实测坐标:

| 档 | h3 padding-right(实测 computed) | 标题 rect | 按钮组 rect | 角标 rect | 角标↔按钮间隙 |
|---|---|---|---|---|---|
| 375-touch(hover:none=True) | 192px | x24,y-32.2,135×60(3行) | x28,y31.8,131×61.6(折3行) | x224.2,y-37.2,78.8×20.5 | 右缘303.0→按钮x309,6px |
| 768(hover:none=False) | 192px | x24,y246.1,331.1×20 | x28,y270.1,274.6×19.2(标题下一行) | x617.2,y241.1,78.8×20.5 | 右缘696.0→按钮x712,16px |
| 1280 | 185px | x664,y182.9,331.1×20 | x668,y206.9,274.6×19.2(第二行) | x1123.2,y176.9,82.8×20.5 | 右缘1206→按钮x1212,6px |

- 中心命中(elementFromPoint,每元素单独滚入视口后测):三档「角标/最大化按钮/按钮组容器/标题」中心全命中自身(self);**768 档窗口组 4 个切换按钮(10日~30日 x57.2 / 7日~30日 x123.6 / 3日~30日 x184.6 / 昨日~30日 x246.2,y 均 270.1 行)中心全命中自身** —— F1 的"挡点击"消除。
- 长文案态(⏳待20:35更新·12-10):角标宽 126.2(375:x176.8..303.0)/126.2(768:x569.8..696.0)/130.2(1280:x1075.8..1206.0),三档两两交集全 False,与按钮间隙 6/16/6px 保持。

## 要点 2: 返工未引入新回归 —— PASS
- 卡高/换行不遮其他元素:卡内容首行(.sig-day-row)与角标/按钮三档均无交集;sig-card 与下一卡(overfit-card)三档均无重叠(卡底 y1231.2/1075.9/1061.9 vs 邻卡顶 y1243.3/1087.9/1073.9,间隙均 12px)。卡高变化:375 889→951.4(+62.4,与实施自报+62 一致)、768 584.6→607.8(+23.2)。
- 768 档按钮组换行(base 同行 x367.1..641.7 → fix 下一行 x28..302.6,y270.1,与标题底 266.1 间隙 4px)属实施方声明的布局变化,可用性核验:4 按钮中心全命中自身、组行与角标(水平距离 314.6px)/内容首行均无交集,不破坏可用。
- 弹窗三档 open/close/reopen/Esc 全通(判定=无 hidden class + display:flex/none + rect=视口全尺寸 + .sig-max-content 5 子元素渲染)。

## 实施方「假阴性修正」独立判定: 正当
实施报告称终验首跑 modal_open=False 是 offsetParent 判定假阴性。我以完全独立的口径实测:三档 modal 打开瞬间同帧数据 display:'flex'、w×h=375×812/768×1024/1280×900(全屏)、position:'fixed'、**offsetParent=null 同时成立** —— fixed 元素按 DOM 规范 offsetParent 恒 null,而 modal 实际全屏可见,用 offsetParent 判可见必假阴性。该修正为修正脚本缺陷,非掩盖功能回归;修正后结论(三档弹窗全通)与我独立重测一致。

## 要点 3: 判别力关 —— PASS
同环境(min 重建后)base 树(f15ada848,h3 padding-right 实测 42px)复现 F1,再测返工消除:
- **768 档**:按钮组 x367.1..641.7/y258.5..277.7 vs 角标 x617.2..696.0/y253.1..273.6 → 重叠 **24.5×15.1px**(与首轮审查 F1 逐位一致);重叠区中心 elementFromPoint 命中 `span.card-time-badge.stale-mark`(角标本体,挡点击成立)。返工树同条件:无重叠。
- **375 档**:标题 x24..309 vs 角标 x224.2..303 → 重叠 **78.8×15.5px**,重叠中心命中角标;长文案态重叠扩大到 126.2×15.5。返工树同条件:无重叠。
- 1280 档 base 未跑(F1 首轮已证 1280 干净,base 与返工树形态同为第二行,非 F1 档)。
- 尺子能红(base 复现)能绿(返工消除),本次 PASS 具备判别力。

## 要点 4: 多副本同步 —— PASS
- 桌面 style.css:903 `.sig-card h3{padding-right:185px}` / 触屏≤640 块 :935 `192px` / 768 媒体块 :4128 `192px` —— 三副本实际在位且数值与 commit message 及实施报告一致;`.sig-card h3` 全 CSS 仅此三条,无其他规则冲突(.chart-card h3.sig-title-row 特异性更高但未定义 padding-right,实测 computed 三档 192/192/185 命中预期副本)。
- min:两树 style.min.css 用 build_min.py 同库 rcssmin 重建后实测,185px + 192px×2 + 让位右锚 right:50px/60px 全部进入 min 且生效(页面 computed 即证);主仓 style.min.css 未动(git status clean),上线由机制 C 统一重建。
- critical-css 双源机检(独立复跑 scripts/check-dual-src/check_dual_src_sync.py --site-dir):**PASS 77/77**,merge 不被阻断。

## 边界独立复核对账(§10.8,返工改动=h3 padding 单一变量)
独立推导边界 5 项:①三副本同步(已实测)②与 .chart-card h3.sig-title-row 特异性关系(实测 computed 命中,排除)③弹窗内 h3 是否受 .sig-card h3 波及(_sigMaxModalRenderBody 容器为 .rule-modal 无 sig-card 祖先,选择器不匹配,实测弹窗三档全通,排除)④卡高增长对邻卡/内容区影响(实测 12px 间隙,排除)⑤极端更长文案边界(观察项,不构成 finding,见滤项声明)。实施方返工段边界覆盖了①③④(换行/卡高/弹窗),差集=②⑤,②已实测排除,⑤按置信度过滤如下。

## 低分滤项声明
另 2 个 <80 分项已滤:①未来若出现比「⏳待20:35更新·12-10」(126.2/130.2px)更长的角标文案,375 档 h3 右界 171px 与角标左界(60% 卡宽 ellipsis 封顶约 210px 可达 x93)仍存在理论重叠带(25 分,未验证的未来文案形态,且 flex-wrap 换行保护在,现网已知文案最长即 130.2);②实施报告「按钮组由 1 行折为 3 行(内容区 131px)」的 375 档表述与实测 winbtns 高 61.6px 的对应关系未逐像素复核(50 分,布局可用性已由按钮中心命中+无交集实测覆盖)。

## 附:环境与恢复
- 临时树 /tmp/badge-recheck-fix(3b3081fc1)/tmp/badge-recheck-base(f15ada848),data 为指向主仓只读符号链接;脚本 /tmp/badge-recheck-verify.py;原始结果 /tmp/badge-recheck-{fix,base}-result.json。
- 两本地服务已停(8941/8942 端口验证 down);主仓零改动(全程只读,git status clean)。
DONE
