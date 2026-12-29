# adminops 模拟交易持仓瞬态清空修复(#463, 2026-12-29)

分支 `feat/simhold-transient-fix-20261229`(base = origin/main @ 43385b830)。
调查背景与复现证据: tester 两轮(`/tmp/agent-progress-simhold-auth.md`, Playwright 场景 B 强制 404 精确复现「持仓 0 行 + 账本运行中暂无记录」)。

## 三验(§5.9)
1. **问题真实**: 用户 12-29 报持仓空;场景 B(主站 `/data/simtrade.json` 强制 404)复现同症状;数据层三端(主站/R2 直链/nextday_plan)当时 200 且 md5 一致(`ee6f119f9679038c22472e6fe9f1a901`),排除数据层。
2. **根因定位**:
   - `static-site/admin/ops.js` `loadSimTrade`(原 :287-301)裸 fetch 失败即 `state.simtrade = null` → `renderSimTrade` `if(!d)`(原 :993)显示「账本运行中，暂无记录」并清空 positions/trades/triggers/summary/runs/backfill 六区块;
   - 放大器 = `worker/headers.js` `dataRewriteHandler` R2 读失败回退 ASSETS 产生的 404 响应带可缓存 `Cache-Control: public, max-age=3600`(原 :372 无条件 `headers.set('Cache-Control', cc)`)——假 404 可被按 TTL 缓存,瞬态故障恢复后仍命中旧 404;
   - 页面 30s 自动刷新(`state.interval=30000`)使每次瞬态失败立即变成清屏。
3. **修复机制可达**: ①前端保留 last-known-good 不置 null;②假 404 不缓存(非 200 回退一律 no-store);③R2 直链兜底(实测 `https://ssd.fx8.store/data/simtrade.json` 200 且 md5 与主站一致)。

## 改动三件
1. `static-site/admin/ops.js`:
   - 新增 `fetchPublicJson`(同源/R2 直链统一拉取)+ `PUBLIC_R2_DATA_BASE = 'https://ssd.fx8.store/data/'`;
   - `loadSimTrade`: 主站失败 → R2 直链兜底;两路都失败且有上次成功数据 → 保留旧数据不清屏,`state.simtradeError` 记「上次拉取失败（原因），当前显示的是 <时间> 的数据」;从未拿到数据才落「账本运行中，暂无记录」(404→数据尚未生成,其他→读取失败);
   - `renderSimTrade` meta 区并排提示(`state.simtradeError` 非空时追加);
   - `loadSimTradePlan`(同型裸 fetch,§23.2 同类错误面): 同加 R2 兜底;兜底失败仍按无数据静默(原语义不变——此失败只隐藏空计划说明行,不清数据);
   - `state` 增 `simtradeLoadedAt`。
   - **refresh 早退路径(:353 一带)未动**,只改 simtrade 数据失败语义。
2. `worker/headers.js` `dataRewriteHandler` ASSETS 回退: `Cache-Control` 由无条件 `cc` 改为 `assetsResponse.status === 200 ? cc : 'no-store, max-age=0'`(同族对照 `r2ProxyHandler` 的 404/502 不带可缓存 CC;全 worker 目录 `headers.set('Cache-Control'` 共 5 处逐一审过,仅此一处可缓存 404,其余安全)。
3. 测试(见下)。

## 自测证据
- **Playwright 浏览器断言** `scripts/tests/simhold_transient_fix_20261229.cjs`(全请求拦截,零真实外发):15 项断言 PASS——A 基线渲染 / B 两路 404 后旧持仓保留+提示出现(含「当前显示的是」「HTTP 404」)/ C 恢复后新数据+提示消失 / D 主站 404+R2 兜底成功渲染 / E 首次 404 无历史数据「暂无记录+数据尚未生成」(改前行为保留)。**判别力**: 换回改前 ops.js 跑场景 B 精确 FAIL(等「上次拉取失败」超时),恢复新版 PASS。
  - 运行: `PLAYWRIGHT_MODULE=/Users/linhuichen/code/trade/scripts/playwright-accept/node_modules/playwright node scripts/tests/simhold_transient_fix_20261229.cjs`
- **worker 回退 pytest** `scripts/tests/test_worker_assets_fallback_404_nostore_20261229.py`(node import 线上同一份 headers.js, mock env+caches 桩):3 用例 PASS(R2 失败+ASSETS 404→`no-store, max-age=0`;ASSETS 200→`public, max-age=3600` 不变;R2 主路径不变)。**判别力**: 变异(改回无条件 `cc`)fallback404 用例红,恢复绿。
- 语法: `node --check` 两文件 OK。
- 全量 `pytest -q scripts/tests/`(2026-12-29 本机):**原样末行 `1 failed, 7374 passed, 7 skipped, 1 warning, 176 subtests passed in 1140.48s`**。唯一 failed = `test_brief_push_ledger_20261228.py::test_main_no_subscribers_zero_change`(昨日 #460 建的时敏用例跨日红: 失败信息「daily_brief 日期 20261228 != 指定 20261229」,单独跑也红,与本分支改动无关——本分支未触碰 brief_push/notify 任何文件;属 L51 时敏用例冻结运行日族,待主控另派)。

## 边界维度清单(§5.8① 实施关出口, tester skill §5.3.1 七轴)
| 维度 | 测/不测 | 理由(来源) |
|---|---|---|
| 输入域(HTTP 200/404/非 404 错误/非法 JSON) | 测 | Playwright A/B/C/D/E + pytest 三场景(改动点①②) |
| 状态组合(有/无上次成功数据;授权/未授权) | 测(数据态)/不测(授权态) | 有无旧数据是本次核心分叉;授权态属既有 refresh 链路未动(:353 早退保留),改动不触授权面 |
| 时序(epoch 切换/abort/30s 自动刷新与手动刷新并发) | 部分测 | 手动刷新链(场景 B/C)+loadSimTrade 内 epoch/AbortError 守卫保留原逻辑;epoch 竞态属既有机制,改动沿用同款守卫,未引入新时序 |
| 上下游依赖(主站 /data/ 路由、R2 直链、renderSimTrade 六区块) | 测 | D 场景(R2 腿)+B 场景(六区块不清屏)直接覆盖 |
| 极端值(空 positions/空 trades/缺字段 payload) | 测 | 测试 payload 为最小字段集(缺 summary/closed_positions/runs 等),渲染不炸即证 tolerant 路径 |
| 回退路径(worker ASSETS 404/200、R2 hit) | 测 | pytest 三场景 |
| 并发与重入 | 不测 | loadSimTrade 仍由 refresh 的 `state.job` 串行门控(既有机制未动);本次未加新的异步共享态写点 |

## 同类错误面清单(§23.2)
- `loadSimTradePlan` 同型裸 fetch → 已同修(R2 兜底);失败语义(静默无数据)保留——它不清任何数据,只隐藏一行空计划说明。
- `worker/headers.js` 全部 `headers.set('Cache-Control'` 写点(5 处)逐一审:仅 `:372` ASSETS 回退一处存在「可缓存 404」,已修;`r2ProxyHandler` 404/502(无 CC)与各 no-store 点同族一致,无需改。
- 首页(`static-site/common.js`/`app.js`)同场景: fetchJSON 已有 ssd 兜底+超时阶梯(#326),不受本改动影响。
- `admin/feedback.html` 面: 不读 simtrade 产物,不相关。
- sw.js: tester 已证 `/admin/ops*` 不进离线缓存,admin 页不注册 SW,不相关。

## 部署注意(主控 merge 时)
- `static-site/admin/ops.js` **不在** 8 对 min/版本串集合内(ops.html 直引 `/admin/ops.js` 无 `?v=`),bump 主站版本串不涉及;仍建议随 main-merge 正常 bump(主站 app.js 等未被本分支改动)。
- `worker/headers.js` 由 push main 后 Cloudflare Builds 自动 `wrangler deploy`,走既有链路。
