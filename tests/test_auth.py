"""Проверки режимов аутентификации, сессий пользователей и зависимостей."""
import asyncio
import base64
import contextlib
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path

from httpx import ASGITransport, AsyncClient

sys.path.insert(0, "backend")

from app import config  # noqa: E402
from app.admin_content import AdminContentStore  # noqa: E402
from app.db import Database  # noqa: E402


def check_session_token_roundtrip():
    from app import auth

    secret = "s" * 64
    token = auth.sign_user_session("ivanov", int(time.time()) + 3600, secret)
    assert auth.read_user_session(token, secret) == "ivanov"

    # просроченная сессия
    expired = auth.sign_user_session("ivanov", int(time.time()) - 1, secret)
    assert auth.read_user_session(expired, secret) is None

    # изменённая подпись (подмена последнего символа подписи)
    tampered = token[:-1] + ("0" if token[-1] != "0" else "1")
    assert auth.read_user_session(tampered, secret) is None

    # подпись чужим секретом
    assert auth.read_user_session(token, "x" * 64) is None

    # мусорный токен
    assert auth.read_user_session("garbage", secret) is None
    assert auth.read_user_session("a.b.c.d", secret) is None


async def check_init_auth_modes():
    from app import auth

    original_setting = config.AUTH_MODE_SETTING
    original_keytab = config.KRB5_KEYTAB
    original_mode = auth.AUTH_MODE
    # Существующий keytab включает kerberos-режим — акцептор готовит учётные данные
    with _fake_gssapi(), tempfile.TemporaryDirectory() as directory:
        database = Database(os.path.join(directory, "auth.db"))
        await database.connect()
        try:
            # kerberos + несуществующий keytab: отказ запуска (fail-fast)
            config.AUTH_MODE_SETTING = "kerberos"
            config.KRB5_KEYTAB = os.path.join(directory, "missing.keytab")
            try:
                await auth.init_auth(database)
            except RuntimeError:
                pass
            else:
                raise AssertionError("ожидался RuntimeError при недоступном keytab")

            # явное выключение
            config.AUTH_MODE_SETTING = "off"
            config.KRB5_KEYTAB = ""
            await auth.init_auth(database)
            assert auth.AUTH_MODE == "off"

            # auto без keytab: тихо off
            config.AUTH_MODE_SETTING = "auto"
            await auth.init_auth(database)
            assert auth.AUTH_MODE == "off"

            # auto с существующим keytab: kerberos
            keytab = os.path.join(directory, "docs.keytab")
            with open(keytab, "wb") as handle:
                handle.write(b"keytab-bytes")
            config.KRB5_KEYTAB = keytab
            await auth.init_auth(database)
            assert auth.AUTH_MODE == "kerberos"

            # секрет сессии: создаётся при отсутствии и стабилен
            first = await auth.session_secret(database)
            assert first, "секрет не создан"
            assert len(first) >= 32
            assert await auth.session_secret(database) == first
            assert await database.get_meta("session_secret") == first
        finally:
            config.AUTH_MODE_SETTING = original_setting
            config.KRB5_KEYTAB = original_keytab
            auth.AUTH_MODE = original_mode
            await database.close()


class _StubResponse:
    def __init__(self):
        self.headers: dict[str, str] = {}


class _FakeContext:
    """SecurityContext поддельного gssapi: первый же шаг завершает обмен."""

    def __init__(self, fake, creds):
        self._fake = fake
        self._mech = creds[2]  # creds — тройка (usage, name, mech)
        self.initiator_name = None

    @property
    def complete(self):
        # Так ведёт себя настоящий python-gssapi после неудачного SPNEGO-обмена:
        # step возвращается, а храненную ошибку GSS выкидывает уже свойство complete.
        if self._fake.state["complete_error"] is not None:
            raise self._fake.state["complete_error"]
        return self.initiator_name is not None

    def step(self, token):
        self.initiator_name = self._fake.state["initiator"]
        # SPNEGO возвращает токен завершения, «сырый» Kerberos — пустой
        return b"" if self._mech == "kerberos" else self._fake.state["out"]


class _FakeGssapi:
    """Поддельный модуль gssapi: сценарии приёмника без krb5-библиотеки
    (на Windows-разработке её нет)."""

    NameType = types.SimpleNamespace(kerberos_principal="kerberos_principal")
    MechType = types.SimpleNamespace(kerberos="kerberos")
    OID = types.SimpleNamespace(from_int_seq=lambda value: value)

    def __init__(self):
        self.state = {
            "creds": 0,  # сколько раз созданы акцептор-учётные данные
            "error": None,  # их создание заканчивается этим исключением
            "initiator": "IVANOV@CORP.LOCAL",  # имя в принятом билете
            "out": b"server-token",  # токен завершения от сервера
            "complete_error": None,  # ошибка GSS, выкидываемая свойством complete
        }

    def Name(self, value, name_type):  # noqa: N802 — имя из API gssapi
        return value

    def Credentials(self, usage, name, mechs):  # noqa: N802
        self.state["creds"] += 1
        if self.state["error"] is not None:
            raise self.state["error"]
        return (usage, name, mechs[0])

    def SecurityContext(self, usage, creds):  # noqa: N802
        return _FakeContext(self, creds)


@contextlib.contextmanager
def _fake_gssapi(**scenario):
    """Подменить модуль gssapi поддельным; сценарий — ключи state."""
    from app import auth

    fake = _FakeGssapi()
    fake.state.update(scenario)
    sys.modules["gssapi"] = fake
    auth._acceptor_creds = None
    try:
        yield fake
    finally:
        sys.modules.pop("gssapi", None)
        auth._acceptor_creds = None


@contextlib.contextmanager
def _auth_settings(**values):
    """Временно подменить настройки config.* и вернуть прежние при выходе."""
    from app import auth

    originals = {name: getattr(config, name) for name in values}
    original_mode = auth.AUTH_MODE
    for name, value in values.items():
        setattr(config, name, value)
    try:
        yield
    finally:
        for name, value in originals.items():
            setattr(config, name, value)
        auth.AUTH_MODE = original_mode


def _der_length(size: int) -> bytes:
    """Длина DER: до 127 — один октет, дальше — с числом октетов длины в первом."""
    if size < 128:
        return bytes([size])
    encoded = size.to_bytes((size.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(encoded)]) + encoded


def _spnego_wrapped(ntlm: bytes) -> bytes:
    """NegTokenInit (RFC 4178): список механизмов Kerberos и NTLM, NTLM-сообщение в mechToken.

    Так браузер кладёт NTLM в заголовок Negotiate, когда не выписал доменный билет:
    токен начинается с тега 0x60, а «NTLMSSP» сидит внутри.
    """
    kerberos_oid = bytes.fromhex("06092a864882f712010202")
    ntlm_oid = bytes.fromhex("060a2b06010401823702020a")
    mech_types = b"\x30" + _der_length(len(kerberos_oid) + len(ntlm_oid)) + kerberos_oid + ntlm_oid
    mech_list = b"\xa0" + _der_length(len(mech_types)) + mech_types
    mech_token = b"\x04" + _der_length(len(ntlm)) + ntlm
    token_field = b"\xa2" + _der_length(len(mech_token)) + mech_token
    body = bytes.fromhex("06062b0601050502") + mech_list + token_field
    return b"\x60" + _der_length(len(body)) + body


NTLM_NEGOTIATE = base64.b64decode(
    "TlRMTVNTUAABAAAAB4IIogAAAAAAAAAAAAAAAAAAAAAFASgKAAAADw=="
)


async def check_require_user_off():
    from app import auth

    original_mode = auth.AUTH_MODE
    try:
        auth.AUTH_MODE = "off"
        response = _StubResponse()
        login = await auth.require_user(request=None, response=response)
        assert login == "dev"
        assert response.headers["Cache-Control"] == "no-store"

        # off-режим: псевдопользователь проходит и админский гейт
        assert await auth.require_admin_user(request=None, response=_StubResponse())
    finally:
        auth.AUTH_MODE = original_mode


async def check_acceptor_creds_created_at_startup():
    """Акцептор-учётные данные готовятся при старте, а не при каждом входе."""
    from app import auth

    with _fake_gssapi() as fake, tempfile.TemporaryDirectory() as directory:
        database = Database(os.path.join(directory, "startup.db"))
        await database.connect()
        try:
            with _auth_settings(
                AUTH_MODE_SETTING="kerberos",
                KRB5_KEYTAB=os.path.join(directory, "docs.keytab"),
                KRB5_PRINCIPAL="HTTP/docs.corp@CORP.LOCAL",
            ):
                with open(config.KRB5_KEYTAB, "wb") as handle:
                    handle.write(b"keytab-bytes")
                await auth.init_auth(database)
                # SPNEGO и Kerberos — по одному набору учётных данных, сразу при старте
                assert fake.state["creds"] == 2, (
                    f"учётные данные при старте: {fake.state['creds']}, ожидалось 2"
                )
                for _ in range(3):
                    # Только логин: вид остального результата меняет Task 2
                    assert auth.accept_negotiate_token("Negotiate dGVzdA==")[0] == "ivanov"
                assert fake.state["creds"] == 2, "входы заново читают keytab"
        finally:
            await database.close()


async def check_init_auth_fails_when_creds_unavailable():
    """Principal нет в keytab — отказ запуска и в kerberos, и в auto."""
    from app import auth

    with _fake_gssapi(error=Exception("Key table entry not found")):
        with tempfile.TemporaryDirectory() as directory:
            database = Database(os.path.join(directory, "no-creds.db"))
            await database.connect()
            try:
                keytab = os.path.join(directory, "docs.keytab")
                with open(keytab, "wb") as handle:
                    handle.write(b"keytab-bytes")
                for setting in ("kerberos", "auto"):
                    with _auth_settings(
                        AUTH_MODE_SETTING=setting,
                        KRB5_KEYTAB=keytab,
                        KRB5_PRINCIPAL="HTTP/docs.corp@CORP.LOCAL",
                    ):
                        try:
                            await auth.init_auth(database)
                        except RuntimeError as exc:
                            message = str(exc)
                        else:
                            raise AssertionError(f"AUTH_MODE={setting}: ожидался отказ запуска")
                        assert "Key table entry not found" in message, message
                        assert "HTTP/docs.corp@CORP.LOCAL" in message, message
            finally:
                await database.close()


async def check_unknown_auth_mode_refuses_start():
    """Опечатка в AUTH_MODE — отказ запуска, а не тихий открытый режим off."""
    from app import auth

    with tempfile.TemporaryDirectory() as directory:
        database = Database(os.path.join(directory, "auth-mode.db"))
        await database.connect()
        try:
            # режимы off печатают предупреждение в журнал — проверяем и заглушаем вывод
            with unittest.TestCase().assertLogs("app.auth", level="WARNING"):
                for typo in ("kerberus", ""):
                    with _auth_settings(AUTH_MODE_SETTING=typo, KRB5_KEYTAB=""):
                        try:
                            await auth.init_auth(database)
                        except RuntimeError as exc:
                            message = str(exc)
                        else:
                            raise AssertionError(
                                f"AUTH_MODE={typo!r}: ожидался отказ запуска, а не режим off"
                            )
                        assert "AUTH_MODE" in message and "auto" in message, message
                # регистр и пробелы — не опечатка: режим понимается как заданный
                with _auth_settings(AUTH_MODE_SETTING=" Off ", KRB5_KEYTAB=""):
                    await auth.init_auth(database)
                    assert auth.AUTH_MODE == "off"
                with _auth_settings(AUTH_MODE_SETTING=" AUTO ", KRB5_KEYTAB=""):
                    await auth.init_auth(database)
                    assert auth.AUTH_MODE == "off"
                with _auth_settings(AUTH_MODE_SETTING="Kerberos", KRB5_KEYTAB=""):
                    try:
                        await auth.init_auth(database)
                    except RuntimeError as exc:
                        assert "keytab" in str(exc), str(exc)  # режим kerberos без keytab
                    else:
                        raise AssertionError("Kerberos без keytab: ожидался отказ запуска")
        finally:
            await database.close()


def check_keytab_file_prefix():
    """KRB5_KTNAME=FILE:/etc/krb5.keytab — та же запись пути, что и без префикса."""
    from app import auth

    with tempfile.TemporaryDirectory() as directory:
        keytab = os.path.join(directory, "docs.keytab")
        with open(keytab, "wb") as handle:
            handle.write(b"keytab-bytes")
        with _auth_settings(KRB5_KEYTAB=keytab):
            assert auth._keytab_available()
            config.KRB5_KEYTAB = "FILE:" + keytab
            assert auth._keytab_available(), "запись FILE:<путь> не распознана"
            config.KRB5_KEYTAB = "FILE:" + os.path.join(directory, "missing.keytab")
            assert not auth._keytab_available()


def check_accept_without_creds_is_reject():
    """Акцептор не готов и keytab не читается: вход отклонён (401), а не упал (500).

    Сторожевая: проходит и на прежнем коде, остаётся как защита от регрессии.
    """
    from app import auth

    with _fake_gssapi(error=Exception("Key table entry not found")):
        with unittest.TestCase().assertLogs("app.auth", level="WARNING") as logs:
            try:
                auth.accept_negotiate_token("Negotiate dGVzdA==")
            except auth.NegotiateError:
                pass
            else:
                raise AssertionError("ожидался NegotiateError")
        assert any("Key table entry not found" in line for line in logs.output), logs.output


def check_missing_gssapi_is_named_problem():
    """gssapi не установлен: отказ запуска с названной причиной, а не трассировка Python."""
    from app import auth

    original_module = sys.modules.get("gssapi")
    sys.modules["gssapi"] = None  # import gssapi возбуждает ImportError
    auth._acceptor_creds = None
    try:
        try:
            auth.load_acceptor_credentials()
        except RuntimeError as exc:
            message = str(exc)
        except ImportError as exc:
            raise AssertionError(f"ImportError вместо RuntimeError: {exc}") from exc
        else:
            raise AssertionError("ожидался RuntimeError")
        assert "gssapi" in message, message
    finally:
        if original_module is None:
            sys.modules.pop("gssapi", None)
        else:
            sys.modules["gssapi"] = original_module
        auth._acceptor_creds = None


def check_ntlm_in_spnego_wrapper_rejected():
    """NTLM внутри SPNEGO-обёртки (как у браузера) отклоняется с той же понятной причиной."""
    from app import auth

    wrapped = _spnego_wrapped(NTLM_NEGOTIATE)
    assert not wrapped.startswith(b"NTLMSSP") and b"NTLMSSP" in wrapped
    with _fake_gssapi():  # поддельный gssapi принял бы любой токен
        for token in (NTLM_NEGOTIATE, wrapped):
            try:
                auth.accept_negotiate_token(
                    "Negotiate " + base64.b64encode(token).decode("ascii")
                )
            except auth.NegotiateError as exc:
                assert "NTLM не поддерживается" in exc.reason, exc.reason
            else:
                raise AssertionError("NTLM-токен принят")


def check_gss_error_after_step_is_reject():
    """Ошибка GSS, вылетевшая из свойства контекста после step, — отказ, а не 500.

    Настоящий python-gssapi после неудачного SPNEGO-обмена возвращает из step
    результат и хранит ошибку; она вылетает при обращении к ctx.complete.
    """
    from app import auth

    with _fake_gssapi(complete_error=Exception("Invalid token was supplied")):
        with unittest.TestCase().assertLogs("app.auth", level="WARNING") as logs:
            try:
                auth.accept_negotiate_token("Negotiate dGVzdA==")
            except auth.NegotiateError as exc:
                assert exc.reason == "билет не принят", exc.reason
            except Exception as exc:  # noqa: BLE001
                raise AssertionError(f"ошибка GSS ушла наружу: {exc!r}") from exc
            else:
                raise AssertionError("ожидался NegotiateError")
        assert any("Invalid token was supplied" in line for line in logs.output), logs.output


async def check_startup_failure_closes_db():
    """Отказ запуска после соединения с БД: соединение закрывается.

    Поток соединения aiosqlite не фоновый: с открытым соединением процесс не
    завершается после «Application startup failed» — контейнер остаётся
    «работающим» с неработающим приложением.
    """
    from app import agent, auth, main

    original_dbase = main.dbase
    original_init = auth.init_auth
    original_preload = main.preload_doc_catalogs
    original_store = main.admin_content
    original_config = agent.current_agent_admin_config()

    async def failing_init(database):
        raise RuntimeError("отказ запуска")

    with tempfile.TemporaryDirectory() as directory:
        database = Database(os.path.join(directory, "startup-fail.db"))
        main.dbase = database
        # Хранилище контента админки — во временную папку: lifespan его инициализирует
        # и пишет в него файлы, а хранилище модуля построено от пути базы по умолчанию
        # (/app/data). Настройку агента lifespan тоже меняет — возвращаем в finally.
        main.admin_content = AdminContentStore(Path(directory))
        auth.init_auth = failing_init
        # Каталог документации на машине разработки отсутствует; здесь он не при чём
        main.preload_doc_catalogs = lambda root: {}
        try:
            try:
                async with main.lifespan(main.app):
                    raise AssertionError("lifespan не должен был запуститься")
            except RuntimeError as exc:
                assert str(exc) == "отказ запуска"
            try:
                database.conn
            except AssertionError:
                pass  # соединение закрыто
            else:
                raise AssertionError("соединение с БД открыто после отказа запуска")
        finally:
            main.preload_doc_catalogs = original_preload
            auth.init_auth = original_init
            main.admin_content = original_store
            agent.configure_agent_admin_content(
                original_config, Path("backend/app/skills").resolve()
            )
            main.dbase = original_dbase
            await database.close()


def check_accept_realm():
    """Чужой realm отклоняется; свой — в любом регистре; без realm в SPN проверки нет."""
    from app import auth

    cases = [
        # (KRB5_PRINCIPAL, имя в билете, ожидаемый логин; None — отказ)
        ("HTTP/docs.corp@CORP.LOCAL", "IVANOV@OTHER.REALM", None),
        ("HTTP/docs.corp@CORP.LOCAL", "IVANOV", None),  # realm в билете не указан
        ("HTTP/docs.corp@CORP.LOCAL", "IVANOV@CORP.LOCAL", "ivanov"),
        ("HTTP/docs.corp@corp.local", "ivanov@CORP.LOCAL", "ivanov"),
        ("HTTP/docs.corp@CORP.LOCAL", "ivanov@office.corp@CORP.LOCAL", "ivanov"),
        ("HTTP/docs.corp", "IVANOV@OTHER.REALM", "ivanov"),
    ]
    for spn, ticket, expected in cases:
        with _fake_gssapi(initiator=ticket), _auth_settings(KRB5_PRINCIPAL=spn):
            if expected is None:
                try:
                    auth.accept_negotiate_token("Negotiate dGVzdA==")
                except auth.NegotiateError as exc:
                    assert "чужого realm" in exc.reason, exc.reason
                else:
                    raise AssertionError(f"{ticket}: билет из чужого realm принят")
            else:
                assert auth.accept_negotiate_token("Negotiate dGVzdA==") == (
                    expected,
                    ticket,
                    b"server-token",
                )


async def check_whoami_flow():
    from app import auth, main

    original_dbase = main.dbase
    original_mode = auth.AUTH_MODE
    original_accept = auth.accept_negotiate_token
    original_admins = config.ADMIN_USERS

    def fake_accept(header_value: str):
        assert "Negotiate" in header_value
        return "ivanov", "IVANOV@CORP.LOCAL", b"server-token"

    with tempfile.TemporaryDirectory() as directory:
        database = Database(os.path.join(directory, "whoami.db"))
        await database.connect()
        main.dbase = database
        auth.AUTH_MODE = "kerberos"
        auth.accept_negotiate_token = fake_accept
        config.ADMIN_USERS = set()
        try:
            async with AsyncClient(
                transport=ASGITransport(app=main.app), base_url="http://test"
            ) as client:
                # без cookie и без Authorization: 401 с предложением Negotiate
                response = await client.get("/api/auth/whoami")
                assert response.status_code == 401, response.text
                assert (
                    response.headers.get("www-authenticate", "").lower() == "negotiate"
                ), response.headers

                # вход с Negotiate-заголовком → сессия в cookie
                response = await client.get(
                    "/api/auth/whoami",
                    headers={"Authorization": "Negotiate dGVzdA=="},
                )
                assert response.status_code == 200, response.text
                assert response.json() == {"login": "ivanov", "is_admin": False}
                set_cookie = response.headers.get("set-cookie", "")
                assert "docs_ai_session=" in set_cookie
                assert "Path=/api" in set_cookie
                assert "httponly" in set_cookie.lower()
                assert "samesite=strict" in set_cookie.lower()
                # завершение SPNEGO: токен сервера уходит браузеру в успешном ответе
                assert response.headers.get("www-authenticate") == (
                    "Negotiate " + base64.b64encode(b"server-token").decode("ascii")
                ), response.headers

                # повторный запрос с cookie, уже без Authorization
                token = response.cookies.get("docs_ai_session")
                assert token
                client.cookies.set("docs_ai_session", token)
                response = await client.get("/api/auth/whoami")
                assert response.status_code == 200, response.text
                assert response.json()["login"] == "ivanov"

                # пользователь создан в БД с UPN из билета
                user_id = await database.get_or_create_user("ivanov")
                cur = await database.conn.execute(
                    "SELECT login, upn FROM users WHERE id = ?", (user_id,)
                )
                row = await cur.fetchone()
                assert row["login"] == "ivanov"
                assert row["upn"] == "IVANOV@CORP.LOCAL"
        finally:
            config.ADMIN_USERS = original_admins
            auth.accept_negotiate_token = original_accept
            auth.AUTH_MODE = original_mode
            main.dbase = original_dbase
            await database.close()


async def check_whoami_without_completion_token():
    """Механизм не вернул токен завершения — заголовка WWW-Authenticate в 200 нет."""
    from app import auth, main

    original_dbase = main.dbase
    original_mode = auth.AUTH_MODE
    original_accept = auth.accept_negotiate_token

    def accept_without_token(header_value: str):
        return "ivanov", "IVANOV@CORP.LOCAL", None

    with tempfile.TemporaryDirectory() as directory:
        database = Database(os.path.join(directory, "whoami-no-token.db"))
        await database.connect()
        main.dbase = database
        auth.AUTH_MODE = "kerberos"
        auth.accept_negotiate_token = accept_without_token
        try:
            async with AsyncClient(
                transport=ASGITransport(app=main.app), base_url="http://test"
            ) as client:
                response = await client.get(
                    "/api/auth/whoami",
                    headers={"Authorization": "Negotiate dGVzdA=="},
                )
                assert response.status_code == 200, response.text
                assert "www-authenticate" not in response.headers, response.headers
        finally:
            auth.accept_negotiate_token = original_accept
            auth.AUTH_MODE = original_mode
            main.dbase = original_dbase
            await database.close()


async def check_whoami_logs_reject_reason():
    """Причина отказа — в журнале; клиент получает только «Билет не принят»."""
    from app import auth, main

    original_dbase = main.dbase
    original_mode = auth.AUTH_MODE
    original_accept = auth.accept_negotiate_token

    def ntlm_accept(header_value: str):
        raise auth.NegotiateError("NTLM не поддерживается: нужен доменный билет")

    with tempfile.TemporaryDirectory() as directory:
        database = Database(os.path.join(directory, "whoami-logged.db"))
        await database.connect()
        main.dbase = database
        auth.AUTH_MODE = "kerberos"
        auth.accept_negotiate_token = ntlm_accept
        try:
            async with AsyncClient(
                transport=ASGITransport(app=main.app), base_url="http://test"
            ) as client:
                with unittest.TestCase().assertLogs("app.main", level="WARNING") as logs:
                    response = await client.get(
                        "/api/auth/whoami",
                        headers={
                            "Authorization": "Negotiate "
                            "TlRMTVNTUAABAAAAB4IIogAAAAAAAAAAAAAAAAAAAAAFASgKAAAADw=="
                        },
                    )
                assert response.status_code == 401, response.text
                assert response.json()["detail"] == "Билет не принят", response.text
                assert any("NTLM не поддерживается" in line for line in logs.output), (
                    logs.output
                )
        finally:
            auth.accept_negotiate_token = original_accept
            auth.AUTH_MODE = original_mode
            main.dbase = original_dbase
            await database.close()


async def check_whoami_bad_token():
    from app import auth, main

    original_dbase = main.dbase
    original_mode = auth.AUTH_MODE
    original_accept = auth.accept_negotiate_token

    def bad_accept(header_value: str):
        raise auth.NegotiateError("билет не принят")

    with tempfile.TemporaryDirectory() as directory:
        database = Database(os.path.join(directory, "bad-token.db"))
        await database.connect()
        main.dbase = database
        auth.AUTH_MODE = "kerberos"
        auth.accept_negotiate_token = bad_accept
        try:
            async with AsyncClient(
                transport=ASGITransport(app=main.app), base_url="http://test"
            ) as client:
                # причина отказа пишется в журнал — проверяем и заглушаем вывод
                with unittest.TestCase().assertLogs("app.main", level="WARNING"):
                    response = await client.get(
                        "/api/auth/whoami",
                        headers={"Authorization": "Negotiate bWFndWtB"},
                    )
                assert response.status_code == 401, response.text
                # процесс жив: следующий запрос тоже обрабатывается
                response = await client.get("/api/auth/whoami")
                assert response.status_code == 401, response.text
        finally:
            auth.accept_negotiate_token = original_accept
            auth.AUTH_MODE = original_mode
            main.dbase = original_dbase
            await database.close()


async def check_logout():
    from app import auth, main

    original_dbase = main.dbase
    original_mode = auth.AUTH_MODE

    with tempfile.TemporaryDirectory() as directory:
        database = Database(os.path.join(directory, "logout.db"))
        await database.connect()
        main.dbase = database
        auth.AUTH_MODE = "kerberos"
        try:
            async with AsyncClient(
                transport=ASGITransport(app=main.app), base_url="http://test"
            ) as client:
                client.cookies.set("docs_ai_session", "some-session-value")
                response = await client.post("/api/auth/logout")
                assert response.status_code == 200, response.text
                assert response.json() == {"ok": True}
                set_cookie = response.headers.get("set-cookie", "").lower()
                assert "docs_ai_session=" in set_cookie
                assert '""' in set_cookie or "max-age=0" in set_cookie
        finally:
            auth.AUTH_MODE = original_mode
            main.dbase = original_dbase
            await database.close()


def _run_auth_check(env_overrides: dict[str, str]):
    import subprocess

    env = dict(os.environ)
    env.pop("KRB5_KTNAME", None)
    env.update(env_overrides)
    # Детерминированная кодировка дочернего процесса независимо от -X utf8
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [sys.executable, "-m", "app.auth", "--check"],
        cwd="backend",
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )


def check_cli_off_mode():
    result = _run_auth_check({"AUTH_MODE": "auto"})
    output = (result.stdout or "") + (result.stderr or "")
    assert result.returncode == 0, output
    assert "выключена" in output, output


def check_cli_kerberos_missing_keytab():
    result = _run_auth_check({"AUTH_MODE": "kerberos", "KRB5_KTNAME": "/нет/такого"})
    output = (result.stdout or "") + (result.stderr or "")
    assert result.returncode == 1, output
    assert "keytab" in output.lower(), output


def check_cli_unknown_auth_mode():
    """--check не должен одобрять опечатку в AUTH_MODE («выключена», код 0)."""
    result = _run_auth_check({"AUTH_MODE": "Kerberos"})
    output = (result.stdout or "") + (result.stderr or "")
    assert result.returncode == 1, output
    assert "AUTH_MODE" in output, output


check_session_token_roundtrip()
asyncio.run(check_init_auth_modes())
asyncio.run(check_require_user_off())
asyncio.run(check_acceptor_creds_created_at_startup())
asyncio.run(check_init_auth_fails_when_creds_unavailable())
asyncio.run(check_unknown_auth_mode_refuses_start())
check_keytab_file_prefix()
check_accept_without_creds_is_reject()
check_missing_gssapi_is_named_problem()
check_gss_error_after_step_is_reject()
check_ntlm_in_spnego_wrapper_rejected()
check_accept_realm()
asyncio.run(check_startup_failure_closes_db())
asyncio.run(check_whoami_flow())
asyncio.run(check_whoami_without_completion_token())
asyncio.run(check_whoami_logs_reject_reason())
asyncio.run(check_whoami_bad_token())
asyncio.run(check_logout())
check_cli_off_mode()
check_cli_kerberos_missing_keytab()
check_cli_unknown_auth_mode()
print("AUTH-OK")
