"""Benchmark EdgePulse POST-to-report on an isolated loopback service."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from math import ceil
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from threading import Thread
from time import perf_counter
from urllib.request import Request, urlopen

from app import EdgePulseServer


CASES = {
    "mqtt_timeout": "pending",
    "clock_skew": "pending",
    "unknown": "insufficient",
    "healthy": "healthy",
}


def read_json(url, data=None):
    request = Request(url)
    if data is not None:
        request.data = json.dumps(data).encode("utf-8")
        request.add_header("Content-Type", "application/json")
    with urlopen(request, timeout=12) as stream:
        return stream.status, json.load(stream)


def measure(base, number):
    scenario = list(CASES)[number % len(CASES)]
    node = f"gateway-{(number % 5) + 1:02d}"
    started = perf_counter()
    status, result = read_json(base + "/api/runs", {"scenario": scenario, "node": node})
    if status != 202:
        raise ValueError(f"Unexpected HTTP {status}")
    path = base + "/api/runs/" + result["id"]
    with urlopen(path + "/stream", timeout=12) as stream:
        if stream.headers.get_content_type() != "text/event-stream" or b"event: done\n" not in stream.read():
            raise ValueError("Missing SSE completion")
    _, case = read_json(path)
    if case["status"] != CASES[scenario] or case["node"] != node:
        raise ValueError(f"Unexpected report for {scenario} on {node}")
    return (perf_counter() - started) * 1000


def benchmark(count, concurrency):
    with TemporaryDirectory(prefix="edgepulse-load-") as directory:
        path = Path(directory) / "load.sqlite3"
        with EdgePulseServer(("127.0.0.1", 0), path, host_watch=False) as server:
            listener = Thread(target=server.serve_forever)
            listener.start()
            base = f"http://127.0.0.1:{server.server_port}"
            try:
                measure(base, 0)
                started = perf_counter()
                with ThreadPoolExecutor(max_workers=concurrency) as pool:
                    times = sorted(pool.map(lambda number: measure(base, number), range(count)))
                elapsed = perf_counter() - started
            finally:
                server.shutdown()
                listener.join()
    return {
        "scope": "loopback-post-sse-get-with-rules-and-sqlite",
        "requests": count, "concurrency": concurrency, "validated_reports": len(times),
        "wall_seconds": round(elapsed, 3), "runs_per_second": round(count / elapsed, 2),
        "median_ms": round(median(times), 2), "p95_ms": round(times[ceil(count * .95) - 1], 2),
        "max_ms": round(times[-1], 2),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--requests", type=int, default=80)
    parser.add_argument("--concurrency", type=int, default=8)
    parser.add_argument("--json", type=Path)
    args = parser.parse_args()
    if not 1 <= args.concurrency <= 10 or not args.concurrency <= args.requests <= 1000:
        parser.error("Use 1–10 workers and between concurrency and 1000 requests")
    result = benchmark(args.requests, args.concurrency)
    encoded = json.dumps(result, indent=2)
    if args.json:
        args.json.write_text(encoded + "\n", encoding="utf-8")
    print(encoded)


if __name__ == "__main__":
    main()
