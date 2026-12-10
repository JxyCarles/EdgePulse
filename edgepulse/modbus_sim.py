"""In-memory Modbus relay fixtures. Address maps and settings are simulation data."""

from datetime import datetime, timedelta, timezone


SCENARIOS = (
    ("ner_ground_fault", "模拟继电器 · 接地保护越限", "NER_GROUND_FAULT", "接地保护告警 TRIP_PENDING"),
    ("motor_overload_trip", "模拟继电器 · 电机过载", "MOTOR_OVERLOAD_TRIP", "电机热容量越限"),
    ("single_relay_crc_timeout", "模拟继电器 · 单站 CRC 超时", "RELAY_POLL_TIMEOUT", "从站 0x03 CRC 错误或帧超时"),
    ("rs485_bus_loss", "模拟继电器 · RS485 总线失联", "RELAY_POLL_TIMEOUT", "从站 0x03 CRC 错误或帧超时"),
)
SCENARIO_IDS = {row[0] for row in SCENARIOS}
READ_INPUT_REGISTERS = "0x04"
REVIEW_EVIDENCE = ("MET-01", "LOG-01", "CTX-01")

REGISTER_FIXTURES = {
    "ner_ground_fault": {"address": "0x0402", "name": "零序电流 I0", "value": 420,
                         "unit": "mA", "setting": 300, "neutral_ground_resistance_ohm": 18,
                         "relay_state": "TRIP_PENDING"},
    "motor_overload_trip": {"address": "0x0410", "name": "热容量", "value": 108, "unit": "%",
                            "setting": 100, "phase_current_imbalance_pct": 24,
                            "relay_state": "TRIPPED"},
}


def snapshot(scenario, target):
    now = datetime.now(timezone.utc)
    register = REGISTER_FIXTURES.get(scenario)
    shared = scenario == "rs485_bus_loss"
    nodes = [{"id": target, "unit_id": "0x03", "state": "responded" if register else "timeout"}]
    nodes.extend({"id": address, "unit_id": address, "state": "timeout" if shared else "responded"}
                 for address in ("0x01", "0x02"))
    for node in nodes:
        node["sample_at"] = now.isoformat()
    return {"source": "modbus-simulation", "captured_at": now.isoformat(), "freshness_seconds": 20,
            "function_code": READ_INPUT_REGISTERS, "nodes": nodes,
            "registers": [dict(register)] if register else []}


def fresh_rows(context, target):
    """Require a complete, consistent snapshot of this simulated segment."""
    try:
        captured = datetime.fromisoformat(context["captured_at"])
        nodes = context["nodes"]
        expected = {target: "0x03", "0x01": "0x01", "0x02": "0x02"}
        if len(nodes) != len(expected) or {n["id"]: n["unit_id"] for n in nodes} != expected:
            return {}
        if not all(timedelta(0) <= captured - datetime.fromisoformat(n["sample_at"]) <
                   timedelta(seconds=context["freshness_seconds"]) for n in nodes):
            return {}
        return {n["id"]: n["state"] for n in nodes}
    except (KeyError, TypeError, ValueError):
        return {}


def matches(entry, context, target):
    states = fresh_rows(context, target)
    if not states or context.get("function_code") != READ_INPUT_REGISTERS:
        return False
    if entry["scope"] == "single":
        return states[target] == "timeout" and all(states[key] == "responded" for key in ("0x01", "0x02"))
    if entry["scope"] == "shared":
        return all(state == "timeout" for state in states.values())
    return states[target] == "responded" and any(
        row.get("address") == entry["register"] and row.get("unit") == entry["unit"]
        and row.get("setting") == entry["setting"] and type(row.get("value")) in (int, float)
        and row["value"] > entry["setting"] for row in context.get("registers", [])
    )


def metric_text(context):
    if context["registers"]:
        row = context["registers"][0]
        text = (f'模拟 Reg {row["address"]} {row["name"]}={row["value"]} {row["unit"]}，'
                f'定值 {row["setting"]} {row["unit"]}，状态 {row["relay_state"]}。')
        if "neutral_ground_resistance_ohm" in row:
            return text + f' 中性点接地电阻 {row["neutral_ground_resistance_ohm"]} Ω。'
        return text + f' 三相电流不平衡度 {row["phase_current_imbalance_pct"]}%。'
    replies = sum(n["state"] == "responded" for n in context["nodes"])
    return f'模拟轮询功能码 0x04，{len(context["nodes"])} 个从站中 {replies} 个应答。'
