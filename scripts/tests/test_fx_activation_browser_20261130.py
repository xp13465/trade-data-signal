"""运行 FX 激活态前端守卫测试(真实函数, node:vm, 无网络)。"""
import pathlib
import subprocess
import sys


def test_fx_activation_browser_guard():
    script = pathlib.Path(__file__).with_name("fx_activation_browser_20261130.cjs")
    proc = subprocess.run(["node", "--test", str(script)], capture_output=True, text=True, timeout=90)
    assert proc.returncode == 0, "FX activation browser guard failed:\n" + proc.stdout + proc.stderr