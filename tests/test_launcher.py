"""Модульные тесты rt_demo.launcher.

Проверяются: планирование масштабирования (plan_scale, batches,
validate_count), Launcher (ensure, create_workers, scale, delete_worker,
delete_pod, broadcast, teardown, bootstrap и его отмена, status),
буфер и подписчик событий шины, отображение ошибок в HTTP-коды и
адаптер K8sOps поверх клиентов kubernetes. Kubernetes заменён FakeK8s
и RecordingApi, Redis — FakeRedis, время — FakeClock.
"""

import copy
import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Callable
from typing import Any, cast
from unittest import mock

import _path  # noqa: F401  # импорт ради побочного эффекта: app/ в sys.path
from fakes import FakeClock, FakeK8s, FakeRedis, JsonDict
from rt_demo import common, launcher
from rt_demo import manifests as m
from rt_demo.config import Config

_RT_LOG = logging.getLogger("rt_demo")


def setUpModule() -> None:
    """Глушит логгер rt_demo на время тестов модуля."""
    _RT_LOG.addHandler(logging.NullHandler())
    _RT_LOG.propagate = False


def tearDownModule() -> None:
    """Возвращает логгер rt_demo в исходное состояние."""
    _RT_LOG.handlers[:] = [
        h for h in _RT_LOG.handlers if not isinstance(h, logging.NullHandler)
    ]
    _RT_LOG.propagate = True


def ready_hook(kind: str, name: str, obj: JsonDict, n: int) -> None:
    """redis-bus готов со 2-го get, Job успешен со 2-го get."""
    if kind == "Deployment" and n >= 2:
        obj["status"] = {"readyReplicas": 1}
    if kind == "Job" and n >= 2:
        obj["status"] = {"succeeded": 1}


def join_bootstrap(la: launcher.Launcher) -> None:
    """Дожидается (до 5 с) фонового потока bootstrap launcher'а."""
    thread = la._boot_thread
    assert thread is not None, "bootstrap-поток не запускался"
    thread.join(5)


def carry_ip(body: JsonDict, ip: str | None) -> JsonDict:
    """Ожидаемый объект после replace: body и (для Service) clusterIP."""
    out = copy.deepcopy(body)
    if ip is not None:
        out["spec"]["clusterIP"] = ip
        out["spec"]["clusterIPs"] = [ip]
    return out


def make(
    cfg: Config | None = None, **kw: Any
) -> tuple[launcher.Launcher, FakeK8s, FakeRedis, FakeClock]:
    """Создаёт Launcher на FakeK8s/FakeRedis/FakeClock; kw идут в Launcher."""
    cfg = cfg or Config(
        total_workers=7,
        batch_size=3,
        batch_delay_sec=0.5,
        port_workers=2,
        shared_dir=tempfile.mkdtemp(),
    )
    k8s = FakeK8s(launcher.K8sApiError)
    r = FakeRedis()
    clock = FakeClock()
    la = launcher.Launcher(
        k8s, cfg, lambda: r, sleep=clock.sleep, clock=clock.time, **kw
    )
    return la, k8s, r, clock


def add_bus(k8s: FakeK8s, cfg: Config) -> None:
    """Кладёт Deployment redis-bus в FakeK8s без записи в k8s.calls.

    Без шины scale() отвечает ConflictError (worker'ы без неё бесполезны).
    """
    body = copy.deepcopy(m.redis_deployment(cfg))
    body.setdefault("status", {})
    k8s.objects[("Deployment", m.REDIS_NAME)] = body


class ImportTest(unittest.TestCase):
    """Ленивые импорты тяжёлых зависимостей."""

    def test_no_heavy_imports(self) -> None:
        """Импорт launcher не тянет kubernetes, redis и flask.

        Проверяется в отдельном процессе: в общем процессе тестов flask
        мог загрузить test_http (в образе, где flask есть).
        """
        code = (
            "import sys; import rt_demo.launcher, rt_demo.dashboard; "
            "print(','.join(m for m in ('kubernetes', 'redis', 'flask') "
            "if m in sys.modules))"
        )
        out = subprocess.run(
            [sys.executable, "-c", code],
            cwd=os.path.dirname(os.path.abspath(__file__)),
            env=dict(os.environ, PYTHONPATH=_path.APP_DIR),
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(out.stdout.strip(), "")


class PlanScaleTest(unittest.TestCase):
    """Чистые функции планирования: plan_scale, batches, validate_count."""

    def test_grow_from_gaps(self) -> None:
        """При росте создаются недостающие номера, включая пропуски."""
        create, delete = launcher.plan_scale(
            ["rt-worker-001", "rt-worker-003"], 5
        )
        self.assertEqual(create, [2, 4, 5])
        self.assertEqual(delete, [])

    def test_shrink_from_the_end(self) -> None:
        """При уменьшении удаляются worker'ы с наибольшими номерами."""
        names = [m.worker_name(i) for i in (1, 2, 3, 4, 5, 10)]
        create, delete = launcher.plan_scale(names, 2)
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

    def test_zero_deletes_all_and_ignores_foreign(self) -> None:
        """count=0 удаляет всех worker'ов, чужие имена не трогает."""
        create, delete = launcher.plan_scale(
            ["rt-worker-002", "redis-bus", "rt-worker-x"], 0
        )
        self.assertEqual((create, delete), ([], ["rt-worker-002"]))

    def test_mixed(self) -> None:
        """Одновременно заполняет пропуски и удаляет лишние."""
        create, delete = launcher.plan_scale(
            ["rt-worker-002", "rt-worker-009"], 3
        )
        self.assertEqual((create, delete), ([1, 3], ["rt-worker-009"]))

    def test_parse_index(self) -> None:
        """parse_worker_index принимает rt-worker-NNN (NNN>0), иначе None."""
        self.assertEqual(launcher.parse_worker_index("rt-worker-012"), 12)
        self.assertEqual(launcher.parse_worker_index("rt-worker-1000"), 1000)
        for bad in (
            "rt-worker-000",
            "rt-worker-1",
            "rt-worker-01a",
            "x-rt-worker-001",
            "",
            None,
        ):
            # None передаётся намеренно (устойчивость к мусору на входе),
            # хотя аннотация — str; cast лишь успокаивает mypy.
            self.assertIsNone(launcher.parse_worker_index(cast(str, bad)), bad)

    def test_batches(self) -> None:
        """Функция batches режет список на пачки заданного размера."""
        self.assertEqual(
            launcher.batches([1, 2, 3, 4, 5, 6, 7], 3),
            [[1, 2, 3], [4, 5, 6], [7]],
        )
        self.assertEqual(launcher.batches([], 5), [])

    def test_validate_count(self) -> None:
        """validate_count принимает 0..200 (и строку), остальное -> 400."""
        self.assertEqual(launcher.validate_count(0), 0)
        self.assertEqual(launcher.validate_count(200), 200)
        self.assertEqual(launcher.validate_count("7"), 7)
        for bad in (-1, 201, "x", None, 1.5, True, [3]):
            with self.assertRaises(launcher.BadRequestError, msg=repr(bad)):
                launcher.validate_count(bad)

    def test_validate_count_strings(self) -> None:
        """Строки: только ASCII-цифры, прочее -> BadRequestError (не 500).

        '²' и '٣' — isdigit() истинно, но int() их не принимает
        (ValueError) или принимает не-ASCII цифры; оба случая -> 400.
        """
        self.assertEqual(launcher.validate_count(" 5 "), 5)
        for bad in ("²", "٣", "-1", "1e3", "", " ", "+5", "5.0", "1_0"):
            with self.subTest(value=bad):
                with self.assertRaises(launcher.BadRequestError):
                    launcher.validate_count(bad)


class EnsureTest(unittest.TestCase):
    """Создание или обновление объекта: Launcher.ensure()."""

    def test_create_then_replace_deployment(self) -> None:
        """Deployment создаётся, а при повторе заменяется (replace)."""
        la, k8s, _, _ = make()
        body = m.redis_deployment(la.cfg)
        self.assertEqual(la.ensure(body), "created")
        self.assertEqual(la.ensure(body), "replaced")

    def test_service_replaced_keeps_cluster_ip(self) -> None:
        """Service заменяется целиком: старые порты исчезают (M5).

        clusterIP (неизменяемое поле) переносится из текущего объекта,
        иначе API отверг бы replace; resourceVersion не передаётся
        (безусловное обновление).
        """
        la, k8s, _, _ = make()
        body = m.redis_service(la.cfg)
        la.ensure(body)
        stored = k8s.objects[("Service", m.REDIS_NAME)]
        ip = stored["spec"]["clusterIP"]
        stored["spec"]["ports"].append({"name": "stale", "port": 1})
        self.assertEqual(la.ensure(body), "replaced")
        self.assertNotIn(("patch", "Service", m.REDIS_NAME), k8s.calls)
        new = k8s.objects[("Service", m.REDIS_NAME)]
        self.assertEqual(new["spec"]["ports"], body["spec"]["ports"])
        self.assertEqual(new["spec"]["clusterIP"], ip)
        self.assertNotIn("clusterIP", body["spec"])  # body не изменён

    def test_fake_rejects_blind_service_replace(self) -> None:
        """Фейк, как API, отвергает replace Service без clusterIP (422)."""
        la, k8s, _, _ = make()
        body = m.redis_service(la.cfg)
        la.ensure(body)
        with self.assertRaises(launcher.K8sApiError) as cm:
            k8s.replace(body)
        self.assertEqual(cm.exception.status, 422)

    def test_carry_over(self) -> None:
        """carry_over переносит IP-поля Service, но не resourceVersion."""
        current = {
            "kind": "Service",
            "metadata": {"name": "s", "resourceVersion": "7"},
            "spec": {
                "clusterIP": "10.0.0.5",
                "clusterIPs": ["10.0.0.5"],
                "ipFamilies": ["IPv4"],
                "ipFamilyPolicy": "SingleStack",
                "ports": [{"port": 1}],
            },
        }
        body = {
            "kind": "Service",
            "metadata": {"name": "s"},
            "spec": {"ports": [{"port": 2}]},
        }
        out = launcher.carry_over(body, current)
        self.assertNotIn("resourceVersion", out["metadata"])
        self.assertEqual(
            out["spec"],
            {
                "clusterIP": "10.0.0.5",
                "clusterIPs": ["10.0.0.5"],
                "ipFamilies": ["IPv4"],
                "ipFamilyPolicy": "SingleStack",
                "ports": [{"port": 2}],
            },
        )
        self.assertEqual(body["metadata"], {"name": "s"})
        dep = launcher.carry_over(
            {"kind": "Deployment", "metadata": {"name": "d"}, "spec": {}},
            {
                "metadata": {"resourceVersion": "3"},
                "spec": {"clusterIP": "x"},
            },
        )
        self.assertEqual(dep["spec"], {})
        self.assertNotIn("resourceVersion", dep["metadata"])
        # resourceVersion из самого body тоже отбрасывается.
        stale = launcher.carry_over(
            {
                "kind": "Deployment",
                "metadata": {"name": "d", "resourceVersion": "1"},
            },
            {"metadata": {"resourceVersion": "3"}},
        )
        self.assertNotIn("resourceVersion", stale["metadata"])

    def test_replace_conflict_retried(self) -> None:
        """409 на первых replace -> повторный GET и replace, успех.

        Итог совпадает с body, у Service сохраняется clusterIP.
        """
        for body_fn in (m.redis_deployment, m.redis_service):
            with self.subTest(kind=body_fn.__name__):
                la, k8s, _, _ = make()
                body = body_fn(la.cfg)
                la.ensure(body)
                key = (body["kind"], body["metadata"]["name"])
                ip = k8s.objects[key].get("spec", {}).get("clusterIP")
                k8s.conflict_replace = launcher.ENSURE_REPLACE_ATTEMPTS - 1
                k8s.calls.clear()
                self.assertEqual(la.ensure(body), "replaced")
                replaces = [c for c in k8s.calls if c[0] == "replace"]
                self.assertEqual(
                    len(replaces), launcher.ENSURE_REPLACE_ATTEMPTS
                )
                obj = k8s.objects[key]
                self.assertEqual(obj["spec"].get("clusterIP"), ip)
                expected = carry_ip(body, ip)
                self.assertEqual(obj["spec"], expected["spec"])
                self.assertEqual(
                    obj["metadata"]["labels"], body["metadata"]["labels"]
                )

    def test_replace_conflict_exhausted(self) -> None:
        """409 на всех попытках -> K8sApiError(409) после 3 replace."""
        self.assertEqual(launcher.ENSURE_REPLACE_ATTEMPTS, 3)
        la, k8s, _, _ = make()
        body = m.redis_deployment(la.cfg)
        la.ensure(body)
        k8s.conflict_replace = 100
        k8s.calls.clear()
        with self.assertRaises(launcher.K8sApiError) as cm:
            la.ensure(body)
        self.assertEqual(cm.exception.status, 409)
        self.assertEqual([c[0] for c in k8s.calls].count("replace"), 3)

    def test_replace_conflict_then_vanished(self) -> None:
        """409 на replace, затем объект исчез -> create."""
        la, k8s, _, _ = make()
        body = m.redis_deployment(la.cfg)
        la.ensure(body)
        key = ("Deployment", m.REDIS_NAME)
        k8s.conflict_replace = 1
        real_replace = k8s.replace

        def replace_then_delete(b: JsonDict) -> JsonDict:
            """Отвечает 409 и удаляет объект (гонка с удалением)."""
            try:
                return real_replace(b)
            finally:
                k8s.objects.pop(key, None)

        with mock.patch.object(k8s, "replace", replace_then_delete):
            self.assertEqual(la.ensure(body), "created")
        self.assertIn(key, k8s.objects)

    def test_fake_conditional_replace(self) -> None:
        """Фейк, как API: rv в body — условное обновление, без rv — нет."""
        la, k8s, _, _ = make()
        body = m.redis_deployment(la.cfg)
        la.ensure(body)
        stale = dict(
            body, metadata=dict(body["metadata"], resourceVersion="0")
        )
        with self.assertRaises(launcher.K8sApiError) as cm:
            k8s.replace(stale)
        self.assertEqual(cm.exception.status, 409)
        k8s.replace(body)  # без resourceVersion — безусловно

    def test_recreate_if_deleted_meanwhile(self) -> None:
        """409, но объект исчез до чтения -> повторный create."""
        la, k8s, _, _ = make()
        body = m.redis_deployment(la.cfg)
        la.ensure(body)
        real_get = k8s.get

        def vanished(kind: str, name: str) -> JsonDict | None:
            """Удаляет объект перед чтением (гонка с удалением)."""
            k8s.objects.pop((kind, name), None)
            return real_get(kind, name)

        with mock.patch.object(k8s, "get", vanished):
            self.assertEqual(la.ensure(body), "created")

    def test_other_errors_propagate(self) -> None:
        """Ошибки API, кроме 409, пробрасываются наружу."""
        la, k8s, _, _ = make()
        k8s.fail_create[("Deployment", m.REDIS_NAME)] = 403
        with self.assertRaises(launcher.K8sApiError) as cm:
            la.ensure(m.redis_deployment(la.cfg))
        self.assertEqual(cm.exception.status, 403)


class CreateWorkersTest(unittest.TestCase):
    """Создание worker'ов пачками: create_workers()."""

    def test_batches_and_sleep_between(self) -> None:
        """Пачки по batch_size с паузой между ними; Service у первых."""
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

    def test_sleep_happens_between_batch_creations(self) -> None:
        """Пауза идёт строго между созданием объектов соседних пачек."""
        la, k8s, _, _ = make()
        order = []
        la.sleep = lambda s: order.append("sleep")
        orig = k8s.create

        def recording_create(body: JsonDict) -> JsonDict:
            """Записывает «D001»/«S001» и вызывает настоящий create."""
            order.append(body["kind"][0] + body["metadata"]["name"][-3:])
            return orig(body)

        with mock.patch.object(k8s, "create", recording_create):
            la.create_workers([1, 2, 3, 4])
        self.assertEqual(
            order, ["D001", "S001", "D002", "S002", "D003", "sleep", "D004"]
        )

    def test_existing_workers_replaced(self) -> None:
        """Повторное создание заменяет и Deployment, и Service."""
        la, k8s, _, _ = make()
        la.create_workers([1])
        la.create_workers([1])
        self.assertIn(("replace", "Deployment", "rt-worker-001"), k8s.calls)
        self.assertIn(("replace", "Service", "rt-worker-001"), k8s.calls)


class ScaleTest(unittest.TestCase):
    """Масштабирование числа worker'ов: scale()."""

    def test_scale_up_and_down(self) -> None:
        """Метод scale создаёт недостающих и удаляет лишних worker'ов."""
        la, k8s, _, clock = make()
        add_bus(k8s, la.cfg)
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
        self.assertEqual(
            k8s.names("Deployment"), [m.REDIS_NAME, "rt-worker-001"]
        )
        self.assertEqual(k8s.names("Service"), ["rt-worker-001"])

    def test_scale_fills_gap(self) -> None:
        """Метод scale восполняет пропавший Deployment по WORKER_SELECTOR."""
        la, k8s, _, _ = make()
        add_bus(k8s, la.cfg)
        la.scale(3)
        k8s.delete("Deployment", "rt-worker-002")
        k8s.calls.clear()
        self.assertEqual(la.scale(3)["created"], ["rt-worker-002"])
        self.assertIn(("list", "Deployment", m.WORKER_SELECTOR), k8s.calls)

    def test_orphan_service_removed(self) -> None:
        """Service без Deployment'а удаляется при scale."""
        la, k8s, _, _ = make()
        add_bus(k8s, la.cfg)
        la.scale(2)
        k8s.delete("Deployment", "rt-worker-002")
        la.scale(1)
        self.assertEqual(k8s.names("Service"), ["rt-worker-001"])

    def test_non_worker_untouched(self) -> None:
        """scale(0) не трогает объекты, не являющиеся worker'ами."""
        la, k8s, _, _ = make()
        la.ensure(m.redis_deployment(la.cfg))
        la.scale(0)
        self.assertEqual(k8s.names("Deployment"), [m.REDIS_NAME])

    def test_bad_count(self) -> None:
        """Число сверх max_workers -> 400 без вызовов API."""
        la, k8s, _, _ = make(max_workers=10)
        with self.assertRaises(launcher.BadRequestError):
            la.scale(11)
        self.assertEqual(k8s.calls, [])


class SingleOpsTest(unittest.TestCase):
    """Точечные операции: удаление worker'а/пода, broadcast, teardown."""

    def test_delete_worker(self) -> None:
        """delete_worker удаляет Deployment и Service, проверяет имя."""
        la, k8s, _, _ = make()
        add_bus(k8s, la.cfg)
        la.scale(3)
        self.assertEqual(
            la.delete_worker("rt-worker-001"),
            {"name": "rt-worker-001", "deployment": True, "service": True},
        )
        self.assertEqual(la.delete_worker("rt-worker-003")["service"], False)
        with self.assertRaises(launcher.NotFoundError):
            la.delete_worker("rt-worker-050")
        for bad in ("redis-bus", "rt-launcher", "../x", "rt-worker-1"):
            with self.assertRaises(launcher.BadRequestError):
                la.delete_worker(bad)

    def test_delete_worker_takes_scale_lock(self) -> None:
        """delete_worker ждёт освобождения блокировки scale."""
        la, k8s, _, _ = make()
        add_bus(k8s, la.cfg)
        la.scale(1)
        done = threading.Event()
        with la._scale_lock:

            def delete_and_flag() -> None:
                """Удаляет worker'а и отмечает завершение."""
                la.delete_worker("rt-worker-001")
                done.set()

            t = threading.Thread(target=delete_and_flag)
            t.start()
            self.assertFalse(done.wait(0.1))
            self.assertIn(("Deployment", "rt-worker-001"), k8s.objects)
        t.join(5)
        self.assertTrue(done.is_set())
        self.assertNotIn(("Deployment", "rt-worker-001"), k8s.objects)

    def test_delete_pod(self) -> None:
        """delete_pod удаляет только поды rt-demo, проверяет имя."""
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
        with self.assertRaises(launcher.NotFoundError):
            la.delete_pod("missing")
        with self.assertRaises(launcher.BadRequestError):
            la.delete_pod("other")
        with self.assertRaises(launcher.BadRequestError):
            la.delete_pod("Bad/Name")

    def test_broadcast(self) -> None:
        """Метод broadcast шлёт в rt:commands только разрешённые команды."""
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
            with self.assertRaises(launcher.BadRequestError):
                la.broadcast(bad)

    def test_teardown_keeps_launcher(self) -> None:
        """Метод teardown удаляет всё по TEARDOWN_SELECTOR кроме launcher'а."""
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
    """Развёртывание стенда: bootstrap() и start_bootstrap()."""

    def test_full_order(self) -> None:
        """Порядок: redis, его готовность, Job, конец Job, worker'ы."""
        la, k8s, _, clock = make()
        k8s.status_hook = ready_hook
        la.bootstrap()
        st = la.bootstrap_status()
        self.assertEqual((st["phase"], st["error"]), ("done", None))
        mut = [c for c in k8s.calls if c[0] in ("create", "delete", "replace")]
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
        # Job создаётся только после готовности redis,
        # worker'ы — только после завершения Job.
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

    def test_rerun_is_idempotent_and_recreates_job(self) -> None:
        """Повторный bootstrap обновляет объекты и ждёт исчезновения Job."""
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
        self.assertIn(("replace", "Service", m.REDIS_NAME), k8s.calls)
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

    def test_redis_timeout(self) -> None:
        """Неготовый redis по таймауту даёт error без создания Job."""
        la, k8s, _, clock = make()  # redis никогда не станет готов
        la.bootstrap()
        st = la.bootstrap_status()
        self.assertEqual(st["phase"], "error")
        self.assertIn("redis-bus", st["error"])
        self.assertGreaterEqual(clock.now, launcher.REDIS_READY_TIMEOUT)
        self.assertNotIn(("create", "Job", m.BUS_INIT_NAME), k8s.calls)

    def _job_run(
        self, job_statuses: list[JsonDict]
    ) -> tuple[launcher.Launcher, FakeK8s]:
        """Запускает bootstrap, где Job по очереди проходит status'ы.

        Последний элемент job_statuses повторяется для всех следующих get.
        Возвращает (launcher, FakeK8s) после завершения bootstrap.
        """
        la, k8s, _, _ = make()

        def hook(kind: str, name: str, obj: JsonDict, n: int) -> None:
            """Делает redis готовым, а Job — по списку job_statuses."""
            if kind == "Deployment":
                obj["status"] = {"readyReplicas": 1}
            if kind == "Job":
                obj["status"] = job_statuses[min(n, len(job_statuses)) - 1]

        k8s.status_hook = hook
        la.bootstrap()
        return la, k8s

    def test_job_failed_condition(self) -> None:
        """Условие Failed у Job даёт error без создания worker'ов."""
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

    def test_job_failed_above_backoff_limit_without_condition(self) -> None:
        """При failed > backoffLimit без условия Failed — error."""
        la, _ = self._job_run([{}, {"failed": 7}])
        self.assertEqual(la.bootstrap_status()["phase"], "error")

    def test_job_failed_equal_backoff_limit_still_waits(self) -> None:
        """При failed == backoffLimit ждём последнюю попытку Job."""
        # failed == backoffLimit: последняя попытка ещё может пройти
        # (Minor #2).
        la, k8s = self._job_run(
            [{}, {"failed": 6}, {"failed": 6, "succeeded": 1}]
        )
        self.assertEqual(la.bootstrap_status()["phase"], "done")
        self.assertIn("rt-worker-001", k8s.names("Deployment"))

    def test_job_timeout(self) -> None:
        """Незавершённый Job по таймауту даёт error."""
        la, k8s, _, clock = make()
        k8s.status_hook = lambda kind, name, obj, n: obj.__setitem__(
            "status", {"readyReplicas": 1} if kind == "Deployment" else {}
        )
        la.bootstrap()
        self.assertEqual(la.bootstrap_status()["phase"], "error")
        self.assertGreaterEqual(clock.now, launcher.JOB_DONE_TIMEOUT)

    def test_start_bootstrap_rejects_concurrent(self) -> None:
        """Второй start_bootstrap при идущем запуске отклоняется."""
        la, k8s, _, _ = make()
        gate = threading.Event()
        entered = threading.Event()

        def slow(cancel: threading.Event | None = None) -> None:
            """Заменяет bootstrap: ждёт gate и завершается фазой done."""
            entered.set()
            gate.wait(5)
            la._finish("done", None)

        with mock.patch.object(la, "bootstrap", slow):
            self.assertTrue(la.start_bootstrap())
            entered.wait(5)
            self.assertFalse(la.start_bootstrap())
            self.assertTrue(la.bootstrap_status()["running"])
            gate.set()
            join_bootstrap(la)
            self.assertFalse(la.bootstrap_status()["running"])
            self.assertTrue(la.start_bootstrap())
            join_bootstrap(la)
        self.assertEqual(la.bootstrap_status()["runs"], 2)

    def test_teardown_cancels_running_bootstrap(self) -> None:
        """Взведённый cancel переводит bootstrap в cancelled."""
        la, k8s, _, _ = make()
        cancel = threading.Event()
        cancel.set()
        la.bootstrap(cancel)
        self.assertEqual(la.bootstrap_status()["phase"], "cancelled")
        self.assertIsNone(la._boot_cancel)
        # отменённый до начала bootstrap ничего не создаёт (m-1)
        self.assertFalse([c for c in k8s.calls if c[0] == "create"])

    def test_teardown_before_bootstrap_thread_starts(self) -> None:
        """Регрессия m-1: teardown до t.start() — bootstrap ничего не создаёт.

        start_bootstrap запускает поток после выхода из _boot_lock;
        teardown в этот промежуток видит ещё не живой поток и не ждёт
        его. Поток, стартовавший после teardown, должен сразу
        остановиться по cancel.
        """
        la, k8s, _, _ = make()
        k8s.status_hook = ready_hook
        with mock.patch.object(threading.Thread, "start"):
            self.assertTrue(la.start_bootstrap())
        thread = la._boot_thread
        assert thread is not None
        la.teardown()
        thread.start()
        thread.join(5)
        self.assertEqual(la.bootstrap_status()["phase"], "cancelled")
        self.assertFalse([c for c in k8s.calls if c[0] == "create"])
        self.assertEqual(k8s.names("Deployment"), [])

    def test_cancel_between_workers_stops_creation(self) -> None:
        """Отмена посреди пачки: следующий worker уже не создаётся."""
        la, k8s, _, _ = make()
        cancel = threading.Event()

        def hook(body: JsonDict) -> None:
            """Взводит cancel при создании первого worker'а."""
            if body["metadata"]["name"] == m.worker_name(1):
                cancel.set()

        k8s.create_hook = hook
        with self.assertRaises(launcher.CancelledError):
            la.create_workers([1, 2, 3], cancel=cancel)
        created = [c[2] for c in k8s.calls if c[0] == "create"]
        self.assertEqual(created, [m.worker_name(1)])

    def test_teardown_during_bootstrap_thread(self) -> None:
        """Teardown во время фонового bootstrap отменяет его до Job."""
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
        join_bootstrap(la)
        # bootstrap завершился как cancelled, затем teardown -> torn-down
        self.assertEqual(la.bootstrap_status()["phase"], "torn-down")
        self.assertNotIn(("create", "Job", m.BUS_INIT_NAME), k8s.calls)

    def _paused_bootstrap(
        self, **kw: Any
    ) -> tuple[launcher.Launcher, FakeK8s, threading.Event]:
        """Запускает bootstrap, приостановленный на create Service redis-bus.

        Это промежуток между ensure() фазы redis, где _scale_lock не
        взят. Возвращает (launcher, FakeK8s, gate); bootstrap продолжится
        после gate.set().
        """
        la, k8s, _, _ = make(**kw)
        k8s.status_hook = ready_hook
        gate = threading.Event()
        entered = threading.Event()

        def hook(body: JsonDict) -> None:
            """Останавливает поток bootstrap на создании Service шины."""
            if (body["kind"], body["metadata"]["name"]) == (
                "Service",
                m.REDIS_NAME,
            ):
                entered.set()
                gate.wait(10)

        k8s.create_hook = hook
        self.assertTrue(la.start_bootstrap())
        self.assertTrue(entered.wait(5), "bootstrap не дошёл до Service")
        return la, k8s, gate

    def test_teardown_waits_for_bootstrap(self) -> None:
        """Регрессия I4: после teardown не остаётся объектов bootstrap'а.

        Bootstrap стоит между ensure(Deployment) и ensure(Service)
        redis-bus. Teardown обязан дождаться остановки bootstrap и только
        потом перечислять и удалять объекты; иначе Service, созданный
        после удаления, пережил бы teardown.
        """
        la, k8s, gate = self._paused_bootstrap()
        result: dict[str, Any] = {}

        def run_teardown() -> None:
            """Вызывает teardown в отдельном потоке (как HTTP-запрос)."""
            result["res"] = la.teardown()

        t = threading.Thread(target=run_teardown, daemon=True)
        t.start()
        deadline = time.monotonic() + 5
        while la._boot_cancel is not None and not la._boot_cancel.is_set():
            if time.monotonic() > deadline:
                self.fail("teardown не взвёл флаг отмены")
            time.sleep(0.005)
        # teardown ждёт bootstrap, пока тот стоит.
        t.join(0.2)
        self.assertTrue(t.is_alive(), "teardown не ждёт bootstrap")
        gate.set()
        t.join(5)
        self.assertFalse(t.is_alive())
        join_bootstrap(la)
        self.assertEqual(la.bootstrap_status()["phase"], "torn-down")
        for kind in ("Deployment", "Service", "Job"):
            self.assertEqual(k8s.names(kind), [], kind)
        self.assertIn(m.REDIS_NAME, result["res"]["deleted"]["Service"])

    def test_teardown_conflict_if_bootstrap_hangs(self) -> None:
        """Bootstrap не остановился за таймаут -> ConflictError, не удаляем."""
        la, k8s, gate = self._paused_bootstrap(teardown_join_timeout=0.1)
        try:
            with self.assertRaises(launcher.ConflictError):
                la.teardown()
            self.assertNotIn(("delete", "Deployment", m.REDIS_NAME), k8s.calls)
        finally:
            gate.set()
            join_bootstrap(la)
        self.assertEqual(la.bootstrap_status()["phase"], "cancelled")
        # После остановки bootstrap teardown проходит.
        la.teardown()
        self.assertEqual(k8s.names("Deployment"), [])

    def test_teardown_sets_torn_down(self) -> None:
        """После teardown фаза bootstrap — torn-down, ошибка сброшена."""
        la, k8s, _, _ = make()
        la._finish("error", "старая ошибка")
        la.teardown()
        st = la.status()["bootstrap"]
        self.assertEqual((st["phase"], st["error"]), ("torn-down", None))
        self.assertFalse(st["running"])

    def test_scale_conflict_after_teardown(self) -> None:
        """Без шины scale -> ConflictError, ничего не создаёт; bootstrap чинит.

        Регрессия прогона 2026-12-19: после teardown POST /api/workers
        создавал worker'ов без redis-bus.
        """
        la, k8s, _, _ = make()
        k8s.status_hook = ready_hook
        la.bootstrap()
        la.teardown()
        self.assertEqual(la.bootstrap_status()["phase"], "torn-down")
        k8s.calls.clear()
        with self.assertRaises(launcher.ConflictError) as cm:
            la.scale(4)
        self.assertEqual(str(cm.exception), launcher.BUS_MISSING_HINT)
        self.assertEqual(
            str(cm.exception),
            "шина не развёрнута, выполните POST /api/bootstrap",
        )
        self.assertEqual(launcher.http_status(cm.exception), 409)
        self.assertEqual(k8s.names("Deployment"), [])
        self.assertEqual(k8s.names("Service"), [])
        self.assertEqual(
            [c for c in k8s.calls if c[0] in ("create", "replace", "delete")],
            [],
        )
        # после нового bootstrap scale снова работает
        k8s.get_counts.clear()
        la.bootstrap()
        self.assertEqual(la.bootstrap_status()["phase"], "done")
        res = la.scale(4)
        self.assertEqual(res["created"], [])
        self.assertEqual(res["deleted"], [m.worker_name(i) for i in (7, 6, 5)])
        self.assertEqual(la.scale(5)["created"], [m.worker_name(5)])

    def test_scale_down_without_bus_allowed(self) -> None:
        """Без шины уменьшение разрешено, увеличение -> ConflictError (409).

        Уменьшение никого не создаёт, поэтому шина для него не нужна;
        409 — только когда пришлось бы создавать worker'ов.
        """
        la, k8s, _, _ = make()
        k8s.status_hook = ready_hook
        la.bootstrap()
        del k8s.objects[("Deployment", m.REDIS_NAME)]  # шина пропала
        k8s.calls.clear()
        with self.assertRaises(launcher.ConflictError) as cm:
            la.scale(8)
        self.assertEqual(launcher.http_status(cm.exception), 409)
        self.assertEqual(
            [c for c in k8s.calls if c[0] in ("create", "replace", "delete")],
            [],
        )
        res = la.scale(4)
        self.assertEqual(res["created"], [])
        self.assertEqual(res["deleted"], [m.worker_name(i) for i in (7, 6, 5)])
        self.assertEqual(
            k8s.names("Deployment"), [m.worker_name(i) for i in (1, 2, 3, 4)]
        )
        # та же цель — тоже без шины (создавать нечего)
        self.assertEqual(
            la.scale(4), {"count": 4, "created": [], "deleted": []}
        )
        self.assertEqual(
            la.scale(0)["deleted"], [m.worker_name(i) for i in (4, 3, 2, 1)]
        )
        # после teardown (worker'ов нет) scale 0 — тоже не 409
        self.assertEqual(
            la.scale(0), {"count": 0, "created": [], "deleted": []}
        )
        with self.assertRaises(launcher.ConflictError):
            la.scale(1)

    def test_scale_works_after_teardown_during_bootstrap(self) -> None:
        """Teardown посреди bootstrap не ломает следующий bootstrap и scale."""
        # Регрессия Important #1: свой cancel у каждого запуска.
        la, k8s, _, _ = make()
        k8s.status_hook = ready_hook
        cancel = threading.Event()
        la._boot_cancel = cancel
        la.teardown()
        self.assertTrue(cancel.is_set())
        la.bootstrap()
        self.assertEqual(la.bootstrap_status()["phase"], "done")
        self.assertEqual(
            la.scale(2)["deleted"], [m.worker_name(i) for i in range(7, 2, -1)]
        )

    def test_cancelled_maps_to_409(self) -> None:
        """Ошибки отображаются в HTTP-коды и текст сообщения."""
        self.assertEqual(
            launcher.http_status(launcher.CancelledError("x")), 409
        )
        self.assertEqual(
            launcher.http_status(launcher.ConflictError("x")), 409
        )
        self.assertEqual(
            launcher.http_status(launcher.BadRequestError("x")), 400
        )
        self.assertEqual(
            launcher.http_status(launcher.NotFoundError("x")), 404
        )
        self.assertEqual(
            launcher.http_status(launcher.K8sApiError(500, "x")), 502
        )
        self.assertEqual(launcher.http_status(RuntimeError("x")), 500)
        self.assertEqual(
            launcher.error_message(launcher.K8sApiError(403, "Forbidden")),
            "Kubernetes API: 403 Forbidden",
        )


class CsrfCheckTest(unittest.TestCase):
    """Проверка заголовка X-RT-Demo: csrf_error() (I1)."""

    def test_safe_methods_pass(self) -> None:
        """GET/HEAD/OPTIONS проходят без заголовка."""
        for method in ("GET", "HEAD", "OPTIONS", "get"):
            with self.subTest(method=method):
                self.assertIsNone(launcher.csrf_error(method, None))

    def test_mutating_need_header(self) -> None:
        """POST/PUT/PATCH/DELETE без X-RT-Demo: 1 -> текст ошибки."""
        self.assertEqual(launcher.CSRF_HEADER, "X-RT-Demo")
        for method in ("POST", "DELETE", "PUT", "PATCH", "post"):
            for value in (None, "", "0", "true", " 2 "):
                with self.subTest(method=method, value=value):
                    err = launcher.csrf_error(method, value)
                    self.assertIsNotNone(err)
                    self.assertIn("X-RT-Demo", str(err))
            with self.subTest(method=method, value="1"):
                self.assertIsNone(launcher.csrf_error(method, "1"))
                self.assertIsNone(launcher.csrf_error(method, " 1 "))

    def test_forbidden_maps_to_403(self) -> None:
        """ForbiddenError -> HTTP 403."""
        self.assertEqual(
            launcher.http_status(launcher.ForbiddenError("x")), 403
        )
        # не OSError: обработчики ошибок ввода-вывода его не перехватят
        self.assertFalse(issubclass(launcher.ForbiddenError, OSError))


class StatusTest(unittest.TestCase):
    """Сводка состояния: status(), list_shared(), pod_summary()."""

    def test_status(self) -> None:
        """Метод status собирает поды, worker'ов, шину, события и файлы."""
        la, k8s, r, _ = make()
        add_bus(k8s, la.cfg)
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
        la.shared.refresh()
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
        self.assertEqual(st["events"][0]["seq"], 1)
        self.assertEqual(st["events_seq"], 1)
        paths = {f["path"]: f for f in st["shared"]["files"]}
        self.assertEqual(paths["events.log"]["size"], 3)
        self.assertTrue(paths["workers"]["dir"])
        self.assertIn("workers/rt-worker-001.log", paths)

    def test_status_survives_bus_and_k8s_errors(self) -> None:
        """Ошибки шины и Kubernetes попадают в status, а не наружу."""
        la, k8s, r, _ = make()
        r.down = True

        def failing_list(
            kind: str, selector: str | None = None
        ) -> list[JsonDict]:
            """Имитирует ошибку Kubernetes API при любом list."""
            raise launcher.K8sApiError(500, "x")

        with mock.patch.object(k8s, "list", failing_list):
            st = la.status()
        self.assertTrue(st["bus"].startswith("down"))
        self.assertIn("500", st["k8s_error"])

    def test_list_shared_cap_and_missing(self) -> None:
        """list_shared ограничивает число файлов и терпит нет папки."""
        d = tempfile.mkdtemp()
        for i in range(5):
            open(os.path.join(d, f"f{i}"), "w").close()
        res = launcher.list_shared(d, cap=3)
        self.assertTrue(res["truncated"])
        self.assertEqual([f["path"] for f in res["files"]], ["f0", "f1", "f2"])
        self.assertEqual(
            launcher.list_shared(os.path.join(d, "nope"))["files"], []
        )

    def test_status_does_not_touch_filesystem(self) -> None:
        """status() берёт список общей папки только из кэша (I2)."""
        la, _, _, _ = make()
        with (
            mock.patch.object(
                launcher, "list_shared", side_effect=AssertionError("listdir")
            ),
            mock.patch.object(
                os, "listdir", side_effect=AssertionError("listdir")
            ),
        ):
            st = la.status()
        self.assertFalse(st["shared"]["available"])
        self.assertEqual(st["shared"]["dir"], la.cfg.shared_dir)

    def test_pod_summary_terminating(self) -> None:
        """Под с deletionTimestamp отображается как Terminating."""
        p = launcher.pod_summary(
            {
                "metadata": {"name": "a", "deletionTimestamp": "x"},
                "status": {"phase": "Running"},
            }
        )
        self.assertEqual(p["phase"], "Terminating")
        self.assertEqual(p["restarts"], 0)


class SharedCacheTest(unittest.TestCase):
    """Кэш списка общей папки и его фоновый поток (I2)."""

    def make_cache(
        self, lister: Callable[[str], JsonDict]
    ) -> tuple[launcher.SharedCache, FakeClock]:
        """SharedCache на каталоге /x с часами FakeClock."""
        clock = FakeClock()
        cache = launcher.SharedCache(
            "/x",
            lister=lister,
            clock=clock.time,
            interval=3.0,
            stale_after=10.0,
        )
        return cache, clock

    @staticmethod
    def listing(n: int = 1) -> JsonDict:
        """Результат list_shared с n файлами."""
        return {
            "dir": "/x",
            "files": [
                {"path": f"f{i}", "size": 0, "mtime": 0.0, "dir": False}
                for i in range(n)
            ],
            "truncated": False,
            "error": None,
        }

    def test_before_first_refresh(self) -> None:
        """До первого обновления папка недоступна, список пуст."""
        cache, _ = self.make_cache(lambda base: self.listing())
        snap = cache.snapshot()
        self.assertFalse(snap["available"])
        self.assertIsNone(snap["age"])
        self.assertEqual(snap["files"], [])
        self.assertIn("ещё не получен", snap["unavailable"])
        json.dumps(snap)

    def test_fresh_then_stale(self) -> None:
        """Свежий список доступен; старше stale_after — NFS не отвечает."""
        cache, clock = self.make_cache(lambda base: self.listing(2))
        cache.refresh()
        clock.now += 10.0
        snap = cache.snapshot()
        self.assertTrue(snap["available"])
        self.assertIsNone(snap["unavailable"])
        self.assertEqual(snap["age"], 10.0)
        self.assertEqual(len(snap["files"]), 2)
        clock.now += 0.5
        snap = cache.snapshot()
        self.assertFalse(snap["available"])
        self.assertIn("NFS не отвечает", snap["unavailable"])
        self.assertIn("10", snap["unavailable"])
        # Последний известный список остаётся видимым.
        self.assertEqual(len(snap["files"]), 2)

    def test_lister_exception_kept_as_error(self) -> None:
        """Исключение lister'а — в error, время успеха не обновляется."""
        calls: list[int] = []

        def lister(base: str) -> JsonDict:
            """Первый вызов успешен, следующие падают."""
            calls.append(1)
            if len(calls) > 1:
                raise OSError("Stale file handle")
            return self.listing()

        cache, clock = self.make_cache(lister)
        cache.refresh()
        clock.now += 11.0
        cache.refresh()
        snap = cache.snapshot()
        self.assertIn("Stale file handle", snap["error"])
        self.assertFalse(snap["available"])
        self.assertEqual(snap["age"], 11.0)

    def test_hung_lister_blocks_only_its_thread(self) -> None:
        """Зависший listdir держит только фоновый поток (один на кэш)."""
        gate = threading.Event()
        calls: list[int] = []

        def lister(base: str) -> JsonDict:
            """Первый вызов успешен, второй «висит» до gate."""
            calls.append(1)
            if len(calls) > 1:
                gate.wait(10)
            return self.listing()

        clock = FakeClock()
        cache = launcher.SharedCache(
            "/x", lister=lister, clock=clock.time, interval=0.01
        )
        stop = threading.Event()
        threads_before = threading.active_count()
        cache.start(stop)
        cache.start(stop)  # повторный start не создаёт второй поток
        try:
            deadline = time.monotonic() + 5
            while len(calls) < 2 and time.monotonic() < deadline:
                time.sleep(0.005)
            self.assertEqual(len(calls), 2)
            self.assertEqual(threading.active_count(), threads_before + 1)
            clock.now += 60.0
            t0 = time.monotonic()
            snap = cache.snapshot()
            self.assertLess(time.monotonic() - t0, 0.5)
            self.assertFalse(snap["available"])
            self.assertIn("NFS не отвечает", snap["unavailable"])
            time.sleep(0.05)
            self.assertEqual(len(calls), 2)  # новых обновлений не было
        finally:
            stop.set()
            gate.set()

    def test_real_listing(self) -> None:
        """По умолчанию lister — list_shared на настоящем каталоге."""
        d = tempfile.mkdtemp()
        open(os.path.join(d, "a"), "w").close()
        cache = launcher.SharedCache(d)
        cache.refresh()
        snap = cache.snapshot()
        self.assertTrue(snap["available"])
        self.assertEqual([f["path"] for f in snap["files"]], ["a"])


class EventsTest(unittest.TestCase):
    """Буфер событий шины и фоновый подписчик."""

    def test_buffer_maxlen_and_order(self) -> None:
        """EventBuffer хранит maxlen последних, новые первыми; не-JSON: raw."""
        buf = launcher.EventBuffer(maxlen=3)
        for i in range(5):
            buf.add(json.dumps({"type": "t", "n": i}))
        self.assertEqual([e["n"] for e in buf.recent()], [4, 3, 2])
        self.assertEqual(buf.add("not json")["type"], "raw")
        self.assertEqual(buf.add(b"[1]")["type"], "raw")

    def test_buffer_seq_monotonic(self) -> None:
        """Seq растёт на 1 с каждым add и приходит в recent()."""
        buf = launcher.EventBuffer()
        seqs = [
            buf.add(json.dumps({"type": "t", "n": i}))["seq"] for i in range(4)
        ]
        self.assertEqual(seqs, [1, 2, 3, 4])
        self.assertEqual([e["seq"] for e in buf.recent()], [4, 3, 2, 1])
        # seq из самого события не принимается: нумерует launcher
        self.assertEqual(buf.add('{"type":"t","seq":100}')["seq"], 5)
        self.assertEqual(buf.add("not json")["seq"], 6)

    def test_buffer_seq_survives_eviction(self) -> None:
        """Вытеснение из кольца не сбрасывает и не сдвигает нумерацию."""
        buf = launcher.EventBuffer(maxlen=3)
        for i in range(5):
            buf.add(json.dumps({"type": "t", "n": i}))
        self.assertEqual(
            [(e["n"], e["seq"]) for e in buf.recent()],
            [(4, 5), (3, 4), (2, 3)],
        )
        self.assertEqual(buf.add('{"type":"t"}')["seq"], 6)

    def test_buffer_seq_threads(self) -> None:
        """Параллельные add дают уникальные номера 1..N без пропусков."""
        buf = launcher.EventBuffer(maxlen=1000)

        def worker() -> None:
            """Добавляет 100 событий."""
            for _ in range(100):
                buf.add('{"type":"t"}')

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        self.assertEqual(
            sorted(e["seq"] for e in buf.recent()), list(range(1, 401))
        )

    def test_status_events_seq(self) -> None:
        """status()["events_seq"] — последний seq, 0 без событий."""
        la, _, _, _ = make()
        self.assertEqual(la.status()["events_seq"], 0)
        la.events.add('{"type":"pong"}')
        la.events.add('{"type":"pong"}')
        st = la.status()
        self.assertEqual(st["events_seq"], 2)
        self.assertEqual(st["events"][0]["seq"], 2)

    def test_status_events_epoch(self) -> None:
        """events_epoch постоянен в процессе и свой у каждого launcher'а.

        По смене epoch demo.sh узнаёт о перезапуске, даже если новый
        launcher уже набрал seq не меньше запомненного.
        """
        la, _, _, _ = make()
        epoch = la.status()["events_epoch"]
        self.assertRegex(epoch, r"^[0-9a-f]{32}$")
        la.events.add('{"type":"pong"}')
        self.assertEqual(la.status()["events_epoch"], epoch)
        la2, _, _, _ = make()  # «перезапущенный» launcher
        self.assertNotEqual(la2.status()["events_epoch"], epoch)
        self.assertNotEqual(
            launcher.EventBuffer().epoch, launcher.EventBuffer().epoch
        )

    def test_subscriber_receives_and_reconnects(self) -> None:
        """run_subscriber переподключается и складывает события в буфер."""
        r = FakeRedis()
        r.down = True
        attempts = []

        def factory() -> FakeRedis:
            """Возвращает шину, которая оживает со второй попытки."""
            attempts.append(1)
            if len(attempts) >= 2:
                r.down = False
            return r

        buf = launcher.EventBuffer()
        stop = threading.Event()
        t = threading.Thread(
            target=launcher.run_subscriber,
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


class FakeApiError(Exception):
    """Заменитель kubernetes ApiException (status, reason)."""

    def __init__(self, status: int, reason: str = "") -> None:
        """Создаёт ошибку с HTTP-статусом и причиной."""
        super().__init__(reason)
        self.status = status
        self.reason = reason


class FakeResp:
    """Заменитель ответа urllib3 при _preload_content=False."""

    def __init__(self, obj: object) -> None:
        """Сохраняет obj как JSON-байты в data."""
        self.data = json.dumps(obj).encode()


class RecordingApi:
    """Заменитель *V1Api: записывает вызовы, отвечает по префиксу метода."""

    def __init__(self) -> None:
        """Создаёт пустые журнал вызовов и хранилище объектов."""
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.store: dict[str, JsonDict] = {}

    def __getattr__(self, attr: str) -> Callable[..., FakeResp]:
        """Возвращает фейковый метод API с именем attr."""

        def fn(*args: Any, **kwargs: Any) -> FakeResp:
            """Записывает вызов и имитирует list/read/delete/create."""
            self.calls.append((attr, args, kwargs))
            verb = attr.split("_")[0]
            if verb == "list":
                return FakeResp({"items": [{"metadata": {"name": "a"}}]})
            if verb == "read":
                name = args[0]
                if name not in self.store:
                    raise FakeApiError(404, "NotFound")
                return FakeResp(self.store[name])
            if verb == "delete":
                if args[0] not in self.store:
                    raise FakeApiError(404, "NotFound")
                return FakeResp({})
            if verb == "create" and args[1]["metadata"]["name"] == "dup":
                raise FakeApiError(409, "Conflict")
            return FakeResp(args[-1] if args else {})

        return fn


class K8sOpsTest(unittest.TestCase):
    """Адаптер K8sOps поверх клиентов kubernetes."""

    def setUp(self) -> None:
        """Создаёт K8sOps на трёх RecordingApi."""
        self.apps, self.core, self.batch = (
            RecordingApi(),
            RecordingApi(),
            RecordingApi(),
        )
        self.ops = launcher.K8sOps(
            {"apps": self.apps, "core": self.core, "batch": self.batch},
            "rt-system",
            FakeApiError,
        )

    def test_all_calls_unpreloaded_and_parsed(self) -> None:
        """Все вызовы идут с _preload_content=False, ответ разбирается."""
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

    def test_create_conflict_maps_to_error(self) -> None:
        """ApiException 409 -> K8sApiError(409); Job создаётся в batch API."""
        body = {"kind": "Service", "metadata": {"name": "dup"}}
        with self.assertRaises(launcher.K8sApiError) as cm:
            self.ops.create(body)
        self.assertEqual(cm.exception.status, 409)
        cfg = Config()
        self.ops.create(m.bus_init_job(cfg))
        self.assertEqual(self.batch.calls[-1][0], "create_namespaced_job")
        self.assertEqual(self.batch.calls[-1][1][0], "rt-system")

    def test_delete_background(self) -> None:
        """Метод delete использует Background и возвращает False при 404."""
        self.assertFalse(self.ops.delete("Job", "x"))
        self.batch.store["x"] = {}
        self.assertTrue(self.ops.delete("Job", "x"))
        self.assertEqual(
            self.batch.calls[-1][2],
            {"propagation_policy": "Background", "_preload_content": False},
        )

    def test_replace_sends_body_as_is(self) -> None:
        """Метод replace — один PUT replace_namespaced_* без чтения."""
        body = {
            "kind": "Service",
            "metadata": {"name": "s", "resourceVersion": "42"},
        }
        self.ops.replace(body)
        self.assertEqual(len(self.core.calls), 1)
        name, args, _ = self.core.calls[-1]
        self.assertEqual(name, "replace_namespaced_service")
        self.assertEqual(args, ("s", "rt-system", body))

    def test_no_patch_method(self) -> None:
        """Патчей нет: K8sOps не умеет patch (RBAC без verb patch)."""
        self.assertFalse(hasattr(self.ops, "patch"))


if __name__ == "__main__":
    unittest.main()
