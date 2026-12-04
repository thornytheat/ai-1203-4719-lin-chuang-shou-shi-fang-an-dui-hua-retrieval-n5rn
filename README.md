> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 临床受试方案对话检索（`clinical_trial_rag`）

面向医院临床试验协调员（CRC）的多轮入排标准对话检索与权限-版本失效后端引擎，完全基于 Python 3.11 标准库构建，零第三方依赖。

## 核心能力

- **前置盲态权限隔离**：按研究中心、方案编号、角色密级（`PUBLIC_PROTOCOL` / `SITE_BLINDED` / `UNBLINDED_PHARMACY` / `DSMB_RESTRICTED`）在检索打分前过滤条款，双向核验方案-中心授权一致性并通过版本号乐观锁阻断陈旧提交。
- **伦理修订版本截断与时区归一**：统一归一化 `Z` 与 `+08:00` 混用时间戳至 UTC 时间桶，严格按 `as_of` 时刻截断未生效未来草案，避免未来版本条款与 IDF 统计量穿越。
- **多轮追问指代消解与字符级对齐**：追踪前序化验指标、医学条件与方案编号，对中英混排、全角符号、组合字符与医学单位保留原文精确 `[start, end)` 字符偏移。
- **引用作废、校准拒识与审计台账**：方案伦理升版、中心授权撤销或配置哈希变化时即时作废旧会话引用并触发重检；经温度缩放置信度校准与 OOD/越权解盲拒识门限后，写入带哈希链的 SQLite WAL 问答台账并支持原子 JSON 导出。
- **一句多条件的分项核对答复（M8）**：当一句提问包含多项筛选条件（顿号/「和·与·以及」并列或多个指标锚点）时，自动拆为带原文偏移的独立核对项，逐项检索、校准并抽取带条款溯源的阈值事实；服务自行判定哪些结论可先交付（`RELEASE_NOW`），哪些因适用前提缺失/方向矛盾必须暂缓（`HOLD`），理由与待确认问题随答复返回。典型陷阱：AMD-3.0 中 `ALT/AST ≤2.5×ULN` 仅适用于「无肝转移者」，未说明肝转移状态的 ALT/AST 提问会被暂缓而非直接套用限值；同一问题在无限定前提的 AMD-2.0 时刻正常放行。
- **交付边界权限复核（M9）与入账重试/轮次回滚（M7）**：检索与角色撤销并发时，响应交付前对其中全部条款按实时授权二次核验，已无权查看的条款从 `brief`、`retrieval` 与各分项中隔离并给出撤销原因，未交付答复不带出失权条款；台账收据写入失败按有限退避重试，重试仍失败则回滚该轮对话草稿与引证钉（该轮不会成为后续追问的指代依据），HTTP 返回 503 `LEDGER_RECEIPT_PERSISTENCE_FAILED`（`retryable=true`）。

## 快速开始（Python 3.11 标准库）

```bash
# 1. 运行全套单元测试
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 2. 回放正常多轮入排追问并导出原子 JSON 台账
PYTHONPATH=src python3 -m clinical_trial_rag --data-dir ./data replay-sample --sample-dir ./sample_data --export-json ./data/ledger_normal.json

# 3. 运行脏数据审计套件（孤立引用、乐观锁冲突、未来版本探测、越权盲底、OOD 拒识）
PYTHONPATH=src python3 -m clinical_trial_rag --data-dir ./data audit-dirty --sample-dir ./sample_data --export-json ./data/ledger_dirty.json

# 4. 启动 HTTP 服务（默认 127.0.0.1:8000；Compose 映射宿主机 18338:8000）
PYTHONPATH=src python3 -m clinical_trial_rag --data-dir ./data serve --host 127.0.0.1 --port 8000
```

## HTTP 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/healthz` | 服务健康状态、配置哈希、DAG 拓扑与台账完整性 |
| `GET` | `/routes` | 返回已注册接口清单 |
| `GET` | `/api/v1/grants` | 查询研究中心与盲态角色授权记录 |
| `POST` | `/api/v1/grants/update` | 带乐观锁版本号的授权更新/撤销（陈旧版本返回 409） |
| `GET` | `/api/v1/protocols` | 查询伦理修订历史与指定时刻生效快照 |
| `POST` | `/api/v1/amendments` | 录入伦理修订方案及条款 |
| `POST` | `/api/v1/ask` | 执行多轮盲态受限入排检索；一句多条件时返回 `itemized` 分项核对清单（含放行/暂缓决策与理由）、`delivery_gate` 交付权限复核与 `ledger_persistence` 重试信息；可选 `"itemize": false` 关闭分项块 |
| `GET` | `/api/v1/audit/integrity` | 双向授权引用一致性与台账哈希链核验 |
| `GET` | `/api/v1/ledger` | 查询问答审计台账（支持会话/方案/拒识过滤） |

## 分项答复与并发/入账安全时序

`POST /api/v1/ask` 的响应在既有 `brief`/`retrieval`/`expiry_report` 之外新增三个块：

- `itemized`（同时以顶层 `items` 别名返回）：一句话拆出的核对分项。可核实项 `status=READY`、`release_decision=RELEASE_NOW`，带 `conclusion`、`threshold_facts`（溯源到 `clause_id@amendment_id`）与 `checklist`；前提未齐项为 `HELD_MISSING_PREREQUISITE`，带 `missing_prerequisites[].question` 与中文 `reason`。整体 `release_mode=PARTIAL_RELEASE_...` 表示「能核实的先交付、缺前提的一起暂缓并说明理由」。
- `delivery_gate`：交付前实时 ACL 复核。`acl_changed=true` 且 `quarantined` 非空时，响应中不含任何失权条款文本，受影响分项变为 `HELD_ACCESS_REVOKED_DURING_DELIVERY`；聚合 `brief.decision_code=DELIVERY_AUTHORIZATION_REVOKED`。
- `ledger_persistence`：`{attempts, retried, persisted}`。终端写入失败时接口返回 `503` 与 `error_code=LEDGER_RECEIPT_PERSISTENCE_FAILED`，服务端已回滚该轮对话历史，客户端可安全重发同一问题（轮次号复用，不会把未入账轮次作为后续追问依据）。

```bash
curl -s http://127.0.0.1:8000/api/v1/ask -H 'Content-Type: application/json' -d '{
  "session_id": "SES-DEMO-1", "protocol_id": "ONCO-2026-III",
  "site_id": "SITE-BJ-01", "user_id": "crc_lin_01",
  "asked_at": "2026-11-16T09:00:00+08:00",
  "query": "eGFR、总胆红素和 ALT/AST 分别是多少？"
}' | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["itemized"]["release_mode"]); [print(i["item_id"], i["label"], i["status"], i["reason_code"]) for i in d["itemized"]["items"]]'
# PARTIAL_RELEASE_RELEASING_VERIFIABLE_ITEMS
# ITM-01 肾功能筛查（血清肌酐 / eGFR·肌酐清除率） READY GROUNDED_ITEM_READY
# ITM-02 总胆红素 READY GROUNDED_ITEM_READY
# ITM-03 肝功能酶（ALT/AST） HELD_MISSING_PREREQUISITE MISSING_APPLICABILITY_PREREQUISITE
```

## 容器构建

`Dockerfile` 基于 `python:3.11-slim`，不执行联网装包。通过 `compose.yaml` 映射宿主机 `18338` 端口至容器 `8000` 端口。
