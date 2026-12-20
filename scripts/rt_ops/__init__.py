"""rt_ops: операционные сценарии стенда rt-demo (deploy, demo, teardown).

Пакет на stdlib Python 3.11; запускается через ``scripts/rt-ops.py``
(обёртки ``scripts/{deploy,demo,teardown}.sh``). Весь ввод-вывод идёт
через :class:`rt_ops.runtime.Runtime`, поэтому сценарии тестируются
in-process с фейками.

Модули каркаса:

* ``constants`` — namespace, порт launcher'а, заголовок CSRF, селекторы;
* ``errors`` — OpsError/UsageError (``ОШИБКА: …`` и код выхода);
* ``runtime`` — Runtime и интерфейсы CommandRunner, Transport,
  TcpConnector, Clock с настоящими реализациями;
* ``console`` — Console (say/note/step/cmd/warn/ask) и Checks (✓/✗);
* ``waiting`` — poll: повторять до результата или таймаута;
* ``cli`` — разбор подкоманды и коды выхода.
"""
