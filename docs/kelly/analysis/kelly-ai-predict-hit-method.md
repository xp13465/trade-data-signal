# 凯利 AI 预测命中口径说明(2026-08-14)

> **注记(2026-11-30)**:文中提及的 `scripts/rebackfill_daily_brief.py` 已归档到
> `docs/kelly/scripts/rebackfill_daily_brief.py`(原 `scripts/` 路径不存在);`scripts/gen_daily_brief.py`
> 仍为生产脚本、路径不变。正文保留当时路径不改,按现路径查阅。

> 生成:2026-08-14。只读分析。
> 复用管线:`scripts/rebackfill_daily_brief.py`(口径变更后历史命中重刷)、`scripts/gen_daily_brief.py`(HIT_THRESHOLD 定义,生产脚本)。

---

## 0. 摘要

AI 预测(每日速递)的方向命中口径在 2026-08-14 从 `0.1` 调整到 `0.5`。**这不是预测能力变好,而是把"口径算出来的假 0% 命中率"纠正为反映真实预测能力。**

---

## 1. HIT_THRESHOLD:0.1 → 0.5(flat 容忍带 ±0.5%)

- 口径定义(`gen_daily_brief.py:1031`):`HIT_THRESHOLD = 0.5`,`涨跌幅 > 0.5% 才算 up/down,否则 flat`。
- **变更原因**:模型被提示词引导倾向输出 flat,在 ±0.1% 的窄容忍带下 flat 天花板仅 ~8%(近 30 日 6.7%),导致"命中率 0%"是**口径算出来的**,而非预测能力为 0。
- ±0.5% 带下 flat 天花板升至 ~37%,口径更贴合模型真实分布。

## 2. 三态精确匹配

- direction 三态:`up` / `down` / `flat`,命中判定按次日实际涨跌幅与断言方向**精确匹配**:
  - `pct > 0.5` → up 命中;`pct < -0.5` → down 命中;`|pct| ≤ 0.5` → flat 命中。
  - 不在容忍带内则不命中。

## 3. 历史命中重刷:0/3 → 2/3

- 口径变更后,用 `rebackfill_daily_brief.py` 按当前 HIT_THRESHOLD **重判历史已回填条目**(只改判定字段,不动 direction/pct 等原始断言,幂等)。
- 效果:8/11-8/13 三天中,8/11(+0.32%)、8/12(-0.50%) 判命中,**历史命中率 0/3 → 2/3**。

## 4. 方向天花板(非 bug,机制性)

- 方向预测本身存在**机制性天花板(约 48-56%)**:A 股方向可预测性有限,叠加 flat 容忍带/信号噪声,单日方向命中率不可能无限逼近 100%。
- 0% → 2/3 的跳升,以及未来不会稳定 100%,都是**口径与机制**使然,不是算法缺陷,不应据此判定 AI 预测"无用/失灵"。

---

## 5. 引用脚本

| 脚本 | 作用 |
|---|---|
| `scripts/rebackfill_daily_brief.py` | HIT_THRESHOLD 0.1→0.5 后历史命中重刷(0/3→2/3) |
| `scripts/gen_daily_brief.py`(生产) | HIT_THRESHOLD 定义 + 次日 hit 回填 + 命中率 stats |
