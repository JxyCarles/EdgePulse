# EdgePulse 0.3.0 验收记录

验收日期为 2026 年 12 月 2 日。版本面向本机教学、演练与单机部署。

## 功能验收

| 能力 | 取得的证据 |
| --- | --- |
| 虚拟设备诊断 | 五台独立节点、六种故障、未知与正常分支。浏览器验证了故障注入、引用原文、批准、驳回、刷新回读、筛选与手册检索 |
| 实时轨迹 | HTTP 测试在模型工作尚未结束时收到 SSE 事件，随后按事件编号续接并收到完成事件 |
| 审批与审计 | 审批为最新虚拟诊断更新设备状态。相反操作、过期诊断、运行环境告警和 MQTT 记录都已验证相应拒绝路径 |
| 运行环境 | Windows 和 Linux Docker 样本均已读取。用受控采样验证告警阈值、去重、重启恢复与回滞 |
| MQTT | 本机 Mosquitto 接收实际 QoS 1 心跳。三条故障建档，三条正常恢复，broker 重启后重新订阅。Linux 容器另外通过了带自建 CA 的 TLS 订阅与取证 |
| 模型与 MCP | 本机 Ollama 生成摘要和下一项核查，模型引用经过编号核对。只读 MCP 的五个工具均经 stdio 客户端实际调用 |
| 持久化与部署 | Windows 数据库通过在线备份和完整性检查，Linux Compose 以非 root 启动并在容器重启后读回原诊断 |
| 教学 | Chrome 离线验证告警阈值、引用核验和恢复回滞实验，并检查 390 px 页面宽度 |

## 复跑

```powershell
python verify.py
python eval.py --save --json data/evaluation.json
node scripts/browser-smoke.mjs
python load_test.py --requests 80 --concurrency 8 --json data/load-test.json
```

自动验收 14 项全部通过。离线规则评测 50/50 通过，其中 36 个完整引用、8 个拒答、6 个未触发。[逐题评测](../data/evaluation.json)

Windows 回环地址在 8 路并发下校验了 80/80 条报告，端到端 P95 为 863.90 ms。计时覆盖 HTTP 提交、SSE 等待、SQLite 写入和报告读取，使用规则路径。[并发基准原始输出](../data/load-test.json)

## 本机可回看记录

- [MQTT 故障及其恢复](http://127.0.0.1:8765/#68c72fc993b44c4db24c49fe971d9eeb)
- [设备时钟偏差的 Ollama 摘要](http://127.0.0.1:8765/#18f1140dee694457bad61275daae49dc)
- [交互教程](../tutorial.html)

应用服务和实验 broker 使用本机回环地址。Docker 适配器通过了隔离网络验证。多租户权限、公开访问的 TLS 代理和真实硬件均需在各自目标环境做验收。
