# EdgePulse V1.0 封板验收 · 2026-12-10

版本为 1.0.0。本次在 Windows 与 Docker Desktop 本机验收，核心服务使用 Python 标准库，System One 默认关闭。容器运行采用 Docker Engine 29.2.1 和 Compose v5.1.0，并使用固定摘要的 Python 3.13 slim 基础镜像。

## 本机零依赖回归

| 命令 | 结果 | 退出码 |
| --- | --- | --- |
| `python -B verify.py` | 22/22 通过，覆盖规则、模型异常回退、寄存器检索与工业审批 | 0 |
| `python -B eval.py` | 旧版规则基线 50/50，0 Token | 0 |
| `node scripts/browser-smoke.mjs` | 工作台、四个工业剧本、寄存器检索、审批与离线教程通过 | 0 |

本机回归进程未设置 EDGEPULSE_SYSTEMONE_URL。模型流程由本地模拟 HTTP 响应覆盖，真实 Ollama 的两轮历史结果见 [P2 消融验收](acceptance-0.4-phase3.md)。

## 隔离 Compose 实测

独立项目 `edgepulse-v1-final-a0d2fc50` 绑定 `127.0.0.1:18765`，使用随机 32 位十六进制写入令牌和单独的命名数据卷。镜像构建包含工业仿真模块和浏览器演示资源，MQTT 安装开关为 0。

| 检查项 | 结果 |
| --- | --- |
| GET /healthz | HTTP 200，ready=true，version=1.0.0 |
| GET /api/knowledge?q=0x0402 | HTTP 200，仅 KB-09 |
| GET /api/knowledge?q=0x0410 | HTTP 200，仅 KB-10 |
| 单站 CRC 超时 | HTTP 202 受理，KB-11，pending 且虚拟状态为 alert |
| 单站模拟恢复 | 缺令牌提交 HTTP 401，缺取证确认审批 HTTP 409。确认 MET-01、LOG-01、CTX-01 后，HTTP 200，approved 且虚拟状态为 healthy |
| RS485 共享总线 | HTTP 202 受理，KB-12，observed。携带令牌与证据确认的审批仍返回 HTTP 409，记录保持 observed |
| 工业演示资源 | /demo/ 与 /demo/vendor/three.module.min.js 均返回 HTTP 200 |
| 容器内规则回归 | 50/50，0 Token，退出码 0 |
| 容器约束 | 非 root 10001:10001、只读根文件系统、cap_drop=ALL，内存限额 256 MiB |
| docker stats --no-stream | **23.29 MiB / 256 MiB（9.10%）**，单次运行态采样 |
| 清理 | Compose 干净停止。容器、测试镜像、网络与含 SQLite 的测试数据卷均删除，复查该项目的容器、网络与卷计数为 0 |

本轮补齐容器构建上下文中的 demo 目录并配置了 256 MiB 容器上限。内存实测只代表本次隔离复测的采样时点。[P3 工业验收](acceptance-0.4-modbus.md)
