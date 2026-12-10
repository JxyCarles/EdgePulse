"""SQLite persistence with atomic job and approval transitions."""

from contextlib import contextmanager
import json
import sqlite3

from .modbus_sim import REVIEW_EVIDENCE

from . import knowledge
from .catalog import FLEET
from .diagnosis import ACTIVE_STATES, timestamp


class Saturated(Exception):
    """The durable diagnosis queue has reached its configured bound."""


def encode(payload):
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


@contextmanager
def database(path):
    connection = sqlite3.connect(path, timeout=5.0)
    connection.execute("PRAGMA foreign_keys=ON")
    try:
        with connection:
            yield connection
    finally:
        connection.close()


@contextmanager
def write_transaction(path):
    with database(path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        yield connection


def init_db(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with database(path) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.executescript("""
            CREATE TABLE IF NOT EXISTS runs (
                id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                body TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS runs_status ON runs(status);
            CREATE TABLE IF NOT EXISTS fleet_state (
                node TEXT PRIMARY KEY,
                run_id TEXT NOT NULL,
                state TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS eval_runs (
                id TEXT PRIMARY KEY,
                body TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS host_alerts (
                metric TEXT PRIMARY KEY,
                run_id TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS mqtt_alerts (
                node TEXT PRIMARY KEY,
                run_id TEXT NOT NULL
            );
        """)
        knowledge.seed(connection)


def review_knowledge(path, samples, context, target):
    with database(path) as connection:
        return knowledge.triage(connection, samples, context, target)


def save_evaluation(path, summary):
    with database(path) as connection:
        connection.execute("INSERT INTO eval_runs (id, body) VALUES (?, ?)",
                           (summary["id"], encode(summary)))


def latest_evaluation(path):
    with database(path) as connection:
        row = connection.execute("SELECT body FROM eval_runs ORDER BY rowid DESC LIMIT 1").fetchone()
    return json.loads(row[0]) if row else None


def open_host_alerts(path):
    with database(path) as connection:
        rows = connection.execute(
            "SELECT metric, body FROM host_alerts JOIN runs ON runs.id = host_alerts.run_id ORDER BY metric"
        ).fetchall()
    alerts = []
    for metric, body in rows:
        case = json.loads(body)
        alerts.append({"metric": metric, "run_id": case["id"], "title": case["report"]["title"],
                       "created_at": case["created_at"]})
    return alerts


def record_host_alert(path, metric, case):
    with write_transaction(path) as connection:
        row = connection.execute("SELECT run_id FROM host_alerts WHERE metric = ?", (metric,)).fetchone()
        if row:
            return
        insert_case(connection, case)
        connection.execute("INSERT INTO host_alerts (metric, run_id) VALUES (?, ?)", (metric, case["id"]))


def resolve_host_alert(path, metric, sample_at):
    with write_transaction(path) as connection:
        row = connection.execute("SELECT run_id FROM host_alerts WHERE metric = ?", (metric,)).fetchone()
        if row is None:
            return
        case = load_case(connection, row[0])
        case["status"] = "resolved"
        case["resolved_at"] = sample_at
        case["trace"].append({"stage": "恢复", "detail": "连续三个样本低于恢复水位。", "elapsed_ms": None})
        update_case(connection, case)
        connection.execute("DELETE FROM host_alerts WHERE metric = ?", (metric,))


def open_mqtt_alerts(path):
    with database(path) as connection:
        return dict(connection.execute("SELECT node, run_id FROM mqtt_alerts"))


def record_mqtt_alert(path, node, case):
    with write_transaction(path) as connection:
        row = connection.execute("SELECT run_id FROM mqtt_alerts WHERE node = ?", (node,)).fetchone()
        if row is not None:
            return row[0]
        insert_case(connection, case)
        connection.execute("INSERT INTO mqtt_alerts (node, run_id) VALUES (?, ?)", (node, case["id"]))
        return case["id"]


def resolve_mqtt_alert(path, node, sample_at):
    with write_transaction(path) as connection:
        row = connection.execute("SELECT run_id FROM mqtt_alerts WHERE node = ?", (node,)).fetchone()
        if row is None:
            return
        case = load_case(connection, row[0])
        case["status"] = "resolved"
        case["resolved_at"] = sample_at
        case["trace"].append({"stage": "恢复", "detail": "收到三次连续正常的 MQTT 心跳。", "elapsed_ms": None})
        update_case(connection, case)
        connection.execute("DELETE FROM mqtt_alerts WHERE node = ?", (node,))


def load_case(connection, run_id):
    row = connection.execute("SELECT body FROM runs WHERE id = ?", (run_id,)).fetchone()
    return json.loads(row[0]) if row else None


def incident(path, run_id):
    with database(path) as connection:
        return load_case(connection, run_id)


def incident_history(path, limit=40, before=None, status=None):
    """Page newest first by immutable row ID, even as decisions arrive."""
    predicates = []
    parameters = []
    if before is not None:
        predicates.append("rowid < ?")
        parameters.append(before)
    if status is not None:
        predicates.append("status = ?")
        parameters.append(status)
    where = " WHERE " + " AND ".join(predicates) if predicates else ""
    parameters.append(limit + 1)
    with database(path) as connection:
        rows = connection.execute(
            "SELECT rowid, body FROM runs" + where + " ORDER BY rowid DESC LIMIT ?",
            parameters,
        ).fetchall()
    results = []
    for _, body in rows[:limit]:
        case = json.loads(body)
        result = {key: case.get(key) for key in (
            "id", "created_at", "node", "scenario", "source", "status", "alert", "latency_ms",
        )}
        result["title"] = case["report"]["title"]
        results.append(result)
    return {"items": results, "next_before": rows[limit - 1][0] if len(rows) > limit else None}


def fleet(path):
    with database(path) as connection:
        states = {node: (run_id, state, at) for node, run_id, state, at in connection.execute(
            "SELECT node, run_id, state, updated_at FROM fleet_state"
        )}
    return [
        {**record, "run_id": run_id, "state": state, "updated_at": at}
        for node, record in FLEET.items()
        for run_id, state, at in [states.get(node, (None, "unsampled", None))]
    ]


def store_existing(path, case):
    """Retain completed-run compatibility with the original synchronous API."""
    with write_transaction(path) as connection:
        insert_case(connection, case)
        set_latest(connection, case, case["simulation_state"])


def enqueue(path, case, max_queued):
    with write_transaction(path) as connection:
        count = connection.execute("SELECT count(*) FROM runs WHERE status = 'queued'").fetchone()[0]
        if count >= max_queued:
            raise Saturated
        insert_case(connection, case)
        set_latest(connection, case, "queued")


def insert_case(connection, case):
    connection.execute("INSERT INTO runs (id, status, body) VALUES (?, ?, ?)",
                       (case["id"], case["status"], encode(case)))


def update_case(connection, case):
    connection.execute("UPDATE runs SET status = ?, body = ? WHERE id = ?",
                       (case["status"], encode(case), case["id"]))


def set_latest(connection, case, state):
    connection.execute("""
        INSERT INTO fleet_state (node, run_id, state, updated_at) VALUES (?, ?, ?, ?)
        ON CONFLICT(node) DO UPDATE SET run_id=excluded.run_id, state=excluded.state,
                                        updated_at=excluded.updated_at
    """, (case["node"], case["id"], state, timestamp()))


def set_owned_state(connection, case, state):
    connection.execute("UPDATE fleet_state SET state = ?, updated_at = ? WHERE node = ? AND run_id = ?",
                       (state, timestamp(), case["node"], case["id"]))


def claim_next(path):
    with write_transaction(path) as connection:
        row = connection.execute(
            "SELECT body FROM runs WHERE status = 'queued' ORDER BY rowid LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        case = json.loads(row[0])
        case["status"] = "running"
        case["started_at"] = timestamp()
        update_case(connection, case)
        set_owned_state(connection, case, "running")
        return case


def append_trace(path, run_id, event):
    with write_transaction(path) as connection:
        case = load_case(connection, run_id)
        if case is None or case["status"] != "running":
            raise RuntimeError("诊断已不在运行状态")
        case["trace"].append(event)
        update_case(connection, case)


def finish(path, case):
    with write_transaction(path) as connection:
        current = load_case(connection, case["id"])
        if current is None or current["status"] != "running":
            raise RuntimeError("诊断已不在运行状态")
        update_case(connection, case)
        set_owned_state(connection, case, case["simulation_state"])


def fail(connection, case, status, detail):
    case["status"] = status
    case["finished_at"] = timestamp()
    case["simulation_state"] = "unavailable"
    case["report"] = {"title": "诊断中断" if status == "interrupted" else "诊断失败",
                      "detail": detail, "citations": []}
    case["trace"].append({"stage": case["report"]["title"], "detail": detail, "elapsed_ms": None})
    update_case(connection, case)
    set_owned_state(connection, case, "unavailable")


def record_failure(path, run_id):
    with write_transaction(path) as connection:
        case = load_case(connection, run_id)
        if case and case["status"] in ACTIVE_STATES:
            fail(connection, case, "failed", "诊断步骤失败，可创建新的演练记录。")


def recover_interrupted(path):
    """Preserve partially committed traces across an unclean single-worker restart."""
    with write_transaction(path) as connection:
        rows = connection.execute("SELECT body FROM runs WHERE status = 'running'").fetchall()
        for body, in rows:
            fail(connection, json.loads(body), "interrupted", "服务重启时本次诊断尚未完成。")


def decide(path, run_id, decision, actor="local-operator", note="", reviewed_evidence=None):
    with write_transaction(path) as connection:
        case = load_case(connection, run_id)
        if case is None:
            return 404, {"error": "未找到诊断记录"}
        if case["decision"] == decision:
            return 200, case
        if case["status"] != "pending":
            return 409, {"error": "当前记录无法审批"}
        owner = connection.execute(
            "SELECT run_id FROM fleet_state WHERE node = ?", (case["node"],),
        ).fetchone()
        if owner and owner[0] != run_id:
            return 409, {"error": "该节点已有更新的诊断，请从节点列表打开最新记录"}
        if case.get("industrial_simulation") and decision == "approve":
            if (reviewed_evidence != list(REVIEW_EVIDENCE)
                    or not set(REVIEW_EVIDENCE) <= {item["id"] for item in case["evidence"]}
                    or case.get("triage_mode") != "exact"
                    or not case["kb_hits"][0].get("simulated_recovery")):
                return 409, {"error": "请核验本轮指标、日志与上下文后批准模拟恢复"}
        case["decision"] = decision
        case["status"] = "approved" if decision == "approve" else "rejected"
        case["approval"] = {"actor": actor, "note": note, "at": timestamp()}
        recovery_detail = "已恢复虚拟网关状态。"
        if decision == "approve":
            case["simulation_state"] = "healthy"
            if case.get("industrial_simulation"):
                case["approval"]["reviewed_evidence"] = reviewed_evidence
                recovery_detail = "已恢复本次模拟继电器状态。"
        case["trace"].append({
            "stage": "审批结果",
            "detail": recovery_detail if decision == "approve" else "已驳回，保留告警状态。",
            "elapsed_ms": None,
        })
        update_case(connection, case)
        set_owned_state(connection, case, case["simulation_state"])
        return 200, case
