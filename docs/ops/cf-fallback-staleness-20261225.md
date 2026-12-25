# CF 兜底数据陈旧 RCA(2026-12-25)

> 触发:2026-12-25 #436+#437a 审查冒烟发现 `/data/fund_score.json` 停在 20260828,而 R2 规范源 20261224。
> 本报告由 researcher 只读调研产出,方法=HTTP 三路对照(浏览器 UA)/R2 只读 LIST(472 对象)/代码逐行核对。

## 一、根因

**不是更新链坏了,而是 8-29 一次性上传留下的 `data/` 旧副本被读侧当成兜底活文件。**

1. `/data/fund_score*.json` 的真实来源 = R2 key `data/fund_score*.json`(worker `/data/*` 即 R2 rewrite,key=pathname.slice(1),`worker/headers.js:312-320`;miss 才回退 ASSETS,而 ASSETS 无 data 树——`data/industry-3m.json` 已删后 404 反证)。
2. R2 LIST 实测:该对象 LastModified `2026-08-29T06:11:23Z`(周六下午一次性批量上传,同批还有 etf_score_list.json、13 个 public_fund_*.json),内容 date=20260828。
3. 此后**零写入通道**:`upload_r2.py:4012 _DATA_EXCLUDE_PREFIXES` 显式排除 fund_score/etf_score_list/public_fund/offshore_fund/industry-(#193 设计,防双副本);`cmd_upload_fund_score:3879-3898` 只写规范前缀 `fund_score/` 且只 purge `/r2/`。
4. **读侧三处仍假设它是活文件**:worker 给 `/data/fund_score_top.json` 配 600s 日更 TTL(`worker/headers.js:306-307`);前端 `fetchJSON` 第三级兜底指向它(`app.js:28817/29597/29922`,`common.js:49-59` 顶层映射 data/<rel>);冒烟 P0-18 只断言 count==100(`smoke-checklist.md:503`)⇒ 陈旧数据照样 PASS(假绿)。
5. 未被自动抓到:`check_r2_consistency` FILES 不含 fund_score(且三腿同 key 同旧对象会一致通过);`check_data_integrity:651-675` 只校验本地文件;`verify-r2` 只比对规范前缀。

## 二、影响

- 正常路径:匿名 `/api/fund_score` 401 → 前端走规范源 R2(date=20261224,新鲜)→ **普通用户当前看到的数据是新的**。
- 危险路径:规范源读取失败而 `data/` 旧对象可读时 → 200 返回 2026-08-28 Top100,前端当成功渲染(仅一行小字数据日期)= **假成功兜底**;边缘缓存 `max-age=14400` 放大到 4h。
- 若整个 R2 故障:`/data/` 同桶一起挂 → 诚实失败,不显示旧数据。
- `data/` 前缀 472 对象中 62 个早于 12 月:28 个是意外残留(fund_score 2 + etf_score_list 1 + public_fund_* 13 + brief_shadow/recent2),其余为按日归档(设计内)。

## 三、修法(方案 A,已派实施)

1. `cmd_upload_fund_score` 双写:`fund_score/` + `data/fund_score*.json`(单一写者,恢复 worker TTL/前端兜底的设计契约),两前缀各自 purge(`/r2/` + `/`)。
2. 冒烟 P0-18 改断言:`/data/fund_score_top.json` 与 `/r2/fund_score/fund_score_top.json` 的 **date 相等**且 count==100(修复前 FAIL=判别力)。
3. 22:35 巡逻新增两前缀 date/ETag 一致性对账。
4. 前端陈旧护栏:兜底渲染时 date 超过 7 天显红字「历史快照」(后续批)。
5. 其它孤儿按 §25 先备份后清理(`etf_score_list.json`/public_fund_*/brief_shadow/recent2,当前零引用;fund_score 全量可能被外部引用,建议保 URL 双写而非删)。

## 四、未验证边界(诚实标注)

8-29 上传执行脚本未定位(仓库无对应通道);ASSETS 无 data 为强推断+反证;兜底触发频率无遥测未量化;外部对 `/data/fund_score.json` 的未知消费者无法在仓库内证明。
