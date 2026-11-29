"""Local functional acceptance of the simple monolith; never calls paid models."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import copy
import json
from pathlib import Path
import sys
import tempfile
import time
from threading import Event, Lock
from threading import Thread
from dataclasses import replace
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def check_quality():
    from audit_execution import valid_branch

    good = {
        "热情迎接": {"得分": "5/5"},
        "完整回复": {"得分": "10/10"},
        "礼貌送客": {"得分": "5/5"},
        "总体结果": {"得分": "20/20"},
    }
    assert valid_branch("service", good)
    bad = copy.deepcopy(good)
    bad["礼貌送客"]["得分"] = "3/5"
    bad["总体结果"]["得分"] = "18/20"
    assert not valid_branch("service", bad), "3/5 violates the binary scoring rule"
    assert not valid_branch(
        "reflection",
        {"反思结论": "需修订", "修订后的子Agent结果": {"服务流程Agent": bad}},
    )
    from audit_agent import _apply_reflection_subagent_results

    state = {
        "service_parsed": good,
        "reflection_parsed": {
            "反思结论": "需修订",
            "修订后的子Agent结果": {"服务流程Agent": bad},
        },
    }
    assert _apply_reflection_subagent_results(state)[0] == good
    assert _apply_reflection_subagent_results(state)[3] is False
    from scripts.smoke_gateway import dimension_fixture
    from service_config import ServiceSettings

    invalid = dimension_fixture("communication")
    invalid["规范用语"]["得分"] = "24/25"
    invalid["总体结果"]["得分"] = "39/40"
    assert not valid_branch("communication", invalid)
    try:
        ServiceSettings(api_key="local-test-long-api-key", workers=3)
    except ValueError:
        pass
    else:
        raise AssertionError("worker cap must be two")


def check_store():
    from job_store import JobStore, QueueFull, IdempotencyConflict

    with tempfile.TemporaryDirectory(dir=ROOT / "results/monolith") as directory:
        store = JobStore(Path(directory) / "jobs.sqlite3", max_queued=2, queue_ttl=600)
        row, reused = store.submit("caller", "key", {"ticketId": 1}, "config")
        assert not reused
        same, reused = store.submit("caller", "key", {"ticketId": 1}, "config")
        assert reused and same["job_id"] == row["job_id"]
        try:
            store.submit("caller", "key", {"ticketId": 2}, "config")
        except IdempotencyConflict:
            pass
        else:
            raise AssertionError("conflicting idempotency key was accepted")
        assert store.get(row["job_id"], "another-caller") is None

        def submit(n):
            try:
                return store.submit("caller", str(n), {"ticketId": n}, "config")[0]
            except QueueFull:
                return None

        with ThreadPoolExecutor(max_workers=6) as pool:
            added = list(pool.map(submit, range(2, 8)))
        assert sum(r is not None for r in added) == 1 and store.counts()["queued"] == 2
        claimed = store.claim("generation", "config")
        assert claimed["job_id"] == row["job_id"]
        assert store.claim("generation", "other-config") is None
        store.finish(
            row["job_id"],
            {"execution_status": "incomplete", "最终汇总": {"总分": None}},
        )
        finished = store.get(row["job_id"], "caller")
        assert (
            finished["task_status"] == "finished"
            and finished["audit_status"] == "incomplete"
        )
        second = store.claim("generation", "config")
        assert second
        store.recover("config")
        assert store.get(second["job_id"], "caller")["task_status"] == "interrupted"
        queued, _ = store.submit("caller", "new", {"ticketId": 9}, "old-config")
        store.recover("new-config")
        assert store.get(queued["job_id"], "caller")["task_status"] == "interrupted"
        with store.exclusive_owner():
            try:
                with store.exclusive_owner():
                    pass
            except RuntimeError:
                pass
            else:
                raise AssertionError("second service acquired the same task database")
        short = JobStore(Path(directory) / "expiry.sqlite3", queue_ttl=0.01)
        expired, _ = short.submit("caller", "expires", {"ticketId": 10}, "config")
        time.sleep(0.03)
        assert short.claim("generation", "config") is None
        assert short.get(expired["job_id"], "caller")["task_status"] == "expired"
        waiting_store = JobStore(Path(directory) / "lock-expiry.sqlite3", queue_ttl=0.3)
        expired, _ = waiting_store.submit(
            "caller", "expires-under-lock", {"ticketId": 11}, "config"
        )
        held = Event()

        def hold_lock():
            with waiting_store.transaction():
                held.set()
                time.sleep(0.6)

        locker = Thread(target=hold_lock)
        locker.start()
        assert held.wait(2)
        try:
            assert waiting_store.claim("generation", "config") is None
        finally:
            locker.join()


def wait_until(predicate, timeout=12):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(0.03)
    raise AssertionError("functional check timed out")


class BlockingRuntime:
    configuration_fingerprint = "functional-v1"

    def __init__(self):
        self.release = Event()
        self.lock = Lock()
        self.calls = []
        self.active = self.peak = 0
        self.available = True
        self.closed = False

    def is_ready(self):
        return self.available and not self.closed

    def audit_ticket(self, ticket, *, run_id):
        from scripts.smoke_gateway import dimension_fixture

        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
            self.calls.append(ticket["ticketId"])
        try:
            assert self.release.wait(12), "test upstream not released"
            return {
                "execution_status": "completed",
                "主控Agent": {"总体结果": {"是否触犯": "否"}},
                "子Agent结果": {
                    "服务流程Agent": dimension_fixture("service"),
                    "专业服务Agent": dimension_fixture("professional"),
                    "沟通规范Agent": dimension_fixture("communication"),
                },
                "最终汇总": {"总分": "100/100"},
                "元数据": {"run_id": run_id},
            }
        finally:
            with self.lock:
                self.active -= 1

    def close(self):
        self.closed = True


def check_api():
    from fastapi.testclient import TestClient
    from audit_api import create_app
    from service_config import ServiceSettings
    from job_store import JobStore

    with tempfile.TemporaryDirectory(dir=ROOT / "results/monolith") as directory:
        cfg = ServiceSettings(
            api_key="local-functional-key-for-api",
            database=Path(directory) / "api.sqlite3",
            max_queued=2,
        )
        headers = {"Authorization": f"Bearer {cfg.api_key}"}
        runtime = BlockingRuntime()

        def ticket(n):
            return {
                "ticketId": n,
                "messages": "end-user: 查询订单\nagent: 您好，请查看订单详情。",
            }

        with TestClient(create_app(cfg, runtime_factory=lambda: runtime)) as client:
            try:
                assert client.get("/health/ready").status_code == 200
                assert client.post("/audit-jobs", json=ticket(1)).status_code == 401
                assert (
                    client.post(
                        "/audit-jobs", headers=headers, json=ticket(1)
                    ).status_code
                    == 422
                )

                def submit(n):
                    return client.post(
                        "/audit-jobs",
                        headers={**headers, "Idempotency-Key": str(n)},
                        json=ticket(n),
                    )

                first = submit(1)
                assert first.status_code == 202
                second = submit(2)
                assert second.status_code == 202
                wait_until(lambda: runtime.active == 2)
                assert submit(3).status_code == 202 and submit(4).status_code == 202
                assert submit(5).status_code == 503
                same = submit(1)
                assert (
                    same.status_code == 202
                    and same.json()["job_id"] == first.json()["job_id"]
                )
                conflict = client.post(
                    "/audit-jobs",
                    headers={**headers, "Idempotency-Key": "1"},
                    json=ticket(9),
                )
                assert conflict.status_code == 409
                job_id = first.json()["job_id"]
                assert (
                    client.get(
                        f"/audit-jobs/{job_id}/result", headers=headers
                    ).status_code
                    == 202
                )
                runtime.release.set()
                wait_until(
                    lambda: client.get(f"/audit-jobs/{job_id}", headers=headers).json()[
                        "task_status"
                    ]
                    == "finished"
                )
                wait_until(lambda: len(runtime.calls) == 4 and runtime.active == 0)
                result = client.get(f"/audit-jobs/{job_id}/result", headers=headers)
                assert (
                    result.status_code == 200
                    and result.json()["result"]["最终汇总"]["总分"] == "100/100"
                )
                assert runtime.peak == 2 and len(set(runtime.calls)) == 4
            finally:
                runtime.release.set()
        assert runtime.closed
        store = JobStore(cfg.database, max_queued=2)
        running, _ = store.submit("owner", "unknown", ticket(8), "functional-v1")
        store.claim("old-generation", "functional-v1")
        queued, _ = store.submit("owner", "waiting", ticket(9), "functional-v1")
        paused = BlockingRuntime()
        paused.available = False
        rotated = replace(cfg, api_key=cfg.api_key + "-rotated")
        headers = {"Authorization": f"Bearer {rotated.api_key}"}
        with TestClient(create_app(rotated, runtime_factory=lambda: paused)) as client:
            assert client.get("/health/ready").status_code == 503
            assert (
                client.get(f"/audit-jobs/{job_id}/result", headers=headers).status_code
                == 200
            )
            assert (
                client.post(
                    "/audit-jobs",
                    headers={**headers, "Idempotency-Key": "1"},
                    json=ticket(1),
                ).status_code
                == 200
            )
            assert store.get(running["job_id"], "owner")["task_status"] == "interrupted"
            assert store.get(queued["job_id"], "owner")["task_status"] == "queued"
        resumed = BlockingRuntime()
        resumed.release.set()
        with TestClient(create_app(cfg, runtime_factory=lambda: resumed)):
            wait_until(
                lambda: store.get(queued["job_id"], "owner")["task_status"]
                == "finished"
            )
        assert resumed.calls == [9]


def check_busy_recovery():
    from job_store import JobStore
    from job_scheduler import JobScheduler

    with tempfile.TemporaryDirectory(dir=ROOT / "results/monolith") as directory:
        store = JobStore(Path(directory) / "busy.sqlite3")
        row, _ = store.submit("caller", "busy", {"ticketId": 12}, "functional-v1")
        runtime = BlockingRuntime()
        runtime.available = False
        runtime.release.set()
        scheduler = JobScheduler(store, runtime)
        scheduler.start()
        held = Event()

        def hold_lock():
            with store.transaction():
                held.set()
                time.sleep(2.6)

        locker = Thread(target=hold_lock)
        locker.start()
        assert held.wait(2)
        runtime.available = True
        try:
            locker.join()
            wait_until(
                lambda: store.get(row["job_id"], "caller")["task_status"] == "finished",
                timeout=4,
            )
            assert scheduler.ready() and runtime.calls == [12]
        finally:
            scheduler.stop()
            runtime.close()


def check_live_local(output):
    import httpx
    from fastapi.testclient import TestClient
    from audit_api import create_app
    from audit_runtime import AuditRuntime
    from service_config import ServiceSettings
    from scripts.smoke_gateway import offline_gateway, SmokeUpstream
    from scripts.check_stage_c import KnowledgeToolUpstream, settings
    from audit_execution import validate_audit_result

    class Upstream(KnowledgeToolUpstream):
        lock = Lock()
        release = Event()
        hold = False
        active = peak = 0
        formats = []

        def do_POST(self):
            cls = type(self)
            with cls.lock:
                cls.active += 1
                cls.peak = max(cls.peak, cls.active)
            try:
                if cls.hold:
                    assert cls.release.wait(10)
                time.sleep(0.12)
                super().do_POST()
            finally:
                with cls.lock:
                    cls.active -= 1

    gateway = output / "gateway"
    gateway.mkdir()
    rules = output / "rules.json"
    rules.write_text(
        json.dumps(
            {
                "parent_tags": {
                    "P": "RULE_P 开发规则：订单查看须说明入口。",
                    "Q": "RULE_Q 开发规则：先确认订单状态。",
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    admission = {
        "max_in_flight_requests_per_worker": 4,
        "max_queued_requests_per_worker": 2,
        "admission_queue_timeout_seconds": 0.5,
    }
    with settings(
        AUDIT_KNOWLEDGE_MODE="strict",
        AUDIT_KNOWLEDGE_MCP_SERVER=None,
        AUDIT_KNOWLEDGE_MCP_PYTHON=None,
    ):
        with offline_gateway(
            gateway,
            handler=Upstream,
            model_params={"max_parallel_requests": 4},
            general_settings=admission,
        ):
            import os

            headers = {"Authorization": f"Bearer {os.environ['AUDIT_LLM_API_KEY']}"}
            with httpx.Client(
                base_url=os.environ["AUDIT_LLM_BASE_URL"], timeout=12, trust_env=False
            ) as http:

                def send():
                    return http.post(
                        "/chat/completions",
                        headers=headers,
                        json={
                            "model": "audit-qwen",
                            "messages": [
                                {"role": "user", "content": "Reply with JSON"}
                            ],
                        },
                    )

                Upstream.hold = True
                with ThreadPoolExecutor(max_workers=6) as pool:
                    active = [pool.submit(send) for _ in range(4)]
                    try:
                        wait_until(lambda: Upstream.active == 4)
                        waiting = [pool.submit(send) for _ in range(2)]
                        time.sleep(0.15)
                        rejected = send()
                        assert rejected.status_code == 503 and rejected.headers.get(
                            "retry-after"
                        )
                        assert all(f.result().status_code == 503 for f in waiting)
                    finally:
                        Upstream.release.set()
                    assert all(f.result().status_code == 200 for f in active)
                Upstream.hold = False
                with ThreadPoolExecutor(max_workers=6) as pool:
                    statuses = list(pool.map(lambda _: send().status_code, range(6)))
                assert statuses == [200] * 6 and Upstream.peak <= 4
            cfg = ServiceSettings(
                api_key="local-real-mcp-api-key",
                database=output / "real.sqlite3",
                max_queued=4,
            )
            instances = []
            seen_before = len(SmokeUpstream.requests_seen)

            def factory():
                runtime = AuditRuntime(knowledge_registry_path=str(rules))
                instances.append(runtime)
                return runtime

            with TestClient(create_app(cfg, runtime_factory=factory)) as api:
                auth = {"Authorization": f"Bearer {cfg.api_key}"}
                jobs = []
                for n in range(4):
                    ticket = {
                        "ticketId": 980000000 + n,
                        "tag": "A",
                        "parentTag": "P" if n % 2 == 0 else "Q",
                        "messages": "end-user: 订单哪里查看？\nagent: 您好，请在订单详情查看。\nend-user: 解决了，谢谢。\nagent: 感谢咨询，再见。",
                    }
                    response = api.post(
                        "/audit-jobs",
                        headers={**auth, "Idempotency-Key": str(n)},
                        json=ticket,
                    )
                    assert response.status_code == 202
                    jobs.append(response.json()["job_id"])
                wait_until(
                    lambda: all(
                        api.get(f"/audit-jobs/{j}", headers=auth).json()["task_status"]
                        == "finished"
                        for j in jobs
                    ),
                    timeout=25,
                )
                results = [
                    api.get(f"/audit-jobs/{j}/result", headers=auth).json()["result"]
                    for j in jobs
                ]
                assert all(validate_audit_result(r) for r in results)
                lookups = [
                    k
                    for r in results
                    for k in r["元数据"]["knowledge_source"]["actual_lookups"]
                ]
                assert len(lookups) == 8 and all(k["matched"] for k in lookups)
                for n, r in enumerate(results):
                    parent = "P" if n % 2 == 0 else "Q"
                    assert all(
                        k["parent_tag"] == parent
                        for k in r["元数据"]["knowledge_source"]["actual_lookups"]
                    )
                assert len({k["server_pid"] for k in lookups}) == 1
                assert len(instances) == 1
                requests = SmokeUpstream.requests_seen[seen_before:]
                assert requests and all(
                    r["response_format"] == {"type": "json_object"} for r in requests
                )
                (output / "audit-results.json").write_text(
                    json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8"
                )
            assert (
                instances[0].client.is_closed
                and not instances[0].knowledge.client.thread.is_alive()
            )
    return {
        "gateway_six_requests": statuses,
        "observed_upstream_parallel": Upstream.peak,
        "queue_full_and_timeout": "503",
        "api_real_audits": 4,
        "mcp_queries": 8,
        "shared_runtime_and_mcp": True,
        "json_output_on_wire": "passed",
        "cleanup": "passed",
    }


def main():
    (ROOT / "results/monolith").mkdir(parents=True, exist_ok=True)
    check_quality()
    print("Quality passed", flush=True)
    check_store()
    print("SQLite queue passed", flush=True)
    check_api()
    print("API lifecycle passed", flush=True)
    check_busy_recovery()
    print("Transient SQLite lock recovery passed", flush=True)
    output = ROOT / "results/monolith" / uuid4().hex
    output.mkdir()
    report = {
        "status": "passed",
        "used_paid_model": False,
        "used_test_data_json": False,
        "quality": "passed",
        "sqlite_queue": "passed",
        "api_lifecycle": "passed",
        "integration": check_live_local(output),
    }
    (output / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))
    print(f'Report: {output/"report.json"}')


if __name__ == "__main__":
    main()
