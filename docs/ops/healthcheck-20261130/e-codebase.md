# 域 E 体检报告:代码库健康与遗留债(2026-11-30)

> 范围:scripts / app / ops / a-stock-data / config / docs 的 Python 代码(618 个 .py,排除 .venv/node_modules),外加 CI 与云上生产侧只读核对。
> 方法:grep + Python AST 静态扫描 + GitHub Actions API + 云上 ssh 只读 + PyPI API。
> 后台任务声明:本次唯一转后台的 find 命令(ID bvts6p4sk)已 exit 0 完成,无残留后台任务。
> 只读声明:本次未改任何文件、未删任何东西、未跑 git gc/prune。云上 ssh 只执行 ls/grep/systemctl cat 等只读命令。
> 诚实标注:①CI 失败的具体日志内容拉不到(public 仓无 token 调 logs 接口),只能看 job/step 状态;②except pass 只做抽样(12 处),未逐条全量审;③本机未跑全量 pytest(CI 749s 数字取自 API 的 step 计时);④前端 JS 不属本域,未查。

---

## 一、问题清单(按严重度)

### P0(立即致命)
无。本次没有发现会立刻导致线上故障的代码层问题。

### P1

**P1-1 子 agent 快速上手文档仍把回测基准写成 v1.1.0,而当前基准是 v1.1.7**
- 现象:`docs/agent-quickstart.md` 是派单时给子 agent 看的"第一份引导"。第 7 行头注写「最后更新 2026-08-16(补 §F 回测/挖掘基线= v1.1.0 基准)」,第 252 行写「回测/挖掘第一件事=确认基线落在 v1.1.0 基准…默认前提 = AI宏 5+3+1 = 8键+1类」。按这份文档,子 agent 会把 v1.1.0 当基准做回测/挖掘。
- 证据:
  - `docs/agent-quickstart.md:7`(v1.1.0 基准)、`:252`(整段 v1.1.0 口径与 8键+1类数字)。
  - 当前基准权威:`memory test-baseline-v112-anchor.md:3` 明确「⭐当前基准=v1.1.7(2026-08-27,git tag@384005e222):AI降亏默认基座切 S06 动态模式(a9/new14 按日切)」;version 链从 v1.1.0 到 v1.1.20 都在同一文件。
  - 活文档扫描:同类旧基准只剩这一份是"指导性活文档";其余 v1.1.0 命中都在 `docs/parallel-cost-benefit-2026-08-18.md` 等历史报告/计划里(按规范不追改)。
- 影响:直接违反 CLAUDE.md §5.4③「派单钉基准」的落地链——派单 prompt 若抄这份文档,子 agent 会用 8 键静态口径跑回测,结论不可作为主推(§5.4② 非基准口径必须声明)。这是"文档带错口径"型风险,不是当前线上故障,但会让后续回测白跑。
- 根因:基准定义迁到 memory(状态型)后,agent-quickstart 这份"操作型"文档没跟着改;文档最后更新停在 2026-08-16,而基准在 08-27 升到 v1.1.7。
- 建议修法:把第 7 行头注与第 252 行整段改为「基准以 memory test-baseline-v112-anchor 为准(当前 v1.1.7),本文不复制口径数字」;或者直接删掉 252 行的 8键+1类数字,只留"去 memory 查"的指针。
- 预期收益:消除一条会污染回测结论的输入源;以后基准再升级不用改两处。可机检方式:把「agent-quickstart 内出现 v1.x.y 基准字面量」加进文档漂移闸门的规则(docs 里"基准"+"v1."组合判 FAIL),挂 merge 链。

### P2

**P2-1 requirements.txt 装不全,灾难恢复按它装会缺 baostock 等核心依赖**
- 现象:`requirements.txt` 只有 17 行(7 个实包 + 注释),代码实际 import 的 pandas / numpy / requests / baostock / Pillow / markdown / lark_oapi / beautifulsoup4 / qrcode / edge-tts / pdfplumber 等都没写。
- 证据:
  - `requirements.txt`:fastapi / uvicorn / akshare==1.18.64 / mootdx==0.11.7 / stockstats==0.6.8 / pyyaml / python-dateutil / mini-racer / rcssmin。无 baostock、无 pandas、无 numpy、无 requests。
  - 代码 import 频次(AST 扫 scripts+app+ops,非测试):pandas 50 处/47 文件、requests 24 处/19 文件、numpy 17 处/15 文件、baostock 9 处/5 文件。
  - `pip show baostock`:Requires=pandas,Required-by 为空 ⇒ baostock 不是任何包的传递依赖,不写进 requirements 就装不上。
  - 云上实装(只读 ssh):baostock 0.9.3 / pandas 3.0.5 / numpy 2.4.6 / pyarrow 25.0.1 / akshare 1.18.64 / mootdx 0.11.7 ⇒ 现网是装齐的,缺的只是"清单"。
  - akshare 依赖链(传递带出):beautifulsoup4/curl_cffi/html5lib/jsonpath/lxml/mini-racer/pandas/requests/tabulate/tqdm/urllib3/xlrd ⇒ pandas/numpy/requests 属传递依赖,装 akshare 会带;baostock 不会。
- 影响:按 requirements 从零恢复(备用机接管/新环境)后,采集链 import baostock 直接 ImportError,Pillow/markdown/lark-oapi 相关功能同样缺。属"灾难恢复装不起来"型遗留债。
- 根因:依赖靠历史手工 pip install 演进,清单没跟着代码 import 同步。
- 建议修法:把上述包补进 requirements(版本按云上实装钉死:baostock==0.9.3、pandas==3.0.5、numpy==2.4.6、requests==2.34.2、pyarrow==25.0.1、Pillow、markdown、lark-oapi、bs4、httpx、pdfplumber、qrcode、edge-tts);或加一个"代码 import 名 → requirements 名"的机检脚本挂 CI。预期收益:灾难恢复可复现;新环境一次装齐。

**P2-2 CI 的 ci-gate 发现窗口太短,导致发布被跳过(近 19 天 2 次)**
- 现象:11-18 与 11-23 两次 `Deploy to GitHub Pages` 在「等待同 SHA 的 CI 质量门禁」步骤失败,deploy job 被 skipped。CI 本身后来是 success。
- 证据:
  - 11-18 run `44214164585`(SHA 0b6cb7861425):ci-gate 01:13:45→01:17:02 失败(197s),同 SHA 的 CI Quality Gate 到 01:24:16 才成功;attempt 均为 1(不是重跑掩盖)。
  - 11-23 run `45291966951`(SHA f4015bb695b9):ci-gate 23:48:36→00:02:11 失败(815s),CI Quality Gate 00:02:53 才成功。
  - 代码:`scripts/check_release_ci_gate.py:184-213`。`discovery_deadline = started + min(timeout, 120)`(第 187 行),第 209-210 行「同 SHA CI 运行发现超时」直接 FAIL。`started` 是脚本启动时刻,前面 checkout 约 50s + setup-python/setup-node 约 12s(取自 CI step 计时),留给"在 GitHub API 里发现同 SHA 运行"的净时间只有 ~60s。GitHub 的 workflow runs 列表接口有索引延迟,60s 不够。
  - 11-18 的 197s ≈ checkout 50s + setup 12s + discovery 120s + 轮询缓冲,与这条路径吻合。11-23 的 815s 不符合这条路径(可能是等待中 API 返回了非 success 的中间态或 main 头校验;具体报错日志拉不到,标"待日志确认")。
- 影响:该 SHA 的 Pages 部署被跳过,线上 Pages 停在上一版;靠后续 push 的 deploy 追平。11-23 23:48 是当天最后一次 push(API 只查到该 SHA),意味着那次发布确实没上去。属"发布静默漏一次",不是数据错误。
- 根因:discovery 的 120s 预算从脚本启动算,没扣除 checkout/setup 的固定开销;且 `--timeout` 默认 2100s 但 discovery 单独 120s,两者不同步。
- 建议修法:①discovery_deadline 改为「首次拿到 API token 后」开始计时,或把 discovery 预算提到 300s;②在 discovery 失败时把"正在等待的 workflow 名/SHA/已等秒数"打进 stderr(现在只有一句通用文案)③给 deploy job 加一次自动重试(失败后 sleep 60s 重跑一次门禁)。
- 预期收益:发布跳过率从 2/19 天降到接近 0;失败时日志能直接定位是"没发现运行"还是"运行失败"。

**P2-3 .py 侧没有硬编码路径防回潮闸门(ratchet 只扫 .sh)**
- 现象:#195/批5 的 ratchet 只覆盖 shell。`.py` 里仍散落 mac 路径字面量,靠云上 unit 的 Environment 兜底。
- 证据:
  - `scripts/check_repo_paths_ratchet.py:44` `SCRIPTS = ROOT/"scripts"`;`:136` `for p in sorted(SCRIPTS.rglob("*.sh"))` ⇒ 只枚举 .sh;`:121-123` 的 PATTERN/MAC_DEFAULT 也是 shell 赋值形态。
  - 全仓 .py 命中 `/Users/linhuichen` 共 346 行:docs 212 / scripts 105 / app+ops+a-stock-data+config 29。
  - scripts 内排除 tests 后 86 行;按 AST 过滤掉注释/docstring 后,27 个文件的**代码行**含 mac 字面量,其中 10 个被 `.sh` 调用(生产候选):check_large_json_excluded / check_version_consistency(仅 help 文案)/ feishu_ws_listener / gen_daily_brief / gen_kelly_mode_s06_state / large_json_excludes / notify / sensenova-rotate-proxy-kimi / staticdata_write_guard / upload_r2。
  - 生产可达性逐个核过:①upload_r2.py:5158 有云上回退(默认 mac 路径不存在 .git 时用 `GIT_REPO-staticdata`,云上该目录存在);②staticdata_sync.sh:32 / staticdata_backup_async.sh:52 的 STATICDATA_REPO 是 `$(dirname GIT_REPO)/trade-data-signal-staticdata` 推导,不是 mac 默认;③gen_kelly_mode_s06_state 的调用方 s06_snapshot.sh:117 显式传 `--repo/--git-repo`;④fetch_news/gen_daily_brief 的 MAIN_REPO 由云上 unit 设(43/48 个 service 设了 MAIN_REPO);⑤feishu_ws_listener 与 sensenova-rotate-proxy-kimi 不在云上任何 unit 里(本机工具)。⇒ 当前生产**不因这些字面量直接坏**。
  - 云上兜底覆盖:48 个 trade-*.service 中 47 个设 `Environment=REPO=`、43 个设 `MAIN_REPO=`、0 个设 `STATICDATA_REPO=`。
- 影响:与 #195 .sh 病灶同族——env 一丢,脚本拿 mac 路径去 cd/调 python,rc=127,且 notify 同源哑掉。现在 .sh 侧有棘轮兜住,.py 侧是敞口。
- 根因:ratchet 立项时只把 shell 当治理对象;.py 默认值在"15 个数据型脚本收编 data_root/code_root"那批里部分处理,但没有清单/闸门。
- 建议修法:①把 ratchet 扫描面扩到 `scripts/**/*.py`,复用同一"代码行 + 白名单"语义(注释/docstring 豁免);②生产可达的 10 个先迁到 data_root()/code_root() 或 env 必需;③把"云上 48 个 unit 的 REPO/MAIN_REPO 覆盖率"做成机检(只读 ssh 或快照),env 缺失即告警。
- 预期收益:消灭"env 丢失→哑弹"这一整类故障;ratchet 从 60 个 .sh 扩到 510 个 .py,防新脚本回潮。

**P2-4 生产入口脚本测试盲区 15/84(约 18%),含锁看门狗**
- 现象:被 .sh 调用的生产入口 .py 有 84 个,其中 15 个在全部测试文件里一次都没被提及。
- 证据:
  - 方法:从 scripts/**/*.sh 提取 `scripts/<名>.py` 引用得 84 个;在 scripts/tests(293 文件)+ ops/monitoring/tests 全文中查名字。
  - 未覆盖清单:check_doc_staleness、check_fade_keys_alignment、check_large_json_excluded、check_universe_alignment、export_accum_nav_map、export_alert_analyze、export_etf_score_list、export_fund_score、feishu_chat_hook、feishu_missed_fetch、gen_etf_index_map、lock_watchdog、sensenova-rotate-proxy、sensenova-rotate-proxy-kimi、systemd_timeout_gradient_audit。
  - 其中生产价值高的:lock_watchdog(盘中快照锁看门狗,intraday_snapshot.sh:47 每轮调用)、export_fund_score(公募评分导出,每日 16:20 链)、gen_etf_index_map、systemd_timeout_gradient_audit(超时预算机检)。
  - 对照:顶层 scripts/*.py 共 194 个,测试文本提及 133(68.6%)、未提及 61(31.4%)。
  - 测试规模:scripts/tests 293 文件 / 3575 个 test 函数。
- 影响:这几条链路改坏没有测试兜底;lock_watchdog 判活逻辑错了会导致盘中快照永久跳过或误杀。
- 根因:测试按"新功能带用例"演进,老运维脚本没补。
- 建议修法:优先给 lock_watchdog(锁判活:活进程持有→跳过、死锁→清理)与 systemd_timeout_gradient_audit(纯逻辑机检)补单测;export_fund_score 可用 fixture 产物的形状断言。预期:生产入口覆盖率 82%→90%+。

**P2-5 依赖版本三方漂移(本机 / 云上 / CI)**
- 现象:CI pin 的版本、云上实装、本机 venv 三家不一致;akshare 落后 PyPI 约 2 个月。
- 证据:
  - pandas:本机 3.0.3 / 云上 3.0.5 / CI `pandas==3.0.5`(.github/workflows/ci.yml:188)。
  - baostock:本机 0.9.2 / 云上 0.9.3。
  - akshare:三方均 1.18.64;PyPI 最新 1.20.70(2026-11 查)。stockstats 0.6.8 vs 最新 0.6.14;rcssmin 1.2.2 vs 1.3.0。
  - numpy/pyarrow 三方一致(2.4.6 / 25.0.1)。
- 影响:本机跑绿 ≠ CI 绿 的一个已知来源(§8 已有先例:pandas 数值差异可能造成断言漂移)。akshare 落后会让东财/同花顺接口的小改动得不到上游修复。
- 根因:requirements 未钉全(见 P2-1),各环境各自装。
- 建议修法:requirements 钉到云上实装版本作为唯一真源;本机按它重建 venv;akshare 升级单独立项(需先跑采集回归,不能顺手升)。
- 预期收益:消除"本机绿/CI 红"的依赖面差异。

### P3

**P3-1 宽泛吞异常 142 处(`except Exception: pass`)**
- 证据:AST 扫 scripts+app(非测试)得 142 处 `except Exception/BaseException: pass`;另有 200 处 `except <具体类型>: pass`。
- 抽样 12 处均属合理容错:upload_r2.py:539/1355/1442/1486(关闭连接/删除旧 multipart/stale 对象,幂等下轮重试)、2050(stale 对象清理)、ops_monitor.py:948/954/956(读 ref/packed-refs、关闭 socket)、self_heal_core.py:658/710(通知失败但已写 audit/state)、util_atomic.py:47/69(删临时文件)。
- 影响:当前抽样未见掩蔽真故障;但 142 处无统一"吞了要记一行"的约定,新增代码容易照抄成静默失败。
- 建议:不批量改(风险大于收益);新代码 review 时要求 `except Exception` 分支至少 `log.debug/warning` 一行;把"新增 except Exception: pass"列进 reviewer 检查项。

**P3-2 未使用 import 36 文件 46 处**
- 证据:AST 扫 scripts+app+ops(非测试),排除 `__future__`/`__all__`/字符串引用后:36 文件 46 处。抽样 app/queries.py 的 `load_config/_ma3_consec_below/_ma3_pick_top_etf/_safe_float` 实为给测试的 re-export(test_ma3_filter_20261121.py:25-30 从 app.queries 导入),不是死代码。
- 影响:极小(不影响运行);会让"依赖关系"看起来比实际复杂。
- 建议:不专项治理;若做,先用 `ruff --select F401` 跑一遍人工过 re-export 白名单。

**P3-3 旧分析文档引用已删除脚本(死链 4 份/抽样 60 份)**
- 证据:docs 非归档 md 中 >45 天未改的 843 份,抽最旧 60 份查 `scripts|ops|app` 路径引用,4 份含失效引用:docs/alert-design.md(引用 app/compute/alert_score.py 与 app/compute/alert_reason.py,两个路径都不存在;实际 alert_reason.py 在 app/ 根)、docs/kelly/analysis/kelly-analysis.md(signal_kelly_rebucket.py)、kelly-ai-predict-hit-method.md(rebackfill_daily_brief.py)、kelly-strategyAB-exhaustive.md(5 个 strategyAB_* 脚本)。
- 影响:读者按文档找脚本会扑空;这些是分析报告,属历史记录,按规范可不追改。
- 建议:在报告顶部加一行"脚本已归档/改名"注记即可,不改正文。

**P3-4 孤儿手动脚本 6 个(3%)**
- 证据:scripts 顶层 194 个 .py 中,无 .sh 调用、无其他 py import、无 `__main__` 的 6 个:alert_digest_delivery / check_north_gap_backfill / hold_days_sweep / loss_rules / r2_capacity_measure / r2_list_prefix。
- 核实:loss_rules 是 importlib 动态加载(overfit_monitor.py:578-581),不是孤儿;其余 5 个是纯函数库或手动运维工具(头部注释写清用途),不是死代码。
- 建议:不动。

**P3-5 collector 数据库脚手架重复(6 份 get_conn + 6 份 init_db)**
- 证据:app/collector 下 get_conn 6 个版本(baostock_daily:179 / etf_national_team:581 / fapi_daily:131 / mootdx_daily:161 / public_fund:497 / stock_daily:98,每个 7-11 行)、init_db 6 个版本(5-10 行);另有 `_now` 完全相同 6 份、`init_db` 完全相同 4 份(AST 源码 hash 比对)。同名顶层函数跨 4+ 文件共 47 个,但多数在 a-stock-data/backtest_* 历史脚本里。
- 影响:改连接参数(超时/PRAGMA)要改 6 处,漏改即行为不一致。
- 建议:抽 `app/collector/db_common.py`(get_conn/init_db 单实现),collector 统一引用;属重构,不紧急。

**P3-6 任务索引单文件 634KB**
- 证据:`docs/pending-features-index.md` 634,908 字节,顶部堆了多段「最近更新(前)」历史滚动日志(如 L43-44 两段各上千字)。
- 影响:每次读索引都要整文件加载,上下文成本高;历史段与"当前状态"混在一起,人找状态要滚很久。
- 建议:按 §5.3 核心保留原则,把顶部历史滚动段移进 `docs/ops/` 归档,索引只留"当前状态表 + 指针";可机检:文件 >300KB 或"最近更新(前)"段数 >5 时 WARN。

---

## 二、优化建议(带数据)

**O-1 CI 提速:把 749s 的 pytest 拆两路并行**
- 数据:CI Quality Gate 的 quality-gate-static job 总 827s,其中「⑧ 算法核心 pytest」单步 749s(90.6%);checkout 50s、其余 12 个机检步骤合计 <25s。3575 个 test 函数 / 293 文件 ⇒ 平均 0.21s/用例。
- 建议:用 `pytest-split` 按文件分 2 shard(两个 job 并行),预计该步骤 749s→~400s,workflow 总时长 827s→~480s。每次 push 4 个 workflow,其中 3 个要等 ci-gate ⇒ 反馈窗从 ~15 分钟降到 ~9 分钟。
- 预期收益:每天约 10.5 次运行 × 4 workflow × 省 5-6 分钟 ≈ 每天省 3.5-4 小时机时(public 仓免费,收益是反馈速度与开发吞吐)。
- 风险:shard 拆分要保证没有跨文件顺序依赖(L56 教训:测试有环境变量泄漏)。先按"文件级 split + 两个 shard 各自全绿"验一轮再上。

**O-2 把文档漂移闸门扩到"基准版本号"**
- 数据:check_doc_staleness.py 扫描 336 个文件 PASS,但它只查 launchd/15:33/废弃 unit 名,不查基准版本。agent-quickstart 的 v1.1.0 就是这样漏掉的。 <!-- staleness-ok: 历史陈述(此处描述闸门自身的检测范围,非调度口径) -->
- 建议:在 check_doc_staleness.py 加一条规则:活文档(排除 archive/analysis/ops 历史)里出现「基准」+ `v1\.1\.\d` 的字面量即 FAIL(豁免"历史"上下文)。预期收益:基准升级时强制同步文档,不再靠人记。

**O-3 ratchet 扩到 .py(承接 P2-3)**
- 数据:.sh 侧已 60 个 MIGRATED、0 基线;.py 侧 27 个文件含代码行 mac 字面量、无闸门。
- 建议:同一脚本加 `--include-py`,先建 PENDING_BASELINE(27 个文件),新代码回潮即 FAIL;逐批迁移后收紧。
- 预期收益:一次投入,永久防 .py 回潮;与 #195 的治理语义完全一致。

**O-4 云上 unit 环境变量覆盖率机检**
- 数据:48 个 service,REPO 覆盖 47/48、MAIN_REPO 43/48、STATICDATA_REPO 0/48(后者由脚本推导,合理)。缺 REPO/MAIN_REPO 的 1+5 个 unit 是潜在哑弹。
- 建议:把"每个 trade-*.service 必须含 Environment=REPO/GIT_REPO"做成只读巡检(云上 systemctl cat 快照 + 本地断言),缺即告警。
- 预期收益:env 丢失从"下一轮定时任务失败才发现"提前到"当天巡检发现"。

---

## 三、查了没问题(证覆盖面)

1. **代码债标记注释 = 0**:全仓 `# TODO/# FIXME/# HACK` 只命中 1 条——`app/collector/industry_extras.py:61` 的 `# TODO(换源)`,而且它已有完整处置记录(资金流已换同花顺、换手率已换 baostock,注释写明"东财解封后可回切")。其余 186 处 "todo" 全是业务词(飞书待办 append_todo_to_tasks、任务归档 live_todos、采集 runner 的 todo 集)。
2. **文档时点/调度口径机检 PASS**:`python3 scripts/check_doc_staleness.py` 扫描 336 个文件,`✓ 文档时点/调度口径一致性机检通过`,exit 0。
3. **服务登记数一致**:`load_registry('/Users/linhuichen/code/trade')` 返回 47 行,与 `ops/monitoring/tests/smoke_local.py:144` 的 `registry_services==47` 断言一致。
4. **云上 unit 引用脚本 0 缺失**:遍历 /etc/systemd/system/trade-*.service 里的 /home/ubuntu/code 路径,全部存在。
5. **云上代码与本地 main 同步**:云上 `git log -1`=ee0aa38687b99b7afa15e359ecef680f67dc78b4(2026-11-29 23:38),与本地 main 最新 commit 一致。
6. **云上关键时点与文档一致**:systemctl list-timers 66 个 timer,存在 16:00 / 17:50 / 20:35 / 22:00;scripts/README.md:142-144 写的 17:50 主采、周日 22:30 错峰、20:00 兜底均能在排程中找到对应项。
7. **CI 近 19 天 200 次运行**:97+87=184 success、9 failure、7 cancelled(约 4.5% 非绿)。真代码红只有 1 次:11-13 run 43379091403 的「⑧ 算法核心 pytest」失败(已修,之后无同类);其余为 deploy ci-gate 竞态(2 次,P2-2)与 Operations monitoring 的 smoke/并发取消。
8. **upload_r2 的 5 处吞异常是幂等清理**:关闭连接、删除失效 multipart、清理 stale 对象,失败静默留待下轮,符合设计。
9. **孤儿模块核实为假**:app/collector/fx_history.py 被 test_fx_contract_20261111.py 导入,不是死代码;loss_rules.py 被 overfit_monitor.py:578-581 通过 importlib 动态加载。
10. **CI Python 版本 = 3.11**(7 处 workflow 全部 3.11),云上 Python 3.11.15,本机 3.11 —— 主版本一致。

---

## 四、覆盖面与方法说明

- 扫描对象:scripts(510 py + 全部 sh)、app(71 py)、ops(22 py)、a-stock-data(14 py)、config、docs(212 处 py 命中)以及 docs 下 843 份非归档 md。
- 方法:
  - grep 精确计数(硬编码路径、TODO 标记、import 名);
  - Python AST 静态分析(except pass、同名函数、源码 hash 去重、未使用 import、str 常量里的 mac 路径);
  - GitHub Actions REST API(200 次 run 的 conclusion/attempt/step 耗时);
  - 云上只读 ssh(systemctl cat / list-timers / grep unit / git log / pip 版本);
  - PyPI JSON API(akshare/mootdx/stockstats/mini-racer/rcssmin 最新版);
  - 实跑只读机检脚本 check_doc_staleness.py 与 load_registry()。
- 未覆盖/局限:
  1. CI 失败的具体日志文本(public 仓 logs 接口需 token),11-23 那次 815s 失败的精确报错未取证,已标"待日志确认";
  2. except pass 只抽 12 处,未逐条 142 审;
  3. 未跑本机全量 pytest(CI 749s 取自 step 计时);
  4. 前端 JS/TS 代码健康(域 D);
  5. 云上 journalctl 深挖(域 A/B);
  6. a-stock-data 历史回测脚本的死代码治理(14 个文件,研究性质,按规范不动)。
