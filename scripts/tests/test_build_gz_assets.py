# -*- coding: utf-8 -*-
"""s 站客户端压缩(方案 E)产物一致性测试(2026-11-30, 域 D)。

背景: s.sugas.site 前面是帽子云 MaoziYun, 不回 Content-Encoding; 首屏 8 个文本资源改由
客户端 fetch `<asset>.gz` + DecompressionStream 解压(docs/ops/s-site-compression-plan-20261025.md §方案E)。
本测试锁死三条防漂移不变量:

  1. **产物齐全**: 8 个 .gz 文件必须在仓库里(漏提交 = 线上 404 → 客户端回退原文件, 白做;
     SW 预缓存的 gz 同键缺失 → 核心 shell 未就绪不激活)。
  2. **逐字节一致**: `gzip.decompress(<asset>.gz) == <asset>` —— 防止「改了源/重建了 min 却忘了
     重建 gz」导致 s 站长期跑旧代码(与 §22 多展示位一致性同精神; 数据 .gz 当年踩过同款)。
  3. **index.html 接入完整且不会被 bump 正则改写坏**: 8 个资源(Lab 2 CSS + 6 JS)都通过
     `__tdsAsset` 接入; 源码里不得出现 `./<asset>.gz?v=` 连写字面量
     (bump_asset_version.py 的 `./app.min.js(\\?v=...)` 正则会把 `.gz?v=` 拼坏)。

§10.8 边界声明(显式不测):
  - 不测浏览器实际解压/回退行为(Playwright 探针在实施报告里跑: gz 模式 8/8 命中、nogz/404
    回退降级各自通过); pytest 只锁仓库产物与接入形状, 不模拟浏览器。
  - 不测 sw.js 实际 install/activate(需要 Service Worker 环境, 由发版后 console 哨兵覆盖)。
"""
from __future__ import annotations

import gzip
import re
from pathlib import Path

import build_min

REPO = Path(__file__).resolve().parents[2]
SITE = REPO / "static-site"

GZ_ASSETS = [
    "static-site/app.min.js",
    "static-site/common.min.js",
    "static-site/purpose-notes.min.js",
    "static-site/style.min.css",
    "static-site/lab.min.css",
    "static-site/qr.js",
    "static-site/i18n.js",
    "static-site/inline-init.js",
]


def test_gz_targets_cover_all_eight_first_screen_assets():
    """build_min 的 gz 清单必须恰好覆盖首屏 8 个文本资源(缺失=该资源在 s 站不省流量)。"""
    targets = set(build_min.GZ_MIN_TARGETS) | set(build_min.GZ_SOURCE_TARGETS)
    assert targets == set(GZ_ASSETS), (
        "build_min gz 清单与首屏 8 资源不一致:\n"
        f"  仅 build_min: {sorted(targets - set(GZ_ASSETS))}\n"
        f"  仅测试期望: {sorted(set(GZ_ASSETS) - targets)}"
    )


def test_every_gz_exists_and_matches_source_bytes():
    """.gz 必须存在且解压后与同路径原文件逐字节相同(防源已改/gz 旧版漂移)。"""
    for rel in GZ_ASSETS:
        gz_path = REPO / (rel + ".gz")
        src_path = REPO / rel
        assert gz_path.exists(), f"缺 {rel}.gz(部署链路漏提交? s 站会 404 回退原文件)"
        assert src_path.exists(), f"缺原文件 {rel}"
        raw = gzip.decompress(gz_path.read_bytes())
        assert raw == src_path.read_bytes(), (
            f"{rel}.gz 解压后 != {rel}(源已更新但 gz 未重建 → s 站会跑旧版)。"
            " 修: python scripts/build_min.py"
        )


def test_index_uses_asset_loader_for_all_eight_and_no_literal_gz_url():
    """index.html 必须 8 个资源全走 loader; 且不得留 `./<asset>.gz?v=` 连写字面量(会被 bump 改坏)。"""
    html = (SITE / "index.html").read_text(encoding="utf-8")

    for rel in ["style.min.css", "lab.min.css"]:
        assert f"__tdsAsset.css('{rel}')" in html, f"index.html 未通过 __tdsAsset.css 接入 {rel}"
    for rel in ["inline-init.js", "qr.js", "common.min.js", "purpose-notes.min.js",
                "i18n.js", "app.min.js"]:
        assert f"__tdsAsset.js('{rel}')" in html, f"index.html 未通过 __tdsAsset.js 接入 {rel}"

    # 防 bump 正则改写: 任何 `./<asset>.gz?v=` 连写都会被 bump_asset_version 的
    # `./<asset>(\?v=...)?` 规则破坏 → 只允许 loader 用 `'./' + name + q` 拼。
    bad = re.findall(r"\./[\w.-]+\.gz\?v=", html)
    assert not bad, f"index.html 出现连写 .gz 版本串(会被 bump 改坏): {bad}"

    # 原生 defer 标签不应残留(否则 s 站会重复下载未压缩文件)
    assert '<script defer src="./app.min.js' not in html


def test_write_gz_follows_symlink_to_real_file(tmp_path, monkeypatch):
    """云上数据树里 *.min.js 是指向代码仓的 symlink; .gz 必须落在**真实文件旁边**(代码仓),
    否则新文件落在数据树 → deploy 的 git add 抓不到 → s 站 404 回退(静默失效)。
    """
    data_site = tmp_path / "data-tree" / "static-site"
    code_site = tmp_path / "code-tree" / "static-site"
    data_site.mkdir(parents=True)
    code_site.mkdir(parents=True)
    real = code_site / "app.min.js"
    real.write_bytes(b"console.log(1);")
    (data_site / "app.min.js").symlink_to(real)
    monkeypatch.setattr(build_min, "BASE", str(tmp_path / "data-tree"))
    build_min._write_gz("static-site/app.min.js", b"console.log(1);")
    gz = code_site / "app.min.js.gz"
    assert gz.exists(), ".gz 未落在真实文件(代码仓)旁边"
    assert not (data_site / "app.min.js.gz").exists(), ".gz 错误落在数据树(部署链抓不到)"
    assert gzip.decompress(gz.read_bytes()) == b"console.log(1);"


def test_write_gz_falls_back_to_repo_when_missing_in_data_tree(tmp_path, monkeypatch):
    """源文件在数据树里连 symlink 都没有时(云上 i18n.js 实测), .gz 必须落到 git 仓库树。"""
    data_site = tmp_path / "data-tree" / "static-site"
    repo_site = tmp_path / "repo" / "static-site"
    data_site.mkdir(parents=True)
    repo_site.mkdir(parents=True)
    (repo_site / "i18n.js").write_bytes(b"var x=1;")
    monkeypatch.setattr(build_min, "BASE", str(tmp_path / "data-tree"))
    build_min._write_gz("static-site/i18n.js", b"var x=1;", repo=str(tmp_path / "repo"))
    assert (repo_site / "i18n.js.gz").exists(), ".gz 未落到 git 仓库树(部署链抓不到)"
    assert not (data_site / "i18n.js.gz").exists()


def test_sw_gz_branch_present():
    """sw.js 必须识别 s 站 gz 路径并向 gz URL 预缓存(否则每次发版 SW 白下 1MB 未压缩 app.min.js)。"""
    sw = (SITE / "sw.js").read_text(encoding="utf-8")
    assert "s.sugas.site" in sw
    assert "_shell(" in sw and "'.gz'" in sw
    assert re.search(r"APP_SHELL_ASSET_PATTERN\s*=\s*/.*gz.*\$", sw), "APP_SHELL_ASSET_PATTERN 未包含 gz"