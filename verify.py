"""Local HTTP acceptance checks. Run with python verify.py."""

from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
import unittest
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

from app import EdgePulseServer, Handler
from edgepulse import knowledge, modbus_sim, storage
from edgepulse.diagnosis import diagnose, new_run, verify_citations
from edgepulse.host_alerts import HostAlerts
from edgepulse.model import OllamaModel, Suggestion, TRIAGE_FORMAT
from edgepulse.mqtt_input import MQTTWatch, parse_heartbeat
from edgepulse.runtime import RollingBudget
from edgepulse.storage import init_db
from edgepulse.telemetry import cpu_percent
from eval import evaluate


class QuietHandler(Handler):
    def log_message(self, format, *args):
        pass


class ControlledModel:
    def __init__(self):
        self.called = Event()
        self.release = Event()
        self.citations = ["MET-01", "LOG-01", "DOC-01"]

    def suggest(self, evidence):
        self.called.set()
        if not self.release.wait(timeout=5):
            raise TimeoutError
        return Suggestion("检查连通性，当前根因未确认。", self.citations, 72)


class EdgePulseChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.db_path = Path(folder.name) / "verify.sqlite3"
        cls.model = ControlledModel()
        cls.server = EdgePulseServer(("127.0.0.1", 0), cls.db_path, handler=QuietHandler, model=cls.model)
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"
        cls.addClassCleanup(cls.server.server_close)
        cls.thread = Thread(target=cls.server.serve_forever)
        cls.thread.start()
        cls.addClassCleanup(cls.thread.join)
        cls.addClassCleanup(cls.server.shutdown)

    def request(self, path, body=None, headers=None):
        request = Request(self.base + path, headers=headers or {})
        if body is not None:
            request.data = json.dumps(body).encode()
            request.add_header("Content-Type", "application/json")
        try:
            response = urlopen(request, timeout=5)
        except HTTPError as error:
            response = error
        with response:
            return response.code, response.headers.get_content_type(), response.read().decode("utf-8")

    def read_json(self, path, body=None, expected=200):
        status, content_type, payload = self.request(path, body)
        self.assertEqual((status, content_type), (expected, "application/json"))
        return json.loads(payload)

    def inject(self, scenario):
        run = self.read_json("/api/faults/inject", {"scenario": scenario}, expected=201)
        return "/api/runs/" + run["id"]

    def test_mqtt_trace_citations_and_approval(self):
        path = self.inject("mqtt_timeout")
        case = self.read_json(path)
        self.assertEqual([sample["streak"] for sample in case["samples"]], [0, 1, 2, 3])
        self.assertEqual(case["status"], "pending")
        self.assertEqual(case["report"]["citations"], ["MET-01", "LOG-01", "DOC-01"])
        self.assertTrue(verify_citations(case["report"]["citations"], case["evidence"]))
        self.assertFalse(verify_citations(["MET-01", "LOG-01", "DOC-99"], case["evidence"]))
        status, content_type, stream = self.request(path + "/stream")
        self.assertEqual((status, content_type), (200, "text/event-stream"))
        events = []
        for frame in stream.strip().split("\n\n"):
            event, data = frame.splitlines()
            events.append((event.removeprefix("event: "), json.loads(data.removeprefix("data: "))))
        self.assertEqual(events, [("step", step) for step in case["trace"]] + [("done", {"id": case["id"]})])
        approved = self.read_json(path + "/decision", {"decision": "approve"})
        self.assertEqual((approved["status"], approved["simulation_state"]), ("approved", "healthy"))
        self.assertEqual(approved["samples"], case["samples"])
        self.assertEqual(approved, self.read_json(path))
        self.assertEqual(approved, self.read_json(path + "/decision", {"decision": "approve"}))
        self.read_json(path + "/decision", {"decision": "reject"}, expected=409)

    def test_unknown_refuses_and_healthy_does_not_diagnose(self):
        path = self.inject("unknown")
        unknown = self.read_json(path)
        self.assertTrue(unknown["alert"])
        self.assertEqual(unknown["status"], "insufficient")
        self.assertEqual(unknown["report"]["citations"], ["MET-01", "LOG-01"])
        self.read_json(path + "/decision", {"decision": "approve"}, expected=409)
        healthy = self.read_json(self.inject("healthy"))
        self.assertFalse(healthy["alert"])
        self.assertEqual(healthy["status"], "healthy")
        self.assertEqual([step["stage"] for step in healthy["trace"]], ["遥测", "规则", "归档"])

    def test_rejection_keeps_alert(self):
        path = self.inject("mqtt_timeout")
        rejected = self.read_json(path + "/decision", {"decision": "reject"})
        self.assertEqual((rejected["status"], rejected["simulation_state"]), ("rejected", "alert"))
        self.assertEqual(rejected, self.read_json(path))

    def test_concurrent_opposite_decisions(self):
        path = self.inject("mqtt_timeout")
        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(
                lambda decision: self.request(path + "/decision", {"decision": decision})[0],
                ["approve", "reject"],
            ))
        self.assertEqual(sorted(replies), [200, 409])
        self.assertEqual(sum(step["stage"] == "审批结果" for step in self.read_json(path)["trace"]), 1)

    def test_pages_and_invalid_requests(self):
        for path, title in [("/", "网关排错演练"), ("/tutorial.html", "交互教程")]:
            status, content_type, body = self.request(path)
            self.assertEqual((status, content_type), (200, "text/html"))
            self.assertIn(title, body)
        self.read_json("/api/faults/inject", {"scenario": []}, expected=400)
        self.read_json("/api/runs/" + "0" * 32, expected=404)

    def test_live_stream_arrives_before_the_model_finishes(self):
        self.model.called.clear()
        self.model.release.clear()
        self.model.citations = ["MET-01", "LOG-01", "DOC-01"]
        run = self.read_json("/api/runs", {
            "scenario": "mqtt_timeout", "node": "gateway-03", "use_model": True,
        }, expected=202)
        path = "/api/runs/" + run["id"]
        try:
            self.assertTrue(self.model.called.wait(timeout=3))
            with urlopen(self.base + path + "/stream", timeout=5) as response:
                self.assertEqual(response.headers.get_content_type(), "text/event-stream")
                self.assertEqual(response.readline(), b"id: 1\n")
                self.assertEqual(response.readline(), b"event: step\n")
                self.assertIn("遥测", response.readline().decode())
                self.assertEqual(self.read_json(path)["status"], "running")
                self.model.release.set()
                stream = response.read().decode()
            self.assertIn("event: done", stream)
        finally:
            self.model.release.set()
        case = self.read_json(path)
        self.assertEqual(case["model_result"], "accepted")
        self.assertEqual(case["tokens"], 72)
        self.assertEqual(case["node"], "gateway-03")
        remainder = self.request(path + "/stream", headers={"Last-Event-ID": "3"})[2]
        self.assertTrue(remainder.startswith("id: 4\n"))
        self.assertNotIn("id: 3\n", remainder)

    def test_model_bad_citations_fall_back_without_removing_rule_report(self):
        self.model.citations = ["MET-01", "LOG-01", "DOC-99"]
        self.model.release.set()
        run = self.read_json("/api/runs", {
            "scenario": "mqtt_timeout", "node": "gateway-04", "use_model": True,
        }, expected=202)
        path = "/api/runs/" + run["id"]
        self.assertIn("event: done", self.request(path + "/stream")[2])
        case = self.read_json(path)
        self.assertEqual(case["engine"], "rules")
        self.assertEqual(case["model_result"], "invalid_citations")
        self.assertNotIn("model_suggestion", case)
        self.assertEqual(case["report"]["citations"], ["MET-01", "LOG-01", "DOC-01"])

    def test_history_fleet_and_stale_approval(self):
        def submit(scenario):
            run = self.read_json("/api/runs", {
                "scenario": scenario, "node": "gateway-05",
            }, expected=202)
            path = "/api/runs/" + run["id"]
            self.assertIn("event: done", self.request(path + "/stream")[2])
            return path, self.read_json(path)

        old_path, old = submit("mqtt_timeout")
        new_path, new = submit("dns_failure")
        self.assertEqual(new["report"]["citations"][-1], "DOC-05")
        self.read_json(old_path + "/decision", {"decision": "approve"}, expected=409)
        latest = self.read_json("/api/runs?status=pending&limit=1")
        self.assertEqual(latest["items"][0]["id"], new["id"])
        previous = self.read_json(f'/api/runs?status=pending&limit=1&before={latest["next_before"]}')
        self.assertEqual(previous["items"][0]["id"], old["id"])
        self.assertEqual(len(self.read_json("/api/nodes")["items"]), 5)
        recovered = self.read_json(new_path + "/decision", {"decision": "approve", "note": "  复核通过  "})
        self.assertEqual(recovered["approval"]["note"], "复核通过")
        node = self.read_json("/api/nodes")["items"][-1]
        self.assertEqual((node["run_id"], node["state"]), (new["id"], "healthy"))

    def test_telemetry_runbook_and_evaluation_routes(self):
        metrics = self.read_json("/api/telemetry/host")
        self.assertEqual(metrics["scope"], "runtime-environment")
        self.assertTrue(metrics["samples"])
        self.assertIn("memory_pct", metrics["samples"][-1])
        self.assertEqual(cpu_percent((100, 80), 200, 100), 80.0)
        self.assertEqual(self.read_json("/api/runbooks?q=NXDOMAIN")["items"][0]["id"], "DOC-05")
        self.assertEqual(self.read_json("/api/runbooks?q=unrelated")["items"], [])
        report = evaluate()
        self.assertEqual((report["pass_count"], report["case_count"]), (50, 50))
        storage.save_evaluation(self.db_path, report)
        self.assertEqual(self.read_json("/api/evaluation")["latest"]["id"], report["id"])
        self.assertEqual(self.read_json("/api/telemetry/mqtt"), {"enabled": False})
        self.assertTrue(self.read_json("/healthz")["ready"])

    def test_write_token_and_browser_origin(self):
        token = "verify-only-access-token"
        self.server.write_token = token
        try:
            path = "/api/faults/inject"
            body = {"scenario": "healthy", "node": "gateway-02"}
            self.assertEqual(self.request(path, body)[0], 401)
            auth = {"Authorization": "Bearer " + token}
            self.assertEqual(self.request(path, body, {**auth, "Origin": "https://unrelated.invalid"})[0], 403)
            self.assertEqual(self.request(path, body, {**auth, "Origin": self.base})[0], 201)
            self.assertEqual(self.request("/", headers={"Host": "unrelated.invalid"})[0], 421)
        finally:
            self.server.write_token = ""

    def test_incomplete_run_recovery_preserves_trace(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "restart.sqlite3"
            init_db(path)
            running = new_run("mqtt_timeout", "gateway-02")
            queued = new_run("healthy", "gateway-03")
            storage.enqueue(path, running, 2)
            storage.enqueue(path, queued, 2)
            with self.assertRaises(storage.Saturated):
                storage.enqueue(path, new_run("unknown"), 2)
            self.assertEqual(storage.claim_next(path)["id"], running["id"])
            storage.append_trace(path, running["id"], {"stage": "测试", "detail": "已提交", "elapsed_ms": 1})
            storage.recover_interrupted(path)
            case = storage.incident(path, running["id"])
            self.assertEqual(case["status"], "interrupted")
            self.assertEqual([event["stage"] for event in case["trace"]], ["测试", "诊断中断"])
            self.assertEqual(storage.claim_next(path)["id"], queued["id"])

    def test_host_alert_threshold_dedup_and_hysteresis(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "runtime.sqlite3"
            init_db(path)
            monitor = HostAlerts(path)

            def memory(watcher, value):
                watcher.observe({"at": "2026-01-01T00:00:00+00:00", "cpu_pct": 5,
                                 "memory_pct": value, "disk_pct": 20})

            for value in (91, 94, None, 92, 90):
                memory(monitor, value)
            self.assertEqual(storage.open_host_alerts(path), [])
            memory(monitor, 93)
            alert = storage.open_host_alerts(path)[0]
            reference = alert["run_id"]
            case = storage.incident(path, reference)
            self.assertEqual((case["status"], case["source"]), ("observed", "runtime-host"))
            self.assertEqual(case["report"]["citations"], ["MET-01", "HOST-02"])
            self.assertEqual(storage.decide(path, reference, "approve")[0], 409)
            monitor = HostAlerts(path)
            for value in (90, 97, 84, 84, 85, 84, 84):
                memory(monitor, value)
            self.assertEqual(storage.open_host_alerts(path)[0]["run_id"], reference)
            memory(monitor, 84)
            self.assertEqual(storage.open_host_alerts(path), [])
            self.assertEqual(storage.incident(path, reference)["status"], "resolved")
            self.assertEqual(len(storage.incident_history(path)["items"]), 1)

    def test_database_single_owner_and_model_budget(self):
        with self.assertRaisesRegex(RuntimeError, "SQLite"):
            EdgePulseServer(("127.0.0.1", 0), self.db_path, handler=QuietHandler)
        with self.assertRaises(OSError):
            EdgePulseServer(("127.0.0.1", self.server.server_port), self.db_path, handler=QuietHandler)
        clock = iter([0, 1, 59, 60, 61])
        budget = RollingBudget(2, clock=lambda: next(clock))
        self.assertEqual([budget.take() for _ in range(5)], [True, True, False, True, True])

    def test_mqtt_retention_duplicates_staleness_and_recovery(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "broker.sqlite3"
            init_db(path)
            now = [0]
            watch = MQTTWatch(path, "edgepulse/lab", origin="broker-one", clock=lambda: now[0])
            watch.network_state("subscribed")
            topic = "edgepulse/lab/gateway-02/heartbeat"

            def publish(identifier, code, retained=False):
                payload = json.dumps({"event_id": f"{identifier:032x}", "code": code}).encode()
                watch.ingest(topic, payload, retained=retained)

            for identifier in range(3):
                publish(identifier, "MQTT_TIMEOUT", retained=True)
            self.assertEqual(watch.snapshot()["nodes"][1]["state"], "unsampled")
            watch.ingest(topic, b'{"code": "wrong format"}')
            self.assertEqual(watch.snapshot()["ignored"], 1)
            publish(1, "MQTT_TIMEOUT")
            publish(1, "MQTT_TIMEOUT")
            publish(2, "MQTT_TIMEOUT")
            self.assertEqual(watch.snapshot()["nodes"][1]["state"], "degraded")
            now[0] = 21
            self.assertEqual(watch.snapshot()["nodes"][1]["state"], "stale")
            publish(3, "MQTT_TIMEOUT")
            publish(4, "MQTT_TIMEOUT")
            self.assertEqual(storage.incident_history(path)["items"], [])
            publish(5, "MQTT_TIMEOUT")
            node = watch.snapshot()["nodes"][1]
            self.assertEqual(node["state"], "alert")
            case = storage.incident(path, node["run_id"])
            self.assertEqual((case["status"], case["source"]), ("observed", "mqtt"))
            self.assertEqual(case["report"]["citations"][-1], "DOC-01")
            self.assertTrue(all(sample["at"] for sample in case["samples"]))
            self.assertEqual(storage.decide(path, case["id"], "approve")[0], 409)
            isolated = MQTTWatch(path, "edgepulse/lab", origin="another-broker").snapshot()
            self.assertIsNone(isolated["nodes"][1]["run_id"])
            for identifier in (6, 7, 8):
                publish(identifier, "OK")
            self.assertEqual(watch.snapshot()["nodes"][1]["state"], "healthy")
            self.assertEqual(storage.incident(path, case["id"])["status"], "resolved")

    def triage_run(self, scenario, use_model=False):
        result = self.read_json("/api/runs", {"scenario": scenario, "triage_version": 2,
                                              "use_model": use_model}, expected=202)
        path = "/api/runs/" + result["id"]
        self.assertIn("event: done", self.request(path + "/stream")[2])
        return path, self.read_json(path)

    def test_modbus_register_search_and_protection_snapshots(self):
        for query, entry in (("0x0402", "KB-09"), ("0x0410", "KB-10"),
                             ("零序", "KB-09"), ("热容", "KB-10")):
            hits = self.read_json("/api/knowledge?q=" + quote(query))["items"]
            self.assertEqual([row["id"] for row in hits], [entry])
        for scenario, address, value, extra_key, extra_value, entry in (
            ("ner_ground_fault", "0x0402", 420, "neutral_ground_resistance_ohm", 18, "KB-09"),
            ("motor_overload_trip", "0x0410", 108, "phase_current_imbalance_pct", 24, "KB-10"),
        ):
            _, case = self.triage_run(scenario)
            reg = case["context"]["registers"][0]
            self.assertEqual((reg["address"], reg["value"], reg[extra_key]), (address, value, extra_value))
            self.assertEqual(case["context"]["function_code"], "0x04")
            self.assertEqual((case["status"], case["report"]["citations"][-1]), ("pending", entry))
            self.assertIn(address, case["evidence"][0]["text"])
            reg["value"] = reg["setting"]
            result = storage.review_knowledge(self.db_path, case["samples"][-3:], case["context"], case["node"])
            self.assertEqual(result["triage_mode"], "fallback")

    def test_modbus_context_and_approval_boundary(self):
        path, single = self.triage_run("single_relay_crc_timeout")
        self.assertEqual((single["status"], single["report"]["citations"][-1]), ("pending", "KB-11"))
        self.assertEqual(single["simulation_state"], "alert")
        self.read_json(path + "/decision", {"decision": "approve"}, expected=409)
        approved = self.read_json(path + "/decision", {
            "decision": "approve", "reviewed_evidence": list(modbus_sim.REVIEW_EVIDENCE),
        })
        self.assertEqual(approved["simulation_state"], "healthy")
        self.assertEqual(approved["approval"]["reviewed_evidence"], list(modbus_sim.REVIEW_EVIDENCE))
        bus_path, shared = self.triage_run("rs485_bus_loss")
        self.assertEqual((shared["status"], shared["report"]["citations"][-1]), ("observed", "KB-12"))
        self.assertEqual(single["evidence"][1], shared["evidence"][1])
        self.read_json(bus_path + "/decision", {
            "decision": "approve", "reviewed_evidence": list(modbus_sim.REVIEW_EVIDENCE),
        }, expected=409)
        context = shared["context"]
        context["nodes"][1]["sample_at"] = "2000-01-01T00:00:00+00:00"
        result = storage.review_knowledge(self.db_path, shared["samples"][-3:], context, shared["node"])
        self.assertEqual(result["triage_mode"], "fallback")
        stale_path, _ = self.triage_run("single_relay_crc_timeout")
        self.triage_run("rs485_bus_loss")
        self.read_json(stale_path + "/decision", {
            "decision": "approve", "reviewed_evidence": list(modbus_sim.REVIEW_EVIDENCE),
        }, expected=409)

    def test_triage_known_and_similar_routes(self):
        self.model.called.clear()
        path, case = self.triage_run("mqtt_timeout")
        self.assertEqual((case["triage_mode"], case["status"], case["tokens"]), ("exact", "pending", 0))
        self.assertFalse(self.model.called.is_set())
        hit = case["kb_hits"][0]
        self.assertEqual((hit["id"], hit["version"]), ("DOC-01", 1))
        self.assertTrue(hit["check_steps"] and hit["recovery_criteria"])
        self.assertIn("CTX-01", case["report"]["citations"])
        self.read_json(path + "/decision", {"decision": "approve"})
        path, similar = self.triage_run("similar_mqtt")
        self.assertEqual(similar["triage_mode"], "similar")
        self.assertEqual(similar["kb_hits"][0]["matched_features"], ["keepalive", "pingresp"])
        self.assertNotIn("DOC-01", similar["report"]["citations"])
        self.read_json(path + "/decision", {"decision": "approve"}, expected=409)

    def test_triage_model_http_acceptance_and_safe_fallbacks(self):
        requests = []
        release = Event()

        class MockOllama(BaseHTTPRequestHandler):
            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                data = json.loads(payload["messages"][1]["content"])
                requests.append((self.path, payload["format"], data))
                answer = {
                    "confirmed_facts": data["allowed_facts"],
                    "hypotheses": [{"kb_id": "novel", "statement": "可能是间歇性链路抖动。",
                                    "verify_step": "peers"}],
                    "next_readonly_check": "logs",
                    "citations": ["MET-01", "LOG-01", "CTX-01"],
                }
                case = mock.case
                if case == "rank_candidates":
                    answer["hypotheses"][0]["kb_id"] = data["candidates"][0]["id"]
                    answer["citations"].append(data["candidates"][0]["id"])
                elif case == "fake_context":
                    answer["hypotheses"][0]["statement"] = "可能关联 CTX-99。"
                elif case == "fake_knowledge":
                    answer["hypotheses"][0]["kb_id"] = "KB-99"
                    answer["citations"].append("KB-99")
                elif case == "knowledge_as_fact":
                    answer["confirmed_facts"] = ["MET-01 表明 KB-07 已确认。"]
                elif case == "invented_fact":
                    answer["confirmed_facts"] = ["MET-01：观测到 99 次连续异常。"]
                elif case == "unsafe_check":
                    answer["next_readonly_check"] = "systemctl restart mosquitto"
                elif case == "unsafe_hypothesis":
                    answer["hypotheses"][0]["statement"] = "立即重启服务。"
                elif case == "timeout":
                    release.wait(timeout=5)
                    return
                content = "{" if case == "bad_json" else json.dumps(answer)
                reply = json.dumps({"done": True, "message": {"content": content},
                                    "prompt_eval_count": 15, "eval_count": 8}).encode()
                self.send_response(200)
                self.end_headers()
                self.wfile.write(reply)

            def log_message(self, format, *args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), MockOllama) as mock:
            thread = Thread(target=mock.serve_forever)
            worker = self.server.worker
            original_model, original_budget = worker.model, worker.take_model_slot
            worker.model = OllamaModel(f"http://127.0.0.1:{mock.server_port}", "local-mock", timeout=0.5)
            worker.take_model_slot = RollingBudget(12).take
            mock.case = "valid"
            thread.start()
            try:
                for scenario in ("mqtt_timeout", "single_gateway_offline", "similar_mqtt", "healthy"):
                    _, case = self.triage_run(scenario, use_model=True)
                    self.assertEqual(case["tokens"], 0)
                    self.assertNotIn("model_result", case)
                self.assertEqual(requests, [])
                path, accepted = self.triage_run("unknown", use_model=True)
                self.assertEqual((accepted["triage_mode"], accepted["status"]), ("fallback", "insufficient"))
                self.assertEqual((accepted["model_result"], accepted["tokens"]), ("accepted", 23))
                self.assertEqual(accepted["hypotheses"][0]["kb_id"], "novel")
                self.assertIn("查看", accepted["next_readonly_check"])
                self.assertEqual(requests[0][:2], ("/api/chat", TRIAGE_FORMAT))
                self.read_json(path + "/decision", {"decision": "approve"}, expected=409)
                outcomes = {
                    "fake_context": "invalid_citations", "fake_knowledge": "invalid_citations",
                    "knowledge_as_fact": "invalid_citations", "invented_fact": "invalid_output",
                    "unsafe_check": "invalid_output", "unsafe_hypothesis": "invalid_output",
                    "bad_json": "unavailable", "timeout": "unavailable",
                }
                for mock.case, expected in outcomes.items():
                    with self.subTest(mock_case=mock.case):
                        _, case = self.triage_run("unknown", use_model=True)
                        self.assertEqual(case["model_result"], expected)
                        self.assertEqual(case["report"], accepted["report"])
                        self.assertEqual(case["confirmed_facts"], accepted["confirmed_facts"])
                        self.assertEqual(case["hypotheses"], [])
                        self.assertNotIn("next_readonly_check", case)
                mock.case = "rank_candidates"
                context = knowledge.simulation_context("unknown", "gateway-01")

                def review(samples):
                    return storage.review_knowledge(self.db_path, samples, context, "gateway-01"), context

                run = {**new_run("unknown"), "use_model": True}
                samples = [("UNKNOWN", "PINGRESP keepalive unauthorized")] * 3
                similar = diagnose("unknown", run=run, raw_samples=samples, review=review, model=worker.model)
                self.assertEqual(similar["triage_mode"], "similar")
                self.assertGreater(len(similar["kb_hits"]), 1)
                self.assertEqual(similar["model_result"], "accepted")
                self.assertEqual(similar["hypotheses"][0]["kb_id"], "DOC-01")
                count = len(requests)
                worker.take_model_slot = lambda: False
                _, case = self.triage_run("unknown", use_model=True)
                self.assertEqual(case["model_result"], "rate_limited")
                self.assertEqual(len(requests), count)
            finally:
                worker.model, worker.take_model_slot = original_model, original_budget
                release.set()
                mock.shutdown()
                thread.join()

    def test_triage_scope_requires_observed_context(self):
        _, single = self.triage_run("single_gateway_offline")
        _, shared = self.triage_run("broker_disconnect")
        _, missing = self.triage_run("heartbeat_context_missing")
        self.assertEqual(single["kb_hits"][0]["id"], "KB-07")
        self.assertEqual(shared["kb_hits"][0]["id"], "KB-08")
        self.assertEqual(single["context"]["subscription"], "subscribed")
        self.assertEqual(sum(node["state"] == "stale" for node in single["context"]["nodes"]), 1)
        self.assertTrue(shared["context"]["last_disconnect_at"])
        self.assertEqual(shared["status"], "observed")
        self.assertEqual(missing["triage_mode"], "fallback")
        self.assertEqual(missing["context"]["nodes"], [])
        self.assertTrue(missing["missing_evidence"])
        stale_context = {**shared["context"], "last_disconnect_at": "2000-01-01T00:00:00+00:00"}
        self.assertIsNone(knowledge.context_signals(stale_context, "gateway-01"))

    def test_triage_distractors_aliases_and_fts(self):
        _, case = self.triage_run("near_timeout")
        self.assertEqual((case["triage_mode"], case["kb_hits"]), ("fallback", []))
        items = self.read_json("/api/knowledge?q=%E8%B6%85%E6%97%B6")["items"]
        self.assertIn("DOC-01", {item["id"] for item in items})
        context = knowledge.simulation_context("unknown", "gateway-01")
        with storage.database(self.db_path) as conn:
            for message in ("unauthorized 认证", "pingresp keepalive connack unauthorized", "subpingresp keepalive"):
                outcome = knowledge.triage(conn, [{"code": "UNKNOWN", "message": message}], context, "gateway-01")
                self.assertEqual(outcome["triage_mode"], "fallback", message)

    def test_triage_version_snapshot_survives_reindex(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "knowledge.sqlite3"
            init_db(path)
            context = knowledge.simulation_context("mqtt_timeout", "gateway-01")

            def review(samples):
                return storage.review_knowledge(path, samples, context, "gateway-01"), context

            old = diagnose("mqtt_timeout", review=review)
            storage.store_existing(path, old)
            with storage.write_transaction(path) as conn:
                first = knowledge.search(conn, "DOC-01")[0]
                evolved = {**first, "version": 2, "check_steps": ["复核新证据。"]}
                conn.execute("INSERT INTO kb_entries VALUES (?, ?, ?, ?)",
                             ("DOC-01", 2, evolved["source"], storage.encode(evolved)))
                conn.execute("UPDATE kb_active SET version=2 WHERE entry_id='DOC-01'")
            init_db(path)
            recent = diagnose("mqtt_timeout", review=review)
            self.assertEqual(recent["kb_hits"][0]["version"], 2)
            self.assertEqual(recent["kb_hits"][0]["check_steps"], ["复核新证据。"])
            self.assertEqual(storage.incident(path, old["id"])["kb_hits"], old["kb_hits"])

    def test_mqtt_optional_detail(self):
        body = {"code": "UNKNOWN", "event_id": "a" * 32}
        self.assertEqual(parse_heartbeat(storage.encode(body))[2], "")
        self.assertEqual(parse_heartbeat(storage.encode({**body, "detail": "等待 PINGRESP"}))[2], "等待 PINGRESP")
        for value in ("x" * 161, "命令\n下一行", 3):
            with self.assertRaises(ValueError):
                parse_heartbeat(storage.encode({**body, "detail": value}))


if __name__ == "__main__":
    unittest.main(verbosity=2)
