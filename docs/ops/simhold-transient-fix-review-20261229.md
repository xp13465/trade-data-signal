# #463 simhold-transient-fix 审查报告(reviewer,2026-12-29)

**判定:PASS,放行 merge。** 无阻断项。低分项 5 条(<80)已滤、附文末清单;边界独立复核对账差集 2 条,均已处置(归低分项,理由见 §边界对账)。

对象:`origin/feat/simhold-transient-fix-20261229`(base=origin/main @43385b830;ops.js +74/-15、worker/headers.js +7/-1、两新测试、实施文档)。审查方式:只读+单测复跑+变异红对照+线上只读 curl;未跑全量、未碰生产、零真实外发。

## 尺子验证行(§10.0)
- pytest(3 用例):本 worktree checkout feat 版文件直接重跑 → 3 passed;变异(改回无条件 `cc`)→ fallback404 用例精确红、恢复 → 绿。被测对象=git 内真实 `worker/headers.js`(node import 线上同一份,非复刻副本),mock 全注入(R2_BUCKET/ASSETS/caches 桩),无网络。
- Playwright(15 断言):feat 版重跑全过(A 基线/B 瞬态保留/C 恢复/D R2兜底/E 首次404);变异=换回改前 ops.js → 场景 B 在 waitText「上次拉取失败」精确超时红(:134),恢复 → 绿。
- 线上 curl:带浏览器 UA(CF WAF 拦裸 UA)+ `-H "Origin: https://ss.fx8.store"` 验 ACAO,无 `-v/-i`(L22)。

## §24 三句 claim 独立核实(全属实)
1. **ops.js 不在 min 集合**:`scripts/build_min.py` PAIRS 共 8 对(common/purpose-notes/kelly-review-notes/kelly-reports-content/app/lab/style.css/lab.css),无 admin/ops.js。
2. **ops.html 直引无 ?v=**:`static-site/admin/ops.html:11` = `<script src="/admin/ops.js" defer></script>`,无版本串。
3. **worker 走 CF 自动 deploy**:`wrangler.jsonc` `"main": "worker/headers.js"`,注释明示「push 到 main 后 Cloudflare 构建环境跑 wrangler deploy」。
- 补充(不属 claim 但与 §24 相关):`worker/headers.js:486` 对 `/admin/ops.{html,js,css}` 专项 `no-store`,浏览器不缓存该页面自身资源 → 改动部署即生效、无指纹断链风险;主站 8 对 min/版本串体系本分支未触碰。

## 测试真实性(全部独立复跑核过)
- worker pytest 3 用例绿 + 变异红/恢复绿(见尺子行)。期望值与线上事实一致:fallback200/r2hit 期望 `public, max-age=3600`,线上实测主站 `/data/simtrade.json` = `HTTP 200, cache-control: public, max-age=3600, etag "ee6f119f9679038c22472e6fe9f1a901"`。
- Playwright 15 断言绿 + 变异红(见尺子行)。断言为真断言(非空跑):B 场景断言旧持仓保留+「上次拉取失败/当前显示的是/HTTP 404」文案、C 场景断言恢复后新持仓+提示消失、E 场景断言改前语义保留,均有对应 waitForFunction/textContent 检查。
- 全量 pytest 末行复核:单独跑 `scripts/tests/test_brief_push_ledger_20261228.py` → `1 failed, 5 passed`,失败信息逐字=「daily_brief 日期 20261228 != 指定 20261229」,确属时敏用例跨日红(L51 族),与本分支无关(本分支未触碰 brief_push/notify 任何文件)。
- 既有测试面无冲突:`test_worker_nav_html_cache_20261130.py` 2 passed;`test_overfit_public_verifier_20261110.py` 28 passed(其 CC 引用是自建 curl 请求头,不涉 worker ASSETS 回退)。

## 主控点名问题逐条
- **last-known-good 陈旧数据当真?** 提示清晰:保留旧数据时 meta 区并排显示「上次拉取失败(原因),当前显示的是 <fullTime(simtradeLoadedAt)> 的数据」(:333/:1052),失败原因+数据时点都在;成功刷新后 accept 清空 simtradeError(:312)→ 提示消失,场景 C 断言复跑通过。极端时序下最陈旧可显示的数据受「页面会话内上次成功拉取」约束,且时间戳明示,不构成冒充。
- **R2 直链兜底失败语义 / epoch / AbortController 竞态**:兜底也失败时有旧数据→保留旧数据+并排提示(场景 B);无历史→保留改前「暂无记录」语义(场景 E)。epoch/abort:两段 catch 均保留 `AbortError || state.epoch !== requestEpoch` 守卫;发现 accept 成功路径无写前 epoch 检查(旧代码在写 state.simtrade 前有),见低分项 ①——窗口极窄+后果自愈,不足阻断。
- **worker 200 路径零变化?** 三元 `assetsResponse.status === 200 ? cc : 'no-store, max-age=0'` 的 200 分支与改前逐字相同;R2 主路径与 ASSETS 200 回退均不变(pytest r2hit/fallback200 证)。全 worker CC 写点复核:`:223/:253`(r2Proxy)、`:343`(dataRewrite R2 hit)、`:358`(方案C)、`:377`(本次)、`:486`(admin 专项)——仅 :377 一处曾可缓存非 200,「仅 1 病灶」属实。
- **404 no-store 会不会破坏 CF 大 JSON 404 走 R2 的既有回退链?** 不会。该链(memory cf-workers-large-json-404-r2-fallback)是**前端 fetchJSON** 的 URL 重写兜底(备站 `./data/` 404 → 改写主站 `/data/` → `/r2/` 代理/ssd 直链),回退触发只看 404 状态码,不看 404 的 Cache-Control;no-store 只让中间层不缓存假 404,链路可达性与判定逻辑零影响(方向上还降低瞬态 404 粘滞)。边缘 Cache API 本就只写 200(:384),worker 边缘层无存量 404 条目受影响。
- **loadSimTradePlan 静默兜底掩盖真故障?** 不掩盖。plan 失败静默是**改前既有语义**(catch → null,只隐藏一行空计划说明,不清任何数据);主数据腿(simtrade)的失败不静默(并排文案),真故障时用户必有可见信号;「降噪保留真故障判别维度」由主腿透出,成立。

## 边界独立复核对账(§10.8,先自推后对账)
两边共有的维度(输入域/状态组合/时序/上下游/极端值/回退/并发)与实施方清单一致,判定均合理(授权态不测理由成立:refresh 早退路径 :381 `state.job/locked/saving` 守卫未被本 diff 触碰;并发不测理由成立:loadSimTrade 仍由 state.job 串行门控)。

**差集(我有、实施方清单没有)2 条,处置如下**:
1. **accept 成功路径无写前 epoch 检查**(旧代码 `state.simtrade=payload` 前有 `if (state.epoch !== requestEpoch) return`)——处置:归低分项①,不阻断。窗口=fetch 已 resolve 且 continuation 未运行的微任务间隙,触发还需恰逢 clearPrivate;后果=公开产物数据残留 state(非隐私、UI 已清、下轮自愈)。
2. **clearPrivate 未复位 simtradeLoadedAt**(:209 只清 simtrade/simtradeError/simtradePlan)——处置:归低分项②,不阻断。simtradeLoadedAt 唯一读点是保留提示文案(:333),其消费前提 state.simtrade 非 null,残留值不会被读到;无实际危害。

## P0 冒烟(影响面视角;数据校验归 tester 未重复)
- 主站 `/data/simtrade.json`:200 + `public, max-age=3600` + etag `ee6f119f9679038c22472e6fe9f1a901`(上面已列)。
- R2 直链 `ssd.fx8.store/data/simtrade.json`:200 + `access-control-allow-origin: *` + **同 etag** → 跨源 CORS 前提成立、两路同值(§22 口径,单点抽查;三站全量校验归 tester)。
- 改动影响面 grep:ops.js 仅被 admin/ops.html 引用;app.js/lab.js/common.js/sw.js 未动;worker/headers.js 改动收敛在 dataRewriteHandler ASSETS 回退单点。

## 低分项清单(<80,已滤,共 5 条)
1. (50) accept 成功路径无写前 epoch 检查(边界差集①)。
2. (25) clearPrivate 未复位 simtradeLoadedAt(边界差集②)。
3. (25) 30s 自动刷新连续失败场景未直接用例化——测试以手动 `#refresh-button` 覆盖同一 `refresh()` 代码路径,自动刷新仅多一层 setTimeout;连续失败时旧数据+提示持续、时间戳指向首次成功时刻,语义自洽。
4. (50) 双腿均无 fetch 超时,最坏「主站挂起→R2 挂起」串行放大卡住 refresh——单腿无超时是改前既有行为,非本 diff 引入,本 diff 使暴露面+1 条腿。
5. (25) 实施文档「epoch/AbortError 守卫保留原逻辑/沿用同款守卫」表述与代码事实有小出入(成功路径检查弱化,见①),不影响修复正确性。

**结论:PASS。** 修复三件(前端 last-known-good + R2 直链兜底 + worker 假 404 不缓存)各自独立成立、互相补强;改前行为(E 场景)有断言守护;§24 前端部署链零风险;既有测试面零冲突。
