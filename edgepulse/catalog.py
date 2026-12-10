"""Curated, versioned scenarios and operator-facing runbooks."""

from dataclasses import dataclass

from . import modbus_sim


@dataclass(frozen=True)
class Scenario:
    id: str
    label: str
    code: str
    message: str
    runbook_id: str = ""
    guidance: str = ""
    signals: tuple = ()

    def samples(self):
        healthy = ("OK", "心跳正常")
        fault = (self.code, self.message)
        return [healthy, fault, fault, fault]

    def public(self):
        return {"id": self.id, "label": self.label, "code": self.code}


FLEET = {
    f"gateway-{index:02d}": {"id": f"gateway-{index:02d}", "kind": "simulated"}
    for index in range(1, 6)
}
DEFAULT_NODE = next(iter(FLEET))
SCENARIOS = {
    item.id: item
    for item in (
        Scenario("mqtt_timeout", "MQTT 心跳超时", "MQTT_TIMEOUT", "等待 PINGRESP 超时",
                 "DOC-01", "核对 broker 连通性、keepalive 周期和超时前的网络抖动。观察同网段的其他网关，确认影响范围。",
                 ("pingresp", "keepalive", "heartbeat")),
        Scenario("mqtt_auth", "MQTT 认证失败", "MQTT_AUTH", "broker 拒绝会话认证",
                 "DOC-02", "核对凭据版本、账号状态和主题权限。只记录凭据版本号，轮换前先验证同批设备的连接状态。",
                 ("connack", "unauthorized", "认证")),
        Scenario("memory_pressure", "进程内存压力", "MEM_PRESSURE", "模拟进程内存超过告警水位",
                 "DOC-03", "先比较进程工作集与系统可用内存，再检查采样期间的队列积压和缓存增长。保留报告供进一步定位。",
                 ("memory", "rss", "内存")),
        Scenario("queue_backlog", "消息队列积压", "QUEUE_LAG", "模拟待处理消息持续积压",
                 "DOC-04", "对比生产和消费速率，按主题检查积压分布。重点观察消费端处理时间和错误重试次数。",
                 ("backlog", "consumer lag", "积压")),
        Scenario("dns_failure", "DNS 解析异常", "DNS_FAILURE", "模拟 broker 域名解析失败",
                 "DOC-05", "查看解析器返回码、缓存和 TTL。比较同网段网关的结果，并核对 DNS 记录最近的变更历史。",
                 ("nxdomain", "resolver", "域名")),
        Scenario("clock_skew", "设备时钟偏差", "CLOCK_SKEW", "模拟设备时间偏离允许窗口",
                 "DOC-06", "比较 UTC 时间戳和时间同步源状态，检查偏差是否由重启、同步失败或时钟配置导致。",
                 ("ntp", "offset", "时钟")),
        Scenario("unknown", "未知故障", "E_UNKNOWN", "模拟未知错误"),
        Scenario("single_gateway_offline", "对照 · 单台网关掉线", "HEARTBEAT_MISSING", "目标节点心跳过期"),
        Scenario("broker_disconnect", "对照 · 多节点失联与订阅断开", "HEARTBEAT_MISSING", "收到共享链路异常提示"),
        Scenario("heartbeat_context_missing", "对照 · 心跳消失且现场信息缺失", "HEARTBEAT_MISSING", "心跳消失，故障范围未知"),
        Scenario("near_timeout", "检索 · 近似故障码和泛词", "MQTT_TIMEOUT_EXTRA", "模拟异常超时"),
        Scenario("similar_mqtt", "检索 · PINGRESP 与 keepalive 线索", "E_UNKNOWN", "PINGRESP 未到，正在核对 keepalive"),
        Scenario("healthy", "正常心跳", "OK", "心跳正常"),
    ) + tuple(Scenario(*row) for row in modbus_sim.SCENARIOS)
}
KNOWLEDGE_SCENARIOS = {"single_gateway_offline", "broker_disconnect", "heartbeat_context_missing",
                       "near_timeout", "similar_mqtt"} | modbus_sim.SCENARIO_IDS
RUNBOOKS = {item.code: item for item in SCENARIOS.values() if item.runbook_id}


def find_runbook(code):
    """A live diagnosis requires an exact observed code before citing a runbook."""
    item = RUNBOOKS.get(code)
    if item is None:
        return None
    return {"id": item.runbook_id, "kind": "手册", "title": f"{item.label}处置",
            "text": item.guidance}


def search_runbooks(query):
    """Find runbooks for an operator, with exact codes ranked first."""
    query = query.strip().casefold()
    ranked = []
    for code, item in RUNBOOKS.items():
        fields = (item.runbook_id, code, item.label, item.guidance, *item.signals)
        if not query or any(query in field.casefold() for field in fields):
            ranked.append((query != code.casefold(), code))
    return [find_runbook(code) for _, code in sorted(ranked)]
