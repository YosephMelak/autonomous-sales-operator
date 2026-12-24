"""FastAPI endpoint server implementing health, contract check, kill-switch, and Sim Hours operator MCP hook."""

from __future__ import annotations

import hmac
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel

from operator_desk.runtime.engine import OperatorDeskEngine


class OperatorActionRequest(BaseModel):
    action: str
    payload: dict[str, Any] = {}
    virtual_now: str = "2026-12-25T09:00:00Z"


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

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        # Runs when the server really starts, not when this module is only imported.
        engine.take_over_after_restart()
        yield

    app = FastAPI(title="Operator Desk Endpoint", version="0.1.0", lifespan=lifespan)
    app.state.engine = engine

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

    @app.post("/mcp", dependencies=[Depends(require_secret)])
    def mcp_endpoint(body: dict[str, Any]) -> dict[str, Any]:
        """JSON-RPC 2.0 MCP entrypoint ready for Sim Hours Check contract & market-week events."""
        req_id = body.get("id")
        method = body.get("method", "")
        params = body.get("params") or {}

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "serverInfo": {"name": "operator-desk", "version": "0.1.0"},
                    "capabilities": {"tools": {}},
                },
            }

        if method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "tools": [
                        {"name": "describe_operator", "description": "Return operator identity, products, and agents."},
                        {"name": "run_heartbeat", "description": "Execute one heartbeat cycle against pending work."},
                        {"name": "handle_event", "description": "Process an inbound reply, prospect, or owner decision."},
                        {"name": "set_kill_switch", "description": "Engage or release the operator kill switch."},
                    ]
                },
            }

        if method == "tools/call":
            tool_name = params.get("name")
            args = params.get("arguments") or {}
            vnow = str(args.get("virtual_now", "2026-12-25T09:00:00Z"))
            if tool_name == "describe_operator":
                return {"jsonrpc": "2.0", "id": req_id, "result": {"content": describe()}}
            if tool_name == "run_heartbeat":
                return {"jsonrpc": "2.0", "id": req_id, "result": {"content": engine.run_heartbeat(vnow)}}
            if tool_name == "set_kill_switch":
                res = toggle_kill_switch(bool(args.get("engaged", False)), str(args.get("reason", "MCP toggle")), vnow)
                return {"jsonrpc": "2.0", "id": req_id, "result": {"content": res}}
            if tool_name == "handle_event":
                event_type = args.get("event_type", "")
                if event_type == "inbound_reply":
                    out = engine.handle_inbound_reply(
                        prospect=args["prospect"],
                        reply_text=args["reply_text"],
                        virtual_now=vnow,
                        reply_event_id=str(args.get("event_id", f"evt-{req_id}")),
                    )
                    return {"jsonrpc": "2.0", "id": req_id, "result": {"content": out.model_dump()}}
                if event_type == "reload_registries":
                    engine.reload_registries(vnow)
                    return {"jsonrpc": "2.0", "id": req_id, "result": {"content": {"reloaded": True}}}
                return {"jsonrpc": "2.0", "id": req_id, "result": {"content": {"status": "ignored", "event_type": event_type}}}

            raise HTTPException(status_code=400, detail=f"Unknown MCP tool: {tool_name}")

        raise HTTPException(status_code=400, detail=f"Unsupported JSON-RPC method: {method}")

    return app


app = create_app()
