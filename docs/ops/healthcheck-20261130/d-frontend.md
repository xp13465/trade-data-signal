# 域 D 体检报告:前端性能与线上(2026-11-30)

- 体检时点:2026-11-30 08:03-08:16(北京时间),数据最新交易日 2026-11-27
- 口径:全部只读;线上 curl 用浏览器 UA(AE 明确给 gzip/br),禁 -v/-i;移动端用 Playwright Chromium 390x844 模拟,无网络限速
- 残留后台任务:无(burkfu62s 慢速 git numstat 已 kill,exit 144;三个 Playwright 探针与两个 console 哨兵均已自然结束,pgrep 已核对)
- 结论:P0 = 0 条;P1 = 2 条;P2 = 3 条;P3 = 5 条

## 一、问题清单

### P1-1 s.sugas.site 全站文本资源零压缩,首屏壳 1.72MB(ss 0.49MB),移动端单次多传 1.16MB
- 现象:第三备站 s.sugas.site(帽子云 MaoziYun/3.18.0)对 HTML/JS/CSS 一律不回 Content-Encoding,即使请求头给全 `gzip, deflate, br, zstd`。
- 证据(命令 + 数字):
  - `curl -H "Accept-Encoding: gzip, deflate, br, zstd" https://s.sugas.site/app.min.js` → `http=200 bytes=1,107,425`,`Content-Length: 1107425`,无 `Content-Encoding`、无 `Vary`。
  - 同资源 ss.fx8.store 给 `br` → `content-encoding: br`,335,131 B(gzip 347,412 B)。
  - 9 个首屏资源(index/app.min.js/common.min.js/style.min.css/lab.min.css/i18n.js/purpose-notes.min.js/qr.js/inline-init.js)gzip 口径合计:s = 1,721,060 B(1,680.7KB)vs ss = 496,765 B(485.1KB),s 多 1,224,295 B,3.46 倍。
  - 移动端 390x844 实测首屏(s 站):39 请求 / 2,716,952 B / 0 请求失败 / 0 个 4xx-5xx / 0 pageerror;ss 站:41 请求 / 1,558,099 B / 0 失败 / 0 pageerror。s 的跨域数据(t=0)未计入 transferSize,实际字节更高。
  - LCP(3 次,无网络限速):ss = 3960/4400/3808ms(中位 3960);s = 3932/6956/4368ms(中位 4368,最高 6956)。字节差确定,LCP 中位差约 0.4s 且抖动大,不据此单点下结论。
- 影响:凡走 s 域名的用户(README 列为在线入口之一),首屏壳多下 1.22MB;弱网/移动流量下加载时间和数据成本显著上升,首次访问尤甚。
- 根因(三层证据):
  - `server: MaoziYun/3.18.0`,9/9 首屏资源无 `Content-Encoding`(本次实测);
  - `docs/ops/s-site-compression-plan-20261025.md` 已于 2026-10-25 定位同一根因(帽子云静态托管不开内容编码,不是 CF 开关问题),并给出方案;36 天后(今天)线上实测仍未变;
  - `README.md:33` 与 `docs/agent-quickstart.md:206` 记录 s 为 MaoziYun 备站(300MB 总大小限制)。
- 建议修法(按收益/风险排序,完整三选一):
  1. 向帽子云申请对 text/html、text/css、application/javascript 开 gzip/brotli 并补 `Vary: Accept-Encoding`(零代码,满收益);
  2. 若拒绝:按 10-25 报告方案 E 做客户端 `.gz + DecompressionStream`(仓库已有同机制跑数据 JSON 的先例),分三期:先 app.min.js(-44.8% 首屏)、再全部首屏 JS(-50.9%)、最后 CSS(-69.8%);
  3. 若允许改 s 定位:CF 前置(满收益 465-482KB),但会失去“独立于 CF 的第三家备站”属性,需先小号验证。
- 实现预期(可观测 X→Y):s 的 9 资源合计 1,721,060 B → ≤500KB;移动端首屏 2,716,952 B → ≤1.6MB;LCP 三次中位 4368ms → 接近 ss 的 3960ms;任何方案的响应头必须出现 `Content-Encoding` 且 `Vary` 含 `Accept-Encoding`。
- 证据用例(实现前写定):
  1. 对 s 跑上述 9 资源 curl 脚本,断言每条 `content-encoding` 非空、合计 ≤500KB;
  2. 重跑 `/tmp/d-mobile-probe.mjs`(PROBE_URL=https://s.sugas.site/),断言 totalTransfer ≤1.7MB、0 失败;
  3. 重跑 s 站 console 哨兵 `BASE_URL=https://s.sugas.site node scripts/playwright-accept/accept_console_clean.mjs`,断言 exit=0、CSP=0、pageerror=0。

### P1-2 #327 前端错误日报 30 天 0 次成功,pageerror 生产监控实为盲区
- 现象:云上 schedule_monitor 每日 23:25 窗口调 `scripts/check_fe_err_stats.py`,但自 2026-10-31 上线起从未成功:前 20 天代码报错,后 10 天缺密码直接跳过;告警台账 0 条 fe-err 记录。
- 证据(命令 + 数字):
  - 云上 `/home/ubuntu/code/trade-data/data/logs/schedule_monitor_launchd.log`:
    - `grep -c "NOW_STR.*not defined"` = 20(首条 2026-10-31 23:15 前后);
    - `grep -c "未配置 ERR_STATS_ADMIN_PWD"` = 10(2026-11-20 23:30 至 2026-11-29 23:30,每天一条);
    - `grep -cE "今日零错误|当日最高 count"` = 0(从无成功读取);
    - 合计 30 天 = 20 + 10,无一天成功。
  - 云上 `.env` 中 `^(ERR_STATS_ADMIN_PWD|FEEDBACK_ADMIN_PASSWORD)=` 匹配数 = 0;systemd unit `EnvironmentFile=/home/ubuntu/code/trade-data/.env`,`systemctl show -p Environment` 只有 GIT_REPO/REPO/MAIN_REPO/PATH。
  - 云上 `data/alerts/alert_ledger.jsonl` 中 `grep -c "fe-err"` = 0。
  - `/api/err/stats` 无鉴权 GET → 401 `{"detail":"未鉴权（需 X-Admin-Pwd 或登录态）"}`,说明接口在线、只缺口令。
  - 前端埋点确实在发:`static-site/inline-init.js:85 SAMPLE_RATE=0.01`,`:148 Math.random()>=SAMPLE_RATE return`,即 1% 采样;worker `worker/err_report.js` 负责 KV 计数 + R2 样本,阈值 20(`scripts/check_fe_err_stats.py`)。
- 影响:2026-10-31 至今(30 天)生产环境 JS 崩溃/pageerror 无日报、无告警,只能靠发版时 console 哨兵(main-merge 7.7)覆盖线上主链路;即使真有高频前端错误也不会有人收到告警。
- 根因:
  1. 10-31~11-19:`schedule_monitor.sh:5254` 的 fe-err 代码块引用了未定义的 `NOW_STR`,每天抛异常被外层 `[warn] ... 不阻塞` 吞掉(该变量在后续 commit 已补 `schedule_monitor.sh:104`,11-20 起不再报这条);
  2. 11-20 起:云上 `.env` 未配置 `ERR_STATS_ADMIN_PWD`/`FEEDBACK_ADMIN_PASSWORD`,`check_fe_err_stats.py` 走“未配置→跳过本轮→return 0”路径;
  3. 设计缺口:跳过/连续失败均返回 0,没有“连续 N 天未成功”的告警,于是静默 30 天。
- 建议修法(完整):
  1. 云上 `.env` 增加 `ERR_STATS_ADMIN_PWD=<与 worker FEEDBACK_ADMIN_PASSWORD 相同的值>`,重载后次日在 23:35 前核对日志出现“今日零错误样本”或“当日最高 count=...”;
  2. 加“连续跳过/失败≥2 天”的 warning(`schedule_monitor.sh` 在跳过分支发一次 alert,或写状态文件由下一轮判定),防再次静默;
  3. 把 fe-err 统计纳入体检口径:体检时先看“最近成功日期”,而不是只看台账有没有行(台账无行可能是没触发,也可能是没运行)。
- 实现预期(可观测 X→Y):每日 23:25 日志从“未配置...跳过” → 出现 stats 结果行;台账从 0 行 → 命中阈值时出现 `fe-err|<md5>|<count>|<date>`;连续跳过告警从无 → 有。
- 证据用例(实现前写定):
  1. 次日云上 `grep "fe-err" data/logs/schedule_monitor_launchd.log | tail -3`,断言包含 `今日零错误样本` 或 `当日最高 count=`;
  2. 云上 `grep -c "fe-err" data/alerts/alert_ledger.jsonl`,若当日有超阈值错误则 ≥1;
  3. 人工 `python3 scripts/check_fe_err_stats.py --dry-run 1`,断言能拉到 stats 并打印 top 错误(不真发)。

### P2-1 首页首屏先下 340KB echarts(占移动端首屏 21.8%),且 renderTab 入口无条件触发
- 现象:首页(overview)在首屏就下载 `/vendor/echarts.min.js`,尽管站点其余温度计图已改 lite SVG。
- 证据:
  - 移动端探针首页资源排行: `/vendor/echarts.min.js?v=20261125-a668` = 339,955 B / 耗时 622ms,占 1,558,099 B 的 21.8%;
  - `static-site/app.js:12044` `renderTab()` 入口无条件 `loadEcharts();`(fire-and-forget);
  - `static-site/app.js:17739` `renderOverview()` 在渲染指数 sparkline 网格前 `await loadEcharts();`。
  - `static-site/index.html:341-342` 注释称“不再预加载,P2-5 省 615KB”,但实际因 renderTab 入口触发,首屏仍会请求。
- 影响:移动端首屏多 340KB(压后)即 1MB 未压缩 JS 的解析/执行,是首屏 LCP 3.8-4.4s 的可量化组成部分之一;流量成本增加 22%。
- 建议修法:
  1. 把 `loadEcharts()` 从 `renderTab()` 入口移到真正的 `await` 点(renderOverview 内 sparkline 渲染前),并延迟到首屏 KPI 文本渲染后再加载(`requestIdleCallback`/`setTimeout` 门控);
  2. 或把 sparkline 改为已有的 lite SVG 渲染(与恐贪/情绪分/跨市场同机制),彻底去掉 echarts 依赖;
  3. 保留 echarts 仅给 KPI 弹窗/其它 tab 按需加载。
- 实现预期:首页首屏 transfer 1,558,099 B → ≤1,218,000 B(-21.8%);echarts 请求不出现在 LCP 前的关键路径;sparkline/图表仍正常。
- 证据用例:重跑移动端探针,断言 top 资源无 echarts 或 echarts 的 startTime > LCP;断言 totalTransfer ≤1.22MB、0 pageerror、0 失败;抽查 sparkline DOM 仍存在。

### P2-2 ssd 最后一级兜底零遥测,降级触发频次不可量化
- 现象:`#326` 三级兜底(主站 /data → 主站 /r2 → ssd)只有在失败路径打 `console.warn`,并把“ssd 优先”记在内存变量 `window._tdsSsdPreferredUntil`(90s),没有任何计数/上报;生产上到底有多少用户触发过 ssd 未知。
- 证据:
  - `static-site/app.js:10217`、`:10232` 只设置内存变量;`:10209` 仅 `console.warn("[fetchJSON] 失败阶梯 ...")`;grep 全站无 ssd 计数/beacon;
  - 降级演练(本次实跑):在 s.sugas.site 用 Playwright 拦截 `**://ss.fx8.store/**`,结果 blocked=14、failed=14,ssd 请求全部 200(已列 8 条:boot/overview/nextday_plan/latest_posrating/intraday_snapshot/public_fund_summary/news_digest/kelly_mode_s06_state),页面正文 14,193 字符、KPI 卡片存在,说明兜底链路可用;
  - ssd `access-control-allow-origin: *`、`content-type: application/json`、gzip 生效(boot 168,971 B / t2026 3,947,845 B)。
- 影响:无法回答“主站/主站 R2 代理是否经常挂”“ssd 兜底每天多少次”“哪些文件最常走兜底”;主站故障只能靠服务端 R2 告警间接发现(11-29 21:45 确有一条 r2_unreachable,22:00 恢复,归域 A/B 不展开)。
- 建议修法:在 ssd 腿成功/失败处复用 #327 的上报通道(先修 P1-2),加 `event: "ssd-fallback"` + 文件名 + 站点 + build_id 的 1% 采样计数;或单独 `/api/err` 计数键。
- 实现预期:云上每日 stats 能看到 ssd-fallback 计数(0 到 N),超过阈值(如日活 1%)告警。
- 证据用例:用本次降级演练脚本拦 ss 域,断言上报请求出现在 /api/err(或 stats 键);正常访问时计数为 0。

### P2-3 分片失败回退全量 trades:单文件原始 95,002,864 B,移动端最坏多下约 95MB
- 现象:首页模拟弹窗/lab 凯利区分片加载失败时回退全量 `signal_kelly_trades.json`/`signal_kelly_trades_sdc.json`;线上该文件原始 95,002,864 B。
- 证据:
  - `curl -r 0-0 https://ss.fx8.store/data/signal_kelly_trades.json` → `http=200` `content-length: 95,002,864`(该 Worker 忽略 Range,实际回传整文件;本次只读探测已记录,勿重复);
  - `static-site/app.js:3988` “兜底全量加载(老路径 signal_kelly_trades.json 仍在, 分片任一步失败即走此路)”;
  - `static-site/lab.js:8770` 日志“回退全量 ...(约69MB)”,`:8813` 近 1 年两片重试仍失败也回退全量;
  - 本地同名 .gz 14.3MB,说明压缩后仍有约 14-15MB。
- 影响:弱网/移动端一旦分片链路失败,回退全量会拉 95MB 原始(压缩后 14-15MB)且每腿 60s 预算,用户可能长时间白屏;对流量敏感用户是实质风险。
- 建议修法:
  1. 回退改为“按年重试 + 只回退当前所选范围所需年份”,不全量;
  2. 移动端/小屏回退上限(如最近 3 年)并显式标注“历史已截断”;
  3. 或恢复 `.gz` 预压缩回退(代码已支持 DecompressionStream,当前 `app.js:10044 tryGz=false` 全局关闭),把 95MB 降到 14MB。
- 实现预期:分片失败场景最坏下载从 95MB 原始降到 ≤20MB 原始(3 年)或 14MB(gz);页面必须显式标注降级范围,不静默丢年。
- 证据用例:Playwright 拦截 `*_parts/*` 使分片失败,记录回退 URL 与 transferSize,断言 ≤目标值且页面有降级标注。

### P3-1 引导数据 JSON 全程 no-store,TTFB 0.78-0.83s;收盘后没有边缘缓存
- 证据:overview.json TTFB 三次 0.817/0.826/0.819s;boot.json 0.786/0.785/0.801s;响应 `cache-control: no-store, max-age=0`;静态资源 index HIT 0.52s、8/8 资源 HIT。
- 根因:`worker/headers.js` 规则 2.5/引导 contract 明确 no-store(盘中防旧值),设计选择而非 bug。
- 建议(需用户拍板,涉及新鲜度契约):收盘后(如 18:30-次日 08:30)与周末对 boot/overview 用 max-age=60-300 + 部署 purge,盘中保持 no-store。预期收盘后 TTFB 0.8s → 0.1s 级;证据:连续两次 curl 第二次 TTFB <0.2s 且数据日期不变。风险:与 §22 新鲜度口径冲突,必须显式声明窗口。

### P3-2 无扩展名导航页未纳入 HTML 缓存规则,首访 MISS / private no-cache
- 证据:`/guide` 0.858s MISS、`/about` 0.713s MISS、`/privacy` 0.656s MISS、`/trade_sim` 首访 1.124s MISS(二次 0.683s HIT)、`/databrief` 首访 0.866s MISS(二次 0.511s HIT),均 `cache-control: private, no-cache, must-revalidate`;`worker/headers.js:76-79` 只匹配 `/`、`/index.html`、`^/trade_sim_`、feed,`/trade_sim`、`/databrief`、`/guide` 等落到 `:132` 兜底。
- 影响:导航页首访 TTFB 比主站 index(0.52s HIT)高 0.15-0.6s,缓存行为不确定;非致命。
- 建议:把无扩展名页面显式加入 HTML 规则(no-store 或统一 max-age + purge),使头部可控;预期首访/二访行为确定,二访 TTFB 接近 index。

### P3-3 前端已不再使用的 .gz 产物 77 个 / 30.9MB
- 证据:`static-site/data` 下 .gz = 77 个、30.9MB(其中 signal_kelly_trades_sdc.json.gz 14.4MB、signal_kelly_trades.json.gz 14.3MB);`static-site/app.js:10044 const tryGz = false`,注释明确“全部跳过 .gz,统一走 .json + CF br”;本次三个移动端探针均无 .gz 请求。
- 影响:仅存储/部署体积,不影响用户;本地与云上各一份。
- 建议:确认无其它消费者(备份/分析脚本)后按 §25 备份再清;预期释放 30.9MB/树;证据:清理后前端探针无 404、无 .gz 请求。

### P3-4 生成但线上不可达的大文件约 68.5MB/树(疑似死产物)
- 证据:云上 `static-site/data` 存在 `industry-all-concepts.json` 32,653,901 B(11-30 02:13)、`industry-5y-concepts.json` 15,684,608 B、`trade_sim/trade_sim_cgb_idx_full.json` 20,121,675 B,但 `/data/...`、`/r2/data/...`、`ssd.fx8.store/data/...` 三个入口全部 404;`grep -rn "industry-all-concepts|industry-5y-concepts|trade_sim_cgb_idx_full" static-site/app.js static-site/lab.js` = 0 引用。
- 影响:云上与本地各占约 68.5MB,线上取不到,前端也不引用;不排除分析脚本使用。
- 建议:先全仓/云上脚本核对消费者,再按 §25 归档清理;不作为上线紧急项。

### P3-5 本地 static-site 数据镜像是陈旧副本,不能当生产事实源
- 证据:`git ls-files static-site/data | wc -l` = 0(data/* 在 .gitignore:211);本地 boot.json 953,658 B / mtime 11-06 02:14,线上 1,060,053 B / overview.date 2026-11-27;本地 data 2.0G,云上 1.9G。
- 影响:任何“本地文件对比线上”的结论若直接用本地 static-site/data,会得出错误差异(本次已避开:线上字节/哈希全部走 curl,云上文件用 ssh 只读核对)。
- 建议:体检/对账固定“线上权威 + 云上树”两条腿,本地镜像只作开发参考。

## 二、优化优先级汇总(带预期)

| 优先级 | 项 | 现状 | 目标/预期 | 证据用例 |
|---|---|---|---|---|
| P1-1 | s 站压缩 | 9 资源 1,721,060 B,无 Content-Encoding | ≤500KB(-71%),移动首屏 ≤1.6MB | 9 资源 curl + 移动探针 + console 哨兵 |
| P1-2 | fe-err 日报 | 30 天 0 次成功 | 每日出 stats 结果/超阈值告警 | 次日云上日志/台账 |
| P2-1 | 首屏 echarts | 339,955 B(21.8%) | 首屏 ≤1.22MB(-21.8%) | 探针 top 资源无 echarts |
| P2-2 | ssd 遥测 | 仅 console.warn | 每日 ssd-fallback 计数 | 降级演练 + stats |
| P2-3 | 全量回退 | 95,002,864 B | ≤20MB 或 14MB gz + 降级标注 | 拦截分片后测 transferSize |
| P3-1 | 引导 JSON TTFB | 0.78-0.83s no-store | 收盘后 ~0.1s | 连续 curl TTFB |
| P3-2 | 导航页缓存规则 | 首访 MISS/private | 头部可控、二访接近 index | curl 头对比 |
| P3-3 | 死 .gz | 30.9MB | 0 | 探针无 .gz 请求 |
| P3-4 | 不可达大文件 | 68.5MB/树 | 归档/清理 | 三入口 404 + 引用 grep |
| P3-5 | 本地镜像 | 陈旧 | 只作参考 | 线上/云上核对 |

## 三、查了没问题(附证据)

1. 三站构建/版本串/SW 完全一致:三站 `__build.json` 均为 `20261125-a668` / `built_at 2026-11-25T01:42:10+08:00`;首页 14 处 `?v=20261125-a668`(favicon/apple-touch-icon 为独立内容哈希,不改);`app.min.js` sha256 前缀三站 + 本地均 `74c6372a45ab2f317455`,1,107,425 B;`lab.min.js` 三站 + 本地均 `f5b959bb7146f685`;`style.min.css` 三站均 `db6965d0f0e28f2f`;`sw.js` CACHE_VERSION 三站均 `v6-20261125-a668`。
2. console 洁净度(Playwright 哨兵,发版同款脚本 `scripts/playwright-accept/accept_console_clean.mjs`):
   - ss.fx8.store:mobile 390 + desktop,3 路由(#overview、#market/a-stock、#lab?sub=sigkelly)6/6 加载,`CSP违规=0`、`pageerror=0`、INFO 噪音=0,exit=0;
   - s.sugas.site:同样 6/6,`CSP违规=0`、`pageerror=0`,exit=0(帽子云不发 CSP,哨兵显示“我们策略=无(fail-closed)”,但无违规);
   - 日志:`/tmp/d-console-clean.log`、`/tmp/d-console-clean-s.log`。
3. 移动端首屏(ss)无失败:41 请求、0 requestfailed、0 status>=400、0 pageerror、0 console.error,标题/正文正常(14,193 字符),标题“信号实验室 | ...”。s 站同样 0 失败/0 pageerror(39 请求)。
4. 降级链路可用:拦截 ss.fx8.store 后 s 站 14 个数据请求全部落到 ssd.fx8.store 并 200;ssd 返回 `access-control-allow-origin: *`、`content-type: application/json`,gzip 生效(boot 168,971 B、t2026 3,947,845 B);页面完整渲染(14,193 字符,KPI 卡片存在)。
5. 静态资源缓存:8/8 首屏资源(style/common/lab.min.js/purpose-notes/vendor-echarts/i18n/qr/inline-init)`cf-cache-status: HIT` + `public, max-age=31536000, immutable`;`__build.json` no-store;HTML no-store;`a-stock-3m.json` `max-age=60`(规则生效)、`signal_stats.json` no-store(规则生效)。
6. 主站压缩正常:overview.json 4,332,815 B → gzip 429,079 B(约 10.1x);boot.json 1,060,053 B → gzip 168,592 B;app.min.js → br 335,131 B。
7. CSP 现状:线上只有 1 条 `Content-Security-Policy-Report-Only`(929 字),无 `report-uri`/`report-to` 指令(响应里的 `report-to` 是 NEL 的 cf-nel,不是 CSP),因此 CSP 违规默认只进浏览器 console,没有服务端上报通道;`worker/headers.js:43` 与 `static-site/_headers` 两份 connect-src 有单测 `scripts/tests/test_csp_headers_consistency.py` 守护,且均含 `https://ssd.fx8.store`。
8. 版本更新机制:index 的 app/common/lab/style 均带 `?v=20261125-a668`,SW `CACHE_VERSION` 与 build_id 同串,未发现版本串断链。

## 四、覆盖面与未覆盖(诚实标注)

已覆盖:
- 首屏 TTFB/字节:三站 index、app.min.js、common.min.js、style.min.css、lab.min.css、i18n.js、purpose-notes.min.js、qr.js、inline-init.js、overview.json、boot.json、signals_today.json、trade_sim、databrief;
- 三站版本串/hash/SW;静态资源 CF 缓存头;worker 缓存规则;
- console/CSP/pageerror(两站 6 路由 × 2 视口);前端错误日报代码+云上日志+台账;
- 移动端 390x844 首屏请求/失败/字节/LCP(3 次复测);降级演练(拦截主站);
- 大文件 top10 本地清单 + 线上可达性;static-site 体积构成。

未覆盖/限制:
- Cloudflare Analytics 的缓存命中率/RUM 未查:本机无 CF API 凭据;只按响应头与字节抽样,不能给全站命中率百分比。
- 前端错误 KV 明细未读:`/api/err/stats` 需 admin 口令,本地/云上均未配置,401 已证实接口在线。
- R2 桶总量/对象数未查:无 CF 凭据;用云上/本地磁盘与线上 GET/HEAD 代替。
- 真实设备与真 4G 弱网未测:Playwright Chromium 无网络限速,LCP 绝对值仅作参考,站间字节差是硬证据。
- s 站实际流量份额未知:无 analytics,P1-1 的严重度取决于走 s 的用户量。

## 五、关键复现命令(只读)

```bash
# 三站版本串/构建号
curl -s -A "Mozilla/5.0" https://ss.fx8.store/__build.json
curl -s -A "Mozilla/5.0" https://s.sugas.site/app.min.js -o /tmp/a.js && shasum -a 256 /tmp/a.js
# 压缩对比(浏览器真实 AE)
curl -s -o /dev/null -D - -H "Accept-Encoding: gzip, deflate, br, zstd" https://s.sugas.site/app.min.js
curl -s -o /dev/null -D - -H "Accept-Encoding: br" https://ss.fx8.store/app.min.js
# 移动端首屏探针(脚本在 /tmp,可复用)
PROBE_URL=https://ss.fx8.store/ node /tmp/d-mobile-probe.mjs
PROBE_URL=https://s.sugas.site/ node /tmp/d-mobile-probe.mjs
# console 哨兵
BASE_URL=https://ss.fx8.store node scripts/playwright-accept/accept_console_clean.mjs
BASE_URL=https://s.sugas.site node scripts/playwright-accept/accept_console_clean.mjs
# 云上前端错误日报状态(只读)
ssh -i ~/tdsignal.pem ubuntu@122.51.111.173 'cd /home/ubuntu/code/trade-data && grep -c "NOW_STR.*not defined" data/logs/schedule_monitor_launchd.log; grep -c "未配置 ERR_STATS" data/logs/schedule_monitor_launchd.log; grep -c "fe-err" data/alerts/alert_ledger.jsonl'
```
