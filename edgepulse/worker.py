"""Single bounded diagnosis worker backed by the persistent queue."""

import logging
import sqlite3
from threading import Event, Thread

from . import storage
from .diagnosis import diagnose
from .knowledge import simulation_context


logger = logging.getLogger(__name__)


class DiagnosisWorker:
    def __init__(self, path, notify, model=None, take_model_slot=None):
        self.path = path
        self.model = model
        self.take_model_slot = take_model_slot
        self.notify = notify
        self.failed_id = None
        self.stopping = Event()
        self.wake = Event()
        self.thread = Thread(name="edgepulse-diagnosis", target=self.work)

    def start(self):
        storage.recover_interrupted(self.path)
        self.thread.start()

    def stop(self):
        self.stopping.set()
        self.wake.set()
        self.thread.join()

    def work(self):
        while not self.stopping.is_set():
            self.wake.clear()
            try:
                if self.failed_id is not None:
                    storage.record_failure(self.path, self.failed_id)
                    self.notify(self.failed_id)
                    self.failed_id = None
                case = storage.claim_next(self.path)
                if case is not None:
                    self.process(case)
                    continue
            except sqlite3.Error:
                logger.exception("Diagnosis worker storage error")
            self.wake.wait(timeout=0.5)

    def process(self, case):
        def publish(event):
            storage.append_trace(self.path, case["id"], event)
            self.notify(case["id"])

        def review(samples):
            context = simulation_context(case["scenario"], case["node"])
            return storage.review_knowledge(self.path, samples, context, case["node"]), context

        try:
            result = diagnose(case["scenario"], case["node"], run=case, emit=publish, model=self.model,
                              review=review if case.get("triage_version") == 2 else None,
                              take_model_slot=self.take_model_slot)
            storage.finish(self.path, result)
        except Exception:
            logger.exception("Diagnosis failed for %s", case["id"])
            self.failed_id = case["id"]
        finally:
            self.notify(case["id"])
