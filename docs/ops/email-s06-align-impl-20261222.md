# #414 邮件链 AI 主推键集 S06 对齐·实施报告(2026-12-22)

> 分支 `feat/email-s06-align-20261222`(基于 origin/main `94c50cc73`)。
> 版本标记 **v1.1.23**(§5.4⑥:动数据层判定口径,发版本标记不回测基准定义,v1.1.1 先例)。
> 用户拍板(2026-12-22)「确认 按你推荐的走」= 调研报告推荐方案。
> 查证报告:/tmp/agent-progress-414-verify.md(主控侧,含方案三件套)。

## 一、改动本体(4 文件 + 1 新测试)

### 1. scripts/check_signals.py(核心)
- **新增 S06 判定函数区**(L729-849):`S06_STATE_PATH`(前端同源快照 `static-site/data/kelly_mode_s06_state.json`)、`_S06_VOTABLE_BASES`(与 queries._CONSENSUS_MODE_IDS 同源 7 模式)、`_s06_state()`(懒加载+字段校验同前端 `_tdsS06StateEnsure`,失败=None 真降级)、`_s06_continuation_base()`(#413 三级退化)、`_s06_base_for_date()`(镜像 common.js `_tdsS06BaseForDate`+#413,per-date 缓存)、`_s06_fade_hit()`(判定主源 `mode_votes[base] is False`;缺失回退键集交集+降级日志;交集空但拦 ⇒ `["bullAuxBackupStop"]` 确定性推导)。
- **`_S06_BASE_PRESET_KEYS`**(L606):`{"a9": 17键(逐位抄 common.js a9 preset), "new14": AI_MACRO_KEYS}`——new14 单源引用不抄第二份。
- **AI_MACRO_KEYS(L595)语义收窄**:键值不变(=NEW14 14 键=权威 new14 生产键集),注释标注「不再作判定白名单,=new14 基座(S06 off_base)」。
- **AI_MACRO_KEY_CN 补 4 键**:`v1HighVol20 高波动>90分位 / r1VolRatioLow 量能萎缩<10分位 / r2gLowRatingQ3 7-9月+低评+低分 / bullAuxBackupStop 牛市×辅备买全停`(与前端 app.js `_AI_MACRO_BACKUP_NAMES` 权威同字)。
- **三消费点切换**(§23.3 举一反三=同一判定被邮件主推过滤/邮件徽标/飞书 post 三处共用,一并切):
  - 主推候选过滤 `build_ai_suggest_map`(L909):`_s06_fade_hit(m, date)` 命中即剔除;
  - 徽标 `_calc_signal_markers`(L951):ai_fade/ai_fade_keys 改走 `_s06_fade_hit`;
  - 飞书 `_signal_post_row`/`build_feishu_post`(§23.10 同链同源)。
- **date 传参链**:全部调用点(build_email/_build_timeline_html/push_subscriptions/main 两处)传运行日;main 内新增一次性日志「#414 邮件链 S06 当日基座: base=…(reason)」+ #61 统计行复用 `_s06_fade_hit`。

### 2. scripts/check_fade_keys_alignment.py(机检改造)
- **A2 重写**为「邮件链 S06 基座契约」四子断言:①`S06_STATE_PATH` 赋值行指向同源快照(锚定赋值行本体,防注释提文件名即静默通过——判别力关发现的弱断言已修)②`mode_votes` 表决形态(`_votes.get(base) is False`)③`_S06_BASE_PRESET_KEYS["a9"]`==common.js a9 preset 逐位 ④`["new14"]` 引用 `AI_MACRO_KEYS` 且==new14 preset(==权威)。ast 抽取兼容 `AnnAssign`(带类型注解赋值,首跑漏抽的坑)。
- **A3 中文名覆盖集扩为 a9∪new14 并集**(23 键);**A6** 锚定来源文字改「off_base(=new14)」值不变;docstring ②③⑥ 同步改写。

### 3. app/queries.py(L723 注释)
登记点注释更新:邮件白名单表述改为「邮件链=v1.1.23/#414 起按日基座消费 mode_votes 表决;AI_MACRO_KEYS 语义收窄为 new14 基座键集」。

### 4. static-site/app.js(L3196 注释,纯注释无行为变更)
`_AI_MACRO_FALLBACK_KEYS` 上方注释补 #414 语义收窄说明(§21)。

### 5. README.md
- L78 段尾「邮件链路暂不启用 S06(截至 v1.1.8 仍不启用)」→「v1.1.23(#414)对齐启用」;
- 新增 `#### v1.1.23(2026-12-22 合入)` 版本段(§5.4⑥ 发版联动:README 版本链顺延)。

### 6. scripts/tests/test_414_email_s06_align_20261222.py(新)
10 用例 40+ 断言(计数下限防 0 断言假绿),fixture 化快照(tmp_path,不读主仓真快照、不依赖 today、零外发)。

## 二、用户 6 项拍板逐项落位

| # | 拍板 | 落位 |
|---|---|---|
| ① | 外发行为变更=确认改 | 邮件+飞书三消费点全部切 S06(§23.10 同链一并核) |
| ② | 兜底与前端 1:1 | `_s06_base_for_date` #413 三级退化 + 覆盖期缺行/快照缺失 fail-open+警示,单测分支矩阵全覆盖 |
| ③ | bullAuxBackupStop 补判按调研推荐 | 查证实证:queries `_ai_macro_mode_votes` **已含** bull 特判(L1041-1044),邮件链直接消费 mode_votes 即天然继承;交集空且拦 ⇒ 缘由键确定性推导为 bullAuxBackupStop(单测在案) |
| ④ | 17:50/20:35 时点窗不动调度 | 定格窗语义=晚于 coverage_end 走「快照最新口径延续」(同前端同时段口径,注释 L726 在案);调度零改动 |
| ⑤ | 历史邮件不回溯 | 判定按运行日,无回溯逻辑;diff 不含任何历史重发 |
| ⑥ | 发中间版本标记 v1.1.23 | README 版本段 + app.js/queries 注释 + 本报告;18 处登记点对照见 §四 |

## 三、复现段(命令+12-21 场景)

```bash
# 1. 机检(七断言,正常态)
python3 scripts/check_fade_keys_alignment.py        # → 全 PASS exit=0(A1-A7)
# 2. 判别力关(人为回退,机检必 FAIL)
#    a) 把 _s06_fade_hit 的 `intercepted = (_votes.get(base) is False)` 换成键集交集 → A2 FAIL「未按注入层 mode_votes 表决判定」
#    b) 把 S06_STATE_PATH 的 "kelly_mode_s06_state.json" 改名 → A2 FAIL「S06_STATE_PATH 未指向 kelly_mode_s06_state.json」
#    c) a9 键集删 r1VolRatioLow → A2 FAIL「a9 基座键集不一致: 差集=['r1VolRatioLow']」
# 3. 单测(10 用例,fixture 快照)
python3 -m pytest -q scripts/tests/test_414_email_s06_align_20261222.py   # → 10 passed
# 4. 单测判别力关:回退 check_signals.py 判定为旧 NEW14 白名单交集 → 4 failed
#    (test_base/test_state_missing 6 passed 属分支矩阵,回退态应红的是 a9/bull/12-21 场景/源码形状 4 用例)
```

**12-21 病灶场景**(单测 `test_ai_suggest_map_12_21_scenario` 端到端在案):
- 输入:基建/交通(buy_aux,`excludeSpecialBear`∈a9∉NEW14,基建 track_score 90>空港 70)、空港(buy,未命中);
- a9 基座日(2026-12-21):基建/交通 `ai_fade=True`、徽标=「AI降亏·建议回避【追关注×熊市交叉(四档)】」、**top1=空港**(改前=基建照进 top1=12-21 病灶);
- new14 基座日(2026-12-20):基建/交通不拦、**top1=基建、ai_rank=1**(与改前行为逐位一致=防误伤)。
- 邮件 HTML 徽标与飞书文本徽标含同一字符串(§23.10 一致性,单测在案)。

**诚实标注**:
- 云上真数据 e2e 未跑(ssh key 在主控环境不可得):单测用主仓真实快照结构(11-05 版字段形状)+自造 overview fixture;云上行为以代码路径确定性为准(读同源快照文件,云上 20:35 timer 每日重生,字段形状经 `check_s06_state.py` 机检保证)。
- 查证报告曾记「mode_votes 不含 bull 特判」与代码不符(queries.py:1041-1044 明确含),实测代码为准——本实现因此无需复刻 tier join,直接消费表决值。

## 四、§23.3 举一反三:登记点与消费点清单

**AI_MACRO_KEYS 全仓消费点(grep 全量,零遗漏)**:check_signals.py(定义+内部引用,已改)/ check_fade_keys_alignment.py(机检,已改)/ app/queries.py:723(注释,已改)/ app.js:3195(注释,已改)/ 新单测。NEW14 判定其他消费点(overfit RECENT_KEYS=打标层 26 键、lab/app preset 表)均不动=设计如此。

**18 处键集登记点对照(v115 审计表 §三)**:①mine24 权威②loss_rules 映射③common.js preset(a9 键集本次首次纳入机检对账)④`_KELLY_FADE_DEFAULT_MODE`⑤⑥app.js 两处回退⑦`_AI_MACRO_FILTER_NAMES`(兜底路径,行为不变)⑧`_AI_MACRO_BACKUP_NAMES`⑨⑩lab.js 回退/迁移⑪check_signals AI_MACRO_KEYS(=本次核心,语义收窄键值不变)⑫KEY_CN/BACKUP_CN(补 4 键,a9∪new14 23 键全覆盖)⑬queries 注释(已改;`_AI_MACRO_TOGGLE_NAMES` 死表=审计遗留 R4,零消费点,不动)⑭queries 注入层(行为不变,mode_votes 已预计算)⑮overfit RECENT_KEYS(不变,机检 A5 PASS)⑯gen_kelly_loss_features(不适用)⑰check_data_integrity(不适用)⑱audit_bug_patterns D2(不适用)。**全部 18 处已逐项核过,无漏同步项。**

purpose-notes.js/lab.js 无邮件口径公示点(grep「邮件」0 命中;唯一 S06 命中在 lab.sigkelly 凯利区文案,不涉邮件)=§21 公示面=README+app.js 注释两处,已改。

## 五、边界维度清单(tester skill §5.3.1 七轴,供 reviewer §10.8 独立复核对账)

| 轴 | 维度 | 测/不测 | 理由 | 来源 |
|---|---|---|---|---|
| ① | 输入域:mode_votes 缺失/非 dict/filters 空/date 空/非数字日期串 | **测** | `test_fade_hit_mode_votes_missing_fallback`(单测)/`test_fade_hit_bull_special_derivation`/`test_ai_suggest_map_date_empty_fail_open`/日期容忍 `20261220` | 判定函数签名与快照行解析 |
| ② | 状态组合:a9 vs new14 基座日/未知基座/快照缺失/字段缺失 | **测** | `test_fade_hit_a9_vs_new14`/`test_state_missing_fail_open`/`test_base_for_date_branches`(bad_mode→off_base) | 拍板②兜底语义 |
| ③ | 时序:17:50/20:35 定格窗(>coverage_end)/早于 coverage_start/覆盖期缺行 | **测** | `test_base_for_date_branches` out_of_range_fallback 三级退化 + no_row | 拍板④定格窗语义 |
| ④ | 上下游依赖:overview 注入层 mode_votes 变更→邮件/飞书/主推三消费点同读 | **测**(消费同源)+机检 A2② | 三消费点共用 `_s06_fade_hit` 单源(源码形状单测锚点) | §22/§23.3 |
| ⑤ | 极端值:daily 空数组/全部键集命中/交集空 | **测** | daily 空降级(`test_state_missing_fail_open`)/NEW14 全键逐位拦(`test_new14_base_day_old_behavior_parity`)/交集空=bull 推导 | 字段校验与推导分支 |
| ⑥ | 回退路径:快照读不出 fail-open+警示日志 | **测** | `test_state_missing_fail_open`(警告路径代码在案 L747/754/816);**不测**日志文本逐字断言=降级语义已由返回值断言覆盖,日志文本属展示层 | 拍板② |
| ⑦ | 并发与重入:多进程同读快照 | **不测** | 邮件链单进程顺序执行(云上 timer 单实例);快照只读不写;模块级缓存仅进程内无共享态 | check_signals 架构(既有事实,无新增共享态) |

**配套硬约束核对**:①单测零环境依赖(纯 pytest+stdlib,CI 可跑)②清单来源逐维标注如上③零时敏用例(不取 today,fixture 日期写死历史日,无隔天红风险)。

## 六、测试结果

- 单测:`python3 -m pytest -q scripts/tests/test_414_email_s06_align_20261222.py` → **10 passed**(8.83s,40+ 断言)。
- 判别力关:机检 3 组人为破坏全 FAIL(快照路径/mode_votes 形态/a9 丢键);单测回退旧白名单 4 failed。
- 机检正常态:七断言全 PASS exit=0。
- 全量 `pytest -q scripts/tests/`:见下(原样计数)。

`python3 -m pytest -q scripts/tests/` → 原样末行 **`6977 passed, 7 skipped, 1 warning, 176 subtests passed in 978.95s (0:16:18)`**,exit=0,**0 failed**(L56:计数原样上报禁删)。

## 七、commit

- 本分支:`feat/email-s06-align-20261222`,commit 见 git log(合并入口走 main-merge,hash 以 `git log origin/main` 为准)。
- 不 push main(agent 纪律);不含根目录 data/ 与 static-site/data/(gitignored)。
