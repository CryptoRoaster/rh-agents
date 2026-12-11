"""The agent registry API as its own process, for the cockpit runtime.

No database, no settings, no provider: it serves `src.api.agents` and nothing
else, so the cockpits can show the registry and the offline evidence while the
trading API stays off.

    AGENT_OFFLINE_EVIDENCE_DIR=... uv run uvicorn src.api.agents_app:app --port 8120
"""

from typing import Any

from fastapi import FastAPI

from src.api.agents import router


def create_app() -> FastAPI:
    application = FastAPI(
        title="RH Agents registry", docs_url=None, redoc_url=None, openapi_url=None
    )
    application.include_router(router)

    @application.get("/health")
    async def health() -> dict[str, Any]:
        return {"status": "ok", "service": "agents-registry", "writes": False}

    return application


app = create_app()
