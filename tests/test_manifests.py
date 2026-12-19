"""Модульные тесты rt_demo.manifests (манифесты Kubernetes как dict).

Проверяются общие свойства всех объектов (namespace, метки, селекторы,
образ, сериализация в JSON), манифесты шины redis-bus, Job
bus-initializer, Deployment'ов worker'ов и их NodePort-Service'ов,
а также применение параметров Config.
"""

import json
import sys
import unittest

import _path  # noqa: F401  # импорт ради побочного эффекта: app/ в sys.path
from rt_demo import manifests as m
from rt_demo.config import Config
from rt_demo.manifests import Manifest

CFG = Config()
PART_OF = "app.kubernetes.io/part-of"
ROLE = "rt-demo/role"


def pod_spec(obj: Manifest) -> Manifest:
    """Возвращает spec шаблона пода Deployment'а / Job'а."""
    spec: Manifest = obj["spec"]["template"]["spec"]
    return spec


def container(obj: Manifest) -> Manifest:
    """Возвращает единственный контейнер пода (проверяет, что он один)."""
    containers = pod_spec(obj)["containers"]
    assert len(containers) == 1
    first: Manifest = containers[0]
    return first


def env_map(c: Manifest) -> dict[str, Manifest]:
    """Возвращает env контейнера как словарь имя -> элемент env."""
    return {e["name"]: e for e in c.get("env", [])}


def service(cfg: Config, i: int) -> Manifest:
    """Возвращает Service worker'а i; падает, если его быть не должно."""
    svc = m.worker_service(cfg, i)
    if svc is None:
        raise AssertionError(f"нет Service для worker'а {i}")
    return svc


def all_objects(cfg: Config = CFG) -> list[Manifest]:
    """Возвращает все манифесты стенда для конфигурации cfg."""
    objs = [m.redis_deployment(cfg), m.redis_service(cfg), m.bus_init_job(cfg)]
    for i in range(1, cfg.total_workers + 1):
        objs.append(m.worker_deployment(cfg, i))
        svc = m.worker_service(cfg, i)
        if svc is not None:
            objs.append(svc)
    return objs


class GeneralTest(unittest.TestCase):
    """Общие свойства всех манифестов."""

    def test_no_kubernetes_import(self) -> None:
        """Модуль manifests не импортирует пакет kubernetes."""
        self.assertNotIn("kubernetes", sys.modules)

    def test_json_serializable(self) -> None:
        """Все манифесты сериализуются в JSON."""
        for obj in all_objects():
            json.dumps(obj)

    def test_namespace_and_labels_on_all_objects(self) -> None:
        """У каждого объекта namespace rt-system и метки part-of/role."""
        for obj in all_objects():
            with self.subTest(name=obj["metadata"]["name"], kind=obj["kind"]):
                md = obj["metadata"]
                self.assertEqual(md["namespace"], "rt-system")
                self.assertEqual(md["labels"][PART_OF], "rt-demo")
                self.assertIn(
                    md["labels"][ROLE], ("bus", "bus-init", "worker")
                )

    def test_pod_templates_labels(self) -> None:
        """Метки шаблона пода совпадают с метками объекта."""
        for obj in all_objects():
            if obj["kind"] not in ("Deployment", "Job"):
                continue
            with self.subTest(name=obj["metadata"]["name"]):
                labels = obj["spec"]["template"]["metadata"]["labels"]
                self.assertEqual(labels["app"], obj["metadata"]["name"])
                self.assertEqual(labels[PART_OF], "rt-demo")
                self.assertEqual(labels[ROLE], obj["metadata"]["labels"][ROLE])

    def test_deployment_selector_is_app_name(self) -> None:
        """Selector Deployment'а — app=<имя>, replicas=1."""
        for obj in all_objects():
            if obj["kind"] != "Deployment":
                continue
            with self.subTest(name=obj["metadata"]["name"]):
                self.assertEqual(
                    obj["spec"]["selector"],
                    {"matchLabels": {"app": obj["metadata"]["name"]}},
                )
                self.assertEqual(obj["spec"]["replicas"], 1)

    def test_image_pull_policy_never_everywhere(self) -> None:
        """Везде образ rt-demo:1.0 с imagePullPolicy Never."""
        for obj in all_objects():
            if obj["kind"] not in ("Deployment", "Job"):
                continue
            for c in pod_spec(obj)["containers"]:
                with self.subTest(name=obj["metadata"]["name"]):
                    self.assertEqual(c["imagePullPolicy"], "Never")
                    self.assertEqual(c["image"], "rt-demo:1.0")

    def test_no_privilege_escalation_everywhere(self) -> None:
        """У каждого контейнера allowPrivilegeEscalation: false (m3)."""
        for obj in all_objects():
            if obj["kind"] not in ("Deployment", "Job"):
                continue
            spec = pod_spec(obj)
            for c in spec["containers"] + spec.get("initContainers", []):
                with self.subTest(name=obj["metadata"]["name"]):
                    self.assertEqual(
                        c["securityContext"],
                        {"allowPrivilegeEscalation": False},
                    )

    def test_env_values_are_strings(self) -> None:
        """Значения env заданы строками."""
        for obj in all_objects():
            if obj["kind"] not in ("Deployment", "Job"):
                continue
            for e in container(obj).get("env", []):
                if "value" in e:
                    self.assertIsInstance(e["value"], str, e["name"])

    def test_labels_helper(self) -> None:
        """labels() и TEARDOWN_SELECTOR дают ожидаемые метки/селектор."""
        self.assertEqual(
            m.labels("x", "worker"),
            {"app": "x", PART_OF: "rt-demo", ROLE: "worker"},
        )
        self.assertEqual(
            m.TEARDOWN_SELECTOR,
            "app.kubernetes.io/part-of=rt-demo,rt-demo/role!=launcher",
        )


class RedisTest(unittest.TestCase):
    """Манифесты шины redis-bus."""

    def test_deployment(self) -> None:
        """Deployment redis-bus: redis-server без сохранения, probe PING."""
        d = m.redis_deployment(CFG)
        self.assertEqual(d["apiVersion"], "apps/v1")
        self.assertEqual(d["kind"], "Deployment")
        self.assertEqual(d["metadata"]["name"], "redis-bus")
        self.assertEqual(d["metadata"]["labels"][ROLE], "bus")
        c = container(d)
        self.assertEqual(c["command"][0], "redis-server")
        for arg in (
            "--bind",
            "0.0.0.0",
            "--protected-mode",
            "no",
            "--save",
            "",
            "--appendonly",
        ):
            self.assertIn(arg, c["command"])
        self.assertEqual(
            c["readinessProbe"]["exec"]["command"], ["redis-cli", "ping"]
        )
        self.assertEqual(c["ports"][0]["containerPort"], 6379)

    def test_service(self) -> None:
        """Service redis-bus: ClusterIP на порту 6379."""
        s = m.redis_service(CFG)
        self.assertEqual(s["apiVersion"], "v1")
        self.assertEqual(s["kind"], "Service")
        self.assertEqual(s["metadata"]["name"], "redis-bus")
        self.assertEqual(s["spec"]["type"], "ClusterIP")
        self.assertEqual(s["spec"]["selector"], {"app": "redis-bus"})
        self.assertEqual(s["spec"]["ports"][0]["port"], 6379)
        self.assertEqual(s["spec"]["ports"][0]["targetPort"], 6379)


class BusInitJobTest(unittest.TestCase):
    """Манифест Job bus-initializer."""

    def test_job(self) -> None:
        """Job: backoffLimit 6, OnFailure, bus_init, env шины и папки."""
        j = m.bus_init_job(CFG)
        self.assertEqual(j["apiVersion"], "batch/v1")
        self.assertEqual(j["kind"], "Job")
        self.assertEqual(j["metadata"]["name"], "bus-initializer")
        self.assertEqual(j["metadata"]["labels"][ROLE], "bus-init")
        self.assertEqual(j["spec"]["backoffLimit"], 6)
        self.assertEqual(pod_spec(j)["restartPolicy"], "OnFailure")
        c = container(j)
        self.assertEqual(c["command"], ["python3", "-m", "rt_demo.bus_init"])
        env = env_map(c)
        self.assertEqual(env["REDIS_HOST"]["value"], "redis-bus")
        self.assertEqual(env["REDIS_PORT"]["value"], "6379")
        self.assertEqual(env["SHARED_DIR"]["value"], "/shared")

    def test_job_mounts_pvc(self) -> None:
        """Job монтирует PVC rt-shared в /shared."""
        j = m.bus_init_job(CFG)
        self.assert_pvc_mounted(self, j, "rt-shared", "/shared")

    @staticmethod
    def assert_pvc_mounted(
        tc: unittest.TestCase, obj: Manifest, claim: str, path: str
    ) -> None:
        """Проверяет, что под obj монтирует PVC claim в path."""
        vols = {v["name"]: v for v in pod_spec(obj)["volumes"]}
        mounts = container(obj)["volumeMounts"]
        tc.assertEqual(len(mounts), 1)
        vol = vols[mounts[0]["name"]]
        tc.assertEqual(vol["persistentVolumeClaim"]["claimName"], claim)
        tc.assertEqual(mounts[0]["mountPath"], path)


class WorkerTest(unittest.TestCase):
    """Манифест Deployment'а worker'а."""

    def test_worker_name(self) -> None:
        """worker_name() даёт rt-worker-NNN и отвергает 0."""
        self.assertEqual(m.worker_name(1), "rt-worker-001")
        self.assertEqual(m.worker_name(30), "rt-worker-030")
        self.assertEqual(m.worker_name(123), "rt-worker-123")
        with self.assertRaises(ValueError):
            m.worker_name(0)

    def test_deployment_basics(self) -> None:
        """Deployment worker'а: имя, роль и команда запуска."""
        d = m.worker_deployment(CFG, 7)
        self.assertEqual(d["kind"], "Deployment")
        self.assertEqual(d["metadata"]["name"], "rt-worker-007")
        self.assertEqual(d["metadata"]["labels"][ROLE], "worker")
        c = container(d)
        self.assertEqual(c["command"], ["python3", "-m", "rt_demo.worker"])

    def test_env_and_downward_api(self) -> None:
        """Env worker'а: имя, порт, шина, pod/node через Downward API."""
        env = env_map(container(m.worker_deployment(CFG, 2)))
        self.assertEqual(env["WORKER_NAME"]["value"], "rt-worker-002")
        self.assertEqual(env["LISTEN_PORT"]["value"], "10002")
        self.assertEqual(env["REDIS_HOST"]["value"], "redis-bus")
        self.assertEqual(env["REDIS_PORT"]["value"], "6379")
        self.assertEqual(env["SHARED_DIR"]["value"], "/shared")
        self.assertEqual(
            env["POD_NAME"]["valueFrom"]["fieldRef"]["fieldPath"],
            "metadata.name",
        )
        self.assertEqual(
            env["NODE_NAME"]["valueFrom"]["fieldRef"]["fieldPath"],
            "spec.nodeName",
        )

    def test_listen_port_zero_for_non_port_workers(self) -> None:
        """Worker без NodePort слушает порт 0 и не объявляет ports."""
        c = container(m.worker_deployment(CFG, 4))
        self.assertEqual(env_map(c)["LISTEN_PORT"]["value"], "0")
        self.assertFalse(c.get("ports"))

    def test_container_port_for_port_workers(self) -> None:
        """Первые worker'ы объявляют containerPort base_port + i."""
        for i in (1, 2, 3):
            c = container(m.worker_deployment(CFG, i))
            self.assertEqual(c["ports"][0]["containerPort"], 10000 + i)

    def test_resources(self) -> None:
        """Ресурсы worker'а: requests 10m/32Mi, limit 128Mi."""
        c = container(m.worker_deployment(CFG, 1))
        self.assertEqual(
            c["resources"],
            {
                "requests": {"cpu": "10m", "memory": "32Mi"},
                "limits": {"memory": "128Mi"},
            },
        )

    def test_tolerations(self) -> None:
        """Tolerations not-ready/unreachable: NoExecute, 10 с."""
        tol = pod_spec(m.worker_deployment(CFG, 5))["tolerations"]
        self.assertEqual(
            sorted(t["key"] for t in tol),
            ["node.kubernetes.io/not-ready", "node.kubernetes.io/unreachable"],
        )
        for t in tol:
            self.assertEqual(t["operator"], "Exists")
            self.assertEqual(t["effect"], "NoExecute")
            self.assertEqual(t["tolerationSeconds"], 10)

    def test_worker_mounts_pvc(self) -> None:
        """Worker монтирует PVC rt-shared в /shared."""
        BusInitJobTest.assert_pvc_mounted(
            self, m.worker_deployment(CFG, 9), "rt-shared", "/shared"
        )


class WorkerServiceTest(unittest.TestCase):
    """Манифест NodePort-Service'а worker'а."""

    def test_nodeports_only_first_three(self) -> None:
        """Service с NodePort 10000 + i есть только у первых трёх."""
        for i in (1, 2, 3):
            self.assertIsNotNone(m.worker_service(CFG, i))
            s = service(CFG, i)
            self.assertEqual(s["metadata"]["name"], m.worker_name(i))
            self.assertEqual(s["spec"]["type"], "NodePort")
            self.assertEqual(s["spec"]["selector"], {"app": m.worker_name(i)})
            p = s["spec"]["ports"][0]
            self.assertEqual(p["port"], 10000 + i)
            self.assertEqual(p["targetPort"], 10000 + i)
            self.assertEqual(p["nodePort"], 10000 + i)
        for i in (4, 5, 30):
            self.assertIsNone(m.worker_service(CFG, i))

    def test_port_workers_from_config(self) -> None:
        """Число worker'ов с Service берётся из port_workers."""
        cfg = Config(port_workers=1)
        self.assertIsNotNone(m.worker_service(cfg, 1))
        self.assertIsNone(m.worker_service(cfg, 2))
        env = env_map(container(m.worker_deployment(cfg, 2)))
        self.assertEqual(env["LISTEN_PORT"]["value"], "0")

    def test_custom_config_propagates(self) -> None:
        """Namespace, образ, PVC и base_port берутся из Config."""
        cfg = Config(
            namespace="ns2",
            image="img:2",
            pvc_name="pvc2",
            shared_dir="/data",
            base_port=12000,
        )
        d = m.worker_deployment(cfg, 1)
        self.assertEqual(d["metadata"]["namespace"], "ns2")
        self.assertEqual(container(d)["image"], "img:2")
        BusInitJobTest.assert_pvc_mounted(self, d, "pvc2", "/data")
        self.assertEqual(
            service(cfg, 1)["spec"]["ports"][0]["nodePort"], 12001
        )


if __name__ == "__main__":
    unittest.main()
