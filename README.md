# EdgePulse V1.0

用于小服务器与网关排错演练的本地工作台。它采集服务运行环境的真实指标，运行可复现的虚拟故障，并留下可核对的证据、诊断步骤与人工审批记录。

[0.3.0 验收记录](docs/acceptance-0.3.0.md)

[v0.4 阶段 1 知识库与分诊验收](docs/acceptance-0.4-phase1.md)

[P1 模型疑难分诊验收](docs/acceptance-0.4-phase2.md) · [P2 两轮消融验收](docs/acceptance-0.4-phase3.md) · [P3 工业剧本验收](docs/acceptance-0.4-modbus.md) · [V1.0 封板验收](docs/acceptance-v1-final.md) · [面试走查](docs/interview-walkthrough.md)

## P2 同题消融

46 道模拟窗口覆盖纯规则、规则加知识库和知识库加本机 qwen2.5:14b 三组，另有 6 道模型专项题。知识库组将单站和共享链路鉴别从 0/8 提升到 8/8。调整提示词后，26 个实际模型调用的结构与引用校验通过数从 0 增至 26。次轮 9 个窗口归档了 11 条待验证假设，诊断准确性仍需结合证据确认。这两轮评测使用 P3 之前的模型配置。[首轮逐题结果](data/eval-v2-ablation.json) · [次轮逐题结果](data/eval-v2-ablation-round2.json)

## P3 工业继电器演练

| 剧本 | 模拟证据 | 知识条目 |
| --- | --- | --- |
| `ner_ground_fault` | `0x0402` 零序电流 420 mA，高于 300 mA 定值，接地电阻 18 Ω，状态 TRIP_PENDING | KB-09 |
| `motor_overload_trip` | `0x0410` 热容量 108%，三相电流不平衡度 24% | KB-10 |
| `single_relay_crc_timeout` | `0x03` 从站帧校验错误或超时，同行应答 | KB-11 |
| `rs485_bus_loss` | 同轮多个从站无应答，共享总线只读排查 | KB-12 |

在工作台选择对应剧本，查看 MET-01 指标、LOG-01 日志和 CTX-01 快照。允许模拟恢复的剧本需人工确认三项证据。搜索 `0x0402` 或 `0x0410` 可验证各自的唯一知识条目，API 使用 `triage_version: 2` 提交工业剧本。

## 本机运行

需要 Python 3.10 或更新版本和支持 FTS5 trigram 的 SQLite。核心服务只使用 Python 标准库，System One 通过 EDGEPULSE_SYSTEMONE_URL 按需启用，默认关闭。

```powershell
python verify.py
python eval.py --save
python app.py
```

打开 [网关诊断工作台](http://127.0.0.1:8765/) 和 [交互教程](http://127.0.0.1:8765/tutorial.html)。教程也可以直接双击打开。用 `Ctrl+C` 停止服务。典型演练是选择 gateway-01，注入 MQTT 心跳超时，打开日志与手册，再批准虚拟恢复。切换到「未知故障」可观察系统如何拒答。

| 数据来源 | 可观察内容 | 恢复方式 |
| --- | --- | --- |
| 五台虚拟网关 | 六种已知故障、未知故障和正常窗口。连续异常达到 3 次后检查本轮指标、日志和手册 | 最新演练可以批准或驳回。旧记录不能改变当前网关状态 |
| 可选 MQTT 订阅 | 通过 broker 收到客户端发来的实际消息，独立显示接收时间、故障码和连接状态 | 连续三条异常建档，连续三条正常记录恢复 |
| Windows / Linux 运行环境 | CPU、内存、数据卷使用率。默认每 2 秒采样，保留最近 60 条 | 连续 3 次达到告警水位后建档。连续 3 次低于恢复水位时自动记录恢复 |

告警水位为 CPU 95%、内存 90%、数据卷 90%。恢复水位低 5 个百分点。真实读数由部署环境决定，在容器内运行时读取容器可见的 CPU、内存与数据卷。使用 `python app.py --no-host-watch` 可停用自动建档并继续查看实测指标。

## 按需使用本地模型

```powershell
ollama list
python app.py --ollama-model qwen2.5:14b --model-timeout 60
```

将模型名替换为本机已安装的模型。在工作台勾选「使用模型辅助疑难分诊」并提交「未知故障」，可查看已确认事实、待验证假设和下一步只读检查。精确命中和唯一相似候选直接使用知识库。模型超时、输出无效或达到限额时，诊断仍保存原始证据及保守报告。旧版模型摘要可由 API 提交 `triage_version: 1` 与 `use_model: true` 使用。

可通过 `--ollama-url` 或 `EDGEPULSE_OLLAMA_URL` 指定 Ollama 入口。默认值为 `http://127.0.0.1:11434`。API 契约见 [Ollama Chat](https://docs.ollama.com/api/chat)。

## 在同机 Docker 中运行

```powershell
$env:EDGEPULSE_WRITE_TOKEN = [guid]::NewGuid().ToString('N')
$env:EDGEPULSE_PORT = '18765'
docker compose up -d --build --wait
docker compose exec -T edgepulse python eval.py --save
```

访问 [容器工作台](http://127.0.0.1:18765/)。把当前终端的 `EDGEPULSE_WRITE_TOKEN` 输入网页的操作令牌字段，即可提交演练或审批。写入令牌默认要求至少 16 个字符。容器使用非 root 用户，内存上限 256 MiB，只发布到宿主机回环地址，SQLite 挂载到命名数据卷。日常停止可运行 `docker compose stop`。基础镜像固定到已验证摘要。若使用自己的 Python 镜像源，可以设置 `EDGEPULSE_PYTHON_BASE`。

部署到独立服务器时，维持一个 SQLite 工作实例，并通过受访问控制的反向代理提供 HTTPS。服务锁会阻止同一个数据库启动第二个工作实例。代理需要保留原始 Host，关闭 SSE 响应缓冲，并按来源限制访问速率。若入口使用自定义域名，通过 `--allowed-host 域名` 配置允许的 Host。EdgePulse 的写入令牌用于区分可执行操作的客户端。在共享部署中，反向代理还应保护包括历史、证据和宿主指标在内的读取接口。

## MQTT 实验

下列命令在本机回环地址启动一个专用实验 broker，并给现有项目开启独立的 MQTT 订阅。先停止占用 8765 的当前实例，或为本次实验加 `--port 8766`。

```powershell
docker compose -p edgepulse-mqtt-lab -f compose.mqtt-lab.yaml up -d
python -m venv .venv-mqtt
& .venv-mqtt/Scripts/python.exe -m pip install -r requirements-mqtt.txt
& .venv-mqtt/Scripts/python.exe app.py --mqtt-host 127.0.0.1
```

在另一个 PowerShell 窗口发送三个异常心跳。打开工作台的「MQTT 已接收心跳」查看活动记录，再发送三个正常值并在历史中查找恢复记录。

```powershell
& .venv-mqtt/Scripts/python.exe mqtt_lab.py --node gateway-02 --code MQTT_TIMEOUT
& .venv-mqtt/Scripts/python.exe mqtt_lab.py --node gateway-02 --code OK
docker compose -p edgepulse-mqtt-lab -f compose.mqtt-lab.yaml stop
```

主题形如 `edgepulse/lab/gateway-02/heartbeat`，载荷为带有 32 位十六进制 `event_id` 和大写 `code` 的 JSON。客户端可按 QoS 1 发送，订阅方在近期窗口按消息编号去重，并忽略订阅时重发的保留消息。断开 broker 时显示传输不可用，超过 20 秒未收到心跳时显示心跳过期。收到的故障码、时间和诊断证据可以查阅，恢复根据后续心跳自动记录。

接入独立 broker 时，自行配置只读订阅账号、最小范围的主题权限和可信 TLS 证书，再使用 `--mqtt-host`、`--mqtt-port`、`--mqtt-prefix` 和 `--mqtt-tls`。账号通过 `EDGEPULSE_MQTT_USERNAME` 和 `EDGEPULSE_MQTT_PASSWORD` 传给进程。实验 broker 只用于本机回环。配置语法见 [Eclipse Mosquitto](https://mosquitto.org/man/mosquitto-conf-5.html)。

容器订阅可先设置 `EDGEPULSE_INSTALL_MQTT=1`、`EDGEPULSE_MQTT_HOST`、端口和账号，再构建 Compose。容器默认使用 TLS 和端口 8883。自建 CA 可通过只读挂载将 CA 文件放入容器，并用 `EDGEPULSE_MQTT_CA` 指向容器内路径。容器调用 Ollama 时，可设置 `EDGEPULSE_OLLAMA_URL` 和 `EDGEPULSE_OLLAMA_MODEL`，入口须为容器可达地址。

## 只读 MCP

```powershell
python -m venv .venv-mcp
& .venv-mcp/Scripts/python.exe -m pip install -r requirements-mcp.txt
& .venv-mcp/Scripts/python.exe mcp_server.py
```

客户端以 stdio 启动上面的程序，工作目录设为项目目录。可用工具包括五台网关状态、最近诊断、单条完整记录、手册搜索及运行环境最近 10 个样本。通过环境变量 `EDGEPULSE_URL` 可切换目标实例。MCP 暴露的工具都走 GET 接口，故障注入和审批继续从工作台或 HTTP API 提交。

## 备份与验收

```powershell
python verify.py
python eval.py --json data/evaluation.json --save
python load_test.py --requests 80 --concurrency 8
python manage.py check
python manage.py backup data/edgepulse-backup.sqlite3
```

备份使用 SQLite 的在线备份接口，并在输出前做完整性检查。目标路径须为新文件。可先以独立地址运行 `python app.py --port 8766 --db data/edgepulse-backup.sqlite3` 验证记录，再决定是否把备份交给正式实例使用。

离线评测包含 36 个已知故障窗口、8 个证据不足窗口和 6 个未触发窗口。报告的 P95 衡量规则引擎，模型用量按单次演练记录，默认每分钟最多 6 次模型调用。知识库请求在进入模型分支后才计入限额。可用 `--model-per-minute` 调整限额。诊断详情可导出单条完整 JSON。测试覆盖 SSE 在模型完成前到达、按事件 ID 续接、审批冲突与重试、活动主机告警在重启后的恢复、令牌校验和持久化记录。

本机并发基准使用临时数据库，覆盖提交、等待 SSE 完成和读取报告。它单独报告端到端延迟，包含规则、排队、持久化和本机 HTTP。使用 Node 22 或更新版本与已安装的 Chromium，可运行 `node scripts/browser-smoke.mjs`。脚本以临时数据库测试工作台和离线教程，也可以用 `CHROME` 环境变量指定浏览器可执行文件。

实验 broker 已启动时，可将 `PYTHON` 设为 MQTT 虚拟环境的 Python 路径，并将 `EDGEPULSE_BROWSER_MQTT` 设为 `1`，再运行同一浏览器脚本测试真实消息触发的只读诊断。

## HTTP 接口

| 方法与路径 | 用途 |
| --- | --- |
| `GET /healthz` | 工作线程、采样线程和数据库可就绪检查 |
| `GET /api/scenarios` | 可用演练场景及实例能力 |
| `GET /api/nodes`、`GET /api/telemetry/host` | 虚拟节点与运行环境数据 |
| `GET /api/telemetry/mqtt` | 可选的 MQTT 订阅状态、最近心跳及活动记录 |
| `GET /api/knowledge?q=0x0402` | 按寄存器地址、知识条目编号或词语检索 |
| `GET /api/runbooks?q=MQTT_TIMEOUT` | 按编号、故障码或关键词查手册 |
| `POST /api/runs` | 使用 `scenario`、`node`、可选 `triage_version`（API 缺省为 1）和 `use_model` 排队。返回 HTTP 202 和诊断 ID |
| `GET /api/runs?status=pending&limit=20` | 最近记录筛选，通过 `next_before` 继续分页 |
| `GET /api/runs/{id}`、`GET /api/runs/{id}/stream` | 诊断原文与 SSE 流。重连使用 `Last-Event-ID` |
| `POST /api/runs/{id}/decision` | 提交 `decision` 与可选 `note`。批准工业剧本模拟恢复时须提供 `reviewed_evidence: ["MET-01", "LOG-01", "CTX-01"]`。同决策重试返回原结果，冲突或过期记录返回 HTTP 409 |
| `GET /api/evaluation` | 最近一次离线评测 |

开启令牌后，写入请求需携带 `Authorization: Bearer <token>`。旧版 `POST /api/faults/inject` 继续支持同步创建记录与回放。

## 模块

- `app.py` 管理 HTTP、SSE 和服务生命周期。
- `edgepulse/diagnosis.py` 负责规则、报告和引用校验。
- `edgepulse/catalog.py` 管理可复现剧本与手册。
- `edgepulse/storage.py` 和 `edgepulse/worker.py` 分别负责持久化状态和任务执行。
- `edgepulse/telemetry.py` 和 `edgepulse/host_alerts.py` 负责实测采样与自动告警。
- `mcp_server.py` 提供可选的只读工具。

SSE 事件采用 [HTML 标准](https://html.spec.whatwg.org/multipage/server-sent-events.html) 定义的格式。Linux 采样使用 [/proc 文档](https://docs.kernel.org/filesystems/proc.html) 中的 CPU 与内存统计字段。
