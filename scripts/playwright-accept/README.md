# scripts/playwright-accept/ — Playwright 前端验收脚手架

把「看图验收」变成「程序化断言」的通用工具。主控看不了图片,这里把所有验收证据
(console 报错、网络请求、DOM 断言、accessibility snapshot)变成文本,主控/ reviewer/
tester 可直接读。

纯工具,不碰 static-site/ 任何业务文件、不碰后端、不碰 app.js/lab.js。

## 目录索引(§23.5 塞入即归类)

| 文件 | 作用 |
|---|---|
| `accept.js` | 主入口:console 抓取 + 网络断言 + DOM 断言,输出 PASS/FAIL |
| `snapshot.js` | 辅助:输出页面 accessibility snapshot 文本结构 |
| `ticker-check.js` | 首页「全球盘面跑马灯」验收模板(占位断言,待上线回填) |
| `mem_probe.mjs` | 内存泄漏量化探针:三场景 JS heap 采样+CDP 强制 GC,GC 后仍单调涨=泄漏实锤(2026-08-23 P0③) |
| `news-debug-fetch.mjs` | 新闻看板线上 fetch 调试探针(marker/date 场景模拟) |
| `news-epoch-facts.mjs` | 新闻纪元硬化实证:本地新 app.min.js route 注入线上页,验首现/切 tab 往返/轮询更新/fetch 失败不消失(#12) |
| `news-lifecycle-facts.mjs` | 新闻看板复发症状实证(线上旧版):精确驱动轮询体与重建竞争做事实层断言 |
| `probe_heap_cdp.mjs` | CDP 精确 heap 曲线:Performance.getMetrics 每秒采 JSHeapUsedSize/DOM/监听器(new14 修复前后对比) |
| `probe_heap_explosion.mjs` | 内存暴涨曲线探针:修复前版本复现 R1,500ms 采样拿暴涨速率与构成证据 |
| `probe_sim_ls_dump.mjs` | sim 弹窗切 NEW14 后 dump 全部 localStorage,验证 sim 选择是否污染 lab 启动态 |
| `repro_fade_bugs.mjs` | fade 双 bug 复现探针 v2:Bug A 渲染风暴(longtask 计量)+ Bug B/C/D 跨弹窗模式读值 |
| `sim_modal_baseline_probe.js` | sim 弹窗默认态 A/B 探针:feat vs main 构建输出逐项 diff 一致=只动布局不动行为(§23.7,2026-08-24) |
| `t32-fade-mode-smoke.js` | T3-2「AI降亏·模式」下拉三处接入真实浏览器冒烟(UI 落点/联动/记忆) |
| `ticker-dead-closure-probe.js` | 死闭包轮询守卫根治自证:切 tab 重建≥2 次后旧闭包不再作用于已脱离 DOM 的 wrap |
| `ticker-rebuild-check.js` | 跑马灯「切 tab 重建后是否消失」实测坐实根因 |
| `verify_fade_mode_ttl.mjs` | 模式记忆 TTL 验收:18 小时滑动过期+四区域独立记忆体(T1-T4) |
| `verify_fade_mode_ui.mjs` | 模式下拉 UI 交互+性能专项验收(T3-1 修复批四件修复+硬指标) |
| `verify_sim_modal_fade_cb.js` | sim 弹窗「AI降亏过滤」总开关行为自验:feat vs main 默认态逐位一致+开关联动(2026-08-24 第4轮) |
| `verify_sim_modal_layout.js` | sim 弹窗顶部筛选条布局自验(2026-11-30 同步现行: 7 筛选块+1 费率块=8 块, 820px 内自动折行, 默认降亏=s06; ⚠️ 需完整 static-site/data + 本地 http.server, 只挂 CI 语法检查 `node --check`) |
| `kelly-layout-check.js` | 凯利参数区排版验收(2026-08-26 feat/kelly-longmode-layout):PC1280/平板768/手机375 三视口布局断言 + G档/开关/对比表/费率交互回归 |
| `kelly-overflow-probe.js` | 辅助:375px 全页横向溢出元素定位探针(基线对照用,定位超宽元素路径) |
| `lab_review_table_scroll_check.js` | lab 手机横溢出修复验收(feat/lab-review-table-scroll):三视口+参数区展开 docScrollWidth 断言 + AI 表格横滑/折叠交互/PC hover 气泡弹收;⚠️ kelly-overflow-probe 的 offender 榜会把关闭 details 子树 stale rect(如 table w=1616)排前、挤掉真凶(真凶=参数栏 [data-tip]::after visibility:hidden absolute 气泡),页面级溢出以 docScrollWidth 为准、元凶用二分隐藏法定位 |
| `xcount-consensus-smoke.js` | AI信号认可度计数口径(X/Y/W)渲染层冒烟(2026-08-27 feat/x-count-full-alignment):线上页 route 注入本地新 min,验 data-consensus 三段式格式/winner hover 显「{x}票·当日主推」/0 票显「0·非主推」/CONS_TIP 新文案;⚠️ 信号 cell 子元素带 data-no-pop,须对 cell 本身 dispatchEvent mouseover(onboarding 弹窗需先点 .onboarding-skip) |
| `sim-toggle-accept.js` | 首页模拟回测弹窗「价格口径」双档验收(2026-09-06 #91,feat/sim-price-toggle):双档按钮默认次日开盘/切当日→买卖价与汇总/峰值/曲线联动/计划买入时间列上下换行(上=信号日期下=实际买入)/首列「信号日期」/表头15=行15/独立键与 lab 键互不触碰/无 console 报错。⚠️ 对账样例 560210 需取消 AI降亏过滤+K=关(raw 全量人口);onboarding overlay 拦截点击须 evaluate+click |
| `verify_nav_lazy_consistency.mjs` | accum_nav_map 按 ETF 懒加载「前端同构对账机检(§5.4⑦ 强制)」(2026-09-17 feat/nav-lazy-loading):三场景——A block 全量放行 per-ETF(纯懒加载)/B block per-ETF 放行全量(全量 fallback)逐 cell 逐位一致;D 单 code 缺失注入(block 某 code 拆分文件→failed→`__gih_missing_px_`>0 且渲「— 缺价」,证三态门控「未载被吞」bug 未发生)。首页 sim/演进表复用同一 common 内核由 lab 路径覆盖 |
| `verify_bj50_intraday_degrade.mjs` | 北证50分时双加固验收(2026-09-30 feat 盘中注入minute_series+东财熔断+腾讯day/query备用腿):A EM mock 合法成功路径零变化/A2 腾讯腿/B 实时源全失败+快照带minute_series→画曲线非文字降级/C1 熔断短路(前触发+day兜底取数/C2 偶发失败不误熔断;⚠️ 需本地起 http.server serve worktree static-site 且 data 目录可访问,route 拦截外部源 |
| `cal_render_regression.mjs` | 情绪日历「旧版 vs 新版」渲染逐位一致回归 + 点日期弹当天明细(2026-09-30 feat 情绪日历加维度说明):双视口(1280/375)断言 D3 日期集合+格子文本+sig+idx+val 逐位一致证明「只增不改」、D5/D6 点日期弹明细、M 系列移动端点击目标/字号;⚠️ 前置依赖=需同时起 8133(新版)/ 8134(旧版)两个本地服务器,单跑必失败 |
| `accept_console_clean.mjs` | console 洁净度哨兵(#133 复发防线,2026-10-03 加严并挂 main-merge.sh 7.7 发版验收):判 0 CSP 违规 + 0 pageerror;退出码 0=PASS/1=FAIL(违规,发版阻断)/2=UNREACHABLE(路由加载失败未能校验,放行+醒目提示)以与「检测到违规」区分;⚠️ 打线上真实 URL,约 1 分钟;`SKIP_CONSOLE_CLEAN=1` 只在 main-merge 逃生,本脚本本身无逃生钩;2026-10-27 起默认用真实 Chrome UA 访问:Playwright 默认 UA 含 HeadlessChrome 字样会被 Cloudflare 判为机器人 → 踢到挑战页 → 挑战页自身 fetch('data:,') 触发它自己的 CSP 违规 ⇒ 哨兵误报 FAIL(实测默认 UA 4 条违规/13 次挑战,真实 UA 0 条/3 次)。可用 `SENTINEL_UA` 环境变量覆盖;把它改回 HeadlessChrome UA 可复现原误报,用于验证「检测没被弄瞎」。**2026-10-27 可归因化**:每条 CSP 消息记来源 location + 完整文本,按 location 分组计数。**2026-10-27 第 3 轮改成按「策略归属」判**:拿 `page.goto` 主文档响应头的 `content-security-policy` + `content-security-policy-report-only` 原文,把消息里引用的 directive 与我们的策略逐 token 比——等于我们的策略 ⇒ FAIL(`our-policy-violated`);外来注入策略(如 CF jsd 的 `connect-src 'none'`)⇒ `INFO noise` 不阻断(仍打印可见);拿不到我们的策略 ⇒ fail-closed 判 FAIL(`our-policy-unverifiable`)。**不能按 location 归因**:实测外部脚本发起的违规 location 报的是脚本 URL(如 `/app.min.js`,正是我们自己的 bundle),按 location 判会把真违规当噪音=闸门变瞎。另有:第三方 origin / `about:srcdoc` / `data:` / 挑战侧同源 document / 4xx 页不论策略文本一律 INFO;加挑战页识别(`cf-mitigated` 头 / 挑战标题)→ UNREACHABLE,并记录+断言 `page.goto` 的 HTTP 状态码;导航落地 URL 不是我们的 document(跨 origin / 同源异路径)也判 UNREACHABLE(2026-10-27 堵「跳转到别处仍静默 exit 0」)。归类规则见 `console_attribution.mjs`(纯函数,单测 `console_attribution.test.mjs`)。2026-10-27 #319 补:文档策略**全文打印不截断**(带字数,旧版截 400 字把 `connect-src` 白名单截掉);补 Chrome 141 的**内联脚本(单引号无冒号)/ eval(冒号后名字)**两种真实报文方言,不再落 unknown。**2026-10-28 拆双同名头(治 58 条假违规)**:HTTP 允许同名 CSP 头重复投递,而 Playwright 把同名头**用 `\n` 拼成一串**(本机实验实证)——线上实测 1319 字 = 我们 907 + 换行 1 + Cloudflare Script Monitor(Page Shield)注入的 report-only 411;旧版只按 `;` 切 directive ⇒ 注入策略的 `connect-src 'none'` 被并进「我们的策略」表 ⇒ 57 条外来违规判 `our-policy-violated` + 1 条 location 空的 ⇒ 白阻发版。现在:①先按 `\n`/`,` 切成独立策略(`splitPolicies`,逗号切分逐段校验、切错退回不切并打日志) ②带 `report-uri`/`report-to` 且报告目标非本站(尤其 `csp-reporting.cloudflare.com` / `cdn-cgi/script_monitor`)⇒ 判第三方、排除出 ours 并打印(`isThirdPartyPolicy`) ③策略比对提到「未知 location ⇒ fail-closed」之前。**红线不变**:真踩我们白名单仍 FAIL;拿不到策略/抽不出可核验 directive 仍 fail-closed |
| `console_attribution.mjs` | 哨兵归因纯函数模块(2026-10-27,零依赖不 import playwright):location 归类 / 挑战页识别 / 路由结果判定 / CSP 与 pageerror 归因 / **策略归属比对(`extractViolatedDirective` + `parsePolicyDirectives` + `compareDirectiveToOurPolicy` 三态 ours·foreign·unknown)** / **`splitPolicies`(同名头 `\n` + CSP 逗号多策略切分,切错退回不切)** / **`isThirdPartyPolicy`(带 report-uri/report-to 且报告目标非本站 ⇒ 第三方注入策略,排除出 ours)** / 按 location 分组计数 / 退出码决策。独立成模块是为了能离线单测 + 变异判别力验证 |
| `console_attribution.test.mjs` | 上者的自动化测试(node 内置 test runner):`node --test scripts/playwright-accept/console_attribution.test.mjs`,覆盖「我们的 document→FAIL / 第三方·srcdoc→INFO / 挑战页→UNREACHABLE / 4xx→加载失败 / 退出码优先级 / 导航落地跨 origin·同源异路径→UNREACHABLE / **E7–E10 策略归属(我们策略⇒FAIL·含 app.min.js 脚本 URL / 外来策略⇒INFO / 拿不到策略⇒fail-closed / 第三方恒 INFO)** / **E2–E3 Chrome 141 内联脚本·eval 方言(真实原文取自 /tmp/probe-csp2/out.log)** / **E13–E17 双同名头 1319 字真实样本(907+1+411 切成 2 条 + 第三方排除 + 外来注入两方言 INFO + 真踩我们白名单仍 FAIL + location 空两分支)**」+ 归一化与边界(共 32 例) |

| `accept_fund_score_stale_guard_20261225.mjs` | 场外基金评分「兜底陈旧护栏」验收(2026-12-25 #439):拦截 `/api/auth/me` 伪造登录+fund_score 特权、`/api/fund_score` 制造失败,桩基金行驱动 8 用例——A 兜底 date=8 天前→列表红条+工具栏红字+弹窗红字;B date=7 天(边界)不警示;C date=今天不误伤;D API 正常零警示且零兜底请求;E date 缺失不警示不崩溃;F R2 直链全失败→第三级 CF `./data` 旧 date 出警示;G 筛选器降级(api 正常→筛条件→`/api/fund_screener` 500→降级)后**工具栏日期/红字与统计条一致**(§22 三展示位);H 四皮肤(浅色/dark/redgold/morandi)红条与日期红字 computed 对比度 ≥4.5:1。⚠️ 需本地起 `python3 -m http.server 8124 -d static-site`,脚本用工作区 app.js/style.css/purpose-notes.js 顶替 `*.min.*`(免先 build_min 才能验) |
| `accept_stale_guard_batch2_20261226.mjs` | 前端同模式陈旧护栏二批验收(2026-12-26 #442,复用 #439 判定/样式/阈值单一源 common.js `_TDS_STALE_DAYS`):六组+helper 边界——①场内ETF评分(app 基金评分 tab)14天→红条+工具栏红字/13天边界不警示/今天不警示/date 缺失 fail-safe(F2:阈值 13 因 payload date 是生成日 T-1 实测口径);①b**返修F1** ETF评分详情弹窗「评分列表新鲜+3月长历史末日13天」→默认30日无红条、切3月后区块红条+走势图正常;②lab AI评分同数据源另一页同四例;③公募报告期 121天→红条/120天边界/87天线上正常态/缺失 fail-safe;④ETF走势图(app 模拟交易 pin 弹窗)末日13天→红条/12天边界/今天/末日缺失;⑤凯利快照索引 d=3天→红条/2天边界/今天/缺失 + lab 实操步骤走势弹窗共用 helper 出红条;另含筛选重渲后红条仍恰好 1 条(重入幂等)+ helper 输入域 6 例(ISO 时间串/溢出日期/空值/未来日期/空 ohlc/乱序取最大)。对比度探针固化 4 组选择器=ETF评分红条+红字、lab红条+红字、走势红条、凯利红条,四皮肤 computed 均 ≥4.5:1(D3)。⚠️ 需本地起 `python3 -m http.server 8124 -d static-site`,脚本用工作区 app.js/lab.js/common.js/style.css/lab.css/purpose-notes.js 顶替 `*.min.*`(免先 build_min 才能验) |
> 新增脚本在此索引追加一行。(2026-08-26 补登历史 16 个一次性/专项探针;small-items-batch 六件验收为内联临时断言未落脚本文件,无新增行)
> ⚠️ 已废弃(2026-12-13):`at_overfit144_acc.mjs` / `at_overfit144_before.mjs` / `at_overfit144_final2.mjs` —— overfitCard 已做闭包状态拆分(0b4cb1ae6,initState 注入缝),这批 #144 探针引用的模块级符号 `_overfitState`/`_ovAccEl`/`_ovRiskEl` 已不存在,运行必失败;文件保留仅作历史参考,勿在新验收中引用,新验收走 app.js 的 `_appendOverfitCard` initState 注入缝。

## 安装

```bash
cd /Users/linhuichen/code/trade/scripts/playwright-accept
npm init -y
npm i playwright
npx playwright install chromium   # 下载 Chromium(首次)
```

> 若项目其他目录已有 node_modules/playwright 可复用,不必重复下载。首次 `npx playwright
> install chromium` 需联网下载浏览器;网络被墙时设 `PLAYWRIGHT_DOWNLOAD_HOST` 镜像
> (如 `https://npmmirror.com/mirrors/playwright/`)重试。

## 用法

### accept.js(主入口)

```bash
# 本地静态站(先起服)
python3 -m http.server 8000 -d /Users/linhuichen/code/trade/static-site

node accept.js http://localhost:8000 \
  --expect-request news_digest.json \
  --assert '#app|exists'

# 线上三站任选
node accept.js https://ss.fx8.store \
  --expect-request news_digest.json \
  --block-on-error
```

选项:
- `--expect-request <子串>` 断言某请求发出且 HTTP 200(可多次)
- `--expect-request-missing <子串>` 断言某请求未发出(验证降级后旧源已停)
- `--block <子串>` 屏蔽匹配请求,模拟源故障,验证降级(可多次)
- `--assert <选择器|期望>` DOM 断言,期望值:`text=xxx` / `exists` / `attr=key=value` / `count=N`
- `--assert-file <路径>` 从文件读断言列表(每行一条)
- `--block-on-error` 有 error 级 console 或 pageerror 时 exit 1
- `--wait <ms>` 加载后额外等待毫秒(给前端渲染/网络留时间)

退出码:0=全 PASS;1=有 FAIL / error 级 console(开启 --block-on-error)/ 参数错误。

### snapshot.js(辅助)

```bash
node snapshot.js http://localhost:8000 --wait 2000
# 输出页面 accessibility 树文本(role/name 层级),主控直接读页面结构
```

### ticker-check.js(跑马灯模板)

```bash
# 正常跑(断言 8 品种 + 布局滚动 + 主源发出)
node ticker-check.js http://localhost:8000

# 屏蔽东财主源验证降级
node ticker-check.js http://localhost:8000 --block push2delay.eastmoney.com
```

> 选择器已按 2026-08-17 实测回填:.global-ticker 容器 / .gt-scroll 滚动条(一行超宽即滚动)/
> .gt-name 品种(无缝滚动复制2份 → 16 节点,唯一品种 8)/ 主源 push2delay.eastmoney.com。
> 降级模式当前预期 FAIL = 跑马灯备源兜底尚未就位(block 东财后 8 品种无备源请求 + 页面
> error),为真实验收发现,待跑马灯实施 agent 回填备源子串后转 PASS。

### kelly-layout-check.js(凯利参数区排版验收,2026-08-26)

```bash
# 先起本地静态站(worktree 或主树, 需 data/ 数据软链在位)
python3 -m http.server 8803 -d /Users/linhuichen/code/trade/static-site
# 三视口(PC1280/平板768/手机375)布局断言 + 交互回归(G档持久化/gih开关/对比表开合/费率预设/AI降亏总开关)
node kelly-layout-check.js http://localhost:8803
```

> 断言口径:DOM 顺序 fee→gih→过滤区 / topgrid 两列结构 / PC 同行+过滤区独占行 / 窄屏堆叠 /
> 参数区无横向溢出(全页 scrollWidth 溢出=AI 报告折叠区表格存量问题, 基线探针对照见下)。
> 截图存同目录 `kelly-layout-*.png`。退出码非 0 = 有 FAIL。

### kelly-overflow-probe.js(横向溢出元素定位探针)

```bash
node kelly-overflow-probe.js http://localhost:8803   # 可换任意端口/基线 URL 对照
# 输出: innerWidth/docScrollWidth + 前 14 个超宽元素(path/width/right/text)
```

> 用途:验证「溢出是否本次引入」——新分支与 main 基线各跑一遍比对 offender 清单是否一致。

### accept_console_clean.mjs(console 洁净度哨兵,可归因版 2026-10-27)

```bash
# 线上(与 main-merge.sh 7.7 同一条命令; worktree 里没有 node_modules 时用 NODE_PATH 指到主树)
NODE_PATH=/Users/linhuichen/code/trade/scripts/playwright-accept/node_modules \
  BASE_URL=https://ss.fx8.store node scripts/playwright-accept/accept_console_clean.mjs

# 归因规则的自动化测试(不需要浏览器/网络)
node --test scripts/playwright-accept/console_attribution.test.mjs
```

退出码契约(与 2026-10-03 版**逐字不变**,main-merge.sh 7.7 依赖它):
`0` 洁净 / `1` 有真违规(阻断) / `2` 不可达或命中挑战页(放行+醒目提示),违规优先于不可达。
「不可达」含三种原因:路由加载失败(`goto-error`/`http-status`)、命中挑战页(`challenge`)、
**导航落地不是我们的 document**(`origin-mismatch` 跨 origin / `path-mismatch` 同源异路径,
2026-10-27 补:旧版这种情况会静默判 OK ⇒ 三个路由全"通过" ⇒ exit 0,等于没校验却报洁净)。

输出怎么读:
- `路由 #xxx: HTTP <状态码> OK|UNREACHABLE 原因=<reason>  我们策略=<N>条|无(fail-closed)  排除第三方注入策略=<N>条` —— hash 同文档跳转没有新响应,显 `(same-document)` 并沿用上一个路由的策略;挑战页显 `原因=challenge` 并带 `cf-mitigated` 头值。`排除第三方注入策略` 只在真的识别到注入策略时出现(2026-10-28)。
- `我们文档策略(<N> 字): <原文>` —— 本次从主文档响应头抓到的 CSP 策略(enforce + report-only,排障时先看这行:它决定了「算我们」还是「算外来」)。**全文打印、不截断**(2026-10-27 #319:线上策略 907 字,旧版截到 400 字正好把 `connect-src` 白名单截掉,排障最需要的那段看不见);前面的「N 字」便于对账「是否全打」。2026-10-28 起同名头拼接串会先切成多条策略,所以这里可能连着打出多条(每条各一行)。
- `第三方注入策略(排除, <N> 字): <原文>` —— 被识别为外来注入、不计入 ours 的策略原文(如 CF Script Monitor 的 `connect-src 'none'` + `report-to`)。**只是排除出比对,不吞掉**,照旧全文打印。
- `归因分组(按 location):` —— 每条 CSP/pageerror 按「来源 location + 判定 + 原因」分组计数:`count`=累计条数(浏览器每报一次记 1),`唯一文本`=同一完整文本去重后的条数;每组最多 3 条全量样例(不截断)。原因 `our-policy-violated`=我们自己的策略被违反;`foreign-policy(注入/挑战侧)`=外来策略;`our-policy-unverifiable`=拿不到我们的策略,按 fail-closed 判 FAIL。
- `INFO noise: <url> × N` —— 降级为噪音的记录(第三方 origin / `about:srcdoc` / `data:` / 挑战侧同源 document / 4xx 页 / 外来策略)。**噪音只是不计 FAIL,不会吞掉**,照旧打印。
- 空/无法解析 location 的浏览器自产消息:若当时正在校验的路由加载正常 ⇒ 仍算我们的 FAIL(避免把真违规弄瞎);挑战/失败路由 ⇒ INFO。

已知取舍(诚实标注):`about:srcdoc` / `about:blank` / `data:` / `blob:` 这类**继承父 document 策略**的 frame,Playwright 的 `ConsoleMessage` 不暴露所属 Frame ⇒ 拿不到父 document,一律保守降级 INFO。代价:万一我们自己页面的 srcdoc iframe 触发 CSP 违规会被当噪音;目前站点无 srcdoc 用法(`grep -rn srcdoc static-site/ --include=*.js --include=*.html` 零命中),风险可接受。若将来引入 srcdoc,需要改成按 frame 追踪。
另一条已知取舍(诚实标注,2026-10-27 第 3 轮改写):**按「被违反的策略文本是不是我们文档自己的」判归属**,不再按 location 路径判(实测外部脚本发起的违规 location 报的是脚本 URL,`/app.min.js` 这类正是我们自己的 bundle,按路径判必把真违规当噪音)。残余代价两条:①**text 撞车**:若 CF 注入的策略里某条 directive 的文本与我们的**完全相同**(例如两边都是 `default-src 'self'`),单看消息文本分辨不出来 ⇒ 判 `ours`(FAIL)。方向是「宁可假红不假绿」,可接受;②**同名 directive 缺失即判 foreign**:我们策略里没有某个 directive 时,引用该 directive 的消息判外来(理论依据:Chromium 引用的就是策略原文,我们没写这条就不可能是我们的原文;缺 `connect-src` 由 `default-src` 兜底时,Chromium 引的是 `default-src`,仍能命中)。
**`enforce` 与 `report-only` 都算违规源**(两条头都收、都参与比对):report-only 的越权同样说明「页面确实在请求策略不允许的东西」,只是浏览器没硬拦;对我们自己声明的策略来说,report-only 越权是**该修的真问题**,所以不降级。2026-10-27 13:35 那批 `connect-src 'none'` 噪音之所以判 INFO,靠的是「值不等于我们声明的策略」,不是靠 report-only 标志。
- **CF 注入策略的识别（2026-10-28 更新：原来那条「有边界」已被真实形态钉死并治掉）**：原边界是「如果 CF 把注入策略塞进我们同一个策略头就分不清」。2026-10-28 00:34 实测真实形态 = **两条同名 `Content-Security-Policy-Report-Only` 头**(Playwright 用 `\n` 拼成一串,1319 = 907 + 1 + 411),不是同一个头值里写两条规则。现在 `splitPolicies` 先切策略、`isThirdPartyPolicy` 按「带 `report-uri`/`report-to` 且报告目标非本站」把注入策略排除出 ours,这类误拦消除。**残余边界(诚实标注)**:若将来注入方把两条策略塞进**同一个头值**、且用 `;` 连(非标准:那是 directive 分隔符,语义上无法区分),仍会被当成我们的 ⇒ 仍属**多报(误拦)**、不会漏报,方向安全。另:排除判据依赖「我们自己的策略从不声明 `report-uri`/`report-to`」(2026-10-28 已核线上两条头);若将来我们自己加了报告指令,必须同步改 `isThirdPartyPolicy`。

## 派单模板句(给 reviewer/tester 派单 prompt 复制)

> 用 Playwright 验收脚手架跑前端验收:`node /Users/linhuichen/code/trade/scripts/playwright-accept/accept.js <URL> --expect-request <关键请求子串> --block-on-error`。要点:①URL 本地静态站(先 `python3 -m http.server 8000 -d /Users/linhuichen/code/trade/static-site`)或线上三站(ss.fx8.store / sss.sugas.site / s.sugas.site);②`--expect-request` 断言数据请求发出且 200;③`--block <主源子串>` 屏蔽主源验降级到备源;④`--assert '选择器|期望'` 断言 DOM;⑤`--block-on-error` 使 error 级 console 直接 FAIL;⑥看页面结构用 `node .../snapshot.js <URL>`。

## 参考与致敬

- 基于开源库 [Playwright](https://playwright.dev)(Node.js API,headless Chromium 驱动
  浏览器执行 console 抓取/网络拦截/DOM 断言/accessibility snapshot)。MIT 协议。
