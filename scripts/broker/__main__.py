# -*- coding: utf-8 -*-
"""执行器开关自检(G7)。

用法::

    EXECUTOR=sim python3 -m scripts.broker --check-executor      # exit 0
    EXECUTOR=dryrun python3 -m scripts.broker --check-executor   # exit 0
    EXECUTOR=real python3 -m scripts.broker --check-executor     # 缺配置 exit 2 + 缺项列表

本命令只做配置校验,绝不创建真实客户端、绝不发网络请求。
"""
from __future__ import annotations

import argparse
import os
import sys

from . import io_log
from .base import REAL_REQUIRED_ENV, BrokerError, load_executor_settings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="执行器开关自检")
    parser.add_argument("--check-executor", action="store_true", help="校验 EXECUTOR 配置后退出")
    args = parser.parse_args(argv)
    if not args.check_executor:
        parser.print_help()
        return 2
    try:
        settings = load_executor_settings(os.environ)
    except BrokerError as exc:
        print(f"[executor] {exc}", file=sys.stderr)
        missing = exc.raw.get("missing") if isinstance(exc.raw, dict) else None
        if missing:
            print("[executor] 缺失配置项: " + ", ".join(missing), file=sys.stderr)
            print(
                "[executor] EXECUTOR=real 必填: " + ", ".join(REAL_REQUIRED_ENV),
                file=sys.stderr,
            )
        return 2

    print(f"[executor] executor={settings.executor} ok")
    if settings.executor == "real":
        print(f"[executor] broker_url={settings.broker_url}")
        print(f"[executor] broker_account={io_log.mask_account(settings.broker_account)}")
        print("[executor] 本次仅校验配置,未连接券商")
    else:
        print("[executor] 使用 MockBroker(确定性撮合,不连接真实券商)")
    return 0


if __name__ == "__main__":
    sys.exit(main())