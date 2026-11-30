# 死产物清理记录:数据 .gz 77 个(2026-11-30, 域 D P3-3)

- 任务来源:`/tmp/task-batch3-20261130.md` 组 D;体检依据 `/tmp/healthcheck-20261130-d.md` P3-3/P3-4
- 性质:**已实施删除**(先备份并实测可恢复,§25),同批停掉生成侧(§23.2 根因修复)
- 结论一句话:**77 个数据 .gz 是「前端不读、但生成脚本每天还在生成」的活循环死产物;本次停掉生成 + 归档存量并删除本地/云上副本。P3-4 的「3 个大文件死产物」经实测被推翻,未删除。**

## 一、P3-3:77 个数据 .gz(云上数据树+代码仓副本各 32.8MB / 本机 trade 镜像+trade-data 各 ~31MB)

### 1.1 消费者核对(动手前,§5.9 三验)

- 前端:`static-site/app.js:10044` `const tryGz = false;`、`static-site/lab.js:1750` 同值 ——
  自 2026-08-01 起全部走 `.json` + CF br 压缩,不请求任何数据 `.json.gz`。
- 全仓 `grep '\.gz'`(排除 tar.gz/db.gz/备份桶)只看得到**生成侧**与历史注释,无读取方:
  - `scripts/export_alert_analyze.py`(70 个 alert_analyze_*.json.gz)
  - `scripts/export_etf_score_list.py`(3 个 etf_score_list_*.json.gz)
  - `scripts/signal_kelly_backtest.py`(4 个 signal_kelly_* .json.gz)
- R2 实查:`https://ssd.fx8.store/data/signal_kelly_trades.json.gz` 等 4 个代表 key 全部 404
  → R2 主桶本来就没有这些 .gz,删除不影响任何线上读取面。
- 机检:本机三个移动端探针(默认/nogz/强制 gz)**均未产生任何 `/data/*.gz` 请求**。

### 1.2 根因(为什么「删了还会回来」)

三个生成脚本每次运行都写 `.gz`(云上 mtime 实测 2026-11-30 当天),所以只删存量 = 打地鼠。
同批停掉生成侧(注释写明恢复条件):

| 文件 | 改动 |
|---|---|
| `scripts/export_alert_analyze.py` | `_write_json_gz` → `_write_json`,不再 gzip;删除 `import gzip` |
| `scripts/export_etf_score_list.py` | 同上;模块 docstring 同步去掉「+ 各自 .json.gz」 |
| `scripts/signal_kelly_backtest.py` | 删除主产物与基笔唯一化三表两处 `.gz` 生成块 |
| `scripts/tests/test_freeze_persistence_20261109.py` | 断言由「gz 必须存在」改为「gz 不再产出」 |

### 1.3 备份(§25,先备份后删)

三份副本(云上 / 本机 trade 镜像 / 本机 trade-data 数据树)内容各不相同,分别归档:

- 归档 A:`signal-backup2/decommissioned/dead-gz-20261130.tar.gz`(私有桶独立前缀,不进滚动清理)
  - 内容:154 个文件 = `cloud/` 77 个(云上 2026-11-30 版本)+ `local/` 77 个(本机 trade 镜像 2026-11-06 版本)+ `MANIFEST.txt`
  - 归档 md5:`941969d42f39823728c8995482006126`,大小 `65,869,396` B
- 归档 B:`signal-backup2/decommissioned/dead-gz-tradedata-20261130.tar.gz`
  - 内容:77 个本机 trade-data 数据树版本 + `MANIFEST.txt`
  - 归档 md5:`4e9897f149f98f35d40470a99c9ffccc`,大小 `32,434,650` B
  - 注:`deploy.sh` 步骤 1.6 会把 REPO(trade-data)的 `static-site/data/` rsync 到代码仓,若不清 trade-data 副本,下次部署会把 .gz 又抄回 trade 镜像(故三份都清)。
- 备份验证(实测可恢复,非「应该有」):
  1. 云上下载 77 个文件后逐个 md5 与云上 `md5sum` 清单比对:**77/77 一致**
  2. 本机镜像复制后逐个 md5 比对:**77/77 一致**
  3. 归档解包后按 `MANIFEST.txt` 逐文件校验:**154/154 一致, 0 mismatch**;归档 B **77/77 一致**
  4. R2 HEAD:归档 A `status 200`、`etag == 941969d4…`、`len 65,869,396`;归档 B `status 200`、
     `etag == 4e9897f1…`、`len 32,434,650`(单 PUT 的 ETag 即内容 md5)⇒ 存储对象与本地归档逐字节同源
- **恢复路径**:
  ```bash
  python3 - <<'PY'
  import sys; sys.path.insert(0, 'scripts'); import upload_r2
  for key in ('decommissioned/dead-gz-20261130.tar.gz',
              'decommissioned/dead-gz-tradedata-20261130.tar.gz'):
      st, data = upload_r2.s3_request('GET', key, bucket=upload_r2.BACKUP_BUCKET)
      open('/tmp/' + key.rsplit('/', 1)[-1], 'wb').write(data)
  PY
  tar -xzf /tmp/dead-gz-20261130.tar.gz -C /tmp/restore
  tar -xzf /tmp/dead-gz-tradedata-20261130.tar.gz -C /tmp/restore-td
  # 云上恢复: scp /tmp/restore/cloud/ 下文件回 /home/ubuntu/code/trade-data/static-site/data/
  # 本机 trade 镜像: cp -a /tmp/restore/local/. /Users/linhuichen/code/trade/static-site/data/
  # 本机 trade-data: cp -a /tmp/restore-td/tradedata/. /Users/linhuichen/code/trade-data/static-site/data/
  ```

### 1.4 删除与验证

- 云上:`/home/ubuntu/code/trade-data/static-site/data` 下 77 个 `.gz` 已删,`remaining=0`;
  同目录 `.json` 原文件在位(spot check:`signal_kelly_trades.json` 95,002,864 B、
  `alert_analyze_hsi.json` 11,772 B、`etf_score_list_buy.json` 2,928,943 B 均未动)。
- 本机镜像:`/Users/linhuichen/code/trade/static-site/data` 下 77 个 `.gz` 已删,剩余 0。
- 本机数据树:`/Users/linhuichen/code/trade-data/static-site/data` 下 77 个 `.gz` 已删,剩余 0
  (否则 deploy.sh 1.6 的 rsync 会把它们抄回 trade 镜像,清理被「自愈」掉)。
- 云上代码仓副本:`/home/ubuntu/code/trade-data-signal/static-site/data` 下 77 个 `.gz` 已删,
  剩余 0。删除前逐文件 md5 与云上数据树对比 **0 差异**(同一批字节,已含在归档 A 的 `cloud/`)。
- 无新增 404:线上 `https://ss.fx8.store/data/signal_kelly_trades.json.gz` 删除前后均 404(本来就不服务);
  对应 `.json` 200。前端三探针零 `.gz` 请求(默认/nogz/强制 gz)。
- 保留不删:本机 `trade-data-signal-staticdata/data/` 下 77 个 `.gz` 是 staticdata 灾备仓的 git 留档
  (独立备份层,git 历史可追),不在本次删除范围。
- ⚠️ 时序备注:云上脚本要等本分支合入 main 并部署后才换成「不生成 gz」的新版;
  若在合并前的 17:50 update_all 先跑,会再生成一轮 `.gz`(属预期,合并后自然停止)。

## 二、P3-4:3 个「线上不可达大文件」——实测推翻,未删除

体检报告结论「68.5MB/树不可达死产物」**不成立**,依据:

| 文件 | `/data/...` | `ss.fx8.store/r2/...` 实测 | 前端引用 |
|---|---|---|---|
| `industry-all-concepts.json` 32,653,901 B | 404 | **200**(`/r2/industry/industry-all-concepts.json`) | `static-site/app.js:26097` 概念板块 `all` 档 |
| `industry-5y-concepts.json` 15,684,608 B | 404 | **200**(`/r2/industry/industry-5y-concepts.json`) | 同上,`5y` 档 |
| `trade_sim_cgb_idx_full.json` 20,121,675 B | 404 | **200**(`/r2/trade_sim_data/trade_sim_cgb_idx_full.json`) | 首页模拟回测全量数据 |

- 体检漏判根因:只测了 `/data/`、`/r2/data/`、`ssd.fx8.store/data/` 三条路径,而这三类数据走
  R2 独立前缀(`industry/`、`trade_sim_data/`),URL 由 app.js 动态拼接,`grep 文件名` 自然 0 命中。
- 旁证:`scripts/check_r2_consistency.py:95-102` 把 `industry-all-concepts.json` 列为受检文件;
  云上该文件 mtime = 2026-11-30 14:29(当天仍在被生成)。
- 结论:**保留,不删除**;体检报告 P3-4 条目按本条修正(§5.9「依据被实测推翻,方案立即停」)。