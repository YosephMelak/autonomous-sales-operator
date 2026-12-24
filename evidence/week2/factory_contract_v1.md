# Week 2 Verified Delivery Harness — Factory Contract v1 Specification

- **Source Files in Week 2 Repo:** `src/harness/front_door/models.py`, `src/harness/front_door/handler.py`

## Tools

1. `describe() -> DescribeOutput`
   - Returns `contract_version: "1"`, `name`, `version`, `repo_url`, `harnesses`, `models`.
2. `submit_order(order: SubmitOrderInput) -> SubmitOrderOutput`
   - Required fields: `order_id`, `run_id`, `kind` (`"new_product"` | `"change"`), `product_id` (optional for `new_product`, resolved/required for `change`), `client_name`, `request_text`, `world` (`mcp_url`, `factory_token`, `app_token`, optional `webhook_secret`, `inbound_url`, `inbound_secret`, `expires_at`), `virtual_now`, optional `model_gateway`.
   - Returns: `accepted: bool`, `product_id: str`, `message: str`.
3. `order_status(inp: OrderStatusInput) -> OrderStatusOutput`
   - Input: `order_id: str`.
   - Returns: `state` (`"queued" | "discovering" | "building" | "testing" | "deploying" | "live" | "failed"`), `stage: str`, `note: str`, `release: str | None`.
4. `deliver(inp: DeliverInput) -> DeliverOutput`
   - Input: `product_id`, `request_id`, `kind`, `virtual_now`, `payload`.
   - Returns: `request_id`, `status` (`"handled" | "deferred" | "rejected"`), `served_by_version`, `summary`.
