"""Read-only runtime alerts with consecutive samples and recovery hysteresis."""

from collections import deque
from dataclasses import dataclass
import logging
import sqlite3

from . import storage
from .diagnosis import new_run, timestamp


logger = logging.getLogger(__name__)
CONSECUTIVE = 3
HYSTERESIS = 5


@dataclass(frozen=True)
class Policy:
    metric: str
    label: str
    limit: float
    document: str
    guidance: str

    def reference(self):
        return {"id": self.document, "kind": "手册", "title": f"{self.label}水位排查", "text": self.guidance}


POLICIES = (
    Policy("cpu_pct", "CPU", 95, "HOST-01", "检查采样时段的进程 CPU 占用和任务调度情况，确认是否存在恢复前的负载变化。"),
    Policy("memory_pct", "内存", 90, "HOST-02", "观察可用内存和高占用进程趋势，结合周期负载判断是否需要进一步采样。"),
    Policy("disk_pct", "数据卷", 90, "HOST-03", "核对数据卷可用空间和增长来源，并确认现有备份的存储位置与容量。"),
)


def search_host_runbooks(query):
    query = query.strip().casefold()
    return [policy.reference() for policy in POLICIES
            if any(query in field.casefold() for field in (policy.metric, policy.label, policy.document, policy.guidance))]


class HostAlerts:
    def __init__(self, path):
        self.path = path
        self.above = {policy.metric: deque(maxlen=CONSECUTIVE) for policy in POLICIES}
        self.below = dict.fromkeys(self.above, 0)
        self.active = {alert["metric"] for alert in storage.open_host_alerts(path)}

    def observe(self, sample):
        for policy in POLICIES:
            try:
                self.consider(policy, sample)
            except sqlite3.Error:
                logger.exception("Could not update host alert for %s", policy.metric)

    def consider(self, policy, sample):
        metric = policy.metric
        value = sample[metric]
        if metric in self.active:
            self.below[metric] = self.below[metric] + 1 if value is not None and value < policy.limit - HYSTERESIS else 0
            if self.below[metric] >= CONSECUTIVE:
                storage.resolve_host_alert(self.path, metric, sample["at"])
                self.active.remove(metric)
                self.above[metric].clear()
                self.below[metric] = 0
            return
        above = self.above[metric]
        if value is None or value < policy.limit:
            above.clear()
            return
        above.append({"at": sample["at"], "value": value})
        if len(above) == CONSECUTIVE:
            storage.record_host_alert(self.path, metric, host_case(policy, list(above)))
            self.active.add(metric)


def host_case(policy, samples):
    case = new_run("host_" + policy.metric, "runtime-host")
    evidence = [
        {"id": "MET-01", "kind": "指标", "title": f"{policy.label}连续采样",
         "text": "\n".join(f'{sample["at"]}  {sample["value"]:.1f}%' for sample in samples)},
        policy.reference(),
    ]
    trace = [
        {"stage": "遥测", "detail": f"采集运行环境连续 {len(samples)} 个样本。", "elapsed_ms": None},
        {"stage": "规则", "detail": f"{policy.label}连续达到 {policy.limit}%。", "elapsed_ms": None},
        {"stage": "取证", "detail": f"归档实际读数 MET-01 与排查手册 {policy.document}。", "elapsed_ms": None},
    ]
    report = {"title": f"{policy.label}水位告警", "detail": policy.guidance,
              "citations": [item["id"] for item in evidence]}
    case.update(source="runtime-host", status="observed", alert=True, simulation_state=None,
                metric=policy.metric, metric_label=policy.label, threshold=policy.limit, threshold_unit="%",
                recovery_threshold=policy.limit - HYSTERESIS, samples=samples, finished_at=timestamp(),
                evidence=evidence, report=report, trace=trace)
    return case
