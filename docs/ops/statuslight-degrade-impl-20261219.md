# #402 状态灯「采集异常」红点不消小修·实施报告(2026-12-19)

实施:implementer agent | 分支 `feat/statuslight-degrade-20261219`(base=origin/main `8c9ed0d79`,base-fresh 校验 PASS)| 用户 2026-12-19 拍板「小修」。
排查全文(证据链):/tmp/statuslight-check-20261219.md(tester,2026-12-19 09:10-09:30)。

## 一、问题与根因(三验,§5.9)
1. **问题真实存在**:线上 overview.json(2026-12-19 09:12 curl,md5=fe032ddda1e60bea9965966d126d82c4)`collect_health.level=error`,唯一 item=`sentiment_r2_upload` TimeoutExpired;云上 collect_log 该 metric 每交易日 18:11-18:14 恰 1 条,12-16/12-15=3y、12-17=6m、12-18=all,message 只差文件名(tester 报告 §三.1,逐条 SQL/日志原文可反查)。
2. **根因已定位**:
   - 降级失效:`app/queries.py` 原 1940-1952 行,`WHERE metric_id=? AND message=?` 逐字匹配——文件名轮换 ⇒ 同 message 永凑不满 3 天 ⇒ 永不降级黄点。
   - 无恢复路径:`app/collector/intraday_snapshot.py` 上传成功从不写 collect_log ok ⇒ 18:11 超时 error 后虽由 deploy 段 16 秒兜底传成功(12-18 日志 1473-1555 行,R2 直链 6 文件 md5 与云上逐位一致),collect_health 取「当天最新一条」永远停在 error。
3. **修复机制可达**:①把匹配键换成「错误类型签名」后,轮换文件名的三条同源超时签名相同(实测见单测)⇒ 3 天凑满即降级;②成功补写 ok 后「当天最新一条」翻转为 ok ⇒ 红点消。均为判定/写入路径上的单点修复,无行为外溢。

## 二、改动清单(两处小改 + 一处可测性提取)
| 文件:行号 | 改动 |
|---|---|
| `app/queries.py:1246-1310` | 新增模块级 `_ERR_CLASS_RE`/`_err_signature()`(message→稳定错误类型签名:优先异常类名,退回去数字的冒号前缀)+ `_degrade_collect_items(conn, hrows, n_degrade=3)`(降级判据整块提取为可测函数) |
| `app/queries.py:2001-2010` | `overview()` 内原 1940-1952 行内联块替换为调用 `_degrade_collect_items(conn, _filtered)`;**匹配键由「metric_id+逐字 message」改为「metric_id+_err_signature(message)」**,3 天窗口/`status=error` 才降/`[持续X天 已知故障]` 前缀原意图全部保留 |
| `app/collector/base.py:162-183` | 新增 `log_collect_ok_recover(conn, run_date, metric_id, message)`:当日该 metric 已有非 ok 记录才补写一条 ok(防每 10min 轮膨胀),异常静默 False 不阻断采集 |
| `app/collector/intraday_snapshot.py:36,2219-2228` | `_export_affected_json` R2 上传段:`_total>0 且 _ok==_total` 时调 `log_collect_ok_recover` 写 ok 覆盖;`_ok<_total` 的 error 写入与**两条 print 轮日志记号原样保留**(链尾 `check_sentiment_r2_upload.py` 解析依赖) |
| `scripts/tests/test_402_statuslight_degrade_ok_recover_20261219.py` | 新增 11 用例(见 §四) |

前端零改动(§21 公示:本修非 track_score/评分/权重类算法,展示语义「红=当日异常/黄=已知故障/绿=正常」不变,app.js:12667 注释口径仍一致;grep `已知故障|持续.*天` 于 app.js 无降级规则描述文案,无过时公示)。

## 三、实现预期 vs 证据用例(§5.7,事先写定)
| 预期 | 证据用例 | 结果 |
|---|---|---|
| 轮换 message 的同源超时 3 天凑满降级黄点 | `test_degrade_rotating_messages_three_days`(12-16=3y/12-17=6m/12-18=all 三条生产原文) | PASS(items[0].status=warn,prefix=`[持续3天 已知故障] `) |
| 旧判据回归:同 message 连 3 天仍降级 | `test_degrade_identical_message_regression` | PASS |
| 新故障判别力:不同异常类型/仅 2 天/跨 metric 不凑数仍红点 | `test_no_degrade_different_error_types` / `test_no_degrade_only_two_days` / `test_degrade_metric_isolation` | PASS×3 |
| 兜底成功后 ok 覆盖让「当天最新一条」翻转,红点可消 | `test_ok_recover_covers_error_flip`(18:11 error → 兜底 ok → ORDER BY run_at DESC LIMIT 1 status=ok) | PASS |
| 当日无失败不写 ok(防日志膨胀) | `test_ok_recover_no_prior_error_no_write` | PASS |
| 成功分支真接线+轮日志记号不变 | `test_intraday_snapshot_wires_ok_recover` / `test_check_sentiment_r2_upload_parse_unaffected` | PASS |
| 新单测套件 | `pytest -q scripts/tests/test_402_statuslight_degrade_ok_recover_20261219.py` | **11 passed in 0.61s** |
| 全量(L52) | `pytest -q scripts/tests/` | 见 §六(报告落档时附末行) |

单测运行日=2026-12-19,无 today()/date.today() 写死日期字面量(用例日期全部显式传参,无 L51 时敏陷阱);被测 `log_collect_ok_recover` 内部 `log_collect` 的 `get_conn` 已 monkeypatch 指向 tmp_path 临时库,零生产库写入。

## 四、§23.2 同类错误面清单(修完整+排查同类)
「message 含轮转内容 ⇒ 逐字匹配类判据失效」+「成功不落账 ⇒ 状态无恢复路径」两个模式的同类面:
1. `app/queries.py` collect_health 其余判据:A 股指数陈旧误报复核(1924-1930 行)按 metric_id+关键词「指数今日数据缺失」匹配,无轮转内容,**无同类问题(不测:判据键稳定)**。
2. `scripts/retry_failed_metrics.py::get_failed_metrics`(L235-268):取「当天最新 status」,不按 message 匹配 ⇒ 降级改动零影响;反向受益——以前 sentiment_r2_upload 的 error 会进重试名单吃 "no config" 空转,现在兜底成功写 ok 后不再进(白转减少)。
3. `scripts/check_sentiment_r2_upload.py`(链尾 checker):只解析轮日志文本记号(`[intraday] sentiment R2上传 x/y`/`上传异常`),本次 print 行原样保留,**单测实测判定不变(测:parse_round_log 三形态 PASS)**;其 collect_log 无关。
4. `scripts/check_lhb_rzhb_deploy_needed.py`:collect_health 属易变剔除字段(VOLATILE_KEYS),只剔除不解析 ⇒ 零影响(不测)。
5. 其余 `log_collect` 写入点(grep 全仓):`a_width_zt_count/a_width_max_lianban/a_width_dt_count/a_amount_forecast` 等均「成功写 ok / 失败写 error」成对存在(如 intraday_snapshot.py:1777-1800),只有本段 sentiment R2 上传是「只写失败不写成功」的孤儿 ⇒ 正是本次修的点;**同类排查结论:无第二处「只写失败不写成功」的 log_collect 调用点**(grep `log_collect(` 于 app/ 全部 26 处逐一目检:ok/error 成对或 warn-only[设计如此,#84] 无遗漏)。
6. collect_log 读取方全集(grep `FROM collect_log`):queries.collect_health(改)、retry_failed_metrics(核对无影响)、backfill_direct_metrics/check_lhb(注释级引用)、smoke 相关——均无逐字 message 匹配 ⇒ 无第三处同类判据。

## 五、§23.3 举一反三清单(同数据源/同组件消费方+展示位)
collect_health 的全部展示位(数据源同一 overview.json 字段,N 展示位一致性天然保持,本修只改后端判定不改字段结构):
1. 桌面 hover 圆点 `static-site/app.js:12718-12739` `_renderCollectHealthDot`;
2. 手机端圆点 `app.js:12701-12715`;
3. KPI 卡角标 `app.js:17847`(`status==='error'`);
4. 灰态卡 `app.js:17643`(P0-1 数据诚信披露)。
四处均读 `collect_health.level/items` 原样渲染,降级(warn)与恢复(ok)后自动跟随,**无需前端改动**;§22 一致性:数据产物字段未变,不涉 R2/static-site 重跑链(export 时 collect_health 随 overview.json 常规重建)。

## 六、测试记录
- 新单测:`11 passed in 0.61s`(venv python,2026-12-19)。
- 全量 `pytest -q scripts/tests/`(2026-12-19 本机 venv,分支含 #399 登记改动基线):末行原样——
  `6877 passed, 7 skipped, 1 warning, 176 subtests passed in 994.51s (0:16:34)`(0 failed;对照 #397/#401 各 6882/6885 passed,差值来自各分支用例集不同,本分支为实测原样末行,未删改计数)。

## 七、边界维度清单(七轴,tester skill §5.3.1;供 reviewer §10.8 独立复核对账)
| 轴 | 测/不测 | 说明 |
|---|---|---|
| 输入域 | 测 | 签名输入:异常类名/无数值前缀/空/None/跨 metric;message 生产实测原文回放 |
| 状态组合 | 测 | error/warn 混合、warn 不降级(仅 error 降)、部分失败 `_ok<_total` 仍 error |
| 时序 | 测 | run_at 排序决定「当天最新一条」翻转(ok 晚于 error);3 天窗口按 DISTINCT run_date |
| 上下游依赖 | 测 | 链尾 checker 判据(parse_round_log)+ retry_failed_metrics 行为面(代码路径核对);export_overview 调用点形状守卫 |
| 极端值 | 测(部分) | 空消息/长轮换串(截断 80);**未测**:签名碰撞(两个真不同故障同异常类名)——降级为黄点非吞告警,风险可接受,显式声明 |
| 回退路径 | 测 | `_total==0`(无可传文件)不写 ok 不写 error;`log_collect_ok_recover` 异常静默 False |
| 并发与重入 | 不测 | collect_log 单行 INSERT,WAL sqlite 同库串行写;同既有一切 log_collect 调用点同险同护栏,无新增并发面(说明:既有生产形态,本次不引入新并发) |

## 八、上线链与遗留
- 本分支只含上述代码+测试+本报告;未动 static-site 源码(不涉版本串 bump,机制 C 不适用);agent 只 push feat,merge main 走主控 main-merge.sh。
- 观察锚点(上线后回核):下一交易日 ①若 18:11 同源超时再现,次日 20:35 轮起 collect_health 该 item 应翻 ok(红点当晚消);②若连续 3 交易日超时且无 ok 覆盖,应见 `[持续X天 已知故障]` 黄点——两条都不出现才算「永不黄/永不消」坏路径未根治。
