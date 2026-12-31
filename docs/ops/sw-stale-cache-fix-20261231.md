# #469 SW 过期缓存冒充成功根治(2026-12-31)

分支:`feat/sw-stale-cache-fix-20261231`(基点 = `origin/feat/integration-20261229` = `0cae89a1d`,含 #463 ops.js 修复)
登记:`docs/pending-features-index.md` #469(登记行在 feat/closeout-20261229 分支,与本分支异支;根因+证据链以登记行为准)

## 一、根因(可复核锚点)

`static-site/sw.js` `networkFirstJson` 修复前(L339,基点 0cae89a1d):

```js
return fromNetwork().catch(() => cache.match(key).then((c) => c || Response.error()));
```

网络失败时无条件回退 Cache Storage 旧副本当 200 成功,无任何 age 判定。用户跨境网络持续失败 ⇒ 拿到 12-17 01:06 写入的 simtrade.json(14 天前)冒充最新账本,页面显示旧账本(12 条流水 0 持仓)不报错。完整证据链见 #469 登记行(线上三源全新鲜 + CF 边缘 max-age=14400 解释不了 14 天旧版)。

## 二、修复(sw.js,单点根因修 + 同族防御纵深)

### 2.1 核心守卫(`_staleGuard`,置于 `_putStamped` 之后)

判时依据:**`x-sw-cached-at` 写入时戳(`_putStamped` 已打,即派单书说的 sidecar 方案,已有实现直接复用)优先;丢失时回退响应自身 Date 头**。三分支:

| 副本年龄 | 行为 |
|---|---|
| age < max-age(响应头 Cache-Control,与 C1/CF 边缘同源) | 照常回退,原样 |
| 超 max-age 但 ≤ 24h 硬上限(对齐日更节奏) | 可回退,响应头加 `x-sw-stale: true` 警示 |
| 超 24h / 新鲜度无法判定(无戳且无 Date) | **不冒充成功**,`Response.error()` 让失败暴露给页面层(#463 的 R2 直链兜底 + last-known-good 接住,`static-site/admin/ops.js:294-333` 已在) |

实现细节:cached Response 的 Headers 不可变,带警示头副本用 `cached.blob()` 重建同体 Response(与 `_putStamped` 同法)。

### 2.2 接线(两处)

1. `networkFirstJson` 失败回退:`cache.match(key).then((c) => _staleGuard(c)).then((g) => g || Response.error())`
2. intraday_snapshot/notifications 分支失败回退:同样过守卫(防御纵深,见 2.4-F)

### 2.3 CACHE_VERSION bump

`v6-20261227-a696` → `v6-20261231-a697`(行内变更注释含 #469 全链)。激活时清旧缓存 ⇒ 存量用户浏览器里 14 天旧副本随 activate 删除,自愈,无需用户手工 Clear site data。⚠️ 按 bump_asset_version.py 批次规则(M+1)取号;主控 merge 走 main-merge.sh 时会再 bump,不影响一致性。

### 2.4 同族扫描清单(§23.3:sw.js 全部「失败回退缓存」分支逐个核)

| 分支 | 回退形态 | 处置 | 理由 |
|---|---|---|---|
| `networkFirstJson`(/data/ + *.json) | 失败回退缓存,无 age 判定 | **加守卫(本修复)** | #469 实案受害路径 |
| intraday_snapshot/notifications 分支 | 失败回退 `caches.match(req)` | **加守卫(防御纵深)** | 现网此回退几乎走不到:页面侧这两个文件恒带 `?_=Date.now()` 破缓存参数(fetchJSON `_NO_CACHE_URLS` 含之,app.js:10424),`caches.match(req)` 按 URL 含 query 匹配命不中既有条目;但无破缓存参数的请求路径(直链导航/未来新调用方)仍可能命中,故同样过守卫 |
| overview.json networkOnly | 失败不回退读缓存(返 `{"error":"offline"}` 200 占位) | 不动 | 已有新鲜度豁免(不回退读),页面 `if(!r||!r.today)` 守卫在位 |
| cacheFirst(App Shell/导航) | 缓存优先,损坏才回网络;核心壳损坏时兜底返损坏缓存 | 不动 | 壳资源由 CACHE_VERSION 版本化,陈旧自愈随发版清缓存;离线可用性是 PWA 设计核心,不给壳加 24h 上限 |
| 默认兜底分支(其他同源 GET) | 失败回退 `caches.match(req)` | 不动 | 无数据 JSON 流入:`/data/` 前缀与 `.json` 后缀请求全被前置分支拦截,到达此分支的只剩非数据资产(离线可用可接受) |

**同族发现(未修,报主控定,§23.11)**:intraday/notifications 分支的 `cache.put(req, copy)` 以带 `?_=Date.now()` 的原请求 URL 为键——每次轮询落一个新键、永不复读、也永不命中回退,直到 CACHE_VERSION 变更才清。属「缓存键未去 query + 缓存条目膨胀」同文件病灶,但**不是**「过期副本冒充成功」(恰相反:命不中 ⇒ 冒充不了),与 #469 根因不同,修它会**复活**一个当前实际失效的离线回退面(且该面无页面层兜底语义),属行为变更,超出本单边界,不擅自动。

### 2.5 边界维度清单(七轴,§5.8③ 出口,供 reviewer §10.8 独立复核对账)

| 轴 | 测/不测 | 说明 |
|---|---|---|
| 输入域(副本年龄/头组合) | **测** | age<max-age / 超max-age≤24h / 超24h / 无戳无Date / Date头兜底 / max-age 缺失(=0),测试 A/B/C/D/H/F2 |
| 状态组合(网络成败 × 缓存有无 × 缓存新鲜度) | **测** | 网络失败+各类缓存态(A-D/H/F/G),网络成功+写缓存(E);成功路径 200 非 200 不变(200 才写缓存,原逻辑未动) |
| 时序 | **测(单发)** | 单请求派发顺序(先网络后回退)由代码路径保证;并发同 URL 不引入新状态(守卫无副作用,读缓存头+blob 重建) |
| 上下游依赖 | **部分测** | 页面层 #463 兜底链(R2 直链+last-known-good)不在本单改动,由 simhold_transient_fix_20261229.cjs 断言(同基点已含);SW↔页面 Response.error 语义靠 fetch reject 契约(既有行为 G 断言回归) |
| 极端值 | **测** | 14 天(#469 实案)/ 恰 25h / 时戳在未来(判 -1 拒绝,D 轴同构)/ max-age=0 |
| 回退路径 | **测** | 守卫三分支本身就是回退路径;G 断言无缓存失败行为不回归 |
| 并发与重入 | **不测** | 守卫为纯函数式读(不改缓存、不改共享态),无重入面;真实 SW 并发模型无法在 node:vm 复现,风险=0 改动面 |

## 三、测试与证据

### 3.1 新增测试 `scripts/tests/sw_stale_cache_fix_20261231.cjs`

node:vm 加载真实 sw.js + 全内存桩(self/caches/fetch),零网络外发零生产触碰。9 断言全过:

```
A TTL快路径(0网络请求)/ B ≤24h带警示 / C 超24h拒绝 / D 无法判定拒绝 /
H Date头兜底 / F1 同族intraday 25h拒绝 / F2 同族intraday 10min带警示 /
G 无缓存失败回归 / E 写缓存回归(去query键+时戳+保留Cache-Control)
```

运行:`node scripts/tests/sw_stale_cache_fix_20261231.cjs` → exit 0。

### 3.2 判别力反证(E31 环境反证,非"自测绿即信")

同一测试打向**修复前** sw.js(`git show 0cae89a1d:static-site/sw.js`):B 断言即红(`null !== 'true'`,旧代码超 max-age 回退不带警示头冒充成功)——测试对旧缺陷有判别力,非假绿。

### 3.3 全量 pytest(L52)

改了 `scripts/tests/` ⇒ 全量 `pytest -q scripts/tests/`(18:49),末行原样:

```
7390 passed, 7 skipped, 1 warning, 176 subtests passed in 1129.41s (0:18:49)
```

0 failed(与基点集成分支构建报告的 7390 passed 基线持平)。

## 四、自验清单

1. `node --check static-site/sw.js` 语法通过。
2. §23.2 同类错误面清单 = 2.4 表(sw.js 全部 5 个「失败回退缓存」分支)+ 全仓 grep `x-sw-cached-at|networkFirstJson` 确认 sw.js 是唯一 SW 实现、无其他副本文件(`grep -rln` 复核)。
3. §21 公示:本改动是缓存离线行为,不改任何算法/数值/评分/权重 ⇒ purpose-notes.js/app.js/lab.js 无公示点需要同步(grep 无 track_score/评分等涉及;判定依据=无算法语义变更)。
4. §24:sw.js 版本串已同 commit bump(a696→a697);不改 app.js/lab.js/common.js ⇒ 不涉 index `?v=` 与 min 重建(主控 merge 走 main-merge.sh 统一 bump 时会再次统一)。
5. 全量 pytest:见报告同分支 commit 后回填末行。
6. 前端展示位:SW 层改动,页面展示位无变化;`x-sw-stale` 头当前为 SW 层警示标记,页面层 #463 已有独立的新鲜度明示(「上次拉取失败,当前显示的是 X 的数据」),不依赖该头。
7. git 全程无冲突/无覆盖/无静默吞掉事件(§23.11)。

## 五、上线注意事项(给主控)

- merge 走 main-merge.sh:该脚本会统一再 bump(含 sw.js CACHE_VERSION 同源),与本分支手工 bump 不冲突(只前进不倒退)。
- 上线后验证:线上 `sw.js` curl 含 `v6-20261231-a` 及 `_staleGuard` 字符串即新版生效;存量用户 activate 清旧缓存后,14 天旧 simtrade.json 副本消失。
- 登记行 #469 的第④项(admin simtrade meta 区生成时间超 2 天显眼陈旧提示)不在本派单范围,留给主控排。
