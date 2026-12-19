import json
import logging
import subprocess
import sys
from pathlib import Path
from textwrap import dedent

from uvicorn.logging import DefaultFormatter

from ci_dashboard.api import main
from ci_dashboard.common.logging import configure_uvicorn_logging


def test_kubernetes_uvicorn_preserves_severity_and_redacts_access_queries() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            dedent("""
            import logging
            import uvicorn
            from ci_dashboard.common.logging import configure_uvicorn_logging

            config = uvicorn.Config("ci_dashboard.api.main:app")
            config.load()
            server = logging.getLogger("uvicorn.error")
            server.info("Started server process [%d]", 42)
            configure_uvicorn_logging()  # A second initialization must not duplicate output.
            server.warning("server warning")
            try:
                raise RuntimeError("example failure")
            except RuntimeError:
                server.exception("server failed")
            logging.getLogger("uvicorn.access").info(
                '%s - "%s %s HTTP/%s" %d', "localhost", "GET", "/readyz?test=private", "1.1", 200
            )
        """),
        ],
        env={
            "KUBERNETES_SERVICE_HOST": "localhost",
            "PYTHONPATH": str(Path(main.__file__).parents[2]),
        },
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    assert "private" not in result.stdout + result.stderr
    lines = result.stdout.splitlines()
    records = [json.loads(line) for line in lines if line.startswith("{")]
    server = [record for record in records if record["logger"] == "uvicorn.error"]
    assert [record["severity"] for record in server] == ["INFO", "WARNING", "ERROR"]
    assert server[0]["message"] == "Started server process [42]"
    assert "RuntimeError: example failure" in server[2]["message"]
    assert sum("GET /readyz HTTP/1.1" in line for line in lines) == 1
    assert result.stderr == ""


def test_uvicorn_custom_handlers_and_local_logs_are_unchanged(monkeypatch) -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.set_name("default")
    formatter = DefaultFormatter()
    handler.setFormatter(formatter)
    monkeypatch.setattr(logging.getLogger("uvicorn"), "handlers", [handler])
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    configure_uvicorn_logging()
    assert handler.stream is sys.stderr
    assert handler.formatter is formatter

    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "localhost")
    custom = logging.Formatter("%(message)s")
    handler.setFormatter(custom)
    configure_uvicorn_logging()
    assert handler.stream is sys.stderr
    assert handler.formatter is custom
