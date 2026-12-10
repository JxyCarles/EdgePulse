# EdgePulse

面向网关与工业设备故障排错演练的本地智能诊断工作台。基于 **Python 标准库 + SQLite WAL（FTS5）** 构建，以「确定性知识库优先、跨节点上下文鉴别、事实与假设硬隔离、高危动作人工审批（HITL）」为核心设计。

---

## 核心特性

- **零外部依赖核心**：服务端核心完全使用 Python 3.10+ 标准库与 SQLite WAL；默认不绑定云端服务，本地可离线运行，可选接入本地 Ollama、MQTT Broker、只读 MCP 与 System One 预分诊接口。
- **知识库优先与精确检索**：基于 SQLite FTS5 `trigram` 与短词兜底索引，支持故障码与十六进制寄存器地址（如 `0x0402`、`0x0410`）精确匹配，已知常规故障 0 Token 直接返回核查步骤与恢复判据。
- **跨设备上下文鉴别（`CTX-01`）**：同步采集同组节点与链路快照，区分「单站异常」与「RS485 总线 / 共享链路集体失联」——共享链路故障强制保持只读观察并锁死恢复审批。
- **事实与假设硬隔离（防幻觉核验）**：模型仅用于多候选歧义或未知疑难分诊，输出经 `TRIAGE_FORMAT` 拆分为「已确认事实（仅可引用 `MET/LOG/CTX`）」与「待验证假设（`KB/DOC` 候选）」，正文出现伪造编号或越界定论时由代码自动拦截并回退。
- **工业继电器演练与人工审批**：内置接地保护（`ner_ground_fault` / `0x0402`）、电机过载（`motor_overload_trip` / `0x0410`）、单站 CRC 超时与 RS485 总线失联剧本；恢复审批须携带写入令牌并确认证据清单。

---

## 实测验证概览

| 检查项 | 实测结果 | 参考记录 |
| :--- | :--- | :--- |
| 零依赖回归 (`verify.py`) | **22/22** 通过（含模型幻觉拦截、寄存器检索、审批状态机） | [V1.0 封板验收](docs/acceptance-v1-final.md) |
| 规则基线评测 (`eval.py`) | **50/50** 通过（0 Token） | [V1.0 封板验收](docs/acceptance-v1-final.md) |
| 知识库与上下文消融 | 单站/共享链路鉴别 **0/8 → 8/8**；模型引用校验 **26/26** | [P2 两轮消融验收](docs/acceptance-0.4-phase3.md) |
| 工业 Modbus 剧本 | `0x0402`→`KB-09`、`0x0410`→`KB-10` 精确命中，共享总线审批锁定 HTTP 409 | [P3 工业剧本验收](docs/acceptance-0.4-modbus.md) |
| 容器运行态资源 | 非 root `10001:10001`、只读根文件系统、`cap_drop=ALL`，采样 **23.29 MiB / 256 MiB** | [V1.0 封板验收](docs/acceptance-v1-final.md) |

---

## 快速开始

### 本机运行

```powershell
python -B verify.py
python -B eval.py --save
python app.py
```

启动后访问本地工作台 `http://127.0.0.1:8765/` 与交互教程 `http://127.0.0.1:8765/tutorial.html`（默认监听回环地址 `127.0.0.1`）。

### 按需启用本地 Ollama 模型

```powershell
python app.py --ollama-model qwen2.5:14b --model-timeout 60
```

### Docker Compose 运行

```powershell
$env:EDGEPULSE_WRITE_TOKEN = [guid]::NewGuid().ToString('N')
$env:EDGEPULSE_PORT = '18765'
docker compose up -d --build --wait
```

访问 `http://127.0.0.1:18765/`，在页面操作令牌栏填入 `EDGEPULSE_WRITE_TOKEN` 即可提交演练与审批。

---

## 核心目录与接口

- `app.py`：HTTP / SSE 服务入口与进程生命周期管理
- `edgepulse/catalog.py` & `edgepulse/knowledge.py`：演练剧本、工业寄存器案例与 SQLite FTS5 知识检索
- `edgepulse/diagnosis.py` & `edgepulse/model.py`：确定性分诊状态机、`TRIAGE_FORMAT` 与引用核验
- `edgepulse/storage.py` & `edgepulse/worker.py`：SQLite WAL 状态机与后台串行任务队列
- `edgepulse/telemetry.py` / `host_alerts.py` / `mqtt_input.py`：运行环境滞回监控与可选 MQTT 订阅
- `mcp_server.py`：可选只读 MCP Server（stdio）
- 主要接口：`GET /healthz`、`GET /api/knowledge?q=0x0402`、`POST /api/runs`、`GET /api/runs/{id}/stream`（SSE `Last-Event-ID` 续传）、`POST /api/runs/{id}/decision`

> 完整各阶段验收详情见 [docs/acceptance-v1-final.md](docs/acceptance-v1-final.md) 及 `docs/` 目录。
