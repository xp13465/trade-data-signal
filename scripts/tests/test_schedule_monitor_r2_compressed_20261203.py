"""_curl_r2_json 加 --compressed 的回归测试(2026-12-03 告警降噪批 A)。

背景: overview.json 3.63MB 跨境未压缩抖动 2.55~19.70s(云上实测 10 次),
偶尔 >20s 即被判「R2 直连不可达」发 SEVERE 邮件。加 --compressed 后
CF 回 gzip 约 265KB、实测 2.37/2.41/3.76s。

测试方式: 从 scripts/schedule_monitor.sh 的嵌入式 Python 段抽出
`_curl_r2_json` 函数定义, 对本地 HTTP 服务(只有请求带 Accept-Encoding: gzip
才回 gzip + Content-Encoding: gzip)真实跑一遍:
  - 请求必须协商到 gzip(删掉 --compressed 这条会红);
  - curl 自动解压后 stdout 是可解析的明文 JSON(含中文, 验证 text 解码)。
"""
import gzip
import http.server
import json
import subprocess
import textwrap
import threading
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[2]
PAYLOAD = {'collected_at': '20261202 21:41:03', 'keys': 56, 'note': '中文负载'}


def _extract_curl_fn():
    """从 shell 里抽出 `_curl_r2_json` 定义(缩进 4 空格的在 try: 内嵌函数)。"""
    lines = (ROOT / 'scripts/schedule_monitor.sh').read_text(encoding='utf-8').splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith('    def _curl_r2_json('))
    body = [lines[start]]
    for line in lines[start + 1:]:
        if line.strip() and not line.startswith('        '):
            break
        body.append(line)
    source = textwrap.dedent('\n'.join(body))
    namespace = {'json': json, 'subprocess': subprocess}
    exec(compile(source, '<extracted _curl_r2_json>', 'exec'), namespace)
    return namespace['_curl_r2_json'], source


class GzipHandler(http.server.BaseHTTPRequestHandler):
    seen_encodings = []

    def do_GET(self):  # noqa: N802 (stdlib 命名)
        accept = self.headers.get('Accept-Encoding', '')
        type(self).seen_encodings.append(accept)
        if 'gzip' in accept:
            body = gzip.compress(json.dumps(PAYLOAD, ensure_ascii=False).encode('utf-8'))
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Encoding', 'gzip')
        else:
            body = json.dumps(PAYLOAD, ensure_ascii=False).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # 静默
        pass


class CurlCompressedTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), GzipHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def test_source_uses_compressed(self):
        _, source = _extract_curl_fn()
        self.assertIn('"--compressed"', source)

    def test_parses_gzip_response_with_chinese(self):
        GzipHandler.seen_encodings.clear()
        fn, _ = _extract_curl_fn()
        fn.__globals__['R2_BASE'] = f'http://127.0.0.1:{self.port}'
        data, err = fn('overview.json', timeout=10)
        self.assertIsNone(err)
        self.assertEqual(data, PAYLOAD)
        self.assertTrue(GzipHandler.seen_encodings)
        self.assertTrue(all('gzip' in a for a in GzipHandler.seen_encodings),
                        f'请求未协商 gzip: {GzipHandler.seen_encodings}')


if __name__ == '__main__':
    unittest.main()