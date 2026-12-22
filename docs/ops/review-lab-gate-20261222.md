# 任务 #408 独立审查报告:verify-r2 lab 通道正主时窗门控(reviewer,2026-12-22)

## 结论:PASS(无 blocker;5 条 caveat 供主控知悉,均不阻断 merge)

被审:feat/lab-verify-gate-20261222 @ 4946e5c1b(scripts/upload_r2.py +91/-1;test_408 新建 376 行 8 用例)。
改动分级:C 级(后端告警链逻辑)。本次过六道关:④审查关(本报告)+⑤测试关(实施方全量+本报告独立复验)。

## 一、尺子验证行(§10.0)
- 打桩生效证明:test_408 的 C 用例 positive 断言(calls==1+subject 内容)证明 notify fake 真被调用;http.client.connect 打成 raise 双保险(即使 fake 注入失败也发不出)。
- 样本真实性:收尾行形态取自云上真实日志(update_lab_20261221_1900.log tail 实证同款格式);通道结构用真实 _R2_CHANNELS;通道护栏断言全部落在临时树。
- 门控正面白名单:所有复验/变异均在隔离 worktree(/tmp/labgate-review-wt,已删),主仓与实施 worktree 零改动(git status clean 终态核过)。
- 判别力:双变异均红(见四)。

## 二、§10.8 边界完整性独立复核(先自推后对账)
reviewer 独立推 13 条(B1~B13),与实施报告第五节对账:
- 两边都有且核验通过(8 条):B2 门控无 >72h 升级判据靠监控层 / B4 顶层 4 个 lab_*.json 不被误压 / B6 时区 / B7 tradeoff / B9 flock / B11 白名单完备性 / B12 节假日 / B13 计数无双扣。
  · B4 代码实证:lab 通道 local_dir=static-site/data/lab(子目录,upload_r2.py:7164),顶层 4 个走 all-data 通道,而 #408 在 all-data 只白名单 trade_sim_indices.json(_LAB_GATE_ALL_DATA_FILES),#397 per-key >72h 判据不被削弱 ✓。
  · B2 兜底三层实证:update_lab.sh:303/318/336 链内 severe 告警(dedup-key update_lab_r2_upload_fail/update_lab_tradesim_r2_fail);check_failed_units.py ① failed-unit 15min 巡检(含 rc=1 超时放弃);check_data_gap_alerts.py:2139+ mustreach:lab_data 产物级 checker(交易日 lab 产物 mtime>=19:00,timer 消失也能抓)。
- 实施方有我没有(接受):「R2 全 404 形态」「零网络打桩」等测试基建维度。
- 差集(我有报告没有,5 条,逐条处置=显式声明不测+理由,均低危不阻断):
  · B1 本机(非 update_lab 宿主机)手动跑 verify:本机 data/logs 存在但 update_lab 日志 0 本(实测)→ 门控吞 lab 族计数。生产 verify 唯一调用方=r2_upload_async.sh:511(云上同机),仅调试场景;#408 透明段 stdout 可反查。
  · B3 跨零点手动 force(23:5x 启动):次日判「未启动」门控生效,补传自愈照做,告警依赖链内;概率极低。
  · B5 当日日志被清理:云上 crontab/systemd grep 无日志清理机制,12-19/20/21 三本俱在(实证)。
  · B8 update_lab 崩在中间的半更新补传:补传是既有自愈机制(pre-existing,非本次引入),R2==本地一致性口径无违背。
  · B10 lab_regen_pending 懒求值单轮缓存:verify 单轮分钟级,时窗语义可接受(#394/#397 同款单次判定)。

## 三、fail-open 红线(重点审查项2)
docstring 与实现逐条一致:目录缺失→True+stderr(实文 upload_r2.py:7417-7421);当日无日志→False;正在跑→False;读失败 except→True+stderr(无静默吞错,§10.4 四问过)。已完成场景照计照报(C 用例:calls==1)。真故障判别零收窄(门控只消灭时窗噪声,补传全量照做)。

## 四、测试独立复验+变异判别力(重点审查项6/7)
- 新 8 用例独立复验:8 passed in 0.18s(隔离 worktree)。
- 门控家族组合:test_408+test_394×2+test_397 = 36 passed;verify_r2 相关源码形状守卫面 10 文件组合 = 73 passed(含 test_verify_r2_full_standalone/test_r2_verify_detail_retain/test_193_r2_channel_coverage 等)。
- 变异1(删计数扣减 -len(_lab_gated)):3 failed(B/D/E 用例红)→还原干净。
- 变异2(白名单清空 frozenset()):1 failed(E 用例红)→还原干净。判别力实证。
- 冒烟 P0(影响面相关项):改动 diff 仅 upload_r2.py 计数逻辑,零数据产物/前端改动;冒烟清单 C25(trade_sim_indices.json,唯一相关项)本地数据层 169>=100 PASS。
- L59(重点审查项5):新常量 _LAB_GATE_ALL_DATA_FILES/_lab_regen_done_today/lab_regen_pending 全仓引用面=定义处+test_408(feat 树 grep 实证);ops/monitoring/tests/smoke_local.py(235 行)无 upload_r2/update_lab 断言面 → 无 CI 独立断言面需同步。

## 五、L56 独立复验(重点审查项4)
- ①单跑 test_codex_handoff.py::test_real_multiprocess_publish_ack_races_do_not_reset_receipts:1 passed in 0.65s。
- ②文件级整跑:53 passed in 24.11s(与实施报告一致)。
- ③代码交集:grep 该测试文件(647 行)对 upload_r2/verify_r2/lab_regen/r2_upload/update_lab 零命中(实证零交集);该用例为真 8 子进程竞态测试。
- ④判断:**环境时序噪声,非本次改动引入**(机理上零交集不可能引入;单跑/文件级均绿;与实施报告结论一致;历史诊断提交 d4c645054 在案)。按 L56 纪律如实标注:全量重负载下的竞态失败无法在本机完全排除重放,caveat:merge 后 CI(Ubuntu 全量)若同用例再红,派 tester 深查;CI 绿即闭环。
- 实施方全量末行「1 failed, 6966 passed, 7 skipped」原样上报无删改美化(commit message 与报告一致)✓。

## 六、已知 tradeoff 拍板建议(重点审查项3)
**建议:接受。**
依据:①verify(19:04)先于 update_lab 完成(19:15)且当日无后续 verify 轮 → update_lab 链内上传真失败时 mass_mismatch 当日不触发;②兜底实证三层在位(链内 update_lab_r2_upload_fail/update_lab_tradesim_r2_fail severe 告警 30min dedup 窗 + 顶层 lab_*.json 失败告警;check_failed_units 15min failed-unit 巡检;mustreach:lab_data 产物级次日兜底);③与 #394(fund-nav 无升级判据)同款已上线先例,#397 的 >72h 升级判据经代码实证不被削弱(顶层 4 个不在 #408 白名单)。
诚实标注残余风险:lab 族专属的「R2 持续被异源覆盖」每日 0:00~19:15 窗口内不触发 mass_mismatch(补传自愈静默修复)——跨前缀大覆盖由其他通道(all-data 51 类等不在门控内)照计兜住。若用户要求 lab 族也加 >72h 式升级判据,可列后续增强,非本任务必须。

## 七、观察锚点建议(§9.7,给主控)
上线后第二个数据点建议定 2026-12-28(下周一)19:04 verify 轮:期望不发 verify_r2_mass_mismatch(或发但计数不含 lab 族时窗错位)+ 日志有「(#408)」透明段。单点(合入)≠立住,周一自然跑 PASS 才闭环(三连周一误报的正主回归验证)。

## 八、四元组(§11)
不适用:本改动不新增 checker/不新增 notify 出口(mass_mismatch 告警 dedup-key/tier/窗口均未动,diff 内无 notify 调用变更)。

## 九、滤掉的低分项(<80,共 3 条,防黑箱附记)
1. #397 >72h 与 #408 相互作用无显式测试用例(代码已人工核清;E 用例测的是 <72h 压制场景)。
2. 收尾行字符串契约(update_lab.sh:89/108/349 三变体 vs upload_r2.py startswith)无跨文件机检守卫,靠 test_408 A 用例硬编码间接守护;建议后续加源码形状守卫防文案漂移。
3. update_lab_launchd.log 历史残留无日期段,现 glob 不匹配(无影响,仅记录)。
