// 2026-12-02 方案 B 回归测试：R2 预压缩(gzip)对象在 Worker 内解压、缓存明文、删 content-encoding/etag；
// br/zstd 等 Worker 解不开的编码 ⇒ no-store + 不写缓存 + 原样透传 content-encoding（方案 C 止血）。
// 直接加载真实入口 worker/headers.js（不是测 mock 自身），R2/Cache API 用合成绑定，无网络。
import test from 'node:test';
import assert from 'node:assert/strict';
import { gzipSync } from 'node:zlib';
import worker from '../../../worker/headers.js';

const ORIGIN = 'https://fixture.invalid';
const PLAIN = JSON.stringify({ round: 'gzip-b', 数据: [1, 2, 3] });
const GZ = gzipSync(Buffer.from(PLAIN, 'utf8'));
// 非编码对象的既有 Content-Type/Cache-Control，用来验证「无 enc 行为不变」。
const R2_META_CC = 'public, max-age=14400';

/**
 * 合成 fixture：
 * - caches.default.match 返回 undefined（冷路径）或指定旧条目（HIT 路径）
 * - R2 对象返回真实 ReadableStream（R2 的 object.body 就是流，DecompressionStream 需要流）
 * - writeHttpMetadata 复刻 R2 真实行为：有 contentEncoding 时写入 Content-Encoding 头
 * - ctx.waitUntil 收集缓存写入，用例结束后 await，断言 put 的条目内容
 */
async function fixture(run, {
  contentEncoding = null, // R2 对象携带的 contentEncoding（模拟预压缩对象）
  body = PLAIN, // R2 对象字节（gzip 用例传 GZ）
  cacheHit = null, // null=冷路径；对象={body, headers}=模拟命中的旧缓存条目
} = {}) {
  const original = Object.getOwnPropertyDescriptor(globalThis, 'caches');
  const calls = { match: [], put: [], get: [], assets: [], pending: [] };
  Object.defineProperty(globalThis, 'caches', { configurable: true, value: { default: {
    async match(request) {
      calls.match.push(request.url);
      if (!cacheHit) return undefined;
      return new Response(cacheHit.body, { headers: cacheHit.headers });
    },
    async put(request, response) {
      // 读 clone 出来的响应体，断言「写进缓存的是什么」：明文？带 CE？
      calls.put.push({
        url: request.url,
        body: await response.text(),
        ce: response.headers.get('content-encoding'),
        etag: response.headers.get('etag'),
        cc: response.headers.get('cache-control'),
      });
    },
  } } });
  const env = {
    R2_BUCKET: { async get(key) {
      calls.get.push(key);
      return {
        body: new Blob([body]).stream(),
        httpEtag: '"r2-etag"',
        httpMetadata: contentEncoding ? { contentEncoding } : undefined,
        writeHttpMetadata(headers) {
          headers.set('Content-Type', 'application/json');
          if (contentEncoding) headers.set('Content-Encoding', contentEncoding);
          headers.set('Cache-Control', R2_META_CC);
        },
      };
    } },
    ASSETS: { async fetch() {
      calls.assets.push('assets');
      return new Response('assets-fallback', { status: 200 });
    } },
  };
  const ctx = { waitUntil(promise) { calls.pending.push(promise); } };
  const fetchPath = path => worker.fetch(new Request(ORIGIN + path), env, ctx);
  try {
    await run({ calls, fetchPath });
    await Promise.all(calls.pending); // 等后台缓存写入落地再断言
  } finally {
    if (original) Object.defineProperty(globalThis, 'caches', original);
    else delete globalThis.caches;
  }
}

// 两条主路径都覆盖：/r2/* 代理 与 /data/* rewrite（实现里各有一份同构的编码处理分支）
const PATHS = ['/r2/data/a-stock-all.json', '/data/a-stock-all.json'];

// ---- 审查 P1-1 a：gzip（小写）冷路径解压成明文、无 CE、无 etag、缓存条目为明文 ----
for (const path of PATHS) {
  test(`gzip 对象解压: ${path} 返回明文, 删 content-encoding/etag, 缓存写明文`, () => fixture(async ({ calls, fetchPath }) => {
    const response = await fetchPath(path);
    assert.equal(response.status, 200, `${path} 应返回 200`);
    assert.equal(await response.text(), PLAIN, `${path} 解压后字节必须等于原始 JSON 明文`);
    assert.equal(response.headers.get('content-encoding'), null, `${path} 明文响应不得带 content-encoding（否则 CF/浏览器二次解码）`);
    assert.equal(response.headers.get('etag'), null, `${path} 体已变, 压缩字节算出的强 ETag 必须删除`);
    assert.equal(response.headers.get('cache-control'), 'public, max-age=3600', `${path} 缓存头口径不变`);
    assert.equal(response.headers.get('access-control-allow-origin'), '*', `${path} 跨域头口径不变`);
    await Promise.all(calls.pending);
    assert.equal(calls.put.length, 1, `${path} gzip 冷路径应写一次边缘缓存`);
    assert.equal(calls.put[0].body, PLAIN, `${path} 缓存条目必须是明文（方案 B 核心：缓存不存压缩字节）`);
    assert.equal(calls.put[0].ce, null, `${path} 缓存条目头不得带 content-encoding`);
    assert.equal(calls.put[0].etag, null, `${path} 缓存条目头不得带失效 etag`);
  }, { contentEncoding: 'gzip', body: GZ }));
}

// ---- 审查 P1-1 b：大写 GZIP 同样走解压分支（大小写不敏感） ----
for (const path of PATHS) {
  test(`大写 GZIP 同样解压: ${path}（大小写不敏感）`, () => fixture(async ({ calls, fetchPath }) => {
    const response = await fetchPath(path);
    assert.equal(await response.text(), PLAIN, `${path} 大写编码也必须解压出明文`);
    assert.equal(response.headers.get('content-encoding'), null, `${path} 大写编码也必须删 CE`);
    assert.equal(response.headers.get('etag'), null, `${path} 大写编码也必须删 etag`);
    await Promise.all(calls.pending);
    assert.equal(calls.put.length, 1, `${path} 大写编码同样缓存明文`);
    assert.equal(calls.put[0].body, PLAIN, `${path} 缓存明文`);
  }, { contentEncoding: 'GZIP', body: GZ }));
}

// ---- 审查 P1-1 c：br（Worker 解不开）⇒ 保留 CE、no-store、且不写缓存 ----
for (const path of PATHS) {
  test(`br 对象止血: ${path} 保留 CE + no-store + 不写缓存`, () => fixture(async ({ calls, fetchPath }) => {
    const response = await fetchPath(path);
    assert.deepEqual(Buffer.from(await response.arrayBuffer()), GZ, `${path} br 字节必须原样透传`);
    assert.equal(response.headers.get('content-encoding'), 'br', `${path} 保留原 content-encoding`);
    assert.equal(response.headers.get('cache-control'), 'no-store, max-age=0', `${path} 不可缓存的编码必须 no-store`);
    assert.equal(response.headers.get('etag'), '"r2-etag"', `${path} 体未变, etag 保留`);
    await Promise.all(calls.pending);
    assert.equal(calls.put.length, 0, `${path} br 对象绝不能写缓存（否则 CF 缓存往返丢 CE 会双编码）`);
  }, { contentEncoding: 'br', body: GZ }));

  test(`zstd 对象同样按不可解编码止血: ${path} 保留 CE + no-store + 不写缓存`, () => fixture(async ({ calls, fetchPath }) => {
    const response = await fetchPath(path);
    assert.equal(response.headers.get('content-encoding'), 'zstd', `${path} 保留原 content-encoding`);
    assert.equal(response.headers.get('cache-control'), 'no-store, max-age=0', `${path} 必须 no-store`);
    await Promise.all(calls.pending);
    assert.equal(calls.put.length, 0, `${path} zstd 对象绝不能写缓存`);
  }, { contentEncoding: 'zstd', body: GZ }));
}

// ---- 低成本对照：无编码对象行为不变（头集合不变、照常缓存） ----
for (const path of PATHS) {
  test(`无编码对象行为不变: ${path}（etag/CC/body 照旧, 照常缓存）`, () => fixture(async ({ calls, fetchPath }) => {
    const response = await fetchPath(path);
    assert.equal(await response.text(), PLAIN, `${path} 无编码对象字节不变`);
    assert.equal(response.headers.get('content-encoding'), null, `${path} 无编码对象不带 CE`);
    assert.equal(response.headers.get('etag'), '"r2-etag"', `${path} 无编码对象保留 R2 etag`);
    assert.equal(response.headers.get('cache-control'), 'public, max-age=3600', `${path} 无编码对象缓存头不变`);
    await Promise.all(calls.pending);
    assert.equal(calls.put.length, 1, `${path} 无编码对象照常写缓存`);
    assert.equal(calls.put[0].body, PLAIN, `${path} 缓存内容不变`);
  }));
}

// ---- HIT 分支：命中的新条目（明文、无 CE）原样返回，body 不被再编码 ----
for (const path of PATHS) {
  test(`缓存命中(新条目=明文无 CE): ${path} 原样返回且不回源 R2`, () => fixture(async ({ calls, fetchPath }) => {
    const response = await fetchPath(path);
    assert.equal(await response.text(), PLAIN, `${path} 命中条目 body 原样返回`);
    assert.equal(response.headers.get('content-encoding'), null, `${path} 命中条目不得凭空产生 CE`);
    assert.equal(response.headers.get('etag'), null, `${path} 命中条目头按缓存原样（新条目本无 etag）`);
    assert.deepEqual(calls.get, [], `${path} 命中不得回源 R2`);
    assert.equal(calls.put.length, 0, `${path} 命中不重复写缓存`);
  }, { cacheHit: { body: PLAIN, headers: {
    'Cache-Control': 'public, max-age=3600',
    'Access-Control-Allow-Origin': '*',
  } } }));
}

// ---- HIT 分支：历史旧条目（上一版 1f3a45880 写入的 gzip 字节 + CE 头）按实现原样透传 ----
// 实现里 HIT 分支用 encodeBody:'manual' 防御，响应头照抄缓存；因此旧条目的 CE/字节原样返回，
// Worker 层不会再压一次。此处锁住「与当前实现一致」，防未来改动把旧条目绞成双重编码。
for (const path of PATHS) {
  test(`缓存命中(历史 gzip 旧条目): ${path} 按实现原样透传 CE+字节（manual 防御）`, () => fixture(async ({ calls, fetchPath }) => {
    const response = await fetchPath(path);
    const bytes = Buffer.from(await response.arrayBuffer());
    assert.deepEqual(bytes, GZ, `${path} 旧条目 gzip 字节原样返回（Worker 不再二次压缩）`);
    assert.equal(response.headers.get('content-encoding'), 'gzip', `${path} 旧条目 CE 头按缓存原样透传`);
    assert.deepEqual(calls.get, [], `${path} 命中不得回源 R2`);
    assert.equal(calls.put.length, 0, `${path} 命中不重复写缓存`);
  }, { cacheHit: { body: GZ, headers: {
    'Content-Encoding': 'gzip',
    'Cache-Control': 'public, max-age=3600',
    'Access-Control-Allow-Origin': '*',
  } } }));
}
