import json
import logging
import os
import sys
import tempfile
import threading
import time
import unittest

import _path  # noqa: F401
from fakes import FakeK8s, FakeRedis
from rt_demo import common
from rt_demo import launcher as L
from rt_demo import manifests as m
from rt_demo.config import Config

_RT_LOG = logging.getLogger("rt_demo")


def setUpModule():
    _RT_LOG.addHandler(logging.NullHandler())
    _RT_LOG.propagate = False


def tearDownModule():
    _RT_LOG.handlers[:] = [
        h for h in _RT_LOG.handlers if not isinstance(h, logging.NullHandler)
    ]
    _RT_LOG.propagate = True


class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def time(self):
        return self.now

    def sleep(self, sec):
        self.sleeps.append(sec)
        self.now += sec


def ready_hook(kind, name, obj, n):
    """redis-bus готов со 2-го get, Job успешен со 2-го get."""
    if kind == "Deployment" and n >= 2:
        obj["status"] = {"readyReplicas": 1}
    if kind == "Job" and n >= 2:
        obj["status"] = {"succeeded": 1}


def make(cfg=None, **kw):
    cfg = cfg or Config(
        total_workers=7,
        batch_size=3,
        batch_delay_sec=0.5,
        port_workers=2,
        shared_dir=tempfile.mkdtemp(),
    )
    k8s = FakeK8s(L.K8sApiError)
    r = FakeRedis()
    clock = FakeClock()
    la = L.Launcher(
        k8s, cfg, lambda: r, sleep=clock.sleep, clock=clock.time, **kw
    )
    return la, k8s, r, clock


class ImportTest(unittest.TestCase):
    def test_no_heavy_imports(self):
        for mod in ("kubernetes", "redis", "flask"):
            self.assertNotIn(mod, sys.modules)


class PlanScaleTest(unittest.TestCase):
    def test_grow_from_gaps(self):
        create, delete = L.plan_scale(["rt-worker-001", "rt-worker-003"], 5)
        self.assertEqual(create, [2, 4, 5])
        self.assertEqual(delete, [])

    def test_shrink_from_the_end(self):
        names = [m.worker_name(i) for i in (1, 2, 3, 4, 5, 10)]
        create, delete = L.plan_scale(names, 2)
        self.assertEqual(create, [])
        self.assertEqual(
            delete,
            [
                "rt-worker-010",
                "rt-worker-005",
                "rt-worker-004",
                "rt-worker-003",
            ],
        )

    def test_zero_deletes_all_and_ignores_foreign(self):
        create, delete = L.plan_scale(
            ["rt-worker-002", "redis-bus", "rt-worker-x"], 0
        )
        self.assertEqual((create, delete), ([], ["rt-worker-002"]))

    def test_mixed(self):
        create, delete = L.plan_scale(["rt-worker-002", "rt-worker-009"], 3)
        self.assertEqual((create, delete), ([1, 3], ["rt-worker-009"]))

    def test_parse_index(self):
        self.assertEqual(L.parse_worker_index("rt-worker-012"), 12)
        self.assertEqual(L.parse_worker_index("rt-worker-1000"), 1000)
        for bad in (
            "rt-worker-000",
            "rt-worker-1",
            "rt-worker-01a",
            "x-rt-worker-001",
            "",
            None,
        ):
            self.assertIsNone(L.parse_worker_index(bad), bad)

    def test_batches(self):
        self.assertEqual(
            L.batches([1, 2, 3, 4, 5, 6, 7], 3), [[1, 2, 3], [4, 5, 6], [7]]
        )
        self.assertEqual(L.batches([], 5), [])

    def test_validate_count(self):
        self.assertEqual(L.validate_count(0), 0)
        self.assertEqual(L.validate_count(200), 200)
        self.assertEqual(L.validate_count("7"), 7)
        for bad in (-1, 201, "x", None, 1.5, True, [3]):
            with self.assertRaises(L.BadRequestError, msg=repr(bad)):
                L.validate_count(bad)


class EnsureTest(unittest.TestCase):
    def test_create_then_replace_deployment(self):
        la, k8s, _, _ = make()
        body = m.redis_deployment(la.cfg)
        self.assertEqual(la.ensure(body), "created")
        self.assertEqual(la.ensure(body), "replaced")

    def test_service_is_patched_not_replaced(self):
        la, k8s, _, _ = make()
        body = m.redis_service(la.cfg)
        la.ensure(body)
        self.assertEqual(la.ensure(body), "patched")
        self.assertNotIn(("replace", "Service", m.REDIS_NAME), k8s.calls)

    def test_other_errors_propagate(self):
        la, k8s, _, _ = make()
        k8s.fail_create[("Deployment", m.REDIS_NAME)] = 403
        with self.assertRaises(L.K8sApiError) as cm:
            la.ensure(m.redis_deployment(la.cfg))
        self.assertEqual(cm.exception.status, 403)


class CreateWorkersTest(unittest.TestCase):
    def test_batches_and_sleep_between(self):
        la, k8s, _, clock = make()
        created = la.create_workers(range(1, 8))
        self.assertEqual(created, [m.worker_name(i) for i in range(1, 8)])
        # 3 пачки (3+3+1) -> 2 паузы, перед первой пачкой паузы нет
        self.assertEqual(clock.sleeps, [0.5, 0.5])
        self.assertEqual(
            k8s.names("Deployment"), [m.worker_name(i) for i in range(1, 8)]
        )
        # Service только для i <= PORT_WORKERS (2)
        self.assertEqual(
            k8s.names("Service"), ["rt-worker-001", "rt-worker-002"]
        )

    def test_sleep_happens_between_batch_creations(self):
        la, k8s, _, _ = make()
        order = []
        la.sleep = lambda s: order.append("sleep")
        orig = k8s.create
        k8s.create = lambda body: (
            order.append(body["kind"][0] + body["metadata"]["name"][-3:]),
            orig(body),
        )[1]
        la.create_workers([1, 2, 3, 4])
        self.assertEqual(
            order, ["D001", "S001", "D002", "S002", "D003", "sleep", "D004"]
        )

    def test_existing_workers_replaced(self):
        la, k8s, _, _ = make()
        la.create_workers([1])
        la.create_workers([1])
        self.assertIn(("replace", "Deployment", "rt-worker-001"), k8s.calls)
        self.assertIn(("patch", "Service", "rt-worker-001"), k8s.calls)


class ScaleTest(unittest.TestCase):
    def test_scale_up_and_down(self):
        la, k8s, _, clock = make()
        res = la.scale(5)
        self.assertEqual(
            res["created"], [m.worker_name(i) for i in range(1, 6)]
        )
        self.assertEqual(clock.sleeps, [0.5])
        res = la.scale(1)
        self.assertEqual(
            res["deleted"],
            [
                "rt-worker-005",
                "rt-worker-004",
                "rt-worker-003",
                "rt-worker-002",
            ],
        )
        self.assertEqual(k8s.names("Deployment"), ["rt-worker-001"])
        self.assertEqual(k8s.names("Service"), ["rt-worker-001"])

    def test_scale_fills_gap(self):
        la, k8s, _, _ = make()
        la.scale(3)
        k8s.delete("Deployment", "rt-worker-002")
        k8s.calls.clear()
        self.assertEqual(la.scale(3)["created"], ["rt-worker-002"])
        self.assertIn(("list", "Deployment", m.WORKER_SELECTOR), k8s.calls)

    def test_orphan_service_removed(self):
        la, k8s, _, _ = make()
        la.scale(2)
        k8s.delete("Deployment", "rt-worker-002")
        la.scale(1)
        self.assertEqual(k8s.names("Service"), ["rt-worker-001"])

    def test_non_worker_untouched(self):
        la, k8s, _, _ = make()
        la.ensure(m.redis_deployment(la.cfg))
        la.scale(0)
        self.assertEqual(k8s.names("Deployment"), [m.REDIS_NAME])

    def test_bad_count(self):
        la, k8s, _, _ = make(max_workers=10)
        with self.assertRaises(L.BadRequestError):
            la.scale(11)
        self.assertEqual(k8s.calls, [])


class SingleOpsTest(unittest.TestCase):
    def test_delete_worker(self):
        la, k8s, _, _ = make()
        la.scale(3)
        self.assertEqual(
            la.delete_worker("rt-worker-001"),
            {"name": "rt-worker-001", "deployment": True, "service": True},
        )
        self.assertEqual(la.delete_worker("rt-worker-003")["service"], False)
        with self.assertRaises(L.NotFoundError):
            la.delete_worker("rt-worker-050")
        for bad in ("redis-bus", "rt-launcher", "../x", "rt-worker-1"):
            with self.assertRaises(L.BadRequestError):
                la.delete_worker(bad)

    def test_delete_worker_takes_scale_lock(self):
        la, k8s, _, _ = make()
        la.scale(1)
        done = threading.Event()
        with la._scale_lock:
            t = threading.Thread(
                target=lambda: (la.delete_worker("rt-worker-001"), done.set())
            )
            t.start()
            self.assertFalse(done.wait(0.1))
            self.assertIn(("Deployment", "rt-worker-001"), k8s.objects)
        t.join(5)
        self.assertTrue(done.is_set())
        self.assertNotIn(("Deployment", "rt-worker-001"), k8s.objects)

    def test_delete_pod(self):
        la, k8s, _, _ = make()
        k8s.objects[("Pod", "rt-worker-001-abc")] = {
            "kind": "Pod",
            "metadata": {
                "name": "rt-worker-001-abc",
                "labels": m.labels("rt-worker-001", "worker"),
            },
        }
        k8s.objects[("Pod", "other")] = {
            "kind": "Pod",
            "metadata": {"name": "other", "labels": {}},
        }
        self.assertEqual(
            la.delete_pod("rt-worker-001-abc"),
            {"deleted": "rt-worker-001-abc"},
        )
        self.assertNotIn(("Pod", "rt-worker-001-abc"), k8s.objects)
        with self.assertRaises(L.NotFoundError):
            la.delete_pod("missing")
        with self.assertRaises(L.BadRequestError):
            la.delete_pod("other")
        with self.assertRaises(L.BadRequestError):
            la.delete_pod("Bad/Name")

    def test_broadcast(self):
        la, _, r, _ = make()
        la.broadcast("ping")
        la.broadcast("touch")
        self.assertEqual(
            r.published,
            [
                (common.COMMANDS_CHANNEL, '{"cmd": "ping"}'),
                (common.COMMANDS_CHANNEL, '{"cmd": "touch"}'),
            ],
        )
        for bad in ("rm", None, "", ["ping"]):
            with self.assertRaises(L.BadRequestError):
                la.broadcast(bad)

    def test_teardown_keeps_launcher(self):
        la, k8s, _, _ = make()
        la.ensure(m.redis_deployment(la.cfg))
        la.ensure(m.redis_service(la.cfg))
        la.k8s.create(m.bus_init_job(la.cfg))
        la.scale(2)
        launcher_dep = {
            "kind": "Deployment",
            "metadata": {
                "name": "rt-launcher",
                "labels": m.labels("rt-launcher", m.ROLE_LAUNCHER),
            },
        }
        k8s.create(launcher_dep)
        k8s.create(dict(launcher_dep, kind="Service"))
        res = la.teardown()
        self.assertEqual(
            sorted(k8s.objects),
            [("Deployment", "rt-launcher"), ("Service", "rt-launcher")],
        )
        self.assertEqual(res["deleted"]["Job"], [m.BUS_INIT_NAME])
        self.assertIn(("list", "Deployment", m.TEARDOWN_SELECTOR), k8s.calls)


class BootstrapTest(unittest.TestCase):
    def test_full_order(self):
        la, k8s, _, clock = make()
        k8s.status_hook = ready_hook
        la.bootstrap()
        st = la.bootstrap_status()
        self.assertEqual((st["phase"], st["error"]), ("done", None))
        mut = [
            c
            for c in k8s.calls
            if c[0] in ("create", "delete", "replace", "patch")
        ]
        self.assertEqual(
            mut[:4],
            [
                ("create", "Deployment", m.REDIS_NAME),
                ("create", "Service", m.REDIS_NAME),
                ("delete", "Job", m.BUS_INIT_NAME),
                ("create", "Job", m.BUS_INIT_NAME),
            ],
        )
        self.assertEqual(
            k8s.names("Deployment"),
            sorted([m.REDIS_NAME] + [m.worker_name(i) for i in range(1, 8)]),
        )
        # job создаётся только после готовности redis, worker'ы — после завершения Job
        i_ready = max(
            i
            for i, c in enumerate(k8s.calls)
            if c == ("get", "Deployment", m.REDIS_NAME)
        )
        i_job = k8s.calls.index(("create", "Job", m.BUS_INIT_NAME))
        i_job_done = max(
            i
            for i, c in enumerate(k8s.calls)
            if c == ("get", "Job", m.BUS_INIT_NAME)
        )
        i_w = k8s.calls.index(("create", "Deployment", "rt-worker-001"))
        self.assertLess(i_ready, i_job)
        self.assertLess(i_job_done, i_w)

    def test_rerun_is_idempotent_and_recreates_job(self):
        la, k8s, _, clock = make()
        k8s.status_hook = ready_hook
        la.bootstrap()
        k8s.calls.clear()
        k8s.get_counts.clear()
        k8s.lingering[("Job", m.BUS_INIT_NAME)] = (
            2  # удаление Job занимает время
        )
        la.bootstrap()
        self.assertEqual(la.bootstrap_status()["phase"], "done")
        self.assertIn(("replace", "Deployment", m.REDIS_NAME), k8s.calls)
        self.assertIn(("patch", "Service", m.REDIS_NAME), k8s.calls)
        i_del = k8s.calls.index(("delete", "Job", m.BUS_INIT_NAME))
        i_create = k8s.calls.index(("create", "Job", m.BUS_INIT_NAME))
        gets_between = [
            c
            for c in k8s.calls[i_del:i_create]
            if c == ("get", "Job", m.BUS_INIT_NAME)
        ]
        self.assertEqual(
            len(gets_between), 3
        )  # 2 раза ещё виден, на 3-й исчез

    def test_redis_timeout(self):
        la, k8s, _, clock = make()  # redis никогда не станет готов
        la.bootstrap()
        st = la.bootstrap_status()
        self.assertEqual(st["phase"], "error")
        self.assertIn("redis-bus", st["error"])
        self.assertGreaterEqual(clock.now, L.REDIS_READY_TIMEOUT)
        self.assertNotIn(("create", "Job", m.BUS_INIT_NAME), k8s.calls)

    def _job_run(self, job_statuses):
        """bootstrap, где Job проходит через заданные status по очереди (последний повторяется)."""
        la, k8s, _, _ = make()

        def hook(kind, name, obj, n):
            if kind == "Deployment":
                obj["status"] = {"readyReplicas": 1}
            if kind == "Job":
                obj["status"] = job_statuses[min(n, len(job_statuses)) - 1]

        k8s.status_hook = hook
        la.bootstrap()
        return la, k8s

    def test_job_failed_condition(self):
        la, k8s = self._job_run(
            [
                {},
                {
                    "failed": 7,
                    "conditions": [
                        {
                            "type": "Failed",
                            "status": "True",
                            "reason": "BackoffLimitExceeded",
                        }
                    ],
                },
            ]
        )
        st = la.bootstrap_status()
        self.assertEqual(st["phase"], "error")
        self.assertIn("Job", st["error"])
        self.assertEqual(k8s.names("Deployment"), [m.REDIS_NAME])

    def test_job_failed_above_backoff_limit_without_condition(self):
        la, _ = self._job_run([{}, {"failed": 7}])
        self.assertEqual(la.bootstrap_status()["phase"], "error")

    def test_job_failed_equal_backoff_limit_still_waits(self):
        # failed == backoffLimit: последняя попытка ещё может пройти (Minor #2).
        la, k8s = self._job_run(
            [{}, {"failed": 6}, {"failed": 6, "succeeded": 1}]
        )
        self.assertEqual(la.bootstrap_status()["phase"], "done")
        self.assertIn("rt-worker-001", k8s.names("Deployment"))

    def test_job_timeout(self):
        la, k8s, _, clock = make()
        k8s.status_hook = lambda kind, name, obj, n: obj.__setitem__(
            "status", {"readyReplicas": 1} if kind == "Deployment" else {}
        )
        la.bootstrap()
        self.assertEqual(la.bootstrap_status()["phase"], "error")
        self.assertGreaterEqual(clock.now, L.JOB_DONE_TIMEOUT)

    def test_start_bootstrap_rejects_concurrent(self):
        la, k8s, _, _ = make()
        gate = threading.Event()
        entered = threading.Event()

        def slow(cancel=None):
            entered.set()
            gate.wait(5)
            la._finish("done", None)

        la.bootstrap = slow
        self.assertTrue(la.start_bootstrap())
        entered.wait(5)
        self.assertFalse(la.start_bootstrap())
        self.assertTrue(la.bootstrap_status()["running"])
        gate.set()
        la._boot_thread.join(5)
        self.assertFalse(la.bootstrap_status()["running"])
        self.assertTrue(la.start_bootstrap())
        la._boot_thread.join(5)
        self.assertEqual(la.bootstrap_status()["runs"], 2)

    def test_teardown_cancels_running_bootstrap(self):
        la, k8s, _, _ = make()
        cancel = threading.Event()
        cancel.set()
        la.bootstrap(cancel)
        self.assertEqual(la.bootstrap_status()["phase"], "cancelled")
        self.assertIsNone(la._boot_cancel)

    def test_teardown_during_bootstrap_thread(self):
        la, k8s, _, _ = make()
        k8s.status_hook = lambda kind, name, obj, n: (
            None
        )  # redis никогда не готов
        la.poll_interval = 0.01
        la.sleep = time.sleep
        la.clock = time.monotonic
        self.assertTrue(la.start_bootstrap())
        deadline = time.time() + 5
        while (
            time.time() < deadline
            and la.bootstrap_status()["phase"] != "redis"
        ):
            time.sleep(0.005)
        la.teardown()
        la._boot_thread.join(5)
        self.assertEqual(la.bootstrap_status()["phase"], "cancelled")
        self.assertNotIn(("create", "Job", m.BUS_INIT_NAME), k8s.calls)

    def test_scale_works_after_teardown(self):
        # Регрессия Important #1: teardown не должен ломать scale и следующий bootstrap.
        la, k8s, _, clock = make()
        k8s.status_hook = ready_hook
        la.bootstrap()
        la.teardown()
        self.assertEqual(k8s.names("Deployment"), [])
        res = la.scale(4)
        self.assertEqual(
            res["created"], [m.worker_name(i) for i in range(1, 5)]
        )
        self.assertEqual(
            k8s.names("Deployment"), [m.worker_name(i) for i in range(1, 5)]
        )
        # и после teardown во время bootstrap'а — тоже
        cancel = threading.Event()
        la._boot_cancel = cancel
        la.teardown()
        self.assertTrue(cancel.is_set())
        self.assertEqual(
            la.scale(2)["created"], ["rt-worker-001", "rt-worker-002"]
        )
        k8s.get_counts.clear()
        la.bootstrap()
        self.assertEqual(la.bootstrap_status()["phase"], "done")

    def test_cancelled_maps_to_409(self):
        self.assertEqual(L.http_status(L.CancelledError("x")), 409)
        self.assertEqual(L.http_status(L.ConflictError("x")), 409)
        self.assertEqual(L.http_status(L.BadRequestError("x")), 400)
        self.assertEqual(L.http_status(L.NotFoundError("x")), 404)
        self.assertEqual(L.http_status(L.K8sApiError(500, "x")), 502)
        self.assertEqual(L.http_status(RuntimeError("x")), 500)
        self.assertEqual(
            L.error_message(L.K8sApiError(403, "Forbidden")),
            "Kubernetes API: 403 Forbidden",
        )


class StatusTest(unittest.TestCase):
    def test_status(self):
        la, k8s, r, _ = make()
        la.scale(2)
        k8s.objects[("Pod", "rt-worker-001-x")] = {
            "kind": "Pod",
            "metadata": {
                "name": "rt-worker-001-x",
                "labels": m.labels("rt-worker-001", "worker"),
            },
            "spec": {"nodeName": "astra-worker1"},
            "status": {
                "phase": "Running",
                "containerStatuses": [{"restartCount": 2}],
            },
        }
        r.set(common.hb_key("rt-worker-001"), "1", ex=15)
        r.set("rt:worker:rt-worker-001", "x")
        k8s.objects[("Pod", "foreign")] = {
            "kind": "Pod",
            "metadata": {"name": "foreign"},
        }
        os.makedirs(os.path.join(la.cfg.shared_dir, "workers"))
        with open(os.path.join(la.cfg.shared_dir, "events.log"), "w") as f:
            f.write("abc")
        open(
            os.path.join(la.cfg.shared_dir, "workers", "rt-worker-001.log"),
            "w",
        ).close()
        la.events.add('{"type":"started","worker":"rt-worker-001"}')
        st = la.status()
        json.dumps(st)  # сериализуется
        self.assertEqual(
            st["pods"],
            [
                {
                    "name": "rt-worker-001-x",
                    "node": "astra-worker1",
                    "phase": "Running",
                    "restarts": 2,
                    "role": "worker",
                }
            ],
        )
        self.assertIn(
            ("list", "Pod", "app.kubernetes.io/part-of=rt-demo"), k8s.calls
        )
        self.assertEqual(st["workers_alive"], ["rt-worker-001"])
        self.assertEqual(
            st["worker_deployments"], ["rt-worker-001", "rt-worker-002"]
        )
        self.assertEqual(st["bus"], "ok")
        self.assertEqual(st["events"][0]["type"], "started")
        paths = {f["path"]: f for f in st["shared"]["files"]}
        self.assertEqual(paths["events.log"]["size"], 3)
        self.assertTrue(paths["workers"]["dir"])
        self.assertIn("workers/rt-worker-001.log", paths)

    def test_status_survives_bus_and_k8s_errors(self):
        la, k8s, r, _ = make()
        r.down = True
        k8s.list = lambda *a, **k: (_ for _ in ()).throw(
            L.K8sApiError(500, "x")
        )
        st = la.status()
        self.assertTrue(st["bus"].startswith("down"))
        self.assertIn("500", st["k8s_error"])

    def test_list_shared_cap_and_missing(self):
        d = tempfile.mkdtemp()
        for i in range(5):
            open(os.path.join(d, f"f{i}"), "w").close()
        res = L.list_shared(d, cap=3)
        self.assertTrue(res["truncated"])
        self.assertEqual([f["path"] for f in res["files"]], ["f0", "f1", "f2"])
        self.assertEqual(L.list_shared(os.path.join(d, "nope"))["files"], [])

    def test_pod_summary_terminating(self):
        p = L.pod_summary(
            {
                "metadata": {"name": "a", "deletionTimestamp": "x"},
                "status": {"phase": "Running"},
            }
        )
        self.assertEqual(p["phase"], "Terminating")
        self.assertEqual(p["restarts"], 0)


class EventsTest(unittest.TestCase):
    def test_buffer_maxlen_and_order(self):
        buf = L.EventBuffer(maxlen=3)
        for i in range(5):
            buf.add(json.dumps({"type": "t", "n": i}))
        self.assertEqual([e["n"] for e in buf.recent()], [4, 3, 2])
        self.assertEqual(buf.add("not json")["type"], "raw")
        self.assertEqual(buf.add(b"[1]")["type"], "raw")

    def test_subscriber_receives_and_reconnects(self):
        r = FakeRedis()
        r.down = True
        attempts = []

        def factory():
            attempts.append(1)
            if len(attempts) >= 2:
                r.down = False
            return r

        buf = L.EventBuffer()
        stop = threading.Event()
        t = threading.Thread(
            target=L.run_subscriber,
            args=(factory, buf, stop),
            kwargs={"backoff_initial": 0.01},
            daemon=True,
        )
        t.start()
        deadline = time.time() + 5
        while time.time() < deadline and not r._subscribers.get(
            common.EVENTS_CHANNEL
        ):
            time.sleep(0.01)
        r.publish(
            common.EVENTS_CHANNEL, common.event_message("pong", worker="w1")
        )
        while time.time() < deadline and not buf.recent():
            time.sleep(0.01)
        stop.set()
        t.join(5)
        self.assertFalse(t.is_alive())
        self.assertGreaterEqual(len(attempts), 2)
        self.assertEqual(buf.recent()[0]["type"], "pong")


class FakeApiException(Exception):
    def __init__(self, status, reason=""):
        super().__init__(reason)
        self.status = status
        self.reason = reason


class FakeResp:
    def __init__(self, obj):
        self.data = json.dumps(obj).encode()


class RecordingApi:
    def __init__(self):
        self.calls = []
        self.store = {}

    def __getattr__(self, attr):
        def fn(*args, **kwargs):
            self.calls.append((attr, args, kwargs))
            verb = attr.split("_")[0]
            if verb == "list":
                return FakeResp({"items": [{"metadata": {"name": "a"}}]})
            if verb == "read":
                name = args[0]
                if name not in self.store:
                    raise FakeApiException(404, "NotFoundError")
                return FakeResp(self.store[name])
            if verb == "delete":
                if args[0] not in self.store:
                    raise FakeApiException(404, "NotFoundError")
                return FakeResp({})
            if verb == "create" and args[1]["metadata"]["name"] == "dup":
                raise FakeApiException(409, "ConflictError")
            return FakeResp(args[-1] if args else {})

        return fn


class K8sOpsTest(unittest.TestCase):
    def setUp(self):
        self.apps, self.core, self.batch = (
            RecordingApi(),
            RecordingApi(),
            RecordingApi(),
        )
        self.ops = L.K8sOps(
            {"apps": self.apps, "core": self.core, "batch": self.batch},
            "rt-system",
            FakeApiException,
        )

    def test_all_calls_unpreloaded_and_parsed(self):
        self.assertEqual(self.ops.list("Pod"), [{"metadata": {"name": "a"}}])
        self.ops.list("Deployment", m.WORKER_SELECTOR)
        self.assertEqual(
            self.apps.calls[-1],
            (
                "list_namespaced_deployment",
                ("rt-system",),
                {
                    "label_selector": m.WORKER_SELECTOR,
                    "_preload_content": False,
                },
            ),
        )
        self.assertIsNone(self.ops.get("Job", "nope"))
        for api in (self.apps, self.core, self.batch):
            for _, _, kw in api.calls:
                self.assertIs(kw["_preload_content"], False)

    def test_create_conflict_maps_to_error(self):
        body = {"kind": "Service", "metadata": {"name": "dup"}}
        with self.assertRaises(L.K8sApiError) as cm:
            self.ops.create(body)
        self.assertEqual(cm.exception.status, 409)
        cfg = Config()
        self.ops.create(m.bus_init_job(cfg))
        self.assertEqual(self.batch.calls[-1][0], "create_namespaced_job")
        self.assertEqual(self.batch.calls[-1][1][0], "rt-system")

    def test_delete_background(self):
        self.assertFalse(self.ops.delete("Job", "x"))
        self.batch.store["x"] = {}
        self.assertTrue(self.ops.delete("Job", "x"))
        self.assertEqual(
            self.batch.calls[-1][2],
            {"propagation_policy": "Background", "_preload_content": False},
        )

    def test_replace_carries_resource_version(self):
        self.apps.store["d"] = {
            "metadata": {"name": "d", "resourceVersion": "42"}
        }
        body = {"kind": "Deployment", "metadata": {"name": "d"}}
        self.ops.replace(body)
        name, args, _ = self.apps.calls[-1]
        self.assertEqual(name, "replace_namespaced_deployment")
        self.assertEqual(args[:2], ("d", "rt-system"))
        self.assertEqual(args[2]["metadata"]["resourceVersion"], "42")
        self.assertNotIn(
            "resourceVersion", body["metadata"]
        )  # исходный dict не изменён

    def test_patch_service(self):
        self.ops.patch({"kind": "Service", "metadata": {"name": "s"}})
        self.assertEqual(self.core.calls[-1][0], "patch_namespaced_service")


if __name__ == "__main__":
    unittest.main()
