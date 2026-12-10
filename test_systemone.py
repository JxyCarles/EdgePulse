from edgepulse.diagnosis import diagnose, new_run


class SlowPath:
    calls = 0

    def triage(self, data):
        self.calls += 1
        raise TimeoutError


def run_case(model):
    review = lambda samples: ({"triage_mode": "fallback", "kb_hits": [], "missing_evidence": ["日志"]},
                              {"nodes": []})
    return diagnose("unknown", run={**new_run("unknown"), "use_model": True}, review=review,
                    model=model, raw_samples=[("X", "private sample")] * 3)

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
import time
import unittest
from unittest.mock import patch


class Stub(BaseHTTPRequestHandler):
    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append((self.path, request))
        if self.server.delay:
            time.sleep(self.server.delay)
        data = json.dumps({"answers": self.server.answers}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def log_message(self, *args):
        pass


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.stub = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
        self.stub.requests = []
        self.stub.delay = 0
        self.stub.answers = {}
        self.addCleanup(self.stub.server_close)
        thread = threading.Thread(target=self.stub.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.stub.shutdown)
        self.url = f"http://127.0.0.1:{self.stub.server_port}/v1/systemone"

    def run_with(self, endpoint):
        with patch.dict("os.environ", {"EDGEPULSE_SYSTEMONE_URL": endpoint}):
            self.model = SlowPath()
            return run_case(self.model)

    def test_opt_out(self):
        case = self.run_with("")
        self.assertEqual(self.model.calls, 1)
        self.assertNotIn("system_one", case)
        self.assertEqual(self.stub.requests, [])

    def test_low_urgency_skips_only_optional_model(self):
        self.stub.answers = {"severity": {"type": "score", "score": 0.075, "confidence": 0.95,
                                         "probabilities": {"0": 0.95, "1": 0.025, "2": 0.025}},
                             "escalate": {"type": "noul", "noul": 0.1}}
        baseline = self.run_with("")
        case = self.run_with(self.url)
        self.assertEqual((self.model.calls, case["model_result"]), (0, "system_one_fast_path"))
        for field in ("status", "report", "confirmed_facts", "decision", "hypotheses"):
            self.assertEqual(case[field], baseline[field])
        self.assertEqual(self.stub.requests[0][0], "/v1/systemone")
        self.assertNotIn("private sample", str(self.stub.requests))
        self.stub.answers["escalate"]["noul"] = 0.5
        case = self.run_with(self.url)
        self.assertEqual(self.model.calls, 1)
        self.assertFalse(case["system_one"]["skip_optional_model"])

    def test_invalid_response_timeout_and_bad_url_fall_back(self):
        for label, endpoint, delay in [("invalid", self.url, 0), ("timeout", self.url, 2.2),
                                       ("bad_url", "https://example.invalid", 0)]:
            with self.subTest(label):
                self.stub.delay = delay
                case = self.run_with(endpoint)
                self.assertEqual((self.model.calls, case["status"]), (1, "insufficient"))
                self.assertNotIn("system_one", case)


if __name__ == "__main__":
    unittest.main(verbosity=2)

