"""E2E: nginx фронтенда с конфигом проекта перед учебным бэкендом (Docker).

Поднимает сеть, контейнер `backend` с учебным HTTP-сервером (python:3.14-slim,
только стандартная библиотека) и nginx:stable-alpine с frontend/nginx.conf.
Проверяет то, что конфиг обещает браузеру и бэкенду: заголовок Authorization
доходит до бэкенда, ответные заголовки — до клиента, соединение с бэкендом
переиспользуется (keep-alive), документация проксируется, статика отдаётся,
после пересоздания бэкенда с другим адресом nginx продолжает проксировать.

Нужно: запущенный Docker (образы nginx:stable-alpine и python:3.14-slim
скачиваются при первом запуске). Запуск:
    python -X utf8 tests/test_nginx_proxy.py
"""
import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

NETWORK = "nginx-proxy-test"
BACKEND = "nginx-proxy-test-backend"
NGINX = "nginx-proxy-test-nginx"
SQUATTER = "nginx-proxy-test-squatter"
PROBE_IMAGE = "python:3.14-slim"
NGINX_IMAGE = "nginx:stable-alpine"
# NGINX_CONF — для проверки другого файла тем же сценарием (например, прежней конфигурации)
NGINX_CONF = Path(os.environ.get("NGINX_CONF", "frontend/nginx.conf"))
DOCKERFILE = Path("backend/Dockerfile")

# Учебный бэкенд: на любой GET отвечает JSON с путём, заголовком Authorization и
# портом соединения, с двумя заголовками ответа, которые должны дойти до клиента.
PROBE_PY = r'''import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Probe(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # keep-alive — как у uvicorn

    def do_GET(self):
        body = json.dumps(
            {
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
                # Порт соединения, по которому пришёл запрос: равен у двух запросов —
                # nginx переиспользовал соединение с бэкендом.
                "peer": self.client_address[1],
            }
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("WWW-Authenticate", "Negotiate c2VydmVy")
        self.send_header("Set-Cookie", "docs_ai_session=probe; Path=/api; HttpOnly; SameSite=strict")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass


ThreadingHTTPServer(("0.0.0.0", 8000), Probe).serve_forever()
'''


def run(*args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=timeout, check=False
    )


def checked(*args: str, timeout: int = 120) -> str:
    result = run(*args, timeout=timeout)
    if result.returncode != 0:
        raise RuntimeError(f"docker {' '.join(args[:3])}…: {result.stderr.strip()}")
    return result.stdout


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Client:
    """Клиент nginx; каждый запрос — новое соединение (как отдельные обращения браузера)."""

    def __init__(self, port: int):
        self.port = port

    def get(self, path: str, headers: dict[str, str] | None = None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            connection.request("GET", path, headers=headers or {})
            response = connection.getresponse()
            response_headers = {
                name.lower(): value for name, value in response.getheaders()
            }
            return (
                response.status,
                response_headers,
                response.read().decode("utf-8", "replace"),
            )
        finally:
            connection.close()


def backend_ip() -> str:
    # Имя сети содержит дефис: в шаблон его передают через index, а не как ключ
    template = '{{with index .NetworkSettings.Networks "' + NETWORK + '"}}{{.IPAddress}}{{end}}'
    return checked("inspect", "-f", template, BACKEND).strip()


def start_probe() -> None:
    """Учебный бэкенд — фоновой командой в контейнере (после docker start его нужно заново)."""
    checked("exec", "-d", BACKEND, "python", "/tmp/backend_probe.py")


def copy_to(container: str, source: str, target: str) -> None:
    result = run("cp", source, f"{container}:{target}")
    if result.returncode != 0:
        raise RuntimeError(f"docker cp {source}: {result.stderr.strip()}")


def wait_backend_up() -> None:
    """Учебный бэкенд отвечает внутри своего контейнера."""
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        probe = run(
            "exec", BACKEND, "python", "-c",
            "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/probe')",
        )
        if probe.returncode == 0:
            return
        time.sleep(0.5)
    raise RuntimeError("учебный бэкенд не поднялся")


def wait_ready(client: Client, timeout: float = 30.0):
    """Ждать, пока nginx снова отдаёт /api/probe с кодом 200."""
    deadline = time.monotonic() + timeout
    last = (0, "", "")
    while time.monotonic() < deadline:
        try:
            last = client.get("/api/probe")
        except OSError:  # nginx ещё не слушает или соединение сброшено
            pass
        if last[0] == 200:
            return last
        time.sleep(1)
    return last


def cleanup() -> None:
    run("rm", "-f", BACKEND, NGINX, SQUATTER)
    run("network", "rm", NETWORK)


def pin_single_worker(work_dir: str) -> None:
    """Оставить в nginx один воркер вместо `worker_processes auto`.

    Пул keep-alive у каждого воркера свой. При 16 воркерах три запроса подряд
    почти всегда попадают в разные, у каждого пул пуст — проверка была бы лотереей.
    Остальное в /etc/nginx/nginx.conf остаётся от образа.
    """
    main_conf = checked("exec", NGINX, "cat", "/etc/nginx/nginx.conf")
    patched, replaced = re.subn(r"worker_processes\s+auto;", "worker_processes  1;", main_conf)
    assert replaced == 1, "в образе изменился /etc/nginx/nginx.conf — не найден worker_processes"
    path = Path(work_dir) / "nginx.conf"
    path.write_text(patched, encoding="utf-8", newline="\n")
    copy_to(NGINX, str(path), "/etc/nginx/nginx.conf")


def check_timeouts_ordered() -> None:
    """Бэкенд держит свободное соединение дольше пула nginx: первым закрывает nginx.

    Иначе POST-запрос может попасть в соединение, которое бэкенд уже закрывает,
    и получить 502: nginx повторяет только запросы без побочных эффектов.
    """
    nginx = NGINX_CONF.read_text(encoding="utf-8")
    dockerfile = DOCKERFILE.read_text(encoding="utf-8")
    nginx_timeout = re.search(r"keepalive_timeout\s+(\d+)s", nginx)
    backend_timeout = re.search(r'--timeout-keep-alive", "(\d+)"', dockerfile)
    assert nginx_timeout and backend_timeout, (
        "нет keepalive_timeout (nginx.conf) или --timeout-keep-alive (Dockerfile)"
    )
    assert int(backend_timeout.group(1)) > int(nginx_timeout.group(1)), (
        f"бэкенд ({backend_timeout.group(1)} с) закрывает свободное соединение раньше "
        f"nginx ({nginx_timeout.group(1)} с)"
    )


def main() -> int:
    cleanup()
    probe_dir = tempfile.mkdtemp(prefix="krb-nginx-probe-")
    port = free_port()
    try:
        checked("network", "create", NETWORK)
        # Учебный бэкенд: тот же адрес, что в nginx.conf, — имя `backend`, порт 8000
        checked("run", "-d", "--name", BACKEND, "--network", NETWORK,
                "--network-alias", "backend", PROBE_IMAGE, "sleep", "infinity")
        probe_path = Path(probe_dir) / "backend_probe.py"
        probe_path.write_text(PROBE_PY, encoding="utf-8", newline="\n")
        copy_to(BACKEND, str(probe_path), "/tmp/backend_probe.py")
        start_probe()
        wait_backend_up()

        checked("run", "-d", "--name", NGINX, "--network", NETWORK,
                "-p", f"127.0.0.1:{port}:80", NGINX_IMAGE)
        # Файлы копируются, а не монтируются: как в test_gss_negotiate.py,
        # чтобы не зависеть от настроек общих папок Docker Desktop.
        copy_to(NGINX, str(NGINX_CONF), "/etc/nginx/conf.d/default.conf")
        pin_single_worker(probe_dir)
        test = run("exec", NGINX, "nginx", "-t")
        assert test.returncode == 0 and "successful" in (test.stdout + test.stderr), (
            test.stdout + test.stderr
        )
        # Перезапуск, а не reload: старые воркеры ещё немного обслуживают запросы
        # по прежней конфигурации.
        checked("restart", NGINX)

        client = Client(port)
        status, _, body = wait_ready(client)
        assert status == 200, f"nginx не отвечает после старта: {status} {body}"

        # 1. nginx принял конфигурацию проекта (nginx -t)
        print("1. nginx -t: конфигурация корректна")

        # 2. Authorization доходит до бэкенда без изменений
        status, _, body = client.get("/api/auth/whoami", {"Authorization": "NegOTiate dGVzdA=="})
        assert status == 200, body
        assert json.loads(body)["authorization"] == "NegOTiate dGVzdA==", body
        print("2. Authorization доходит до бэкенда как есть")

        # 3. Ответные заголовки бэкенда доходят до клиента
        _, headers, _ = client.get("/api/auth/whoami")
        assert headers.get("www-authenticate") == "Negotiate c2VydmVy", headers
        assert "docs_ai_session=probe" in headers.get("set-cookie", ""), headers
        print("3. WWW-Authenticate и Set-Cookie доходят до клиента")

        # 4. keep-alive: соединение с бэкендом живёт между запросами
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        one_client = []
        for _ in range(3):
            connection.request("GET", "/api/probe")
            response = connection.getresponse()
            one_client.append(json.loads(response.read())["peer"])
        connection.close()
        assert len(set(one_client)) == 1, (
            f"одно клиентское соединение, а соединения с бэкендом разные: {one_client}"
        )
        # Новые клиентские соединения берут соединение с бэкендом из пула nginx.
        # Пауза: nginx возвращает соединение в пул, когда обработает закрытие клиента.
        pooled = []
        for _ in range(3):
            time.sleep(0.5)
            pooled.append(json.loads(client.get("/api/probe")[2])["peer"])
        assert len(set(pooled)) == 1, f"запросы пошли по разным соединениям: {pooled}"
        print(f"4. keep-alive: запросы идут по одному соединению с бэкендом (порт {pooled[0]})")

        # 5. Документация проксируется, статика отдаётся
        for path in ("/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"):
            status, _, body = client.get(path)
            assert status == 200 and json.loads(body)["path"] == path, (path, status, body)
        status, _, text = client.get("/chat/123")
        assert status == 200 and "nginx" in text.lower(), (status, text[:200])  # index.html образа
        print("5. /docs, /docs/, /redoc, /openapi.json проксируются; статика отдаётся")

        # 6. Бэкенд пересоздан с другим адресом: nginx продолжает проксировать
        old_ip = backend_ip()
        checked("stop", BACKEND)
        checked("run", "-d", "--name", SQUATTER, "--network", NETWORK,
                PROBE_IMAGE, "sleep", "infinity")  # занимает освободившийся адрес
        checked("start", BACKEND)
        start_probe()
        new_ip = backend_ip()
        assert new_ip != old_ip, "адрес бэкенда не изменился — проверка ничего не доказывает"
        status, _, body = wait_ready(client)  # nginx заново резолвит имя за valid=10s
        assert status == 200, f"после смены адреса бэкенда: {status} {body}"
        print(f"6. бэкенд сменил адрес ({old_ip} → {new_ip}): nginx работает без перезапуска")

        check_timeouts_ordered()
        print("7. бэкенд держит свободное соединение дольше пула nginx")
    finally:
        cleanup()
        shutil.rmtree(probe_dir, ignore_errors=True)

    print("NGINX-PROXY-OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
