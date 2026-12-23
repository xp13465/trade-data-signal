#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""extend_trade_calendar.py —— 按官方节假日安排补交易日历未来年份(2026-12-23)。

【为什么需要它(病灶, 2026-12-22 22:45 事故)】
  sim_trade_trigger signal 阶段 exit=1「交易日历不足: 无法计算 20261222 的 D+10
  卖出日」——data/trade_dates.txt 只到 20261231。生成链审计(见
  docs/ops/trade-calendar-fix-20261223.md):
    · 唯一自动刷新方 = app/calendar.refresh_trade_dates(akshare 新浪
      tool_trade_date_hist_sina), 其入口 collect.sh→app.scheduler 在云上**无
      systemd 单元挂载**(update_all 走 pipeline.sh 不经 scheduler), 文件 mtime
      停在 2026-09-12;
    · 且新浪源本身最晚 20261231(2026-12-23 实测, 云上直连同)——官方安排已发布
      但源未收录, 刷新成功也补不出 2027。
  ⇒ 需要一条**不依赖第三方源收录时效**的补历通道: 按国务院官方节假日安排直接
  计算未来年份交易日。

【数据来源(权威, 2026-12-23 实测拉取)】
  国务院办公厅《关于2027年部分节假日安排的通知》(国办发明电〔2026〕10号,
  2026-11-05 发布) —— https://www.gov.cn/zhengce/content/202611/content_7085101.htm
  明细(通知原文逐字):
    一、元旦: 1月1日(周五)至3日(周日)放假, 共3天。
    二、春节: 2月5日(农历除夕、周五)至13日(周六)放假调休, 共9天。
       1月31日(周日)、2月14日(周日)上班。
    三、清明节: 4月3日(周六)至5日(周一)放假, 共3天。
    四、劳动节: 5月1日(周六)至5日(周三)放假调休, 共5天。5月8日(周六)上班。
    五、端午节: 6月9日(周三)放假, 共1天。
    六、中秋节: 9月15日(周三)放假, 共1天。
    七、国庆节: 10月1日(周五)至7日(周四)放假调休, 共7天。
       9月26日(周日)、10月9日(周六)上班。
  A股开市规则(历史一致): 交易日 = 周一~周五 − 法定节假日放假区间; **调休上班的
  周六/周日股市不开市**(如 2027-01-31、02-14、05-08、09-26、10-09 为工作日但
  非交易日)。交易所历年休市通知与国办通知逐日一致, 无额外休市日。

【用法】
  python3 scripts/extend_trade_calendar.py --dry-run     # 只打印将追加的日期
  python3 scripts/extend_trade_calendar.py               # 追加进 --file(原子写)
  python3 scripts/extend_trade_calendar.py --file /path/trade_dates.txt --year 2027
  python3 scripts/extend_trade_calendar.py --verify      # 校验文件含 2027 且与官方安排一致
  退出码: 0=成功/无需追加; 1=verify 失败或写入后校验失败; 2=参数/内部错误。

【边界(诚实标注)】
  · 只内置 2027 官方表; 2028 起官方未发布, 拒绝生成(报错而非瞎编)——每年国务院
    发布后把新表加进 HOLIDAY_TABLE, 或等 akshare 源收录后由 refresh_trade_dates
    自然并入(2026-12-23 起 refresh 为「并集合并」语义, 不会洗掉本脚本补的日期)。
  · 不改不删既有日期(只追加); 既有 2026 及以前 = 新浪源逐位一致(2026-12-23 diff 实测为空)。
"""
from __future__ import annotations

import argparse
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).absolute().parent))
from pick_repo import data_root  # noqa: E402  (#384 批4: 数据根唯一权威入口)

# 官方节假日放假区间(国办发明电〔2026〕10号, 逐字对照通知原文; 含周末整段照抄以便审计)
HOLIDAY_TABLE: dict[int, list[tuple[str, str]]] = {
    2027: [
        ("元旦", "2027-01-01", "2027-01-03"),
        ("春节", "2027-02-05", "2027-02-13"),
        ("清明节", "2027-04-03", "2027-04-05"),
        ("劳动节", "2027-05-01", "2027-05-05"),
        ("端午节", "2027-06-09", "2027-06-09"),
        ("中秋节", "2027-09-15", "2027-09-15"),
        ("国庆节", "2027-10-01", "2027-10-07"),
    ],
}


def _d(s: str) -> date:
    y, m, dd = s.split("-")
    return date(int(y), int(m), int(dd))


def year_trading_days(year: int) -> list[str]:
    """计算某年 A股交易日(YYYYMMDD 升序): 周一~周五 − 官方放假区间内的日期。

    放假区间照抄通知(含其中周末); 周末本就非交易日, 减一次不影响结果;
    调休上班的周末**不**加回(股市不开市)。无官方表的年份直接抛错, 不瞎编。
    """
    if year not in HOLIDAY_TABLE:
        raise ValueError(f"{year} 年官方节假日安排未收录(国办通知发布后先补 HOLIDAY_TABLE)")
    closed: set[date] = set()
    for _name, s0, s1 in HOLIDAY_TABLE[year]:
        cur, end = _d(s0), _d(s1)
        while cur <= end:
            closed.add(cur)
            cur += timedelta(days=1)
    out: list[str] = []
    cur = date(year, 1, 1)
    while cur <= date(year, 12, 31):
        if cur.weekday() < 5 and cur not in closed:
            out.append(cur.strftime("%Y%m%d"))
        cur += timedelta(days=1)
    return out


def load_calendar(p: Path) -> list[str]:
    return [l.strip() for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]


def write_atomic(p: Path, dates: list[str]) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text("\n".join(dates) + "\n", encoding="utf-8")
    tmp.replace(p)


def verify(path: Path, year: int) -> tuple[bool, str]:
    """校验文件中该年日期 == 官方表推算结果(逐位)。"""
    have = [d for d in load_calendar(path) if d.startswith(str(year))]
    want = year_trading_days(year)
    if have == want:
        return True, f"{year} 年 {len(want)} 个交易日与官方安排逐位一致"
    miss = sorted(set(want) - set(have))
    extra = sorted(set(have) - set(want))
    return False, f"{year} 年不一致: 缺 {miss[:8]}{'...' if len(miss) > 8 else ''}; 多 {extra[:8]}"


def main_args(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="按官方节假日安排补交易日历(仅追加)")
    ap.add_argument("--file", default=str(data_root() / "data" / "trade_dates.txt"),
                    help="交易日历文件(缺省=数据仓 data/trade_dates.txt)")
    ap.add_argument("--year", type=int, default=2027)
    ap.add_argument("--dry-run", action="store_true", help="只打印将追加的日期, 不写")
    ap.add_argument("--verify", action="store_true", help="只校验不追加(不一致 exit 1)")
    a = ap.parse_args(argv)
    p = Path(a.file)
    if not p.exists():
        print(f"FAIL 日历文件不存在: {p}", file=sys.stderr)
        return 2
    try:
        want = year_trading_days(a.year)
    except ValueError as e:
        print(f"FAIL {e}", file=sys.stderr)
        return 2
    if a.verify:
        ok, msg = verify(p, a.year)
        print(("PASS " if ok else "FAIL ") + msg)
        return 0 if ok else 1
    have = load_calendar(p)
    have_set = set(have)
    new = [d for d in want if d not in have_set]
    if not new:
        print(f"OK {a.year} 年 {len(want)} 个交易日已全部在历, 无需追加")
        return 0
    if a.dry_run:
        print(f"[dry-run] 将追加 {a.year} 年 {len(new)} 个交易日: {new[0]}..{new[-1]}")
        return 0
    merged = sorted(have_set | set(want))
    write_atomic(p, merged)
    ok, msg = verify(p, a.year)
    print(("PASS " if ok else "FAIL ") + f"已原子追加 {a.year} 年 {len(new)} 个交易日"
          f"({new[0]}..{new[-1]}), 文件共 {len(merged)} 行; " + msg)
    return 0 if ok else 1


def main() -> int:
    return main_args(None)


if __name__ == "__main__":
    sys.exit(main())
