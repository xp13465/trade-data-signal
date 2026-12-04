# C4 交付证据层关闭登记(trade-backup-db,2026-12-04)

> 本文件登记 2026-12-04 对云上 `trade-backup-db.service` 做的**证据层开关关闭**操作,
> 供回滚与后续配置 capture manifest 时反查。只动这一个 service 的环境变量,未改脚本、未改 timer 时点。

## 1. 变更内容

- 对象:云上 `/etc/systemd/system/trade-backup-db.service`(每日 21:00 数据库备份链,
  跑 `scripts/backup_db.sh` → R2 `signal-backup` → `scripts/verify_backup.sh` 校验)。
- 变更:生效环境变量 `OPS_DELIVERY_EVIDENCE_ENABLED` **由 1 改为 0**。
  该变量控制 `scripts/verify_backup.sh:723` 末尾的 C4 恢复证据段是否执行
  (`scripts/lib/verify_evidence.py` 归类并输出 `VERIFY_EVIDENCE=` / `VERIFY_EVIDENCE_DETAIL=`;
  背景见 `docs/backup-restore.md:135`)。
- 生效方式:`systemctl daemon-reload` 后新一次 timer 触发即按新值运行;已在跑的实例不受影响。

## 2. 原因

- 打开证据层后,`verify_evidence.py` 对**未配置 capture manifest** 的产物一律归为
  `unknown` / `not_verified`,并按 `capture_manifest_unconfigured` 记 warning。
  备份链当前没有配 manifest,于是每轮都产出 `unknown` 噪声,既无判别力又淹没真故障信号。
- 决策:本批**先关证据层 + 登记**,不配 capture manifest
  (TASKS.md「2026-12-04 用户拍板」表:C4 证据层 = 先关证据层 + 登记)。

## 3. 影响面

- 备份主链(热备 / 推 R2 / `verify_backup.sh` 基础校验)**不受影响**,退出码与告警口径不变;
  关掉的只是附加的 C4 证据段输出。
- 其他 service(如 `trade-fof-nav-collect.service` / `trade-fof-nav-backfill.service`)的
  `OPS_DELIVERY_EVIDENCE_ENABLED=1` 未动。
- 注意:仓内快照 `docs/deploy/systemd-units-cloud-snapshot.txt:52` 的 `trade-backup-db.service` 段
  没有该 `Environment=` 行(它走 `EnvironmentFile=/home/ubuntu/code/trade-data/.env`),
  实际生效来源是云上 drop-in `/etc/systemd/system/trade-backup-db.service.d/ops-evidence.conf`;
  审查已核实当前 `.env` 中**无** `OPS_DELIVERY_EVIDENCE_ENABLED` 键。回滚必须对准 drop-in,
  不要覆盖主 unit 文件。

## 4. 回滚

云上备份目录:`/home/ubuntu/ops-rollback-20261204/`(改前原文件副本)。

```bash
# 1) 先核实当前生效值与其来源(输出里看 OPS_DELIVERY_EVIDENCE_ENABLED)
sudo systemctl show trade-backup-db.service -p Environment
#    并确认备份目录内容
ls -l /home/ubuntu/ops-rollback-20261204/

# 2) 用备份副本恢复 drop-in(不要覆盖主 unit 文件 trade-backup-db.service)
sudo cp /home/ubuntu/ops-rollback-20261204/backup-db-ops-evidence.conf.orig \
  /etc/systemd/system/trade-backup-db.service.d/ops-evidence.conf
sudo systemctl daemon-reload

# 3) 复核生效值已回到 1
sudo systemctl show trade-backup-db.service -p Environment
```

> 审查已核实当前 `.env` **无** `OPS_DELIVERY_EVIDENCE_ENABLED` 键,实际来源就是上述 drop-in。
> 若日后 `.env` 新增该键,则改 `.env` 对应行后再 `daemon-reload`,不要覆盖 unit/drop-in
> 造成两份来源并存。

## 5. 验证

- **今晚 21:00 备份**:`trade-backup-db.service` 正常触发并跑完,备份日志里不再出现
  `capture_manifest_unconfigured` 的 `unknown` 证据 warning;备份本体与 `VERIFY_*` 基础校验照常。
  ```bash
  sudo journalctl -u trade-backup-db.service --since today --no-pager | tail -50
  ```
- 通过判据:退出码 0(或与关闭前一致)、备份产物/R2 推送/`verify_backup.sh` 结果无退化、
  证据段 warning 消失。

## 6. 后续

- 配好 `data/ops_delivery/producer-identity.json` 一类的 capture manifest 后,
  再把 `OPS_DELIVERY_EVIDENCE_ENABLED` 切回 1;切换前按本文件 §5 同样验一轮。
- 关联:TASKS.md「C4 capture manifest 配置项」待办;来源报告 `/tmp/batch3-e-report-20261130.md`。