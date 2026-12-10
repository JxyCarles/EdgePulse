"""Deterministic workflow independent of HTTP, storage and background threads."""

from datetime import datetime, timezone
from http.client import HTTPException
import json
import re
from time import perf_counter
from uuid import uuid4

from . import modbus_sim
from .catalog import DEFAULT_NODE, SCENARIOS, find_runbook
from .model import READONLY_CHECKS, TRIAGE_FORMAT
from .systemone import pretriage


THRESHOLD = 3
ACTIVE_STATES = {"queued", "running"}
REFERENCE = re.compile(r"(?<![A-Z0-9])(?:MET|LOG|DOC|CTX|KB)-[0-9]+(?![A-Z0-9])", re.ASCII)
ACTION_TEXT = re.compile(
    r"重启|复位|重置|删除|覆盖|写入|下发|执行|关闭|旁路|凭据|密码|口令|密钥|令牌|"
    r"立即|请先|试着|应当|必须|请用|先用|尝试|"
    r"\b(?:sudo|systemctl|reboot|restart|reset|shutdown|write|exec|delete|remove|password|token|credential|run|curl|powershell|cmd|chmod|rm)\b",
    re.IGNORECASE | re.ASCII,
)


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def new_run(scenario, node=DEFAULT_NODE):
    return {
        "id": uuid4().hex, "created_at": timestamp(), "node": node,
        "scenario": scenario, "status": "queued", "trace": [], "evidence": [],
        "samples": [], "threshold": THRESHOLD, "alert": False, "tokens": 0,
        "report": {"title": "等待诊断", "detail": "诊断已加入队列。", "citations": []},
        "simulation_state": "healthy", "decision": None, "latency_ms": None,
        "source": "simulation", "engine": "rules",
    }


def verify_citations(citations, evidence):
    """Require unique citations that cover every required kind in this run."""
    evidence_by_id = {item["id"]: item for item in evidence}
    if len(set(citations)) != len(citations):
        return False
    return all(key in evidence_by_id for key in citations) and {
        evidence_by_id[key]["kind"] for key in citations
    } == {"指标", "日志", "手册"}


def log_line(sample):
    prefix = sample["at"] + " " if "at" in sample else ""
    return f'{prefix}#{sample["tick"]} {sample["code"]} {sample["message"]}'


def diagnose(scenario, node=DEFAULT_NODE, *, run=None, emit=None, raw_samples=None, model=None, review=None,
             take_model_slot=None):
    """Calculate incident evidence and publish each recorded step as it happens."""
    started = perf_counter()
    case = dict(new_run(scenario, node) if run is None else run)
    observed = case["source"] == "mqtt"
    samples = []
    trace = []

    def record(stage, detail):
        event = {"stage": stage, "detail": detail,
                 "elapsed_ms": round((perf_counter() - started) * 1000, 3)}
        trace.append(event)
        if emit is not None:
            emit(event)

    streak = 0
    codes = SCENARIOS[scenario].samples() if raw_samples is None else raw_samples
    for tick, (code, message, *at) in enumerate(codes, start=1):
        streak = 0 if code == "OK" else streak + 1
        sample = {"tick": tick, "code": code, "message": message, "streak": streak}
        if at:
            sample["at"] = at[0]
        samples.append(sample)
    telemetry = "通过 MQTT 收到" if observed else "生成"
    sample_label = "消息心跳" if observed else "模拟心跳"
    if scenario in modbus_sim.SCENARIO_IDS:
        sample_label = "模拟继电器采样"
    record("遥测", f"{node} {telemetry} {len(samples)} 条{sample_label}。")
    alert = streak >= THRESHOLD
    record("规则", f"连续异常 {streak} 次，阈值 {THRESHOLD} 次。")
    evidence = []
    if not alert:
        status = "healthy"
        report = {"title": "规则未触发",
                  "detail": "当前窗口未达到连续异常阈值。",
                  "citations": []}
        if streak == 0:
            report["title"] = "节点正常"
    elif review is not None:
        suffix = samples[-streak:]
        evidence = observation_evidence(streak, suffix)
        record("取证", f"读取{sample_label}指标 MET-01、日志 LOG-01 和上下文 CTX-01。")
        result, context = review(suffix)
        case.update(result, context=context)
        industrial = context.get("source") == "modbus-simulation"
        if industrial:
            case["industrial_simulation"] = True
            evidence[0].update(title="模拟继电器采样", text=modbus_sim.metric_text(context))
        context_title = "同轮从站与寄存器快照" if industrial else "同组节点与订阅快照"
        evidence.append({"id": "CTX-01", "kind": "上下文", "title": context_title,
                         "text": json.dumps(context, ensure_ascii=False, indent=2)})
        status, report = knowledge_report(result, evidence, observed, record)
        facts = [
            "MET-01：" + evidence[0]["text"],
            f"LOG-01：已采集 {len(suffix)} 条异常心跳日志。",
            f'CTX-01：上下文快照包含 {len(context["nodes"])} 个节点。',
        ]
        case.update(confirmed_facts=facts, hypotheses=[])
        if case.get("use_model") and (result["triage_mode"] == "fallback"
                                     or (result["triage_mode"] == "similar" and len(result["kb_hits"]) > 1)):
            assessment = pretriage(suffix, result, context)
            if assessment is not None:
                case["system_one"] = assessment
                record("System One", "已评估疑难分诊的紧急度及进一步分析需求。")
            if assessment and assessment["skip_optional_model"]:
                case.update(engine="knowledge+systemone", model_result="system_one_fast_path")
            else:
                case.update(suggest_triage(model, result, evidence, facts, context, record, take_model_slot))
    else:
        suffix = samples[-streak:]
        evidence = observation_evidence(streak, suffix)
        record("取证", f"读取{sample_label}指标 MET-01 和异常日志 LOG-01。")
        fault_codes = {sample["code"] for sample in suffix}
        document = find_runbook(suffix[-1]["code"]) if len(fault_codes) == 1 else None
        if document:
            evidence.append(document)
        record("检索", f'故障码命中手册 {document["id"]}。' if document else "当前故障码未确定唯一手册。")
        citations = [item["id"] for item in evidence]
        if verify_citations(citations, evidence):
            status = "observed" if observed else "pending"
            report = {"title": f'检测到 {document["title"].removesuffix("处置")}',
                      "detail": document["text"] + "当前报告提供排查线索，具体根因待确认。",
                      "citations": citations}
            record("核验", "指标、日志和手册编号均存在于本次证据中。")
            if observed:
                record("观察", "持续观察 MQTT 心跳，等待正常样本确认恢复。")
            else:
                if case.get("use_model"):
                    case.update(suggest_report(model, evidence, record))
                record("审批", "虚拟网关恢复等待人工决定。")
        else:
            status = "observed" if observed else "insufficient"
            report = {"title": "证据不足",
                      "detail": "观察到异常心跳。缺少可核验的对应手册，保留现场证据。",
                      "citations": citations}
            record("核验", "证据类别不齐，进入拒答分支。")
    record("归档", "生成诊断记录。")
    case.update(samples=samples, alert=alert, status=status, trace=trace,
                evidence=evidence, report=report, finished_at=timestamp(),
                simulation_state=None if observed else ("alert" if alert else "healthy"),
                latency_ms=trace[-1]["elapsed_ms"])
    return case


def observation_evidence(streak, suffix):
    return [
        {"id": "MET-01", "kind": "指标", "title": "连续异常心跳",
         "text": f"观测到 {streak} 次连续异常，告警阈值为 {THRESHOLD} 次。"},
        {"id": "LOG-01", "kind": "日志", "title": "连续异常原文",
         "text": "\n".join(map(log_line, suffix))},
    ]


def knowledge_report(result, evidence, observed, record):
    mode = result["triage_mode"]
    if mode == "exact":
        match = result["kb_hits"][0]
        detail = " ".join(match["check_steps"])
        evidence.append({"id": match["id"], "version": match["version"], "kind": "手册",
                         "title": match["title"], "text": detail})
        record("检索", f'精确命中 {match["id"]} v{match["version"]}。')
        if not verify_triage_citations(mode, {"citations": [item["id"] for item in evidence]},
                                       evidence, result["kb_hits"]):
            raise ValueError("Incomplete exact knowledge references")
        # Shared-link evidence narrows the scope. It does not select a recovery action.
        allows_recovery = match.get("simulated_recovery", match["scope"] is None)
        if not observed and allows_recovery:
            status = "pending"
            label = "模拟继电器" if match.get("simulated_recovery") else "虚拟网关"
            record("审批", f"{label}恢复等待人工决定。")
        else:
            status = "observed"
            record("观察", "保留现场证据及恢复判据。")
        title = "检测到 " + match["title"].removesuffix("处置")
        detail += " 当前报告提供排查线索，具体根因待确认。"
    else:
        status = "observed" if observed else "insufficient"
        title = "相似案例待核验" if mode == "similar" else "证据不足"
        detail = "记录保留现场证据。继续核查：" + "、".join(result["missing_evidence"]) + "。"
        record("检索", "列出相似候选，等待证据复核。" if mode == "similar" else "缺少可靠匹配，等待补充证据。")
    return status, {"title": title, "detail": detail, "citations": [item["id"] for item in evidence]}


def suggest_report(model, evidence, record):
    if model is None:
        record("模型回退", "模型不可用，保留已核验的规则报告。")
        return {"model_result": "unavailable"}
    record("模型摘要", "向已配置的模型提交本次模拟证据。")
    try:
        suggestion = model.suggest(evidence)
    except (OSError, ValueError, TypeError, HTTPException, RecursionError):
        record("模型回退", "模型超时、连接失败或返回格式无效，保留规则报告。")
        return {"model_result": "unavailable"}
    prose = (suggestion.summary + " " + suggestion.next_check).upper()
    mentioned = set(re.findall(r"(?<![A-Z0-9])(?:MET|LOG|DOC)-[0-9]+(?![A-Z0-9])", prose))
    if not verify_citations(suggestion.citations, evidence) or not mentioned.issubset(suggestion.citations):
        record("模型回退", "模型引用未通过核验，保留规则报告。")
        return {"model_result": "invalid_citations", "tokens": suggestion.tokens}
    record("模型核验", "模型摘要引用已核验，可与原文一并查看。")
    return {"model_result": "accepted", "engine": "rules+ollama", "tokens": suggestion.tokens,
            "model_suggestion": {"summary": suggestion.summary, "next_check": suggestion.next_check,
                                 "citations": suggestion.citations}}


def bounded_text(value, maximum):
    return isinstance(value, str) and 1 <= len(value) <= maximum and value.isprintable() and bool(value.strip())


def references(text):
    return set(REFERENCE.findall(text.upper()))


def verify_triage_citations(triage_mode, answer, evidence, kb_candidates):
    cited = set(answer["citations"])
    observed_ids = {item["id"] for item in evidence if item["kind"] in ("指标", "日志", "上下文")}
    candidate_ids = {item["id"] for item in kb_candidates}
    if triage_mode == "exact":
        return cited == {item["id"] for item in evidence} and bool(cited & candidate_ids)
    if not cited <= observed_ids | candidate_ids:
        return False
    for fact in answer["confirmed_facts"]:
        ids = references(fact)
        if not ids or not ids <= observed_ids & cited:
            return False
    for hypothesis in answer["hypotheses"]:
        kb_id = hypothesis["kb_id"]
        if kb_id != "novel" and kb_id not in candidate_ids & cited:
            return False
        if not references(hypothesis["statement"]) <= observed_ids | ({kb_id} & candidate_ids):
            return False
        if not references(hypothesis["statement"]) <= cited:
            return False
    return True


def validate_triage(answer, facts, evidence, result):
    if not isinstance(answer, dict) or set(answer) != set(TRIAGE_FORMAT["required"]):
        return "invalid_output"
    confirmed, hypotheses, next_check, citations = (
        answer[key] for key in ("confirmed_facts", "hypotheses", "next_readonly_check", "citations")
    )
    if (not isinstance(confirmed, list) or not 1 <= len(confirmed) <= 3
            or not all(bounded_text(item, 200) for item in confirmed)
            or len(set(confirmed)) != len(confirmed)
            or not isinstance(citations, list) or not 1 <= len(citations) <= 6
            or not all(bounded_text(item, 12) for item in citations)
            or len(set(citations)) != len(citations)
            or not isinstance(hypotheses, list) or len(hypotheses) > 3
            or not isinstance(next_check, str) or next_check not in READONLY_CHECKS):
        return "invalid_output"
    for hypothesis in hypotheses:
        if not isinstance(hypothesis, dict) or set(hypothesis) != {"kb_id", "statement", "verify_step"}:
            return "invalid_output"
        kb_id, statement, check = (hypothesis[key] for key in ("kb_id", "statement", "verify_step"))
        if (not isinstance(kb_id, str) or not re.fullmatch(r"novel|(?:KB|DOC)-[0-9]{1,9}", kb_id)
                or not bounded_text(statement, 160) or ACTION_TEXT.search(statement)
                or re.search(r'[=<>{}\x60\\\\/;|&$]', statement)
                or not isinstance(check, str) or check not in READONLY_CHECKS):
            return "invalid_output"
    if not verify_triage_citations(result["triage_mode"], answer, evidence, result["kb_hits"]):
        return "invalid_citations"
    if not set(confirmed) <= set(facts):
        return "invalid_output"
    return "accepted"


def suggest_triage(model, result, evidence, facts, context, record, take_model_slot):
    if model is None:
        record("模型回退", "模型未配置，保留观测证据及知识库报告。")
        return {"model_result": "unavailable"}
    if take_model_slot is not None and not take_model_slot():
        record("模型回退", "已达模型调用限额，保留观测证据及知识库报告。")
        return {"model_result": "rate_limited"}
    data = {
        "triage_mode": result["triage_mode"],
        "allowed_facts": facts,
        "log_excerpt": evidence[1]["text"][-1200:],
        "observation_context": context,
        "candidates": [{key: item[key] for key in ("id", "title", "discriminators")}
                       for item in result["kb_hits"]],
        "missing_evidence": result["missing_evidence"],
        "readonly_checks": READONLY_CHECKS,
    }
    record("模型分诊", "请求排序待验证假设及只读核查项。")
    try:
        answer, tokens = model.triage(data)
    except (OSError, ValueError, TypeError, HTTPException, RecursionError):
        record("模型回退", "模型超时、连接失败或返回格式无效，保留观测证据及知识库报告。")
        return {"model_result": "unavailable"}
    verdict = validate_triage(answer, facts, evidence, result)
    if verdict != "accepted":
        record("模型回退", "模型事实、引用或只读检查未通过核验，保留观测证据及知识库报告。")
        return {"model_result": verdict, "tokens": tokens}
    record("模型核验", "模型仅补充分诊假设与只读核查项，等待人工验证。")
    return {
        "engine": "knowledge+ollama", "model_result": verdict, "tokens": tokens,
        "hypotheses": [{**item, "verify_step": READONLY_CHECKS[item["verify_step"]]}
                       for item in answer["hypotheses"]],
        "next_readonly_check": READONLY_CHECKS[answer["next_readonly_check"]],
        "triage_citations": answer["citations"],
    }
