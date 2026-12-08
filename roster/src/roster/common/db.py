from __future__ import annotations

import ssl

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine, URL

from roster.common.config import DatabaseSettings, Settings, get_settings


def _build_connect_args(database: DatabaseSettings) -> dict[str, object]:
    if database.url and database.url.startswith("sqlite"):
        return {}
    if database.ssl_ca:
        return {"ssl": {"ca": database.ssl_ca}}
    if database.ssl_mode == "disabled":
        return {}
    # PyMySQL only starts a TLS handshake when it is handed an SSL context, and
    # a dict without "ca" would encrypt but skip certificate and hostname
    # verification. The default context verifies the server against the system
    # trust store (the image ships /etc/ssl/certs/ca-certificates.crt).
    return {"ssl": ssl.create_default_context()}


def build_engine(settings: Settings | None = None) -> Engine:
    resolved = settings or get_settings()
    if resolved.database.url:
        return create_engine(
            resolved.database.url,
            pool_pre_ping=True,
            future=True,
            connect_args=_build_connect_args(resolved.database),
        )

    url = URL.create(
        drivername="mysql+pymysql",
        username=resolved.database.user,
        password=resolved.database.password,
        host=resolved.database.host,
        port=resolved.database.port,
        database=resolved.database.database,
        query={"charset": "utf8mb4"},
    )
    return create_engine(
        url,
        pool_pre_ping=True,
        future=True,
        connect_args=_build_connect_args(resolved.database),
    )
