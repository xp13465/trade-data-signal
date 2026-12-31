# #469 SW 过期缓存冒充成功根治 — 审查报告(2026-12-31)

**结论:PASS(可进合并批)**。审查者独立于实施方(fresh context),只读+只跑验证,未改任何业务代码。
被审对象:`feat/sw-stale-cache-fix-20261231 @ 445ea25d8`(父=0cae89a1d 集成 tip,已核 `%P`);已推(origin 分支 tip=445ea25d8,已核)。
登记行:6394b3d02 `docs/pending-features-index.md:757`(#469,①②③为本单范围,④ admin meta 陈旧提示按派单书留主控,一致)。

---

## 一、三句 claim 独立核实(不采信自述,逐项亲验)

### claim a:测试 9/9 绿 + 旧版反证红 → **亲验成立**

- 提取 `git show 445ea25d8:static-site/sw.js` + 同 commit 测试到 /tmp 同构目录跑:`node scripts/tests/sw_stale_cache_fix_20261231.cjs` → **9/9 断言全过,exit 0**。
- 同一测试打向修复前 `git show 0cae89a1d:static-site/sw.js` → **exit 1,断言 B 红:`AssertionError: B: 超 max-age 回退应带 x-sw-stale: true,null !== 'true'`**(与实施方描述逐字一致)→ 判别力亲验,非假绿(尺子先过红再过绿)。
- 另用 `git archive 445ea25d8` 全量档案复跑 sw 测试再次 9/9 exit 0(排除文件提取不全的偶然绿)。
- `node --check` 两版 sw.js 均过(node v25.8.0)。

### claim b:三分支边界数值与登记一致 → **diff 全量读核成立**

代码(feat tip sw.js,行号为 445ea25d8 版):
- L331-332:`SW_STALE_FLAG='x-sw-stale'`、`SW_STALE_MAX_AGE_MS = 24*60*60*1000`(24h 硬上限);
- `_cachedAgeMs`(L334-342):`x-sw-cached-at`(`_putStamped` 写入时戳)优先 → 丢失回退 `Date` 头 → 都无/时戳在未来(`age<0`)返回 -1(无法判定);
- `_staleGuard`(L346-358)三分支:`!cached || !cached.ok || status!==200` 或 `age<0` 或 `age>24h` → undefined(调用方 `|| Response.error()` 不冒充成功)/ `age < _respMaxAge*1000` → 原样回退 / 其余(超 max-age ≤24h)→ 重建同体 Response 加 `x-sw-stale:true`;
- 接线两处:`networkFirstJson` 失败回退(L387)与 intraday/notifications 分支失败回退(L228)均过守卫;
- TTL 快路径(L371-376)与旧版**逐字相同未动**;`_respMaxAge`(L290-299)未动。
- 全量 diff(过滤超长注释行)核对:除上述 + 头注释 + CACHE_VERSION 行外**无任何其他代码变更**——改动面与登记/报告描述完全一致。
- 登记行 ①(Cache-Control 唯一事实源同 C1、过期超宽限不许冒充)②(失败暴露接 #463 兜底链)③(bump CACHE_VERSION 自愈)与代码一致;实施报告 2.4 表(overview networkOnly / cacheFirst / 默认兜底三分支不动及理由)与代码现状一致——我逐分支核过:overview 分支返 offline 占位未动、cacheFirst 未动、默认兜底 `cached || Response.error()` 未动。

### claim c:全量 7390 → **采信(基线同数 + tip/commit 完整性核验)**

- 基线:0cae89a1d `docs/ops/integration-20261229-build.md:35` 末行原样 `7390 passed, 7 skipped, 176 subtests passed in 1168.99s`;
- feat 末行 `7390 passed, 7 skipped, 1 warning, 176 subtests passed in 1129.41s` — passed/skipped/subtests 三数持平、0 failed;.cjs 不进 pytest 收集(数量持平佐证);
- **差异如实记录**:feat 末行多 `1 warning`(基线无)——非阻断(0 failed),建议主控 merge 后留意 CI 是否复现;
- 分支 tip=445ea25d8 即被审 commit(无后续悬挂提交),commit 含 sw.js+测试+报告三件完整。

---

## 二、§10.8 边界完整性独立复核对账表

**独立推导(先于对账,以代码直读为准)vs 实施方七轴清单(报告 §2.5)**:

| 边界维度 | 实施方 | 审查者 | 判定 |
|---|---|---|---|
| 副本年龄/头组合输入域(超/内/无法判定/Date 兜底/max-age 缺失) | 测(A/B/C/D/H/F2) | 同 | 已亲跑 9/9 |
| 网络成败×缓存有无×新鲜度状态组合 | 测 | 同 | 已验 |
| 时序(先网络后回退) | 测(单发) | 同 | B/C 断言 `calls==1` 佐证 |
| 上下游依赖(#463 页面层兜底链) | 部分测(引用同基点 .cjs) | 同;我以代码直读补验:feat tip `admin/ops.js` `fetchPublicJson`+`loadSimTrade` 的 R2 直链(ssd.fx8.store,跨源)+ last-known-good + 界面明示全在位 | 已验(代码直读) |
| 极端值:14d/25h/未来时戳/max-age=0 | 测 | 同 | C/D/F1/F2 |
| 回退路径 | 测 | 同 | 守卫三分支即回退路径 |
| 并发与重入 | 不测(纯函数读,无副作用) | 同意 | 合理 |
| **升级前残留条目(无时戳旧缓存)** | 未显式列 | 显式推:CACHE_VERSION a696→a697,activate(L137+)核心壳就绪后删非当前版本全部旧缓存 → 残留条目随旧 cache 消失,不进新判定面 | **差集→已被 bump 机制覆盖,无需补测** |
| 客户端时钟回拨 | 部分(未来时戳同构) | 同 | age<0⇒-1⇒拒,fail-closed |
| **客户端时钟超前(age 虚增)** | 未列 | 推:新鲜副本可能被带警示/被拒 | **差集①:不阻塞**——方向 fail-closed(宁可显式失败不冒充),网络成功路径完全不受影响,极端频率低;报主控知悉 |
| **Date 头=源站生成时间≠缓存写入时间** | 未列(只写「可能被剥离」) | 推:stamp 丢失条目若源 Date 老(如周更文件)age 虚增可能被拒;但 stamp 丢失仅限 intraday/notifications 裸 put 条目(实时文件,Date≈写入时间),networkFirstJson 条目恒有 stamp(`_putStamped` 必打) | **差集②:低危不阻塞,记录在案** |
| **非200/!ok 缓存条目旧行为收紧** | 未列 | 旧 `c||Response.error()` 会把缓存里的非 200 副本当成功回退;新守卫拒绝——改善性收紧 | **差集③:改善向不阻塞**;9 断言无显式用例(小测试缺口,建议后续补一条断言) |
| **x-sw-stale 下游消费者** | 自陈「当前无消费者」未入轴 | 亲查:app.js / admin/ops.js 均 0 处读该头 | **差集④已核:非白加**——它是「≤24h 过期回退」与「新鲜回退」在 devtools/网络层的唯一可区分标记,属反静默设计(§10.4 精神);页面层新鲜度明示由 #463 独立承担;可选后续页面横幅消费(留给主控) |
| **离线 PWA 收紧影响面** | 未列 | 推:受影响=全站 /data/*.json 离线>24h 场景,从「静默旧数据」变「显式失败→R2/last-known-good」;壳层 cacheFirst 不动,离线仍可打开页面 | **差集⑤:即本单目的行为变更,已核 #463 链在位**;报主控知悉 |
| 时区 | 未列 | 核:epoch 基准(Date.parse 对 HTTP-date 为绝对时间),无时区依赖 | 无风险 |
| SW 唯一实现 | 报告自陈 grep 复核 | 亲核:`networkFirstJson` 全仓 JS/cjs 只在 sw.js+本测试;`serviceWorker.register` 只在 index.html('./sw.js', updateViaCache:'none', L572) | 一致 |

**差集处置汇总(§10.8 要求三选一)**:差集①②③⑤=显式声明不测+理由(方向安全/频率低/即需求目的),已报主控;差集③附带 1 条不阻断建议(补非 200 副本断言);差集④=已核+可选后续项。**无「需补测而未补」项**。

---

## 三、同族扫描复核:intraday/notifications `cache.put` 键带 `?_=Date.now()`(未修项)

- **登记准确(代码亲核)**:feat tip sw.js L219 该分支 `cache.put(req, copy)` 以带 query 的原请求为键;页面侧两文件恒带破缓存参数——app.js:10424 `_NO_CACHE_URLS` 正则含 `intraday_snapshot|notifications`,app.js:10619-10625 匹配即追加 `_=Date.now()` ⇒ 每次轮询落一个新键、永不复读;回退 `caches.match(req)` 因 query 逐次不同**永不命中** ⇒「现网此回退几乎走不到」的论证成立(与守卫叠加后:25h 旧快照不再当 200 返回,防御纵深成立)。
- **量化(线上实测 2026-12-31,浏览器 UA GET)**:intraday_snapshot.json **68,771B**(cache-control: `no-store, max-age=0`)、notifications.json **4,976B**(`public, max-age=60`);轮询节奏 app.js:14143 盘中 60s、盘后 5min ⇒ 重度用户(盘中全程开页约 4h)约 240 次 × 69KB ≈ **16.5MB/日** Cache Storage 写入;远低于源配额,LRU 兜底,put 失败静默 catch。
- **必修/缓修判定:同意缓修(建议独立 P2 单,不升必修)**,理由:①它是膨胀+死回退面卫生问题,**非正确性问题**——恰与 #469 根因相反(命不中 ⇒ 冒充不了成功);②无用户可见故障与数据错误;③修复=行为变更(复活离线回退面:put 与 match 需成对改去 query 键),该面是否要复活需拍板,超出本单边界(§23.7/§23.11 精神——已上报不擅动,正确)。给主控:若另立单修,回退已被本单守卫保护,风险可控。

---

## 四、§24 前端防撕裂四查

1. **版本串换新**:`CACHE_VERSION v6-20261227-a696 → v6-20261231-a697` 同 commit(445ea25d8 L22)✓;批次 M+1 与 origin/main 当前 a696(已核 origin/main sw.js)衔接,无冲突。
2. **改码同 commit bump + 重建 min**:sw.js 不在 build_min 8 对产物内、不经 min;index.html 不以 `?v=` 引用 sw.js(L572 `updateViaCache:'none'` 直注册)⇒ 无孤儿快照风险;本 feat 未改 9 源 ⇒ 不涉 index `?v=` 与 min 重建 ✓。
3. **部署后哈希==引用校验**:sw.js 不在 md5 校验对象(app/lab/common)内;本次不涉 ✓。
4. **备站核心数据**:本 commit 零数据产物改动(3 文件:sw.js/测试/报告)⇒ 不涉三站同步 ✓。

**统一 bump 机制双覆盖核实(派单问点)**:`scripts/bump_asset_version.py` 确实双覆盖——从 sw.js CACHE_VERSION 读批次 M → 写 index.html `?v=<today>-a<M+1>` → 同批同步 sw.js CACHE_VERSION(docstring L8-11、L179-186),两处同源同值。**但注意(给主控,不阻塞)**:main-merge.sh 第 6 步触发清单 `SRC_FILES`(L386-388)是 9 源,**不含 sw.js**;本 feat 为 sw.js-only 改动 ⇒ merge 时统一 bump **不会触发**,merge 后 main 将出现 index `?v=`/build-id=20261227-a696 与 sw.js CACHE_VERSION=a697 的版本串分歧(上轮 a696 即统一 bump 产物 057ced343,本 feat 将是首个该形态)。影响评估:**功能无害**——sw.js 更新靠字节比对(updateViaCache:'none'),缓存清理由 CACHE_VERSION 自带,build-id 的 a696 引用仍指向当前内容(9 源未变,无断链);纯版本串展示位短暂分歧,下次任一前端源改动统一 bump 时自愈。处置建议:接受本批现状,另立治理项「SRC_FILES 增补 sw.js」由主控定。

---

## 五、§21 公示查证

本改动是 SW 离线缓存行为,不涉任何算法/数值/评分/权重/口径——commit 文件清单佐证(只动 sw.js+测试+报告);purpose-notes.js/app.js/lab.js 无公示点需同步。PASS。

## 六、尺子验证行(§10.0)

- 探针①node vm 测试(实施方提供):桩全内存(fetchStub/CacheStub,代码直读核过零真实网络/零生产触碰/零告警链路);判别力=旧版反证红(亲跑 exit 1);
- 探针②`node --check` ×2 + `git show`/`git archive` 提取比对:static-only,不 checkout feat、不改任何分支;
- 探针③线上 GET 量尺寸:只读生产资源,浏览器 UA,无 `-v`/`-i`、无认证头;
- 探针④`git grep` 影响面(实现唯一性/消费者/正则):只读。
- 未跑项(如实):`simhold_transient_fix_20261229.cjs` 需 playwright(审查环境 node_modules 无该包,exit 1 为 MODULE_NOT_FOUND 非代码红)——本 diff 未触碰任何页面层文件(3 文件清单),无回归向量;#463 兜底链以 feat tip 代码直读核验在位。

## 七、冒烟(P0,影响面视角)

本改动影响面=浏览器侧 SW 离线行为;commit 零数据产物、零生成脚本、零展示层文件 ⇒ `docs/smoke-checklist.md` 数据层条目对象均不受影响,无需跑数据层冒烟;浏览器侧行为由 vm 测试 9/9+旧版反证覆盖。**上线验证点(给主控 §0 第三查)**:线上 `sw.js` curl 含 `v6-20261231-a` 与 `_staleGuard` 字符串即新版生效。

## 八、置信度过滤

另 2 个低分项(<80)已滤:①`_putStamped` 失败静默 `catch(()=>{})`(pre-existing,25 分,§10.3-①);②「24h 对齐日更节奏」的取值论证无回测数据支撑(设计拍板项,50 分,非缺陷)。

---

## 结论

**PASS**——三句 claim 亲验成立(9/9+反证红+diff 全量核+基线同数);边界对账差集 5 条均处置(2 条机制覆盖、3 条显式声明+报主控);同族膨胀登记准确、同意缓修独立单;§24 四查过,附 1 条不阻塞的「sw.js-only merge 版本串分歧」治理提示给主控。可进合并批。
