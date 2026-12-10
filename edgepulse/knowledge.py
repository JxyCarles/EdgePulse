"""Versioned runbooks, candidate retrieval and evidence-gated routing."""

from datetime import datetime, timedelta, timezone
import json
import re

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
