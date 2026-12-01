# RSI 统一交付与连续迭代

## 开发基线

以本分支作为后续 RSI 改动的入口。产品基线为 `e925aa007a6b397c8b7e10f03f34f6ff9465e49a`。RSI 核心从 `codex/rsi-s2@78f7ef281f38fc41c2e4263a160c4da92a694863` 迁入，并补入该工作树未跟踪的调度、候选、父代选择及测试源码。Windows QA、Judge 和度量脚本从原本机 F5 工具目录迁入 `scripts/rsi_host_tools/`。从产品实验副本只迁入八个中性排序接缝、受保护位置的回归用例，并增加同源去重评分接缝。

候选准备、任务状态、评测证据和 Git 分支各自保留现有身份。题集、Gold、SQLite、Chroma、私有回执和预算账本仍由本地运行材料提供。把代码写入 Git 不会改变历史候选哈希或既有授权。老计划保留其原始脚本哈希和运行绑定。新计划使用本分支的脚本重新生成。

| 用途 | 仓库入口 | 要点 |
| --- | --- | --- |
| 本地任务调度 | [run_rsi_scheduler.py](../scripts/run_rsi_scheduler.py)、[scheduling_app.py](../rsik/scheduling_app.py) | 独立的 `rsi.generate`、`rsi.grade`、`rsi.control` 队列。Jobs 的 SQLite 保存租约、后继和 UNKNOWN |
| 提示词与参数候选 | [run_rsi_prompt_parameter.py](../scripts/run_rsi_prompt_parameter.py)、[prepare_rsi_prompt_parameter.py](../scripts/prepare_rsi_prompt_parameter.py) | 候选与轮次配置冻结。真实派发按现有计划与授权校验 |
| Windows QA / Judge | [scheduling_local_f5.py](../rsik/scheduling_local_f5.py)、[rsi_host_tools](../scripts/rsi_host_tools) | 默认使用仓库内工具，`RSI_F5_HOST_TOOLS` 可指定既有工具版本。运行数据由计划明确引用 |
| 候选归档与父代选择 | [finalize_rsi_native_parent.py](../scripts/finalize_rsi_native_parent.py)、[select_rsi_followup_parent.py](../scripts/select_rsi_followup_parent.py)、[prepare_rsi_active_descendant.py](../scripts/prepare_rsi_active_descendant.py) | 按目标、独立核查和配对证据筛选。继续从冻结的父代接续，保留已有 Pareto 规则 |
| 业务补丁 | [business_code_patch.py](../rsik/business_code_patch.py)、[rsi_code_policy.py](../backend/app/services/rsi_code_policy.py) | 八处排序接缝沿用表达式格式。同源去重支持受限函数体修改，校验目标、父代哈希和允许的 AST |
| 定向代码回放 | [business_code_replay.py](../rsik/business_code_replay.py) | 先运行父代复现问题，再将诊断交给提案回调。候选在独立源码目录运行。保存逐题结果、候选清单、EventLog 和锚点 |

## 本机检查

从仓库根运行，使用已有 Python 环境。将临时目录和回执放在 D 盘。运行下列检查无需模型密钥或真实问答。

```powershell
$taskDir = 'D:\Codex工作区\RAG-RSI\RSI定向代码修复-20261201'
$env:TEMP = $taskDir
$env:TMP = $taskDir
$env:PYTHONDONTWRITEBYTECODE = '1'
python -B -m pytest -q -p no:cacheprovider --basetemp "$taskDir\pytest-s3" rsik/tests/test_business_code_patch.py rsik/tests/test_business_function_body.py rsik/tests/test_business_code_replay.py
python -B -m scripts.run_rsi_scheduler --help
python -B -m scripts.run_rsi_prompt_parameter --help
python -B -m rsik.business_code_replay --help
```

代码回放的 `--panel` 接受带 `case_id`、`cohort`、`rows`、`expected_ids` 的逐题 JSON。面板须含 `target` 和 `guard`。候选 `--proposal` 使用 `component=retrieval_dedup`、对应 `path`、父代文件 `parent_sha256` 和 Python `body`。比较输入经冻结后实际进入 `RetrievalService.search`，此离线入口用固定检索返回替代数据库和 Provider。目标必须有可复现问题，保护用例的结果和证据转移必须保持一致。回放成功的质量状态是 `OFFLINE_VERIFIED`，正式问答结果是 `NOT_RUN`。

下一轮继续使用实际目标和已审核证据。提示词、参数和历史 CODE 运行流程仍按原有授权检查。函数体候选的线上问答、真实 Token 权衡、父代晋级仍须对应的业务运行证据。受控 worker 拒绝未经批准的产品源码，产品默认同源去重比较换行归一后的完整正文。

Git 提交可独立审查。正式合并与部署仍分别由用户决定。


需核对历史制品时，将 `RSI_FROZEN_DOCS_DIR` 设为原 `codex/rsi-s2` 工作树的 `docs` 目录。历史文件以只读方式校验，冻结哈希和判定标准按原测试执行。新批次仍需显式运行配置。累计账本必须是冻结配置指向的已存在账本，缺失或不一致时拒绝派发。

## 离线 CODE 调度与接续

`scripts.run_rsi_scheduler.submit-code` 将一份冻结的离线计划提交到原 Jobs 账本。执行器使用 `rsi.control` 队列和 `rsik.scheduling_code_replay:offline_code_factory`。启动 Worker、Beat 和 Reconcile 时使用同一个离线账本和隔离的 Redis 命名空间。Worker 只领取 CODE 任务，实际运行仍受容量采样和磁盘保护。提交计划时不连接 Redis。

计划的 `schema_id` 为 `rsi-offline-code-schedule/v1`，`mode` 为 `OFFLINE`。使用原六字段 `identity`，并提供 `parent.source_sha256` 以及带绝对路径和原始文件 SHA-256 的 `panel`、`proposal`。由运行者通过 `--code-parent-root` 和 `--code-scratch-root` 指定可信源码根及回执根。二者也可以通过 `RSI_CODE_PARENT_ROOT`、`RSI_CODE_SCRATCH_ROOT` 设置。

接续上一代时，在 `parent.replay` 提供相对回执根的 `run` 目录、`result_sha256`、`input_sha256`。回放先校验上一代的通过结果、冻结面板及候选源码清单，继承上代所有用例为保护组，再诊断本轮新问题。直接运行 `python -m rsik.business_code_replay` 时可用 `--parent-replay` 和两个回执哈希参数接续同样的候选。去重评分允许的字符串规范化限定为 CRLF 到 LF。

`DONE` 表示 Jobs 已持久化本次回放结论。结论可为 `OFFLINE_VERIFIED` 或 `OFFLINE_REJECTED`。离线通过的候选只能用于后续离线验证。正式问答派发和父代晋级继续使用已有计划、独立评测和准入流程。

## RSI 恢复、经验与初召回去重

Jobs 同时监督业务 Handler 和心跳。明确失去租约，或在安全期限前无法确认续租时，取消并等待 Handler 结束。短暂的续租错误在已有租约窗口内退避重试。可能已发送的 Provider 请求仍由既有账本恢复机制核对，保持 UNKNOWN 语义。

离线 CODE 任务在执行前绑定任务身份、计划和尝试目录。重新领取时先读取先前的回放事件链、锚点、计划输入、补丁和源码哈希。完整结论 `OFFLINE_VERIFIED` 或 `OFFLINE_REJECTED` 可以从旧回执恢复。新尝试号和回放实际使用的尝试号分别写入 `attempt_no`、`replay_attempt_no`。不完整或已变化的回执留档，新的回放使用独立目录。

Search Memory 保留最新尝试和最近可用的评测证据。过程失败只更新尝试，后续有效评测可以更新证据。负面经验仍按组件和兼容指纹筛选。面向模型的最多八条投影沿用原格式和既有的重复过滤，旧档案仍可读取。

普通问答和 Agent 共用的初召回按知识库与文档区分来源。同一来源的非空文本仅统一 CRLF 换行后比较完整正文，允许删除重复的正文副本。词序、否定位置、数值和不同来源各自保留。原候选的顺序、引用身份与 RSI 评分接缝继续有效。
