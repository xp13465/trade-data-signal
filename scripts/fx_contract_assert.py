"""首屏三件套(overview / boot.overview / signals_today)契约比较, 含 FX 激活标记兼容。

背景(2026-12-03 运维根因调研 §3, 确定性故障):
  `static-site/export.py:790-802 write_json()` 自 commit `2bdb8e9dc`(2026-11-30 21:57)起,
  给受管 JSON(boot/overview/signals_today/signal_stats/... )统一加保留键 `_fx_activation`
  (active / inactive, 与 FX 总开关 `FX_ACTIVATION_ENABLED` 同源, 前端据此屏蔽静态缓存里的旧值)。
  turnover / fapi / 业务证据三处首屏断言仍按「键集完全相等」比较 ⇒ 12-01、12-02 连续两晚
  turnover 拒绝交付、北交所宽度不上传 R2、业务证据 metadata_failure。不是竞态, 是契约漂移。

口径(不要删除 marker —— FX 开关依赖它做前端屏蔽):
  - `date` / `signals_today` / `signals_meta` 三键逐位相等;
  - `_fx_activation`:
      * 两侧都有 ⇒ 必须相等(防 active/inactive 漂移, 也防一侧回退旧开关状态);
      * 仅一侧有 ⇒ 视为**旧产物过渡期**兼容放行(新代码上线前写的老文件没有 marker;
        write_json 补齐后下一轮自动收敛), 注释即口径, 不做静默猜测;
  - signals_today 除上述四键外的额外键 ⇒ 仍判失败(契约里不准悄悄多字段);
  - boot.overview 除 marker 外必须与 overview.json(去掉 signals_today)逐位相等。

纯读函数, 无 IO / 无网络; 三个调用点共用, 避免三份比较逻辑各自漂移(§6.5 根因修复)。
"""

SIGNAL_KEYS = ("date", "signals_today", "signals_meta")
FX_MARKER = "_fx_activation"
ALLOWED_SIGNAL_KEYS = frozenset(SIGNAL_KEYS + (FX_MARKER,))


def marker_consistent(left: dict, right: dict) -> bool:
    """两侧都有 `_fx_activation` 才比较; 仅一侧有 = 旧产物过渡期, 兼容放行。"""
    if FX_MARKER in left and FX_MARKER in right:
        return left[FX_MARKER] == right[FX_MARKER]
    return True


def first_screen_contract(overview, boot_overview, signals):
    """首屏三件套契约。返回 `(ok, reason)`; ok=False 时 reason 可直接拼进异常文案。"""
    if not isinstance(overview, dict):
        return False, "overview 缺失或非对象"
    if not isinstance(boot_overview, dict):
        return False, "boot.overview 缺失或非对象"
    if not isinstance(signals, dict):
        return False, "signals_today 缺失或非对象"

    unknown = sorted(set(signals) - ALLOWED_SIGNAL_KEYS)
    if unknown:
        return False, f"signals_today 出现未登记键 {unknown}"
    for key in SIGNAL_KEYS:
        if signals.get(key) != overview.get(key):
            return False, f"signals_today.{key} 与 overview 不一致"
    if not marker_consistent(signals, overview):
        return False, (f"_fx_activation 不一致(signals_today={signals.get(FX_MARKER)!r} / "
                       f"overview={overview.get(FX_MARKER)!r})")

    expected_boot = {k: v for k, v in overview.items() if k != "signals_today"}
    if not marker_consistent(boot_overview, overview):
        return False, (f"boot.overview._fx_activation 与 overview 不一致"
                       f"(boot={boot_overview.get(FX_MARKER)!r} / overview={overview.get(FX_MARKER)!r})")
    expected_boot.pop(FX_MARKER, None)
    actual_boot = {k: v for k, v in boot_overview.items() if k != FX_MARKER}
    if actual_boot != expected_boot:
        diff = sorted(set(actual_boot) ^ set(expected_boot)) or sorted(
            k for k in expected_boot if actual_boot.get(k) != expected_boot.get(k))
        return False, f"boot.overview 与 overview(去掉 signals_today)不一致, 差异键={diff[:8]}"
    return True, ""