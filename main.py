import asyncio
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI

from app.config import settings
from app.exception_handlers import setup_exception_handlers
from app.middleware import setup_middleware
from app.routers import (
    admin,
    admin_jobs,
    admin_servers,
    agent,
    auth,
    contact,
    equipment,
    flow_recipes,
    groups,
    jobs,
    legal,
    modules,
    process_recipes,
    shares,
    simulators,
    users,
)
from app.schemas.common import APIResponse
from app.services.crypto import cipher_from_settings
from app.services.scheduler_service import start_scheduler
from app.tasks.cleanup import start_background_cleanup


def validate_runtime_settings() -> None:
    """Fail fast on a mis-configured deployment instead of 500-ing later."""
    if settings.ENCRYPT_DATA_AT_REST:
        cipher_from_settings()  # raises DataEncryptionError when the key is missing/invalid


@asynccontextmanager
async def lifespan(app: FastAPI):
    validate_runtime_settings()
    # Hourly purge of expired pending sign-ups, revoked tokens and lockout counters.
    cleanup = start_background_cleanup() if settings.ENABLE_BACKGROUND_CLEANUP else None
    # Job scheduler: assigns pending jobs to training servers (design doc 03 §8).
    scheduler = start_scheduler() if settings.ENABLE_SCHEDULER else None
    try:
        yield
    finally:
        for task in (scheduler, cleanup):
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task


def create_app() -> FastAPI:
    app = FastAPI(
        title="AIS Equipment Layout API",
        description="API server for semiconductor equipment layout management",
        version="1.0.0",
        lifespan=lifespan,
    )

    setup_middleware(app)
    setup_exception_handlers(app)

    app.include_router(auth.router)
    app.include_router(users.router)
    app.include_router(jobs.router)
    app.include_router(equipment.router)
    app.include_router(modules.router)
    app.include_router(flow_recipes.router)
    app.include_router(process_recipes.router)
    app.include_router(simulators.router)
    app.include_router(contact.router)
    app.include_router(groups.router)
    app.include_router(shares.router)
    app.include_router(admin.router)
    app.include_router(admin_servers.router)
    app.include_router(admin_jobs.router)
    app.include_router(agent.router)
    app.include_router(legal.router)

    @app.get("/health", response_model=APIResponse[dict], tags=["health"])
    async def health():
        """Liveness probe (exempt from REQUIRE_HTTPS)."""
        return APIResponse.ok({"status": "ok"})

    return app


app = create_app()

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host=settings.API_HOST, port=settings.API_PORT, reload=True)
