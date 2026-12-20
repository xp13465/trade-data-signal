# #406 超时批次独立审查报告(reviewer,2026-12-20)

> **被审对象**:feat/timeout-batch-20261220 @ 5e4000600(docs-only 4 文件)+ 云上 20 个 unit TimeoutStartSec 改动(已生效)。
> **分级**:C 级(云上生产 systemd 配置),按 §15 全套 + §10.8 边界完整性独立复核。
> **结论:FAIL(单项阻断,修复面 1 行)——核心改动(云上 19 值/快照/doc/时序/备份)全部核对通过,但分支漏同步一个测试守卫字面量,merge 进 main 后 CI quality-gate 确定性红(L52/L59 场景)。返修该 1 行+复跑绿后可直接放行,无需重审其余项。**
> **审查方式**:临时 detached worktree @5e4000600 只读审(分支被实施残留 worktree 占用);主 checkout 全程留 main 未动;云上只读(systemctl show/grep/cat/journalctl)。

## 一、逐值核对(四处一致)——通过

- **云上生效值**(2026-12-20 17:4x 实测,`systemctl show -p TimeoutStartUSec` 全量 54 unit + 目标 21 unit 换算秒逐项比对):**21/21 一致**。19 个新值 unit=重算表1 建议值;trade-pf-score-daily show=1800(主文件 600,drop-in 覆盖,还原确认);trade-intraday-snapshot=3600(拍板保持)。
- **快照 diff 逐行**:`git diff 40c9b3ae1..5e4000600 -- systemd-units-cloud-snapshot.txt` 恰 **19 对 TimeoutStartSec 行**(38 行),非目标行零变化(格式归一化复刻成立)。19 值与重算表1 逐项一致,无「拿错表」(etf-national-team=14760 而非旧计划 6240;turnover=19740 而非旧 27240;pf-quarterly=7200 而非旧拍板 4740)。
- **doc §2**:19 处 ini 值与快照一致;`--check-doc` 全量逐字段比对通过(115 unit)。
- **改前现值真实性**:20 个 `.bak-20261220` 备份内容 grep 全量=重算表1「现值」列逐项一致(5400/0×6/3600×4/…/120/300/600/17400/10800/1920/2700)——备份正确性+改前状态+实施报告「改前核对一致」三方互证。

## 二、边界完整性独立复核(§10.8)——通过,对账表见 §五

1. **时序(daemon-reload vs 在跑任务)**:journal 实证 backfill-evening 16:35:00 Starting → **16:51:38 Finished**,16:52-16:53 写文件零重叠;reload 实际时点 **17:17:52 + 17:23:05 两次**,16:30-17:25 区间无任何 trade timer unit 启停(仅 16:51 两个 transient 异步 unit,不受 reload 影响)。17:23 略超实施报告写的「17:16-17:20」窗口,但避开 17:00/17:50 档,无风险。
2. **双行键全量核**:54 个 unit `grep -c '^TimeoutStartSec='` 全部 =1——sell-due-reminder 双行键修复干净(非抽查,全量)。
3. **drop-in 全量核**:4 个 drop-in 实测——pf-score-daily timeout-1800.conf(TimeoutStartSec=1800+2026-10-26 用户拍板注释原文)+ overfit/backup-db/turnover 三个 ops-evidence.conf(仅 Environment,无超时覆盖)。「快照==主文件≠生效值」盲区已登记(实施报告 §2/§4+plan §4.2 追加警示)+移交拍板(见 caveat C2)。
4. **turnover 19740 分轨自洽**:执行树 turnover_backfill.sh 五处 run_to 实值 7200+600+900+2760+4980=**16440**(与重算一致,脚本未演化漂移),×1.2=19728→19740;审计判据余量 3300s。
5. **backup-db 12600 自域锁豁免合理**(独立复核重算说法):backup_db.sh 三处 `R2_UPLOAD_LOCK_DOMAIN=backup_db`(195/207/225);`docs/ops/r2-lock-domains-20261028.md:93` 勘察表明确该域唯一写者=backup_db.sh、前缀与公有桶互不相交;12600=实测 max 10220×1.2 恰;本批未改该值。
6. **备份可逆(§25)**:双份各 20 个在位(/etc/…/*.bak-20261220 + /tmp/timeoutsec-bak-20261220/);回滚命令在实施报告 §5(单 unit/批量一行版/git 侧三通道),写明恢复路径 ✓。
7. **净回退检查**:19 新值全部 ≥ 各自全史 max(lab-auto 6540>5401、update-all 20160>14912、lhb 18660>15510 等);**无任何 unit 被改小**;gold-night 3060<10615(09-30 锁等待)为既有拍板例外口径(#308 独立治理);intraday 3600<5122 型历史长跑为拍板接受的 #401 取舍(doc 已登记)。
8. **同模块冲突**:值基于 12-19 #401 后的云上现状重算,bfacc3e62 止血值被本批有意识抬回口径值(拿 bak 互证);update-all 10800→20160 恢复旧拍板值,#401 治僵死语义不受影响(挂死另有 simtrade-export 300 外层兜底+内层看门狗)。

## 三、冒烟与机检(本机复跑)——通过

- `--check-doc` rc=0(115 unit)、`--check-snapshot` rc=0(**云上现拉 dump(115 unit,与分支快照逐字段一致)**)、`gen_systemd_units.py --check` rc=0(计数不变)。
- **尺子先验(§10.0 判别力关)**:改坏副本快照 update-all 20160→10800 → rc=1 且精准报差异行;改坏副本 doc → rc=1 精准报差异——双绿非假绿。
- **L52/L59 断言面**:grep 得 5 个读快照/doc 的测试(test_196_patrol_visibility/test_246_faultb/test_r2_capacity_guard/test_280_failed_unit_allowlist/test_ops_monitor_registry)——**124 passed**;smoke_local CI 断言面(registry_services=47/asset_groups=34)本批不动。全量 pytest 结果见文末补记。
- feat 分支无 CI run(workflow 仅 main 触发);merge 后由 main-merge 内建 CI 轮询把关。

## 四、§10.8 对账表(我推 vs 实施方七轴)

| 边界项 | 实施方 | reviewer | 结论 |
|---|---|---|---|
| 改前现值核对/改后断言 | 测(§1) | 独立复测(§一) | 两边都有,一致 |
| 主文件+drop-in 状态组合 | 测(§2) | 独立复测(§二.3) | 两边都有,一致 |
| reload 时点/在跑任务 | 测(§六.③) | journal 独立复证(§二.1) | 两边都有;实际 reload 时点 17:23:05 略超报告窗口(无害) |
| 四副本一致+机检 | 测(§4) | 本机复跑+尺子先验(§三) | 两边都有,一致 |
| 回退路径/备份 | 测(§六.⑥) | 双份内容核验(§二.6) | 两边都有,一致 |
| 并发重入(list-jobs) | 测 | journal 交叉复证 | 两边都有,一致 |
| **观察锚点(§9.7 第二数据点)** | **未列** | 17:50 update-all 新墙第一自然跑待回核 | **差集→移交主控(C3)** |
| **审计工具判据 vs 分轨口径落差**(重算表3#2) | 未列(工具未改) | 锁等待型 ×2 无永久机检,L55 Python 层漏网风险持续 | **差集→登记待办(C5),不阻断本批** |
| **doc §2 登记段完备性** | 未列 | 登记段 20/B13 措辞与实施结果(19 生效+pf-score 还原)矛盾、漏登 pf-score 例外 | **差集→建议收口前补(C1)** |
| 净回退/全史 max 对照 | 隐含(表1 依据) | 独立逐值复核(§二.7) | 补全,通过 |
| 拿错旧表风险 | 未列 | 19 值逐一与重算表1 对(§一) | 补全,通过 |
| backup-db 豁免合理性 | 未列(表2 既有) | 域锁单写者独立复核(§二.5) | 补全,成立 |

## 五、冲突/静默事件复核(实施自报 3 起)——处置全部正确

1. **pf-score-daily drop-in 冲突**:还原(主文件 600+drop-in 1800 未动,生产行为零变化——drop-in 覆盖主文件,无论 600/800 生效均 1800)+不擅自选边+三选一上报 ✓。注:主控派单口径已定「维持 drop-in 1800」=选项①,该待拍板项已消解;②消盲区/③重定值可作为后续升级选项留用户。
2. **sell-due-reminder 模板缺陷(EOF 无换行→双行键)**:修复(54 unit 全量唯一行)+SOP 根治追加(plan §4.2 +2 行,diff 确认)✓。
3. **dump 格式错位**:归一化重产,diff 收敛到 19 对才继续 ✓。

## 六、caveat(移交主控,均不阻断 merge)

- **C1(建议 main-merge 前顺手修)**:doc §2 口径登记段「调整 20 个 unit(B 类 13 个外层抬到位)」与事实(19 生效+pf-score-daily 还原、ini 仍 600)自相矛盾,且漏登 pf-score 例外(intraday 例外已登记,不对称)。doc 是生成源+下批重算的读取面,漏登会让下批重算再漏 drop-in(本次重算表1 #15 正是只 grep 主文件漏的)。一行修正即可。
- **C2**:pf-score-daily 处置三选一(实施报告 §2)——主控口径=①维持现状(600+1800);若用户要消「快照==主文件≠生效值」盲区,可后续拍板②主文件抬 1800/③重定值。
- **C3(观察锚点 §9.7)**:今晚 17:50 update-all(新墙 20160 第一自然跑)及后续 19 unit 各自自然跑,建议明早巡检核 journal「正常完成未撞墙」——单点(实施时 systemctl show)未立,两个数据点才算立住。本审查时点 17:47,未到触发点,无法代验。
- **C4(时间窗)**:main-merge 须在 2026-12-21 08:27(cloud-unit-patrol `--check-snapshot`)前合入并让云上 git pull;云上 git 树快照确为旧值(update-all 10800 实测),不合入则 patrol 记漂移(exit 3 不 notify,留日志)。实施报告已登记,主控执行时留意。
- **C5(登记待办)**:`systemd_timeout_gradient_audit.py` 判据仍是「外层>run_to 合计」(Python 层锁等待不计,工具 docstring 自认)——分轨口径下锁等待型(overfit/nextday/kelly/simtrade/gold-night/pf-score 系)的 ×2 达标性**无永久机检**,本批靠人工核对+doc 登记;L55「内层抬值外层同批跟」在 Python 层锁等待上仍可能复发(overfit 即前例)。建议登记「工具分轨化改造」待办(重算表3 #2 同源),不属本批范围。
- **C6(记录在案,无需动作)**:①实施报告机检行「17:5x 本机实测」时间戳不实(commit 17:33:45 已 push,17:5x 是未来)——结论经本机复跑三绿确认无误,纯笔误;②reload 实际 17:17:52+17:23:05 与报告「17:16-17:20」小出入(无害);③「只动 TimeoutStartSec= 行」实际为段首插入+旧行删除(systemd 键顺序无语义影响,唯一行断言在位)。

## 七、低分项滤除声明

另 2 个 <80 分项已滤:①实施报告「20 个 unit 改值落地」措辞与「19 新值+1 还原」的口径混用(§一已澄清事实,报告内部 §1/§8 无实错);②pending-features-index #406 状态列仍为「名单重算派单中」(主控本地 M,收口时自会更新,非实施职责)。

## 尺子验证行(§10.0)

- 探针:双闸门脚本(复跑)+ 比对脚本(自写 21 unit 换算比对)——判别力均验(改坏快照/doc 各精准 rc=1);比对脚本首版自伤(键名后缀不一致致全 MISS)已当场发现修复,未产出假结论。
- 样本:全部真实生产样本(云上 systemctl show 54 unit 全量、journal 原文、云上脚本 grep 实值),无人工构造样本。
- 门控:全只读(systemctl show/grep/cat/journalctl),零写入零 reload;坏样本只造在 /tmp 副本。

## 全量 pytest 补记

**结果:1 failed, 6939 passed, 7 skipped(2026-12-20 17:46-18:03 临时 worktree 全量,995s)。**

- **失败用例(确定性红,单独复跑仍红,非 flaky/非顺序依赖)**:`scripts/tests/test_r2_lock_gradient_audit_normalize_20261031.py::test_live_units_inversion_detected`
- **根因(trace)**:该用例拿快照里 `trade-overfit-monitor.service` 的 **旧值字面量 `TimeoutStartSec=1920`** 做变异(`replace("TimeoutStartSec=1920","TimeoutStartSec=360")` 制造倒挂验闸门判别力);本批把该 unit 改成 **3000**(§一 表1 #14)⇒ replace 落空 ⇒ `assert "TimeoutStartSec=360" in units[name]` 必失败(实测 assert 详情:units 文本仍含 3000,无 360)。
- **判别(=L56 纪律)**:main 分支快照仍 1920 → 该测试在 main 绿;feat 快照 3000 → 红 ⇒ **本批分支引入的确定性失败**,merge 后 CI 必红。非环境差异、非 flaky。
- **为什么实施方漏了**:实施报告 §4 机检行判断「计数不变,无 L59 断言面」——只查了 gen_systemd_units 计数断言,漏了这个藏在 **r2_lock_gradient**(非 systemd_timeout_gradient)测试里的**值字面量守卫**(grep 时机读的对象是快照内容而非计数)。
- **返修指令(给 implementer,1 行)**:该文件 :47-49 附近 `replace("TimeoutStartSec=1920", ...)` → `replace("TimeoutStartSec=3000", ...)`;变异后 360 < overfit 内层 R2 锁等待 1500,倒挂语义保持,测试意图无损。按 §23.2 同步扫全 tests/ 是否还有依赖本批 19 个旧值(0/120/300/600/1920/2700/3600/5400/10800/17400)的字面量断言——全量 pytest 实测其余 6939 全绿,同模式应仅此一处,但返修时仍须机器扫一遍。
- **返修验收**:改后本机 `python3 -m pytest -q scripts/tests/test_r2_lock_gradient_audit_normalize_20261031.py` 绿 + 该文件所在目录 5 个快照/doc 相关测试(§三)复绿;merge 后 CI 应全绿。

(其余 caveat C1-C6 维持,见 §六;C6 再加一条:实施报告 §4「无 L59 断言面」判断错误,本次实测推翻。)
