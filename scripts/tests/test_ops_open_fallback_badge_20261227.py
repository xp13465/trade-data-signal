"""用 Node 运行时执行持仓表「开盘价兜底」角标判据单测(#451 审查非阻断①)。"""
import subprocess
from pathlib import Path


def test_ops_open_fallback_badge():
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        ["node", "--test", str(root / "scripts/tests/test_ops_open_fallback_badge_20261227.cjs")],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
