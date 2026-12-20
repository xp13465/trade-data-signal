# 云上 systemd TimeoutStartSec 批次收尾实施报告(#406,2026-12-20)

> **任务**:按 `docs/ops/timeout-rcalc-20261220.md` 表1 实施云上批量调值(用户已拍板批量修掉;分轨口径采纳;trade-intraday-snapshot 保持 3600 不动)。
> **SOP 出处**:`docs/ops/timeout-startsec-plan-20261022.md` §4.2/§4.3/§4.2.1。
> **结果一句话**:20 个 unit 改值落地 + 1 个(pf-score-daily)发现 drop-in 冲突按 SOP 还原上报;生效核验 21/21;快照/doc §2/双闸门全绿;**1 个待拍板项见 §2(表1 #15 建议值不采用,需主控转用户拍板)**。

## 1. 逐 unit 实核全表(现值→生效值,`systemctl show -p TimeoutStartUSec` 实测)

改值时点:2026-12-20 16:52-16:53(备份+写文件);daemon-reload:17:16-17:20(避开 17:00/17:50 档,执行前 `systemctl list-jobs` 确认无 trade-* job 在跑,仅系统自带 fwupd-refresh)。

| # | unit | 表1现值(云上实核一致) | 表1建议 | 生效值(systemctl show 实测) | 换算秒 | 判定 |
|---|---|---|---|---|---|---|
| 1 | trade-etf-national-team | 0 | 14760 | 4h 6min | 14760 | OK |
| 2 | trade-pf-stage0-manager | 0 | 21600 | 6h | 21600 | OK |
| 3 | trade-pf-stage0-nav | 0 | 3600 | 1h | 3600 | OK |
| 4 | trade-pf-stage0-risk | 0 | 32400 | 9h | 32400 | OK |
| 5 | trade-public-fund-full | 0 | 22680 | 6h 18min | 22680 | OK |
| 6 | trade-public-fund-quarterly | 0 | 7200 | 2h | 7200 | OK |
| 7 | trade-update-all | 10800 | 20160 | 5h 36min | 20160 | OK |
| 8 | trade-backfill-evening | 5400 | 17700 | 4h 55min | 17700 | OK |
| 9 | trade-futures-backfill | 3600 | 13380 | 3h 43min | 13380 | OK |
| 10 | trade-lhb-backfill | 3600 | 18660 | 5h 11min | 18660 | OK |
| 11 | trade-us-stock-morning | 3600 | 14340 | 3h 59min | 14340 | OK |
| 12 | trade-lab-auto | 3600 | 6540 | 1h 49min | 6540 | OK |
| 13 | trade-turnover-backfill | 17400 | 19740 | 5h 29min | 19740 | OK |
| 14 | trade-overfit-monitor | 1920 | 3000 | 50min | 3000 | OK |
| 15 | trade-pf-score-daily | 600(主文件) | 800 | **30min(1800,drop-in)** | — | **冲突项,还原上报,见 §2** |
| 16 | trade-kelly-intraday-rerun | 600 | 800 | 13min 20s | 800 | OK |
| 17 | trade-nextday-plan | 600 | 960 | 16min | 960 | OK |
| 18 | trade-gold-night | 2700 | 3060 | 51min | 3060 | OK |
| 19 | trade-simtrade-export | 300 | 360 | 6min | 360 | OK |
| 21 | trade-sell-due-reminder | 120 | 300 | 5min | 300 | OK |
| — | trade-intraday-snapshot | 3600 | (拍板不动) | 1h | 3600 | 按主控拍板保持 3600 |

- 改值前核对:21 个 unit 现值与表1「现值」列**逐项一致**(ssh `grep -H '^TimeoutStartSec' /etc/systemd/system/trade-*.service`,2026-12-20 16:51 实测)。
- 改值方式:§4.2 幂等 python 模板(只动 `TimeoutStartSec=` 行),逐 unit `diff <bak> <new>` 复查。
- 全量断言:改后逐 unit `grep -c '^TimeoutStartSec='` = 1 且值=建议值(20/20 通过;含 §3 sell-due-reminder 修复后复验)。

## 2. 冲突项上报:trade-pf-score-daily(表1 #15,建议值 800 不采用)

- **现象**:表1 现值 600 来自主文件;但云上存在 drop-in `/etc/systemd/system/trade-pf-score-daily.service.d/timeout-1800.conf`(2026-10-26 16:24),内容 `TimeoutStartSec=1800`,注释明写**「2026-10-26 用户拍板(永久):把 pf-score-daily 的超时墙从 600 调到 1800,因为 D1 筛选器全量同步需要 37~44 分钟」**。systemd drop-in 覆盖主文件 ⇒ **生效值一直是 1800,不是 600**。
- **为什么 800 不能上**:800 < 1800,若生效会让 D1 全量同步(37~44min)在 800s 被砍、回到「已 DELETE 只插一半」半成品态——这正是 2026-10-26 用户拍板要防的事故。重算报告只 grep 了主文件(`grep -H '^TimeoutStartSec' /etc/systemd/system/trade-*.service`),**漏了 drop-in,表1 #15 的现值/建议值前提不成立**。
- **已做处置(生产行为零变化)**:主文件已还原改动前原值 600(`.bak-20261220` 拷回 + daemon-reload),drop-in 未动,生效值仍 1800(= 2026-10-26 用户拍板值),与批次前完全一致。**不自行选边**(§23.7/§23.13)。
- **待主控转用户拍板项**(三选一或其它):①保持现状(主文件 600 + drop-in 1800,已知「快照==主文件≠生效值」盲区持续);②把主文件抬到 1800 与 drop-in 同值(消盲区,删 drop-in 与否皆可);③按新口径重定值(D1 段 37~44min 实测 + R2 锁 400×2 → 建议 ≥2700,如 4140 对齐 weekly)。**重算报告若修订,须把 drop-in 纳入读取面**。
- **同类排查(§23.3 举一反三)**:全量扫 `/etc/systemd/system/trade-*.service.d/` — 共 4 个 drop-in:pf-score-daily(本项)+ overfit-monitor/backup-db/turnover-backfill 三个 `ops-evidence.conf`(均**不含** TimeoutStartSec/ExecStart 覆盖,三 unit 生效值=主文件值,已实测)。超时类覆盖全 54 unit 仅此一处。

## 3. 实施中发现并根治的 SOP 模板缺陷(sell-due-reminder)

- **现象**:apply 后 diff 只显示新增行、无旧行删除 → 复查发现旧 `TimeoutStartSec=120` 是 **EOF 无结尾换行符的末行**,§4.2 模板正则 `(?m)^TimeoutStartSec=.*\n` 匹配不到 → 旧行残留,文件出现**两行重复键**(300@第5行 + 120@末行),systemd 取后值,生效将是 120 而非 300。
- **修复**:删除残留旧行后复验 = 1 行且值 300,生效 5min(300)✓。
- **根治(防下批再踩)**:已在 `docs/ops/timeout-startsec-plan-20261022.md` §4.2 模板后追加缺陷警示(含断言动作 + drop-in 检查项)。

## 4. 四副本一致性证明(L55)

| 副本 | 状态 | 证据 |
|---|---|---|
| ① 云上真实 unit | 19 unit 新值生效 + pf-score-daily 还原 + intraday 保持 | §1 systemctl show 实测 21/21 |
| ② 仓库快照 `docs/deploy/systemd-units-cloud-snapshot.txt` | 云上重 dump 替换,git diff **仅 19 对 TimeoutStartSec**(其余零差异) | `git diff` 逐行核对:删 6×`0`/120/300/600×2/1920/2700/3600×4/5400/10800/17400,增对应 19 值 |
| ③ doc §2 生成源 `docs/deploy/systemd-units-20260912.md` | `--align-doc` 对齐 19 处 + 手动更新口径登记段(#406/分轨/拍板记录) | diff 20+/20-(19 ini 值 + 1 段说明) |
| ④ 内层脚本(.sh/.py 的 run_to/锁等待) | **未动**(本次只调外层;分轨口径=外层跟内层,内层无需变) | 无 scripts/ 改动 |
| 机检 | `--check-doc` rc=0(115 unit 逐字段全量比对通过);`--check-snapshot` rc=0(115 unit);`gen_systemd_units.py --check` rc=0(115 unit,计数不变,无 L59 断言面) | 2026-12-20 17:5x 本机实测 |

- **快照 dump 格式说明**:旧快照为「ls 多参数合排(en_US locale 序,service/timer 交错)+ 每 unit 恰一个结尾换行」格式;裸 `for f in trade-*.service trade-*.timer; cat` 会产生重排+末行拼接(`WantedBy=timers.target@@@FILE:...`,破坏 parse_dump)。本次用 `ls <globs> | while read f; echo @@@FILE;printf '%s\n' "$(sudo cat $f)"` 归一化产出,diff 对 HEAD 仅 19 对目标行=格式逐字节复刻证明。**下批 dump 请沿用同法**(或考虑把 dump 生成固化成脚本,防再踩)。
- **时间窗告警面**:云上 `trade-cloud-unit-patrol`(每日 08:27)跑 `--check-snapshot` 对账云上 unit vs 云上仓库快照;**main-merge 须在 2026-12-21 08:27 前合入**(云上 git pull 后快照同步;漂移分支只写日志+exit 3,不 notify,但会留在 patrol 日志)。main-merge 自身 7.8 段跑 `--check-doc` 用本 feat 已同步的仓库快照,无阻断。

## 5. 回滚路径

- **云上单 unit**:`sudo cp -a /etc/systemd/system/<unit>.service.bak-20261220 /etc/systemd/system/<unit>.service && sudo systemctl daemon-reload`(备份双份:`/etc/systemd/system/<unit>.service.bak-20261220` + `/tmp/timeoutsec-bak-20261220/<unit>.service`;后者云上 /tmp 重启即失,以前者为准)。
- **git 侧**:本 feat 未合入前直接弃分支;已合入则 `git revert` 或按 plan §4.2.1 用 `git show <旧commit>:docs/deploy/systemd-units-cloud-snapshot.txt` 切 `@@@FILE:` 段写回云上 + daemon-reload + `--check-snapshot` 验 rc=0。
- **批量还原一行版**:`for f in /etc/systemd/system/trade-*.service.bak-20261220; do sudo cp -a "$f" "${f%.bak-20261220}"; done && sudo systemctl daemon-reload`。

## 6. 边界维度清单(tester skill §5.3.1 七轴,供 reviewer §10.8 独立复核对账)

| 轴 | 测/不测 | 理由与证据 | 来源 |
|---|---|---|---|
| ① 输入域(unit 文件状态) | 测 | 21 unit 改前现值与表1逐项核对一致(§1);改后 20 unit 断言唯一行+值对(§1 末) | 需求点「现值不一致→停」 |
| ② 状态组合(主文件+drop-in) | 测 | 全量扫 4 个 drop-in,超时类覆盖仅 pf-score-daily 一处,冲突项还原+上报(§2) | 本次实测发现 |
| ③ 时序(§14 时点) | 测 | 改值 16:52(17:00 档前);reload 17:16-17:20(17:00 档已过、17:50 档未到,±5min 缓冲外);执行前 list-jobs 无 trade-*(backfill-evening 16:35 起跑已于 16:51:38 自然结束,无重叠) | SOP 第 4 步 |
| ④ 上下游依赖 | 测 | 双闸门+gen_systemd_units --check 三绿;cloud-unit-patrol 明晨 08:27 时间窗已登记(§4);main-merge 7.8 对账面已同步 | L55/L59 |
| ⑤ 极端值 | 不测(结构性无) | 本次仅改配置常数,无输入数据处理逻辑;唯一边界(EOF 无换行)实测踩中并已根治(§3) | — |
| ⑥ 回退路径 | 测(设计级) | 回滚命令+备份双份实测在位(§5;备份文件 ls 验证存在) | SOP 第 8 步 |
| ⑦ 并发与重入 | 测 | reload 时点无 trade-* job;daemon-reload 不影响已结束/未触发任务;下一轮触发自然生效(未 restart/start 任何服务) | SOP 第 4 步 |

## 7. 无静默事件声明(§23.11)

全程 **1 起冲突 + 1 起模板缺陷**,均已当场停下、记录、处置并上报,无静默吞掉:
1. pf-score-daily drop-in 冲突(§2):还原+上报待拍板,**未擅自选边**。
2. sell-due-reminder 末行无换行致模板漏删(§3):当场发现(diff 复查)+修复+根治登记到 SOP 文档。
3. 首次 dump 格式错位(重排+拼接):发现后归一化重产,diff 收敛到仅 19 对目标行才继续,未带病提交。

## 8. 本次改动文件

- 云上:`/etc/systemd/system/`(19 个 unit 改值 + 20 个 `.bak-20261220` 备份;pf-score-daily 主文件改后还原)
- 本仓(feat/timeout-batch-20261220):
  - `docs/deploy/systemd-units-cloud-snapshot.txt`(重 dump,19 对值)
  - `docs/deploy/systemd-units-20260912.md`(§2 ini 19 处 align + 口径登记段 #406)
  - `docs/ops/timeout-startsec-plan-20261022.md`(§4.2 模板缺陷警示,根治)
  - `docs/ops/timeout-batch-impl-20261220.md`(本报告)
- 返修补 commit(2026-12-20,reviewer 阻断项+C1):
  - `scripts/tests/test_r2_lock_gradient_audit_normalize_20261031.py`(变异基准字面量 1920→3000)
  - `docs/deploy/systemd-units-20260912.md`(§2 口径登记段修正:20 个→19 生效 + 例外 1 pf-score-daily drop-in 登记)

## 9. 返修补:测试形状守卫同步(2026-12-20)

reviewer 阻断项:`test_r2_lock_gradient_audit_normalize_20261031.py::test_live_units_inversion_detected` 用快照 overfit 旧值字面量 `TimeoutStartSec=1920` 做变异注入,本批已改 3000 ⇒ replace 落空、断言必红(属 L52 族:改被 tests 形状守卫盯的源没扫 tests 字面量)。已修:该行 `1920`→`3000`(变异后 360 < 内层 R2 锁 1500,梯度倒置语义无损),单独跑该文件 5 passed。

**同类错误面清单(§23.2,全仓 `grep -rln TimeoutStartSec scripts/tests/` 11 文件逐项判定)**:

| # | 文件 | 字面量 | 判定 |
|---|---|---|---|
| 1 | test_246_faultb_fallback_20261010.py | nextday-gap-check=1800 | 表2 保持值,未动,绿 |
| 2 | test_r2_capacity_guard.py | r2-capacity-guard=1200 | 表2 保持值,未动,绿 |
| 3 | test_401_intraday_concept_timeout_guard_20261219.py | docstring 提历史 0 | 历史叙述;intraday 拍板保持 3600,绿 |
| 4 | test_ops_schedule_contract_20261111.py | mock fixture 600 | 自构造 fixture,不引用真值,绿 |
| 5 | test_systemd_timeout_gradient_audit_20261130.py | mock trade-a 300/90/200 | 自构造 fixture,绿 |
| 6 | test_exec_timer_watch_install_20261204.py | exec-timer-watch=600 | 表2 保持值,未动,绿 |
| 7 | test_401_monitor_hang_detection_20261219.py | docstring 提历史 0 | 历史叙述,无旧外层值断言,绿 |
| 8 | test_223_overfit_monitor_timeout.py | line 7 docstring 1920 | 历史叙述;唯一真值断言在内层 1500(未动),外层字面量无断言,绿 |
| 9 | check_ops_r2_namespace_linux.py | systemd-run `TimeoutStartSec=20` | systemd-run 一次性执行参数,与 unit 文件无关,绿 |
| 10 | test_sim_fill_watch_install_20261214.py | sim-fill-watch=1200 | 表2 保持值,未动,绿 |
| 11 | test_r2_lock_gradient_audit_normalize_20261031.py | 1920(已修→3000) | **本批唯一踩中项**,已修 |

结论:仅 #11 踩中(已修),其余 10 项为 mock/表2 保持值/docstring 历史叙述/无关参数,全量 pytest 实测兜底见 §9.1。

## 9.1 返修全量自测(scripts/tests/,L52 纪律)

见 commit message 与进度文件 `/tmp/agent-progress-timeout-apply.md`(原样末行计数,不删失败)。

> **给主控的移交事项**:①§2 pf-score-daily 三选一待用户拍板;②main-merge 须在 2026-12-21 08:27(cloud-unit-patrol 跑 `--check-snapshot`)前合入,否则 patrol 日志留一条漂移记录(不 notify);③重算报告 `docs/ops/timeout-rcalc-20261220.md` 表1 #15 建议值前提已被推翻(drop-in 漏读),建议下批修订时把 drop-in 纳入读取面并在 §7 实施注意登记。
