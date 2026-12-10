"""Optional local advisory for ambiguous knowledge-base triage."""
import json
import math
import os
from http.client import HTTPConnection, HTTPException
from urllib.parse import urlsplit

LIMIT = 16 * 1024


def fetch_answers(endpoint, state, questions):
    """Call the configured loopback endpoint directly, with bounded I/O."""
    parts = urlsplit(endpoint)
    if (parts.scheme != "http" or parts.hostname not in {"127.0.0.1", "::1", "localhost"}
            or parts.username is not None or parts.password is not None or parts.query
            or parts.fragment or parts.path != "/v1/systemone"):
        raise ValueError("Expected a loopback http:// endpoint ending in /v1/systemone")
    request = {"model": "smollm2-135m-q4", "state": state, "questions": questions}
    conn = HTTPConnection(parts.hostname, parts.port, timeout=1.5)
    try:
        conn.request("POST", parts.path, json.dumps(request).encode(), {"Content-Type": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError(f"System One returned HTTP {response.status}")
        data = response.read(LIMIT + 1)
        if len(data) > LIMIT:
            raise ValueError("System One response too large")
        result = json.loads(data)
        if not isinstance(result, dict) or not isinstance(result.get("answers"), dict):
            raise ValueError("Missing System One answers")
        return result["answers"]
    finally:
        conn.close()


def probability(value):
    if type(value) not in (int, float) or not 0 <= value <= 1:
        raise ValueError("Expected probability in [0, 1]")
    return value


def yes_probability(answer):
    if not isinstance(answer, dict) or answer.get("type") != "noul":
        raise ValueError("Expected noul answer")
    return probability(answer["noul"])


QUESTIONS = {
    "severity": {"type": "score", "instructions": "Rate urgency of this diagnostic.",
                 "criteria": ["Low urgency", "Needs investigation", "High urgency"]},
    "escalate": {"type": "noul", "instructions": "Does this case need further model-assisted investigation?"},
}


def pretriage(samples, result, context):
    endpoint = os.getenv("EDGEPULSE_SYSTEMONE_URL")
    if not endpoint:
        return None
    # The caller keeps its existing evidence. Only bounded aggregate features leave this process.
    features = {"abnormal_heartbeats": len(samples), "distinct_fault_codes": len({s["code"] for s in samples}),
                "triage": result["triage_mode"], "candidates": len(result["kb_hits"]),
                "missing_evidence_items": len(result["missing_evidence"]), "group_size": len(context["nodes"])}
    try:
        answers = fetch_answers(endpoint, json.dumps(features), QUESTIONS)
        escalate = yes_probability(answers["escalate"])
        score = answers["severity"]
        if not isinstance(score, dict) or score.get("type") != "score":
            raise ValueError("Expected severity score")
        distribution = score["probabilities"]
        if not isinstance(distribution, dict) or set(distribution) != {"0", "1", "2"}:
            raise ValueError("Invalid severity distribution")
        p = [probability(distribution[str(i)]) for i in range(3)]
        expected = sum(i * v for i, v in enumerate(p))
        if (not math.isclose(sum(p), 1, abs_tol=1e-5)
                or not math.isclose(probability(score["confidence"]), max(p), abs_tol=1e-5)
                or type(score["score"]) not in (int, float)
                or not math.isclose(score["score"], expected, abs_tol=1e-5)):
            raise ValueError("Inconsistent severity score")
        return {"severity": expected, "escalate_probability": escalate,
                "skip_optional_model": p[0] >= 0.8 and escalate <= 0.2}
    except (ValueError, TypeError, KeyError, HTTPException, OSError, RecursionError, OverflowError):
        return None

