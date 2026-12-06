"""Проверка офлайн-документации: Swagger UI и ReDoc без внешних CDN."""

import re
import sys
from pathlib import Path

from httpx import ASGITransport, AsyncClient

sys.path.insert(0, "backend")

from app.main import app  # noqa: E402

EXTERNAL_HOSTS = ("cdn.jsdelivr", "googleapis", "fastapi.tiangolo")
ASSETS = (
    Path("frontend/public/static/docs-assets/js/swagger-ui-bundle.js"),
    Path("frontend/public/static/docs-assets/js/redoc.standalone.js"),
    Path("frontend/public/static/docs-assets/css/swagger-ui.css"),
    Path("frontend/public/static/docs-assets/favicon-32x32.png"),
)

# Локации nginx, которые обязаны проксировать документацию на бэкенд.
# /docs — точное совпадение, /docs/ — префикс (oauth2-redirect).
PROXY_LOCATIONS = (
    "location = /docs",
    "location /docs/",
    "location /redoc",
    "location = /openapi.json",
)


async def check_docs_offline() -> None:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        docs = await client.get("/docs")
        assert docs.status_code == 200
        assert "/static/docs-assets/js/swagger-ui-bundle.js" in docs.text
        assert "/static/docs-assets/css/swagger-ui.css" in docs.text
        assert "/static/docs-assets/favicon-32x32.png" in docs.text

        redoc = await client.get("/redoc")
        assert redoc.status_code == 200
        assert "/static/docs-assets/js/redoc.standalone.js" in redoc.text

        redirect = await client.get("/docs/oauth2-redirect")
        assert redirect.status_code == 200

        for name, response in (("docs", docs), ("redoc", redoc), ("redirect", redirect)):
            for host in EXTERNAL_HOSTS:
                assert host not in response.text, f"{name}: внешний хост {host}"

    for asset in ASSETS:
        assert asset.is_file(), f"нет ассета {asset}"

    nginx = Path("frontend/nginx.conf").read_text(encoding="utf-8")
    for location in PROXY_LOCATIONS:
        match = re.search(
            re.escape(location) + r"\s*\{([^}]*)\}", nginx, flags=re.DOTALL
        )
        assert match is not None, f"в nginx.conf нет локации {location}"
        assert "proxy_pass http://docs_backend;" in match.group(1), (
            f"локация {location} не проксирует на бэкенд"
        )


def check_dev_proxy_paths() -> None:
    """Dev-сервер фронтенда проксирует документацию на бэкенд, как nginx в проде."""
    sys.path.insert(0, str(Path(__file__).parent))
    from dev_frontend import _should_proxy

    for path in (
        "/api/chat",
        "/docs",
        "/docs/oauth2-redirect",
        "/redoc",
        "/openapi.json",
    ):
        assert _should_proxy(path), f"{path} должен проксироваться"
    for path in (
        "/",
        "/index.html",
        "/static/docs-assets/js/swagger-ui-bundle.js",
        "/docsomething",
    ):
        assert not _should_proxy(path), f"{path} не должен проксироваться"


if __name__ == "__main__":
    import asyncio

    asyncio.run(check_docs_offline())
    check_dev_proxy_paths()
    print("DOCS-OFFLINE-OK")
