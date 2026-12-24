"""FastAPI endpoint server implementing health, contract check, kill-switch, and Sim Hours operator MCP hook."""

from __future__ import annotations

import hmac
import json
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from operator_desk.runtime.engine import OperatorDeskEngine
from operator_desk.simhours.front_door import TOOLS, FrontDoor
from operator_desk.simhours.signing import verify


def require_secret(authorization: str = Header(default="")) -> None:
    """Whoever can reach these endpoints can run the business, so without a secret they stay closed."""
    secret = os.environ.get("SIMHOURS_OPERATOR_SECRET", "").strip()
    if not secret:
        raise HTTPException(status_code=503, detail="SIMHOURS_OPERATOR_SECRET is not set on the server.")
    if not hmac.compare_digest(authorization.encode(), f"Bearer {secret}".encode()):
        raise HTTPException(status_code=401, detail="Missing or wrong bearer token.")


def create_app(repo_root: Path | None = None, data_dir: Path | None = None) -> FastAPI:
    root = repo_root or Path(os.environ.get("OPERATOR_REPO_ROOT", ".")).resolve()
    work = data_dir or Path(os.environ.get("OPERATOR_WORKDIR", str(root / "workdir"))).resolve()
    trace_path = work / "traces" / "server_traces.jsonl"
    engine = OperatorDeskEngine(repo_root=root, data_dir=work, trace_file=trace_path, run_id="server")
    door = FrontDoor(work / "simhours")

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        # Runs when the server really starts, not when this module is only imported.
        engine.take_over_after_restart()
        yield

    app = FastAPI(title="Operator Desk Endpoint", version="0.1.0", lifespan=lifespan)
    app.state.engine = engine
    app.state.door = door

    @app.get("/health")
    def health() -> dict[str, Any]:
        engaged, reason = engine.store.is_kill_switch_engaged()
        return {
            "status": "ok",
            "contract": "operator_v1",
            "test_mode_only": engine.bundle.owner.system_identity.test_mode_only,
            "products": list(engine.bundle.products.keys()),
            "agents": list(engine.bundle.agents.keys()),
            "kill_switch_engaged": engaged,
            "kill_switch_reason": reason,
        }

    @app.get("/describe")
    def describe() -> dict[str, Any]:
        return {
            "contract": "operator_v1",
            "identity": engine.bundle.owner.system_identity.model_dump(),
            "goal": engine.bundle.owner.goal.model_dump(),
            "products": [p.id for p in engine.bundle.live_products()],
            "agents": [
                {"id": a.id, "kind": a.kind, "role": a.role, "triggers": a.triggers}
                for a in engine.bundle.agents.values()
            ],
        }

    @app.post("/kill-switch", dependencies=[Depends(require_secret)])
    def toggle_kill_switch(engaged: bool, reason: str = "Owner toggle", virtual_now: str = "2026-12-25T09:00:00Z") -> dict[str, Any]:
        engine.store.set_kill_switch(engaged, reason=reason, updated_by="owner", updated_at=virtual_now)
        return {"kill_switch_engaged": engaged, "reason": reason}

    @app.post("/mcp")
    async def mcp_endpoint(request: Request) -> Response:
        """Operator contract v1 over HTTPS. Every request must carry a valid Standard Webhooks signature."""
        secret = os.environ.get("SIMHOURS_SIGNING_SECRET", "").strip()
        if not secret:
            raise HTTPException(status_code=503, detail="SIMHOURS_SIGNING_SECRET is not set on the server.")
        raw = await request.body()
        webhook_id = verify(secret, request.headers, raw)
        if webhook_id is None:
            raise HTTPException(status_code=401, detail="Bad signature or timestamp.")
        try:
            body = json.loads(raw)
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="Expected one JSON-RPC request.")
        if "id" not in body:
            return Response(status_code=202)
        # Off the event loop, so status and stop are answered while an event is being worked on.
        return JSONResponse(await run_in_threadpool(answer_once, webhook_id, body))

    def answer_once(webhook_id: str, body: dict[str, Any]) -> dict[str, Any]:
        """A repeated webhook-id gets the first answer again and is not acted on twice."""
        if body.get("method") != "tools/call":
            return answer_rpc(body)
        return door.once_per_message(webhook_id, lambda: answer_rpc(body))

    def answer_rpc(body: dict[str, Any]) -> dict[str, Any]:
        method, params = body.get("method"), body.get("params") or {}

        def result(value: dict[str, Any]) -> dict[str, Any]:
            return {"jsonrpc": "2.0", "id": body["id"], "result": value}

        if method == "initialize":
            return result({
                "protocolVersion": "2025-03-26",
                "serverInfo": {"name": "operator-desk", "version": "0.1.0"},
                "capabilities": {"tools": {}},
            })
        if method == "ping":
            return result({})
        if method == "tools/list":
            return result({"tools": TOOLS})
        if method != "tools/call":
            return {"jsonrpc": "2.0", "id": body["id"], "error": {"code": -32601, "message": "Method not found"}}
        try:
            value = door.call(str(params.get("name")), params.get("arguments") or {})
        except Exception as exc:  # reported to the caller, who may retry
            return result({"content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"[:500]}], "isError": True})
        return result({"content": [{"type": "text", "text": json.dumps(value)}], "structuredContent": value, "isError": False})

    return app


app = create_app()
