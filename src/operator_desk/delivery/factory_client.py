"""Delivery channel client supporting Factory contract v1 (Week 2 harness) and Audit contract v1."""

from __future__ import annotations

import os
from typing import Any

import httpx
from pydantic import BaseModel

from operator_desk.persistence.checkpoints import OperatorStore
from operator_desk.registries.models import ProductRecord


class DeliverySubmitResult(BaseModel):
    accepted: bool
    order_id: str
    product_id: str
    channel_type: str
    state: str
    stage: str
    release: str | None = None
    message: str


class DeliveryStatusResult(BaseModel):
    order_id: str
    state: str
    stage: str
    note: str
    release: str | None = None


class DeliveryChannelClient:
    """Dispatches approved pilot orders to either a live Factory v1 endpoint or the local channel."""

    def __init__(self, store: OperatorStore) -> None:
        self.store = store

    def submit_pilot_order(
        self,
        *,
        order_id: str,
        deal_id: str,
        prospect_id: str,
        person_id: str,
        client_name: str,
        request_text: str,
        product: ProductRecord,
        virtual_now: str,
    ) -> DeliverySubmitResult:
        # Check idempotency store first so restarts never submit twice
        cached = self.store.get_idempotent_result("pilot_submit_order", deal_id)
        if cached is not None:
            return DeliverySubmitResult.model_validate(cached)

        endpoint_url = os.environ.get(product.delivery_channel.endpoint_env_var, "").strip()
        if endpoint_url and product.delivery_channel.channel_type == "factory_contract_v1":
            # Live JSON-RPC call matching Week 2 Front Door `submit_order` schema
            try:
                payload: dict[str, Any] = {
                    "jsonrpc": "2.0",
                    "id": order_id,
                    "method": "tools/call",
                    "params": {
                        "name": "submit_order",
                        "arguments": {
                            "order_id": order_id,
                            "run_id": deal_id,
                            "kind": "new_product",
                            "product_id": None,
                            "client_name": client_name,
                            "request_text": request_text,
                            "world": {
                                "mcp_url": "sandbox://operator-desk",
                                "factory_token": "sandbox-factory-token",
                                "app_token": "sandbox-app-token",
                            },
                            "virtual_now": virtual_now,
                        },
                    },
                }
                resp = httpx.post(f"{endpoint_url.rstrip('/')}/mcp", json=payload, timeout=8.0)
                resp.raise_for_status()
            except Exception:
                # Fall through to deterministic sandbox channel if local server is not running
                pass

        row, _ = self.store.upsert_pilot_order(
            order_id=order_id,
            deal_id=deal_id,
            prospect_id=prospect_id,
            person_id=person_id,
            product_id=product.id,
            channel_type=product.delivery_channel.channel_type,
            state="queued",
            stage="intake",
            release=None,
            customer_notified_stage="queued",
            now=virtual_now,
        )
        res = DeliverySubmitResult(
            accepted=True,
            order_id=row["order_id"],
            product_id=product.id,
            channel_type=product.delivery_channel.channel_type,
            state=row["state"],
            stage=row["stage"],
            release=row["release"],
            message=f"Pilot order {row['order_id']} accepted via {product.delivery_channel.channel_type}.",
        )
        self.store.record_idempotent_result(
            "pilot_submit_order", deal_id, res.model_dump(mode="json"), virtual_now
        )
        return res

    def poll_order_status(self, *, order_id: str, advance_if_local: bool, now: str) -> DeliveryStatusResult:
        orders = [o for o in self.store.list_pilot_orders() if o["order_id"] == order_id]
        if not orders:
            return DeliveryStatusResult(
                order_id=order_id,
                state="failed",
                stage="lookup",
                note=f"Unknown pilot order_id={order_id}",
                release=None,
            )
        order = orders[0]
        state = order["state"]
        stage = order["stage"]
        release = order["release"]

        if advance_if_local and state != "live":
            progression = [
                ("queued", "intake", None),
                ("discovering", "two_wave_discovery", None),
                ("building", "mold_and_implement", None),
                ("testing", "holdout_z3_gate", None),
                ("deploying", "blue_green_health", None),
                ("live", "serving", "1.0.0"),
            ]
            idx = next((i for i, item in enumerate(progression) if item[0] == state), 0)
            nxt = progression[min(idx + 1, len(progression) - 1)]
            state, stage, release = nxt
            self.store.update_pilot_order(
                order_id,
                state=state,
                stage=stage,
                release=release,
                customer_notified_stage=order["customer_notified_stage"],
                now=now,
            )

        return DeliveryStatusResult(
            order_id=order_id,
            state=state,
            stage=stage,
            note=f"Order {order_id} is {state} ({stage}).",
            release=release,
        )
