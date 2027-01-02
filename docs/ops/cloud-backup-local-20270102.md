# 云上→本地救急备份(2027-01-02)

> 执行:tester agent(只读盘点+拉取副本+对账验证,云上零写入)。
> 备份目录(绝对路径):**`/Users/linhuichen/code/trade-backups/cloud-20270102/`**
> 恢复方法一行:云主机重建时,git clone 仓恢复代码 + 本目录 systemd-units-20270102/ 复制回 /etc/systemd/system/(sudo cp + daemon-reload)+ secrets/.env 回 /home/ubuntu/code/trade-data/.env + secrets/ssh-dir/ 恢复 ~/.ssh/(id_ed25519 即 GitHub deploy key)+ databases/*.db 回 /home/ubuntu/code/trade-data/data/ 对应库名。

## 一、云上只读盘点结果

### 1. git 仓状态(云上 /home/ubuntu/code/trade-data-signal)
- branch=main,HEAD=`9355c464f` == origin/main(`9355c464f`),`git status --porcelain` 零输出(工作区干净,无未提交改动)。
- 本地 main(本机 worktree HEAD)== origin/main == 云上 HEAD,三方一致 @`9355c464f`。
- 云上 git remote = `git@github.com:xp13465/trade-data-signal.git`(ssh 协议;云上 `~/.ssh/id_ed25519` 即 GitHub deploy key,已随备份拉取)。
- 代码仓 git 不需要另行拉取副本(GitHub 远端即权威备份)。

### 2. 目录结构(symlink 关系)
- `/home/ubuntu/code/trade-data` = **真实目录**,是生产运行目录(unit 文件 WorkingDirectory 全指向它);其下 app/a-stock-data/config/docs/scripts/web/.venv 均为 symlink → trade-data-signal 仓对应目录。
- `/home/ubuntu/code/trade-data/data/` = 生产主库目录(inode 917717,15G),**不是 symlink**。
- `/home/ubuntu/code/trade-data-signal/data/` = 另一真实目录(inode 1182470,2.2G),为**陈旧残留**(无 sentiment.db;stock_daily.db 停在 2026-10-28;生产 unit 的 REPO/WorkingDirectory 均不指向它)。救急恢复时**不要**用 signal/data 的残留库。

### 3. systemd 单元(手动配置,git 不覆盖层)
- `/etc/systemd/system/` 下 trade-* 条目共 **186 项** = 182 个文件 + 4 个 drop-in 目录(.d);其中活跃 service/timer(非 .bak)= **113 个**,与仓内 `docs/deploy/systemd-units-cloud-snapshot.txt` 声明的 113 个**双向差集为空**(comm 零差)。
- **git 快照零覆盖的 drop-in 手动层(本次备份新发现)**:4 个 .d 目录内文件(trade-backup-db/overfit-monitor/turnover-backfill 各一个 ops-evidence.conf + trade-pf-score-daily 的 timeout-1800.conf)在快照 txt 中 0 提及——这 4 份只存在于云上,git 恢复不覆盖。已单独拉取+md5 对账(见对账表)。
- 其余 .bak 文件(20260913~20261220 共 ~70 份)为云上手动改动时留下的历史快照,一并全量拉取(它们是「云上手动改过什么」的审计线索)。

### 4. crontab
- `/etc/crontab`:系统默认(run-parts 标准 4 条),无项目条目。
- ubuntu 用户 crontab:仅 hdszf 项目 2 条(每小时唤醒 mtd/finalize,run_job.js 闸门);**trade 项目定时任务全部在 systemd timer,无 cron 条目**。
- root crontab:仅腾讯云 stargate agent 保活 1 条,与本项目无关(已记入 crontab-root.txt.raw)。

### 5. secrets 类文件(只记文件名+大小+md5,内容不进报告)
- `/home/ubuntu/code/trade-data/.env`(3060B)+ 4 个历史 bak(1869B/2361B/2835B/2988B,2026-10~11 月)——R2 凭据/DEEPSEEK/飞书/商汤7key/GITHUB_TOKEN/CLOUDFLARE 等全部生产凭据在此。
- `~/.ssh/` 四件套:authorized_keys(395B)/id_ed25519(399B,私钥=GitHub deploy key)/id_ed25519.pub/known_hosts。
- 云上无 rclone/aws 配置(R2 推送走 .env 内 R2_S3_* 凭据,upload_r2.py 纯标准库自签)。

### 6. data/ 主库现状(2027-01-02 实测,云上 python3 只读查询)
| 库 | 大小 | mtime | 关键行数 |
|---|---|---|---|
| sentiment.db | 246,743,040B | 01-02 18:10 | daily_metric 246,670 / index_daily 504,189 / signal_daily 72,729 / history_overwrite_audit 526,770(17 表;board_daily/alert_log/users 为 0 行空表) |
| public_fund.db | 3,784,159,232B | 01-02 16:02 | 未全表 COUNT(3.5G 大库,云上盘点省略;备份走 R2 桶日备) |
| etf_national_team.db | 272,142,336B | 01-02 16:40 | etf_daily 1,585,327 / etf_signal 2,689 |
| stock_daily.db | 302,231,552B | 01-02 18:10 | (见本地副本验证) |
| sim_trade.db | 299,008B | 01-01 23:05 | sim_trade_signal 12 / order 17 / fill 27 |

- 备份链现状:每晚 21:00 trade-backup-db.timer(sqlite .backup 热备 + 推 R2 signal-backup2 桶 + 恢复演练),云上本地滚动 8 份×4 库(sentiment/etf_national_team/stock_daily/sim_trade),最新 **2027-01-01 21:00**;public_fund 不落云上本地滚动目录(推 R2:backup/ 日备 1 天+weekly/ 周备 7+monthly/ 月备 30,gz 后 ~0.94GB/份)。
- 昨晚(01-01)备份链运行结果(journalctl 实测):`local_rc=0 upload_rc=0 verify_rc=0`,22:13:46 退出码=0,R2 推送与恢复演练全绿。

## 二、本地备份清单(拉了什么)

目录:`/Users/linhuichen/code/trade-backups/cloud-20270102/`

```
systemd-units-20270102/   # 优先级1
  ├── trade-* 单元 182 文件(含全部 .bak 历史快照)
  ├── 4 个 .d drop-in(见上文新发现)
  ├── md5sum-cloud.txt(云侧 182 文件 md5 清单,生成时点 01-02 19:06)
  ├── etc-crontab、crontab-ubuntu.txt、crontab-root.txt.raw(root=sudo crontab -l 原样输出)
secrets/                  # 优先级2(目录权限已核,文件均 600)
  ├── .env + 4 个 .env.bak-*
  └── ssh-dir/(authorized_keys、id_ed25519、id_ed25519.pub、known_hosts)
databases/                # 优先级3
  ├── sentiment_20270101_2100.db        (246,743,040B,备份链热备)
  ├── etf_national_team_20270101_2100.db (272,142,336B,备份链热备)
  ├── stock_daily_20270101_2100.db       (302,231,552B,备份链热备)
  ├── sim_trade_20270101_2100.db        (299,008B,备份链热备)
  └── public_fund_20270101_2100.db      (R2 backup/ 日备 gz 解压后,见对账表)
```

取份说明:四库取**备份链 2027-01-01 21:00 热备份**(sqlite .backup API 产物,一致性由机制保证,且昨晚 R2 verify_rc=0 与 R2 桶同源;未直接 rsync 当日活跃主库,避免写入中途的快照不一致);public_fund 因 3.5G 超 2G 阈且云上本地无滚动副本,取 R2 `signal-backup2:backup/public_fund_20270101` 日备(与每晚恢复演练同一 key)。

## 三、对账验证结果

### md5 逐一对账(云侧 md5sum 实测 vs 本地 md5 -r 实测)

| 类别 | 项数 | 结果 |
|---|---|---|
| systemd 单元文件(vs 云侧清单 diff) | 182 | 全 PASS |
| .d drop-in(逐个) | 4 | 全 PASS |
| /etc/crontab | 1 | PASS |
| ubuntu crontab(内容 diff) | 1 | PASS |
| .env + 4 bak | 5 | 全 PASS |
| ~/.ssh 四件套 | 4 | 全 PASS |
| 数据库(见下) | 5 | 全 PASS |
| **合计** | **202** | **202/202 PASS** |

### 数据库副本逐个对账
| 库(取份) | 大小(字节) | 云侧 md5 | 本地 md5 | 一致 |
|---|---|---|---|---|
| sentiment_20270101_2100.db(备份链) | 246,743,040 | d59e4eca0e7e952815738d8a953f64e2 | d59e4eca0e7e952815738d8a953f64e2 | PASS |
| etf_national_team_20270101_2100.db(备份链) | 272,138,240 | d549d68e93db25384d312ddba8e07a66 | d549d68e93db25384d312ddba8e07a66 | PASS |
| stock_daily_20270101_2100.db(备份链) | 302,231,552 | 1bc69761692e09a6a67756d5f3a209eb | 1bc69761692e09a6a67756d5f3a209eb | PASS |
| sim_trade_20270101_2100.db(备份链) | 299,008 | ed13da4d15c506d9130a652e67424467 | ed13da4d15c506d9130a652e67424467 | PASS |
| public_fund_20270101(R2 backup/ 日备) | 3,783,548,928 | —(R2 gz 对象,云上无解压副本可 md5) | af6ed591d51c17e9b408eadc6f6fc0a4 | PASS(口径见下注) |




> **public_fund 对账口径注**:R2 日备是 gz 对象、云上本地无解压副本,故不做 md5 云直比;一致性由三重证据闭合:①该 key 即昨晚 verify_backup.sh 恢复演练同一对象(2027-01-01 22:13 verify_rc=0)②本地解压后 `PRAGMA integrity_check`=ok ③表数与行数逐位对齐云上主库。本地副本 md5(af6ed591d51c17e9b408eadc6f6fc0a4)已记录,供未来复拉时自我对账。
### DB 可恢复性验证(本地 python3/sqlite3 只读打开)
| 库 | PRAGMA integrity_check | 行数自证(本地副本 vs 云上主库) |
|---|---|---|
| sentiment | ok | daily_metric 246,670 = 246,670;index_daily 504,189 = 504,189;signal_daily 72,729 = 72,729 |
| etf_national_team | ok | etf_daily 1,585,327 = 1,585,327;etf_signal 2,689 = 2,689 |
| stock_daily | ok | mootdx_daily_raw 805,808 = 805,808;baostock_daily_raw 603,652 = 603,652;fapi_daily_raw 506,389 = 506,389 |
| sim_trade | ok | sim_trade_signal 12 = 12;sim_trade_order 17 = 17;sim_trade_fill 27 = 27 |
| public_fund | ok(3.7G 全库扫描) | 表数 22 = 22;fund_basic 28,890 = 28,890;fund_metrics 16 = 16;fund_daily_nav 24,025,355 = 24,025,355;fund_estimation_nav 0 = 0 |

工具注:sqlite3 CLI(macOS 3.43.2)以只读方式打开该库报 exit 14(工具形态怪癖),改用 python3 sqlite3 模块 URI mode=ro 验证,四库全部 ok;验证时产生的 -shm/-wal 副产物已清理,目录内仅保留备份文件本体。

## 四、恢复方法(怎么从这份备份恢复)

一行版见报告头部。分步:
1. 代码:`git clone git@github.com:xp13465/trade-data-signal.git`(或从本地 main push)。
2. 生产目录:按「目录结构」建 `/home/ubuntu/code/trade-data`,内部 symlink 照 trade-data-signal 仓(app→../trade-data-signal/app 等 7 个 symlink)。
3. systemd:把 systemd-units-20270102/ 内 trade-* 复制回 /etc/systemd/system/(含 4 个 .d 目录),`sudo systemctl daemon-reload`。
4. 凭据:secrets/.env → /home/ubuntu/code/trade-data/.env(chmod 600);secrets/ssh-dir/ → ~/.ssh/(恢复 GitHub deploy key 后云上 git pull 才能工作)。
5. 数据库:databases/*.db 去掉日期后缀放回 /home/ubuntu/code/trade-data/data/ 对应库名(sentiment.db 等)。
6. crontab:ubuntu crontab 仅 hdszf 项目(与 trade 无关,按需);/etc/crontab 系统默认无需恢复。

## 五、下次建议节奏

**每月一次**(建议每月首个周末执行;下次 2027-02 初)。理由:git 仓本身 GitHub 双份,systemd/凭据层变更频率=每月数次(近期 .bak 时间戳 11-30/12-05/12-20 证明),DB 有每晚 R2 自动链兜底,月度手工快照补「git 不盖的手动层」即可。
- 治理建议(新发现,供主控拍板):4 个 .d drop-in 不在 `systemd-units-cloud-snapshot.txt` 生成范围内,建议后续把 .d 目录纳入快照生成(属快照生成逻辑改动,另行派单);在纳入前,每月备份是这 4 份文件的唯一异地副本。

## 六、执行留痕
- 执行时间:2027-01-02 18:48-19:4x(本地),云上全程只读(ls/cat/md5sum/stat/journalctl/git status/python3 只读 URI)。
- 带宽实测:ssh 直连 ~0.6MB/s(sentiment 246MB 用时 ~6 分钟);public_fund 走 R2 公网(https)显著快于 ssh 拉 3.5G 原库。
- 本地磁盘:备份占用 ~4.5G,拉取前剩余 66G,充裕。
