"""Measurement collection must not acquire planning authority."""
import asyncio
import json
import unittest
from unittest.mock import patch

from adaptive_planning.types import DomainError
from tests.service_fixtures import make_service


class ServiceMeasurements(unittest.TestCase):
    def setUp(self):
        self.f = self.enterContext(make_service())
        self.p = self.f.create()
        self.plan_id = self.p.current_metadata.plan_id
        self.obs = dict(source_record_id="fixture-context", epoch=self.f.epoch, plan_id=self.plan_id,
                        kind="context", step_id=None, attempt_id=None, checkpoint_sequence=None,
                        observed_at=self.f.clock().isoformat(), data={"case_kind": "fixture", "skill_version": "sha256:test"})

    def test_context_and_usage_do_not_change_canonical_state(self):
        before = self.f.store.read(lambda db: list(db.iterdump()))
        self.f.service.record_measurement(self.obs)
        result = self.f.service.read_measurements(self.plan_id)
        self.assertEqual(result["cohort"]["fixture_plans"], 1)
        after = self.f.store.read(lambda db: list(db.iterdump()))
        self.assertEqual(before, after)
        self.assertEqual(result["plans"][0]["resources"]["input_tokens"]["coverage"], "none")

    def test_cost_requires_capability_and_invalid_tokens_are_not_downgraded(self):
        value = {**self.obs, "kind": "effort", "data": {"activity_kind": "implement", "corrective_rework": False,
                 "metrics": {"input_tokens": 5}, "source": "provider_receipt", "evidence": "fixture receipt"}}
        with self.assertRaises(DomainError) as failure:
            self.f.service.record_measurement(value)
        self.assertEqual(failure.exception.code, "forbidden")
        token = self.p.private.orchestrator_token
        self.assertFalse(self.f.service.record_measurement(value, orchestrator_token=token)["replayed"])
        self.assertTrue(self.f.service.record_measurement(value, orchestrator_token=token)["replayed"])
        with self.assertRaises(DomainError):
            self.f.service.record_measurement(self.obs, orchestrator_token="wrong")

    def test_epoch_and_scope_are_checked(self):
        with self.assertRaises(DomainError) as failure:
            self.f.service.record_measurement({**self.obs, "epoch": "old"})
        self.assertEqual(failure.exception.code, "stale_epoch")
        with self.assertRaises(DomainError):
            self.f.service.record_measurement({**self.obs, "step_id": "missing"})

    def test_sdk_registry_and_trace(self):
        from adaptive_planning.transport import build_mcp
        server = build_mcp(self.f.service)
        result = asyncio.run(server.call_tool("read_measurements", {"plan_id": self.plan_id}))
        self.assertFalse(result.is_error)
        bad = asyncio.run(server.call_tool("record_measurement", {"observation": {**self.obs, "orchestrator_token": "SECRET_WRONG"}}))
        self.assertTrue(bad.is_error)
        report = self.f.service.read_measurements(self.plan_id)
        self.assertGreaterEqual(report["mcp_calls"]["count"], 2)
        self.assertNotIn("SECRET_WRONG", json.dumps(report))

    def test_read_page_escapes_observations_and_rejects_duplicate_queries(self):
        from adaptive_planning.admin import initialize_installation
        from adaptive_planning.app import build_app
        from adaptive_planning.config import Config
        from tests.test_service_http import call
        self.f.service.record_measurement({**self.obs, "data": {"skill_version": "<script>alert(1)</script>"}})
        config = Config(self.f.directory)
        initialize_installation(config)
        app = build_app(config)
        self.addCleanup(app.state.close)
        headers = [("host", b"127.0.0.1:8790")]
        status, response_headers, body = call(app, "GET", "/measurements", headers=headers)
        self.assertEqual(status, 200)
        self.assertIn(b"&lt;script&gt;", body)
        self.assertNotIn(b"<script>alert", body)
        self.assertIn("content-security-policy", dict(response_headers))
        status, _, _ = call(app, "GET", "/api/measurements", headers=headers, query=b"limit=1&limit=2")
        self.assertEqual(status, 400)

    def test_worker_cost_is_bound_to_own_attempt_and_owner_can_report_late(self):
        assigned = self.f.assign(self.p)
        value = {**self.obs, "source_record_id": "worker-cost", "kind": "effort", "step_id": "a",
                 "attempt_id": assigned.committed["attempt_id"], "data": {"activity_kind": "verify",
                 "corrective_rework": False, "metrics": {"worker_seconds": 7}, "source": "client_measured", "evidence": "fixture span"}}
        token = assigned.private.attempt_token
        self.f.service.record_measurement(value, attempt_token=token)
        with self.assertRaises(DomainError):
            self.f.service.record_measurement({**value, "source_record_id": "other-step", "step_id": "b"}, attempt_token=token)

    def test_verified_attestation_matches_accepted_version_and_independent_reviewer(self):
        from tests.service_fixtures import seed_accepted_result, checkpoint
        seeded = seed_accepted_result(self.f, self.plan_id, "a", checkpoint().artifact)
        row = self.f.store.read(lambda db: db.execute("SELECT attempt_id,payload FROM attempts WHERE plan_id=? AND step_id='a'", (self.plan_id,)).fetchone())
        data = json.loads(row[1])
        value = {**self.obs, "source_record_id": "verified", "kind": "outcome", "step_id": "a", "attempt_id": row[0],
                 "checkpoint_sequence": data["checkpoint_sequence"], "data": {"status": "verified", "independent": True,
                 "verifier": "independent-checker", "result_version": seeded.result_version, "evidence": "fixture test receipt"}}
        token = self.p.private.orchestrator_token
        self.f.service.record_measurement(value, orchestrator_token=token)
        self.assertEqual(self.f.service.read_measurements(self.plan_id)["plans"][0]["outcomes"]["verified"], 1)
        with self.assertRaises(DomainError):
            self.f.service.record_measurement({**value, "source_record_id": "wrong-result", "data": {**value["data"], "result_version": "wrong"}}, orchestrator_token=token)

    def test_fail_fast_limit_preserves_not_found_precedence_and_skips_heavy_canonical(self):
        from adaptive_planning import measurement_service, measurements
        with measurement_service.ledger(self.f.service)._connect() as db:
            db.executemany(
                "INSERT INTO observations(epoch,plan_id,source_record_id,digest,payload) VALUES(?,?,?,'d','{}')",
                ((self.f.epoch, self.plan_id, f"over-{i}") for i in range(5)),
            )
        with patch.object(measurements, "MAX_ROWS", 3):
            # Missing plan_id still raises not_found before MAX_ROWS
            with self.assertRaises(DomainError) as missing_err:
                self.f.service.read_measurements("nonexistent-plan")
            self.assertEqual(missing_err.exception.code, "not_found")
            # Over-limit overview fails fast before querying steps/attempts/reviews/holds
            queries = []
            orig_connect = self.f.store._connect
            def traced():
                conn = orig_connect()
                conn.set_trace_callback(queries.append)
                return conn
            with patch.object(self.f.store, "_connect", traced):
                with self.assertRaises(DomainError) as limit_err:
                    self.f.service.read_measurements(None)
            self.assertEqual(limit_err.exception.code, "limit_exceeded")
            joined = "\n".join(queries).lower()
            self.assertNotIn("from steps", joined)
            self.assertNotIn("from attempts", joined)
            self.assertNotIn("from reviews", joined)

    def test_concurrent_cold_ledger_init_and_store_close_cleanup(self):
        import threading
        from adaptive_planning import measurement_service
        self.f.service._measurement_ledger = None
        if hasattr(self.f.service, "_measurement_version"):
            delattr(self.f.service, "_measurement_version")
        barrier = threading.Barrier(12)
        results = []
        errors = []
        def worker():
            try:
                barrier.wait()
                led = measurement_service.ledger(self.f.service)
                ver = self.f.service._measurement_version
                results.append((led, ver["measurement_schema"]))
            except Exception as exc:
                errors.append(exc)
        threads = [threading.Thread(target=worker) for _ in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 12)
        first_led = results[0][0]
        self.assertTrue(all(led is first_led and sch == 1 for led, sch in results))
        self.assertIn(first_led, self.f.store._measurement_ledgers)

    def test_mcp_call_sink_offloads_off_event_loop_under_ledger_lock(self):
        import sqlite3
        import threading
        import time
        from adaptive_planning import measurement_service
        from adaptive_planning.transport import build_mcp

        led = measurement_service.ledger(self.f.service)
        server = build_mcp(self.f.service)

        async def exercise():
            lags = []
            stop = asyncio.Event()
            lock_acquired = threading.Event()
            release_lock = threading.Event()

            def hold_writer_lock():
                conn = sqlite3.connect(led.path, timeout=5)
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    lock_acquired.set()
                    release_lock.wait(timeout=2.0)
                    conn.execute("ROLLBACK")
                finally:
                    conn.close()

            async def heartbeat():
                while not stop.is_set():
                    t0 = time.perf_counter()
                    await asyncio.sleep(0.01)
                    lags.append((time.perf_counter() - t0 - 0.01) * 1000)

            holder = threading.Thread(target=hold_writer_lock)
            holder.start()
            self.assertTrue(lock_acquired.wait(timeout=2.0))
            hb = asyncio.create_task(heartbeat())
            try:
                tool_task = asyncio.create_task(server.call_tool("read_service_info", {}))
                # Keep measurements.sqlite write-locked for 180ms while event loop must stay responsive
                await asyncio.sleep(0.18)
                release_lock.set()
                res = await tool_task
                self.assertFalse(res.is_error)
            finally:
                release_lock.set()
                stop.set()
                await hb
                holder.join()
            return lags

        lags = asyncio.run(exercise())
        # Event loop was NEVER stalled by the 180ms measurements.sqlite lock!
        self.assertLess(max(lags), 80.0, f"Event loop stalled: max lag {max(lags):.1f} ms")
        # Trace is immediately visible after call_tool returns
        self.assertGreaterEqual(led.calls()["count"], 1)

    def test_duplicate_canonical_result_version_key_uses_python_last_key(self):
        from tests.service_fixtures import seed_accepted_result, checkpoint
        seeded = seed_accepted_result(self.f, self.plan_id, "a", checkpoint().artifact)
        row = self.f.store.read(lambda db: db.execute(
            "SELECT attempt_id,payload FROM attempts WHERE plan_id=? AND step_id='a'", (self.plan_id,)
        ).fetchone())
        data = json.loads(row[1])
        value = {**self.obs, "source_record_id": "verified-dup", "kind": "outcome", "step_id": "a",
                 "attempt_id": row[0], "checkpoint_sequence": data["checkpoint_sequence"],
                 "data": {"status": "verified", "independent": True, "verifier": "independent-checker",
                          "result_version": seeded.result_version, "evidence": "fixture receipt"}}
        self.f.service.record_measurement(value, orchestrator_token=self.p.private.orchestrator_token)
        self.assertEqual(self.f.service.read_measurements(self.plan_id)["plans"][0]["outcomes"]["verified"], 1)
        # Rewrite attempts.payload with duplicate "result_version": first matches seeded, last is "other-rv".
        # Python json.loads picks the last key ("other-rv"), so verified count MUST drop to 0.
        raw_base = json.dumps(data)
        assert raw_base.endswith("}")
        dup_json = raw_base[:-1] + ',"result_version":"other-rv"}'
        self.f.store.write(lambda db: db.execute(
            "UPDATE attempts SET payload=? WHERE plan_id=? AND attempt_id=?", (dup_json, self.plan_id, row[0])
        ))
        self.assertEqual(self.f.service.read_measurements(self.plan_id)["plans"][0]["outcomes"]["verified"], 0)

    def test_anyio_cancellation_after_dispatch_still_records_trace_and_propagates(self):
        import time
        import anyio
        from adaptive_planning import measurement_service
        from adaptive_planning.transport import build_mcp

        led = measurement_service.ledger(self.f.service)
        before_count = led.calls()["count"]
        server = build_mcp(self.f.service)
        orig_dispatch = server._dispatch_tool

        async def exercise():
            cancelled = False
            with anyio.CancelScope() as scope:
                async def dispatch_and_cancel(name, arguments, context=None):
                    result = await orig_dispatch(name, arguments, context)
                    scope.cancel()
                    return result
                server._dispatch_tool = dispatch_and_cancel
                try:
                    await server.call_tool("read_service_info", {})
                except anyio.get_cancelled_exc_class():
                    cancelled = True
            return cancelled

        was_cancelled = asyncio.run(exercise())
        self.assertTrue(was_cancelled, "AnyIO cancellation must still propagate after trace submission")
        deadline = time.monotonic() + 2.0
        while led.calls()["count"] < before_count + 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(led.calls()["count"], before_count + 1)

    def test_native_asyncio_cancel_while_trace_slots_occupied_propagates_and_records_once(self):
        import threading
        import time
        from adaptive_planning import measurement_service, transport

        led = measurement_service.ledger(self.f.service)
        before_count = led.calls()["count"]
        drops_before = getattr(self.f.service, "_measurement_drops", 0)
        server = transport.build_mcp(self.f.service)

        with transport._TRACE_LOCK:
            executor = transport._get_trace_executor()
        workers = transport._MAX_TRACE_WORKERS
        entered = threading.Barrier(workers + 1)
        release = threading.Event()
        blockers = []

        def occupy_slot():
            entered.wait(timeout=5.0)
            release.wait(timeout=10.0)

        for _ in range(workers):
            blockers.append(executor.submit(occupy_slot))
        entered.wait(timeout=5.0)

        real_submit = transport._submit_trace

        async def exercise():
            entered_dispatch = asyncio.Event()
            submitted = asyncio.Event()

            async def blocked_dispatch(name, arguments, context=None):
                entered_dispatch.set()
                await asyncio.Event().wait()

            def tracked_submit(*args, **kwargs):
                fut = real_submit(*args, **kwargs)
                submitted.set()
                return fut

            with (
                patch.object(server, "_dispatch_tool", side_effect=blocked_dispatch),
                patch.object(transport, "_submit_trace", side_effect=tracked_submit),
            ):
                task = asyncio.create_task(server.call_tool("read_service_info", {}))
                await entered_dispatch.wait()
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                # Trace was submitted and cancellation propagated IMMEDIATELY while worker slots are still occupied
                self.assertTrue(submitted.is_set())
                self.assertFalse(release.is_set())

        try:
            asyncio.run(exercise())
            # Release worker slots; the queued trace must still execute exactly once
            release.set()
            for fut in blockers:
                fut.result(timeout=5.0)
        finally:
            release.set()
            for fut in blockers:
                try:
                    fut.result(timeout=5.0)
                except Exception:
                    pass

        deadline = time.monotonic() + 2.0
        while (led.calls()["count"] < before_count + 1 or transport._TRACE_PENDING > 0) and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(led.calls()["count"], before_count + 1)
        self.assertEqual(getattr(self.f.service, "_measurement_drops", 0), drops_before)
        self.assertEqual(transport._TRACE_PENDING, 0)

    def test_trace_submission_overflow_records_drop_without_blocking(self):
        from adaptive_planning import transport

        server = transport.build_mcp(self.f.service)
        drops_before = getattr(self.f.service, "_measurement_drops", 0)
        with patch.object(transport, "_MAX_PENDING_TRACES", 0):
            res = asyncio.run(server.call_tool("read_service_info", {}))
        self.assertFalse(res.is_error)
        self.assertEqual(self.f.service._measurement_drops, drops_before + 1)

    def test_store_close_prevents_paused_read_record_trace_from_leaking_connections(self):
        import sqlite3
        import threading
        from adaptive_planning import measurement_service

        # 1. Paused read_measurements resuming after Store.close() must NOT open any ledger connection
        real_run_read = self.f.service._run_read
        paused_read = threading.Event()
        resume_read = threading.Event()
        read_errors = []

        def pause_once(op):
            res = real_run_read(op)
            paused_read.set()
            resume_read.wait(timeout=5.0)
            return res

        # Ensure ledger exists first so we test both closing existing and refusing reopen
        led = measurement_service.ledger(self.f.service)
        orig_connect = sqlite3.connect
        connect_calls_after_close = []

        def read_worker():
            try:
                with patch.object(self.f.service, "_run_read", side_effect=pause_once):
                    self.f.service.read_measurements(self.plan_id)
            except DomainError as err:
                read_errors.append(err.code)

        t = threading.Thread(target=read_worker)
        t.start()
        self.assertTrue(paused_read.wait(timeout=2.0))
        self.f.store.close()
        with patch("sqlite3.connect", side_effect=lambda *a, **kw: (connect_calls_after_close.append(a), orig_connect(*a, **kw))[1]):
            resume_read.set()
            t.join(timeout=5.0)
            # Also try direct ledger reuse, fresh record, and trace after Store.close()
            with self.assertRaises(DomainError) as closed_err:
                led.rows(self.f.epoch, self.plan_id)
            self.assertEqual(closed_err.exception.code, "closed")
            # Reset _measurement_ledger to ensure fresh cold init also fails closed without connecting
            self.f.service._measurement_ledger = None
            with self.assertRaises(DomainError) as init_err:
                measurement_service.ledger(self.f.service)
            self.assertEqual(init_err.exception.code, "closed")
            drops_before = getattr(self.f.service, "_measurement_drops", 0)
            self.f.service.trace_measurement_call("read_service_info", 1.0, "ok")
            self.assertEqual(self.f.service._measurement_drops, drops_before + 1)

        self.assertEqual(read_errors, ["closed"])
        self.assertEqual(connect_calls_after_close, [])
        self.assertEqual(self.f.store._measurement_ledgers, [])

    def test_store_close_blocks_paused_record_and_waits_for_inflight_ledger_op(self):
        import sqlite3
        import threading
        from adaptive_planning import measurement_service

        # 1. Paused record_measurement resuming after Store.close() must NOT open any connection
        real_run_read = self.f.service._run_read
        paused = threading.Event()
        resume = threading.Event()
        rec_errors = []

        def pause_authorize(op):
            res = real_run_read(op)
            paused.set()
            resume.wait(timeout=5.0)
            return res

        def record_worker():
            try:
                with patch.object(self.f.service, "_run_read", side_effect=pause_authorize):
                    self.f.service.record_measurement(self.obs)
            except DomainError as err:
                rec_errors.append(err.code)

        t = threading.Thread(target=record_worker)
        t.start()
        self.assertTrue(paused.wait(timeout=2.0))
        self.f.store.close()
        orig_connect = sqlite3.connect
        connects = []
        with patch("sqlite3.connect", side_effect=lambda *a, **kw: (connects.append(a), orig_connect(*a, **kw))[1]):
            resume.set()
            t.join(timeout=5.0)
        self.assertEqual(rec_errors, ["closed"])
        self.assertEqual(connects, [])

        # 2. Store.close() waits for an active in-flight measurement_operation to finish before closing ledgers
        with make_service() as f2:
            led2 = measurement_service.ledger(f2.service)
            entered = threading.Event()
            release = threading.Event()
            close_finished = threading.Event()
            def active_op():
                with f2.store.measurement_operation():
                    entered.set()
                    release.wait(timeout=5.0)
                    led2.call("read_service_info", 1.0, "ok", "c")
            t_op = threading.Thread(target=active_op)
            t_op.start()
            self.assertTrue(entered.wait(timeout=2.0))
            t_close = threading.Thread(target=lambda: (f2.store.close(), close_finished.set()))
            t_close.start()
            self.assertFalse(close_finished.wait(timeout=0.1))
            release.set()
            t_op.join(timeout=5.0)
            t_close.join(timeout=5.0)
            self.assertTrue(close_finished.is_set())
            self.assertTrue(led2._permanently_closed)


if __name__ == "__main__":
    unittest.main()
