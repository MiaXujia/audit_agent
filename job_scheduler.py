"""Fixed shared workers; each claims one durable job only when it is free."""

from __future__ import annotations

import logging
import sqlite3
from threading import Event, Lock, Thread
from uuid import uuid4

from audit_execution import validate_audit_result

logger = logging.getLogger(__name__)


class JobScheduler:
    def __init__(self, store, runtime, *, workers=2):
        if workers not in (1, 2):
            raise ValueError("简单版本仅支持一到两个审核执行者")
        self.store, self.runtime, self.workers = store, runtime, workers
        self.generation = uuid4().hex
        self.stopping = Event()
        self.wake = Event()
        self.lock = Lock()
        self.threads = []
        self.storage_failed = False
        self.recovered = False

    def ready(self):
        return (
            not self.stopping.is_set()
            and not self.storage_failed
            and self.runtime.is_ready()
        )

    def start(self):
        configuration = self.runtime.configuration_fingerprint if self.ready() else None
        self.store.recover(configuration)
        self.recovered = configuration is not None
        for index in range(self.workers):
            thread = Thread(target=self._worker, name=f"audit-job-{index}", daemon=True)
            self.threads.append(thread)
            thread.start()

    def submit(self, caller_id, key, ticket):
        with self.lock:
            result = self.store.submit(
                caller_id,
                key,
                ticket,
                self.runtime.configuration_fingerprint,
                allow_new=self.ready(),
            )
        self.wake.set()
        return result

    def _worker(self):
        while not self.stopping.is_set():
            try:
                with self.lock:
                    if not self.ready():
                        job = None
                    else:
                        if not self.recovered:
                            self.store.recover(self.runtime.configuration_fingerprint)
                            self.recovered = True
                        job = self.store.claim(
                            self.generation, self.runtime.configuration_fingerprint
                        )
            except Exception as exc:
                code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
                if not (
                    isinstance(exc, sqlite3.OperationalError)
                    and code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
                ):
                    self.storage_failed = True
                    logger.error("任务领取失败，暂停接收：%s", type(exc).__name__)
                job = None
            if job is None:
                self.wake.wait(0.2)
                self.wake.clear()
                continue
            self._execute(job)

    def _execute(self, job):
        try:
            result = self.runtime.audit_ticket(job["ticket"], run_id=job["job_id"])
            if result.get(
                "execution_status"
            ) == "completed" and not validate_audit_result(result):
                result["execution_status"] = "invalid"
                result["最终汇总"] = {"总分": None, "结论": "审核结果未通过最终校验"}
            result.setdefault("元数据", {})["job_id"] = job["job_id"]
        except Exception as exc:
            try:
                self.store.fail(job["job_id"], {"type": type(exc).__name__})
            except Exception as write_error:
                self._storage_error(write_error)
            return
        try:
            self.store.finish(job["job_id"], result)
        except Exception as exc:
            self._storage_error(exc)
            # Leave running as unknown if a completed model result could not be committed.

    def _storage_error(self, exc):
        self.storage_failed = True
        logger.error(
            "任务结果未能持久化，暂停调度，重启后需核对：%s", type(exc).__name__
        )

    def stop(self):
        with self.lock:
            self.stopping.set()
        self.wake.set()
        # Do not release runtime/owner while an audit thread still uses them.
        for thread in self.threads:
            thread.join()
