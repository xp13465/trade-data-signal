# thsc_* 概念指数采集静默失败根因报告(#467 RCA)

- 日期:2026-12-31 | 调研:researcher(只读) | 登记行:docs/pending-features-index.md #467
- 云上权威源:122.51.111.173 /home/ubuntu/code/trade-data(git=trade-data-signal@aa4d2437e, main)
- 结论速览:**同花顺年线接口服务端 12-24 起收紧反爬,17:50 采集串行连发被中途拦截;当日数据被 15:35 盘中快照反哺兜底(数值差≤0.005%),四层守卫全绿故零告警;真实损失=12 个概念官方序列行永不落库+主源退化静默 5 个交易日**

## 0. 口径订正(先对齐事实)

任务标题「概念成员采集」实为「**概念指数历史序列**」采集:
- 失败函数:`ak.stock_board_concept_index_ths`(概念板块指数日线),唯一运行时调用点 `app/collector/fetchers.py:803`(`_collect_ths_concept`,fetchers.py:800-844)
- 概念**成分股**(成员)走东财 BK 源(`app/collector/overlap_fetcher.py:10`,push2delay.eastmoney.com),不受本次故障影响
- 报错行原文(云上日志):`[fail] thsc_300008 ths_concept error: Length mismatch: Expected axis has 0 elements, new values have 12 elements`(fetchers.py:806 把异常拼进 `ths_concept error: {df}`)

## 1. 根因

### 1.1 报错签名解剖(代码实文)

akshare 1.18.64(云上 .venv 实测版本,与本地一致)`akshare/stock_feature/stock_board_concept_ths.py:124-209`:
逐年拉 `https://d.10jqka.com.cn/v4/line/bk_{clid}/01/{year}.js`(clid 从 q.10jqka 概念详情页 `input#clid` 取);**每个年 chunk 的解码失败被 `except: continue` 静默跳过**(:172-175);若全部年份都解码失败 → `big_df` 保持空 DataFrame(0 行 0 列)→ 末尾 `big_df.columns = [12 个列名]`(:196-209)抛出 `Length mismatch: Expected axis has 0 elements, new values have 12 elements`。

即:**该报错=这个概念的所有年份年线数据一个都没拿到**(被反爬拦截返回了非数据响应),不是列数变化。

### 1.2 失败模式=串行连发被反爬中途拦截(逐日日志实测)

云上 `data/logs/update_all_YYYYMMDD_1750.log` 逐日统计(grep `\[fail\] thsc_` / `\[  ok\] thsc_`):

| 日期 | ok | fail | 失败集合(按 indicators.yaml 配置顺序的位置) |
|---|---|---|---|
| 12-17~12-23(交易日) | 27 | 0 | —(全绿;12-21/22/23 已含 #401 代码) |
| 12-24 | 11 | 16 | 位置 12-27(连续尾部) |
| 12-25 | 15 | 12 | 位置 16-27 |
| 12-28 | 12 | 15 | 位置 13-27 |
| 12-29 | 11 | 16 | 位置 12-27 |
| 12-30 | 13 | 14 | 位置 14-27 |

关键结构:**成功集合永远是配置顺序的连续前缀,截断点逐日浮动在 11~15**。配置顺序(indicators.yaml:224-250):位置 1-11(机器人概念…数据要素)从不失败;位置 12-15(新能源汽车/光伏/锂电池/储能)间歇失败;位置 16-27 共 12 个概念(固态电池/低空经济/创新药/军工/量子科技/汽车芯片/MCU芯片/飞行汽车/氢能源/数字经济/元宇宙/军工信息化)**天天失败**。这是典型的「连发到第 N 个请求触发同花顺限流,之后全灭」截断,不是个别概念改名/接口变更(改名会是固定集合、且报 KeyError 而非 Length mismatch)。

### 1.3 单发请求验证(12-31 14:0x 云上探针,只读 GET)

从云上 IP(生产同视角)对同一年线接口单发请求:
- 天天失败的军工(300082,clid=885700):HTTP 200,len=19130,`quotebridge_v4_line_bk_885700_01_2026({"data":"20260105,2481.361,..."}` 正常数据
- 天天成功的机器人概念(300816,clid=885517):同样正常

**接口与响应结构没有变,单发不拦;只有 17:50 那种串行连发才被掐**。反哺用的 q.10jqka 快照(`stock_board_concept_info_ths`)与行业资金流(`stock_board_industry_summary_ths`)也天天正常——拦截只针对 d.10jqka 的 v4/line/bk 年线接口模式。

### 1.4 上游佐证(L47 社区查证)

- akshare 2026-12-12 提交 `59d6666ce`(发布 1.20.78)在同文件引入 `_parse_ths_year_line`,注释原文:「**返回的不是年线数据(如被反爬拦截)时报错,不跳过这一年**」;同提交对概念列表分页的注释原文:「**匿名访问只开放前 5 页,第 6 页起返回反爬脚本而不是表格,换 v 值、等待都无效**」——上游在 12 月中旬已明确记录同花顺反爬收紧(响应=反爬脚本,换令牌无效)。
- ths.js(Hexin-V 反爬令牌生成器)在我们 1.18.64 与最新 1.21.3 **md5 完全相同**(d7695e908a01f8fd6a9eafffae4b00ba)——上游没换令牌方案,升级 akshare 不改变请求模式(见 §4-P4)。
- 同期无社区 issue 直接报告本函数 12 月失败(GitHub issue 搜索仅 6 条旧 issue,最新 2025-03);上游 12-12 的处理即是最接近的社区先例。

### 1.5 我们侧 12-23→12-24 之间零变更(排除自因)

- 云上 main 提交时间线(git log --first-parent):12-19 23:05 `8f1f50750`(#403)→ **12-26 12:18 `a91435d70` 之间零推进**。即 12-23(全绿)与 12-24(首败)跑的是同一份代码。
- akshare 1.18.64 安装于 2026-09-12(stat .venv site-packages akshare/__init__.py),未升级。
- #401(12-19,涉 index_backfill/intraday_snapshot)只给概念快照加 15s 守护线程,不涉年线采集路径;且 12-21/22/23 三天带着 #401 全绿。
- thsc 配置自 2026-07-08(`0b5576d11` 新增 27 概念)后未动。
- 结论:**变更只能发生在同花顺服务端(12-23 17:50 ~ 12-24 17:50 之间收紧)**。

### 1.6 失败自我放大机制(现状为什么越堵越死)

`fetchers.py:803` → `_safe_call_guarded` → `base.py:188 safe_call(retries=2)`:每个失败概念会整函数重试 2 次(0.8s/1.6s 退避,远短于反爬窗口),每次=1 详情页+2 年线 GET ⇒ 失败概念各打 ~9 请求,16 个失败概念 ≈144 请求在已被拦截后继续轰炸,把拦截窗口顶得更久。概念间 throttle 0.6s 存在(safe_call 默认),但概念内 akshare 连发无间隔。

## 2. 影响面

### 2.1 用户可见数据零缺失(数据产物层实测)

- DB(云上 sentiment.db 只读):`index_daily` thsc_ 27 概念 12-18~12-31 每交易日全部 27 行(逐日 GROUP BY 计数实测)。
- 行来源:天天失败概念(如军工 thsc_300082)**12-23 起 source=intraday_snapshot**(15:35 盘中快照反哺,intraday_snapshot.py:1298 概念反哺 UPSERT);天天成功概念(机器人概念)source=collect(官方,次日 17:50 采集覆盖)。
- 官方 T+1 语义(index_backfill.py:26/216 注释):当日官方点次日才可拉 ⇒ 失败概念的官方行永远没机会落库(次日采集也失败)。
- 前端产物:static-site/data/industry-all-concepts.json 军工序列 data 到 20261231 共 1697 行,tail 值与 DB 逐位一致(如 20261230 close=1790.661119)。industry-3y-concepts/rotation/nextday_plan/simulate_trade/build_board_etf_map 等全部读 index_daily,行在、值同源,无缺图断线。

### 2.2 合成行 vs 官方值误差(数据说话,12 个交易日 × 2 概念全量对比)

军工(thsc_300082)/量子科技(thsc_300830)12-23~12-30 每日 DB 合成 close vs 官方年线 close:
| 概念 | 最大 |close 差| | 最大相对差 | pct 对比 |
|---|---|---|---|
| 军工 | 0.0873 点 | +0.0047% | 逐日全等(2 位小数) |
| 量子科技 | 0.0887 点 | -0.0041% | 逐日全等 |

合成公式 close=THS官方昨收×(1+板块涨幅/100)(index_backfill.py:280-283),涨幅 2 位舍入导致 ≤0.005% 级误差;open/high/low/amount 直接取快照官方值。**展示层误差可忽略**。

### 2.3 真实损失(为何仍要修)

1. 12 个核心概念 12-23 起官方序列行永久停留为合成行(不再被官方值覆盖),累计已 6 个交易日;
2. 历史缺口自愈能力丧失:年线窗口(400 天自动回填)对失败概念整体失败,任何历史修正/年 chunk 缺失(fetchers.py:815-823 已知 warn 类)无法自愈;
3. 主源退化完全静默 5+ 交易日,靠人工告警审计才发现——看门狗结构性缺口(§3);
4. 若未来快照源(q.10jqka 详情页)同挂,将出现真缺行(该场景 verify 会告警,「27 齐全」查存在性,行没了会红)。

### 2.4 失败概念分层名单(位置=indicators.yaml:224-250 顺序)

- 必失败 12 个(位置 16-27):thsc_308294 固态电池 / thsc_309115 低空经济 / thsc_308014 创新药 / thsc_300082 军工 / thsc_300830 量子科技 / thsc_308725 汽车芯片 / thsc_308300 MCU芯片 / thsc_309113 飞行汽车(eVTOL) / thsc_308491 氢能源 / thsc_308870 数字经济 / thsc_308752 元宇宙 / thsc_309128 军工信息化
- 间歇 4 个(位置 12-15):thsc_300008 新能源汽车(5 天中 2 败)/ thsc_301079 光伏概念(3)/ thsc_300733 锂电池概念(3)/ thsc_306380 储能(3)
- 从不失败 11 个(位置 1-11)

## 3. 看门狗缺口(静默链解剖)

四层全绿,任一层都不看「主链采集失败」:
1. **指数采集失败不进 collect_log**:runner.py:276-286 `_collect_one_index` 只 return + print(`[fail]` 行),log_collect 仅 metrics 路径调(runner.py:224-272)⇒ 前端采集健康度(queries.collect_health)不可见;
2. **verify 守卫查行存在性**:index_backfill.py:416-425 step3 只查 `SELECT close ... WHERE index_id=? AND date=?` 是否有行——反哺已写行 ⇒「[校验] 27 个概念指数今日齐全 ✓」(12-29 日志 line 740 实文);
3. **数据缺口看门狗查产物存在性**:check_data_gap_alerts 扫 static-site 产物 date/last_date(4235 行的 thsc 只是测试 fixture)——产物在 ⇒ 绿;
4. **采集退出码恒 0**:pipeline.sh「采集退出码=0(部分失败仍继续,非0不阻塞后续)」,runner.run 的 ok/fail 计数只 print(runner.py:379-382,verify 的 bk_fail 并进 ok/fail 后同样只打印)。

另:fetchers.py:810-823 的既有注释说明当年特意决定「分年 chunk warn 不进 collect_log 怕黄点」——那是观察型 warn 的口径;主链整段失败属真实故障,可见性应当相反,修复时需把这两类口径区分写清,不是回归。

## 4. 修复方案(§5.7 三件套)

### P1 采集修复(治根:让主链重新工作,挂 implementer)

**可修正依据**:①§1.1-1.6 全链(反爬拦截签名=Length mismatch/空 df;重试放大 9 请求/概念;截断点 11-15 浮动=阈值约在 22-30 个年线 GET);②仓内先例:intraday fetch_concept_realtime(intraday_snapshot.py:784-785)对同一供应商逐概念 throttle() 天天 27/27 成功;③单发请求通过(§1.3)。

**改动三件(fetchers.py:800 `_collect_ths_concept` 及其调用链)**:
1. **不盲重试**:`_safe_call_guarded(ak.stock_board_concept_index_ths, ...)` 增传 `retries=0`(safe_call 支持 retries kwarg 经 **kwargs 透传,base.py:188)——反爬拦截重试无效且放大 3 倍流量;瞬态网络错误的兜底由次日 400 天窗口自动回填承担(既有机制)。
2. **按需年份降量**:start_date 从恒定「date-400 天」改为「覆盖库内缺口的最小年份」——常规日(库已到 T-1)只拉当年 1 个年线 GET/概念,d.10jqka 年线 GET 总量 54→27,落在实测通过区间(12-25 曾通过 30 个)之下;有缺口时自动扩到所需年份(保留 400 天自愈能力,只是平时不重复拉)。注意:首行 pct=None 已有 fill_first_pct 根治(runner.py:157-164),动态窗口不引入新坑。
3. **连续失败熔断**:runner.py:357 串行 thsc 段,连续 3 个 Length mismatch 类失败 ⇒ 跳过当日剩余 thsc 概念并打一行聚合日志(不阻断 sw_/后续步骤;次日自动再试)。防止 §1.6 的 144 请求轰炸延长拦截窗口。

**实现预期(可观测 X→Y)**:
- 修复后首个交易日 17:50 run:`grep -c "\[fail\] thsc_" update_all_<当日>_1750.log` 从 12-16 → **≤2**;
- 次日 DB:12 个必失败概念自 12-23 起的行 `source` 从 intraday_snapshot → **collect**(官方覆盖),close 与官方年线 diff → 0。

**证据用例(独立可复现)**:
1. 修复当晚:ssh 云 `grep -c "\[fail\] thsc_" /home/ubuntu/code/trade-data/data/logs/update_all_$(date +%Y%m%d)_1750.log` 断言 ≤2;
2. 修复次日晚:`sqlite3 查询 SELECT source, COUNT(*) FROM index_daily WHERE index_id='thsc_300082' AND date>='20261223' GROUP BY source` 断言全为 collect;再对官方年线(§1.3 探针同款 GET)抽 3 日 close 对账 diff=0;
3. 产物层:`industry-all-concepts.json` 军工 data 尾部与 DB 一致(§2.1 同款检查)。

**失败判据(方案可证伪)**:若降量+熔断后连续 3 个交易日 fail 仍 ≥5 ⇒ P1 判失败,升级路径:概念间隔对 ths 源从 0.6s 提到 1.5-2s(仍失败再评估架构降级=「反哺为主源、年线仅低频回补」,属数据源语义变更须上报用户拍板 §23.7)。

### P2 看门狗补缺(治静默,与 P1 同批)

**可修正依据**:§3 四层绿链实文(runner.py:276-286 / index_backfill.py:416-425 / pipeline.sh 退出码语义 / 12-24~12-30 五个交易日零告警事实)。

**改动两件**:
1. `_collect_one_index`(runner.py:276)失败分支增加 `log_collect(date, iid, "warn", msg)`(指数失败进 collect_log ⇒ 前端采集健康度黄点可见;thsc 一日一次,不会 15min 轰炸);口径注明与 fetchers.py:813「观察型 warn 不进 collect_log」的区别(真实故障 vs 观察)。
2. check_data_gap_alerts(或既有告警族)加一条:当日 thsc_ collect_log warn/error 计数 ≥5 ⇒ 告警,dedup key 含日期与对象族(如 `thsc_collect_fail_{date}`,L60 规则:一日一条、恢复即闭环)。

**实现预期**:模拟主链失败(或等真实复发)时,当日采集健康度出现 thsc 黄点 + 一条邮件/飞书告警;主链恢复次日自动回绿(不再需要人工审计发现)。

**证据用例**:实施后单测喂 16 条 warn ⇒ 断言恰 1 条告警且 key 稳定;再喂次日 0 条 ⇒ 断言恢复通知(对齐 L60 用例范式,先打桩证明不发真邮件 §L48)。

### P3 回补(无需手工)

upsert_index_rows 整段覆盖语义已由数据证实(机器人概念 12-23~12-29 行由 intraday_snapshot 被次日 collect 覆盖,runner.py:144-154 「旧行为不变(全字段替换)」),修复后次日 400 天窗口重拉自动把 12-23 起合成行替换为官方值,P1 证据用例 2 即回补验收,**不做手工回填脚本**。

### P4 不建议项(诚实标注)

- **升级 akshare 到 1.21.3**:ths.js 同 md5、请求模式相同,**不解决本问题**;收益仅是失败信息更明确(反爬显式报错含响应前 100 字符)。升级涉全接口面回归风险,若要做须单独立项评估。session 复用(http.get 共享会话)或略微降低风控压力——**未验证**。
- **换数据源(东财概念指数)**:点数体系不同(THS 概念指数基点≠东财),历史序列会跳变,属已发布数据语义变更(§23.7 冻结契约),须用户拍板,不进默认方案。

## 5. 已验证方法/数据源清单

- 云上日志逐日统计(12-17~12-30 共 14 个 update_all log,ok/fail 计数+失败 id 集合全量对比,非抽样)
- 云上 DB 只读查询(index_daily thsc_ 27 概念逐日行数/source/数值;PRAGMA 列名核对)
- 官方年线原始响应样本(云上 IP 探针:ok/fail 概念各 1+军工量子科技全量对比=3 概念;含 clid 提取流程复刻)
- akshare 1.18.64 与 1.21.3 源码/ths.js md5 对比(PyPI wheel 抽文件)
- 上游 GitHub 提交 59d6666ce diff + issue 搜索(api.github.com 公开接口)
- git 时间线(云上 main --first-parent + 本地仓 #401 文件面)排除自因
- 产物层验证(industry-all-concepts.json 军工序列尾部逐位对 DB)

## 6. 未验证项(诚实标注)

- 同花顺精确限流阈值(不主动轰炸无法实测;只有「22-30 个年线 GET 通过、之后全灭」的间接区间)
- 降量+不重试+熔断后能否 100% 通过(须修复后实跑验证,故 P1 带 3 日连续判据+升级路径)
- 拦截响应体的确切形态(未捕获到 blocked 原文——触发它需要主动连发轰炸,不做;上游注释描述为「反爬脚本」)
