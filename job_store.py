"""Single-host durable audit queue. Model calls never run inside transactions."""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3
import time
from uuid import uuid4


class QueueFull(RuntimeError):
    pass


class IdempotencyConflict(ValueError):
    pass


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class JobStore:
    def __init__(self, path: str | Path, *, max_queued=20, queue_ttl=600):
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if max_queued < 1 or queue_ttl <= 0:
            raise ValueError("queue capacity and lifetime must be positive")
        self.max_queued = max_queued
        self.queue_ttl = queue_ttl
        with self.connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY, caller_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL, input_hash TEXT NOT NULL,
                    ticket_json TEXT NOT NULL, configuration TEXT NOT NULL,
                    task_status TEXT NOT NULL, audit_status TEXT,
                    created_at REAL NOT NULL, started_at REAL, finished_at REAL,
                    queue_expires_at REAL NOT NULL, generation TEXT,
                    result_json TEXT, error_json TEXT,
                    UNIQUE(caller_id,idempotency_key)
                );
                CREATE INDEX IF NOT EXISTS jobs_queue ON jobs(task_status,created_at);
            """
            )

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=2, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA synchronous=FULL")
        db.execute("PRAGMA busy_timeout=2000")
        try:
            yield db
        finally:
            db.close()

    @contextmanager
    def transaction(self):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise

    @contextmanager
    def exclusive_owner(self):
        """Hold an OS lock for the entire scheduler lifetime, including recovery."""
        stream = self.path.with_suffix(self.path.suffix + ".lock").open("a+b")
        stream.seek(0, 2)
        if stream.tell() == 0:
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        try:
            if __import__("os").name == "nt":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            stream.close()
            raise RuntimeError(
                "另一个审核服务正在使用此任务数据库；请保持单实例"
            ) from exc
        try:
            yield
        finally:
            stream.seek(0)
            if __import__("os").name == "nt":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
            stream.close()

    @staticmethod
    def _expire(db, now):
        db.execute(
            "UPDATE jobs SET task_status='expired',finished_at=?,error_json=? WHERE task_status='queued' AND queue_expires_at<=?",
            (now, encode({"type": "queue_expired"}), now),
        )

    @staticmethod
    def _decode(row):
        if row is None:
            return None
        result = dict(row)
        for field in ("ticket", "result", "error"):
            value = result.pop(field + "_json")
            result[field] = json.loads(value) if value is not None else None
        return result

    def submit(self, caller_id, key, ticket, configuration, *, allow_new=True):
        payload = encode(ticket)
        signature = hashlib.sha256(payload.encode()).hexdigest()
        with self.transaction() as db:
            now = time.time()
            self._expire(db, now)
            row = db.execute(
                "SELECT * FROM jobs WHERE caller_id=? AND idempotency_key=?",
                (caller_id, key),
            ).fetchone()
            if row:
                if row["input_hash"] != signature:
                    raise IdempotencyConflict("幂等键已用于其他输入")
                return self._decode(row), True
            if not allow_new:
                raise RuntimeError("审核服务暂未就绪")
            count = db.execute(
                "SELECT count(*) FROM jobs WHERE task_status='queued'"
            ).fetchone()[0]
            if count >= self.max_queued:
                raise QueueFull("等待队列已满，请稍后提交")
            job_id = uuid4().hex
            db.execute(
                """INSERT INTO jobs(job_id,caller_id,idempotency_key,input_hash,ticket_json,configuration,
                          task_status,created_at,queue_expires_at) VALUES (?,?,?,?,?,?,'queued',?,?)""",
                (
                    job_id,
                    caller_id,
                    key,
                    signature,
                    payload,
                    configuration,
                    now,
                    now + self.queue_ttl,
                ),
            )
            return (
                self._decode(
                    db.execute(
                        "SELECT * FROM jobs WHERE job_id=?", (job_id,)
                    ).fetchone()
                ),
                False,
            )

    def claim(self, generation, configuration):
        with self.transaction() as db:
            now = time.time()
            self._expire(db, now)
            row = db.execute(
                "SELECT * FROM jobs WHERE task_status='queued' AND configuration=? ORDER BY created_at,job_id LIMIT 1",
                (configuration,),
            ).fetchone()
            if row is None:
                return None
            db.execute(
                "UPDATE jobs SET task_status='running',started_at=?,generation=? WHERE job_id=?",
                (now, generation, row["job_id"]),
            )
            return self._decode(
                db.execute(
                    "SELECT * FROM jobs WHERE job_id=?", (row["job_id"],)
                ).fetchone()
            )

    def finish(self, job_id, result):
        with self.transaction() as db:
            cursor = db.execute(
                "UPDATE jobs SET task_status='finished',audit_status=?,result_json=?,finished_at=? WHERE job_id=? AND task_status='running'",
                (result["execution_status"], encode(result), time.time(), job_id),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("任务不处于执行中，不能提交结果")

    def fail(self, job_id, error):
        with self.transaction() as db:
            db.execute(
                "UPDATE jobs SET task_status='failed',error_json=?,finished_at=? WHERE job_id=? AND task_status='running'",
                (encode(error), time.time(), job_id),
            )

    def recover(self, configuration):
        with self.transaction() as db:
            now = time.time()
            self._expire(db, now)
            db.execute(
                "UPDATE jobs SET task_status='interrupted',finished_at=?,error_json=? WHERE task_status='running'",
                (now, encode({"type": "execution_unknown_after_restart"})),
            )
            if configuration is not None:
                db.execute(
                    "UPDATE jobs SET task_status='interrupted',finished_at=?,error_json=? WHERE task_status='queued' AND configuration!=?",
                    (now, encode({"type": "configuration_changed"}), configuration),
                )

    def get(self, job_id, caller_id):
        with self.connection() as db:
            row = db.execute(
                "SELECT * FROM jobs WHERE job_id=? AND caller_id=?", (job_id, caller_id)
            ).fetchone()
            if (
                row
                and row["task_status"] == "queued"
                and row["queue_expires_at"] <= time.time()
            ):
                with self.transaction() as writer:
                    self._expire(writer, time.time())
                row = db.execute(
                    "SELECT * FROM jobs WHERE job_id=? AND caller_id=?",
                    (job_id, caller_id),
                ).fetchone()
            return self._decode(row)

    def counts(self):
        with self.connection() as db:
            return dict(
                db.execute(
                    "SELECT task_status,count(*) FROM jobs GROUP BY task_status"
                ).fetchall()
            )
