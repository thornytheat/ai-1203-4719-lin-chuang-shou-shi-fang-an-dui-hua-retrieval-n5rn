# 项目深度与架构登记

- **所属方向**：AI/ML - 搜索与推荐
- **项目主题**：临床受试方案对话检索（医院临床试验协调员）
- **交付形态**：纯后端（CLI/API，无前端页面）
- **运行环境**：Python 3.11 纯标准库，零第三方依赖，SQLite WAL + 原子 JSON 快照

## 功能模块

| 模块编号 | 子系统名称 | 职责摘要 | 核心文件 | 专属测试 |
|---|---|---|---|---|
| M1 | `blinded_role_guard` | 研究中心与盲态角色访问控制、SQLite WAL 持久化、双向方案-中心引用核验与乐观锁更新 | `src/clinical_trial_rag/blinded_role_guard/contracts.py`, `src/clinical_trial_rag/blinded_role_guard/service.py` | `tests/test_blinded_role_guard.py` |
| M2 | `protocol_amend_vault` | 临床试验伦理修订版本库、混用时区统一 UTC 分桶、严格按生效时刻截断防未来版本穿越 | `src/clinical_trial_rag/protocol_amend_vault/contracts.py`, `src/clinical_trial_rag/protocol_amend_vault/service.py` | `tests/test_protocol_amend_vault.py` |
| M3 | `dialog_coref_tracker` | 多轮入排标准追问会话指代追踪、中英混排/医学符号/组合字符原文 `[start, end)` 精确映射 | `src/clinical_trial_rag/dialog_coref_tracker/contracts.py`, `src/clinical_trial_rag/dialog_coref_tracker/service.py` | `tests/test_dialog_coref_tracker.py` |
| M4 | `eligibility_retriever` | 前置盲态权限过滤后的 BM25 入排条款召回、截断语料 IDF 计算与空命中/全无权防 `0/0` 评估 | `src/clinical_trial_rag/eligibility_retriever/contracts.py`, `src/clinical_trial_rag/eligibility_retriever/service.py` | `tests/test_eligibility_retriever.py` |
| M5 | `citation_expiry_check` | 方案伦理升版或中心授权撤销时作废旧会话引用并触发重检、代码+配置+修订多维指纹缓存失效与阶段图环检测 | `src/clinical_trial_rag/citation_expiry_check/contracts.py`, `src/clinical_trial_rag/citation_expiry_check/service.py` | `tests/test_citation_expiry_check.py` |
| M6 | `evidence_brief_builder` | 基于现行授权条款合成逐条引证摘要、温度缩放置信度校准（降 ECE）与 OOD/越权盲底拒识门限 | `src/clinical_trial_rag/evidence_brief_builder/contracts.py`, `src/clinical_trial_rag/evidence_brief_builder/service.py` | `tests/test_evidence_brief_builder.py` |
| M7 | `crc_query_ledger` | 绑定盲态权限摘要与伦理修订版本的 SQLite WAL 问答台账、哈希链完整性校验与原子 JSON 导出；收据写入有限重试、`itemized_json` 分项快照与失败轮次回滚配合 | `src/clinical_trial_rag/crc_query_ledger/contracts.py`, `src/clinical_trial_rag/crc_query_ledger/service.py` | `tests/test_crc_query_ledger.py`, `tests/test_itemized_ask_workflow.py` |
| M8 | `screening_item_planner` | 一句多条件的确定性拆分（概念词典+顿号/并列连接+NFKC 原文偏移）、逐项检索/校准后判定 `RELEASE_NOW`/`HOLD`/`REFUSE`、条款内嵌适用前提扫描与极性判定、阈值事实就近归属、交付门禁回填净化 | `src/clinical_trial_rag/screening_item_planner/contracts.py`, `src/clinical_trial_rag/screening_item_planner/service.py` | `tests/test_screening_item_planner.py`, `tests/test_itemized_ask_workflow.py` |
| M9 | `answer_delivery_gate` | 交付边界对响应内全部条款按实时授权二次核验，捕获检索与授权收回的并发交错；隔离无权条款并净化 `brief`/`retrieval`/分项结论，输出带前后 ACL 摘要的门禁报告 | `src/clinical_trial_rag/answer_delivery_gate/contracts.py`, `src/clinical_trial_rag/answer_delivery_gate/service.py` | `tests/test_answer_delivery_gate.py`, `tests/test_itemized_ask_workflow.py` |

## 深度陷阱登记

| 编号 | 陷阱类别 | 防护实现机制 | 处理位置 | 验证测试 |
|---|---|---|---|---|
| TRAP-11 | 时区偏移混用（`Z` 与 `+08:00`） | 拒绝无时区裸时间，统一转换为 UTC ISO 字符串与秒级 epoch 再按 UTC 边界分桶 | `src/clinical_trial_rag/protocol_amend_vault/service.py` | `tests/test_protocol_amend_vault.py` |
| TRAP-21 | 双向引用不一致（协议↔中心授权） | 同时扫描协议声明中心缺有效授权与孤立授权缺协议声明两条半边并输出缺边明细 | `src/clinical_trial_rag/blinded_role_guard/service.py` | `tests/test_blinded_role_guard.py` |
| TRAP-26 | 陈旧提交覆盖新数据 | 在事务内校验 `WHERE grant_id=? AND version=?` 乐观锁，版本号失配即抛出 `StaleGrantVersionError` | `src/clinical_trial_rag/blinded_role_guard/service.py` | `tests/test_blinded_role_guard.py` |
| TRAP-42 | 未来时间特征与统计量穿越（Data Leakage） | 仅对 `effective_epoch <= as_of_epoch` 截断快照内的已授权条款拟合 BM25 IDF 与平均长度 | `src/clinical_trial_rag/protocol_amend_vault/service.py`, `src/clinical_trial_rag/eligibility_retriever/service.py` | `tests/test_protocol_amend_vault.py`, `tests/test_eligibility_retriever.py` |
| TRAP-43 | 空正样本与零命中 `0/0` 崩溃 | 全无权/零命中返回约定状态码；评估函数显式隔离空正样本并输出宏微 F1、PR-AUC 与空集计数 | `src/clinical_trial_rag/eligibility_retriever/service.py` | `tests/test_eligibility_retriever.py` |
| TRAP-44 | 未校准置信度盲目放行与 OOD 高置信误判 | 网格搜索拟合温度缩放参数降低 ECE，叠加能量分数门限、词汇重叠下限与盲态套话拒识 | `src/clinical_trial_rag/evidence_brief_builder/service.py` | `tests/test_evidence_brief_builder.py` |
| TRAP-45 | 中英混排/医学符号/组合字符 Offset 错位 | NFKC 与大小写归一过程中逐字素建立 `norm_to_raw_start/end` 映射表，保证切片逐字吻合原文 | `src/clinical_trial_rag/dialog_coref_tracker/service.py` | `tests/test_dialog_coref_tracker.py` |
| TRAP-54 | 多阶段缓存图成环与配置变更后陈旧复用 | DFS 检测阶段依赖图环并抛 `CacheGraphCycleError`；缓存键强绑定代码版本、配置哈希、修订摘要与 ACL 摘要 | `src/clinical_trial_rag/citation_expiry_check/service.py` | `tests/test_citation_expiry_check.py` |
| TRAP-55 | 一句多条件被混为一段答复、且条款限值内嵌适用前提（AMD-3.0「无肝转移者 ALT/AST ≤2.5×ULN」），漏前提即套错限值 | M8 按指标锚点与并列标记拆分为独立分项并逐项检索校准；前提扫描把条件短语与限值就近关联，前提缺失/极性矛盾的分项 `HOLD` 并返回理由与追问，前提齐备才 `RELEASE_NOW`；同一问题在 AMD-2.0（无限定语）按时间截断放行 | `src/clinical_trial_rag/screening_item_planner/service.py` | `tests/test_screening_item_planner.py`, `tests/test_itemized_ask_workflow.py` |
| TRAP-56 | 检索与角色权限收回并发：检索后、交付前授权变更，陈旧命中把已无权条款文本带出响应 | M9 在交付边界对聚合 hits、聚合引证与全部分项引证逐条款重算 `evaluate_clause_access` 与 ACL 摘要；隔离条款从 `brief` 摘要/引证、`retrieval.hits` 与分项 `citations/conclusion/threshold_facts` 中清除，分项降级 `HELD_ACCESS_REVOKED_DURING_DELIVERY`，回执绑定交付后 ACL 摘要；测试用 hook 与真实线程两种方式注入中途撤销并全 JSON 扫描泄密 | `src/clinical_trial_rag/answer_delivery_gate/service.py`, `src/clinical_trial_rag/pipeline.py` | `tests/test_answer_delivery_gate.py`, `tests/test_itemized_ask_workflow.py` |
| TRAP-57 | 台账写入失败的轮次残留在多轮历史中，成为后续指代消解依据；或重试导致重复/断链 | 收据写入 `append_receipt_with_retry` 有限退避重试；终端失败时管道 `discard_turn` 回滚轮次号与历史、`rollback_turn_pins` 清引证钉并抛 `LedgerPersistenceError`（HTTP 503 retryable）；同会话加锁保证轮次生命周期确定，重试成功仅落一条收据且哈希链完整 | `src/clinical_trial_rag/crc_query_ledger/service.py`, `src/clinical_trial_rag/dialog_coref_tracker/service.py`, `src/clinical_trial_rag/pipeline.py`, `src/clinical_trial_rag/server.py` | `tests/test_itemized_ask_workflow.py`, `tests/test_crc_query_ledger.py` |
