# A股看板项目专项规范

> 本文件是 `trade` 项目（A股情绪看板）的业务/数据/部署/定时任务专项规范，配合通用 `CLAUDE.md` 使用。
>
> - **通用工作模式**见同目录 `CLAUDE.md`（可移植，占位符待替换）
> - **角色拆分（2026-08-12）后本文件定位**：根 `CLAUDE.md` 已瘦身为共享核心（所有角色通用），主控专属在 <docs/main-governance.md>，角色专属在 `.claude/agents/` + `.claude/skills/role-*/`，本文件只承载**项目业务/数据/部署/定时任务专项**知识。通用 + 专项 + 角色 skill = 完整工作模式拓扑（见同目录 README.md）
> - 技术栈/公网/关键文件路径详见 memory `trade-sentiment-dashboard` 及项目 `NOTES.md`。

## 0. 项目概览 + 角色拆分后工作模式拓扑

- A股情绪看板，已上线生产。公网域名见 §2（推送与验证）
- 前端源码统一在 `static-site/`；后端 `app/`；数据产物 `static-site/data/*.json`；DB `data/sentiment.db` + `data/etf_national_team.db`（untracked，不进 git）
- compact 恢复第一动作：读 `TASKS.md` 会话状态小节 + `NOTES.md` 近期章节

### 0.1 角色拆分后各文件定位（2026-08-12，详见 <docs/role-based-context-research.md>）

| 文件/目录 | 定位 |
|---|---|
| 根 `CLAUDE.md` | **共享核心**（所有角色启动自动注入）：§0 角色速览/§1 开工先读/§6 中文/§5 调研/§18 防重犯索引表[L01-L28]/§22 一致性/§8 推送摘要/§14 稳定性摘要/§21 公示指针/§23 三铁律/历史归档/验收铁律 |
| `.claude/agents/implementer.md` 等 4 个 | **角色 agent 定义**（name/description/tools/model/skills 字段），body=角色 system prompt |
| `.claude/skills/role-implementer/SKILL.md` 等 4 个 | **角色专属规范全文**（经 agent 定义 `skills` 字段**启动全文注入**，确定性不依赖主动读）：implementer=原 §9(impl skill §1)/§21 公示/§8§14 操作/修bug三铁律/举一反三；reviewer=原 §15(rev skill §1-§4)/改动分级/smoke/数据校验/公示查证；researcher=调研方法论/防误判/§5.1 穷举回测/数据挖掘；tester=smoke/数据校验/curl 三查/一致性 |
| <docs/main-governance.md> | **主控专属规范全文**（§2/§3/§4/§7/§11/§15/§16/§19 + COMPACT 恢复 5 步），主控开工第一件事 Read，子 agent 永不读 |
| <docs/archive/CLAUDE-errors-2026-08.md> | **§18 教训原文全量归档**（28 锚点 L01-L28 + 经验 E01-E22 + 每日归纳），根文件只留索引表，`grep 锚点id` 反向追 |
| <docs/role-based-context-research.md> | 角色分上下文调研报告（用户反思触发，2026-08-12 建） |
| <docs/smoke-checklist.md> | P0/P1 主功能点 smoke 清单，reviewer/tester agent 读取执行 |
| `claude-work-mode/` | **可移植备份包**（通用 CLAUDE.md + 项目专项 + README），用于跨项目复用 |
| <docs/agent-quickstart.md> | 按任务类型 A-F 的操作步骤速查（按需 Read 型，非注入） |

## 1. 项目文件结构与落档（原 §7 专项）

- `NOTES.md`/`TASKS.md` 已拆分历史章节（2026-07-21）：历史章节（§1-§47，2026-07-06~07-20）归档到 <docs/archive/NOTES-history.md>；已完成项归档到 <docs/archive/TASKS-done.md>。主文件只保留近期章节 + 活跃待办 + 工作约定 + R2/全站性能待办。查历史在此二档
- smoke 清单落 <docs/smoke-checklist.md> 进 git，reviewer agent 读取执行
- 长任务 progress ledger 落 `.superpowers/sdd/progress.md` 进 git，跨 compaction 可恢复

## 2. 改完推送专项（§8 专项：域名/data 路径/deploy.sh）

- commit + push feat（不推=白干，别人无法验收）；merge main + push main 由主控 `<main-merge脚本>` 统一入口执行（机制 D：agent 只 push feat，不自行 push main）；commit message 末尾加 `Co-Authored-By: Claude <noreply@anthropic.com>`
- **不 add 根目录 `data/` 下任何文件**（`sentiment.db`/`etf_national_team.db`/`signal_stats.json` 保持本地 M/untracked 不推）
- **`static-site/data/` 是正常上线渠道，不是禁推对象**：前端读的线上数据产物，`scripts/deploy.sh` 设计就是 commit+push 它（git 历史有 `data update [all]` commit 为证）。后端新增 JSON 字段/新品种后**必须跑 `bash scripts/deploy.sh` 推数据上线**，否则前端读旧数据。deploy.sh 的 `git add` 只加 `static-site/data/` + min JS，不碰根 `data/`，安全
- **线上 curl 验证/测试优先用 `https://ss.fx8.store/`**（CF 主站，server: cloudflare，wrangler.jsonc Workers 绑定，push main 自动 deploy，支持 br 压缩 + `_headers`）；备站 `https://sss.sugas.site/`（GitHub Pages，trade-data-signal 仓库）；`https://s.sugas.site/`（MaoziYun 备站，**有 300MB 总大小限制，超了拒绝部署一直 404**，需瘦身到 300MB 以下才恢复）。**3 域名任一验证到新版即算上线 OK，不卡单域名 404**（2026-07-22 教训：曾整晚死磕 s.sugas.site 404 56 次忘 ss.fx8.store/sss.sugas.site 已上线）
- `ss.fx8.store`（CF Workers 主站）支持 `_headers`（CSP/HSTS preload/nosniff/X-Frame/Permissions-Policy）+ br 压缩，已上线；`s.sugas.site`/maozi.io（MaoziYun/3.17.0 非 Cloudflare）`_headers` 不生效，MaoziYun 自带 HSTS + meta referrer 兜底
- ⚠️ **force-with-lease / force push 是最后手段，不是首选**（2026-07-20 gz 方案B agent 违规致 intraday 回退事故）：non-fast-forward 时优先 `git fetch + git rebase origin/main + 重试 push`（deploy.sh L141-160 内置此机制），rebase 失败 abort 退出等人工处理。**agent 不得擅自 force-with-lease / force push，尤其推 main**；确需强推须主控确认
- ⚠️ **deploy.sh `git add static-site/data/` 通配会带入工作区残留旧文件**（2026-07-20 事故根因）：跑 deploy.sh 前确认工作区无旧版实时数据文件（尤其 `intraday_snapshot.json`，由 intraday-snapshot 定时任务独立 push，不被全量 deploy 带入）；export.py 不生成 intraday_snapshot.json，工作区里的旧版会被通配带入 commit 覆盖线上新版
- ⚠️ **盘中（09:30-15:30）不跑全量 export + deploy**：全量 export + deploy 限定 15:35 后（收盘后），盘中只跑 intraday-snapshot 定时任务推 intraday_snapshot.json。agent 接"跑全量 export"任务须先确认时点，盘中拒绝或等收盘（撞 intraday-snapshot 定时任务推 main = 互相覆盖事故）
- ⚠️ **agent 推理"X 文件在 Y commit 里"前先核对**（2026-07-20 事故误判）：用 `git show --stat <commit>` 或 `git log -- <file>` 确认文件实际是否在 commit 里、是哪个时点版本，不靠"Y commit 是 Z 时点跑的所以含 Z 时点数据"推理
- ⚠️ **验上线验功能生效层**（2026-08-05 教训）：代码在 main + 版本号上线 ≠ 功能生效。说"已上线"前 curl JSON 验数据层（字段有值/无旧字段残留）+ 让用户确认显示。教训：判断预估成交额已上线但 `amount_forecast={}` 空对象后端没写数值；信号过滤代码在 main 但 overview.json 旧版 `signals_today` 还有 `s.sentiment_cyb`
- ⚠️ **"功能 done"三查清单（唯一权威，2026-08-11 AI 预测前端漏上线教训补）**：验收"已上线/done"必须三查齐：①main 链含 commit（`git log origin/main` 含 hash）②数据层生效（curl 线上 JSON 字段有值/无旧字段残留）③**前端展示层上线（curl 线上 app.min.js/lab.js 含新功能 class/中文字符串）**。只验①②不验③=前端代码写了但从未 commit main+上线，用户看不到。reviewer 验本地 min ≠ 前端上线，reviewer PASS 后主控 §0 必须补验③

## 3. R2 存储架构准则（§8.1）

- **R2 是存储架构的结构决策，不按单文件大小临时判断**。新数据类别从第一天就走 R2 架构（upload_r2 清单 + 前端 dataUrl R2 fallback），不等变大才补
- **走 R2 的类别（满足任一）**：①全量品种多（100+ index/31 industry/100+ trade_sim/1000+ public_fund）②有大 range 历史序列（`-all/-5y/-3y` 单文件 >1MB）③类别整体大（index 48M/industry 54M/trade_sim 268M/lab 109M）
- **走 CF Workers Static Assets 的小文件**：单文件 <100KB 且类别总量 <5MB 的状态/监控小文件（alert.json/daily_metric.json/schedule_stats.json/alert_analyze_*.json 等），走 R2 反增延迟
- **upload_r2.py 5 个按前缀命令**（upload-lab/upload-index/upload-industry/upload-trade-sim[-json]/upload-public-fund）+ **1 个大小阈值兜底**（upload-data-large >=1MB，exclude industry-/public_fund）+ **upload-claude-backup**（signal-backup 私有桶 claude-backup/ 前缀，每日备份用）。大小阈值是兜底非主架构，**新数据类别优先按前缀建独立命令**，不依赖大小阈值
- **前端 dataUrl R2 fallback**：大 range 历史序列 `-(all|5y|3y).json$` 走 R2 `data/` 前缀；其他 R2 类别（industry/index/trade_sim/public_fund）用硬编码 `https://ssd.fx8.store/{prefix}/` URL
- **本地留引用**：upload_r2 上传后不删本地 `static-site/data/`，CF Workers 兜底+本地开发；大文件可 `.gitignore` 移出 git（本地仍留）
- **上线流程**：export.py 生成 JSON -> 末尾自动跑 R2 上传（`EXPORT_SKIP_R2=1` 跳过，deploy.sh 自己跑）-> git push 触发 CF deploy -> 前端 fetch（大 range 走 R2 直链，小文件走 CF）
- **新数据类别上线 checklist（2026-08-11 定，同 §22 三步同步）**：写 `static-site/data/` 的生成器必须同时接 ①R2 上传（upload_r2 清单或 export 自动）②staticdata 同步（**scripts/staticdata_sync.sh** 或跑 deploy.sh 覆盖）。尤其「只写 static-site/data + 调 upload_r2 不跑 deploy.sh」的独立生成器（如 gen_daily_brief.py），缺 staticdata 留旧版直到下次 deploy
- **判断 checklist（扫描 agent 用）**：①该类别是否有 upload-{prefix} 命令？②前端 fetch 是否用 R2 URL 或 dataUrl 走 R2？③upload-data-large exclude 是否含该前缀（防双副本）？三条齐全=架构合规
- **fetchJSON 全跳 gz**（2026-08-01）：app.js+lab.js `tryGz=false` 全跳 .gz，统一走 .json+CF br 压缩；根因 CF .gz edge cache max-age=14400 4h 滞后致 public_fund 暂无数据；本地/R2 保留 .gz 不删，前端只是不 fetch；.gz fallback 保留防御性但不触发

## 4. 单版前端铁律（原 §9）

- 前端源码统一在 `static-site/`（web/ 已删，不再双写）；`app/main.py` 挂载 static-site/ 到根 /，`/api/*` 读 DB 不变
- 改 CSS/JS 后跑 `scripts/build_min.py`（terser minify，仅 static-site/app.js+lab.js 2 对）+ `scripts/bump_asset_version.py`（md5 前 8 位破缓存）
- 本地开发：`cd /Users/linhuichen/code/trade-data && /Users/linhuichen/code/trade/.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000`（看页面+调 API）或 `python -m http.server -d static-site`
- ⚠️ **uvicorn cwd 必须是 trade-data/**（2026-07-20 方案B，根治线上读滞后镜像）：让 app/db.py 的 `.absolute()` 读最新主库 `trade-data/data/sentiment.db`，非 `trade/` 滞后镜像（仅 deploy.sh rsync 时同步）。生产采集脚本写入 `trade-data/data/`（云上 systemd timer 写云上数据目录），uvicorn 从 trade/ 跑会读滞后镜像致 export 漏数据（resolve 修复 commit f0f6df78 需 cwd 切 trade-data 才生效）。trade-data/app 是 symlink 指向 trade/app，代码不变。调试加 `--reload`
- ⚠️ **改 app.js/lab.js 必 bump sw.js CACHE_VERSION**（2026-08-07 补）：否则旧 Service Worker CacheFirst 缓存旧 app.min.js 致用户拿不到新代码（硬刷后退回旧数据）。build_min + bump_asset_version + **bump sw.js CACHE_VERSION** 三步缺一不可
- ⚠️ **min 版 JS 验证用字符串非变量名**（2026-08-07 补）：terser mangle 重命名 let 局部变量（`_compBarsHtml` 等），grep 验 min 版上线用 class 名/中文字符串（`kst-comp-fill`/分项构成/优秀）非变量名
- ⚠️ **export 输出路径同步**（2026-08-07 补，§9 cwd trade-data 衍生陷阱）：export.py cwd trade-data 写 JSON 落 `trade-data/static-site/data/`，但 deploy.sh 从 `trade/static-site/data/` 推 git，两路径不同步推旧版。export 后必须 cp 或确认 rsync 同步

### 4.1 前端部署/缓存/SW 更新防撕裂专项（§24，2026-08-14 P0 全站白屏事故根治）

- **版本串改「发布序号（日期+批次）」**：`scripts/bump_asset_version.py` 已由内容 md5 换为 日期+自增/哈希混合（每次部署强制换新串，内容相同也换），杜绝"指纹断链、旧缓存不清、不触发更新"死角
- **改前端源码必同 commit bump 版本串**：改 `static-site/app.js/lab.js/common.js/index.html` → **必须同 commit 跑 `scripts/bump_asset_version.py` + push + 验线上 index 引用 `?v=` 与实际文件内容 md5 一致**；禁止"源码改了版本串没跟着变"漏跑
- **SW 更新接管需「壳与芯配套 + 失败回退」**：`static-site/sw.js` activate 清缓存/接管前，先确认 app shell（app.min.js/common.min.js/index）已预缓存就绪；未就绪不接管不强推，失败回退旧 SW/旧缓存，绝不全白
- **数据全站同步（§22 三步）覆盖盘后核心产物**：overview.json/a-stock-3m.json 等盘后产物必须随 §22 三步同步到备站（GH/Maozi）或可靠 fallback 主站，备站不得缺核心文件
- **部署后自动校验「内容哈希==index版本串」**：deploy 链加 check（对 app/lab/common 每文件算 md5 前 8，与 index 引用比对），不一致即阻断上线，防孤儿快照再产生
- **事故根因**：版本串=内容哈希断链 + SW 更新裸崩 + 备站数据不同步（详见 memory `deploy-cdn-stale-snapshot-blue-screen`）

## 4.2 测试基准锚点专项（§5.4，trade 已定稿推荐最优组合定义）

> **当前基准版本定义（状态型）的权威 = memory `test-baseline-v112-anchor`**（每会话注入，含版本链对照/复现数字）；状态型内容留 memory/文档不进 skill（§5.4 原则），本节只保留行为纪律 + 项目定稿快照。

- **当前基准 = v1.1.7（2026-08-27，git tag @384005e222）**：AI 降亏默认基座 = **S06 动态模式**（a9/new15 按日切，快照单源禁自算；T 日收盘算 size_spread≤-3.524% 次日切 A 进攻王 a9，否则回 new15 防守，状态机快照单源生成、前端只读禁自算、缺快照 fail-open 不拦截+红字降级），一切回测/测试/挖掘/穷举前提 = 当前基准。v1.1.1「v1.1.0 推荐最优组合」、v1.1.5 NEW14 等历史版本为对照，不再作测试前提
- **历史定稿快照（对照用，非当前基准）**：v1.1.0 推荐最优组合 = AI宏 5+3+1 = 基础5[n2NovSpecialIndustry/excludeSpecialBear/janMidRating/janMidSpecial/k2c5HkChase] + 核心3[r7MayReinforced/excludeAuxCross/greedy15] + 1类回测剔除（债类/波段不入宇宙）= **8键+1类，总数9**；v1.1.5 = NEW14 十四键（hist 6 + 规则 8）。**裸 G（无 P≤3d，不可操作）不是基准**
- **② 测试前提 = 基准**：一切回测/测试/挖掘/穷举，**默认前提必须是当前基准**（memory `test-baseline-v112-anchor` 为准）。要测非基准口径（裸G/其他K档/其他P档/历史 fixed 口径/旧 v1.0.0 无 K2C5/静态 NEW14/NEW15/8键），必须**显式声明"非当前基准口径"** + 说明为什么测它 + 结论标注口径差异，不作为主推结论
- **③ 派单钉基准**：主控/所有角色派回测/测试/挖掘任务，prompt 必须写「测试基准 = current baseline（具体定义见 memory `test-baseline-v112-anchor`）」，防认知偏离。researcher 设计口径第一件事 = 确认基线落在基准上（能复现基准基线才往下，复现数字以记忆锚点为准）
- **④ 偏离=认知或派单错误**：测试结论若基于非基准口径且未显式声明，本质是认知偏离或派单遗漏（教训：2.0 挖掘第一轮用裸 G 测「剔除整象限 G -74,954」，用户质疑后核实确实是裸 G 不可操作口径，结论需重测）
- **⑤ 与 §5.1 关系**：穷举最大化（§5.1）指维度/子群穷举，不豁免基准口径——穷举是在基准组合前提下穷举待验证维度，不是把基准本身当可选项
- **⑥ 版本升级原则（§5.4⑥）**：动到 AI 推荐/降亏过滤核心默认组合/算法，必须发中间版本，同步更新：基准定义（memory `test-baseline-v112-anchor`）+ 前端默认值 + §21 公示 + README + 全部键集登记点（前后端+邮件链路白名单，主仓 18 处全量表见 docs/kelly/analysis/v115-new14-baseline-alignment-audit.md）+ 键集一致性机检 PASS；纯新增不影响默认行为的可不动基准版本。**v1.1.1 先例**：动到数据层人口口径（非默认组合本身）也须发版本标记，但不回测基准定义；凡动了默认组合/算法本身才升级测试基准定义。基准升级时，老版本组合不再作测试前提，但保留在 memory/文档供对照
- **⑦ 复现脚本同构对账铁律（§5.4⑦）**：凡「复刻前端逻辑」的复现/回测/对账脚本 = 第二份实现，前端改逻辑副本不自动跟、静默漂移是必然；任何进报告的核心数字发布前必须①同构对账机检（脚本输出 vs 页面真实渲染逐位对账，漂移即 FAIL）②页面实测锚点优先（无痕浏览器零 localStorage 实测，禁止预设"用户记错/切过档"）③报告复现段标注修复链（旧假数保留可反查）。涉复刻脚本/报告数字任务自验含「对账机检+页面实测锚点+复现段修复说明」，缺=验收不过
- **版本链对照**：v1.0.0（AI宏 4+3+1，无 K2C5，仅对照）→ v1.1.0（K2C5 并基础5，8键+1类）→ v1.1.1（K 档 by_k 人口对齐，纯展示层，基准仍 v1.1.0）→ v1.1.5（NEW14 十四键）→ v1.1.7（S06 动态，当前基准）→ v1.1.8~v1.1.19（均未动基准定义，测试基准仍=v1.1.7）；git tag -l 全量核对版本链，缺哪个先报用户确认再补
- **依据文档**：memory `test-baseline-v112-anchor`（权威）+ <docs/kelly/analysis/kelly-k2c5-return-quadrant-check.md> + `kelly-k2c5-exhaust-interaction.md`（主仓现用;包内旧 v110/v111 锚点已过时,不另行建档）

## 5. 切分支保护 DB（原 §10，2026-07-14 已根治，作历史教训留存）

- 历史隐患：`data/sentiment.db`（80MB）+ `data/etf_national_team.db` 曾进 git 跟踪，切分支时 git 用旧版覆盖污染 DB，致 2026-07-14 事故（收盘快照丢失）
- **2026-07-14 已根治（commit 8e3f5fa）**：两 DB 移出 git（git rm --cached + .gitignore），现 untracked。线上全是 `static-site/data/*.json` 静态产物，不依赖 DB
- 切分支现在不会再碰 DB（untracked 文件 git 不跟踪）
- **教训（派 agent 同步分支时注意）**：DB 仍 tracked 时，checkout 切到另一分支会触发 git 用该分支版本覆盖本地 DB。正确同步 main 的方式 = 避免本地 checkout，用 `git fetch origin && git push origin feat/xxx:main` 或 reset，而非 `git checkout main && merge --ff-only`（中间态 checkout 仍 track DB 的分支会复现事故）
- 绝不能 `git restore data/sentiment.db` / `git checkout -- data/sentiment.db`（若不慎重新 add）
- **注脚（机制 D,现权属）**：上述 `git push origin feat/xxx:main` 是历史场景（DB 仍 tracked）下的同步手段；**当前** merge main + push main 一律由主控 `<main-merge脚本>` 统一入口执行,agent 只 push feat 分支,不自行执行本命令（机制 D,详见 §2）

## 6. 生产稳定性 P0（§14 专项：定时任务时点全清单）

- **核心一句话：生产稳定性是 P0 第一要素**。项目已上线生产（ss.fx8.store/sss.sugas.site/s.sugas.site + ssd.fx8.store R2），定时任务撞车会导致线上数据覆盖事故/DB 锁/用户看到错误数据，是不可逆生产故障
- **任务冲突检查不应由用户提醒才做**。每次派任务/设 cron/推 main 前**必须主动查定时任务清单**——**生产定时任务全在云上 systemd timer（ssh 云上 `systemctl list-timers`；云上 `/etc/systemd/system/*.timer` 单元文件手动管理，git pull 不更新），本机 mac 纯开发不跑定时任务（launchd 已废弃，查 `launchctl` 是错的，详见 memory `local-dev-cloud-prod-split`）**。列当日盘后任务时点，确认新任务不撞，并**主动给用户时点建议**（不等用户问"会不会冲突"）
- **核心冲突类型**：① 推 main（intraday-snapshot 15:35/20:35 + update-all 17:50 + deploy）vs 另一推 main = 互相覆盖事故（§2 已有 2026-07-20 gz 方案B事故）② 写 DB（评分/采集）vs 同 DB 任务 = DB 锁/progress 撞 ③ 采集脚本并发 = 限流空转
- **盘后定时任务时点（15:35/16:00/16:30/17:50/20:35/22:00 等）不推 main 不写 public_fund.db**；**盘中（09:30-15:30）不跑全量 export+deploy**（§2 已有）
- **安全窗口：23:00 后**无推 main/评分/采集任务（3:17 pf-score-weekly / 5:00 us-stock-morning 不写 public_fund.db），大型实施任务放此窗口
- **agent 只 push feat 分支，不碰 main（机制 D）**：agent 不 push main，盘后时点（15:35/16:00/17:50/20:35/22:00 ±5min 缓冲）与 cron 任务撞车由主控 `scripts/main-merge.sh` 统一检查拦截，agent 无需也不得自行判断 main 时点（避撞=主控 merge 入口职责）
- **盘中 push main 不避 intraday**（2026-08-10 R2 迁移后：盘中 intraday-snapshot 走 R2 上传、不推 main，盘中 push 代码 main 不避 intraday 时点）；仍避盘后 `<update-all 时点>` update_all deploy 推 main non-ff 竞争——该避让由主控 `<main-merge脚本>` merge 入口统一检查拦截，agent 只 push feat 不 push main（机制 D）

### 6.1 定时任务时点表（时点清单为参考;权威实况 = 云上 systemd timer,ssh 云上 `systemctl list-timers` 核对）

| 任务 | 时点 |
|---|---|
| intraday-snapshot | 盘中 09:25/09:35/.../11:32 + 13:01/13:05/.../15:02（每 10min 共 27 次）+ 15:35 + 20:35 |
| update-all | 17:50 |
| pf-score-daily | 16:00 |
| public-fund-daily | 16:20 / 17:00 |
| backfill-evening | 16:35 / 21:00 / 02:00 |
| lhb-backfill | 18:50 / 19:30 |
| lab-auto | 19:00 |
| futures-backfill | 19:45 / 21:20 |
| etf-national-team | 20:07 / 21:30 |
| daily-summary-supplement | 20:30 |
| **daily-brief**（AI 速递，gen_daily_brief.py） | 20:40 |
| public-fund-full | 22:00 |
| ~~public-fund-estimation~~（已退役 #437b 2026-12-25，上游下线/0 行） | ~~10:00 / 11:00 / 13:30 / 14:30~~ |
| rzhb-backfill | 08:00 / 19:15 |
| public-fund-quarterly | 03:00 / 04:00 / 07:00 |
| pf-score-weekly | 03:17 |
| us-stock-morning | 05:00 |
| pf-stage0-nav / overview / risk / manager | 01:43 / 02:17 / 02:33 / 02:47 |
| gold-night | 02:40 |
| schedule-monitor | 每 15min（:00/:15/:30/:45） |
| monitor-72h | 每 30min（:10/:40） |
| self-heal | 每 15min 偏移（:07/:22/:37/:52） |
| etf-track-index / feishu-listener | 事件/常驻（非定时） |
| claude-self-backup（com.claude.self-backup） | 每日 03:17（backup_claude_self.sh） |

> 核心冲突时点记忆：**15:35/16:00/17:50/20:35/22:00**（旧文档/§14 摘要常用，等同上表 5 个）。

## 7. 主功能回归复查（原 §15 专项：数据产物）

- **数据产物完整性校验**：被多模块读的关键 JSON：`board_etf_map.json`（空 key 占比 <30%）/ `overview.json`（a_amount 非空）/ `intraday_snapshot.json`（collected_at 今日）等。生成脚本跑完自动校验，超标 fail 不让 deploy（`check_data_integrity.py` deploy.sh 前置，已接入）。扩展 `collect_health` 到数据产物
- **task-reviewer 子 agent**：每次代码改动 push 前派独立 reviewer agent，不看新功能，专看"改动可能影响哪些老功能"（grep 改动文件被谁引用 + 跑关键老功能点），不占主控上下文
- **关键功能 smoke 清单**：维护 P0/P1 主功能点清单（首页 KPI 角标/指数表现 ETF/分时图 hover/情绪分/信号/策略实验室入口等），每次上线前 reviewer agent 跑一遍 curl 数据层 + 关键交互文字描述验证，失败项立即修
- **2026-08-06 教训**：`board_etf_map.json` 因 `etf_index_map.json` 缺失常 27/72 空数组，致指数表现模块 ETF 展示全失效（"全部无ETF"），用户发现时已上线。根因是某改动让数据产物损坏但无校验拦截。此 bug 触发本规范建立。教训对应 C 级（数据产物损坏），非显示改
- **smoke 清单落档**：主功能清单+数据校验规则放 <docs/smoke-checklist.md> 进 git（非 memory），reviewer agent 读取执行
- 模型只文本不能看 UI，回归验证用 curl JSON 数据层 + 关键交互文字描述 + 让用户确认显示三层

## 8. §22 数据一致性铁律项目专项（用户视角多展示位必须一致）

- **核心一句话：用户在N个展示位看到的数据必须统一**。不管内部层级（overview.json / board_etf_map.json / concepts.json），用户看到N处必须一致。只有一致才是最好的解释，文件不一致或缓存不一致都会产生误解
- **用户原则（2026-08-09 用户原话）**："不管层级 我的理解是。作为用户 3个展示位看到的数据一定要统一。比如不能存在文件不一致or 缓存不一致。都会产生误解。只有一致才是最好的解释。你的所有策略都只决定更新频率or排序。但是一旦更新肯定是3处一起同步"
- **本项目展示位映射**：量子科技类 top1/stable_top1 等关键字段在 overview.json（首页）+ board_etf_map.json（指数表现 ETF）+ concepts.json（概念）三处展示；R2/CF 缓存两套
- **所有策略只决定何时更新or如何排序**：stable_top1滞回/排序/更新频率等策略只决定更新时机或排序，**一旦更新必须N文件+N缓存（R2/CF）同步**。不能文件不一致（一个新版一个旧版）or 缓存不一致（R2新CF旧）
- **机制（权威）**：export/deploy 时校验N文件版本一致（关键字段如量子top1/stable_top1），不一致阻断或告警。**算法改动重跑数据产物时，列所有依赖该数据产物清单逐个确认"重跑+同步static-site+R2"三步完整**
- **事故例（2026-08-09 量子科技3展示位不一致）**：§18 索引记录；教训=算法改动重跑数据产物必须三步同步，一条不落
- **与 §15/§18 互参**：§15 防改坏、§22 防不一致、§18 记教训

## 9. §23 三条铁律项目验收口径

### 9.1 README 维护（23.1 项目现状）

- README 现状：功能亮点（信号灯+降亏toggle/AI速递/自动交易等）+参考与致敬（数据挖掘方法论/多 Agent 协作 traderagent/AI 预测 DeepSeek/自动交易 easytrader→thsautoorder/公开数据源致谢 a-stock-data 等）各段已建，后续新功能按段归属补
- 本项目引用外部资产清单（触发 23.1）：a-stock-data/easytrader/thsautoorder/tradingagents/DeepSeek/pysubgroup/mootdx/baostock/akshare/R2/CF Workers 等
- **验收口径**：实施 agent 自验含「grep README 确认本功能描述+致敬已补」，reviewer 查 README 同步，漏=验收不过

### 9.2 修 bug 三铁律项目例（23.2，2026-08-11 备站多模块异常触发）

- 触发场景：备站（sss.sugas.site）多个功能模块同时异常（公募基金 tab 暂无数据/指数表现加载失败刷新无用/凯利回测 signal_kelly_backtest.json Failed to fetch/信号实验配对排行加载失败等），若逐个打地鼠只修用户报的那几个=违反本规范
- ①**修完整**：修 bug 前先 grep 前端全量数据依赖 + curl 多处状态码列全同类异常（尤其备站 sss.sugas.site 走 R2 兜底链路）
- ②**自测完成**：修复后自测用户报的模块 + 同根因其他模块 + 跨展示位 §22 一致性，自验列测试清单
- ③**排查同类**：同文件类型/同 fallback 链路/同上传通道的其他文件（如本次 signal_kelly 未传 R2，要查所有新数据类别是否都传 R2——对照 §3 checklist）
- **验收口径**：修 bug agent 自验须含「同类错误面清单+逐项自测结果」，reviewer 查同类覆盖，漏=验收不过

### 9.3 举一反三项目例（23.3，2026-08-11 走势图切换触发）

- 触发场景：用户问"走势图轻量/完整切换为什么首页没效果"，现状=切换只接了 ETF 评分弹窗 1 个消费者，首页 sparkline/KPI sparkline/分时图都没接入
- 本模式/数据源/组件还被谁用：全站所有走势图渲染点（ETF 评分弹窗/首页 sparkline/KPI sparkline/分时图）+ 所有数据一致性展示位（§22 三展示位）
- **验收口径**：实施方案 agent 自验须含「同模式/同数据源/同组件还被谁用+相关展示位清单+逐项覆盖结果」，不只做用户点名处；reviewer 查举一反三覆盖，漏=验收不过

### 9.4 团队协作项目例（23.4）

- 开工前先查 <docs/pending-features-index.md>（已落档未开发功能索引，团队共享地图）同模块项
- 同模块多任务不许"后覆盖前"；冲突/依赖/过时**一开始就暴露**上报主控
- 本驱动源（凯利回测/首页 AI 过滤/前端展示）的历史待办索引项，写代码前先 scan，冲突先上报

### 9.5 入样宇宙规则项目专项（23.6，防"隐式规则未公示"再犯）

- **单一事实源**：宇宙规则（入样信号白名单、入样依赖=board_etf_map key+track_score、排除类别=债类/情绪/全球商品利率/港股行业/空数组、自我 ETF 唯一例外 cgb_10y_etf）声明于 `config/universe_rules.yaml`；回测与校验脚本从它读，首页从后端注入的运行时标记读
- **首页 1:1 遵从**：首页 AI建议 top-K（app.js _dayItems 过滤，含排除 sell/sell_stop_loss）必须从回测侧读入样标记 `_bt_in_universe`（queries.py 注入，等价回测 _build_best_etf 判定），禁止前端自行重算宇宙；lab.js 凯利区数据源=回测产物天然对齐，防回归点=禁止前端自算
- **对称校验**：`scripts/check_universe_alignment.py`（挂 deploy/check_data_integrity 同链）自动比对：overview 每信号 _bt_in_universe ⟺ board_etf_map 重算入样判定逐条相等；overview 候选 ⊆ 白名单；signal_kelly_trades.json 无债/波段/情绪/商品/港股行业记录；yaml 声明排除类别 ⟺ map 实际缺失 key 集合；FAIL 阻断上线
- **变更联动 8 步**：改回测标准→重跑 `build_board_etf_map.py`→重跑 `signal_kelly_backtest.py`→重跑 export（queries.py 注入标记）→首页自动跟随（读标记不改前端选择逻辑）→同步公示→跑对称校验→§22 三步同步（R2/static-site）后上线
- **公示强制（§21 扩展）**：宇宙规则属算法逻辑，must 同步更新 purpose-notes.js lab.sigkelly + lab.js AI仓位建议 tooltip + app.js AI建议 badge tooltip；存量规则存在即须公示

### 9.6 版本功能冻结契约项目例（23.7）

- trade 已发 v1.0.0/v1.1.0/v1.1.1，已上线功能冻结，改历史功能必须用户确认（纯 bug 修复例外，走 §23.2）
- 做性能/测试时发现 bug/历史遗留：不得默认修也不得默认忽略，必须上报完整证明链路（现象/根因/影响/证据/修复方案）问用户确认
- 新增功能默认不改变既有默认行为（新 toggle 默认关、新档位不覆盖默认值）

## 10. 数据产物/采集脚本/定时任务速查

- **数据产物**（static-site/data/*.json）：overview.json（首页核心）/ board_etf_map.json（指数表现 ETF 评分）/ concepts.json（概念）/ intraday_snapshot.json（分时快照）/ index-*.json（指数全量+历史 range）/ industry-*.json（31 行业）/ trade_sim-*.json（策略实验室回测）/ public_fund-*.json（公募基金）/ signal_kelly_*.json（凯利回测）/ daily_brief.json（AI 速递，gen_daily_brief.py 生成）/ alert.json/daily_metric.json/schedule_stats.json（监控小文件）等
- **采集脚本**：collector 系列（mootdx/baostock/腾讯多源）、index_backfill.py（指数补采）、futures/rzhb/lhb 回填、pf-stage0 系列（公募基金分阶段）、gen_daily_brief.py（AI 速递，deepseek，schedule 默认关）
- **定时任务**：见 §6.1 定时任务时点表
- **R2 上传链路**：export.py 自动跑 / upload_r2.py 按前缀命令 / staticdata_sync.sh（staticdata 同步）——见 §3

## 11. 子 agent 教训（原 §11 专项：具体 agent id，精简留存）

- **2026-07-15 教训 a194f/afe9**：a194f 曾只写"开始"641 秒不回写进度致盲区；429 后误判原会话终止重派 afe9 从头跑，浪费 a194f 已查的上下文。实际 task-notification note 明说"can resume"，429 和卡死都优先 resume——配额恢复后第一动作是 SendMessage resume 原会话，不是重派
- **2026-07-15 a5c6**：改名反复 came to rest，SendMessage 推进 3 次才完成；阈值可降到 240 秒
- **2026-08-07 ETF盈亏4轮振荡**：中途改口径停旧派新，SendMessage 让旧 agent 继续致误操作反向（a11439db9 拒绝大重构 -> 改派 a00f4f2c8b 成功）
- 最新教训索引：L01-L28 全文在 <docs/archive/CLAUDE-errors-2026-08.md>（根 CLAUDE.md §18 索引表可反向追）

## 12. 其他项目专项 memory 速查（开工现读）

以下为高频引用的项目专项 memory（非全部），开工现读 `~/.claude/projects/-Users-linhuichen-code-trade/memory/MEMORY.md` 索引：

- `trade-sentiment-dashboard` - 项目入口指针：技术栈+公网+关键文件路径，开工先读 3 文件
- `export-syspath-rootcause` - export.py sys.path 根因；DB UPDATE 须同时写主库+镜像
- `export-output-path-sync` - export 输出路径同步（§4）
- `cf-workers-large-json-404-r2-fallback` - ss.fx8.store 对 5MB+ 大 JSON 返回 404，前端走 R2 直链 ssd.fx8.store
- `deploy-verify-3-sites` - 3 域名任一验证到新版即算上线
- `asset-version-cache-busting` / `bump-sw-version-with-appjs` - 改 CSS/JS 后破缓存 + bump sw 版本
- `production-stability-p0` - 生产稳定性 P0 第一要素
- `intraday-snapshot-schedule` - intraday 时点设计（上午 11:32/下午 15:02 收尾，每 10min 共 27 次）
- `verify-feature-live-not-code-in-main` - 验上线验到功能生效层
- `verify-minjs-use-string-not-varname` - min 版 JS 验证用字符串非变量名
- `r2-arch-by-category-not-size` / `r2-optimize-after-generate` / `r2-upload-from-trade` - R2 架构按类别非按大小 + 生成后即走 + 从 trade 跑
- `compact-recovery-checklist` - compact 后第一动作 5 步
- `daily-brief-deepseek` - AI 速递已切 deepseek（非 glm），key 在 trade-data/.env 非 git；2026-08-10 第一阶段后端已上线，前端首盘小结展示待续
- `main-governance`（memory 索引） - 主控开工第一件事 Read <docs/main-governance.md>
