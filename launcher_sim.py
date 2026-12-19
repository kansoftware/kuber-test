#!/usr/init/env python3
# launcher_sim.py на node-1
import subprocess
import time
import json

NAMESPACE = "rt-system"
TOTAL_SERVICES = 30
BATCH_SIZE = 5
BATCH_DELAY_SEC = 0.5

def run_cmd(cmd):
    return subprocess.run(cmd, shell=True, capture_output=True, text=True)

print("=== [ЗАПУСКАТОР] Старт инициализации системы ===")

# 1. Перезапуск Job подготовки шины
print("[ЗАПУСКАТОР] 1/3: Запуск bus-initializer...")
run_cmd(f"kubectl delete job bus-initializer -n {NAMESPACE} --ignore-not-found")
run_cmd("kubectl apply -f init-bus-job.yaml")

# Ожидание готовности
print("[ЗАПУСКАТОР] Ожидание готовности шины...")
while True:
    res = run_cmd(f"kubectl get job bus-initializer -n {NAMESPACE} -o jsonpath='{{.status.succeeded}}'")
    if res.stdout.strip() == "1":
        print("[ЗАПУСКАТОР] Шина данных подтвердила готовность!")
        break
    time.sleep(1)

# 2. Дозированный запуск сервисов в кластере
print(f"[ЗАПУСКАТОР] 2/3: Дозированный пуск {TOTAL_SERVICES} сервисов (пачками по {BATCH_SIZE})...")

for i in range(1, TOTAL_SERVICES + 1):
    svc_name = f"rt-worker-{i:03d}"

    # Первые 3 сервиса открывают порты NodePort (10001, 10002, 10003)
    has_port = (i <= 3)
    port_num = 10000 + i if has_port else 0

    # Код для контейнера
    python_code = f"""
import socket, time
print('[{svc_name}] Запущен и подключен к шине.')
if {has_port}:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(('0.0.0.0', {port_num}))
    s.listen(5)
    print('[{svc_name}] Слушаю входящий порт {port_num}...')
    while True:
        conn, addr = s.accept()
        conn.sendall(b'RT-SYSTEM-OK: Hello from {svc_name}\\n')
        conn.close()
else:
    while True:
        time.sleep(10)
"""

    # Описание Deployment через словарь Python
    deployment = {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {
            "name": svc_name,
            "namespace": NAMESPACE
        },
        "spec": {
            "replicas": 1,
            "selector": {
                "matchLabels": {"app": svc_name}
            },
            "template": {
                "metadata": {"labels": {"app": svc_name}},
                "spec": {
                    "tolerations": [
                        {
                            "key": "node.kubernetes.io/not-ready",
                            "operator": "Exists",
                            "effect": "NoExecute",
                            "tolerationSeconds": 10
                        },
                        {
                            "key": "node.kubernetes.io/unreachable",
                            "operator": "Exists",
                            "effect": "NoExecute",
                            "tolerationSeconds": 10
                        }
                    ],
                    "containers": [
                        {
                            "name": "worker",
                            "image": "python:3.11-alpine",
                            "command": ["python3", "-u", "-c"],
                            "args": [python_code]
                        }
                    ]
                }
            }
        }
    }

    items = [deployment]

    # Если нужен порт, добавляем Service
    if has_port:
        service = {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {
                "name": f"{svc_name}-svc",
                "namespace": NAMESPACE
            },
            "spec": {
                "type": "NodePort",
                "selector": {"app": svc_name},
                "ports": [
                    {
                        "port": port_num,
                        "targetPort": port_num,
                        "nodePort": port_num
                    }
                ]
            }
        }
        items.append(service)

    # Используем Kubernetes List в формате JSON (исключает любые ошибки YAML-парсера)
    manifest_list = {
        "apiVersion": "v1",
        "kind": "List",
        "items": items
    }

    p = subprocess.Popen(["kubectl", "apply", "-f", "-"], stdin=subprocess.PIPE, text=True)
    p.communicate(input=json.dumps(manifest_list))

    # Защита от Thundering Herd (дозирование)
    if i % BATCH_SIZE == 0:
        print(f"[ЗАПУСКАТОР] Отправлена пачка ({i}/{TOTAL_SERVICES}), пауза {BATCH_DELAY_SEC}с...")
        time.sleep(BATCH_DELAY_SEC)

print("=== [ЗАПУСКАТОР] 3/3: Все процессы успешно распределены по кластеру! ===")
