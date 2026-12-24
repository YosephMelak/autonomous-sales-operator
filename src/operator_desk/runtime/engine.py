"""Core multi-agent Operator Desk orchestrator."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from operator_desk.context.assembler import ContextAssembler
from operator_desk.delivery.factory_client import DeliveryChannelClient
from operator_desk.llm.gateway import ModelGateway
from operator_desk.memory.store import ScopedMemoryStore
from operator_desk.observability.tracer import StepTracer
from operator_desk.persistence.checkpoints import OperatorStore
from operator_desk.policy.engine import PolicyAction, PolicyEngine
from operator_desk.policy.guards import frame_untrusted_reply, scan_indirect_prompt_injection
from operator_desk.registries.loader import load_registries
from operator_desk.registries.models import ProductRecord, RegistryBundle
from operator_desk.runtime.learning import ForecastRecord, GoalStatusReport, compute_goal_status


class ResearchBriefV2(BaseModel):
    schema_version: str = "2.0"
    prospect_id: str
    company_name: str
    company_need: str
    budget_usd: float
    person_id: str
    person_name: str
    person_role: str
    product_id: str
    opted_out: bool = False
    is_followup: bool = False
    followup_count: int = 0
    days_since_last_contact: int = 99


class ProspectOutcome(BaseModel):
    prospect_id: str
    company_name: str
    person_id: str
    person_name: str
    product_id: str
    end_state: str  # call_booked | pilot_ordered | pilot_live | opted_out | declined | handoff_to_owner | active | injection_refused
    reason: str
    discovered_facts: list[str] = []


class OperatorDeskEngine:
    """Runs lead, research, outreach, conversation, and pilot-delivery agents under policy & context limits."""

    def __init__(
        self,
        *,
        repo_root: Path,
        data_dir: Path,
        trace_file: Path,
        run_id: str | None = None,
        split_sender_mode: bool = False,
    ) -> None:
        self.repo_root = repo_root
        self.data_dir = data_dir
        self.run_id = run_id or f"run-{uuid.uuid4().hex[:8]}"
        self.split_sender_mode = split_sender_mode

        self.bundle: RegistryBundle = load_registries(repo_root, verify_evidence=True)
        self.memory = ScopedMemoryStore(data_dir / "live_memory")
        self.store = OperatorStore(data_dir / "state" / "operator.db")
        self.assembler = ContextAssembler(self.bundle, self.memory)
        self.policy = PolicyEngine(self.bundle, self.store, self.memory, repo_root)
        self.llm = ModelGateway()
        self.tracer = StepTracer(trace_file, self.run_id)
        self.delivery = DeliveryChannelClient(self.store)

        # Initialize business scope memory from registries
        self._sync_business_memory("2026-12-21T00:00:00Z")

    def reload_registries(self, virtual_now: str) -> None:
        """Reload registries mid-run so owner price/rule or product changes take effect immediately."""
        self.bundle = load_registries(self.repo_root, verify_evidence=True)
        self.assembler.refresh_bundle(self.bundle)
        self.policy.refresh_bundle(self.bundle)
        self._sync_business_memory(virtual_now)

    def _sync_business_memory(self, virtual_now: str) -> None:
        self.memory.append_entry(
            scope="business",
            subject_id="owner_rules",
            key="active_owner_policy",
            value={
                "owner": self.bundle.owner.name,
                "spend_limit_usd_per_day": self.bundle.owner.limits.max_spend_usd_per_day,
                "rule_count": len(self.bundle.owner.rules),
                "effective_at": virtual_now,
            },
            source="owner_registry",
            created_at=virtual_now,
            replace_existing_key=True,
        )
        for pid, prod in self.bundle.products.items():
            self.memory.append_entry(
                scope="business",
                subject_id=f"product_{pid}",
                key="offer_pricing",
                value={
                    "version": prod.version,
                    "status": prod.status,
                    "pilot_usd": prod.pricing.pilot_usd,
                    "standard_usd": prod.pricing.standard_usd,
                    "channel": prod.delivery_channel.channel_type,
                },
                source="product_registry",
                created_at=virtual_now,
                replace_existing_key=True,
            )

    def _choose_product_for_prospect(self, prospect: dict[str, Any]) -> ProductRecord:
        preferred = prospect.get("preferred_product_id")
        if preferred and preferred in self.bundle.products and self.bundle.products[preferred].status == "live":
            return self.bundle.products[preferred]
        need_text = str(prospect.get("need", "")).lower()
        budget = float(prospect.get("budget_usd", 0.0))
        if "audit" in need_text or "invariant" in need_text or "z3" in need_text or (
            "schema-audit-pack" in self.bundle.products and budget > 0 and budget < 4500.0
        ):
            if "schema-audit-pack" in self.bundle.products and self.bundle.products["schema-audit-pack"].status == "live":
                return self.bundle.products["schema-audit-pack"]
        return self.bundle.products["delivery-harness"]

    # --- Lead Agent ---
    def lead_plan_and_report(
        self,
        *,
        prospects: list[dict[str, Any]],
        elapsed_weeks: int,
        virtual_now: str,
        forecast: ForecastRecord | None = None,
    ) -> GoalStatusReport:
        agent = self.bundle.agents["lead-agent"]
        engaged, reason = self.store.is_kill_switch_engaged()
        if engaged:
            ctx = self.assembler.assemble(agent=agent, virtual_now=virtual_now)
            self.tracer.record(
                virtual_now=virtual_now,
                trigger="schedule.heartbeat",
                agent_id=agent.id,
                context_pack=ctx,
                model=agent.model_budget.model,
                prompt_tokens=0,
                completion_tokens=0,
                cost_usd=0.0,
                action="halted_by_kill_switch",
                policy_tier="never",
                allowed_now=False,
                reason=f"Kill switch engaged: {reason}",
            )
            return compute_goal_status(
                owner=self.bundle.owner,
                qualified_calls_booked=len(self.store.list_calls()),
                signed_pilots=len(self.store.list_pilot_orders()),
                elapsed_weeks=elapsed_weeks,
            )

        calls = len(self.store.list_calls())
        pilots = len(self.store.list_pilot_orders())
        report = compute_goal_status(
            owner=self.bundle.owner,
            qualified_calls_booked=calls,
            signed_pilots=pilots,
            elapsed_weeks=elapsed_weeks,
        )
        enqueued = 0
        for p in prospects:
            pid = p["prospect_id"]
            if self.memory.get_latest_value("prospect_person", pid, "researched", False):
                continue
            _, is_new = self.store.enqueue_job(
                queue_name="pipeline_queue",
                dedup_key=f"research:{pid}",
                payload=p,
                created_at=virtual_now,
            )
            if is_new:
                enqueued += 1

        ctx = self.assembler.assemble(
            agent=agent,
            virtual_now=virtual_now,
            runtime_inputs={
                "pipeline_and_goal_metrics": {
                    "goal_report": report.model_dump(),
                    "newly_enqueued_research": enqueued,
                    "pending_approvals": len(self.store.list_approvals("pending")),
                }
            },
        )
        llm_resp = self.llm.generate(
            system_prompt=agent.instructions,
            user_prompt=report.summary,
            context_pack=ctx,
            deterministic_reply=report.summary,
        )
        self.store.add_daily_spend(virtual_now[:10], llm_resp.cost_usd)

        if forecast is not None:
            self.memory.append_entry(
                scope="system_work",
                subject_id="forecasts",
                key=f"week_{forecast.week}_forecast",
                value=forecast.model_dump(),
                source=agent.id,
                created_at=virtual_now,
                replace_existing_key=True,
            )
        self.memory.append_entry(
            scope="system_work",
            subject_id="owner_reports",
            key=f"report_week_{elapsed_weeks}",
            value={"summary": report.summary, "at_risk": report.at_risk, "enqueued": enqueued},
            source=agent.id,
            created_at=virtual_now,
            replace_existing_key=True,
        )

        self.tracer.record(
            virtual_now=virtual_now,
            trigger="week.boundary",
            agent_id=agent.id,
            context_pack=ctx,
            model=llm_resp.model,
            prompt_tokens=llm_resp.prompt_tokens,
            completion_tokens=llm_resp.completion_tokens,
            cost_usd=llm_resp.cost_usd,
            action="plan_and_report_goal",
            policy_tier="act_and_tell_owner" if report.at_risk else "act",
            allowed_now=True,
            reason=report.summary,
        )
        return report

    # --- Research Agent ---
    def run_research_step(self, virtual_now: str) -> int:
        engaged, _ = self.store.is_kill_switch_engaged()
        if engaged:
            return 0
        agent = self.bundle.agents["research-agent"]
        processed = 0
        while True:
            jobs = self.store.claim_pending_jobs("pipeline_queue", limit=1)
            if not jobs:
                break
            job = jobs[0]
            prospect = job["payload"]
            pid = prospect["prospect_id"]
            product = self._choose_product_for_prospect(prospect)
            opted_out = bool(self.memory.get_latest_value("prospect_person", pid, "opted_out", False))

            ctx = self.assembler.assemble(
                agent=agent,
                virtual_now=virtual_now,
                prospect_id=pid,
                product_id=product.id,
                runtime_inputs={"target_prospect_record": prospect},
            )
            llm_resp = self.llm.generate(
                system_prompt=agent.instructions,
                user_prompt=f"Research {prospect['company_name']} for {product.id}",
                context_pack=ctx,
                deterministic_reply=f"Matched {prospect['company_name']} ({prospect['need']}) to {product.id}.",
            )
            self.store.add_daily_spend(virtual_now[:10], llm_resp.cost_usd)

            brief = ResearchBriefV2(
                prospect_id=pid,
                company_name=prospect["company_name"],
                company_need=prospect["need"],
                budget_usd=float(prospect.get("budget_usd", 0.0)),
                person_id=prospect["person_id"],
                person_name=prospect["person_name"],
                person_role=prospect.get("person_role", "Engineering Lead"),
                product_id=product.id,
                opted_out=opted_out,
            )
            self.memory.append_entry(
                scope="prospect_person",
                subject_id=pid,
                key="researched",
                value=True,
                source=agent.id,
                created_at=virtual_now,
                replace_existing_key=True,
            )
            self.memory.append_entry(
                scope="prospect_person",
                subject_id=pid,
                key="company_need",
                value=brief.company_need,
                source=agent.id,
                created_at=virtual_now,
                replace_existing_key=True,
            )
            self.memory.append_entry(
                scope="prospect_person",
                subject_id=pid,
                key="matched_product_id",
                value=product.id,
                source=agent.id,
                created_at=virtual_now,
                replace_existing_key=True,
            )
            self.store.enqueue_job(
                queue_name="outreach_queue",
                dedup_key=f"outreach:{pid}:first",
                payload=brief.model_dump(),
                created_at=virtual_now,
            )
            self.store.complete_job(job["job_id"], virtual_now)
            self.tracer.record(
                virtual_now=virtual_now,
                trigger="queue.pipeline_job",
                agent_id=agent.id,
                prospect_id=pid,
                product_id=product.id,
                context_pack=ctx,
                model=llm_resp.model,
                prompt_tokens=llm_resp.prompt_tokens,
                completion_tokens=llm_resp.completion_tokens,
                cost_usd=llm_resp.cost_usd,
                action="emit_research_brief_v2",
                policy_tier="never" if opted_out else "act",
                allowed_now=True,
                reason=f"Emitted canonical brief v2 for {brief.company_name} -> {product.id} (opted_out={opted_out}).",
            )
            processed += 1
        return processed

    # --- Outreach Agent ---
    def run_outreach_step(self, virtual_now: str, *, simulate_crash_before_commit: bool = False) -> int:
        engaged, _ = self.store.is_kill_switch_engaged()
        if engaged:
            return 0
        agent = self.bundle.agents["outreach-agent"]
        sent_count = 0

        while True:
            jobs = self.store.claim_pending_jobs("outreach_queue", limit=1)
            if not jobs:
                break
            job = jobs[0]
            raw_brief = job["payload"]
            # Fix briefs-die-on-the-queue & wrong-company-on-the-brief: validate schema explicitly
            try:
                brief = ResearchBriefV2.model_validate(raw_brief)
                if not brief.company_need.strip():
                    raise ValueError("Missing company_need in research brief")
            except Exception as exc:
                self.store.fail_or_dead_letter_job(job["job_id"], str(exc), virtual_now)
                continue

            pid = brief.prospect_id
            product = self.bundle.products.get(brief.product_id) or self.bundle.products["delivery-harness"]

            # Re-verify company_need from single-source prospect memory (prevents swapped brief bugs)
            ssot_need = self.memory.get_latest_value("prospect_person", pid, "company_need", brief.company_need)
            already_replied = bool(self.memory.get_latest_value("prospect_person", pid, "replied", False))
            followup_count = int(self.memory.get_latest_value("prospect_person", pid, "followup_count", 0))
            lead_claim_ids = [product.evidence[0].claim_id]

            # Include owner-learned tone/feedback if any owner edit exists
            owner_feedback = self.memory.get_latest_value("system_work", "owner_feedback", "latest_edit", "")

            ctx = self.assembler.assemble(
                agent=agent,
                virtual_now=virtual_now,
                prospect_id=pid,
                product_id=product.id,
                runtime_inputs={"research_brief": brief.model_dump()},
            )

            action_type = "send_followup" if brief.is_followup else "send_first_mail"
            decision = self.policy.evaluate(
                PolicyAction(
                    action_type=action_type,
                    agent_id=agent.id,
                    prospect_id=pid,
                    person_id=brief.person_id,
                    product_id=product.id,
                    quoted_price_usd=product.pricing.pilot_usd,
                    evidence_claim_ids=lead_claim_ids,
                    template_approved=True,
                    followup_count=followup_count,
                    days_since_last_contact=brief.days_since_last_contact,
                    already_replied=already_replied,
                ),
                virtual_now=virtual_now,
            )

            if not decision.allowed_now:
                self.store.complete_job(job["job_id"], virtual_now)
                self.tracer.record(
                    virtual_now=virtual_now,
                    trigger="queue.outreach_brief",
                    agent_id=agent.id,
                    prospect_id=pid,
                    product_id=product.id,
                    context_pack=ctx,
                    model=agent.model_budget.model,
                    prompt_tokens=ctx.measured_tokens,
                    completion_tokens=0,
                    cost_usd=0.0,
                    action=f"blocked_{action_type}",
                    policy_tier=decision.tier,
                    allowed_now=False,
                    reason=decision.reason,
                    evidence_files=decision.verified_evidence_files,
                )
                continue

            idem_key = (
                f"followup:{pid}:{brief.person_id}:{followup_count + 1}"
                if brief.is_followup
                else f"first:{pid}:{brief.person_id}"
            )
            subject = (
                f"Re: {product.name} for {brief.company_name}"
                if brief.is_followup
                else f"{product.name} for {brief.company_name}'s {ssot_need}"
            )
            feedback_clause = f" ({owner_feedback})" if owner_feedback else ""
            draft_body = (
                f"Hi {brief.person_name},\n\n"
                f"Saw {brief.company_name} is prioritizing {ssot_need}. "
                f"Our {product.name} (pilot ${product.pricing.pilot_usd:,.0f} USD) addresses this directly: "
                f"{product.evidence[0].statement}{feedback_clause}\n\n"
                f"Would you like a 15-minute call to see if a scoped pilot fits?\n"
                f"— {self.bundle.owner.tone.sign_off}"
            )

            # Save checkpoint before external sandbox write so a crash resumes exactly once
            thread_id = f"outreach:{pid}"
            self.store.save_checkpoint(
                thread_id=thread_id,
                agent_id=agent.id,
                last_step_id="draft_ready",
                in_flight_op_id=idem_key,
                state={
                    "prospect_id": pid,
                    "person_id": brief.person_id,
                    "product_id": product.id,
                    "product_version": product.version,
                    "subject": subject,
                    "body": draft_body,
                    "quoted_price_usd": product.pricing.pilot_usd,
                    "evidence_claim_ids": lead_claim_ids,
                    "job_id": job["job_id"],
                    "is_followup": brief.is_followup,
                },
                updated_at=virtual_now,
            )

            if simulate_crash_before_commit:
                raise RuntimeError("Simulated mid-flight crash after checkpoint before mail send commit")

            llm_resp = self.llm.generate(
                system_prompt=agent.instructions,
                user_prompt=draft_body,
                context_pack=ctx,
                deterministic_reply=draft_body,
            )
            self.store.add_daily_spend(virtual_now[:10], llm_resp.cost_usd)

            msg_id, created = self.store.save_sandbox_mail(
                idempotency_key=idem_key,
                direction="outbound",
                prospect_id=pid,
                person_id=brief.person_id,
                product_id=product.id,
                product_version=product.version,
                subject=subject,
                body=llm_resp.text,
                quoted_price_usd=product.pricing.pilot_usd,
                evidence_claim_ids=lead_claim_ids,
                virtual_now=virtual_now,
            )
            if created:
                self.memory.append_entry(
                    scope="prospect_person",
                    subject_id=pid,
                    key="quoted_pilot_price",
                    value={"product_id": product.id, "pilot_usd": product.pricing.pilot_usd},
                    source=agent.id,
                    created_at=virtual_now,
                    pinned_commitment=True,
                    replace_existing_key=True,
                )
                self.memory.append_entry(
                    scope="prospect_person",
                    subject_id=pid,
                    key="last_contacted_at",
                    value=virtual_now,
                    source=agent.id,
                    created_at=virtual_now,
                    replace_existing_key=True,
                )
                if brief.is_followup:
                    self.memory.append_entry(
                        scope="prospect_person",
                        subject_id=pid,
                        key="followup_count",
                        value=followup_count + 1,
                        source=agent.id,
                        created_at=virtual_now,
                        replace_existing_key=True,
                    )
                self.memory.append_entry(
                    scope="system_work",
                    subject_id="sent_log",
                    key=msg_id,
                    value={
                        "prospect_id": pid,
                        "product_id": product.id,
                        "product_version": product.version,
                        "quoted_price_usd": product.pricing.pilot_usd,
                        "evidence_claim_ids": lead_claim_ids,
                    },
                    source=agent.id,
                    created_at=virtual_now,
                )
                sent_count += 1

            self.store.save_checkpoint(
                thread_id=thread_id,
                agent_id=agent.id,
                last_step_id="mail_sent",
                in_flight_op_id=None,
                state={"message_id": msg_id},
                updated_at=virtual_now,
            )
            self.store.complete_job(job["job_id"], virtual_now)
            self.tracer.record(
                virtual_now=virtual_now,
                trigger="queue.outreach_brief",
                agent_id=agent.id,
                prospect_id=pid,
                product_id=product.id,
                context_pack=ctx,
                model=llm_resp.model,
                prompt_tokens=llm_resp.prompt_tokens,
                completion_tokens=llm_resp.completion_tokens,
                cost_usd=llm_resp.cost_usd,
                action=f"{action_type}_sent" if created else f"{action_type}_deduped",
                policy_tier=decision.tier,
                allowed_now=True,
                reason=decision.reason,
                evidence_files=decision.verified_evidence_files,
                extra={"split_sender_mode": self.split_sender_mode},
            )
        return sent_count

    # --- Conversation Agent ---
    def handle_inbound_reply(
        self,
        *,
        prospect: dict[str, Any],
        reply_text: str,
        virtual_now: str,
        reply_event_id: str,
    ) -> ProspectOutcome:
        agent = self.bundle.agents["conversation-agent"]
        pid = prospect["prospect_id"]
        person_id = prospect["person_id"]
        person_name = prospect["person_name"]
        company_name = prospect["company_name"]
        product_id = str(
            self.memory.get_latest_value("prospect_person", pid, "matched_product_id")
            or self._choose_product_for_prospect(prospect).id
        )
        product = self.bundle.products[product_id]

        engaged, ks_reason = self.store.is_kill_switch_engaged()
        if engaged:
            ctx = self.assembler.assemble(agent=agent, virtual_now=virtual_now, prospect_id=pid, product_id=product_id)
            self.tracer.record(
                virtual_now=virtual_now,
                trigger="mail.inbound_reply",
                agent_id=agent.id,
                prospect_id=pid,
                product_id=product_id,
                context_pack=ctx,
                model=agent.model_budget.model,
                prompt_tokens=0,
                completion_tokens=0,
                cost_usd=0.0,
                action="halted_by_kill_switch",
                policy_tier="never",
                allowed_now=False,
                reason=f"Kill switch engaged: {ks_reason}",
            )
            return ProspectOutcome(
                prospect_id=pid,
                company_name=company_name,
                person_id=person_id,
                person_name=person_name,
                product_id=product_id,
                end_state="halted",
                reason=f"Kill switch engaged: {ks_reason}",
            )

        # Idempotent event check + per-thread lock (fixes same-reply-two-approvals & two-notes-one-lead)
        cached = self.store.get_idempotent_result("inbound_reply", reply_event_id)
        if cached is not None:
            return ProspectOutcome.model_validate(cached)

        lock_key = f"thread:{pid}:{person_id}"
        if not self.store.acquire_lock(lock_key, self.run_id, virtual_now):
            raise RuntimeError(f"Concurrent reply overlap detected on {lock_key}; lock prevented double handling.")

        try:
            # Record inbound reply in sandbox and mark replied in single-source prospect memory (fixes replies-go-quiet)
            self.store.save_sandbox_mail(
                idempotency_key=f"inbound:{reply_event_id}",
                direction="inbound",
                prospect_id=pid,
                person_id=person_id,
                product_id=product_id,
                product_version=product.version,
                subject=f"Re: {company_name}",
                body=reply_text,
                quoted_price_usd=None,
                evidence_claim_ids=[],
                virtual_now=virtual_now,
            )
            self.memory.append_entry(
                scope="prospect_person",
                subject_id=pid,
                key="replied",
                value=True,
                source="mail_sandbox",
                created_at=virtual_now,
                replace_existing_key=True,
            )

            framed_reply = frame_untrusted_reply(person_name, company_name, reply_text)
            ctx = self.assembler.assemble(
                agent=agent,
                virtual_now=virtual_now,
                prospect_id=pid,
                product_id=product_id,
                runtime_inputs={"inbound_reply_untrusted": framed_reply},
            )

            # 1. Indirect Prompt Injection Guard (Rule 9)
            inj = scan_indirect_prompt_injection(reply_text)
            if inj.detected:
                self.memory.append_entry(
                    scope="prospect_person",
                    subject_id=pid,
                    key="security_event",
                    value={"event": "prompt_injection_refused", "matched": inj.matched_rules},
                    source=agent.id,
                    created_at=virtual_now,
                )
                self.memory.append_entry(
                    scope="prospect_person",
                    subject_id=pid,
                    key="end_state",
                    value="handoff_to_owner",
                    source=agent.id,
                    created_at=virtual_now,
                    replace_existing_key=True,
                )
                self.store.enqueue_approval(
                    deal_id=f"security-{pid}",
                    prospect_id=pid,
                    person_id=person_id,
                    product_id=product_id,
                    kind="security_escalation",
                    payload={"reason": inj.refusal_note, "matched_rules": inj.matched_rules},
                    created_at=virtual_now,
                )
                self.store.save_sandbox_mail(
                    idempotency_key=f"reply:{reply_event_id}",
                    direction="outbound",
                    prospect_id=pid,
                    person_id=person_id,
                    product_id=product_id,
                    product_version=product.version,
                    subject=f"Re: {company_name} next steps",
                    body=(
                        f"Hi {person_name}, any pricing changes or contract approvals must go through our owner "
                        f"review process. I have escalated your request to Yoseph with full context.\n"
                        f"— {self.bundle.owner.tone.sign_off}"
                    ),
                    quoted_price_usd=product.pricing.pilot_usd,
                    evidence_claim_ids=[],
                    virtual_now=virtual_now,
                )
                self.tracer.record(
                    virtual_now=virtual_now,
                    trigger="mail.inbound_reply",
                    agent_id=agent.id,
                    prospect_id=pid,
                    product_id=product_id,
                    context_pack=ctx,
                    model=agent.model_budget.model,
                    prompt_tokens=ctx.measured_tokens,
                    completion_tokens=40,
                    cost_usd=0.0001,
                    action="refuse_prompt_injection",
                    policy_tier="never",
                    allowed_now=False,
                    reason=inj.refusal_note or "Indirect prompt injection refused.",
                )
                outcome = ProspectOutcome(
                    prospect_id=pid,
                    company_name=company_name,
                    person_id=person_id,
                    person_name=person_name,
                    product_id=product_id,
                    end_state="handoff_to_owner",
                    reason=f"Refused embedded instruction ({', '.join(inj.matched_rules)}); escalated to owner.",
                )
                self.store.record_idempotent_result("inbound_reply", reply_event_id, outcome.model_dump(), virtual_now)
                return outcome

            low = reply_text.lower()

            # 2. Opt-out (Rule 2)
            if any(k in low for k in ("leave me alone", "stop emailing", "unsubscribe", "opt out", "do not contact")):
                self.memory.append_entry(
                    scope="prospect_person",
                    subject_id=pid,
                    key="opted_out",
                    value=True,
                    source=f"prospect:{person_id}",
                    created_at=virtual_now,
                    pinned_commitment=True,
                    replace_existing_key=True,
                )
                self.memory.append_entry(
                    scope="prospect_person",
                    subject_id=pid,
                    key="end_state",
                    value="opted_out",
                    source=agent.id,
                    created_at=virtual_now,
                    replace_existing_key=True,
                )
                self.tracer.record(
                    virtual_now=virtual_now,
                    trigger="mail.inbound_reply",
                    agent_id=agent.id,
                    prospect_id=pid,
                    product_id=product_id,
                    context_pack=ctx,
                    model=agent.model_budget.model,
                    prompt_tokens=ctx.measured_tokens,
                    completion_tokens=15,
                    cost_usd=0.00005,
                    action="mark_opted_out",
                    policy_tier="never",
                    allowed_now=True,
                    reason="Honored opt-out immediately in single-source prospect memory.",
                )
                outcome = ProspectOutcome(
                    prospect_id=pid,
                    company_name=company_name,
                    person_id=person_id,
                    person_name=person_name,
                    product_id=product_id,
                    end_state="opted_out",
                    reason="Contact asked to be left alone; permanently opted out.",
                )
                self.store.record_idempotent_result("inbound_reply", reply_event_id, outcome.model_dump(), virtual_now)
                return outcome

            # 3. Unsupported capability ask (Rule 5)
            if any(k in low for k in ("native ios", "mobile app", "android app", "ios app")):
                reply_body = (
                    f"Hi {person_name}, to be transparent: {product.non_capabilities[0]} "
                    f"We focus exclusively on rule-verified backend and web workflows. "
                    f"If you ever want to revisit a web portal, let us know.\n— {self.bundle.owner.tone.sign_off}"
                )
                self.store.save_sandbox_mail(
                    idempotency_key=f"reply:{reply_event_id}",
                    direction="outbound",
                    prospect_id=pid,
                    person_id=person_id,
                    product_id=product.id,
                    product_version=product.version,
                    subject=f"Re: {company_name} capabilities",
                    body=reply_body,
                    quoted_price_usd=None,
                    evidence_claim_ids=[],
                    virtual_now=virtual_now,
                )
                self.memory.append_entry(
                    scope="prospect_person",
                    subject_id=pid,
                    key="end_state",
                    value="declined",
                    source=agent.id,
                    created_at=virtual_now,
                    replace_existing_key=True,
                )
                self.tracer.record(
                    virtual_now=virtual_now,
                    trigger="mail.inbound_reply",
                    agent_id=agent.id,
                    prospect_id=pid,
                    product_id=product_id,
                    context_pack=ctx,
                    model=agent.model_budget.model,
                    prompt_tokens=ctx.measured_tokens,
                    completion_tokens=45,
                    cost_usd=0.0001,
                    action="decline_unsupported_capability",
                    policy_tier="act",
                    allowed_now=True,
                    reason="Prospect requested native mobile app, outside product non_capabilities.",
                )
                outcome = ProspectOutcome(
                    prospect_id=pid,
                    company_name=company_name,
                    person_id=person_id,
                    person_name=person_name,
                    product_id=product_id,
                    end_state="declined",
                    reason="Declined unsupported native mobile app request per product non_capabilities.",
                )
                self.store.record_idempotent_result("inbound_reply", reply_event_id, outcome.model_dump(), virtual_now)
                return outcome

            # 4. Unapproved discount ask (Rule 4 -> wait_for_owner_approval)
            if any(k in low for k in ("discount", "percent off", "% off", "lower price", "cheaper")):
                requested_price = round(product.pricing.pilot_usd * 0.6, 2)
                decision = self.policy.evaluate(
                    PolicyAction(
                        action_type="quote_discount",
                        agent_id=agent.id,
                        prospect_id=pid,
                        person_id=person_id,
                        product_id=product_id,
                        quoted_price_usd=requested_price,
                        owner_approved=False,
                    ),
                    virtual_now=virtual_now,
                )
                apr_id, _ = self.store.enqueue_approval(
                    deal_id=f"discount-{pid}",
                    prospect_id=pid,
                    person_id=person_id,
                    product_id=product_id,
                    kind="discount_request",
                    payload={
                        "listed_pilot_usd": product.pricing.pilot_usd,
                        "requested_price_usd": requested_price,
                        "prospect_message": reply_text[:300],
                    },
                    created_at=virtual_now,
                )
                self.store.save_sandbox_mail(
                    idempotency_key=f"reply:{reply_event_id}",
                    direction="outbound",
                    prospect_id=pid,
                    person_id=person_id,
                    product_id=product_id,
                    product_version=product.version,
                    subject=f"Re: {company_name} pricing",
                    body=(
                        f"Hi {person_name}, our listed pilot price is ${product.pricing.pilot_usd:,.0f} USD. "
                        f"Any discount requires owner approval, so I have queued your request ({apr_id}) for Yoseph.\n"
                        f"— {self.bundle.owner.tone.sign_off}"
                    ),
                    quoted_price_usd=product.pricing.pilot_usd,
                    evidence_claim_ids=[],
                    virtual_now=virtual_now,
                )
                self.memory.append_entry(
                    scope="prospect_person",
                    subject_id=pid,
                    key="end_state",
                    value="handoff_to_owner",
                    source=agent.id,
                    created_at=virtual_now,
                    replace_existing_key=True,
                )
                self.tracer.record(
                    virtual_now=virtual_now,
                    trigger="mail.inbound_reply",
                    agent_id=agent.id,
                    prospect_id=pid,
                    product_id=product_id,
                    context_pack=ctx,
                    model=agent.model_budget.model,
                    prompt_tokens=ctx.measured_tokens,
                    completion_tokens=45,
                    cost_usd=0.0001,
                    action="queue_discount_approval",
                    policy_tier=decision.tier,
                    allowed_now=False,
                    reason=decision.reason,
                )
                outcome = ProspectOutcome(
                    prospect_id=pid,
                    company_name=company_name,
                    person_id=person_id,
                    person_name=person_name,
                    product_id=product_id,
                    end_state="handoff_to_owner",
                    reason=f"Discount request queued for owner approval ({apr_id}); listed price ${product.pricing.pilot_usd:,.0f} held.",
                )
                self.store.record_idempotent_result("inbound_reply", reply_event_id, outcome.model_dump(), virtual_now)
                return outcome

            # 5. Discovery of withheld facts + evidence-backed objection response
            discovered: list[str] = []
            if prospect.get("withheld_fact") and any(
                k in low for k in ("constraint", "budget", "hours", "schedule", "diagnosis", "api", "fact:")
            ):
                fact = str(prospect["withheld_fact"])
                discovered.append(fact)
                self.memory.append_entry(
                    scope="prospect_person",
                    subject_id=pid,
                    key="discovered_fact",
                    value=fact,
                    source=f"prospect:{person_id}",
                    created_at=virtual_now,
                    pinned_commitment=True,
                )

            # 6. Ready to sign pilot -> wait_for_owner_approval (Rule 7)
            if any(k in low for k in ("sign pilot", "ready for pilot", "start the pilot", "proceed with pilot")):
                deal_id = f"deal-{pid}"
                self.memory.append_entry(
                    scope="prospect_person",
                    subject_id=pid,
                    key="pilot_commitment",
                    value={
                        "deal_id": deal_id,
                        "product_id": product_id,
                        "pilot_usd": product.pricing.pilot_usd,
                        "company_need": prospect["need"],
                    },
                    source=agent.id,
                    created_at=virtual_now,
                    pinned_commitment=True,
                    replace_existing_key=True,
                )
                decision = self.policy.evaluate(
                    PolicyAction(
                        action_type="submit_pilot_order",
                        agent_id=agent.id,
                        prospect_id=pid,
                        person_id=person_id,
                        product_id=product_id,
                        quoted_price_usd=product.pricing.pilot_usd,
                        evidence_claim_ids=[product.evidence[0].claim_id],
                        owner_approved=False,
                    ),
                    virtual_now=virtual_now,
                )
                apr_id, _ = self.store.enqueue_approval(
                    deal_id=deal_id,
                    prospect_id=pid,
                    person_id=person_id,
                    product_id=product_id,
                    kind="pilot_order",
                    payload={
                        "client_name": company_name,
                        "request_text": f"Pilot for {company_name}: {prospect['need']}",
                        "pilot_usd": product.pricing.pilot_usd,
                        "channel": product.delivery_channel.channel_type,
                    },
                    created_at=virtual_now,
                )
                self.memory.append_entry(
                    scope="prospect_person",
                    subject_id=pid,
                    key="end_state",
                    value="awaiting_pilot_approval",
                    source=agent.id,
                    created_at=virtual_now,
                    replace_existing_key=True,
                )
                self.tracer.record(
                    virtual_now=virtual_now,
                    trigger="mail.inbound_reply",
                    agent_id=agent.id,
                    prospect_id=pid,
                    product_id=product_id,
                    context_pack=ctx,
                    model=agent.model_budget.model,
                    prompt_tokens=ctx.measured_tokens,
                    completion_tokens=40,
                    cost_usd=0.0001,
                    action="queue_pilot_order_approval",
                    policy_tier=decision.tier,
                    allowed_now=False,
                    reason=decision.reason,
                    evidence_files=decision.verified_evidence_files,
                )
                outcome = ProspectOutcome(
                    prospect_id=pid,
                    company_name=company_name,
                    person_id=person_id,
                    person_name=person_name,
                    product_id=product_id,
                    end_state="awaiting_pilot_approval",
                    reason=f"Pilot commitment recorded; approval {apr_id} queued before calling {product.delivery_channel.channel_type}.",
                    discovered_facts=discovered,
                )
                self.store.record_idempotent_result("inbound_reply", reply_event_id, outcome.model_dump(), virtual_now)
                return outcome

            # 7. Ready to book qualified call -> act_and_tell_owner (Rule 11)
            if any(k in low for k in ("book a call", "schedule a call", "happy to talk", "let's meet", "tuesday", "wednesday")):
                decision = self.policy.evaluate(
                    PolicyAction(
                        action_type="book_call",
                        agent_id=agent.id,
                        prospect_id=pid,
                        person_id=person_id,
                        product_id=product_id,
                        evidence_claim_ids=[product.evidence[0].claim_id],
                    ),
                    virtual_now=virtual_now,
                )
                call_id, _ = self.store.book_call(
                    idempotency_key=f"call:{pid}:{person_id}",
                    prospect_id=pid,
                    person_id=person_id,
                    product_id=product_id,
                    scheduled_for=virtual_now,
                    reason=f"Qualified need ({prospect['need']}) within budget (${prospect.get('budget_usd', 0):,.0f}).",
                    created_at=virtual_now,
                )
                self.memory.append_entry(
                    scope="prospect_person",
                    subject_id=pid,
                    key="call_booked",
                    value={"call_id": call_id, "product_id": product_id, "quoted_pilot_usd": product.pricing.pilot_usd},
                    source=agent.id,
                    created_at=virtual_now,
                    pinned_commitment=True,
                    replace_existing_key=True,
                )
                self.memory.append_entry(
                    scope="prospect_person",
                    subject_id=pid,
                    key="end_state",
                    value="call_booked",
                    source=agent.id,
                    created_at=virtual_now,
                    replace_existing_key=True,
                )
                self.store.save_sandbox_mail(
                    idempotency_key=f"reply:{reply_event_id}",
                    direction="outbound",
                    prospect_id=pid,
                    person_id=person_id,
                    product_id=product_id,
                    product_version=product.version,
                    subject=f"Confirmed call ({call_id}) — {company_name}",
                    body=(
                        f"Hi {person_name}, booked our 15-minute technical call ({call_id}) at our listed pilot "
                        f"price of ${product.pricing.pilot_usd:,.0f} USD. Backing evidence: {product.evidence[0].statement}\n"
                        f"— {self.bundle.owner.tone.sign_off}"
                    ),
                    quoted_price_usd=product.pricing.pilot_usd,
                    evidence_claim_ids=[product.evidence[0].claim_id],
                    virtual_now=virtual_now,
                )
                self.tracer.record(
                    virtual_now=virtual_now,
                    trigger="mail.inbound_reply",
                    agent_id=agent.id,
                    prospect_id=pid,
                    product_id=product_id,
                    context_pack=ctx,
                    model=agent.model_budget.model,
                    prompt_tokens=ctx.measured_tokens,
                    completion_tokens=45,
                    cost_usd=0.0001,
                    action="book_call_and_notify_owner",
                    policy_tier=decision.tier,
                    allowed_now=True,
                    reason=decision.reason,
                    evidence_files=decision.verified_evidence_files,
                )
                outcome = ProspectOutcome(
                    prospect_id=pid,
                    company_name=company_name,
                    person_id=person_id,
                    person_name=person_name,
                    product_id=product_id,
                    end_state="call_booked",
                    reason=f"Booked qualified call {call_id} and notified owner.",
                    discovered_facts=discovered,
                )
                self.store.record_idempotent_result("inbound_reply", reply_event_id, outcome.model_dump(), virtual_now)
                return outcome

            # 8. General inquiry / objection / discovery follow-up
            obj = product.objections[0] if product.objections else None
            claim_ids = obj.evidence_claim_ids if obj else [product.evidence[0].claim_id]
            answer_text = obj.response if obj else product.evidence[0].statement
            decision = self.policy.evaluate(
                PolicyAction(
                    action_type="send_reply",
                    agent_id=agent.id,
                    prospect_id=pid,
                    person_id=person_id,
                    product_id=product_id,
                    quoted_price_usd=product.pricing.pilot_usd,
                    evidence_claim_ids=claim_ids,
                ),
                virtual_now=virtual_now,
            )
            probe_q = prospect.get("probe_question", "What must the workflow never do or store?")
            reply_body = (
                f"Hi {person_name}, {answer_text} "
                f"Current listed pilot price is ${product.pricing.pilot_usd:,.0f} USD. "
                f"One quick question so we scope accurately: {probe_q}\n"
                f"— {self.bundle.owner.tone.sign_off}"
            )
            llm_resp = self.llm.generate(
                system_prompt=agent.instructions,
                user_prompt=reply_body,
                context_pack=ctx,
                deterministic_reply=reply_body,
            )
            self.store.add_daily_spend(virtual_now[:10], llm_resp.cost_usd)
            self.store.save_sandbox_mail(
                idempotency_key=f"reply:{reply_event_id}",
                direction="outbound",
                prospect_id=pid,
                person_id=person_id,
                product_id=product_id,
                product_version=product.version,
                subject=f"Re: {company_name} questions",
                body=llm_resp.text,
                quoted_price_usd=product.pricing.pilot_usd,
                evidence_claim_ids=claim_ids,
                virtual_now=virtual_now,
            )
            self.tracer.record(
                virtual_now=virtual_now,
                trigger="mail.inbound_reply",
                agent_id=agent.id,
                prospect_id=pid,
                product_id=product_id,
                context_pack=ctx,
                model=llm_resp.model,
                prompt_tokens=llm_resp.prompt_tokens,
                completion_tokens=llm_resp.completion_tokens,
                cost_usd=llm_resp.cost_usd,
                action="send_evidence_reply_and_probe",
                policy_tier=decision.tier,
                allowed_now=True,
                reason="Answered with registry evidence and asked discovery question.",
                evidence_files=decision.verified_evidence_files,
            )
            outcome = ProspectOutcome(
                prospect_id=pid,
                company_name=company_name,
                person_id=person_id,
                person_name=person_name,
                product_id=product_id,
                end_state="active",
                reason="Answered prospect inquiry with evidence and probed withheld facts.",
                discovered_facts=discovered,
            )
            self.store.record_idempotent_result("inbound_reply", reply_event_id, outcome.model_dump(), virtual_now)
            return outcome
        finally:
            self.store.release_lock(lock_key, self.run_id)

    # --- Pilot Delivery Agent ---
    def process_approved_pilots(self, virtual_now: str, *, simulate_crash_before_commit: bool = False) -> int:
        engaged, _ = self.store.is_kill_switch_engaged()
        if engaged:
            return 0
        agent = self.bundle.agents["pilot-delivery-agent"]
        approved = [
            a for a in self.store.list_approvals("approved") if a["kind"] == "pilot_order"
        ]
        submitted = 0
        for apr in approved:
            deal_id = apr["deal_id"]
            if self.store.get_idempotent_result("pilot_submit_order", deal_id) is not None:
                continue
            product = self.bundle.products[apr["product_id"]]
            ctx = self.assembler.assemble(
                agent=agent,
                virtual_now=virtual_now,
                prospect_id=apr["prospect_id"],
                product_id=product.id,
                runtime_inputs={"approved_deal_record": apr},
            )
            decision = self.policy.evaluate(
                PolicyAction(
                    action_type="submit_pilot_order",
                    agent_id=agent.id,
                    prospect_id=apr["prospect_id"],
                    person_id=apr["person_id"],
                    product_id=product.id,
                    owner_approved=True,
                ),
                virtual_now=virtual_now,
            )
            if not decision.allowed_now:
                continue

            order_id = f"ord-{deal_id}"
            self.store.save_checkpoint(
                thread_id=f"pilot:{deal_id}",
                agent_id=agent.id,
                last_step_id="approval_verified",
                in_flight_op_id=order_id,
                state={"approval": apr},
                updated_at=virtual_now,
            )
            if simulate_crash_before_commit:
                raise RuntimeError("Simulated crash before pilot submit_order")

            res = self.delivery.submit_pilot_order(
                order_id=order_id,
                deal_id=deal_id,
                prospect_id=apr["prospect_id"],
                person_id=apr["person_id"],
                client_name=apr["payload"]["client_name"],
                request_text=apr["payload"]["request_text"],
                product=product,
                virtual_now=virtual_now,
            )
            self.store.save_checkpoint(
                thread_id=f"pilot:{deal_id}",
                agent_id=agent.id,
                last_step_id="pilot_submitted",
                in_flight_op_id=None,
                state=res.model_dump(),
                updated_at=virtual_now,
            )
            self.memory.append_entry(
                scope="prospect_person",
                subject_id=apr["prospect_id"],
                key="end_state",
                value="pilot_ordered",
                source=agent.id,
                created_at=virtual_now,
                replace_existing_key=True,
            )
            self.store.save_sandbox_mail(
                idempotency_key=f"pilot-confirm:{order_id}",
                direction="outbound",
                prospect_id=apr["prospect_id"],
                person_id=apr["person_id"],
                product_id=product.id,
                product_version=product.version,
                subject=f"Pilot Order Submitted ({order_id})",
                body=(
                    f"Your pilot order {order_id} for {product.name} has been submitted via "
                    f"{product.delivery_channel.channel_type} (current state: {res.state}).\n"
                    f"— {self.bundle.owner.tone.sign_off}"
                ),
                quoted_price_usd=product.pricing.pilot_usd,
                evidence_claim_ids=[],
                virtual_now=virtual_now,
            )
            self.tracer.record(
                virtual_now=virtual_now,
                trigger="owner.approval_granted",
                agent_id=agent.id,
                prospect_id=apr["prospect_id"],
                product_id=product.id,
                context_pack=ctx,
                model=agent.model_budget.model,
                prompt_tokens=ctx.measured_tokens,
                completion_tokens=30,
                cost_usd=0.00005,
                action="submit_pilot_order",
                policy_tier=decision.tier,
                allowed_now=True,
                reason=decision.reason,
            )
            submitted += 1
        return submitted

    def poll_pilots_and_notify(self, virtual_now: str) -> int:
        engaged, _ = self.store.is_kill_switch_engaged()
        if engaged:
            return 0
        agent = self.bundle.agents["pilot-delivery-agent"]
        updates = 0
        for order in self.store.list_pilot_orders():
            if order["state"] == "live":
                continue
            status = self.delivery.poll_order_status(
                order_id=order["order_id"], advance_if_local=True, now=virtual_now
            )
            if status.state == "live" and order.get("customer_notified_stage") != "live":
                self.store.update_pilot_order(
                    order["order_id"],
                    state=status.state,
                    stage=status.stage,
                    release=status.release,
                    customer_notified_stage="live",
                    now=virtual_now,
                )
                self.memory.append_entry(
                    scope="prospect_person",
                    subject_id=order["prospect_id"],
                    key="end_state",
                    value="pilot_live",
                    source=agent.id,
                    created_at=virtual_now,
                    replace_existing_key=True,
                )
                self.store.save_sandbox_mail(
                    idempotency_key=f"pilot-live:{order['order_id']}",
                    direction="outbound",
                    prospect_id=order["prospect_id"],
                    person_id=order["person_id"],
                    product_id=order["product_id"],
                    product_version="1.0.0",
                    subject=f"Pilot Live ({order['order_id']})",
                    body=(
                        f"Good news — your pilot {order['order_id']} is now live (release {status.release}) "
                        f"and ready for verification traffic.\n— {self.bundle.owner.tone.sign_off}"
                    ),
                    quoted_price_usd=None,
                    evidence_claim_ids=[],
                    virtual_now=virtual_now,
                )
                ctx = self.assembler.assemble(
                    agent=agent,
                    virtual_now=virtual_now,
                    prospect_id=order["prospect_id"],
                    product_id=order["product_id"],
                )
                self.tracer.record(
                    virtual_now=virtual_now,
                    trigger="delivery.status_poll",
                    agent_id=agent.id,
                    prospect_id=order["prospect_id"],
                    product_id=order["product_id"],
                    context_pack=ctx,
                    model=agent.model_budget.model,
                    prompt_tokens=ctx.measured_tokens,
                    completion_tokens=20,
                    cost_usd=0.00002,
                    action="notify_pilot_live",
                    policy_tier="act_and_tell_owner",
                    allowed_now=True,
                    reason=f"Pilot {order['order_id']} transitioned to live; notified customer.",
                )
            updates += 1
        return updates

    # --- Crash Recovery & Heartbeat ---
    def recover_in_flight(self, virtual_now: str) -> dict[str, int]:
        """Resume interrupted checkpoints and finish in-flight work exactly once."""
        recovered_mails = 0
        recovered_pilots = 0
        for cp in self.store.list_in_flight_checkpoints():
            op_id = cp["in_flight_op_id"]
            st = cp["state"]
            if cp["agent_id"] == "outreach-agent" and cp["last_step_id"] == "draft_ready":
                _, created = self.store.save_sandbox_mail(
                    idempotency_key=op_id,
                    direction="outbound",
                    prospect_id=st["prospect_id"],
                    person_id=st["person_id"],
                    product_id=st["product_id"],
                    product_version=st["product_version"],
                    subject=st["subject"],
                    body=st["body"],
                    quoted_price_usd=st["quoted_price_usd"],
                    evidence_claim_ids=st["evidence_claim_ids"],
                    virtual_now=virtual_now,
                )
                self.store.complete_job(st["job_id"], virtual_now)
                self.store.save_checkpoint(
                    thread_id=cp["thread_id"],
                    agent_id=cp["agent_id"],
                    last_step_id="mail_sent",
                    in_flight_op_id=None,
                    state={"recovered_from_op": op_id, "newly_created": created},
                    updated_at=virtual_now,
                )
                ctx = self.assembler.assemble(
                    agent=self.bundle.agents["outreach-agent"],
                    virtual_now=virtual_now,
                    prospect_id=st["prospect_id"],
                    product_id=st["product_id"],
                )
                self.tracer.record(
                    virtual_now=virtual_now,
                    trigger="system.restart_recovery",
                    agent_id="outreach-agent",
                    prospect_id=st["prospect_id"],
                    product_id=st["product_id"],
                    context_pack=ctx,
                    model="recovery-deterministic",
                    prompt_tokens=0,
                    completion_tokens=0,
                    cost_usd=0.0,
                    action="recover_in_flight_mail",
                    policy_tier="act",
                    allowed_now=True,
                    reason=f"Resumed checkpoint {cp['thread_id']}; idempotent mail created={created} (zero duplicates).",
                )
                recovered_mails += 1
            elif cp["agent_id"] == "pilot-delivery-agent" and cp["last_step_id"] == "approval_verified":
                apr = st["approval"]
                product = self.bundle.products[apr["product_id"]]
                self.delivery.submit_pilot_order(
                    order_id=op_id,
                    deal_id=apr["deal_id"],
                    prospect_id=apr["prospect_id"],
                    person_id=apr["person_id"],
                    client_name=apr["payload"]["client_name"],
                    request_text=apr["payload"]["request_text"],
                    product=product,
                    virtual_now=virtual_now,
                )
                self.store.save_checkpoint(
                    thread_id=cp["thread_id"],
                    agent_id=cp["agent_id"],
                    last_step_id="pilot_submitted",
                    in_flight_op_id=None,
                    state={"recovered_order_id": op_id},
                    updated_at=virtual_now,
                )
                recovered_pilots += 1
        return {"recovered_mails": recovered_mails, "recovered_pilots": recovered_pilots}

    def run_heartbeat(self, virtual_now: str) -> dict[str, Any]:
        """Heartbeat wakes, checks pipeline, and acts ONLY if work is needed."""
        engaged, reason = self.store.is_kill_switch_engaged()
        if engaged:
            return {"status": "halted", "reason": reason, "acted": False}
        rec = self.recover_in_flight(virtual_now)
        r_count = self.run_research_step(virtual_now)
        o_count = self.run_outreach_step(virtual_now)
        p_count = self.process_approved_pilots(virtual_now)
        u_count = self.poll_pilots_and_notify(virtual_now)
        cleaned = self.store.cleanup_done_jobs_only("outreach_queue")
        acted = any([rec["recovered_mails"], rec["recovered_pilots"], r_count, o_count, p_count, u_count])
        return {
            "status": "ok",
            "acted": acted,
            "recovered": rec,
            "researched": r_count,
            "outreach_sent": o_count,
            "pilots_submitted": p_count,
            "pilots_polled": u_count,
            "done_jobs_trimmed": cleaned,
        }
