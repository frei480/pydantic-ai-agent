"""E2E: доменный вход (Kerberos SPNEGO) на локальном KDC в контейнере.

Поднимает одноразовый контейнер с образом backend: внутри — мини-KDC
(realm TEST.LOCAL), keytab HTTP/localhost и сам бэкенд в режиме
AUTH_MODE=kerberos. accept_negotiate_token из app/auth.py проверяется
настоящими клиентами: curl --negotiate (как браузер), SPNEGO-токен
в обёртке RFC 4178 и «сырой» Kerberos-токен; негативные случаи — без
билета, мусорный токен и NTLM.

Нужно: запущенный Docker, интернет (apt-get krb5-kdc внутри контейнера)
и собранный образ — `docker compose build backend`. Запуск:
    python -X utf8 tests/test_gss_negotiate.py
"""
import base64
import os
import re
import subprocess
import sys
import tempfile
import time

IMAGE = os.environ.get("BACKEND_IMAGE", "pydantic-ai-agent-backend:latest")
CONTAINER = "krb-e2e-gss"
URL = "http://localhost:8000/api/auth/whoami"

# NTLM-сообщение Negotiate (тип 1): голое — так его присылают curl --ntlm и часть
# библиотек, а в SPNEGO-обёртке — так его присылают браузеры, когда не выписали
# доменный билет и перешли на NTLM.
NTLM_NEGOTIATE = base64.b64decode(
    "TlRMTVNTUAABAAAAB4IIogAAAAAAAAAAAAAAAAAAAAAFASgKAAAADw=="
)


def _der_length(size: int) -> bytes:
    if size < 128:
        return bytes([size])
    encoded = size.to_bytes((size.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(encoded)]) + encoded


def _spnego_wrapped(ntlm: bytes) -> bytes:
    """NegTokenInit (RFC 4178): механизмы Kerberos и NTLM, NTLM-сообщение в mechToken."""
    kerberos_oid = bytes.fromhex("06092a864882f712010202")
    ntlm_oid = bytes.fromhex("060a2b06010401823702020a")
    mech_types = b"\x30" + _der_length(len(kerberos_oid) + len(ntlm_oid)) + kerberos_oid + ntlm_oid
    mech_list = b"\xa0" + _der_length(len(mech_types)) + mech_types
    mech_token = b"\x04" + _der_length(len(ntlm)) + ntlm
    token_field = b"\xa2" + _der_length(len(mech_token)) + mech_token
    body = bytes.fromhex("06062b0601050502") + mech_list + token_field
    return b"\x60" + _der_length(len(body)) + body

SETUP_SH = r"""#!/bin/sh
# Локальный KDC (realm TEST.LOCAL) + principals для проверки SPNEGO-входа.
set -e
export DEBIAN_FRONTEND=noninteractive

# повторный запуск: снести прошлую базу и демоны
pkill krb5kdc 2>/dev/null || true
rm -rf /var/lib/krb5kdc/*

apt-get update -qq
apt-get install -y -qq krb5-kdc krb5-admin-server krb5-user curl >/dev/null

cat >/etc/krb5.conf <<'EOF'
[libdefaults]
    default_realm = TEST.LOCAL
    rdns = false
    dns_lookup_realm = false
    dns_lookup_kdc = false
[realms]
    TEST.LOCAL = {
        kdc = 127.0.0.1:88
    }
EOF

mkdir -p /etc/krb5kdc /var/lib/krb5kdc
cat >/etc/krb5kdc/kdc.conf <<'EOF'
[kdcdefaults]
[realms]
    TEST.LOCAL = {
        acl_file = /etc/krb5kdc/kadm5.acl
        database_name = /var/lib/krb5kdc/principal
        key_stash_file = /var/lib/krb5kdc/.k5.TEST.LOCAL
    }
EOF
touch /etc/krb5kdc/kadm5.acl
printf 'masterpw\nmasterpw\n' | kdb5_util create -r TEST.LOCAL -s

kadmin.local -r TEST.LOCAL -q 'addprinc -pw userpass testuser' >/dev/null
kadmin.local -r TEST.LOCAL -q 'addprinc -randkey HTTP/localhost' >/dev/null
kadmin.local -r TEST.LOCAL -q 'ktadd -k /tmp/http.keytab HTTP/localhost' >/dev/null
chown appuser /tmp/http.keytab
chmod 400 /tmp/http.keytab

krb5kdc -r TEST.LOCAL
ok=""
for _i in 1 2 3 4 5; do
    sleep 1
    if printf 'userpass\n' | kinit testuser@TEST.LOCAL >/dev/null 2>&1; then ok=yes; break; fi
done
if [ -z "$ok" ]; then echo "kinit не удался: KDC не поднялся"; exit 1; fi
kdestroy || true

# Минимальная документация, чтобы бэкенд прошёл preload_doc_catalogs
mkdir -p /app/docs
for product in 'TFlexCAD API' 'TFlexDOCs API'; do
    mkdir -p "/app/docs/$product"
    printf '# Оглавление %s\n\n- [Пустая страница](empty.md)\n' "$product" > "/app/docs/$product/index.md"
    printf '# Пустая страница\n' > "/app/docs/$product/empty.md"
done
mkdir -p /app/api-examples
echo "KDC готов"
"""

CLIENT_PY = r"""import base64
import sys

import gssapi
import requests

# Режимы: spnego — токен в SPNEGO-обёртке (как браузеры), raw — «сырой»
# Kerberos-токен (как requests-kerberos и другие клиенты без SPNEGO).
URL = "http://localhost:8000/api/auth/whoami"
MODE = sys.argv[1] if len(sys.argv) > 1 else "spnego"

name = gssapi.Name("HTTP/localhost@TEST.LOCAL", gssapi.NameType.kerberos_principal)
mech = gssapi.OID.from_int_seq(
    "1.3.6.1.5.5.2" if MODE == "spnego" else "1.2.840.113554.1.2.2"
)
ctx = gssapi.SecurityContext(name=name, mech=mech, usage="initiate")
token = ctx.step()
assert token, "init-токен пуст"

resp = requests.get(
    URL,
    headers={"Authorization": "Negotiate " + base64.b64encode(token).decode()},
    timeout=10,
)
print(f"{MODE}: HTTP {resp.status_code} {resp.text.strip()}")
sys.exit(0 if resp.status_code == 200 else 1)
"""

BACKEND_ENV = [
    "-e", "AUTH_MODE=kerberos",
    "-e", "KRB5_KTNAME=/tmp/http.keytab",
    "-e", "KRB5_PRINCIPAL=HTTP/localhost@TEST.LOCAL",
    "-e", "ADMIN_USERS=testuser",
    "-e", "DB_PATH=/tmp/krbtest.db",
    "-e", "DOCS_ROOT=/app/docs",
    "-e", "API_EXAMPLES_ROOT=/app/api-examples",
]
# То же окружение, но с principal, которого нет в keytab.
WRONG_PRINCIPAL_ENV = [
    "KRB5_PRINCIPAL=HTTP/other@TEST.LOCAL" if value.startswith("KRB5_PRINCIPAL=") else value
    for value in BACKEND_ENV
]


def run(*args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=timeout, check=False
    )


def sh(command: str, *, user: str | None = None, timeout: int = 120) -> str:
    args = ["exec"]
    if user:
        args += ["-u", user]
    args += [CONTAINER, "sh", "-c", command]
    result = run(*args, timeout=timeout)
    if result.returncode != 0:
        raise RuntimeError(f"sh [{command}] -> {result.returncode}: {result.stderr.strip()}")
    return result.stdout


def sh_code(command: str) -> tuple[int, str]:
    result = run("exec", CONTAINER, "sh", "-c", command)
    return result.returncode, result.stdout


def http(url: str, *flags: str) -> tuple[int, str]:
    """(код, тело) запроса curl внутри контейнера."""
    _, out = sh_code(
        f"curl -sS {url} {' '.join(flags)} -w '\\n%{{http_code}}'"
    )
    if "\n" not in out:
        return 0, out
    body, _, status = out.rpartition("\n")
    return int(status or 0), body


def image_exists() -> bool:
    return run("image", "inspect", IMAGE).returncode == 0


def cleanup() -> None:
    run("rm", "-f", CONTAINER)


def main() -> int:
    if not image_exists():
        print(f"Образ {IMAGE} не найден — соберите: docker compose build backend")
        return 2

    cleanup()
    started = run("run", "-d", "--name", CONTAINER, "--entrypoint", "sleep", IMAGE, "infinity")
    if started.returncode != 0:
        print(f"Не удалось запустить контейнер: {started.stderr.strip()}")
        return 2
    try:
        # setup.sh и client.py передаются файлами, чтобы не воевать с кавычками
        for name, content in (("setup.sh", SETUP_SH), ("client.py", CLIENT_PY)):
            host_path = os.path.join(tempfile.gettempdir(), f"krb-e2e-{name}")
            with open(host_path, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(content)
            copied = run("cp", host_path, f"{CONTAINER}:/tmp/{name}")
            os.remove(host_path)
            if copied.returncode != 0:
                raise RuntimeError(f"docker cp {name}: {copied.stderr.strip()}")

        print("Поднимаю KDC (apt + krb5kdc) ...")
        sh("sh /tmp/setup.sh", user="root", timeout=600)

        run("exec", "-d", "-u", "appuser", "-w", "/app", *BACKEND_ENV, CONTAINER,
            "sh", "-c", "python -m uvicorn app.main:app --host 0.0.0.0 --port 8000"
            " > /tmp/app.log 2>&1")
        deadline = time.monotonic() + 60
        ready = False
        while time.monotonic() < deadline:
            code, _ = http("http://localhost:8000/api/health")
            if code == 200:
                ready = True
                break
            time.sleep(1)
        if not ready:
            raise RuntimeError("бэкенд не поднялся:\n" + sh("tail -20 /tmp/app.log"))

        sh("printf 'userpass\\n' | kinit testuser@TEST.LOCAL >/dev/null"
           " && kvno HTTP/localhost@TEST.LOCAL >/dev/null")
        print("KDC и бэкенд готовы; проверки:")

        # 1. curl --negotiate — как браузер (сначала 401, затем токен)
        code, body = http(URL, "--negotiate", "-u", ":")
        assert code == 200, f"curl --negotiate: {code} {body}"
        assert '"login":"testuser"' in body and '"is_admin":true' in body, body
        print("1. curl --negotiate: 200, login=testuser, админ")

        # 2. SPNEGO-токен в обёртке RFC 4178
        result = run("exec", "-u", "appuser", CONTAINER, "python", "/tmp/client.py", "spnego")
        assert result.returncode == 0, result.stdout + result.stderr
        print(f"2. python SPNEGO: {result.stdout.strip()}")

        # 3. «Сырой» Kerberos-токен без SPNEGO-обёртки
        result = run("exec", "-u", "appuser", CONTAINER, "python", "/tmp/client.py", "raw")
        assert result.returncode == 0, result.stdout + result.stderr
        print(f"3. python raw:    {result.stdout.strip()}")

        # 4. Негативные: без билета / мусор / NTLM
        code, _ = http(URL)
        assert code == 401, f"без билета: {code}"
        code, _ = http(URL, "-H", "'Authorization: Negotiate ____'")
        assert code == 401, f"мусорный токен: {code}"
        code, _ = http(
            URL,
            "-H",
            "'Authorization: Negotiate TlRMTVNTUAABAAAAB4IIogAAAAAAAAAAAAAAAAAAAAAFASgKAAAADw=='",
        )
        assert code == 401, f"NTLM-токен: {code}"
        # NTLM внутри SPNEGO-обёртки — как браузер без доменного билета
        wrapped = base64.b64encode(_spnego_wrapped(NTLM_NEGOTIATE)).decode("ascii")
        code, _ = http(URL, "-H", f"'Authorization: Negotiate {wrapped}'")
        assert code == 401, f"NTLM в SPNEGO-обёртке: {code}"
        # В журнале — понятная причина для обоих, а не трассировка Python
        ntlm_log = sh("grep -a 'NTLM не поддерживается' /tmp/app.log | wc -l").strip()
        assert ntlm_log == "2", f"записей «NTLM не поддерживается» в журнале: {ntlm_log}"
        # grep -c выходит с кодом 1, когда совпадений нет, — поэтому через sh_code
        _, tracebacks = sh_code("grep -ac Traceback /tmp/app.log")
        assert tracebacks.strip() == "0", "в журнале трассировка Python"
        print("4. без билета, мусорный, NTLM-токен и NTLM в SPNEGO-обёртке: 401")

        # 5. Вызов без билета отвечает WWW-Authenticate: Negotiate
        headers = sh(f"curl -s -D - -o /dev/null {URL}")
        assert "www-authenticate: negotiate" in headers.lower(), headers
        print("5. 401 с WWW-Authenticate: Negotiate")

        # 6. Cookie сессии: второй запрос без билета
        code, body = http(
            URL, "--negotiate", "-u", ":", "-c", "/tmp/cj.txt", "-o", "/dev/null"
        )
        assert code == 200, f"первый запрос с cookie-jar: {code}"
        code, body = http(URL, "-b", "/tmp/cj.txt")
        assert code == 200 and '"login":"testuser"' in body, f"cookie: {code} {body}"
        print("6. cookie сессии: вход без повторного билета")

        # 7. Самопроверка python -m app.auth --check
        result = run("exec", "-u", "appuser", "-w", "/app", *BACKEND_ENV, CONTAINER,
                     "python", "-m", "app.auth", "--check")
        assert result.returncode == 0, result.stdout + result.stderr
        print("7. app.auth --check: код 0")

        # 8. Principal, которого нет в keytab: бэкенд не запускается (fail-fast) —
        # процесс останавливается, причина в журнале. timeout 15 — чтобы бэкенд без
        # этой проверки был снят (exit=124), а не работал дальше.
        started = run(
            "exec", "-u", "appuser", "-w", "/app", *WRONG_PRINCIPAL_ENV, CONTAINER,
            "sh", "-c",
            "timeout 15 python -m uvicorn app.main:app --host 127.0.0.1 --port 8001"
            " > /tmp/app-wrong.log 2>&1; echo exit=$?",
            timeout=60,
        )
        wrong_log = sh("cat /tmp/app-wrong.log")
        assert "exit=124" not in started.stdout, (
            "процесс бэкенда не завершился после отказа запуска (снят timeout);\n"
            + wrong_log[-1500:]
        )
        assert "Акцептор-учётные данные не получены" in wrong_log, wrong_log
        assert "HTTP/other@TEST.LOCAL" in wrong_log, wrong_log
        print("8. principal нет в keytab: бэкенд остановился, причина в журнале")

        # 9. Успешный вход несёт завершение SPNEGO: WWW-Authenticate: Negotiate <токен>
        headers = sh(f"curl -sS --negotiate -u : -D - -o /dev/null {URL}")
        completed = re.search(r"(?im)^www-authenticate:\s*negotiate\s+(\S+)\s*$", headers)
        assert completed is not None, headers
        assert len(completed.group(1)) >= 16, headers  # токен, а не голое «Negotiate»
        print("9. ответ 200 с WWW-Authenticate: Negotiate <токен завершения>")
    finally:
        cleanup()

    print("GSS-NEGOTIATE-OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
