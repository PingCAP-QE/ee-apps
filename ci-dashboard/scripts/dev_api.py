"""Loopback-only development entrypoint; deliberately excluded from app images."""

from pathlib import Path

import uvicorn
from starlette.datastructures import Headers
from starlette.middleware import Middleware
from starlette.types import Receive, Scope, Send

from ci_dashboard.api.auth import API_KEY_HEADER, CompanyIdentityMiddleware, get_identity_verifier
from ci_dashboard.api.main import create_app


class LocalDevelopmentIdentityMiddleware(CompanyIdentityMiddleware):
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # A supplied machine credential must never fall back to anonymous development access.
        if scope["type"] == "http" and not Headers(scope=scope).getlist(API_KEY_HEADER):
            state = scope.setdefault("state", {})
            state["verified_company_email"] = None
            state["api_client_id"] = None
            await self.app(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


def create_dev_app():
    app = create_app()
    app.user_middleware = [
        Middleware(LocalDevelopmentIdentityMiddleware) if item.cls is CompanyIdentityMiddleware
        else item for item in app.user_middleware
    ]
    # Readiness still checks the configured local DB; no company identity is fabricated.
    app.dependency_overrides[get_identity_verifier] = lambda: None
    return app


if __name__ == "__main__":
    uvicorn.run(
        "dev_api:create_dev_app", factory=True, app_dir=str(Path(__file__).parent),
        host="127.0.0.1", port=8000, reload=True,
    )
