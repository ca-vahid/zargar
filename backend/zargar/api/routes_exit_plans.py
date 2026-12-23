"""Authenticated owner controls for the engine's shared stock Exit Plans."""

import logging

from fastapi import Header, HTTPException
from sqlalchemy.exc import IntegrityError

from ..execution.exit_plans import Conflict

log = logging.getLogger(__name__)


def build_exit_routes(app, engine, auth):
    def service():
        owner = getattr(engine, "standing_orders", None)
        if not owner or getattr(engine, "read_only_preview", False):
            raise HTTPException(503, "Exit plans are unavailable in this session.")
        return owner.exit_plans

    async def checked(operation):
        try:
            return await operation
        except Conflict as exc:
            raise HTTPException(409, str(exc)) from None
        except IntegrityError:
            raise HTTPException(409, "This holding changed. Refresh before trying again.") from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        except Exception:
            log.exception("Exit plan request failed")
            raise HTTPException(503, "Could not confirm the change. Refresh your plan.") from None

    @app.get("/api/exit-plans", dependencies=[auth])
    async def list_exits(active: bool = True):
        return await checked(service().listing(active))

    @app.get("/api/exit-plans/{key}", dependencies=[auth])
    async def get_exit(key: str):
        return await checked(service().get(key))

    @app.post("/api/exit-plans/preview", dependencies=[auth])
    async def preview(body: dict):
        return await checked(service().preview(body))

    @app.post("/api/exit-plans", dependencies=[auth])
    async def create(body: dict, idempotency_key: str | None = Header(default=None)):
        token = idempotency_key or body.pop("idempotencyKey", None)
        return await checked(service().create(body, token))

    @app.patch("/api/exit-plans/{key}", dependencies=[auth])
    async def edit(key: str, body: dict):
        return await checked(service().change(key, "edit", body))

    def control(action):
        async def handler(
            key: str, body: dict | None = None, idempotency_key: str | None = Header(default=None)
        ):
            body = body or {}
            token = idempotency_key or body.pop("idempotencyKey", None)
            return await checked(service().change(key, action, body, token))

        handler.__name__ = "exit_" + action.replace("-", "_")
        app.post("/api/exit-plans/{key}/" + action, dependencies=[auth])(handler)

    for action in ("pause", "resume", "stop", "undo", "sell-now"):
        control(action)
