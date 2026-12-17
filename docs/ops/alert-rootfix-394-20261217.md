# 飞书告警根治批 #394(2026-12-17)实施报告

> 派单: 用户 2026-12-17 拍板「干」; P1+P2+history_overwrite 三件确定性修复(12-15 诊断报告
> `/tmp/alerts-rootcause-20261215.md` 的 P1/P2/history_overwrite 项)。P3 过拟合阈值标定
> 不在本批(单独立项未批)。分支 `feat/alert-noise-rootfix-20261217`, 只 push feat 不碰 main。
> 残留后台任务声明: 云上只读排查 grep(ID `beoe46dcd`, 输出一直为空, 不再需要)——由主控 TaskStop。

## 一、三验复核结论(§5.9: 复核仍成立 → 修复 → 证据用例)

### P1(成立 4/4, 修复形态=云上装机动作, 本批不含代码改动)
| 验 | 结论 | 证据 |
|---|---|---|
| 脚本存在 | `scripts/migrate_large_json_out_of_git.sh` 117 行: 硬顺序①upload-large-json(R2 私有桶)②`git rm --cached`;脚本自己不 commit;幂等;`--dry-run` 支持 | 读全文(本机 worktree) |
| 仓位置 | 生产 staticdata 仓在**云上** `/home/ubuntu/code/trade-data-signal-staticdata`(本机镜像已停更 11-30, 本机跑无意义) | ssh 只读 `git log -1` |
| 断档仍存在 | 最近成功 commit 2026-12-04 02:02(**13 天**);积压 185 文件 118,127,835B | 云上 `git log --oneline -3` + `git status --porcelain \| wc -l` |
| 闸门拦的文件 | 唯一超 20MB 阈值文件=`data/overfit_monitor_ext.json` **21,350,818B** 且 tracked(`git ls-files` 实测);`--check-staged` rc=1 原因=largejson;「staticdata 超阈值」告警 12-17 01:45/05:11/08:01/14:01 每轮仍报 | 云上闸门自检 + 告警台账 |

⚠ 复核发现(不确定性如实标注): 迁出 git 治「staticdata 仓 commit 被拦 ⇒ 灾备断档」;但**过拟合监控 unit exit=1 的根因是 R2 backup_catchup 上传预算**(ext.json 20MB protected-versions backup_write 1026s 撞 1379s 工作预算, journalctl 12-14/12-15 exit=1;12-16 21:52 成功自愈一次)。**迁出 git 对该 unit 无直接治疗作用**(它不走 git);ext.json 迁 R2 私有桶后 protected-versions 上传对象是否随之变轻(>20MB 走 upload-large-json 单键通道)待装机后次日观察, 不预设结论。

### P2(成立, 键名/对象与派单描述有出入, 如实上报)
- 派单锚点描述「check_data_integrity.py:2697 / verify_r2_standalone_stale」——实测 `check_data_integrity.py:2697` 只是注释引用;真实告警键定义在 `scripts/upload_r2.py`(`verify_r2_standalone_stale` L7589 附近 / `verify_r2_mass_mismatch` L7538 附近)。
- **实测事实**(告警台账 12 月): ①`verify_r2_mass_mismatch`(146 个不匹配, fund-nav 100)=每周 2-3 条直发(12-07/12-14/12-15 17:1x-17:2x, dedup 24h 压制后);②`verify_r2_standalone_stale` 12 月 2 条直发(12-05/12-12 21:52)+12-17 00:58 入摘要, **对象=独立链产物**(etf_national_team-*/schedule_stats.json/overview/export 系 25 个), 非 fund-nav。
- 两键根因同族(正主链当日未跑/滞后, verify 抢先兜底, 每次自愈每次报)。**修法按派单执行**(12-15 诊断建议①=fund-nav 门控), standalone_stale 对象族的治理见「举一反三」§四。

### history_overwrite(部分成立: 「即时发」前提已过时, 残余噪声根源=摘要多行)
- notice 级 10-28 起已 `defer_digest` 进 23:25 摘要(ledger 10-27 后 0 条直发证实)——派单「从即时发降级进 23:30 每日摘要」的一半已经存在。
- 残余刷屏根源: 摘要 buffer 幂等键=subject 哈希(`notify.py --defer-digest` 走 `key=None` ⇒ `_ledger_key_of(subject, None)`, notify.py:843/:3267), 而 subject 含「N 条(消失X/出现Y…)」波动数字 ⇒ 每轮重算都是新条目 ⇒ 同日 25 个变体逐条入摘要(x25 刷屏)。另 reason 缺省 over_budget=「超当日类别预算」标签(语义错位, 但只是标签)。
- 「拉高当日预算」选项被舍弃的原因: 该条目根本不走预算 gate(defer_digest 直入摘要), 调预算无治疗作用;选「改动最小」=subject 归一化。

## 二、改动清单与证据用例(§5.7: 预期达成判定)

### 改动 1: `scripts/upload_r2.py`——P2 fund-nav 时窗错位门控
- 新函数 `_fund_nav_primary_ran_today()`(cmd_verify_r2 前): 读 `data/.r2_fund_nav_state.json` 的 `updated_at`,本地时区日期==今天 ⇒ True(已跑);文件缺失/无字段/坏 JSON ⇒ True(**fail-open**, stderr 一行可反查, 宁多报不弄瞎真故障判别维度, memory: alert-denoise-keep-fault-discriminator)。
- `cmd_verify_r2` mismatches 段: `label=="fund-nav"` 且正主未跑 ⇒ **自动补传照做**(漂移防护/自愈不变)但 `total_mismatch_found` 不计, 打结构化日志含 `(#394 P2)`;正主已跑 ⇒ 一切照旧(真故障照报)。
- 实现预期: verify 抢在 18:00/21:39 正主链之前跑时, fund-nav 抽样 100 的 mismatch 不再触发 `verify_r2_mass_mismatch`(51 个 mismatch < 阈值 50 不告警的判别由测试锁定)。
- 证据用例: `scripts/tests/test_394_verify_r2_fundnav_gate_20261217.py` **5 passed**
  - 判定函数四态(今日/昨日/缺失/坏 JSON)
  - 未跑: 51 个 mismatch 全量补传 + 0 条告警 + 门控日志
  - 已跑: 51 个 mismatch ⇒ 1 条 mass_mismatch 告警(subject/ledger_key 断言)
  - fail-open: 坏状态 ⇒ 照发 + stderr 留痕
  - 判别力负控: 门控 stub 成「恒已跑」(等价删门控)⇒ 未跑场景也告警 ⇒ B 用例判别力成立
  - 实现坑(供复用): nav_bucket 是 protected 键, `_check` 走 `SafeWriter.get` 真实 GET(old_read)——测试须打桩 `r2_safe_write.SafeWriter`(照 test_253 E 段先例)

### 改动 2: `app/history_audit.py`——notice 级 subject 归一化
- `_alert`: critical 通道**零改动**(subject 保留数字, 即时发);notice 通道 subject 归一化为
  `[历史行改写-提示] {src_table} 历史行被重写(当日多轮, 计数见 x N 与审计表)`
- 同表同日多轮 ⇒ 摘要 buffer 幂等合并成**一行**(bump_hits 显示「x N (最近 HH:MM)」), 首条 body 保留量级与样例明细;**审计表 `history_overwrite_audit` 逐条落库零改动**(派单要求: 只改通知通道)。
- 实现预期: 同日 x25 个变体 ⇒ 摘要 1 行 + hits=25。
- 证据用例: `scripts/tests/test_394_history_notice_digest_merge_20261217.py` **5 passed**
  - 两轮不同量级 ⇒ 同 subject 逐字一致(幂等键=subject 哈希的前提成立)
  - 不同 src_table 不被合并(判别力)
  - critical 回归: subject 保留「3 条(消失3)」/severe=True/defer_digest=False
  - audit 逐条落库(通知与审计解耦)
  - 端到端: 真实 `notify._absorb_to_digest`(key=None 同参路径)两轮 ⇒ buffer **1 行 + hits=2**
- 同批断言更新(合法行为变更面, 非删断言): `test_252_trades_wipe_rootfix_20261014.py` 两个用例盯旧 subject 数字, 已改为「断归一化 subject + 量级断言移 body」, 判别力保留(单独跑 18+ 全绿)。

### P1(代码零改动, 云上装机动作)
见 §五 云上生产动作清单。

## 三、全量测试(原样末行, L56)

- 第一轮(改动后): `2 failed, 6849 passed, 7 skipped, 1 warning, 176 subtests passed in 992.66s`
  (2 failed = test_252 两个旧 subject 断言, 上文同批更新)
- 第二轮(断言更新后): `6851 passed, 7 skipped, 176 subtests passed in 984.41s`(0 failed, EXIT=0;完整输出 `/tmp/pytest394-round2.txt`)

## 四、举一反三清单(§23.3: 同模式告警还有谁)

| # | 同模式对象 | 现状 | 处置 |
|---|---|---|---|
| 1 | `verify_r2_standalone_stale` 独立链产物脱节(etf_national_team-*/schedule_stats/overview/export 系 25 个) | 与 fund-nav 同根因族(独立上传链滞后, verify 抢先), 12 月 2 条直发 + 12-17 入摘要 | **不擅自动**: 独立链无统一「正主已跑」时刻参照(各链排期不同), 需逐链设计参照系;列入待办交主控拍板是否立项 |
| 2 | `verify_r2_mass_mismatch` 其余通道(all-data/data-large/index/etf-hist 系) | deploy 间隔内本地重写 vs R2 滞后的时窗错位同族 | 已有 24h dedup + 阈值 50 压制(每周 2-3 条);fund-nav 门控是第一个「按正主链时刻参照」的通道, 其余通道的日更时刻分散, 是否逐通道门控需主控拍板 |
| 3 | 「设计即提示」类告警(signal_daily 型别漂移 ~85 行/天 notice 等) | 已走 defer_digest 进摘要 | 本批 subject 归一化已治其摘要多行形态;若仍嫌摘要行数多, 下一步是摘要内同类目聚合(notify 层, 另立项) |
| 4 | 「超当日类别预算」标签错位(history_overwrite notice 的 reason 缺省 over_budget) | defer_digest 直入不走预算 gate, 标签语义错位(非 L2 超预算) | 属显示语义问题, 不产生告警量;随 #394 归一化后摘要仅 1 行, 观察摘要可读性再定是否值得动 notify 层 |

## 五、云上生产动作清单(P1 装机, 由主控执行, 本 agent 不擅自 ssh 云上做 git 类操作, L61)

前置确认(只读):
```bash
ssh -i ~/tdsignal.pem ubuntu@122.51.111.173 'cd /home/ubuntu/code/trade-data-signal-staticdata && git log --oneline -1 && git status --porcelain | wc -l && ls -la data/overfit_monitor_ext.json'
```
执行(云上, 按脚本硬顺序):
```bash
# 1) dry-run 预览(确认只动 overfit_monitor_ext.json, 且 R2 私有桶上传计划在列)
ssh -i ~/tdsignal.pem ubuntu@122.51.111.173 'cd /home/ubuntu/code/trade-data-signal-staticdata && bash /home/ubuntu/code/trade-data-signal/scripts/migrate_large_json_out_of_git.sh --dry-run'
# 2) 真跑(先 upload-large-json 到 R2 私有桶, 再 git rm --cached;脚本不 commit)
#    STATICDATA_REPO 默认 dirname(GIT_REPO)/trade-data-signal-staticdata, 云上布局一致, 可不传
ssh -i ~/tdsignal.pem ubuntu@122.51.111.173 'cd /home/ubuntu/code/trade-data-signal-staticdata && bash /home/ubuntu/code/trade-data-signal/scripts/migrate_large_json_out_of_git.sh'
# 3) 补积压 commit(恢复灾备日更;185 文件 118MB 预计一次 commit)
ssh -i ~/tdsignal.pem ubuntu@122.51.111.173 'cd /home/ubuntu/code/trade-data-signal-staticdata && git add -A && git commit -m "backup: catchup 12-04..12-17 (185 files, overfit_monitor_ext.json migrated out of git, #394 P1)" && git log --oneline -1'
```
装机后观察锚点:
- 当晚 staticdata 灾备 commit 恢复(告警「staticdata 超阈值」停发);
- 过拟合监控 unit 次日运行: 若 exit=1 复发(protected-versions 上传预算根因未随迁出消除), 需另立项治上传预算, 不属本批。

### §五补:装机执行记录(2026-12-17 17:43, 主控执行)
- dry-run 口径澄清: `large_json_excludes.py --print` 列 5331 项=**排除规则全集**(8 大类 + 8 单文件), 实际仍在 git index 的只有 `data/overfit_monitor_ext.json` 1 个(8 大类目录 9 月已迁出), 实跑幂等跳过 5330、摘出 1, 与本报告「只动 overfit_monitor_ext.json」口径吻合。
- 首跑失败一次: 直接 ssh 跑缺 `REPO` 环境变量 ⇒ upload_r2.py 找不到 `.env`(生产靠 systemd `Environment=REPO=...` 注入)。带上 `REPO=/home/ubuntu/code/trade-data GIT_REPO=...` 重跑成功。**后续人工在云上跑任何 upload_r2.py 子命令都要带这组环境。**
- 硬顺序①上传 R2 私有桶 + manifest 生成 ✓(docs/large-json-backup-manifest.md 17:42 更新);②rm --cached ✓(磁盘保留 21,350,818B)。
- 积压 catch-up: commit `725358aa`(2d5d589d→725358aa, 12-04..12-17 共 13 天 185 文件)已 push origin/main。
- 机检 `check_large_json_excluded.py --repo /home/ubuntu/code/trade-data-signal` ✓ 无 >20MB tracked;staticdata `git status` 0 脏。
- 意外发现: 16:45 deploy 自拉起 backfill 时段1卡在 large-json 13 天积压上传(网络传输, 非死锁);积压期间每晚段2 被「>20MB 跳过 commit」守卫拦 ⇒ 积压只增不减——本批迁出后守卫不再触发, 21:00/22:00 灾备链应自愈恢复日更(次日观察确认)。

## 六、装机生效方式

改动 1/2 均在**云上 git pull 后随既有链路生效**(verify-r2 跑在 deploy 链 timer; history_audit 跑在各采集/回补链), 无新 unit、无前端、无数据产物重跑(纯告警链行为, §22 多展示位一致性不适用: 无用户可见展示位)。

## 七、复现段(测试跑法)

```bash
cd <repo>
.venv/bin/python -m pytest -q scripts/tests/test_394_verify_r2_fundnav_gate_20261217.py   # 5 passed
.venv/bin/python -m pytest -q scripts/tests/test_394_history_notice_digest_merge_20261217.py  # 5 passed
.venv/bin/python -m pytest -q scripts/tests/   # 全量, 原样末行见 §三
```

配套 commit: `86f415fa7`(分支 feat/alert-noise-rootfix-20261217, 已 push origin;报告占位 hash 的补记在后续 commit)

## 八、边界维度清单(§5.8③ 实施关出口, reviewer §10.8 独立复核对账用)

| 轴 | 测/不测 | 说明 |
|---|---|---|
| ① 输入域(日期相位) | **测** | updated_at 今日/昨日(动态生成, 隔天仍绿, L51); 周四冻结走平日增量分支。**不测**: 周日 full 分支下的门控——full 与平日共用同一段 mismatches 处理(门控逻辑分支相同), full 专用的 to_check 构造不改变门控语义 |
| ② 状态组合 | **测** | 状态文件存在(合法)/缺失/坏 JSON/无 updated_at 字段; nav_bucket 51 文件; 非 fund-nav 通道不受门控影响(既有用例回归) |
| ③ 时序 | **测** | 未跑(昨日状态)/已跑(今日状态)两相位。**不测**: verify 运行中途正主链恰好跑完——门控只在 mismatches 非空时读一次状态, 读到旧值只会「多报」(fail-open 方向), 宁多不吞 |
| ④ 上下游依赖 | **测** | notify(send/check_dedup/update_dedup)/SafeWriter(protected GET)/s3_head/_upload_glob/_load_standalone_keys 全打桩; history 侧 send_alert 打桩 + sqlite 内存库 |
| ⑤ 极值边界 | **测** | 51 恰好越 mass_mismatch 阈值 50: 门控生效=0 计数不告警, 门控失效(负控)=51 计数必告警——阈值两侧都有用例锁定 |
| ⑥ 回滚路径 | **测(等价)** | 无状态迁移/无数据格式变更, 回滚=git revert 即回旧行为; test_252 旧断言形态在 git 历史可追 |
| ⑦ 并发与重入 | **不测并发** | CI 串行; 生产侧 verify-r2 单实例 timer。摘要吸收并发安全=既有侧车锁机制(F03), 本批未动 |

## 九、披露(commit 治理, §23.11)

- 主 commit `86f415fa7` attribution 正确。
- 报告补记 commit `1dae48d19` 的 `Co-Authored-By` 行笔误(`norereply`):纯文档一笔、无功能影响,按「不擅自 force push」纪律不 amend 重写已推历史,在此披露;如需修正可在 main-merge squash/rebase 时顺带处理。
