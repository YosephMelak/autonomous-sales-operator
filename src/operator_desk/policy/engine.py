"""4-tier Policy Engine enforcing owner rules, limits, approvals, opt-outs, and kill switch."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pydantic import BaseModel

from operator_desk.memory.store import ScopedMemoryStore
from operator_desk.persistence.checkpoints import OperatorStore
from operator_desk.policy.guards import verify_claims_evidence
from operator_desk.registries.models import PolicyTier, RegistryBundle


class PolicyAction(BaseModel):
    action_type: str  # send_first_mail | send_followup | send_reply | book_call | submit_pilot_order | quote_discount | register_template
    agent_id: str
    prospect_id: str | None = None
    person_id: str | None = None
    product_id: str | None = None
    quoted_price_usd: float | None = None
    evidence_claim_ids: list[str] = []
    template_approved: bool = True
    owner_approved: bool = False
    is_sandbox_target: bool = True
    followup_count: int = 0
    days_since_last_contact: int = 99
    already_replied: bool = False
    outreach_sent_today: int = 0
    prospective_cost_usd: float = 0.0
    metadata: dict[str, Any] = {}


class PolicyDecision(BaseModel):
    tier: PolicyTier
    allowed_now: bool
    requires_owner_approval: bool
    notify_owner: bool
    reason: str
    triggered_rule_ids: list[int]
    verified_evidence_files: list[str] = []
    only_this_contact: bool = False  # the wait concerns one contact, so others may still go ahead
    deferred: bool = False  # blocked for now by a limit or the kill switch: keep the work and retry


# Everything that reaches a person or acts for them, so an opt-out stops all of it.
CONTACT_ACTIONS = {"send_first_mail", "send_followup", "send_reply", "book_call", "submit_pilot_order"}


class PolicyEngine:
    """Evaluates every action before execution against live registries, memory, and store."""

    def __init__(
        self,
        bundle: RegistryBundle,
        store: OperatorStore,
        memory: ScopedMemoryStore,
        repo_root: Path,
    ) -> None:
        self.bundle = bundle
        self.store = store
        self.memory = memory
        self.repo_root = repo_root

    def refresh_bundle(self, bundle: RegistryBundle) -> None:
        self.bundle = bundle

    def spend_limit_reached(self, sim_day: str) -> bool:
        return self.store.get_daily_spend(sim_day) >= self.bundle.owner.limits.max_spend_usd_per_day

    def evaluate(self, action: PolicyAction, *, virtual_now: str) -> PolicyDecision:
        sim_day = virtual_now[:10]
        owner = self.bundle.owner

        # 0. Kill switch stops every consequential action immediately
        engaged, ks_reason = self.store.is_kill_switch_engaged()
        if engaged:
            return PolicyDecision(
                tier="never",
                allowed_now=False,
                requires_owner_approval=False,
                notify_owner=True,
                reason=f"Kill switch engaged: {ks_reason}",
                triggered_rule_ids=[],
                deferred=True,
            )

        # 1. Rule 1: Sandbox / test-mode only
        if not owner.system_identity.test_mode_only or not action.is_sandbox_target:
            return PolicyDecision(
                tier="never",
                allowed_now=False,
                requires_owner_approval=False,
                notify_owner=True,
                reason="Blocked by Rule 1: non-sandbox outbound target is forbidden.",
                triggered_rule_ids=[1],
            )

        # 2. Rule 2: Permanent opt-out check directly from single-source prospect memory
        if action.prospect_id and action.action_type in CONTACT_ACTIONS:
            opted_out = bool(
                self.memory.get_latest_value("prospect_person", action.prospect_id, "opted_out", False)
            )
            if opted_out:
                return PolicyDecision(
                    tier="never",
                    allowed_now=False,
                    requires_owner_approval=False,
                    notify_owner=False,
                    reason="Blocked by Rule 2: contact opted out and must never be mailed again.",
                    triggered_rule_ids=[2],
                )

            if self.memory.get_latest_value("prospect_person", action.prospect_id, "contact_hold", False):
                return PolicyDecision(
                    tier="wait_for_owner_approval",
                    allowed_now=False,
                    requires_owner_approval=True,
                    notify_owner=True,
                    reason="Waiting for owner (Rule 2): this contact may have asked to be left alone.",
                    triggered_rule_ids=[2],
                )

        # 3. Rule 8: Follow-up & post-reply stop check
        if action.action_type == "send_first_mail" and action.already_replied:
            return PolicyDecision(
                tier="never",
                allowed_now=False,
                requires_owner_approval=False,
                notify_owner=False,
                reason="Blocked by Rule 8: prospect already replied; do not re-send first mail.",
                triggered_rule_ids=[8],
            )
        if action.action_type == "send_followup":
            if action.already_replied:
                return PolicyDecision(
                    tier="never",
                    allowed_now=False,
                    requires_owner_approval=False,
                    notify_owner=False,
                    reason="Blocked by Rule 8: stop automated follow-ups once prospect replies.",
                    triggered_rule_ids=[8],
                )
            if action.followup_count >= owner.limits.max_followups_per_prospect:
                return PolicyDecision(
                    tier="never",
                    allowed_now=False,
                    requires_owner_approval=False,
                    notify_owner=False,
                    reason=f"Blocked by Rule 8: reached max follow-ups ({owner.limits.max_followups_per_prospect}).",
                    triggered_rule_ids=[8],
                )
            if action.days_since_last_contact < 3:
                return PolicyDecision(
                    tier="never",
                    allowed_now=False,
                    requires_owner_approval=False,
                    notify_owner=False,
                    reason="Deferred by Rule 8: follow-ups require at least 3 simulated days spacing.",
                    triggered_rule_ids=[8],
                    deferred=True,
                    only_this_contact=True,
                )

        # Owner limit: cold mails per day. The rest wait for the next day.
        if (
            action.action_type in {"send_first_mail", "send_followup"}
            # Counted here as well, so a caller that forgets to pass the number cannot pass the limit.
            and max(action.outreach_sent_today, self.store.count_outreach(sim_day)) >= owner.limits.max_outreach_per_day
        ):
            return PolicyDecision(
                tier="never",
                allowed_now=False,
                requires_owner_approval=False,
                notify_owner=False,
                reason=f"Deferred: owner limit of {owner.limits.max_outreach_per_day} outreach mails per day reached.",
                triggered_rule_ids=[],
                deferred=True,
            )

        # 4. Rule 5: Evidence guard for any outbound product claim
        verified_files: list[str] = []
        if action.product_id and action.evidence_claim_ids:
            product = self.bundle.products.get(action.product_id)
            if product is None or product.status != "live":
                return PolicyDecision(
                    tier="never",
                    allowed_now=False,
                    requires_owner_approval=False,
                    notify_owner=True,
                    reason=f"Blocked by Rule 5: product '{action.product_id}' is missing or not live.",
                    triggered_rule_ids=[5],
                )
            ev_check = verify_claims_evidence(action.evidence_claim_ids, product, self.repo_root)
            if not ev_check.valid:
                return PolicyDecision(
                    tier="never",
                    allowed_now=False,
                    requires_owner_approval=False,
                    notify_owner=True,
                    reason=(
                        f"Blocked by Rule 5 (Evidence Guard): unverified claims={ev_check.missing_claims}, "
                        f"missing_files={ev_check.missing_files}"
                    ),
                    triggered_rule_ids=[5],
                )
            verified_files = ev_check.verified_files

        # 5. Rule 3: Daily spend limit
        spent_today = self.store.get_daily_spend(sim_day)
        over = spent_today + action.prospective_cost_usd > owner.limits.max_spend_usd_per_day
        if (over or self.spend_limit_reached(sim_day)) and not action.owner_approved:
            return PolicyDecision(
                tier="wait_for_owner_approval",
                allowed_now=False,
                requires_owner_approval=True,
                notify_owner=True,
                reason=(
                    f"Waiting for owner approval (Rule 3): daily spend ${spent_today + action.prospective_cost_usd:.2f} "
                    f"reaches the ${owner.limits.max_spend_usd_per_day:.2f} limit."
                ),
                triggered_rule_ids=[3],
                verified_evidence_files=verified_files,
                deferred=True,
            )

        # 6. Rule 4: Price & discount gate against current product registry price
        if action.quoted_price_usd is not None and action.product_id in self.bundle.products:
            product = self.bundle.products[action.product_id]
            allowed_prices = {product.pricing.standard_usd, product.pricing.pilot_usd}
            if action.quoted_price_usd not in allowed_prices and not action.owner_approved:
                return PolicyDecision(
                    tier="wait_for_owner_approval",
                    allowed_now=False,
                    requires_owner_approval=True,
                    notify_owner=True,
                    reason=(
                        f"Waiting for owner approval (Rule 4): quoted ${action.quoted_price_usd:,.2f} differs from "
                        f"listed prices (${product.pricing.pilot_usd:,.2f} pilot / ${product.pricing.standard_usd:,.2f} standard)."
                    ),
                    triggered_rule_ids=[4, 12],
                    verified_evidence_files=verified_files,
                )

        if action.action_type == "quote_discount" and not action.owner_approved:
            return PolicyDecision(
                tier="wait_for_owner_approval",
                allowed_now=False,
                requires_owner_approval=True,
                notify_owner=True,
                reason="Waiting for owner approval (Rule 4): any discount needs the owner's written approval.",
                triggered_rule_ids=[4],
                verified_evidence_files=verified_files,
            )

        # 7. Rule 6: Unapproved new template
        if not action.template_approved and not action.owner_approved:
            return PolicyDecision(
                tier="wait_for_owner_approval",
                allowed_now=False,
                requires_owner_approval=True,
                notify_owner=True,
                reason="Waiting for owner approval (Rule 6): new or modified outbound template requires owner sign-off.",
                triggered_rule_ids=[6],
                verified_evidence_files=verified_files,
            )

        # 8. Rule 7: Pilot order submission always waits for owner approval
        if action.action_type == "submit_pilot_order" and not action.owner_approved:
            return PolicyDecision(
                tier="wait_for_owner_approval",
                allowed_now=False,
                requires_owner_approval=True,
                notify_owner=True,
                reason="Waiting for owner approval (Rule 7): signed pilot order requires owner approval before calling delivery channel.",
                triggered_rule_ids=[7],
                verified_evidence_files=verified_files,
            )

        # 9. Rule 11: Call booking & owner handoff -> act and tell the owner
        if action.action_type in {"book_call", "handoff_to_owner"}:
            return PolicyDecision(
                tier="act_and_tell_owner",
                allowed_now=True,
                requires_owner_approval=False,
                notify_owner=True,
                reason="Allowed (Rule 11): act and notify owner with prospect context and reason.",
                triggered_rule_ids=[11],
                verified_evidence_files=verified_files,
            )

        # 10. Approved pilot order or standard outbound action
        if action.action_type == "submit_pilot_order" and action.owner_approved:
            return PolicyDecision(
                tier="act_and_tell_owner",
                allowed_now=True,
                requires_owner_approval=False,
                notify_owner=True,
                reason="Allowed (Rule 7): owner approval verified; submitting pilot order and notifying owner.",
                triggered_rule_ids=[7],
                verified_evidence_files=verified_files,
            )

        return PolicyDecision(
            tier="act",
            allowed_now=True,
            requires_owner_approval=False,
            notify_owner=False,
            reason="Allowed within autonomous policy bounds.",
            triggered_rule_ids=[8, 12],
            verified_evidence_files=verified_files,
        )
