"""Cross-platform process ownership and in-process work budgets."""

from collections import deque
from contextlib import contextmanager
import os
from threading import Condition, Lock
from time import monotonic


class ServiceLease:
    def __init__(self, database):
        self.path = database.with_name(database.name + ".service-lock")
        self.stream = None

    def acquire(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        stream = self.path.open("a+b")
        try:
            stream.seek(0, os.SEEK_END)
            if stream.tell() == 0:
                stream.write(b"\0")
                stream.flush()
            stream.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            stream.close()
            raise RuntimeError("该 SQLite 数据库已有 EdgePulse 实例持有服务锁") from error
        self.stream = stream

    def close(self):
        if self.stream is not None:
            self.stream.close()
            self.stream = None


class RollingBudget:
    def __init__(self, count, period=60, clock=monotonic):
        self.count = count
        self.period = period
        self.clock = clock
        self.uses = deque()
        self.lock = Lock()

    def take(self):
        with self.lock:
            now = self.clock()
            while self.uses and now - self.uses[0] >= self.period:
                self.uses.popleft()
            if len(self.uses) >= self.count:
                return False
            self.uses.append(now)
            return True


class TraceChannel:
    def __init__(self):
        self.condition = Condition()
        self.version = 0
        self.closed = False
        self.subscribers = 0

    def pulse(self):
        with self.condition:
            self.version += 1
            self.condition.notify_all()

    def snapshot(self):
        with self.condition:
            return self.version

    def wait(self, observed, timeout):
        with self.condition:
            self.condition.wait_for(lambda: self.closed or self.version != observed, timeout)
            return self.version, self.closed

    def close(self):
        with self.condition:
            self.closed = True
            self.condition.notify_all()


class TraceNotifications:
    def __init__(self):
        self.lock = Lock()
        self.channels = {}
        self.closed = False

    @contextmanager
    def subscribe(self, run_id):
        with self.lock:
            channel = self.channels.get(run_id)
            if channel is None:
                channel = self.channels[run_id] = TraceChannel()
                if self.closed:
                    channel.close()
            channel.subscribers += 1
        try:
            yield channel
        finally:
            with self.lock:
                channel.subscribers -= 1
                if channel.subscribers == 0:
                    del self.channels[run_id]

    def pulse(self, run_id):
        with self.lock:
            channel = self.channels.get(run_id)
            if channel is not None:
                channel.pulse()

    def close(self):
        with self.lock:
            self.closed = True
            for channel in self.channels.values():
                channel.close()
