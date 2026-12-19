# deploy 死锁解除·上线验证报告(2026-12-19,tester)

**残留后台任务声明:1 个——ID bvqahy9gc**(本地 zsh 82691 → ssh 82694 → head 82695,01:24 启动 deploy 的 ssh 会话;远端 deploy 01:32:59 已正常结束,该会话仅连接未收尾、对云上无影响;role agent 无 TaskStop,请主控 TaskStop)。另一后台 ID bjkvvzxzj(大 JSON 下载)已自然完成 exit 0,非残留。

## 总结论:四件全 PASS,deploy 死锁解除·线上新版·数据缺口闭合均验证通过

- 验证对象:gap-fix 合入 main(merge commit 3eb474675,app.min.js 重建 md5=07d63db52925209191a9650effae0de7 + 版本串 bump)
- 验证时点:2026-12-19 01:23~02:27(周六休市安全窗口)
- 验证方式:云上手动全量 deploy(nohup,日志 /tmp/deploy-manual-20261219.log,退出码 0)+ 线上 curl 事实层核验

## 四件逐项

### 3a deploy 版本一致性校验(死锁点)——PASS
- 证据:deploy 日志 L287-288「✓ 版本一致性校验通过(所选子集 1,2,3, §24⑤ PASS)」「✓ 版本一致性校验通过」;12-18 16:23 起的校验3 FAIL 形态已消除
- 配套:check_data_integrity「46 ok / 0 warn / 0 fail(阻断级 0)」;check_version_progress「3 ok / 0 warn / 0 fail」;全程无 FAIL/error/✗;**退出码=0**(01:24:41→01:32:59,8m18s)

### 3b 云上 app.min.js——PASS
- mtime=2026-12-19 01:32:25(今天,本轮 build_min 重建);md5=07d63db52925209191a9650effae0de7;大小 1,123,134B——三项与 git main(3eb474675)的 app.min.js 逐位一致
- deploy 段2「无新数据变更,跳过 commit」= 重建结果与 HEAD 零差异(死锁根因「main 缺 min+bump」已修的直接证据)

### 3c 三个 failed unit——状态面 PASS(复发观察留回核)
- 实际 failed 列表(与任务书差异:任务书第三项写「etf_national_team 相关」,实际是 trade-turnover-backfill,按实际处理):
  - trade-futures-backfill.service(12-18 21:35:53 exit 1)
  - trade-turnover-backfill.service(12-18 22:16:50 exit 1)
  - trade-public-fund-daily.service(12-18 17:09:50 exit 1)
- 三者失败时点全部早于修复 merge(12-19 00:xx)= 死锁期残留,非新版下复发
- sudo systemctl reset-failed 三 unit 成功;`systemctl --failed` 全表空(clean)
- **复发观察未完成(如实标注)**:三 timer 下次自然触发=今日 16:20(public-fund-daily)/19:45(futures-backfill)/周一 21:10(turnover),超出今晚验证窗口,按 §5.5 上线后回核应在自然跑后再核一次(两个数据点才算立住)

### 3d 线上验证——PASS(三小项)
- ①线上前端新版:主站 ss.fx8.store __build.json=「20261219-a690」;index.html 引用 app.min.js?v=20261219-a690;app.min.js md5=07d63db52925209191a9650effae0de7(=main 一致)、含「60~73分」分级 tooltip 字符串(deploy 前后两次下载一致)
- ②signal_kelly_trades.json:R2 直链(ssd.fx8.store)完整下载 95,739,352B,md5=770c2311ef1d5ad96815ae9caef983c5(与云上源逐位一致);**signal_date 最大值=20261216(88 行),20261217=0 行**——与任务书预期「=20261216,1217 待下周 nav 补齐自然入账」完全一致(#398 报告口径:1216=88/1217=0 亦吻合)
- ③首页 JSON:overview.json date=20261218(最新交易日)/collected_at=20261218 21:34:46,数据新鲜;扫描出的 high_alert_6m/low_alert_6m 为业务预警字段(高点/低点提示)非错误标记

## 步骤4 残留核——PASS
- 云上 git:branch=main,HEAD=3eb474675(=origin/main),git status 0 行(干净)
- /tmp 锁:均为旧任务残留(pf-score-daily 12-18/pf-score-weekly 12-13/stage0 三件 12-01~12-18),无今日 deploy 新增锁;r2_upload_async 使用的锁随进程退出正常释放

## R2 异步上传链时序说明(非问题,留档)
- deploy 段2(01:32:53)触发 r2-upload-013253.service 异步上传,01:32:53→02:26:52 全程 54 分钟(退出码 0)
- signal_kelly_trades.json 属 upload-data-large 通道,排在 industry 之后,02:18 才传上 R2——期间(01:33~02:17)线上 HEAD 到旧值 95,719,196 属正常时序,非失败
- 收尾 verify-r2 对账自动补传 96 个文件;PURGE_RESULT status=complete、failed_keys=[];等锁 0 次
- 注意:upload-large-json 是私有备份桶(signal-backup2)通道,不是公开桶通道——公开 data/ 大 JSON 走 upload-data-large,排查时别混

## 与任务书的预期差异(如实报告,不影响判定)
1. 版本串:任务书写「a688→a689」,实际 main(3eb474675)=**a690**(build_id=20261219-a690,sw.js/index.html 引用一致)——main-merge.sh 机制 C 统一 bump 在 merge 时又递增了一号;验证锚点已用实际值 a690 +「60~73分」字符串双确认
2. failed unit 第三项:任务书写「etf_national_team 相关」,实际为 trade-turnover-backfill.service

## 验证用的关键命令(可复核)
- 云上 deploy 日志:ssh ubuntu@122.51.111.173 查看 /tmp/deploy-manual-20261219.log(grep -n '版本一致性' 出 L287/288)
- 云上 app.min.js:md5sum /home/ubuntu/code/trade-data-signal/static-site/app.min.js
- R2 事实层:curl -A "<浏览器UA>" -I https://ssd.fx8.store/data/signal_kelly_trades.json(content-length 95739352)
- 主站:curl -A "<浏览器UA>" https://ss.fx8.store/__build.json(20261219-a690)
