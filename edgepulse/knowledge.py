"""Versioned runbooks, candidate retrieval and evidence-gated routing."""

from datetime import datetime, timedelta, timezone
import json
import re

from . import modbus_sim
from .catalog import FLEET, RUNBOOKS


def entry(identifier, title, codes, patterns, symptoms, confusables, discriminators, steps, recovery,
          *, scope=None, source="EdgePulse 0.3.0 已有手册"):
    return {
        "id": identifier, "version": 1, "title": title, "fault_codes": codes,
        "log_patterns": patterns, "symptoms": symptoms, "confusables": confusables,
        "discriminators": discriminators, "check_steps": steps, "recovery_criteria": recovery,
        "source": source, "sources": ["simulation", "mqtt"], "scope": scope,
    }


SEEDS = [
    entry(item.runbook_id, item.label + "处置", [code], list(item.signals), [item.label, item.message],
          confusables, discriminators, [item.guidance], [recovery])
    for (code, item), (confusables, discriminators, recovery) in zip(RUNBOOKS.items(), (
        (["KB-07", "KB-08"], ["订阅端连接状态", "同组节点心跳新鲜度"], "连续三条正常心跳，观察窗口内未再出现超时。"),
        (["DOC-01"], ["broker 是否明确返回拒绝认证"], "使用正确凭据建立会话，且心跳持续正常。"),
        (["DOC-04"], ["进程工作集与系统可用内存"], "可用内存回升，工作集不再持续增长。"),
        (["DOC-03"], ["生产速率与消费速率"], "积压回落，消费速率恢复到正常范围。"),
        (["DOC-01"], ["解析器返回码与同网段解析对照"], "域名解析返回预期地址，连接持续正常。"),
        ([], ["同一时点的 UTC 与同步源状态"], "时钟偏差回到允许范围，后续采样保持同步。"),
    ), strict=True)
]
SEEDS += [
    entry("KB-07", "单台网关失去心跳", ["HEARTBEAT_MISSING"], ["peer fresh", "subscriber connected"],
          ["单台网关掉线", "其他网关正常"], ["KB-08"], ["目标节点过期", "同组其他节点新鲜且正常", "订阅端在线"],
          ["比较同组节点心跳时间，再检查目标网关的进程和设备侧网络。"],
          ["目标连续发出三条正常心跳，且同组其余节点持续正常。"], scope="single",
          source="EdgePulse 0.4 对照演练"),
    entry("KB-08", "MQTT 共享链路异常", ["HEARTBEAT_MISSING"], ["subscriber disconnected", "multiple stale"],
          ["多台节点失联", "订阅断连"], ["KB-07"], ["多台节点过期", "订阅端断开", "最近断连时间位于本观察窗口"],
          ["先验证订阅端到 broker 的连接，再区分 broker、网络和订阅客户端自身。"],
          ["订阅重新建立，多台节点连续发出正常心跳，观察窗口内未再异常。"], scope="shared",
          source="EdgePulse 0.4 对照演练"),
]

SEEDS += [
    {**entry("KB-09", "接地保护越限", ["NER_GROUND_FAULT"], ["0x0402", "0x04", "零序"],
             ["接地保护"], ["KB-10"], ["0x0402 零序电流超过模拟定值 300 mA"],
             ["只读核对零序电流、接地电阻、保护定值及事件顺序。"],
             ["人工确认告警原因并核验模拟零序电流回到定值内。"], source="Modbus 继电器仿真"),
     "register": "0x0402", "setting": 300, "unit": "mA"},
    {**entry("KB-10", "电机热容量越限", ["MOTOR_OVERLOAD_TRIP"], ["0x0410", "0x04", "热容"],
             ["过载保护"], ["KB-09"], ["0x0410 热容量超过模拟定值 100%"],
             ["只读核对热容量、三相电流与保护事件时间戳。"],
             ["人工确认负载条件及模拟热容量回到定值内。"], source="Modbus 继电器仿真"),
     "register": "0x0410", "setting": 100, "unit": "%"},
    entry("KB-11", "RS485 单站轮询异常", ["RELAY_POLL_TIMEOUT"], ["0x03", "0x04", "CRC"],
          ["单站帧超时"], ["KB-12"], ["目标站无应答且同轮其余站均正常应答"],
          ["查看目标站事件、支线与端子检查记录。"],
          ["人工核验目标站恢复应答且同行状态稳定。"], scope="single", source="Modbus 继电器仿真"),
    entry("KB-12", "RS485 共享总线无应答", ["RELAY_POLL_TIMEOUT"], ["总线", "0x04", "RS485"],
          ["多站轮询超时"], ["KB-11"], ["目标与所有同行均在同轮无应答"],
          ["查看主站串口、隔离器状态及总线轮询记录。"],
          ["复核多站连续轮询恢复及主站状态。"], scope="shared", source="Modbus 继电器仿真"),
]
for industrial_entry in SEEDS[-4:]:
    industrial_entry["sources"] = ["modbus-simulation"]
    industrial_entry["function_code"] = modbus_sim.READ_INPUT_REGISTERS
    industrial_entry["simulated_recovery"] = industrial_entry["scope"] != "shared"


SCHEMA = """
CREATE TABLE IF NOT EXISTS kb_entries (
    entry_id TEXT NOT NULL, version INTEGER NOT NULL, source TEXT NOT NULL, body_json TEXT NOT NULL,
    PRIMARY KEY (entry_id, version)
);
CREATE TABLE IF NOT EXISTS kb_active (
    entry_id TEXT PRIMARY KEY, version INTEGER NOT NULL,
    FOREIGN KEY (entry_id, version) REFERENCES kb_entries(entry_id, version)
);
CREATE VIRTUAL TABLE IF NOT EXISTS kb_search USING fts5(
    entry_id UNINDEXED, version UNINDEXED, fault_codes, log_patterns, symptoms, tokenize='trigram'
);
"""
ACTIVE = """SELECT e.body_json FROM kb_entries e JOIN kb_active a
            ON e.entry_id=a.entry_id AND e.version=a.version"""
NOISE = {"模拟", "故障", "异常", "超时", "错误", "timeout", "error"}
TERMS = re.compile(r"[a-z][a-z0-9_-]+|[\u3400-\u9fff]+", re.I)
ALIASES = {"认证": "authorization", "unauthorized": "authorization",
           "内存": "memory", "rss": "memory", "心跳": "heartbeat"}
OBSERVATION_SECONDS = 20


def seed(connection):
    connection.executescript(SCHEMA)
    for item in SEEDS:
        connection.execute("INSERT OR IGNORE INTO kb_entries VALUES (?, ?, ?, ?)",
                           (item["id"], item["version"], item["source"], json.dumps(item, ensure_ascii=False)))
        connection.execute("INSERT OR IGNORE INTO kb_active VALUES (?, ?)", (item["id"], item["version"]))
    rebuild(connection)


def rebuild(connection):
    connection.execute("DELETE FROM kb_search")
    for item in active_entries(connection):
        connection.execute("INSERT INTO kb_search VALUES (?, ?, ?, ?, ?)", (
            item["id"], item["version"], " ".join(item["fault_codes"]).casefold(),
            " ".join(item["log_patterns"]).casefold(), " ".join([item["title"], *item["symptoms"]]).casefold(),
        ))


def active_entries(connection):
    return [json.loads(row[0]) for row in connection.execute(ACTIVE + " ORDER BY e.entry_id")]


def search(connection, query):
    query = query.strip().casefold()
    items = active_entries(connection)
    if not query:
        return items
    if len(query) < 3:
        rows = connection.execute("""SELECT entry_id FROM kb_search WHERE instr(fault_codes, ?) > 0
                          OR instr(log_patterns, ?) > 0 OR instr(symptoms, ?) > 0""", (query,) * 3)
    else:
        phrase = '"' + query.replace('"', '""') + '"'
        rows = connection.execute("SELECT entry_id FROM kb_search WHERE kb_search MATCH ? "
                                  "ORDER BY bm25(kb_search, 0, 0, 10, 5, 3), entry_id", (phrase,))
    by_id = {item["id"]: item for item in items}
    ids = [row[0] for row in rows]
    ids.extend(item["id"] for item in items if item["id"].casefold() == query and item["id"] not in ids)
    return [by_id[key] for key in ids]


def simulation_context(scenario, node):
    if scenario in modbus_sim.SCENARIO_IDS:
        return modbus_sim.snapshot(scenario, node)
    shared = scenario == "broker_disconnect"
    known = scenario in ("single_gateway_offline", "broker_disconnect")
    now = datetime.now(timezone.utc)
    fresh = now - timedelta(seconds=1)
    stale = now - timedelta(seconds=25)
    return {
        "source": "simulation", "captured_at": now.isoformat(),
        "freshness_seconds": OBSERVATION_SECONDS,
        "subscription": "unavailable" if shared else ("subscribed" if known else "unknown"),
        "last_disconnect_at": fresh.isoformat() if shared else None,
        "nodes": [{"id": key, "state": "stale" if shared or key == node else "healthy",
                   "last_at": (stale if shared or key == node else fresh).isoformat()}
                  for key in FLEET] if known else [],
    }


def age_seconds(stamp, captured_at):
    if not stamp:
        return None
    return (datetime.fromisoformat(captured_at) - datetime.fromisoformat(stamp)).total_seconds()


def context_signals(context, target):
    captured = context["captured_at"]
    limit = context["freshness_seconds"]
    ages = {item["id"]: age_seconds(item["last_at"], captured) for item in context["nodes"]}
    peers = [item for item in context["nodes"] if item["id"] != target]
    recent = [item for item in peers if item["state"] == "healthy"
              and ages[item["id"]] is not None and 0 <= ages[item["id"]] < limit]
    stale = [key for key, age in ages.items() if age is not None and age >= limit]
    disconnected = age_seconds(context["last_disconnect_at"], captured)
    single = target in stale and peers and len(recent) == len(peers) and context["subscription"] == "subscribed"
    shared = target in stale and len(stale) >= 2 and context["subscription"] == "unavailable" and (
        disconnected is not None and 0 <= disconnected < limit)
    return "single" if single else "shared" if shared else None


def contains_feature(feature, logs):
    if feature.isascii():
        return re.search(r"(?<![\w-])" + re.escape(feature) + r"(?![\w-])", logs, re.ASCII) is not None
    return feature in logs


def triage(connection, samples, context, target):
    codes = {sample["code"] for sample in samples}
    logs = " ".join(sample["message"] for sample in samples).casefold()
    entries = [item for item in active_entries(connection) if context["source"] in item["sources"]]
    if context["source"] == "modbus-simulation":
        exact = [item for item in entries if len(codes) == 1 and codes.issubset(item["fault_codes"])
                 and modbus_sim.matches(item, context, target)]
        if len(exact) == 1:
            return {"triage_mode": "exact", "kb_hits": exact, "missing_evidence": []}
        return {"triage_mode": "fallback", "kb_hits": [],
                "missing_evidence": ["可核验的寄存器与定值快照，或同轮从站轮询记录"]}
    scope = context_signals(context, target)
    exact = [item for item in entries if len(codes) == 1 and codes.issubset(item["fault_codes"])
             and (item["scope"] is None or item["scope"] == scope)]
    scope_missing = ["同组节点最后心跳及健康状态", "订阅连接状态与最近断连时间"]
    if len(exact) == 1:
        return {"triage_mode": "exact", "kb_hits": exact, "missing_evidence": []}
    # FTS finds candidates. A match also has to cover two independent, curated feature groups.
    ids = set()
    matched = {
        item["id"]: {term.casefold() for term in item["log_patterns"]
                     if term.casefold() not in NOISE and contains_feature(term.casefold(), logs)}
        for item in entries
    }
    terms = set(TERMS.findall(logs)).union(*matched.values())
    for term in terms:
        if term.casefold() not in NOISE:
            ids.update(item["id"] for item in search(connection, term))
    ranked = []
    for item in entries:
        if item["id"] not in ids or (item["scope"] and item["scope"] != scope):
            continue
        features = matched[item["id"]]
        independent = {ALIASES.get(term, term) for term in features}
        if independent:
            ranked.append((len(independent), item["id"], {**item, "matched_features": sorted(features)}))
    ranked.sort(key=lambda row: (-row[0], row[1]))
    if ranked and ranked[0][0] >= 2 and (len(ranked) == 1 or ranked[0][0] > ranked[1][0]):
        return {"triage_mode": "similar", "kb_hits": [row[2] for row in ranked[:3]],
                "missing_evidence": ranked[0][2]["discriminators"]}
    missing = scope_missing if codes & {"HEARTBEAT_MISSING", "MQTT_TIMEOUT"} else ["可区分故障类型的日志特征或明确故障码"]
    return {"triage_mode": "fallback", "kb_hits": [row[2] for row in ranked[:3]],
            "missing_evidence": missing}
