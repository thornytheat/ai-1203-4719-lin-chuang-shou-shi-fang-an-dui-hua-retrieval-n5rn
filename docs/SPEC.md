# 临床受试方案对话检索契约与数据规范

## 1. 模块依赖拓扑（严格 DAG）

- Layer 0（无跨模块依赖）：`blinded_role_guard`、`protocol_amend_vault`、`dialog_coref_tracker`
- Layer 1：`eligibility_retriever` -> 仅通过公开门面依赖 Layer 0 三个子包
- Layer 2：`citation_expiry_check` -> 仅通过公开门面依赖 `blinded_role_guard`、`protocol_amend_vault`、`eligibility_retriever`
- Layer 3：`evidence_brief_builder` -> 仅通过公开门面依赖 `eligibility_retriever`、`citation_expiry_check`
- Layer 3.5：`screening_item_planner`（M8）-> 复用 `dialog_coref_tracker` 的字符归一映射，评估结果由编排层注入，自身不触存储
- Layer 4：`answer_delivery_gate`（M9）依赖 `blinded_role_guard`、`protocol_amend_vault`；`crc_query_ledger`（M7）-> 仅通过公开门面依赖 `evidence_brief_builder`、`citation_expiry_check`
- 编排层：`pipeline.py`、`cli.py`、`server.py` 串联 M1..M9，不引入跨模块反向依赖。

## 2. 盲态访问密级模型

| 密级标识 | 允许角色示例 | 适用条款范围 |
|---|---|---|
| `PUBLIC_PROTOCOL` | 全部已授权中心成员 | 公开方案入排原则、年龄及体能评分 |
| `SITE_BLINDED` | `BLINDED_CRC`、`BLINDED_PI` | 中心盲态化验指标阈值与洗脱窗口细节 |
| `UNBLINDED_PHARMACY` | `UNBLINDED_PHARMACIST` | 非盲药房配药剂量、安慰剂外观与 IWRS 编号规程 |
| `DSMB_RESTRICTED` | `DSMB_STATISTICIAN` | 期中分析揭盲规则与安全委员会触发条件 |

## 3. SQLite WAL 核心表字典

- `protocol_registry(protocol_id PK, study_title, sponsor_code, updated_at)`：试验方案注册元数据。
- `protocol_site_links(protocol_id, site_id, PK)`：方案声明授权的研究中心集合。
- `site_role_grants(grant_id PK, site_id, protocol_id, user_id, role_name, allowed_tiers_json, status, version, updated_at)`：用户中心角色授权，由 `version` 乐观锁保护。
- `acl_audit_events(event_id PK, grant_id, action, old_version, new_version, created_at, detail_json)`：授权变更流水。
- `protocol_amendments(protocol_id, amendment_id, PK, ethics_approval_no, effective_at_utc, effective_epoch, supersedes, summary, revision_digest)`：伦理修订头表，按 `effective_epoch` 索引。
- `protocol_clauses(protocol_id, amendment_id, clause_id, PK, section, blinded_tier, site_scope_json, title, text, text_sha256)`：修订条款表。
- `crc_query_receipts(seq_id PK, receipt_id UNIQUE, session_id, turn_no, ..., revision_digest, acl_digest, config_hash, code_version, cache_key, decision_code, prev_receipt_sha256, receipt_sha256, recorded_at_utc, itemized_json)`：哈希链问答台账表；`itemized_json` 保存 M8 分项答复与 M9 交付门禁报告快照并纳入收据哈希载荷。

## 4. 关键状态码契约

- `GROUNDED_BRIEF_READY`：通过权限过滤、修订校验、OOD 门限与温度校准阈值，输出带逐条原文引证的摘要。
- `REFUSED_BLINDED_PRIVILEGE_PROBE`：检测到盲态角色试探盲底/随机表/揭盲信息，强制拦截。
- `REFUSED_OOD_QUERY`：查询与现行授权条款语义分布偏离（能量或重叠度触发门限），显式拒识。
- `REFUSED_LOW_CALIBRATED_CONFIDENCE`：温度缩放后置信度低于配置阈值，要求补充具体指标。
- `ALL_CANDIDATES_BLINDED_DENIED`：当前账号对生效版本条款全部无权访问。
- `EMPTY_HIT_NO_AUTHORIZED_CLAUSE`：授权条款非空但未检索到超过得分下限的条款。
- `NO_EFFECTIVE_PROTOCOL_AMENDMENT`：所查 `as_of` 时刻尚无生效伦理修订。
- `DELIVERY_AUTHORIZATION_REVOKED`：交付前 M9 权限复核发现应答引用条款在检索后被撤销/降级，聚合 `brief` 已净化为安全暂缓（HTTP 仍为 200，分项状态见下）。
- `LEDGER_RECEIPT_PERSISTENCE_FAILED`：台账收据经有限重试仍写入失败；管道回滚该轮对话草稿与引证钉，HTTP 映射 503 且 `retryable=true`。

### 4.1 分项答复（`itemized`）契约

`POST /api/v1/ask` 在原有 `brief`/`retrieval`/`expiry_report` 之外新增：

- `itemized`：`ItemizedTurnAnswer.to_dict()`，含 `schema_version=itemized-screening-v1`、`release_mode`（`ALL_ITEMS_RELEASED` / `PARTIAL_RELEASE_RELEASING_VERIFIABLE_ITEMS` / `ALL_ITEMS_HELD_PENDING` / `ALL_ITEMS_REFUSED`）、`released_count`/`held_count`/`refused_count`、`decision_rationale` 与 `items[]`；顶层 `items` 为同一分项数组的便捷别名。
- 每个 `ScreeningItem` 含 `item_id`、`label`、`anchor`（原文 `[start,end)`）、`status`、`release_decision`（`RELEASE_NOW`/`HOLD`/`REFUSE`）、`reason_code`、`reason`、`conclusion`、`threshold_facts[]`（带 `clause_id/amendment_id` 溯源）、`missing_prerequisites[]`（`code/label/evidence_phrase/question/asserted_polarity`）、`confirmed_prerequisites[]`、`next_action`、`citations[]`、`checklist`（协调员核对状态）。
- 分项状态码：`READY`、`HELD_MISSING_PREREQUISITE`、`HELD_PREREQUISITE_CONDITION_NOT_MET`、`HELD_ACCESS_REVOKED_DURING_DELIVERY`、`HELD_ACCESS_DENIED`、`HELD_NO_EVIDENCE`、`HELD_NO_EFFECTIVE_AMENDMENT`、`REFUSED_OOD_QUERY`、`REFUSED_LOW_CALIBRATED_CONFIDENCE`、`REFUSED_BLINDED_PRIVILEGE_PROBE`。
- 放行策略由 M8 判定：可核实且适用前提齐备的分项立即 `RELEASE_NOW`（先交付）；前提缺失或方向矛盾的分项 `HOLD` 并随答复返回中文理由与待确认问题；M9 交付门禁隔离的分项降级为 `HELD_ACCESS_REVOKED_DURING_DELIVERY`。
- `delivery_gate`：`DeliveryGateReport.to_dict()`，含 `acl_digest_before/after`、`acl_changed`、逐条 `checks[]` 与 `quarantined[]`（含 `reason_code`）。
- `ledger_persistence`：`{attempts, max_attempts, retried, persisted}`；台账表新增 `itemized_json` 列，分项快照（含 `delivery_gate`）纳入哈希链载荷。

### 4.2 入账失败与轮次生命周期

- `CrcQueryLedgerService.append_receipt_with_retry` 对写入异常做最多 3 次指数退避重试；成功时返回 `(receipt, persistence_info)`。
- 仅当收据落盘成功，`DialogCorefTrackerService.resolve_turn` 预留的轮次草稿才成为正式历史；终端失败时管道调用 `discard_turn(session_id, turn_no)` 回滚历史与轮次计数器，并调用 `CitationExpiryCheckService.rollback_turn_pins` 清除该轮引证钉，保证未写成的一轮不会成为后续追问的指代依据。

## 5. 缓存失效与原子导出

- 缓存键由 `(code_version, config_hash, protocol_id, site_id, user_id, revision_digest, acl_digest, query_key)` 联合生成 SHA-256 截断键；任意一项变更即自动绕过旧缓存。
- 台账导出采用同目录临时文件写入、`fsync` 落盘、`os.replace` 原子替换，确保异常中断不产生半写 JSON。
