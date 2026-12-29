"""R2 关键键覆盖协议。仅由 upload_r2 在既有锁域内调用，不是多对象事务。"""
import gzip
import hashlib
import json
import os
import random
import re
import time
import uuid
import fcntl
import shutil
import sys
import threading
from contextlib import contextmanager
from pathlib import Path

PAIR = ('data/overfit_monitor.json', 'data/overfit_monitor_ext.json')
CRITICAL = frozenset((*PAIR, 'data/nextday_plan.json', 'data/auto_trade_steps.json',
                      'data/signal_kelly_day_snapshot.json'))


def protected(key):
    return key in CRITICAL or bool(re.fullmatch(r'nav_bucket/[^/]+\.json', key))


# ---- 传输层有界重试(2026-11-17;依据 /tmp/rca-backup-nav-20261116.md 实测) ----
# 病灶: 条件 PUT 设计上只发一次(upload_r2.s3_request 对 if-match/if-none-match 请求 attempts=1),
# 跨境链拥塞时一次 TLS 断连/响应丢失即判死。2026-11-16 晚 upload p50 49.4s / max 600.1s(基线
# ~16s), 两种报错同源: 15 份主对象 `write unconfirmed HTTP 0` + 15 份备份桶
# `backup readback SHA256 mismatch`(备份键内容寻址, 该报错真实语义 = 备份 PUT 未落地、读回 404 空)。
#
# 边界(测试逐条锁定, 见 scripts/tests/test_upload_retry_capture_fix_20261117.py):
#   - 只重放**传输层**失败: st==0(连接断/响应丢失) / st>=500(服务端偶发) / 条件 PUT 返回 200
#     但 write-id+sha 读回确认不到(GET 侧同属传输故障); 备份桶侧 = 读回为空(404)或 GET 报错。
#   - 412 Precondition Failed: **绝不重试、绝不覆盖**。唯一例外: 前序尝试本身是传输层失败, 本次
#     412 可能由「自己那次写入已落地」造成 —— 先按 write_id+sha 确认, 确认到自己的字节才算成功
#     (不覆盖任何他人写入), 确认不到如实失败。
#   - 永久性 4xx(412 除外)、备份读回内容确不相同(内容寻址路径上出现别的字节=真异常): 不重试。
#   - 重试耗尽: 与改动前同口径判失败(UnsafeWrite ⇒ 上游 rc=1), **不吞错**。
#   - 每对象最多 TRANSPORT_RETRIES 次重试(共 3 次尝试), 退避 2s → 8s + 抖动; 退避一律走
#     `_work_sleep`(受 #364 工作预算约束), 每次重试前过 `_work_budget_check`。
TRANSPORT_RETRIES = 2
TRANSPORT_BACKOFF_SECONDS = (2.0, 8.0)

# 关键存储文件数预算(2026-11-25 块3 抽为模块常量, 生产值不变 = 原硬编码 8192; 单测可临时
# monkeypatch 小值以构造「超预算」场景, 不靠造 8000+ 文件拖慢门禁)。
PROTECTED_FILE_BUDGET = 8192


# ---- retry 级事件轮级计数(#462 2026-12-29; 依据 docs/ops/r2-channel-rca-20261229.md §3.3) ----
# 病灶: readback_empty/connection 这类「重试后成功」的事件只有逐条 R2_WRITE_RETRY 日志、无轮级
# 汇总 —— 12-28 实测 58 条 readback_empty + 27 次 connection 全静默(重试都成功了, 但通道已
# 带病运转无人知晓)。本计数器在 _log_retry 单点递增, 进程收尾由调用方(upload_r2 __main__
# atexit / overfit_monitor main 尾)取走发一条轮级 notice。线程安全: SafeWriter 并发路径共用。
_RETRY_EVENT_COUNTS = {}
_RETRY_EVENT_LOCK = threading.Lock()


def _record_retry_event(key, error_kind):
    """每次重试事件按 error_kind 计数(key 只作占位不存明细, 防泄漏/膨胀)。"""
    with _RETRY_EVENT_LOCK:
        _RETRY_EVENT_COUNTS[error_kind] = _RETRY_EVENT_COUNTS.get(error_kind, 0) + 1


def retry_event_counts():
    """取本轮(进程内累计)retry 事件计数的快照副本 {error_kind: n}。"""
    with _RETRY_EVENT_LOCK:
        return dict(_RETRY_EVENT_COUNTS)


def reset_retry_event_counts():
    """清零(仅测试用; 生产一轮进程只跑一次无需清)。"""
    with _RETRY_EVENT_LOCK:
        _RETRY_EVENT_COUNTS.clear()


def format_retry_summary(scope):
    """轮级汇总正文: 「本轮 R2 写入重试 N 次(readback_empty=x, connection=y...)」。"""
    counts = retry_event_counts()
    if not counts:
        return None
    detail = ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
    total = sum(counts.values())
    return f"[{scope}] 本轮 R2 写入重试 {total} 次({detail}), 均为重试级事件(逐条详情见日志 R2_WRITE_RETRY 行)。"


def retry_wait(attempt):
    """第 attempt 次重试前的退避秒数(2s → 8s, ±20% 抖动, 越界取最后一段)。"""
    base = TRANSPORT_BACKOFF_SECONDS[min(attempt - 1, len(TRANSPORT_BACKOFF_SECONDS) - 1)]
    return base * (1 + random.uniform(-0.2, 0.2))


def _permanent_http(status):
    """永久性 HTTP 状态(4xx; 408/429 属可重试的传输层限流/超时)判定。"""
    return 400 <= status < 500 and status not in (408, 429)


def sha(body):
    return hashlib.sha256(body).hexdigest()


def durable(path, body):
    """数据和父目录均 fsync；ENOSPC/rename 失败向上传播，发送前必须成功。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp.' + uuid.uuid4().hex)
    try:
        with open(tmp, 'xb') as f:
            os.chmod(tmp, 0o600)
            f.write(body); f.flush(); os.fsync(f.fileno())
        os.replace(tmp, path)
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        tmp.unlink(missing_ok=True)


class UnsafeWrite(RuntimeError):
    pass


class BackupDeferred(UnsafeWrite):
    """overfit 主/ext pair 的旧版备份失败, 降级为延后补传(2026-11-30 解耦)。

    只有 `immutable(..., deferrable=True)` 会抛它: 主对象发布不受影响, prepare 把该键
    journal 记为 backup_state=deferred, 保留本地旧字节; 主发布核验后的独立补传阶段重试,
    仍失败则告警(见 upload_r2.backup_catchup / _notify_protected_backup_deferred)。"""


class SafeWriter:
    def __init__(self, api):
        self.a = api
        self.root = api['STATIC_DIR'].parent / 'data' / '.r2-protected'
        self.bucket = api['BUCKET']
        self.backup = api['BACKUP_BUCKET']

    @contextmanager
    def storage_lock(self):
        self.root.mkdir(parents=True, exist_ok=True)
        with open(self.root / '.gc.lock', 'a+b') as lock:
            deadline = time.monotonic() + 10
            while True:
                self.a['_work_budget_check']('protected-storage-lock')
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise UnsafeWrite('protected storage lock timeout')
                    self.a['_work_sleep'](.05)
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def gc(self):
        """在 storage_lock 下按持久引用清理；坏 manifest 一律拒绝删除。

        2026-11-25 块2/块3: 保留集 = GC 引用闭包 + **全部 nonconfirmed 历史**(保守 hold);
        回收路径不再受新增写入配额(cap/8192/reserve)预检阻挡, 只要引用已证明、同锁域、
        清单 durable 落盘成功即可删本地无引用文件; 新写入配额由 store_many 在回收后按
        保留集 + 新 writes 原样拦截。

        容错模式(实例属性 `gc_tolerate_unreadable=True`, 仅自动自愈轮设置, 见
        upload_r2.cmd_recover_protected): 存在无法解析的 journal 时**零删除**并继续 ——
        引用集不完整时删除任何文件都可能删掉坏文件引用的恢复锚点, 故整轮跳过清理、
        保留全部文件与旧 gc 清单, 坏文件留给人工核验。默认(属性未设)保持严格失败,
        既有「坏 manifest 一律拒绝删除」契约不变。
        """
        tolerate = bool(getattr(self, 'gc_tolerate_unreadable', False))
        if any(p.is_symlink() for p in self.root.rglob('*')):
            raise UnsafeWrite('protected storage contains symlink; GC refused')
        keep = {self.root / '.gc.lock', self.root / 'gc-manifest.json'}
        rows = []
        unreadable = []
        for path in self.root.glob('*.json'):
            if path.name == 'gc-manifest.json':
                continue
            try:
                rows.append(json.loads(path.read_text()))
            except (OSError, ValueError):
                if not tolerate:
                    raise
                unreadable.append(path)
            keep.add(path)
        history = {}
        for path in (self.root / 'history').glob('*.json'):
            try:
                row = json.loads(path.read_text())
            except (OSError, ValueError):
                if not tolerate:
                    raise
                unreadable.append(path)
                keep.add(path)
                continue
            history.setdefault(row['key'], []).append((path, row))
            # 2026-11-25 块2(方案 §3.2): 保守保留**所有 nonconfirmed 历史**, 不再只保
            # unknown/pending_purge/非 confirmed pair。preparing/prepared/failed/plain 等
            # 未结状态的行都可能是恢复锚点: 11-25 复核实测 55 条 plain preparing 历史在旧
            # 语义下可被删, 而它们的 old_sha256 payload(103 个/0.29GiB)只有这些行还挂着引用。
            # 保留后其 new/old payload 与 pair 由下方引用闭包递归保住(sha256/old_sha256 +
            # pair manifest.objects)。禁 HISTORY_KEEP=0、禁把未知状态改写成 confirmed 来省空间。
            if row.get('state') != 'confirmed' or row.get('pending_purge'):
                keep.add(path); rows.append(row)
        count = int(os.environ.get('R2_PROTECTED_HISTORY_KEEP', '1'))
        if not 0 <= count <= 16:
            raise UnsafeWrite('R2_PROTECTED_HISTORY_KEEP must be 0..16')
        for entries in history.values():
            completed = [(p, r) for p, r in entries if r['state'] == 'confirmed' and not r.get('pending_purge')]
            for path, row in sorted(completed, key=lambda x: x[0].stat().st_mtime_ns, reverse=True)[:count]:
                keep.add(path); rows.append(row)
        # 当前/未决 pair 的 manifest 引用两件，即使其中一件已经更新也不能拆掉恢复锚点。
        seen_pairs = set()
        for row in rows:
            if not all(k in row for k in ('key', 'sha256', 'write_id', 'state')):
                raise UnsafeWrite('invalid protected reference journal')
            if not re.fullmatch('[a-f0-9]{32}', row['write_id']) or not protected(row['key']):
                raise UnsafeWrite('invalid protected journal identity')
            keep.add(self.root / 'history' / (row['write_id'] + '.json'))
            for digest in (row['sha256'], row.get('old_sha256')):
                if digest:
                    if not re.fullmatch('[a-f0-9]{64}', digest):
                        raise UnsafeWrite('invalid payload reference')
                    keep.add(self.root / 'payloads' / digest)
            pair_id = row.get('pair_id')
            if pair_id and pair_id not in seen_pairs:
                if not re.fullmatch('[a-f0-9]{32}', pair_id):
                    raise UnsafeWrite('invalid pair reference')
                path = self.root / 'pairs' / (pair_id + '.json')
                manifest = json.loads(path.read_text())
                if manifest['pair_id'] != pair_id or set(manifest['objects']) != set(PAIR):
                    raise UnsafeWrite('invalid pair manifest')
                keep.add(path); seen_pairs.add(pair_id)
                rows.extend(manifest['objects'].values())
        files = [p for p in self.root.rglob('*') if p.is_file()]
        if unreadable:
            # 容错模式: 引用集不完整 ⇒ 本轮零删除 + 不覆写 gc 清单(旧清单保留供人工核验),
            # 只如实把全部现存文件返回给容量核算; 坏文件保留原地。
            print('R2_PROTECTED_GC: ' + json.dumps({
                'tolerated_unreadable': [str(p.relative_to(self.root)) for p in unreadable],
                'action': 'cleanup-skipped-no-deletion'}, ensure_ascii=False), file=sys.stderr)
            return files
        # 2026-11-25 审查返工 P1-1: kept 引用的 payload 存在性校验(方案 §4.2/§6「缺引用整批停」)。
        # 旧实现只对坏 JSON/非法身份/缺 pair manifest 抛错; payload 缺失会被下面的 files(只列
        # 现存文件)静默过滤, GC 照删其余 garbage, 引用集残缺却当完整处理。
        # 口径按 row 状态区分(依据 = 本文件写入协议):
        #   · confirmed 行 = 主对象已上传并回读确认(state 由 confirm() 在 payload 落盘之后才置
        #     confirmed) ⇒ 其 sha256/old_sha256 payload 必然在盘; 缺失 = 缓存损坏/被外部删除
        #     ⇒ 引用集不可信 ⇒ 任何 unlink 之前整批零删除(raise)。
        #   · nonconfirmed 行(preparing/prepared/failed/unknown/plain) = 块2 保留的恢复锚点,
        #     协议允许「先写引用后存 bytes」窗口与崩溃残留, payload 缺失是合法瞬态; 若也对它们
        #     硬失败, 一条崩溃残留会让此后每次写入(store_many→gc)都炸 = 生产写入整体停摆。
        #     故只打可观测告警并照常回收无引用文件(缺的文件本不在盘上, 回收不损任何现存引用)。
        must_exist = set()
        soft_missing = set()
        for row in rows:
            for digest in (row.get('sha256'), row.get('old_sha256')):
                if digest and re.fullmatch('[a-f0-9]{64}', digest):
                    path = self.root / 'payloads' / digest
                    (must_exist if row.get('state') == 'confirmed' else soft_missing).add(path)
        missing = sorted(str(p.relative_to(self.root)) for p in must_exist if not p.is_file())
        if missing:
            raise UnsafeWrite('protected payload reference missing: ' + ', '.join(missing[:5])
                              + '; unresolved anchors retained')
        soft_missing = sorted(str(p.relative_to(self.root))
                              for p in soft_missing - must_exist if not p.is_file())
        if soft_missing:
            print('R2_PROTECTED_GC: ' + json.dumps({
                'missing_nonconfirmed_payload': soft_missing[:5],
                'missing_nonconfirmed_payload_count': len(soft_missing),
                'action': 'unresolved-anchor-payload-absent-reclaim-unreferenced-only'},
                ensure_ascii=False), file=sys.stderr)
        garbage = [p for p in files if p not in keep]
        # 2026-11-25 块3(方案 §3.3): 回收预算与新增写入配额拆开。
        # 旧行为用 check_capacity(全部旧文件) 在 unlink 前预检, C 根 9286 文件 > 8192 且
        # 10.68GB > 2GiB cap 时必抛 UnsafeWrite ⇒ GC 永远清不动(11-25 复核 §6)。
        # 回收路径的准入改由三条自证: ①引用已证明(上文 journal/payload/pair 全量校验, 坏
        # JSON/缺引用/非法身份提前 raise, 零删除); ②同锁域(生产唯一调用方 store_many 在
        # storage_lock 内); ③清单安全落盘(durable 先于任何 unlink, 落盘失败抛错、零删除)。
        # 新增写入配额仍由 store_many 在回收后按「保留文件 + 新 writes」跑原 check_capacity
        # 的 cap/8192/reserve 拦截 —— 仅保留集合本身超预算时照旧拒绝新写, 不调大 cap/降 reserve。
        # 注: 配额 env 的合法性校验(cap 必须为正、reserve 非负)随 check_capacity 一起只在
        # 新增写入路径执行; 回收路径不依赖配额配置(引用已证明即可回收), 非法 env 只会拦新写。
        cap = int(os.environ.get('R2_PROTECTED_MAX_BYTES', str(2 * 1024**3)))
        planned_used = sum(p.stat().st_size + 4096 for p in files)
        if cap > 0 and (planned_used > cap or len(files) + 1 > PROTECTED_FILE_BUDGET):
            print('R2_PROTECTED_GC: ' + json.dumps({
                'action': 'reclaim-over-write-budget', 'planned_used': planned_used,
                'planned_files': len(files), 'cap': cap, 'file_budget': PROTECTED_FILE_BUDGET,
                'retired_count': len(garbage)}, ensure_ascii=False), file=sys.stderr)
        # 删除前复核计划: 文件集或待删文件身份在「计划 → 清单落盘」之间变化(计划后新引用文件 /
        # 文件被替换/消失)⇒ 整批零删除。同锁域下正常恒等, 此步是最后一道身份闸门。
        manifest_path = self.root / 'gc-manifest.json'
        planned_paths = {p for p in files if p != manifest_path}
        identities = {p: self._file_identity(p) for p in garbage}
        # 先持久记录引用集合，再删除无引用的本地缓存；不存在先删后补清单窗口。
        manifest = json.dumps({
            'version': 1, 'keep': sorted(str(p.relative_to(self.root)) for p in keep),
            'retired_count': len(garbage)}).encode()
        durable(manifest_path, manifest)
        self._revalidate_gc_plan(planned_paths, identities, manifest_path)
        for path in garbage:
            self.a['_work_budget_check']('protected-gc')
            path.unlink()
        return [p for p in keep if p.is_file()]

    @staticmethod
    def _file_identity(path):
        st = path.stat()
        return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)

    def _revalidate_gc_plan(self, planned_paths, identities, manifest_path):
        """清单落盘后、unlink 前复核: 文件集或待删文件身份变化 ⇒ 整批零删除(UnsafeWrite)。"""
        current = {p for p in self.root.rglob('*') if p.is_file() and p != manifest_path}
        if current != set(planned_paths):
            raise UnsafeWrite('protected GC plan stale: file set changed before unlink; zero deletion')
        for path, identity in identities.items():
            try:
                now = self._file_identity(path)
            except FileNotFoundError:
                raise UnsafeWrite('protected GC plan stale: planned file vanished; zero deletion') from None
            if now != identity:
                raise UnsafeWrite('protected GC plan stale: planned file identity changed; zero deletion')

    def store_many(self, writes):
        with self.storage_lock():
            files = self.gc()
            self.check_capacity(files, writes)
            for path, body in writes.items():
                durable(path, body)

    def check_capacity(self, files, writes):
        cap = int(os.environ.get('R2_PROTECTED_MAX_BYTES', str(2 * 1024**3)))
        if cap <= 0:
            raise UnsafeWrite('R2_PROTECTED_MAX_BYTES must be positive')
        used = sum(p.stat().st_size + 4096 for p in files)
        extra = sum(len(body) + 4096 for body in writes.values())
        # 包括GC manifest与替换时新临时文件的峰值；容量不足不删未决锚点。
        if used + extra > cap or len(files) + len(writes) > PROTECTED_FILE_BUDGET:
            raise UnsafeWrite(f'protected capacity budget exhausted: used={used} extra={extra} cap={cap}; '
                              'unresolved anchors retained')
        reserve = int(os.environ.get('R2_PROTECTED_MIN_FREE_BYTES', str(128 * 1024**2)))
        if reserve < 0:
            raise UnsafeWrite('R2_PROTECTED_MIN_FREE_BYTES must be nonnegative')
        free = shutil.disk_usage(self.root).free
        if free < extra + reserve:
            raise UnsafeWrite(f'protected disk free insufficient: free={free} extra={extra} reserve={reserve}; '
                              'unresolved anchors retained')

    def store(self, path, body):
        self.store_many({path: body})

    @contextmanager
    def phase(self, key, name):
        self.a['_work_budget_check'](name)
        started = time.monotonic()
        try:
            yield
        finally:
            print('R2_PHASE: ' + json.dumps({'key': key, 'phase': name,
                'seconds': round(time.monotonic() - started, 6)}), flush=True)

    @staticmethod
    def _log_retry(key, attempt, error_kind, elapsed_ms, exhausted):
        """每次重试决策一行可观测日志(key/attempt/error_kind/elapsed_ms), 走 stderr 不污染 stdout。"""
        _record_retry_event(key, error_kind)
        print('R2_WRITE_RETRY: ' + json.dumps({
            'key': key, 'attempt': attempt, 'error_kind': error_kind,
            'elapsed_ms': elapsed_ms, 'exhausted': exhausted}), file=sys.stderr)

    def path(self, key):
        return self.root / (sha((self.bucket + '/' + key).encode()) + '.json')

    def save(self, row):
        with self.phase(row['key'], 'state'):
            self.store(self.path(row['key']), json.dumps(row, sort_keys=True).encode())
            # 历史回执按 write-id 保留，后续写入不抹掉部分发布/恢复配对。
            self.store(self.root / 'history' / (row['write_id'] + '.json'), json.dumps(row, sort_keys=True).encode())

    def load(self, key):
        try:
            row = json.loads(self.path(key).read_text())
        except FileNotFoundError:
            return None
        if row.get('bucket') != self.bucket or row.get('key') != key:
            raise UnsafeWrite('journal identity mismatch')
        return row

    def get(self, key, bucket=None):
        with self.phase(key, 'old_read' if bucket is None else 'backup_readback'):
            st, body, headers = self.a['s3_request']('GET', key, bucket=bucket or self.bucket,
                with_headers=True, keep_alive=True, progress_label=key)
        if st == 404 and b'NoSuchKey' in body:
            return None
        if st != 200:
            raise UnsafeWrite(f'GET {key}: HTTP {st}')
        etag = self.a['_header_lookup'](headers, 'etag')
        length = self.a['_header_lookup'](headers, 'content-length')
        if not etag or etag.startswith('W/') or not re.fullmatch(r'"[^"\r\n]+"', etag):
            raise UnsafeWrite('missing/invalid strong ETag on GET')
        if length is None or int(length) != len(body):
            raise UnsafeWrite('GET length mismatch')
        # 2026-12-02: overfit 主/ext pair 上 R2 时按 gzip 存(commit 侧压缩)。读回统一在这里
        # 解压成明文 —— 上层 sha256 契约、备份、公开自验、verify-r2 protected 分支全部继续按
        # 明文口径工作。ETag/Content-Length 的强校验仍按 wire(压缩件)口径, 不变。
        if key in PAIR and self._is_gzip(self.a['_header_lookup'](headers, 'content-encoding')):
            try:
                body = gzip.decompress(body)
            except (OSError, EOFError) as exc:
                # 截断的 gzip 流抛 EOFError(非 OSError 子类), 与坏魔数(BadGzipFile/OSError)
                # 同样归入 UnsafeWrite 契约, 并带上 key 便于排障。
                raise UnsafeWrite(f'GET {key}: invalid gzip body') from exc
        return body, etag, headers

    @staticmethod
    def _is_gzip(content_encoding):
        return bool(content_encoding) and 'gzip' in [
            t.strip().lower() for t in content_encoding.split(',')]

    def _wire(self, key, payload):
        """把明文 payload 变成真实上线字节 + 请求头。

        仅 PAIR(overfit 主/ext)压缩后上传, 其余键逐字返回原 payload(零影响); 明文
        sha256/备份桶/公开自验口径不受影响。mtime=0 保证压缩字节与 ETag 可复现。
        """
        if key in PAIR:
            return gzip.compress(payload, mtime=0), {'content-encoding': 'gzip'}
        return payload, {}

    def immutable(self, key, body, deferrable=False):
        """备份桶不可变写入(内容寻址键)。传输层失败有界重放: 键含内容 sha, 重放同一 bytes 幂等;
        if-none-match:'*' 下 412 = 同内容已存在(读回 sha 校验通过即成功), 不是覆盖冲突。

        2026-11-30 overfit 发布解耦:
          - deferrable=True 仅用于 overfit 主/ext pair 的旧版备份/配对清单备份。失败抛
            BackupDeferred 而不是 UnsafeWrite, 由 prepare 降级记录并继续主对象发布。
            attempts 收到 2(正常 3), 避免备份重试吃掉主发布预算。
          - 读回校验优先用 HEAD 的 ETag=R2 单 PUT 内容 md5(<multipart 阈值): 命中即成功,
            不再整包 GET 5.7/18MB 对象(2026-11 连续失败的 125~181s 放大器)。HEAD 明确 404
            直接判读回为空; 其他形态回落整包 GET 真相校验(旧语义不变)。
        """
        attempts = (1 + TRANSPORT_RETRIES) if not deferrable else 2
        digest = sha(body)
        md5 = hashlib.md5(body).hexdigest()   # R2 单 PUT 的 ETag = 内容 md5(与 digest 的 sha256 不同)
        threshold = int(self.a.get('_MULTIPART_THRESHOLD') or 100 * 1024 * 1024)

        def _fail(message):
            if deferrable:
                raise BackupDeferred(message)
            raise UnsafeWrite(message)

        for attempt in range(1, attempts + 1):
            started = time.monotonic()
            with self.phase(key, 'backup_write' if attempt == 1 else 'backup_write_retry'):
                try:
                    st, _ = self.a['_put_bytes'](key, body, bucket=self.backup,
                        extra_headers={'if-none-match': '*', 'x-amz-meta-write-id': uuid.uuid4().hex})
                except (OSError, self.a['http'].client.HTTPException):
                    st = 0
            if st not in (0, 200, 412) and st < 500:
                # 永久性 4xx(412 除外): 不重试(412 = 同内容已存在, 走读回校验)。
                _fail(f'backup HTTP {st}')
            error_kind = None
            skip_get = False
            if len(body) < threshold:
                # HEAD 快路径: 单 PUT 对象 ETag=内容 md5(与主桶对账同口径)。
                try:
                    hs, hetag, hlen = self.a['s3_head'](key, bucket=self.backup,
                                                        keep_alive=True, with_len=True)
                except Exception:
                    hs, hetag, hlen = 0, None, None
                if hs == 200 and hetag:
                    etag = hetag.strip('"')
                    if etag == md5:
                        if hlen is None or int(hlen) == len(body):
                            return
                        _fail('backup HEAD length mismatch')
                    if re.fullmatch(r'[a-f0-9]{32}', etag):
                        # 内容寻址路径上读到别的字节 = 真异常(不是传输抖动), 不重试、不覆盖。
                        _fail('backup readback SHA256 mismatch')
                    # 其他 ETag 形态(multipart 组合等)无法直接判定 → 回落整包 GET。
                elif hs == 404:
                    skip_get = True   # 读回为空 = PUT 未落地; 不再为 404 整包 GET 大对象。
            actual = None
            if not skip_get:
                try:
                    actual = self.get(key, self.backup)
                except UnsafeWrite as exc:
                    # 读回 GET 失败: 404(含「404 + 空 body」这种响应形态)一律视为「读回为空」可重试
                    # —— 真实故障 `backup readback SHA256 mismatch` 的语义就是读回空; 其余 GET 失败属
                    # 传输层可重试; 永久 4xx(GET 的 403 等)不重试。
                    error_kind = 'readback_error'
                    m = re.search(r'HTTP (\d{3})', str(exc))
                    if m:
                        code = int(m.group(1))
                        if code == 404:
                            error_kind = 'readback_empty'
                        elif _permanent_http(code):
                            _fail(f'backup GET HTTP {code}')
                except (OSError, self.a['http'].client.HTTPException) as exc:
                    # 2026-11-30 审查 F1: s3_request 耗尽传输层重试后抛 OSError/HTTPException
                    # (R2 "connection" 抖动族)。deferrable(pair 旧版备份)必须把它计入可重试的
                    # 读回错误, 耗尽后抛 BackupDeferred 降级; 否则异常穿透 prepare_pair 仍会阻断
                    # 主发布。非 deferrable 保持原样上抛(备份失败阻断契约不变)。
                    if not deferrable:
                        raise
                    error_kind = 'readback_error'
                    print(f'  ⚠ backup readback transport {type(exc).__name__}: {exc}', file=sys.stderr)
                if actual is not None:
                    if sha(actual[0]) == digest:
                        return
                    # 内容寻址路径上读到别的字节 = 真异常(不是传输抖动), 不重试、不覆盖。
                    _fail('backup readback SHA256 mismatch')
            error_kind = error_kind or 'readback_empty'
            elapsed_ms = int((time.monotonic() - started) * 1000)
            exhausted = attempt >= attempts
            self._log_retry(key, attempt, error_kind, elapsed_ms, exhausted)
            if exhausted:
                _fail('backup readback SHA256 mismatch')
            self.a['_work_budget_check']('backup-write-retry')
            self.a['_work_sleep'](retry_wait(attempt))

    def confirm(self, row):
        # 有界确认，不把负读/其他写者的相同 bytes 当成本次成功。
        for _ in range(2):
            try:
                obj = self.get(row['key'])
            except Exception:
                continue
            if (obj and sha(obj[0]) == row['sha256'] and
                self.a['_header_lookup'](obj[2], 'x-amz-meta-write-id') == row['write_id']):
                row.update(state='confirmed', confirmed=True)
                # 未决锚点清零(2026-11-14 B批 D1): confirmed 即已解决; 单点清, 正常/恢复路径同口径。
                row['first_unresolved_at'] = None
                self.save(row)
                return True
        return False

    def purge(self, row):
        if row.get('pending_purge'):
            with self.phase(row['key'], 'purge'):
                # nav_bucket 使用 /r2/ 代理，data 也可能经两条路由访问。
                # 任一失败都保留整键任务；重复清已成功的路径是幂等的。
                for prefix in ('/', '/r2/'):
                    if not self.a['purge_cache']([row['key']], cache_prefix=prefix):
                        raise UnsafeWrite('confirmed object; purge pending')
            row['pending_purge'] = False
            self.save(row)

    def recover(self, row, retry_put=False):
        if row['state'] == 'unknown':
            complete = row.get('complete')
            if complete:
                # 同一 upload-id/part-list/条件重试；绝不启动新的无条件上传。
                try:
                    self.a['s3_request']('POST', row['key'], payload=complete['body'].encode(),
                        query=complete['query'], content_type='application/xml',
                        extra_headers=row['headers'])
                except Exception:
                    pass
            elif retry_put:
                payload = (self.root / 'payloads' / row['sha256']).read_bytes()
                if sha(payload) != row['sha256']:
                    raise UnsafeWrite('recovery payload SHA256 mismatch')
                # 显式恢复命令只重放原 write-id/bytes/条件，不创建新的覆盖许可。
                # 2026-12-02: 重放同样走 wire(PAIR=gzip), 否则恢复会把明文盖回 gzip 对象。
                wire, wire_headers = self._wire(row['key'], payload)
                headers = dict(row.get('headers') or {})
                headers.update(wire_headers)
                try:
                    self.a['_put_bytes'](row['key'], wire, extra_headers=headers)
                except Exception:
                    pass
            if not self.confirm(row):
                raise UnsafeWrite('unknown write remains unresolved; journal retained')
        if row['state'] == 'confirmed':
            self.purge(row)
            self.save(row)  # 修复主日志落盘、history 写入失败的崩溃窗口。

    def _old_local_hit(self, key):
        """旧版字节快速路径(2026-11-30): 用上一版 journal 的 sha256 + HEAD ETag 命中本地旧字节,
        免整包 GET 5.7/18MB 主对象(健康检查 11-19/23/24/25 `门=old_read` 慢失败)。

        命中条件三件全真才返回 (body, etag, headers), 否则返回 None 回落原 GET:
          ①该键上一版 journal 的 sha256 是 64 位 hex; ②主桶 HEAD 的 ETag(单 PUT=内容 md5)
          与之逐字相同; ③本地 payloads/<sha256> 存在且重算 sha 一致。
        任一步不可信 → None, 原路径(整包 GET + 强 ETag 校验)逐字不变。
        """
        prev = self.load(key)
        if not prev:
            return None
        digest = prev.get('sha256')
        if not digest or not re.fullmatch('[a-f0-9]{64}', digest):
            return None
        try:
            st, etag, length = self.a['s3_head'](key, keep_alive=True, with_len=True)
        except Exception:
            return None
        if st != 200 or not etag:
            return None
        etag = etag.strip('"')
        if not re.fullmatch(r'[a-f0-9]{32}', etag):
            return None
        path = self.root / 'payloads' / digest
        if not path.is_file():
            return None
        try:
            body = path.read_bytes()
        except OSError:
            return None
        if sha(body) != digest or hashlib.md5(body).hexdigest() != etag:
            return None
        if length is not None and int(length) != len(body):
            return None
        print('R2_OLD_READ: ' + json.dumps({'key': key, 'source': 'local-journal',
                                            'sha256': digest, 'size': len(body)}), flush=True)
        return body, '"' + etag + '"', {'ETag': '"' + etag + '"', 'Content-Length': str(len(body))}

    def _store_old_backup(self, row, old_bytes):
        """旧版备份。overfit pair 失败降级 deferred(主发布继续); 其他关键键保持原样阻断。"""
        deferrable = row['key'] in PAIR
        try:
            self.immutable(row['backup_key'], old_bytes, deferrable=deferrable)
        except BackupDeferred as exc:
            row.update(backup_state='deferred', backup_last_error=str(exc)[:500],
                       backup_deferred_at=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()))
            print('R2_BACKUP_DEFERRED: ' + json.dumps({
                'key': row['key'], 'reason': str(exc)[:200],
                'action': 'main-publish-continues; retry after publish'}, ensure_ascii=False),
                file=sys.stderr)
            self.save(row)

    def prepare(self, key, payload):
        with self.phase(key, 'prepare_hash'):
            digest = sha(payload)
        # 2026-12-02: 仅 PAIR 上 R2 走 gzip。content_encoding 参与幂等判断 —— 明文↔gzip
        # 切换时即使明文 sha256 相同也必须重发, 否则回滚会被判「已发布」而跳过 PUT。
        # 旧 journal 没有该字段 ⇒ None, 与 gzip 不等 ⇒ 触发一次重写(明文升级为 gzip)。
        encoding = 'gzip' if key in PAIR else None
        wire_md5 = wire_size = None
        if encoding == 'gzip':
            wire = gzip.compress(payload, mtime=0)
            wire_md5 = hashlib.md5(wire).hexdigest()
            wire_size = len(wire)
        same_encoding = None
        prev = self.load(key)
        if prev:
            same_encoding = prev.get('content_encoding') == encoding
            self.recover(prev)
            if (prev['sha256'] == digest and prev['state'] == 'failed' and prev.get('pair_id')
                    and same_encoding):
                current = self.get(key)
                if (current and sha(current[0]) == prev['old_sha256'] and
                        current[1] == prev['headers'].get('if-match')) or (
                        current is None and prev['headers'].get('if-none-match') == '*'):
                    prev.update(state='prepared', status=None)
                    self.save(prev)
                else:
                    raise UnsafeWrite('partial pair conflicts with another writer; recovery pair retained')
            if prev['sha256'] == digest and prev['state'] == 'prepared' and same_encoding:
                if prev.get('backup_key'):
                    old_bytes = (self.root / 'payloads' / prev['old_sha256']).read_bytes()
                    if sha(old_bytes) != prev['old_sha256']:
                        raise UnsafeWrite('saved old bytes SHA256 mismatch')
                    self._store_old_backup(prev, old_bytes)
                return prev
            if prev['sha256'] == digest and prev['state'] == 'confirmed' and same_encoding:
                obj = self.get(key)
                if obj and sha(obj[0]) == digest:
                    return prev
        old = self._old_local_hit(key)
        if old is None:
            old = self.get(key)
        # 可见性字段(2026-11-14 B批 D1, NAV 发布自动恢复): 全部可选, 读侧 .get 兼容旧 row,
        # 不动 version=1、不进产物字节。来源=调用方 env 注入(fund_nav_upload_async.sh 侧),
        # env 未设 ⇒ None/0, 既有通道行为逐字不变。
        business_date = os.environ.get('R2_BUSINESS_DATE') or None
        run_id = os.environ.get('R2_EXPORT_RUN_ID') or os.environ.get('INVOCATION_ID') or uuid.uuid4().hex
        row = {'version': 1, 'bucket': self.bucket, 'key': key, 'sha256': digest,
               'size': len(payload), 'write_id': uuid.uuid4().hex, 'state': 'preparing',
               'confirmed': False, 'pending_purge': False,
               'run_id': run_id,
               'old_sha256': sha(old[0]) if old else None, 'backup_key': None,
               # 业务交易日(YYYY-MM-DD); 来源轮次(如 fund_nav_upload_async);
               # 代次=run_id@business_date 组合(nav_bucket 产物无 generated_at, 零产物改动);
               # 首次进入非 confirmed 的时刻(UTC, prepare 生成即初始化, confirm 清);
               # 自动恢复已尝试次数(仅 upload_r2 自动恢复路径递增, 人工 recover-protected 不限)。
               'business_date': business_date,
               'source_channel': os.environ.get('R2_SOURCE_CHANNEL') or None,
               'generation': f"{run_id}@{business_date}" if business_date else run_id,
               'first_unresolved_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
               'retry_count': 0}
        if old:
            row['backup_key'] = f'protected-versions/v1/{self.bucket}/{key}/{sha(old[0])}'
            row['old_generation'] = self.generation(old[0]) if key in PAIR else None
            row['old_publication_run_id'] = self.publication_token(old[0]) if key in PAIR else None
        if encoding:
            # 只 PAIR 写这三个字段; 非 PAIR journal 逐位保持不变。sha256/size 仍是明文口径,
            # 公开自验与备份契约不动; wire_* 仅记录真实上线字节, 供 commit 冻结校验与排障。
            row['content_encoding'] = encoding
            row['wire_md5'] = wire_md5
            row['wire_size'] = wire_size
        row['headers'] = {'if-match': old[1]} if old else {'if-none-match': '*'}
        row['headers']['x-amz-meta-write-id'] = row['write_id']
        # preparing 未发主对象请求；先持久引用，再存固定 bytes，GC 才能安全并发。
        # 「先写引用(本行 state=preparing)、后存 bytes」是协议内合法窗口: GC 在此期间看到该
        # payload 缺失, 由 gc() 里「只对 confirmed 行做存在性硬校验、nonconfirmed 行告警放行」
        # 的口径覆盖(见 gc 注释), 不需要额外的瞬态豁免集。
        self.save(row)
        self.store(self.root / 'payloads' / digest, payload)
        if old:
            self.store(self.root / 'payloads' / sha(old[0]), old[0])
            self._store_old_backup(row, old[0])
        row['state'] = 'prepared'
        self.save(row)  # 逐键许可，旧 bytes 与 ETag 来自同一 GET。
        return row

    @staticmethod
    def generation(body):
        try:
            return json.loads(body).get('generated_at')
        except (ValueError, AttributeError):
            return None

    @staticmethod
    def publication_token(body):
        try:
            token = json.loads(body).get('publication_run_id')
            return token if isinstance(token, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', token) else None
        except (ValueError, AttributeError):
            return None

    def prepare_pair(self, payloads):
        tokens = [self.publication_token(payloads[k]) for k in PAIR]
        if not tokens[0] or tokens[0] != tokens[1]:
            raise UnsafeWrite('overfit main/ext publication_run_id missing or mismatched')
        generation = [self.generation(payloads[k]) for k in PAIR]
        if not generation[0] or generation[0] != generation[1]:
            raise UnsafeWrite('overfit main/ext generation mismatch')
        rows = {k: self.prepare(k, payloads[k]) for k in PAIR}
        pair_ids = {r.get('pair_id') for r in rows.values()}
        if len(pair_ids) == 1 and None not in pair_ids:
            pair_id = next(iter(pair_ids))
            body = (self.root / 'pairs' / (pair_id + '.json')).read_bytes()
            self._store_pair_manifest_backup(rows, pair_id, body)
            return rows  # 崩溃/部分发布后仍沿原配对恢复。
        olds = [r.get('old_generation') for r in rows.values()]
        old_tokens = [r.get('old_publication_run_id') for r in rows.values()]
        had_old = any(r['old_sha256'] for r in rows.values())
        assurance = 'absent'
        if had_old:
            if old_tokens[0] and old_tokens[0] == old_tokens[1]:
                assurance = 'publication_token_matched'
            elif not any(old_tokens) and olds[0] and olds[0] == olds[1]:
                assurance = 'legacy_timestamp_matched_only'
            else:
                assurance = 'old_bytes_preserved_generation_unverified'
        pair_id = uuid.uuid4().hex
        manifest = {'version': 1, 'pair_id': pair_id, 'generation': generation[0],
                    'publication_run_id': tokens[0], 'old_pair_assurance': assurance,
                    'generation_verified': True,
                    'old_generation_verified': assurance == 'publication_token_matched',
                    'old_pair': {'assurance': assurance,
                                 'generation_verified': assurance == 'publication_token_matched'},
                    'atomic': False, 'objects': rows}
        body = json.dumps(manifest, sort_keys=True).encode()
        writes = {self.root / 'pairs' / (pair_id + '.json'): body}
        for row in rows.values():
            row['pair_id'] = pair_id
            row['publication_run_id'] = tokens[0]
            row['old_pair_assurance'] = assurance
            row['old_generation_verified'] = assurance == 'publication_token_matched'
            encoded = json.dumps(row, sort_keys=True).encode()
            writes[self.path(row['key'])] = encoded
            writes[self.root / 'history' / (row['write_id'] + '.json')] = encoded
        # 一把本地GC锁内先写配对文件、再接两份引用；崩溃只会留下可恢复引用。
        self.store_many(writes)
        self._store_pair_manifest_backup(rows, pair_id, body)
        return rows

    def _store_pair_manifest_backup(self, rows, pair_id, body):
        """配对清单备份: overfit pair 失败同样降级 deferred(主发布继续), 独立补传阶段重试。"""
        try:
            self.immutable(f'protected-pairs/v1/{self.bucket}/{pair_id}.json', body, deferrable=True)
        except BackupDeferred as exc:
            reason = str(exc)[:500]
            for row in rows.values():
                row.update(pair_manifest_backup_state='deferred', pair_manifest_backup_reason=reason)
                self.save(row)
            print('R2_BACKUP_DEFERRED: ' + json.dumps({
                'pair_id': pair_id, 'object': 'protected-pairs', 'reason': str(exc)[:200],
                'action': 'main-publish-continues; retry after publish'}, ensure_ascii=False),
                file=sys.stderr)
        else:
            for row in rows.values():
                if row.get('pair_manifest_backup_state') == 'deferred':
                    row['pair_manifest_backup_state'] = 'ok'
                    row.pop('pair_manifest_backup_reason', None)
                    self.save(row)

    def commit(self, row, payload):
        if sha(payload) != row['sha256']:
            raise UnsafeWrite('permit does not match frozen bytes')
        if row['state'] == 'confirmed':
            self.purge(row)
            return
        if row['state'] != 'prepared':
            raise UnsafeWrite('permit already consumed')
        row.update(state='unknown', pending_purge=True)
        self.save(row)  # 先存 unknown+purge，进程在 HTTP 后崩溃仍可恢复。

        # 2026-12-02: overfit 主/ext pair 主对象上 R2 按 gzip 存(仅 PAIR, 见 _wire)。
        # journal sha256/size 仍是明文口径, 公开自验/备份契约不变; wire_* 只描述真实上线字节。
        # 非 PAIR 逐字返回原 payload 与空头更新, 行为与改动前完全一致。
        wire, wire_headers = self._wire(row['key'], payload)
        if row.get('wire_md5') and hashlib.md5(wire).hexdigest() != row['wire_md5']:
            raise UnsafeWrite('wire bytes do not match frozen permit')
        headers = dict(row.get('headers') or {})
        headers.update(wire_headers)

        def before_complete(query, body):
            row['complete'] = {'query': query, 'body': body.decode()}
            self.save(row)

        attempts = 1 + TRANSPORT_RETRIES
        transport_failures = 0
        st = None
        for attempt in range(1, attempts + 1):
            started = time.monotonic()
            with self.phase(row['key'], 'upload' if attempt == 1 else 'upload_retry'):
                try:
                    st, _ = self.a['_put_bytes'](row['key'], wire, extra_headers=headers,
                                                before_complete=before_complete)
                except (OSError, self.a['http'].client.HTTPException):
                    st = 0
            if len(wire) >= self.a['_MULTIPART_THRESHOLD'] and not row.get('complete') and st != 200:
                # multipart 中途未 complete = 无对象落地; 沿用既有语义直接判失败, 不新开 upload-id 重放。
                row.update(state='failed', pending_purge=False, status=st)
                self.save(row)
                raise UnsafeWrite('multipart stopped before completion; no committed object')
            if st in (412, 409, 403, 400):
                # 412 = 条件不成立(对象已被更新的写入覆盖) ⇒ 绝不重试、绝不覆盖。
                # 例外仅一种: 前序尝试是传输层失败, 本次 412 由「自己那次写入已落地」造成 ——
                # 先按 write_id+sha 确认, 确认到自己的字节才算成功, 否则如实失败。
                if st == 412 and transport_failures and self.confirm(row):
                    self.purge(row)
                    return
                row.update(state='failed', pending_purge=False, status=st)
                self.save(row)
                raise UnsafeWrite(f'conditional write rejected HTTP {st}')
            if _permanent_http(st):
                # 408/429 之外的全部 4xx 都是永久错误(404/405/422 等): 一律不重试、不重放,
                # 与文件头边界「永久性 4xx(412 除外)不重试」一致。400/403/409/412 已由上面分支处理。
                row.update(state='failed', pending_purge=False, status=st)
                self.save(row)
                raise UnsafeWrite(f'write rejected HTTP {st}')
            if self.confirm(row):
                self.purge(row)
                return
            # 未取得确认(HTTP 0 连接断 / 5xx / 200 但 write-id+sha 读不到): 传输层可重放。
            error_kind = ('connection' if st == 0 else
                          ('server_' + str(st) if st >= 500 else 'unconfirmed_http_' + str(st)))
            elapsed_ms = int((time.monotonic() - started) * 1000)
            exhausted = attempt >= attempts
            self._log_retry(row['key'], attempt, error_kind, elapsed_ms, exhausted)
            if exhausted:
                raise UnsafeWrite(f'write unconfirmed HTTP {st}; no fallback')
            transport_failures += 1
            self.a['_work_budget_check']('conditional-write-retry')
            self.a['_work_sleep'](retry_wait(attempt))

    def pending_backup_rows(self):
        """扫描当前 journal, 返回仍待补传备份的行(deferred)。只读, 不改任何状态。"""
        rows = []
        for path in sorted(self.root.glob('*.json')):
            if path.name == 'gc-manifest.json':
                continue
            try:
                row = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            if not isinstance(row, dict) or row.get('bucket') != self.bucket:
                continue
            if (row.get('backup_state') == 'deferred'
                    or row.get('pair_manifest_backup_state') == 'deferred'):
                rows.append(row)
        return rows

    def retry_deferred_backups(self, deadline=None):
        """主发布成功后的独立补传: 重试 deferred 的旧版备份与配对清单备份。

        失败只记录(backup_last_error/retry_count)并返回 summary; 不抛给主发布。
        deadline(monotonic)到期即停, 剩余计入 skipped。旧字节来自本地 payloads/<old_sha256>
        (gc 对 confirmed 行的 old_sha256 有硬保留), 内容寻址键重放幂等。
        """
        summary = {'attempted': 0, 'succeeded': 0, 'failed': 0, 'skipped': 0, 'errors': []}
        rows = self.pending_backup_rows()
        if not rows:
            return summary

        def _expired():
            return deadline is not None and time.monotonic() >= deadline

        for row in rows:
            if row.get('backup_state') != 'deferred':
                continue
            if _expired():
                summary['skipped'] += 1
                continue
            key, digest, backup_key = row.get('key'), row.get('old_sha256'), row.get('backup_key')
            if not key or not digest or not backup_key:
                summary['skipped'] += 1
                continue
            try:
                body = (self.root / 'payloads' / digest).read_bytes()
            except OSError:
                body = None
            if body is None or sha(body) != digest:
                summary['failed'] += 1
                summary['errors'].append(f'{key}: 本地旧版副本缺失或损坏')
                row['backup_last_error'] = 'local old payload missing or corrupt'
                self.save(row)
                continue
            summary['attempted'] += 1
            try:
                self.immutable(backup_key, body, deferrable=True)
            except SystemExit:
                summary['failed'] += 1
                summary['errors'].append(f'{key}: 补传预算耗尽')
                row['backup_retry_count'] = int(row.get('backup_retry_count') or 0) + 1
                row['backup_last_error'] = 'catchup budget exhausted'
                self.save(row)
                summary['skipped'] += 1
                break
            except BackupDeferred as exc:
                summary['failed'] += 1
                summary['errors'].append(f'{key}: {exc}')
                row['backup_retry_count'] = int(row.get('backup_retry_count') or 0) + 1
                row['backup_last_error'] = str(exc)[:500]
                self.save(row)
            else:
                summary['succeeded'] += 1
                row['backup_state'] = 'ok'
                row['backup_last_error'] = None
                self.save(row)

        pair_ids = sorted({r['pair_id'] for r in rows
                           if r.get('pair_manifest_backup_state') == 'deferred' and r.get('pair_id')})
        for pair_id in pair_ids:
            if _expired():
                summary['skipped'] += 1
                continue
            path = self.root / 'pairs' / (pair_id + '.json')
            try:
                body = path.read_bytes()
            except OSError:
                summary['failed'] += 1
                summary['errors'].append(f'pair {pair_id}: 本地配对清单缺失, 无法补传备份')
                continue
            summary['attempted'] += 1
            try:
                self.immutable(f'protected-pairs/v1/{self.bucket}/{pair_id}.json', body, deferrable=True)
            except (SystemExit, BackupDeferred) as exc:
                summary['failed'] += 1
                summary['errors'].append(f'pair {pair_id}: {exc}')
                for row in rows:
                    if row.get('pair_id') != pair_id:
                        continue
                    row['pair_manifest_backup_retry_count'] = int(row.get('pair_manifest_backup_retry_count') or 0) + 1
                    row['pair_manifest_backup_reason'] = str(exc)[:500]
                    self.save(row)
                if isinstance(exc, SystemExit):
                    break
            else:
                summary['succeeded'] += 1
                for row in rows:
                    if row.get('pair_id') == pair_id and row.get('pair_manifest_backup_state') == 'deferred':
                        row['pair_manifest_backup_state'] = 'ok'
                        row.pop('pair_manifest_backup_reason', None)
                        self.save(row)
        return summary
