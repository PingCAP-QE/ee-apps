from __future__ import annotations

import ssl

from sqlalchemy import create_engine
from sqlalchemy.engine import URL, Engine, make_url

from cost_insight.common.config import DatabaseSettings, Settings, get_settings


def build_engine(settings: Settings | None = None, *, pool_size: int | None = None,
                 pool_timeout: int = 30) -> Engine:
    resolved = settings or get_settings()
    bounded_pool = {}
    if pool_size is not None:
        if type(pool_size) is not int or pool_size not in (1, 4) or type(pool_timeout) is not int or pool_timeout <= 0:
            raise ValueError("Azure bounded pool requires size 1 or 4 and a positive timeout")
        bounded_pool = {"pool_size": pool_size, "max_overflow": 0, "pool_timeout": pool_timeout}
    if resolved.database.url:
        return create_engine(
            resolved.database.url,
            pool_pre_ping=True,
            future=True,
            connect_args=_build_connect_args(resolved.database),
            **bounded_pool,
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
        **bounded_pool,
    )


def _build_connect_args(database: DatabaseSettings) -> dict[str, object]:
    if database.url and make_url(database.url).get_backend_name() != "mysql":
        return {}
    args: dict[str, object] = {
        "connect_timeout": database.connect_timeout_seconds,
        "read_timeout": database.read_timeout_seconds,
        "write_timeout": database.write_timeout_seconds,
    }
    if database.ssl_ca:
        args["ssl"] = {"ca": database.ssl_ca}
    elif database.ssl_mode != "disabled":
        # PyMySQL only starts a TLS handshake when it is handed an SSL context,
        # and a dict without "ca" would encrypt but skip certificate and
        # hostname verification. The default context verifies the server
        # against the system trust store (the image ships
        # /etc/ssl/certs/ca-certificates.crt).
        args["ssl"] = ssl.create_default_context()
    return args
