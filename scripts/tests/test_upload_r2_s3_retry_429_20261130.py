# -*- coding: utf-8 -*-
"""P1(2026-11-30): s3_request / s3_head 单请求重试补 429/408。

依据 /tmp/backup-ledger-report-20261130.md:
- 10-21 `etf/589050-all.json [PUT] status=429` 直接落 failed(旧条件只重试 >=500);
- 11-12 `index/thsc_301079-all.json [回读] 429` 被 HEAD 判成「对象不存在」(疑似误判);
- 同文件 `_classify_transfer_error` 把 408/429 归 network 可重试, 两处口径对齐; 425 也归 network
  但本层不重试(R2 未观测到 425)。审查低危① 2026-11-30 订正原注释「425 已对齐」的误述。

本文件锁定:
  ① s3_request 429→200 ⇒ 成功且恰好 2 次连接;
  ② s3_request 连续 5 次 429 ⇒ 有上限, 恰好 5 次后返回 429(不死循环), 退避 1/2/4/8s;
  ③ s3_head 429→200 同构; ④ 408 同属可重试。
零网络: HTTPSConnection 被 fake 接管(同 test_upload_retry_capture_fix_20261117 技法);
运行日无关(L51: 无 date.today() 断言)。
"""
import ast
import io
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
SOURCE = SCRIPTS / "upload_r2.py"


class FakeSession:
    """按序吐状态的假传输层: 记录每次连接请求, getresponse 消费下一个状态。"""

    def __init__(self, statuses, etag='"etag-fake"'):
        self.statuses = list(statuses)
        self.etag = etag
        self.requests = []

    def connect(self):
        session = self

        class Connection:
            sock = None

            def __init__(self, *a, **k):
                pass

            def request(self, method, uri=None, body=None, headers=None):
                session.requests.append(method)

            def getresponse(self):
                status = session.statuses.pop(0)
                headers = {"ETag": session.etag, "Content-Length": "3"}
                return types.SimpleNamespace(
                    status=status, read=io.BytesIO(b"abc").read,
                    getheaders=lambda: list(headers.items()),
                    getheader=lambda k, default=None: headers.get(k, default))

            def close(self):
                pass

        return Connection


@pytest.fixture
def mod(tmp_path, monkeypatch):
    for name in ('R2_BUCKET', 'R2_S3_ENDPOINT', 'R2_S3_ACCESS_KEY_ID', 'R2_S3_SECRET_ACCESS_KEY'):
        monkeypatch.setenv(name, 'https://fake.invalid' if name.endswith('ENDPOINT') else 'fake')
    monkeypatch.setenv('REPO', str(tmp_path))
    monkeypatch.setenv('GIT_REPO', str(tmp_path))
    monkeypatch.setenv('MAIN_REPO', str(tmp_path))
    tree = ast.parse(SOURCE.read_text())
    # 只剥离模块初始化读真实 .env / stdout reconfigure; 生产函数原样执行。
    tree.body = [n for n in tree.body if not (
        isinstance(n, ast.Expr) and isinstance(n.value, ast.Call)
        and (getattr(n.value.func, 'id', '') == 'load_env'
             or getattr(n.value.func, 'attr', '') == 'reconfigure'))]
    m = types.ModuleType('isolated_r2_s3retry'); m.__file__ = str(SOURCE)
    exec(compile(tree, str(SOURCE), 'exec'), m.__dict__)
    monkeypatch.setattr(m, '_route_bucket', lambda b: ('fake.invalid', 'fake', 'fake'))
    monkeypatch.setattr(m, 'BUCKET', 'public')
    sleeps = []
    monkeypatch.setattr(m, '_work_sleep', lambda wait: sleeps.append(wait))
    m.sleeps = sleeps
    return m


def install(m, monkeypatch, session):
    monkeypatch.setattr(m.http.client, 'HTTPSConnection', lambda *a, **k: session.connect()())


@pytest.mark.parametrize("code", [429, 408])
def test_s3_request_retries_throttle_then_succeeds(mod, monkeypatch, code):
    """① s3_request 限流/超时(429/408)→200 ⇒ 成功, 恰好 2 次请求。"""
    session = FakeSession([code, 200])
    install(mod, monkeypatch, session)
    status, data = mod.s3_request('GET', 'data/x.json')
    assert status == 200 and data == b"abc"
    assert len(session.requests) == 2
    assert mod.sleeps == [1]          # 第一次退避 1s


def test_s3_request_five_throttles_bounded(mod, monkeypatch):
    """② 连续 5 次 429 ⇒ 有上限(恰好 5 次), 最终如实返回 429, 不死循环。"""
    session = FakeSession([429] * 5)
    install(mod, monkeypatch, session)
    status, _ = mod.s3_request('PUT', 'data/x.json', payload=b'abc')
    assert status == 429
    assert len(session.requests) == 5
    assert mod.sleeps == [1, 2, 4, 8]


@pytest.mark.parametrize("code", [429, 408])
def test_s3_head_retries_throttle_then_succeeds(mod, monkeypatch, code):
    """③④ s3_head 429/408→200 同构 ⇒ 读到 ETag, 恰好 2 次 HEAD。"""
    session = FakeSession([code, 200])
    install(mod, monkeypatch, session)
    status, etag = mod.s3_head('data/x.json')
    assert status == 200 and etag == '"etag-fake"'
    assert session.requests == ['HEAD', 'HEAD']


def test_s3_head_five_throttles_bounded(mod, monkeypatch):
    """s3_head 连续限流 ⇒ 有上限(恰好 5 次)后如实返回 429, 不死循环。"""
    session = FakeSession([429] * 5)
    install(mod, monkeypatch, session)
    status, _ = mod.s3_head('data/x.json')
    assert status == 429
    assert len(session.requests) == 5
    assert mod.sleeps == [1, 2, 4, 8]


def test_permanent_404_still_not_retried(mod, monkeypatch):
    """回归: 404 不属可重试(保持原有「缺失」语义, 单次返回)。"""
    session = FakeSession([404])
    install(mod, monkeypatch, session)
    status, _ = mod.s3_head('data/x.json')
    assert status == 404 and len(session.requests) == 1