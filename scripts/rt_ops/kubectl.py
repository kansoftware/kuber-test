"""Вызовы kubectl через :class:`~rt_ops.runtime.CommandRunner`.

Заменяет ``K="kubectl -n $NS"`` и хелперы demo.sh:

* строка под ``set -e`` — :meth:`Kubectl.must` (вывод наследуется,
  ошибка — выход с кодом команды); :meth:`Kubectl.inherit` — то же
  без выхода;
* ``run "$K …"`` — :meth:`Kubectl.show` (строка ``$ kubectl -n NS …``,
  вывод команды, при ошибке ``(команда завершилась с кодом N)``);
* ``worker_deploy_count`` — :meth:`Kubectl.count` (ошибка — 0);
* ``live_pods`` (jsonpath + awk) — :meth:`Kubectl.live_pods`;
* ``$K get … -o jsonpath=…`` — :meth:`Kubectl.jsonpath`.
"""

import shlex
from dataclasses import dataclass

from rt_ops.console import YELLOW, Console
from rt_ops.errors import CommandFailedError
from rt_ops.runtime import Completed, Runtime

# Поля pod'а через «|»: имя, узел, фаза, deletionTimestamp (как в demo.sh).
POD_JSONPATH = (
    "{range .items[*]}{.metadata.name}|{.spec.nodeName}"
    '|{.status.phase}|{.metadata.deletionTimestamp}{"\\n"}{end}'
)


@dataclass(frozen=True)
class Pod:
    """Pod, который не удаляется: имя, узел, фаза."""

    name: str
    node: str
    phase: str


def parse_pods(text: str) -> list[Pod]:
    """Разбирает вывод POD_JSONPATH: без пустых имён и deletionTimestamp.

    Terminating pod тоже имеет phase Running, поэтому удаляемые pod'ы
    отсеиваются по deletionTimestamp.
    """
    pods: list[Pod] = []
    for line in text.splitlines():
        f = line.split("|")
        f += [""] * (4 - len(f))
        if f[0] and not f[3]:
            pods.append(Pod(f[0], f[1], f[2]))
    return pods


class Kubectl:
    """kubectl с namespace ns; вывод show — через Console."""

    def __init__(
        self, rt: Runtime, ns: str, con: Console | None = None
    ) -> None:
        """Привязывает к runtime rt и namespace ns."""
        self._rt = rt
        self.ns = ns
        self._con = con if con is not None else Console(rt)

    def argv(self, *args: str, namespaced: bool = True) -> list[str]:
        """Полная команда: ``kubectl [-n NS] args…``."""
        prefix = ["kubectl", "-n", self.ns] if namespaced else ["kubectl"]
        return prefix + list(args)

    def capture(
        self,
        *args: str,
        namespaced: bool = True,
        timeout: float | None = None,
    ) -> Completed:
        """Выполняет команду, захватывая stdout/stderr."""
        return self._rt.runner.run(
            self.argv(*args, namespaced=namespaced), timeout=timeout
        )

    def inherit(
        self, *args: str, namespaced: bool = True, stdin: str | None = None
    ) -> int:
        """Выполняет команду с унаследованным stdout/stderr; код выхода.

        Для долгих команд (delete, rollout): вывод не буферизуется.
        """
        res = self._rt.runner.run(
            self.argv(*args, namespaced=namespaced),
            stdin_text=stdin,
            capture=False,
        )
        return res.rc

    def must(
        self, *args: str, namespaced: bool = True, stdin: str | None = None
    ) -> None:
        """Как строка под ``set -e``: ошибка — выход с кодом команды.

        Вывод наследуется; код ≠ 0 — :class:`CommandFailedError`.
        """
        rc = self.inherit(*args, namespaced=namespaced, stdin=stdin)
        if rc != 0:
            raise CommandFailedError(rc)

    def show(self, *args: str, namespaced: bool = True) -> int:
        """Как ``run "$K …"`` в demo.sh: показать, выполнить, вывести.

        Печатает ``$ kubectl -n NS …`` (аргументы в shell-кавычках),
        stdout команды — в stdout, stderr — в stderr. Код ≠ 0 —
        ``(команда завершилась с кодом N)``; сценарий не прерывается.
        Возвращает код команды.
        """
        argv = self.argv(*args, namespaced=namespaced)
        self._con.cmd(shlex.join(argv))
        res = self._rt.runner.run(argv)
        for stream, text in (
            (self._rt.stdout, res.out),
            (self._rt.stderr, res.err),
        ):
            if text:
                stream.write(text)
                stream.flush()
        if res.rc != 0:
            self._con.print(f"(команда завершилась с кодом {res.rc})", YELLOW)
        return res.rc

    def count(self, kind: str, selector: str) -> int:
        """Число объектов kind по selector; ошибка kubectl — 0."""
        res = self.capture("get", kind, "-l", selector, "--no-headers")
        if res.rc != 0:
            return 0
        return len(res.out.splitlines())

    def jsonpath(
        self, *args: str, expr: str, namespaced: bool = True
    ) -> str | None:
        """``kubectl get args… -o jsonpath=expr``; ошибка — None."""
        res = self.capture(
            "get", *args, "-o", f"jsonpath={expr}", namespaced=namespaced
        )
        return res.out if res.rc == 0 else None

    def ready_replicas(self, deploy: str) -> int:
        """Поле readyReplicas Deployment'а; нет, ошибка или мусор — 0."""
        text = self.jsonpath("deploy", deploy, expr="{.status.readyReplicas}")
        try:
            return int((text or "").strip() or 0)
        except ValueError:
            return 0

    def live_pods(self, selector: str) -> list[Pod]:
        """Pod'ы по selector, кроме удаляемых (как live_pods в demo.sh).

        Ошибка kubectl не прерывает сценарий: разбирается то, что пришло.
        """
        res = self.capture(
            "get", "pods", "-l", selector, "-o", f"jsonpath={POD_JSONPATH}"
        )
        return parse_pods(res.out)
