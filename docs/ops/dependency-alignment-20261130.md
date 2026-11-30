# 依赖清单对齐说明(requirements / 云上 / CI)2026-11-30

> 任务来源:第二批组 5 · 体检 e `P2-1 / P2-5`。落地对象:`requirements.txt`(唯一权威清单)+
> `scripts/check_requirements_imports.py`(机检,CI ⑬ 步)+ 本文(对齐说明与维护口径)。
> 关联闸门登记:`docs/ops/machine-check-registry.md` 行 `scripts/check_requirements_imports.py(依赖清单一致性机检)`。

## 1. 问题与依据(§5.9 三验)

| 验 | 内容 | 证据 |
|---|---|---|
| 问题真实 | requirements.txt 只登记 9 个实包,代码直接 import 的 baostock / pandas / numpy / requests / Pillow / markdown / lark_oapi / bs4 / httpx / pdfplumber / qrcode / edge_tts 全没写;按清单从零恢复 ⇒ `import baostock` 直接 ImportError(`pip show baostock`:Required-by 为空,不是任何包的传递依赖) | 体检 e P2-1(本机 AST 扫 scripts+app+ops 非测试:pandas 60 文件 / requests 19 / numpy 27 / baostock 5) |
| 根因定位 | 依赖靠历史手工 pip install 演进,清单没跟 import 同步;CI 的 `pip install numpy==2.4.6 pandas==3.0.5 pyarrow==25.0.1` 是另写一份硬编码 pin,无仓内权威源 ⇒ 三方各说各话 | `.github/workflows/ci.yml` 原注释「requirements.txt 未 pin 三件 ⇒ 无仓内权威 pin 源」;体检 e P2-5(pandas 本机 3.0.3 / 云上 3.0.5 / CI 3.0.5) |
| 机制可达 | 清单按云上生产 venv 实装版本钉死 + 两道机检(import ⊆ requirements、CI pin == requirements),CI FAIL 阻断;新增 import 未登记即红 ⇒ 清单不会再次悄悄落后 | 本文 §2 快照;`check_requirements_imports.py --selftest` 四向变异 |

## 2. 云上生产 venv 实装快照(2026-11-30,只读)

命令(只读;不改云上、不装包):
`ssh -i ~/tdsignal.pem ubuntu@122.51.111.173 '/home/ubuntu/code/trade-data/.venv/bin/pip list'`

| 包 | 版本 | requirements 登记 | 代码 import 名 |
|---|---|---|---|
| akshare | 1.18.64 | ✅ | akshare |
| baostock | 0.9.3 | ✅ | baostock |
| beautifulsoup4 | 4.15.0 | ✅ | bs4 |
| certifi | 2026.7.22 | ✅ | certifi |
| edge-tts | 7.2.8 | ✅ | edge_tts |
| fastapi | 0.141.1 | ✅ | fastapi |
| httpx | 0.25.2 | ✅ | httpx |
| lark-oapi | 1.5.5 | ✅ | lark_oapi |
| Markdown | 3.10.3 | ✅ | markdown |
| mini-racer | 0.14.1 | ✅ | (akshare 运行时) |
| mootdx | 0.11.7 | ✅ | mootdx |
| numpy | 2.4.6 | ✅ | numpy |
| pandas | 3.0.5 | ✅ | pandas |
| pdfplumber | 0.11.10 | ✅ | pdfplumber |
| pillow | 12.3.0 | ✅ | PIL |
| pyarrow | 25.0.1 | ✅ | pyarrow |
| pydantic | 2.13.5 | ✅ | pydantic |
| python-dateutil | 2.9.0.post0 | ✅ | dateutil(传递依赖;扫描根内无直接 import,若将来直接 import 须补 MODULE_TO_DIST) |
| PyYAML | 6.0.3 | ✅ | yaml |
| qrcode | 8.2 | ✅ | qrcode |
| rcssmin | 1.2.2 | ✅ | rcssmin |
| requests | 2.34.2 | ✅ | requests |
| stockstats | 0.6.8 | ✅ | stockstats |
| urllib3 | 2.7.0 | ✅ | urllib3 |
| uvicorn | 0.52.4 | ✅ | (web 服务) |

未进 requirements 的云上包 = 纯传递依赖或开发工具(pytest 由 CI 单独装),顶层 import 未直接使用。

## 3. 三方对齐现状(诚实标注)

| 环境 | 状态 | 说明 |
|---|---|---|
| 云上生产 venv | **权威源** | 上表 = 钉死取值 |
| CI | 部分安装(符合设计) | 只装 pytest + pyyaml + certifi + rcssmin(CSS 压缩)+ numpy/pandas/pyarrow(算法测试需要真数值库);其余保持 stub。CI pin 已与 requirements 同名同版本,由 ⑬ 步机检 |
| 本机 dev venv(trade / trade-data) | **存在漂移,本任务不复原** | 任务书明确「不改本机 venv」。已知:pandas 本机 3.0.3 vs 云上 3.0.5;baostock 本机 0.9.2 vs 云上 0.9.3。本机按 README `pip install -r requirements.txt` 重建即可对齐(需在明确窗口做,且先跑采集回归) |

「本机绿 ≠ CI 绿」的依赖面差异依旧存在(见 §8 已知先例);重建本机 venv 属独立动作,
须单独排期(升级 akshare/stockstats 更需先跑采集回归,不能顺手升)。

## 4. 机检口径

`python3 scripts/check_requirements_imports.py`(CI ⑬ 步同款):

1. **imports**:AST 扫 `scripts/ app/ ops/ a-stock-data/ config/` 非测试 .py 的顶层 import;
   标准库跳过;仓内本地模块跳过(全仓 `.py` stem + 包目录,含 `sys.path.insert` 引入的
   scripts/lab、ops/monitoring、static-site、docs/kelly/analysis 等);其余必须映射到 requirements 包名
   (`MODULE_TO_DIST`:PIL→Pillow、bs4→beautifulsoup4、lark_oapi→lark-oapi、edge_tts→edge-tts、yaml→pyyaml)。
   映射表没有的新第三方 import 名 = FAIL(强制显式登记,防悄悄漏检);确实不该进清单的用 `ALLOW_UNMAPPED` 并写原因。
2. **ci-pins**:解析 `.github/workflows/*.yml` 全部 workflow 的 `pip install ...` `name==version`
   (ci.yml 的 numpy/pandas/pyarrow、deploy-pages / deploy-cf 的 PyYAML、ops-monitoring-checks 的同款),
   逐个要求 requirements 有同名同版本。
3. **自检 `--selftest`**:①缺包 import 必须 FAIL;②注释/docstring 误伤负对照 PASS;③本地模块误伤负对照 PASS;
   ④CI pin 不一致必须 FAIL / 一致 PASS。全在临时树跑,零网络零外发。

## 5. 维护口径(改依赖时照这个做)

1. 升级/新增包:**先**在云上生产 venv 验证采集链与算法回归(独立窗口,不在盘中);
2. 同批改 `requirements.txt`(钉死新版本)+ 本文 §2 快照 + `.github/workflows/ci.yml` 的 pin(如涉及);
3. 跑 `python3 scripts/check_requirements_imports.py` + `--selftest`,再过全量 pytest `pytest -q scripts/tests/`;
4. 本机 venv 是否重建 = 单独决定(不在常规改动里顺手做)。

## 6. 证据用例与实测结果(2026-11-30)

| 用例 | 预期 | 实测 |
|---|---|---|
| 机检主跑(改后仓) | RESULT=PASS | `[req-imports] ... FAIL=0` / `[req-ci-pins] ... FAIL=0` / `RESULT=PASS` |
| `--selftest` | 四向全 PASS | 4 行 PASS + `[req-selftest] PASS` |
| 变异:临时仓 `import pandas` 而 requirements 缺 pandas | FAIL | RESULT=FAIL(闸门真响) |
| 变异:CI pin 与 requirements 不一致 | FAIL | RESULT=FAIL |
| CI pin 三方一致性 | numpy 2.4.6 / pandas 3.0.5 / pyarrow 25.0.1 与 requirements 一致 | 机检 FAIL=0 |
| `.py` 路径棘轮扩面(同组另一项) | 基线 PASS(27 文件 / 48 行) | 见 `scripts/check_repo_paths_ratchet.py` 输出 `R5` 行 |

## 7. 回滚

单点回滚 = `git revert` 本文件同批 commit;`requirements.txt` 恢复旧版即回到「清单不全」状态,
但 CI ⑬ 步会因 imports 不满足而红 ⇒ 必须同批回滚 `scripts/check_requirements_imports.py` 的 CI 挂载,
不允许只回滚一半(§23.11 冲突/倒退绝不静默)。