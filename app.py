"""HTTP entry point for EdgePulse. Run with Python 3.10+."""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import logging
import os
from pathlib import Path
import re
import signal
import socket
import sqlite3
from threading import BoundedSemaphore
from time import monotonic
from urllib.parse import parse_qs, urlsplit

from edgepulse import VERSION, knowledge, storage
from edgepulse.catalog import DEFAULT_NODE, FLEET, KNOWLEDGE_SCENARIOS, SCENARIOS, search_runbooks
from edgepulse.diagnosis import ACTIVE_STATES, diagnose, new_run
from edgepulse.host_alerts import HostAlerts, search_host_runbooks
from edgepulse.model import OllamaModel
from edgepulse.mqtt_input import MQTTSubscriber, MQTTWatch
from edgepulse.runtime import RollingBudget, ServiceLease, TraceNotifications
from edgepulse.storage import init_db
from edgepulse.telemetry import HostMonitor
from edgepulse.worker import DiagnosisWorker


ROOT = Path(__file__).resolve().parent
CASE_ROUTE = re.compile(r"/api/runs/([a-f0-9]{32})(/stream|/decision)?")
PAGES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/tutorial.html": ("tutorial.html", "text/html; charset=utf-8"),
    "/demo/": ("demo/index.html", "text/html; charset=utf-8"),
    "/demo/demo.css": ("demo/demo.css", "text/css; charset=utf-8"),
    "/demo/demo.js": ("demo/demo.js", "text/javascript; charset=utf-8"),
    "/demo/scene.js": ("demo/scene.js", "text/javascript; charset=utf-8"),
    "/demo/vendor/three.module.min.js": ("demo/vendor/three.module.min.js", "text/javascript; charset=utf-8"),
    "/edgepulse-course.html": ("edgepulse-course.html", "text/html; charset=utf-8"),
    "/dashboard.css": ("dashboard.css", "text/css; charset=utf-8"),
    "/dashboard.js": ("dashboard.js", "text/javascript; charset=utf-8"),
    "/favicon.ico": ("", "image/x-icon"),
}
RUN_STATES = ACTIVE_STATES | {
    "healthy", "pending", "insufficient", "approved", "rejected", "failed", "interrupted", "observed", "resolved",
}
LOGGER = logging.getLogger("edgepulse.http")


class Handler(BaseHTTPRequestHandler):
    server_version = "EdgePulse"
    sys_version = ""

    def setup(self):
        self.request.settimeout(10)
        super().setup()

    def log_message(self, message, *args):
        LOGGER.info("%s %s", self.client_address[0], message % args)

    def headers_for_response(self, status, content_type, size=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if size is not None:
            self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                         "style-src 'self' 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'")
        self.end_headers()

    def send_bytes(self, status, content_type, body):
        self.headers_for_response(status, content_type, len(body))
        if body:
            self.wfile.write(body)

    def send_json(self, status, payload):
        self.send_bytes(status, "application/json; charset=utf-8", storage.encode(payload).encode("utf-8"))

    def checked_path(self, *, mutation=False):
        try:
            url = urlsplit(self.path)
            if url.scheme or url.netloc or url.fragment or not url.path.startswith("/"):
                raise ValueError
            host = self.headers.get("Host", "").lower()
            authority = urlsplit("//" + host)
            if (authority.username or authority.path or authority.query or authority.fragment
                    or authority.hostname not in self.server.allowed_hosts):
                self.send_json(421, {"error": "该 Host 未配置"})
                return None
            origin = self.headers.get("Origin")
            if mutation and origin:
                parsed = urlsplit(origin)
                if parsed.scheme not in ("http", "https") or parsed.netloc.lower() != host:
                    self.send_json(403, {"error": "仅接受同源写入"})
                    return None
        except ValueError:
            self.send_json(400, {"error": "无效请求地址"})
            return None
        return url

    def do_GET(self):
        try:
            self.read_route()
        except (ConnectionError, TimeoutError):
            return
        except sqlite3.Error:
            LOGGER.exception("Storage read failed")
            self.send_json(503, {"error": "存储暂时不可用"})

    def read_route(self):
        url = self.checked_path()
        if url is None:
            return
        path = url.path
        if path in PAGES:
            filename, content_type = PAGES[path]
            body = (ROOT / filename).read_bytes() if filename else b""
            return self.send_bytes(200 if filename else 204, content_type, body)
        if path == "/healthz":
            ready = self.server.worker.thread.is_alive() and self.server.host_monitor.thread.is_alive()
            with storage.database(self.server.db_path) as connection:
                connection.execute("SELECT 1 FROM runs LIMIT 1").fetchone()
            return self.send_json(200 if ready else 503, {"ready": ready, "version": VERSION})
        if path == "/api/scenarios":
            return self.send_json(200, {"items": [scenario.public() for scenario in SCENARIOS.values()],
                                        "model_enabled": self.server.worker.model is not None,
                                        "write_token_required": bool(self.server.write_token),
                                        "mqtt_enabled": self.server.mqtt is not None})
        if path == "/api/nodes":
            return self.send_json(200, {"items": storage.fleet(self.server.db_path)})
        if path == "/api/telemetry/host":
            snapshot = self.server.host_monitor.snapshot()
            snapshot["open_alerts"] = storage.open_host_alerts(self.server.db_path)
            snapshot["watch_enabled"] = self.server.host_watch
            return self.send_json(200, snapshot)
        if path == "/api/telemetry/mqtt":
            subscriber = self.server.mqtt
            return self.send_json(200, subscriber.watch.snapshot() if subscriber else {"enabled": False})
        if path == "/api/evaluation":
            return self.send_json(200, {"latest": storage.latest_evaluation(self.server.db_path)})
        if path in ("/api/runbooks", "/api/knowledge"):
            try:
                query = parse_qs(url.query, max_num_fields=4).get("q", [""])[0]
                if len(query) > 100:
                    raise ValueError
            except ValueError:
                return self.send_json(400, {"error": "无效手册检索参数"})
            if path == "/api/knowledge":
                with storage.database(self.server.db_path) as connection:
                    return self.send_json(200, {"items": knowledge.search(connection, query)})
            return self.send_json(200, {"items": search_runbooks(query) + search_host_runbooks(query)})
        if path == "/api/runs":
            return self.list_runs(url.query)
        route = CASE_ROUTE.fullmatch(path)
        if not route or route[2] == "/decision":
            return self.send_json(404, {"error": "路径不存在"})
        case = storage.incident(self.server.db_path, route[1])
        if case is None:
            return self.send_json(404, {"error": "未找到诊断记录"})
        if route[2] != "/stream":
            return self.send_json(200, case)
        return self.stream_case(case)

    def list_runs(self, query_string):
        try:
            query = parse_qs(query_string, max_num_fields=8)
            limit = int(query.get("limit", ["20"])[0])
            before = int(query["before"][0]) if "before" in query else None
            status = query.get("status", [None])[0]
            if (not 1 <= limit <= 100 or (before is not None and not 1 <= before <= 2**63 - 1)
                    or (status is not None and status not in RUN_STATES)):
                raise ValueError
        except ValueError:
            return self.send_json(400, {"error": "无效历史记录筛选参数"})
        return self.send_json(200, storage.incident_history(self.server.db_path, limit, before, status))

    def stream_case(self, case):
        slots = self.server.stream_slots
        if not slots.acquire(blocking=False):
            return self.send_json(503, {"error": "事件流连接已满，请稍候重试"})
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            with self.server.trace_notifications.subscribe(case["id"]) as channel:
                self.stream_events(case, channel)
        except (ConnectionError, TimeoutError):
            return
        except sqlite3.Error:
            LOGGER.exception("Storage failed during SSE")
        finally:
            slots.release()

    def stream_events(self, case, channel):
        live = case.get("stream_mode") == "live"
        last_id = self.headers.get("Last-Event-ID", "") if live else ""
        sent = int(last_id) if re.fullmatch(r"[0-9]{1,6}", last_id) else 0
        observed = channel.snapshot()
        if live and case["status"] in ACTIVE_STATES:
            case = storage.incident(self.server.db_path, case["id"])
        sent = min(sent, len(case["trace"]))
        next_keepalive = monotonic() + 8
        while True:
            for number, step in enumerate(case["trace"][sent:], start=sent + 1):
                self.send_event("step", step, number if live else None)
                sent = number
            if not live or case["status"] not in ACTIVE_STATES:
                self.send_event("done", {"id": case["id"]})
                return
            remaining = next_keepalive - monotonic()
            if remaining <= 0:
                self.wfile.write(b": keepalive\n\n")
                self.wfile.flush()
                next_keepalive = monotonic() + 8
                remaining = 8
            observed, closed = channel.wait(observed, remaining)
            if closed:
                return
            case = storage.incident(self.server.db_path, case["id"])

    def send_event(self, event, payload, number=None):
        prefix = f"id: {number}\n" if number is not None else ""
        data = storage.encode(payload)
        self.wfile.write(f"{prefix}event: {event}\ndata: {data}\n\n".encode("utf-8"))
        self.wfile.flush()

    def do_POST(self):
        try:
            self.mutate()
        except (ConnectionError, TimeoutError):
            return
        except sqlite3.Error:
            LOGGER.exception("Storage write failed")
            self.send_json(503, {"error": "存储暂时不可用"})

    def mutate(self):
        url = self.checked_path(mutation=True)
        if url is None:
            return
        route = CASE_ROUTE.fullmatch(url.path)
        if url.path not in ("/api/faults/inject", "/api/runs") and (not route or route[2] != "/decision"):
            return self.send_json(404, {"error": "路径不存在"})
        secret = self.server.write_token
        supplied = self.headers.get("Authorization", "").encode("utf-8")
        if secret and not hmac.compare_digest(supplied, ("Bearer " + secret).encode("utf-8")):
            return self.send_json(401, {"error": "需要操作令牌"})
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if self.headers.get_content_type() != "application/json" or not 0 < size <= 4096:
                raise ValueError
            body = json.loads(self.rfile.read(size))
            if not isinstance(body, dict):
                raise ValueError
        except (ValueError, UnicodeError, TimeoutError, RecursionError):
            return self.send_json(400, {"error": "请提交有效 JSON 对象"})
        if route:
            decision = body.get("decision")
            note = body.get("note", "")
            if decision not in ("approve", "reject") or not isinstance(note, str) or len(note) > 240:
                return self.send_json(400, {"error": "审批值应为 approve 或 reject，备注最多 240 字符"})
            actor = "token-operator" if secret else "local-operator"
            return self.send_json(*storage.decide(self.server.db_path, route[1], decision, actor, note.strip(),
                                                  reviewed_evidence=body.get("reviewed_evidence")))
        scenario = body.get("scenario")
        node = body.get("node", DEFAULT_NODE)
        if not isinstance(scenario, str) or scenario not in SCENARIOS:
            return self.send_json(400, {"error": "未知演练场景"})
        if not isinstance(node, str) or node not in FLEET:
            return self.send_json(400, {"error": "未知虚拟网关"})
        triage_version = body.get("triage_version", 1)
        if type(triage_version) is not int or triage_version not in (1, 2):
            return self.send_json(400, {"error": "未知分诊版本"})
        if url.path == "/api/faults/inject" and triage_version == 2:
            return self.send_json(400, {"error": "知识库分诊使用 POST /api/runs"})
        if scenario in KNOWLEDGE_SCENARIOS and triage_version != 2:
            return self.send_json(400, {"error": "此演练需要知识库分诊"})
        if url.path == "/api/faults/inject":
            case = diagnose(scenario, node)
            storage.store_existing(self.server.db_path, case)
            return self.send_json(201, {"id": case["id"]})
        case = new_run(scenario, node)
        case["stream_mode"] = "live"
        use_model = body.get("use_model", False)
        if type(use_model) is not bool or (use_model and self.server.worker.model is None):
            return self.send_json(400, {"error": "模型摘要选项无效或服务未启用模型"})
        if triage_version == 1 and use_model and scenario in ("unknown", "healthy"):
            return self.send_json(400, {"error": "请选择需要模型摘要的已知故障"})
        if triage_version == 1 and use_model and not self.server.model_budget.take():
            return self.send_json(429, {"error": "模型摘要调用已达本分钟限额，可改用规则诊断"})
        case["use_model"] = use_model
        if triage_version == 2:
            case["triage_version"] = 2
        try:
            storage.enqueue(self.server.db_path, case, self.server.max_queued)
        except storage.Saturated:
            return self.send_json(429, {"error": "诊断队列已满，请稍候重试"})
        self.server.worker.wake.set()
        return self.send_json(202, {"id": case["id"]})


class EdgePulseServer(ThreadingHTTPServer):
    daemon_threads = False
    request_queue_size = 32
    allow_reuse_address = os.name != "nt"
    allow_reuse_port = False

    def __init__(self, address, path, *, write_token="", hosts=(), max_queued=24,
                 handler=Handler, sample_interval=2, model=None, host_watch=True,
                 model_per_minute=6, mqtt_config=None):
        self.db_path = path.resolve()
        self.write_token = write_token
        self.allowed_hosts = {"localhost", "127.0.0.1", "::1", *hosts}
        self.max_queued = max_queued
        self.host_watch = host_watch
        self.model_budget = RollingBudget(model_per_minute)
        self.request_slots = BoundedSemaphore(32)
        self.stream_slots = BoundedSemaphore(12)
        self.trace_notifications = TraceNotifications()
        self.lease = ServiceLease(self.db_path)
        self.worker = None
        self.host_monitor = None
        self.mqtt = None
        super().__init__(address, handler)
        try:
            self.lease.acquire()
            init_db(self.db_path)
            self.worker = DiagnosisWorker(self.db_path, model=model, notify=self.trace_notifications.pulse,
                                          take_model_slot=self.model_budget.take)
            observer = HostAlerts(self.db_path) if host_watch else None
            self.host_monitor = HostMonitor(self.db_path.parent, interval=sample_interval,
                                            observe=observer.observe if observer else None)
            self.worker.start()
            self.host_monitor.start()
            if mqtt_config:
                options = dict(mqtt_config)
                origin = f'{options["host"].lower()}:{options["port"]}:{options["tls"]}'
                watch = MQTTWatch(self.db_path, options.pop("prefix"), origin=origin)
                self.mqtt = MQTTSubscriber(watch, **options)
                self.mqtt.start()
        except Exception:
            self.server_close()
            raise

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def process_request(self, request, client_address):
        if not self.request_slots.acquire(blocking=False):
            request.settimeout(0.2)
            try:
                request.sendall(b"HTTP/1.0 503 Service Unavailable\r\nContent-Length: 0\r\n\r\n")
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.request_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.request_slots.release()

    def server_close(self):
        self.trace_notifications.close()
        super().server_close()
        if self.mqtt is not None:
            self.mqtt.stop()
        if self.host_monitor is not None and self.host_monitor.thread.ident is not None:
            self.host_monitor.stop()
        if self.worker is not None and self.worker.thread.ident is not None:
            self.worker.stop()
        self.lease.close()


def main():
    parser = argparse.ArgumentParser(description="启动 EdgePulse 虚拟网关诊断工作台")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--allowed-host", action="append", default=[], metavar="HOST")
    parser.add_argument("--db", type=Path, default=ROOT / "data" / "edgepulse.sqlite3")
    parser.add_argument("--ollama-model", default=os.environ.get("EDGEPULSE_OLLAMA_MODEL", ""))
    parser.add_argument("--ollama-url", default=os.environ.get("EDGEPULSE_OLLAMA_URL", "http://127.0.0.1:11434"))
    parser.add_argument("--model-timeout", type=int, default=45)
    parser.add_argument("--model-per-minute", type=int, default=6)
    parser.add_argument("--host-watch", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--mqtt-host", default=os.environ.get("EDGEPULSE_MQTT_HOST", ""))
    parser.add_argument("--mqtt-port", type=int, default=os.environ.get("EDGEPULSE_MQTT_PORT", "18883"))
    parser.add_argument("--mqtt-prefix", default=os.environ.get("EDGEPULSE_MQTT_PREFIX", "edgepulse/lab"))
    parser.add_argument("--mqtt-tls", action=argparse.BooleanOptionalAction,
                        default=os.environ.get("EDGEPULSE_MQTT_TLS") == "1")
    parser.add_argument("--mqtt-ca", default=os.environ.get("EDGEPULSE_MQTT_CA", ""))
    args = parser.parse_args()
    token = os.environ.get("EDGEPULSE_WRITE_TOKEN", "")
    if args.bind != "127.0.0.1" and len(token) < 16:
        parser.error("非本机绑定要求环境变量 EDGEPULSE_WRITE_TOKEN 至少 16 个字符")
    if not 1 <= args.model_timeout <= 120:
        parser.error("--model-timeout 必须为 1 至 120 秒")
    if not 1 <= args.model_per_minute <= 120:
        parser.error("--model-per-minute 必须为 1 至 120")
    mqtt_config = None
    if args.mqtt_host:
        if not 1 <= args.mqtt_port <= 65535:
            parser.error("--mqtt-port 必须为 1 至 65535")
        if args.mqtt_host not in ("127.0.0.1", "localhost", "::1") and not args.mqtt_tls:
            parser.error("连接非回环 MQTT broker 需要 --mqtt-tls")
        if args.mqtt_ca and not args.mqtt_tls:
            parser.error("--mqtt-ca 需要 --mqtt-tls")
        mqtt_config = {"host": args.mqtt_host, "port": args.mqtt_port, "prefix": args.mqtt_prefix,
                       "tls": args.mqtt_tls, "ca": args.mqtt_ca,
                       "username": os.environ.get("EDGEPULSE_MQTT_USERNAME", ""),
                       "password": os.environ.get("EDGEPULSE_MQTT_PASSWORD", "")}
    try:
        model = OllamaModel(args.ollama_url, args.ollama_model, args.model_timeout) if args.ollama_model else None
    except ValueError as error:
        parser.error(str(error))
    logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s %(message)s", level=logging.INFO)

    def stop(_signal, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    try:
        server = EdgePulseServer((args.bind, args.port), args.db, write_token=token,
                                 hosts=[host.lower() for host in args.allowed_host], model=model,
                                 host_watch=args.host_watch, model_per_minute=args.model_per_minute,
                                 mqtt_config=mqtt_config)
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"EdgePulse 启动失败 · {error}\n")
    with server:
        visible_host = "127.0.0.1" if args.bind == "0.0.0.0" else args.bind
        print(f"EdgePulse: http://{visible_host}:{server.server_port}/", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
