# #407 每日必达清单看门狗 · 独立审查报告(2026-12-20)

- 审查者:reviewer(独立 fresh context,只审不改)
- 审查对象:`feat/mustreach-watchdog-20261220` @ `a4ae589aa`(scripts/check_data_gap_alerts.py +428/−0)
- 权威规格:docs/ops/mustreach-watchdog-design-20261220.md(分支版与 main 未跟踪版 diff 逐字一致,已核)
- 审查环境:独立 worktree(detached @ a4ae589aa),云上仅只读(ssh + sqlite mode=ro)

## 0. 结论:PASS(无 blocker,caveat 6 条见 §5)

| 审查项 | 结论 | 关键证据 |
|---|---|---|
| §10.8 边界独立复核 | 差集 5 条已逐条处置(§1) | 自推七轴清单 vs 实施报告 §7 对账 |
| §5.7④ 证据用例真跑 | PASS | 新用例单跑 19 passed;变异①删 run() 注册行→1 failed(test_e5_source_shape_run_registration);变异②改 A1 前缀→6 failed(E4 判别力真);还原后 19 passed、git status 无残留 |
| 口径 4 处出入 | 全部核清(§2) | 云上只读实测 |
| O1 语义红线 | PASS(§3) | grep+逐行读:_notify 无 --dedup-key;唯一 dedup-key 调用点是既有 _notify_state_write_fail(:2322,非 mustreach);alert_state.json 唯一读取=既有 _ack_suppressed(:2331 人工确认 24h 通道) |
| 回归面 | PASS(§4) | numstat 428/0(零删行);定向回归 8 个引用宿主文件的既有测试 123 passed;新增查询云上实测 0.30s(run_to 300s 预算充裕) |
| L59 | PASS | 全仓 grep 新常量/新检查器名:零独立断言面;smoke_local registry_services==47 计数源=systemd unit 登记,不建 unit 不触 |
| L52 | 定向验证 | 报告全量 6959 passed 0 failed 未重跑(有 EXIT=0 声明链);定向跑宿主相关 8 文件+新文件全绿 |
| L56 计数诚实 | PASS | 单跑新文件 19 passed 与报告一致,末行原样 |

尺子验证行(§10.0):①pytest 断言计数器(_chk 下限 55,末用例自检)真跑在案;②变异尺子两次真红+还原复绿,注释法绕过为实测发现(见 caveat C-5);③云上 sqlite 全程 mode=ro 只读;④fixture 保真=云上台账 grep 交叉核对(最后主速递 11-30 18:42:35 / 12-18 A2、A4 各 1 行在档)。

## 1. §10.8 边界对账(先自推后对账)

自推七轴(先于读实施报告 §7 完成)与实施 §7 对账:

- **两边都有(判定合理)**:时点/截止前后/非交易日(E3/E4 两时点);台账三形态不可判定(E2);C 族零行/滞后/gold 超前/us_futures LIKE(E7);B 族缺失/不可解析(E8 实施版);L51 冻结;误报漏报双面。
- **实施有我没有(接受)**:③规模(fixture 437 行真实回放,全量 3166 行未跑——接受,窗口逻辑同构且云上实测 0.30s);④并发(接受,纯只读)。
- **我有实施没有(差集,逐条处置)**:
  1. **B 族静态断言时点耦合** → C-1(声明不修,理由在案)
  2. **21 天台账窗口 vs 30 天回溯计数虚高** → C-2(声明)
  3. **C 组混合态(部分零行+部分滞后)** → C-3(可选 2 行修)
  4. **E8 恢复用例改派** → C-4(接受,机制等效)
  5. **E5 守卫注释法绕过** → C-5(接受,与 #240 同法同局限)

## 2. 口径 4 处出入复核(全部亲自核)

1. **12 vs 14**:设计 §2 表枚举 14 行全标新增(5+4+5),§0/§3.3/§6 文字「12」为笔误(§3.3 自己把 B3-B4 列入枚举又写 12,内部矛盾;12=排除低档 warn 后的 5+2+5 口径)。**按枚举实现 14 键正确**,代码 5+4+5 与登记 #53-55 十四键一致,无漏无多。
2. **us_dji 落表**:云上实测 sentiment.db `index_daily` 表 us_dji/us_ixic MAX(date)=**20261218** ✓;设计 §1.2 误记 daily_metric、§8 复现命令 stock_data.db 云上不存在(ls data/*.db 实证)——实施两处修正属实。
3. **B2 gap>=1**:代码 `_trading_days_gap(meta.date, prev) >= 1`(落后才报);当日已写 meta.date=T 超前天然通过、在飞(T-1)零误报、非交易日由日历排除——与设计报告 §4.2 原意(D* 机制/在飞零误报)等价,且修掉字面 `==D*` 的每日误报。正确。
4. **C5 双覆盖**:事实=check_fund_freshness(FUND_IDS :197 含 a_fund_margin,N=2 warn/5 severe)**确已产品级覆盖** a_fund_margin,设计 §2 C5 行「产物级无」前提错误(主控派单中「设计 C5 行写不新增」与设计原文不符——不新增是 C6 行,分支版与 main 未跟踪版逐字一致已核)。实施保留双覆盖并已登记口径。处置建议交主控:保留(必达口径 N=2 severe 比 FUND warn@2/severe@5 更严)或删 mustreach:a_fund_margin 键降噪,两者皆非缺陷。

## 3. O1 语义红线(用户拍板核心)

- 三函数只产 `Finding(f"mustreach:{pid}")`,统一走 run_alerts(:2348)。
- run_alerts 去重=state[key].last_fired==today 才跳过(**每交易日一发**),本轮无同源条目→pop+发恢复通知+清 key(**恢复通知**)——与 alert_state.json(schedule_monitor 15min 同键抑制,O1 黑洞)不同文件不同通道。
- _notify(:2252)命令行仅 [notify.py, subject, body, --severe?, --dry-run?],**无 --dedup-key/--dedup-window/--tier**;grep 实证 mustreach 段内 dedup/alert_state 4 处命中全为注释。
- 台账不可读→独立 warn 键 mustreach:ledger_unreadable 不判全表缺失(L60④),detail 写明缺失文件与期望格式;E2 三形态真跑通过。

## 4. 回归面与预算

- numstat **428 增 0 删**;既有 15 检查器零改动;run() 仅尾追 3 行注册。
- 定向回归(引用宿主文件的 8 个既有测试文件):test_222/test_240/test_241/test_fund_holding_freshness/test_ind_turn_freshness/test_codex_signal_gap_diagnostics/test_196/test_log_gz_compat → **123 passed, 18 subtests passed**。
- run_to 300s 预算:C 族全部查询(含 us_futures LIKE)云上实测 **0.30s**;台账窗口 21 天(3166 行文件毫秒级);timer 挂载 Mon..Fri 22:35 + TimeoutStartUSec=10min(内外梯度在位)。
- 云上观测源四件齐:data/alerts/alert_ledger.jsonl(3166 行)/static-site/data/summary_history.json(items[0].date=20261218,71 条)、daily_brief.json(meta.date=20261218)/data/trade_dates.txt。

## 5. caveat 清单(无 blocker,置信度 ≥80)

| # | 内容 | 处置 |
|---|---|---|
| C-1 | B1 恒断言当日/B2 恒断言 T-1/B4 恒以当日 19:00 为界(deadline 动态机制只在 A 族实现);生产 22:35 下与设计等价,但 22:35 之外运行(手动排障/未来改 timer)B1/B4 会误报 | 显式声明不修;改 timer 时点须同步改 B 族口径,建议登记表挂提醒 |
| C-2 | 断档持续 >21 自然日时窗口外历史在档日不可见,miss 计数触顶显示「>=30」(detail 的 last_ok 已诚实标「近 21 天窗口内无」,仅标题计数虚高;键/级别/触发不受影响) | 声明;可选把触顶文案改「>= 窗口上限」 |
| C-3 | C 组同产品混合态:部分键零行+部分键滞后→零行键当日不出现在 finding detail;部分零行+其余新鲜→标题「无任何数据」名不副实(detail 正确) | 可选 2 行修(no_data 并入 fails detail);或声明 |
| C-4 | 设计 E8(恢复通知+state 文件断言)未按原文交付,实施改派为 B 族判据用例;恢复机制经 0 删行+共用通道代码审读验证等效,但 mustreach key 恢复无直接测试 | 接受(机制未被触碰),记录在案 |
| C-5 | E5 形状守卫可被「注释掉注册行保留文本」绕过(字符串断言命中注释;真删除会红)——与既有 #240 同法同局限 | 接受(先例一致) |
| C-6 | rzhb 停 2 交易日时 mustreach:a_fund_margin(severe)与 FUND_KEY(warn)同日双告警(不同键) | 交主控拍板(保留/删键),已登记口径 |

## 6. 低分滤项(<80,§10.2 透明声明)

另 4 条低分已滤:B3 节假日工作日不判(窄于设计「工作日」,保守方向,50)/E4 replay 无 sentiment_db 时 A5 走 no-db 跳过路径(E6 已覆盖条件分支,50)/_mrd_iso 对非零填充日期产生畸形串(现实格式恒零填充,云上+fixture 实证,50)/check_mustreach_db lt=max(...) 冗余(无行为影响,25)。

## 7. 冒烟 P0(reviewer 影响面视角)

本次改动=纯后端检查器新增+3 行注册,不改数据产物/前端/接口 → 冒烟相关面=宿主脚本回归(§4 已跑)+云上观测源在位(§4 已核)。§21 公示:无算法/前端数值改动,不涉。12-21 22:35 云上首跑 rc=0 零告警归主控 §0 上线验证(设计 §6④)。
