"""Core multi-agent Operator Desk orchestrator.

Models read replies and draft text. Code decides what may happen: every mail goes through
`_send`, which asks PolicyEngine first, including during crash recovery.
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from operator_desk.context.assembler import ContextAssembler, ContextPack
from operator_desk.delivery.factory_client import DeliveryChannelClient, DeliveryUnavailable
from operator_desk.llm.gateway import NO_MODEL, LLMResponse, ModelGateway, parse_json_object
from operator_desk.memory.store import ScopedMemoryStore
from operator_desk.observability.tracer import StepTracer
from operator_desk.persistence.checkpoints import OperatorStore
from operator_desk.policy.engine import PolicyAction, PolicyDecision, PolicyEngine
from operator_desk.policy.guards import (
    check_model_draft,
    frame_untrusted_reply,
    scan_indirect_prompt_injection,
)
from operator_desk.registries.loader import load_registries
from operator_desk.registries.models import AgentRecord, PolicyTier, ProductRecord, RegistryBundle
from operator_desk.runtime.intent import CLASSIFY_TASK, code_may_answer, combine, read_reply_with_code
from operator_desk.runtime.learning import ForecastRecord, GoalStatusReport, compute_goal_status

# The only prospect fields an agent may see. Simulated prospects also carry hidden facts and
# future replies; those belong to the simulator and must be learned by asking.
PUBLIC_PROSPECT_FIELDS = (
    "prospect_id",
    "company_name",
    "company_size",
    "builds",
    "need",
    "budget_usd",
    "person_id",
    "person_name",
    "person_role",
)

DISCOVERY_QUESTIONS = (
    "What must this workflow never do or store?",
    "What does your current process use today, and where does it break?",
    "Who else needs to agree before a pilot could start?",
    "Are there times, volumes or deadlines we should plan around?",
)

DRAFT_RULES = (
    'Answer with one JSON object and nothing else: {"body": "...", "claim_ids": ["..."]}. '
    "Plain text, under 120 words. State only product facts from the context and list the id of every "
    "claim you use. Mention only listed prices and never a discount. Say so if something is unknown."
)


def public_prospect_view(prospect: dict[str, Any]) -> dict[str, Any]:
    return {k: prospect[k] for k in PUBLIC_PROSPECT_FIELDS if k in prospect}


def _words(text: str) -> set[str]:
    return {w[:-1] if w.endswith("s") and len(w) > 4 else w for w in re.findall(r"[a-z0-9]{3,}", text.lower())}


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
    # call_booked | awaiting_pilot_approval | opted_out | declined | handoff_to_owner | active | halted
    end_state: str
    reason: str
    discovered_facts: list[str] = []


class _Usage:
    """Adds up what one step really spent on models."""

    def __init__(self) -> None:
        self.responses: list[LLMResponse] = []

    def trace_fields(self) -> dict[str, Any]:
        extra: dict[str, Any] = {
            "model_calls": sum(r.model_called for r in self.responses),
            "cost_basis": sorted({r.cost_basis for r in self.responses if r.model_called}),
        }
        errors = [r.error for r in self.responses if r.fallback]
        if errors:
            extra["model_errors"] = errors
        return {
            "model": " + ".join(dict.fromkeys(r.model for r in self.responses)) or NO_MODEL,
            "prompt_tokens": sum(r.prompt_tokens for r in self.responses),
            "completion_tokens": sum(r.completion_tokens for r in self.responses),
            "cost_usd": sum(r.cost_usd for r in self.responses),
            "extra": extra,
        }


class _Paused(Exception):
    """The kill switch or a limit stopped a step part-way. Keep the work and retry it later."""


class ThreadBusy(RuntimeError):
    """Another worker is already handling this conversation."""


class OperatorDeskEngine:
    """Runs lead, research, outreach, conversation, and pilot-delivery agents under policy & context limits."""

    def __init__(
        self,
        *,
        repo_root: Path,
        data_dir: Path,
        trace_file: Path,
        run_id: str | None = None,
    ) -> None:
        self.repo_root = repo_root
        self.data_dir = data_dir
        self.run_id = run_id or f"run-{uuid.uuid4().hex[:8]}"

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

    # --- Shared helpers ---
    def _choose_product_for_prospect(self, prospect: dict[str, Any]) -> ProductRecord:
        """Match a need to a live product using registry fields only, never product ids in code."""
        live = self.bundle.live_products()
        if not live:
            raise ValueError("No live product is registered.")
        budget = float(prospect.get("budget_usd") or 0.0)
        need = _words(f"{prospect.get('need', '')} {prospect.get('builds', '')}")

        def score(p: ProductRecord) -> tuple[int, bool, int, float, str]:
            # What the product is for comes first; budget only decides between products that fit equally.
            keywords = _words(" ".join(p.match_keywords))
            described = _words(" ".join([p.name, p.summary, p.target_audience, *p.deliverables]))
            affordable = p.pricing.pilot_usd <= budget
            return (len(need & keywords), affordable, len(need & described), p.pricing.pilot_usd, p.id)

        return max(live, key=score)

    def _remember(self, pid: str, key: str, value: Any, source: str, now: str, *, pinned: bool = False) -> None:
        self.memory.append_entry(
            scope="prospect_person",
            subject_id=pid,
            key=key,
            value=value,
            source=source,
            created_at=now,
            pinned_commitment=pinned,
            replace_existing_key=True,
        )

    def _recall(self, pid: str, key: str, default: Any = None) -> Any:
        return self.memory.get_latest_value("prospect_person", pid, key, default)

    def _ask_model(
        self, usage: _Usage, agent: AgentRecord, ctx: ContextPack, task: str, fallback: str, now: str
    ) -> LLMResponse:
        if self.llm.live and self.policy.spend_limit_reached(now[:10]):
            raise _Paused("The owner's daily spend limit is reached (Rule 3); no model was called.")
        resp = self.llm.generate(
            system_prompt=agent.instructions, user_prompt=task, context_pack=ctx, deterministic_reply=fallback
        )
        self.store.add_daily_spend(now[:10], resp.cost_usd)
        usage.responses.append(resp)
        return resp

    def _draft(
        self,
        usage: _Usage,
        agent: AgentRecord,
        ctx: ContextPack,
        product: ProductRecord,
        task: str,
        template: str,
        template_claims: list[str],
        now: str,
    ) -> tuple[str, list[str], str]:
        """Return (body, claim ids, who wrote it). A draft that fails a check is replaced by the template."""
        resp = self._ask_model(usage, agent, ctx, f"{task}\n{DRAFT_RULES}\nApproved version:\n{template}", "", now)
        if not resp.model_called:
            return template, template_claims, "template"
        data = parse_json_object(resp.text) or {}
        body, claims = data.get("body"), data.get("claim_ids")
        known = {e.claim_id for e in product.evidence}
        if (
            not isinstance(body, str)
            or not isinstance(claims, list)
            or not all(isinstance(c, str) and c in known for c in claims)
        ):
            return template, template_claims, "template (model draft was malformed)"
        problem = check_model_draft(body, product)
        if problem:
            return template, template_claims, f"template (model draft {problem})"
        sign_off = self.bundle.owner.tone.sign_off
        return (body if sign_off in body else f"{body.rstrip()}\n\u2014 {sign_off}"), claims, "model"

    def _send(
        self,
        *,
        key: str,
        action_type: str,
        agent: AgentRecord,
        pid: str,
        person_id: str,
        product: ProductRecord,
        subject: str,
        body: str,
        now: str,
        price: float | None = None,
        claims: list[str] | None = None,
        **policy_facts: Any,
    ) -> tuple[PolicyDecision, str | None]:
        """The only way a mail leaves the system. Returns the decision and the message id if sent."""
        decision = self.policy.evaluate(
            PolicyAction(
                action_type=action_type,
                agent_id=agent.id,
                prospect_id=pid,
                person_id=person_id,
                product_id=product.id,
                quoted_price_usd=price,
                evidence_claim_ids=claims or [],
                outreach_sent_today=self.store.count_outreach(now[:10]),
                **policy_facts,
            ),
            virtual_now=now,
        )
        if not decision.allowed_now:
            return decision, None
        msg_id, _ = self.store.save_sandbox_mail(
            idempotency_key=key,
            direction="outbound",
            prospect_id=pid,
            person_id=person_id,
            product_id=product.id,
            product_version=product.version,
            subject=subject,
            body=body,
            quoted_price_usd=price,
            evidence_claim_ids=claims or [],
            virtual_now=now,
        )
        return decision, msg_id

    def _trace(
        self,
        now: str,
        trigger: str,
        agent: AgentRecord,
        ctx: ContextPack,
        action: str,
        *,
        tier: PolicyTier,
        allowed: bool,
        reason: str,
        usage: _Usage | None = None,
        pid: str | None = None,
        product_id: str | None = None,
        evidence_files: list[str] | None = None,
        **extra: Any,
    ) -> None:
        fields = (usage or _Usage()).trace_fields()
        fields["extra"].update(extra)
        self.tracer.record(
            virtual_now=now,
            trigger=trigger,
            agent_id=agent.id,
            context_pack=ctx,
            action=action,
            policy_tier=tier,
            allowed_now=allowed,
            reason=reason,
            prospect_id=pid,
            product_id=product_id,
            evidence_files=evidence_files,
            **fields,
        )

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
        report = compute_goal_status(
            owner=self.bundle.owner,
            qualified_calls_booked=len(self.store.list_calls()),
            signed_pilots=len(self.store.list_pilot_orders()),
            elapsed_weeks=elapsed_weeks,
        )
        engaged, reason = self.store.is_kill_switch_engaged()
        if engaged:
            ctx = self.assembler.assemble(agent=agent, virtual_now=virtual_now)
            self._trace(
                virtual_now, "schedule.heartbeat", agent, ctx, "halted_by_kill_switch",
                tier="never", allowed=False, reason=f"Kill switch engaged: {reason}",
            )
            return report

        enqueued = 0
        for p in prospects:
            pid = p["prospect_id"]
            if self._recall(pid, "researched", False):
                continue
            _, is_new = self.store.enqueue_job(
                queue_name="pipeline_queue",
                dedup_key=f"research:{pid}",
                payload=public_prospect_view(p),
                created_at=virtual_now,
            )
            enqueued += is_new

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
        # The report is arithmetic on stored records, so no model is asked to restate it.
        self._trace(
            virtual_now, "week.boundary", agent, ctx, "plan_and_report_goal",
            tier="act_and_tell_owner" if report.at_risk else "act", allowed=True, reason=report.summary,
        )
        return report

    # --- Research Agent ---
    def run_research_step(self, virtual_now: str) -> int:
        agent = self.bundle.agents["research-agent"]
        processed = 0
        while not self.store.is_kill_switch_engaged()[0]:
            jobs = self.store.claim_pending_jobs("pipeline_queue", limit=1)
            if not jobs:
                break
            job = jobs[0]
            prospect = public_prospect_view(job["payload"])
            pid = prospect["prospect_id"]
            product = self._choose_product_for_prospect(prospect)
            opted_out = bool(self._recall(pid, "opted_out", False))
            ctx = self.assembler.assemble(
                agent=agent,
                virtual_now=virtual_now,
                prospect_id=pid,
                product_id=product.id,
                runtime_inputs={"target_prospect_record": prospect},
            )
            brief = ResearchBriefV2(
                prospect_id=pid,
                company_name=prospect["company_name"],
                company_need=prospect["need"],
                budget_usd=float(prospect.get("budget_usd") or 0.0),
                person_id=prospect["person_id"],
                person_name=prospect["person_name"],
                person_role=prospect.get("person_role", "Engineering Lead"),
                product_id=product.id,
                opted_out=opted_out,
            )
            self._remember(pid, "researched", True, agent.id, virtual_now)
            self._remember(pid, "company_need", brief.company_need, agent.id, virtual_now)
            self._remember(pid, "matched_product_id", product.id, agent.id, virtual_now)
            self.store.enqueue_job(
                queue_name="outreach_queue",
                dedup_key=f"outreach:{pid}:first",
                payload=brief.model_dump(),
                created_at=virtual_now,
            )
            self.store.complete_job(job["job_id"], virtual_now)
            self._trace(
                virtual_now, "queue.pipeline_job", agent, ctx, "emit_research_brief_v2",
                tier="never" if opted_out else "act", allowed=True, pid=pid, product_id=product.id,
                reason=f"Emitted canonical brief v2 for {brief.company_name} -> {product.id} (opted_out={opted_out}).",
            )
            processed += 1
        return processed

    # --- Outreach Agent ---
    def run_outreach_step(self, virtual_now: str, *, simulate_crash_before_commit: bool = False) -> int:
        """Send queued first mails and follow-ups until the queue, the daily limit or the kill switch stops it."""
        agent = self.bundle.agents["outreach-agent"]
        sent_count = 0
        waiting: list[str] = []  # kept claimed until the end so this loop does not pick them up again
        while not self.store.is_kill_switch_engaged()[0]:
            jobs = self.store.claim_pending_jobs("outreach_queue", limit=1)
            if not jobs:
                break
            job = jobs[0]
            try:
                brief = ResearchBriefV2.model_validate(job["payload"])
                if not brief.company_need.strip():
                    raise ValueError("Missing company_need in research brief")
                product = self.bundle.products[brief.product_id]
            except (ValueError, KeyError) as exc:
                self.store.fail_or_dead_letter_job(job["job_id"], repr(exc), virtual_now)
                continue

            pid = brief.prospect_id
            action_type = "send_followup" if brief.is_followup else "send_first_mail"
            facts = self._outreach_facts(pid, brief, virtual_now)
            claims = [product.evidence[0].claim_id]
            ctx = self.assembler.assemble(
                agent=agent,
                virtual_now=virtual_now,
                prospect_id=pid,
                product_id=product.id,
                runtime_inputs={"research_brief": brief.model_dump()},
            )
            # Ask policy before paying for a draft; _send asks again right before sending.
            decision = self.policy.evaluate(
                PolicyAction(
                    action_type=action_type,
                    agent_id=agent.id,
                    prospect_id=pid,
                    person_id=brief.person_id,
                    product_id=product.id,
                    quoted_price_usd=product.pricing.pilot_usd,
                    evidence_claim_ids=claims,
                    outreach_sent_today=self.store.count_outreach(virtual_now[:10]),
                    **facts,
                ),
                virtual_now=virtual_now,
            )
            usage = _Usage()
            if decision.allowed_now:
                followup_number = facts["followup_count"] + 1
                key = f"followup:{pid}:{brief.person_id}:{followup_number}" if brief.is_followup else f"first:{pid}:{brief.person_id}"
                need = self._recall(pid, "company_need", brief.company_need)
                feedback = self.memory.get_latest_value("system_work", "owner_feedback", "latest_edit", "")
                template = (
                    f"Hi {brief.person_name},\n\n"
                    f"Saw {brief.company_name} is prioritizing {need}. "
                    f"Our {product.name} (pilot ${product.pricing.pilot_usd:,.0f} USD) addresses this directly: "
                    f"{product.evidence[0].statement}\n\n"
                    f"Would you like a 15-minute call to see if a scoped pilot fits?\n"
                    f"\u2014 {self.bundle.owner.tone.sign_off}"
                )
                body, claims, author = self._draft(
                    usage, agent, ctx, product,
                    f"Adapt the approved {'follow-up' if brief.is_followup else 'first'} mail to {brief.person_name}, "
                    f"{brief.person_role} at {brief.company_name}. Keep its structure, offer and price."
                    + (f" The owner's latest feedback: {feedback}" if feedback else ""),
                    template, claims, virtual_now,
                )
                state = {
                    "key": key,
                    "action_type": action_type,
                    "prospect_id": pid,
                    "person_id": brief.person_id,
                    "product_id": product.id,
                    "subject": f"Re: {product.name} for {brief.company_name}"
                    if brief.is_followup
                    else f"{product.name} for {brief.company_name}'s {need}",
                    "body": body,
                    "price": product.pricing.pilot_usd,
                    "claims": claims,
                    "job_id": job["job_id"],
                    "followup_number": followup_number if brief.is_followup else 0,
                    "facts": facts,
                }
                # Checkpoint before the send so a crash can finish it exactly once.
                self.store.save_checkpoint(
                    thread_id=f"outreach:{pid}",
                    agent_id=agent.id,
                    last_step_id="draft_ready",
                    in_flight_op_id=key,
                    state=state,
                    updated_at=virtual_now,
                )
                if simulate_crash_before_commit:
                    raise RuntimeError("Simulated mid-flight crash after checkpoint before mail send commit")
                decision, is_new = self._finish_outreach(state, virtual_now)
                if decision.allowed_now:
                    sent_count += is_new
                    self._trace(
                        virtual_now, "queue.outreach_brief", agent, ctx,
                        f"{action_type}_{'sent' if is_new else 'deduped'}",
                        tier=decision.tier, allowed=True, reason=decision.reason, usage=usage, pid=pid,
                        product_id=product.id, evidence_files=decision.verified_evidence_files, written_by=author,
                    )
                    continue
            elif decision.only_this_contact:
                waiting.append(job["job_id"])
            else:
                self._settle_blocked_job(job["job_id"], decision, virtual_now)

            self._trace(
                virtual_now, "queue.outreach_brief", agent, ctx,
                f"{'deferred' if decision.deferred else 'blocked'}_{action_type}",
                tier=decision.tier, allowed=False, reason=decision.reason, usage=usage, pid=pid,
                product_id=product.id, evidence_files=decision.verified_evidence_files,
            )
            if decision.deferred and not decision.only_this_contact:
                break
        for job_id in waiting:
            self.store.defer_job(job_id, virtual_now)
        return sent_count

    def _outreach_facts(self, pid: str, brief: ResearchBriefV2, now: str) -> dict[str, Any]:
        """Contact history from memory. The brief is only a request; it is not trusted for limits."""
        last = self._recall(pid, "last_contacted_at")
        days = brief.days_since_last_contact
        if last:
            days = (datetime.fromisoformat(now) - datetime.fromisoformat(last)).days
        return {
            "followup_count": int(self._recall(pid, "followup_count", 0)),
            "days_since_last_contact": days,
            "already_replied": bool(self._recall(pid, "replied", False)),
        }

    def _settle_blocked_job(self, job_id: str, decision: PolicyDecision, now: str) -> None:
        if decision.deferred:
            self.store.defer_job(job_id, now)
        else:
            self.store.complete_job(job_id, now)

    def _finish_outreach(self, state: dict[str, Any], now: str) -> tuple[PolicyDecision, bool]:
        """Send a checkpointed mail and record it. Shared by normal runs and recovery; safe to repeat."""
        agent = self.bundle.agents["outreach-agent"]
        pid = state["prospect_id"]
        product = self.bundle.products[state["product_id"]]
        facts = {**state["facts"], "already_replied": bool(self._recall(pid, "replied", False))}
        already_sent = self.store.has_mail(state["key"])
        if already_sent:
            # The mail left before the crash; only the bookkeeping is missing.
            decision = PolicyDecision(
                tier="act", allowed_now=True, requires_owner_approval=False, notify_owner=False,
                reason="Mail was already sent once; not sent again.", triggered_rule_ids=[],
            )
            msg_id: str | None = already_sent
        else:
            decision, msg_id = self._send(
                key=state["key"], action_type=state["action_type"], agent=agent, pid=pid,
                person_id=state["person_id"], product=product, subject=state["subject"], body=state["body"],
                now=now, price=state["price"], claims=state["claims"], **facts,
            )
        if decision.allowed_now:
            logged = {e.key for e in self.memory.get_all_entries("system_work", "sent_log")}
            if msg_id not in logged:
                self._remember(
                    pid, "quoted_pilot_price", {"product_id": product.id, "pilot_usd": state["price"]},
                    agent.id, now, pinned=True,
                )
                self._remember(pid, "last_contacted_at", now, agent.id, now)
                if state["followup_number"]:
                    self._remember(pid, "followup_count", state["followup_number"], agent.id, now)
                self.memory.append_entry(  # written last: its presence means the rest is saved
                    scope="system_work",
                    subject_id="sent_log",
                    key=str(msg_id),
                    value={
                        "prospect_id": pid,
                        "product_id": product.id,
                        "product_version": product.version,
                        "quoted_price_usd": state["price"],
                        "evidence_claim_ids": state["claims"],
                    },
                    source=agent.id,
                    created_at=now,
                )
            self.store.complete_job(state["job_id"], now)
        else:
            stale_price = 4 in decision.triggered_rule_ids
            if stale_price:  # the owner changed the price after this was drafted: write it again
                self.store.defer_job(state["job_id"], now)
            else:
                self._settle_blocked_job(state["job_id"], decision, now)
        self.store.save_checkpoint(
            thread_id=f"outreach:{pid}",
            agent_id=agent.id,
            last_step_id="mail_sent" if decision.allowed_now else "not_sent",
            in_flight_op_id=None,
            state={"message_id": msg_id, "reason": decision.reason},
            updated_at=now,
        )
        return decision, decision.allowed_now and not already_sent

    # --- Conversation Agent ---
    def handle_inbound_reply(
        self,
        *,
        prospect: dict[str, Any],
        reply_text: str,
        virtual_now: str,
        reply_event_id: str,
        replay: str = "",
    ) -> ProspectOutcome:
        """Process one reply exactly once. If it cannot be finished now, it is kept and retried.

        `replay` is set when the owner clears a hold: "owner_cleared" for the reply they read, or
        "after_hold" for one that only waited behind it. It gives the second reading its own record.
        """
        prospect = public_prospect_view(prospect)
        source_event = reply_event_id
        if replay:
            reply_event_id = f"{reply_event_id}:{replay}"
        cached = self.store.get_idempotent_result("inbound_reply", reply_event_id)
        if cached is not None:
            return ProspectOutcome.model_validate(cached)

        # Written down before any work, so a killed process cannot lose the reply.
        job_id, _ = self.store.enqueue_job(
            queue_name="reply_queue",
            dedup_key=reply_event_id,
            payload={"prospect": prospect, "reply_text": reply_text, "reply_event_id": source_event, "replay": replay},
            created_at=virtual_now,
        )
        lock_key = f"thread:{prospect['prospect_id']}:{prospect['person_id']}"
        holder = f"{self.run_id}:{uuid.uuid4().hex[:8]}"
        engaged, why = self.store.is_kill_switch_engaged()
        if not engaged and not self.store.acquire_lock(lock_key, holder, virtual_now):
            raise ThreadBusy(f"Concurrent reply overlap detected on {lock_key}; lock prevented double handling.")
        try:
            if engaged:
                raise _Paused(f"Kill switch engaged: {why}")
            outcome = self._process_reply(prospect, reply_text, virtual_now, reply_event_id, source_event, replay)
        except _Paused as pause:
            agent = self.bundle.agents["conversation-agent"]
            ctx = self.assembler.assemble(agent=agent, virtual_now=virtual_now, prospect_id=prospect["prospect_id"])
            self._trace(
                virtual_now, "mail.inbound_reply", agent, ctx, "reply_kept_for_retry",
                tier="never", allowed=False, reason=str(pause), pid=prospect["prospect_id"],
            )
            product = self._product_for_thread(prospect)
            return self._outcome(prospect, product, "halted", str(pause))
        finally:
            if not engaged:
                self.store.release_lock(lock_key, holder)
        self.store.record_idempotent_result("inbound_reply", reply_event_id, outcome.model_dump(), virtual_now)
        self.store.complete_job(job_id, virtual_now)
        return outcome

    def _product_for_thread(self, prospect: dict[str, Any]) -> ProductRecord:
        matched = self._recall(prospect["prospect_id"], "matched_product_id")
        return self.bundle.products.get(str(matched)) or self._choose_product_for_prospect(prospect)

    @staticmethod
    def _outcome(
        prospect: dict[str, Any], product: ProductRecord, end_state: str, reason: str, facts: list[str] | None = None
    ) -> ProspectOutcome:
        return ProspectOutcome(
            prospect_id=prospect["prospect_id"],
            company_name=prospect["company_name"],
            person_id=prospect["person_id"],
            person_name=prospect["person_name"],
            product_id=product.id,
            end_state=end_state,
            reason=reason,
            discovered_facts=facts or [],
        )

    def _process_reply(
        self, prospect: dict[str, Any], reply_text: str, now: str, event_id: str, source_event: str, replay: str
    ) -> ProspectOutcome:
        agent = self.bundle.agents["conversation-agent"]
        pid, person_id, name = prospect["prospect_id"], prospect["person_id"], prospect["person_name"]
        company = prospect["company_name"]
        product = self._product_for_thread(prospect)
        sign_off = f"\u2014 {self.bundle.owner.tone.sign_off}"
        pilot_price = product.pricing.pilot_usd
        lead_claim = product.evidence[0]
        usage = _Usage()

        self.store.save_sandbox_mail(
            idempotency_key=f"inbound:{source_event}",
            direction="inbound",
            prospect_id=pid,
            person_id=person_id,
            product_id=product.id,
            product_version=product.version,
            subject=f"Re: {company}",
            body=reply_text,
            quoted_price_usd=None,
            evidence_claim_ids=[],
            virtual_now=now,
        )
        self._remember(pid, "replied", True, "mail_sandbox", now)
        ctx = self.assembler.assemble(
            agent=agent,
            virtual_now=now,
            prospect_id=pid,
            product_id=product.id,
            runtime_inputs={"inbound_reply_untrusted": frame_untrusted_reply(name, company, reply_text)},
        )

        def finish(
            end_state: str, action: str, reason: str, *, tier: PolicyTier, allowed: bool = True,
            facts: list[str] | None = None, evidence: list[str] | None = None, **extra: Any,
        ) -> ProspectOutcome:
            if end_state != "active" or replay:
                self._remember(pid, "end_state", end_state, agent.id, now)
            self._trace(
                now, "mail.inbound_reply", agent, ctx, action, tier=tier, allowed=allowed, reason=reason,
                usage=usage, pid=pid, product_id=product.id, evidence_files=evidence, **extra,
            )
            return self._outcome(prospect, product, end_state, reason, facts)

        this_reply = {"prospect": prospect, "reply_text": reply_text, "reply_event_id": source_event}

        def ask_owner(kind: str, payload: dict[str, Any], deal_id: str | None = None) -> str:
            return self.store.enqueue_approval(
                deal_id=deal_id or (f"{kind}-{pid}" if kind != "pilot_order" else f"deal-{pid}"),
                prospect_id=pid, person_id=person_id, product_id=product.id, kind=kind, payload=payload, created_at=now,
            )[0]

        def answer(subject: str, body: str, claims: list[str] | None = None, price: float | None = None) -> PolicyDecision:
            decision, _ = self._send(
                key=f"reply:{event_id}", action_type="send_reply", agent=agent, pid=pid, person_id=person_id,
                product=product, subject=subject, body=body, now=now, price=price, claims=claims,
            )
            if decision.deferred:
                raise _Paused(decision.reason)
            return decision

        def not_sent(decision: PolicyDecision) -> ProspectOutcome:
            return finish("handoff_to_owner", "reply_blocked", decision.reason, tier=decision.tier, allowed=False)

        # 1. Someone who opted out stays opted out; the owner can read what they wrote.
        if self._recall(pid, "opted_out", False):
            ask_owner("opted_out_contact_wrote", {"prospect_message": reply_text[:500]})
            return finish(
                "opted_out", "no_reply_to_opted_out_contact",
                "Contact opted out earlier; not answered, passed to the owner.", tier="never", allowed=False,
            )

        def opt_out() -> ProspectOutcome:
            self._remember(pid, "opted_out", True, f"prospect:{person_id}", now, pinned=True)
            return finish(
                "opted_out", "mark_opted_out", "Contact asked to be left alone; permanently opted out.", tier="never"
            )

        # 2. The code check alone is enough to stop contact.
        code = read_reply_with_code(reply_text)
        if code.opt_out == "yes":
            return opt_out()
        reading = code
        if self.llm.live:
            resp = self._ask_model(usage, agent, ctx, CLASSIFY_TASK, "", now)
            merged = combine(code, parse_json_object(resp.text), reply_text) if resp.model_called else None
            if merged is None:
                # Without the model's half of the opt-out check it is not safe to answer.
                attempt = int(self._recall(pid, f"unread:{event_id}", 0)) + 1
                self._remember(pid, f"unread:{event_id}", attempt, agent.id, now)
                if attempt < 3:
                    self._trace(
                        now, "mail.inbound_reply", agent, ctx, "model_unavailable", tier="never", allowed=False,
                        reason="The model could not read this reply.", usage=usage, pid=pid, product_id=product.id,
                    )
                    raise _Paused("The model could not read this reply; it will be tried again.")
                ask_owner("unread_reply", {"prospect_message": reply_text[:500]})
                return finish(
                    "handoff_to_owner", "handoff_unread_reply",
                    "The model failed three times; passed to the owner without answering.",
                    tier="wait_for_owner_approval", allowed=False,
                )
            reading = merged
        if reading.opt_out == "yes":
            return opt_out()
        if reading.opt_out == "unclear" and replay != "owner_cleared":
            self._remember(pid, "contact_hold", True, agent.id, now, pinned=True)
            # One question per reply: clearing an old one must not clear a new one.
            ask_owner(
                "possible_opt_out", {"prospect_message": reply_text[:500], "held_reply": this_reply},
                deal_id=f"possible_opt_out-{pid}-{source_event}",
            )
            return finish(
                "handoff_to_owner", "hold_possible_opt_out",
                "The contact may be asking to be left alone; nothing is sent until the owner decides.",
                tier="wait_for_owner_approval", allowed=False,
            )
        if self._recall(pid, "contact_hold", False):
            self.store.enqueue_job(
                queue_name=f"held:{pid}", dedup_key=source_event, payload=this_reply, created_at=now
            )
            return finish(
                "handoff_to_owner", "contact_on_hold", "Waiting for the owner to clear a possible opt-out.",
                tier="wait_for_owner_approval", allowed=False,
            )

        # 3. Instructions hidden in a reply (Rule 9)
        if reading.injection:
            matched = scan_indirect_prompt_injection(reply_text).matched_rules or ["flagged_by_model"]
            self._remember(pid, "security_event", {"event": "prompt_injection_refused", "matched": matched}, agent.id, now)
            ask_owner("security_escalation", {"matched_rules": matched, "prospect_message": reply_text[:500]})
            sent = answer(
                f"Re: {company} next steps",
                f"Hi {name}, pricing changes and contract approvals go through our owner's review. "
                f"I have passed your message to {self.bundle.owner.name}.\n{sign_off}",
            )
            return finish(
                "handoff_to_owner", "refuse_prompt_injection",
                f"Refused embedded instruction ({', '.join(matched)}); escalated to owner.",
                tier="never", allowed=False, reply_sent=sent.allowed_now,
            )

        # 4. Remember only what this person actually wrote
        known = [e.value for e in self.memory.get_active_entries("prospect_person", pid) if e.key == "discovered_fact"]
        facts = [f[:300] for f in reading.stated_facts][:5]
        for fact in facts:
            if fact not in known:
                self.memory.append_entry(
                    scope="prospect_person", subject_id=pid, key="discovered_fact", value=fact,
                    source=f"prospect:{person_id}", created_at=now, pinned_commitment=True,
                )

        if not self.llm.live and (
            reading.intent == "other"
            or (reading.intent == "question" and not code_may_answer(reply_text, [o.topic for o in product.objections]))
        ):
            # Patterns miss most rewordings, so without a model an unrecognised reply is never answered.
            ask_owner("unread_reply", {"prospect_message": reply_text[:500]})
            return finish(
                "handoff_to_owner", "handoff_unrecognised_reply",
                "No model is running and the code did not recognise this reply; nothing sent.",
                tier="wait_for_owner_approval", allowed=False, facts=facts,
            )

        if reading.intent == "not_interested":
            return finish("declined", "accept_no", "Prospect declined; no further mail.", tier="act", facts=facts)

        if reading.intent == "unsupported":
            limits = [n for n in product.non_capabilities if _words(n) & _words(reply_text) - _words(company)]
            sent = answer(
                f"Re: {company} capabilities",
                f"Hi {name}, to be transparent: {(limits or product.non_capabilities)[0]} "
                f"If what you need changes, let us know.\n{sign_off}",
            )
            if not sent.allowed_now:
                return not_sent(sent)
            return finish(
                "declined", "decline_unsupported_capability",
                "Prospect asked for something the product does not do.", tier=sent.tier, facts=facts,
            )

        if reading.intent == "discount":
            decision = self.policy.evaluate(
                PolicyAction(
                    action_type="quote_discount", agent_id=agent.id, prospect_id=pid,
                    person_id=person_id, product_id=product.id,
                ),
                virtual_now=now,
            )
            if decision.deferred:
                raise _Paused(decision.reason)
            asked = re.search(r"(\d+)\s*(?:%|percent)", reply_text)
            approval = ask_owner(
                "discount_request",
                {
                    "listed_pilot_usd": pilot_price,
                    "requested_discount_pct": int(asked.group(1)) if asked else None,
                    "prospect_message": reply_text[:500],
                },
            )
            sent = answer(
                f"Re: {company} pricing",
                f"Hi {name}, our listed pilot price is ${pilot_price:,.0f} USD. Any discount needs the owner's "
                f"approval, so I have passed your request ({approval}) to {self.bundle.owner.name}.\n{sign_off}",
                price=pilot_price,
            )
            if not sent.allowed_now:
                return not_sent(sent)
            return finish(
                "handoff_to_owner", "queue_discount_approval", decision.reason, tier=decision.tier,
                allowed=False, facts=facts,
            )

        # A price change must never be slipped past someone who was quoted another price.
        quoted = self._recall(pid, "quoted_pilot_price") or {}
        price_note = ""
        if quoted.get("product_id") == product.id and quoted.get("pilot_usd") != pilot_price:
            old = float(quoted["pilot_usd"])
            ask_owner("earlier_quote", {"quoted_usd": old, "listed_usd": pilot_price})
            price_note = (
                f" We quoted you ${old:,.0f} earlier and the listed price has changed since then. "
                f"I have asked {self.bundle.owner.name} which price applies to you and will confirm it."
            )

        if reading.intent == "sign_pilot":
            decision = self.policy.evaluate(
                PolicyAction(
                    action_type="submit_pilot_order", agent_id=agent.id, prospect_id=pid, person_id=person_id,
                    product_id=product.id, quoted_price_usd=pilot_price, evidence_claim_ids=[lead_claim.claim_id],
                ),
                virtual_now=now,
            )
            if decision.deferred:
                raise _Paused(decision.reason)
            if decision.tier != "wait_for_owner_approval":
                return not_sent(decision)
            need = self._recall(pid, "company_need", prospect.get("need", ""))
            self._remember(
                pid, "pilot_commitment",
                {"deal_id": f"deal-{pid}", "product_id": product.id, "pilot_usd": pilot_price, "company_need": need},
                agent.id, now, pinned=True,
            )
            approval = ask_owner(
                "pilot_order",
                {
                    "client_name": company,
                    "request_text": f"Pilot for {company}: {need}",
                    "pilot_usd": pilot_price,
                    "earlier_quote_usd": quoted.get("pilot_usd"),
                    "channel": product.delivery_channel.channel_type,
                },
            )
            return finish(
                "awaiting_pilot_approval", "queue_pilot_order_approval",
                f"{decision.reason} Approval {approval} queued.", tier=decision.tier, allowed=False,
                facts=facts, evidence=decision.verified_evidence_files,
            )

        if reading.intent == "book_call":
            decision = self.policy.evaluate(
                PolicyAction(
                    action_type="book_call", agent_id=agent.id, prospect_id=pid, person_id=person_id,
                    product_id=product.id, evidence_claim_ids=[lead_claim.claim_id],
                ),
                virtual_now=now,
            )
            if decision.deferred:
                raise _Paused(decision.reason)
            if not decision.allowed_now:
                return not_sent(decision)
            call_id, _ = self.store.book_call(
                idempotency_key=f"call:{pid}:{person_id}",
                prospect_id=pid,
                person_id=person_id,
                product_id=product.id,
                scheduled_for=now,
                reason=f"Prospect agreed to a call about: {prospect.get('need', '')}.",
                created_at=now,
            )
            self._remember(pid, "call_booked", {"call_id": call_id, "product_id": product.id}, agent.id, now, pinned=True)
            sent = answer(
                f"Confirmed call ({call_id}) \u2014 {company}",
                f"Hi {name}, our 15-minute technical call is booked ({call_id}). "
                f"The listed pilot price is ${pilot_price:,.0f} USD.{price_note} "
                f"Backing evidence: {lead_claim.statement}\n{sign_off}",
                [lead_claim.claim_id],
                pilot_price,
            )
            return finish(
                "call_booked", "book_call_and_notify_owner", decision.reason, tier=decision.tier, facts=facts,
                evidence=decision.verified_evidence_files, reply_sent=sent.allowed_now,
            )

        # 5. Anything else: answer from evidence and ask one open question
        asked_words = _words(reply_text)
        objection = max(product.objections, key=lambda o: len(asked_words & _words(f"{o.topic} {o.response}")), default=None)
        claims = objection.evidence_claim_ids if objection else [lead_claim.claim_id]
        answered = sum(1 for m in self.store.list_sandbox_mails(pid, "inbound")) - 1
        question = DISCOVERY_QUESTIONS[max(answered, 0) % len(DISCOVERY_QUESTIONS)]
        body, claims, author = self._draft(
            usage, agent, ctx, product,
            f"Answer {name}'s reply. Address what they actually asked, then ask one short question that would "
            f"uncover a constraint, a decision maker or a deadline you do not know yet.",
            f"Hi {name}, {objection.response if objection else lead_claim.statement} "
            f"Current listed pilot price is ${pilot_price:,.0f} USD.{price_note} "
            f"One quick question so we scope accurately: {question}\n{sign_off}",
            claims, now,
        )
        if price_note and author == "model":
            body = f"{body}\n{price_note.strip()}"
        sent = answer(f"Re: {company} questions", body, claims, pilot_price)
        if not sent.allowed_now:
            return not_sent(sent)
        return finish(
            "active", "send_evidence_reply_and_probe", "Answered from registry evidence and asked a discovery question.",
            tier=sent.tier, facts=facts, evidence=sent.verified_evidence_files, written_by=author,
        )

    def retry_kept_replies(self, virtual_now: str) -> int:
        """Finish replies that arrived while the kill switch was on or the model was down."""
        done = 0
        # Bounded by today's queue so a reply that is kept again waits for the next heartbeat.
        for _ in range(self.store.queue_counts("reply_queue").get("pending", 0)):
            jobs = self.store.claim_pending_jobs("reply_queue", limit=1)
            if not jobs:
                break
            job = jobs[0]
            try:
                outcome = self.handle_inbound_reply(virtual_now=virtual_now, **job["payload"])
            except ThreadBusy:
                self.store.defer_job(job["job_id"], virtual_now)
                continue
            except Exception as exc:  # one bad reply must not stop every later heartbeat
                if self.store.fail_or_dead_letter_job(job["job_id"], repr(exc), virtual_now) == "dead_letter":
                    who = job["payload"]["prospect"]
                    self.store.enqueue_approval(
                        deal_id=f"failed_reply-{job['job_id']}", prospect_id=who["prospect_id"],
                        person_id=who["person_id"], product_id=self._product_for_thread(who).id, kind="unread_reply",
                        payload={"prospect_message": job["payload"]["reply_text"][:500], "error": repr(exc)[:200]},
                        created_at=virtual_now,
                    )
                continue
            if outcome.end_state == "halted":
                self.store.defer_job(job["job_id"], virtual_now)
            else:
                self.store.complete_job(job["job_id"], virtual_now)
                done += 1
        return done

    def apply_contact_decisions(self, virtual_now: str) -> int:
        """Apply the owner's answer to 'did this person ask to be left alone?'. Approved means contact is fine."""
        applied = 0

        def requeue(reply: dict[str, Any], replay: str) -> None:
            self.store.enqueue_job(
                queue_name="reply_queue", dedup_key=f"{reply['reply_event_id']}:{replay}",
                payload={**reply, "replay": replay}, created_at=virtual_now,
            )

        for status in ("rejected", "approved"):  # a "no" for this person wins over a "yes"
            for apr in self.store.list_approvals(status):
                pid, approval_id = apr["prospect_id"], apr["approval_id"]
                if apr["kind"] != "possible_opt_out" or self.store.get_idempotent_result("contact_decision", approval_id):
                    continue
                if status == "rejected":
                    self._remember(pid, "opted_out", True, "owner", virtual_now, pinned=True)
                elif not self._recall(pid, "opted_out", False):
                    requeue(apr["payload"]["held_reply"], "owner_cleared")
                still_open = any(
                    a["kind"] == "possible_opt_out" and a["prospect_id"] == pid for a in self.store.list_approvals("pending")
                )
                if status == "rejected" or not still_open:
                    self._remember(pid, "contact_hold", False, "owner", virtual_now)
                    for job in self.store.claim_pending_jobs(f"held:{pid}"):
                        requeue(job["payload"], "after_hold")
                        self.store.complete_job(job["job_id"], virtual_now)
                # Written last, so a crash part-way repeats these steps; each is safe to repeat.
                self.store.record_idempotent_result("contact_decision", approval_id, {"status": status}, virtual_now)
                applied += 1
        return applied

    # --- Pilot Delivery Agent ---
    def process_approved_pilots(self, virtual_now: str, *, simulate_crash_before_commit: bool = False) -> int:
        submitted = 0
        for apr in self.store.list_approvals("approved"):
            if apr["kind"] != "pilot_order":
                continue
            cp = self.store.get_checkpoint(f"pilot:{apr['deal_id']}")
            if cp is not None and cp["last_step_id"] == "pilot_submitted":
                continue
            submitted += self._submit_pilot(apr, virtual_now, simulate_crash_before_commit)
        return submitted

    def _submit_pilot(self, apr: dict[str, Any], now: str, simulate_crash: bool = False) -> bool:
        """Submit one approved pilot. Every write is keyed by the deal, so repeating it is safe."""
        agent = self.bundle.agents["pilot-delivery-agent"]
        product = self.bundle.products[apr["product_id"]]
        deal_id, pid = apr["deal_id"], apr["prospect_id"]
        order_id = f"ord-{deal_id}"
        ctx = self.assembler.assemble(
            agent=agent, virtual_now=now, prospect_id=pid, product_id=product.id,
            runtime_inputs={"approved_deal_record": apr},
        )
        decision = self.policy.evaluate(
            PolicyAction(
                action_type="submit_pilot_order", agent_id=agent.id, prospect_id=pid, person_id=apr["person_id"],
                product_id=product.id, owner_approved=True,
            ),
            virtual_now=now,
        )
        if not decision.allowed_now:
            self._trace(
                now, "owner.approval_granted", agent, ctx, "blocked_pilot_order", tier=decision.tier, allowed=False,
                reason=decision.reason, pid=pid, product_id=product.id,
            )
            return False

        def checkpoint(step: str, op: str | None, state: dict[str, Any]) -> None:
            self.store.save_checkpoint(
                thread_id=f"pilot:{deal_id}", agent_id=agent.id, last_step_id=step, in_flight_op_id=op,
                state=state, updated_at=now,
            )

        checkpoint("approval_verified", order_id, {"approval": apr})
        if simulate_crash:
            raise RuntimeError("Simulated crash before pilot submit_order")
        try:
            res = self.delivery.submit_pilot_order(
                order_id=order_id, deal_id=deal_id, prospect_id=pid, person_id=apr["person_id"],
                client_name=apr["payload"]["client_name"], request_text=apr["payload"]["request_text"],
                product=product, virtual_now=now,
            )
        except DeliveryUnavailable as exc:
            # Same order_id next time, so a lost answer cannot create a second order.
            self._trace(
                now, "owner.approval_granted", agent, ctx, "pilot_order_not_accepted_yet", tier=decision.tier,
                allowed=True, reason=f"Will retry: {exc}", pid=pid, product_id=product.id,
            )
            return False
        self._remember(pid, "end_state", "pilot_ordered", agent.id, now)
        self._send(
            key=f"pilot-confirm:{order_id}", action_type="send_reply", agent=agent, pid=pid,
            person_id=apr["person_id"], product=product, subject=f"Pilot Order Submitted ({order_id})",
            body=(
                f"Your pilot order {order_id} for {product.name} has been submitted (current state: {res.state}).\n"
                f"\u2014 {self.bundle.owner.tone.sign_off}"
            ),
            now=now,
        )
        checkpoint("pilot_submitted", None, res.model_dump())
        self._trace(
            now, "owner.approval_granted", agent, ctx, "submit_pilot_order", tier=decision.tier, allowed=True,
            reason=decision.reason, pid=pid, product_id=product.id,
        )
        return True

    def poll_pilots_and_notify(self, virtual_now: str) -> int:
        if self.store.is_kill_switch_engaged()[0]:
            return 0
        agent = self.bundle.agents["pilot-delivery-agent"]
        updates = 0
        for order in self.store.list_pilot_orders():
            if order["state"] == "live":
                continue
            pid, order_id = order["prospect_id"], order["order_id"]
            product = self.bundle.products[order["product_id"]]
            try:
                status = self.delivery.poll_order_status(
                    order_id=order_id, advance_if_local=True, now=virtual_now, product=product
                )
            except DeliveryUnavailable:
                continue  # asked again on the next heartbeat
            if status.state == "live":
                sent, _ = self._send(
                    key=f"pilot-live:{order_id}", action_type="send_reply", agent=agent, pid=pid,
                    person_id=order["person_id"], product=product, subject=f"Pilot Live ({order_id})",
                    body=(
                        f"Good news \u2014 your pilot {order_id} is now live (release {status.release}) "
                        f"and ready for verification traffic.\n\u2014 {self.bundle.owner.tone.sign_off}"
                    ),
                    now=virtual_now,
                )
                if sent.deferred:
                    self.store.update_pilot_order(
                        order_id, state="deploying", stage=status.stage, release=status.release,
                        customer_notified_stage=order["customer_notified_stage"], now=virtual_now,
                    )
                    continue
                self.store.update_pilot_order(
                    order_id, state="live", stage=status.stage, release=status.release,
                    customer_notified_stage="live" if sent.allowed_now else order["customer_notified_stage"],
                    now=virtual_now,
                )
                self._remember(pid, "end_state", "pilot_live", agent.id, virtual_now)
                ctx = self.assembler.assemble(
                    agent=agent, virtual_now=virtual_now, prospect_id=pid, product_id=product.id
                )
                self._trace(
                    virtual_now, "delivery.status_poll", agent, ctx, "notify_pilot_live", tier="act_and_tell_owner",
                    allowed=True, reason=f"Pilot {order_id} is live.", pid=pid, product_id=product.id,
                    customer_told=sent.allowed_now,
                )
            updates += 1
        return updates

    # --- Crash Recovery & Heartbeat ---
    def take_over_after_restart(self) -> None:
        """Call once at startup. Only one process may use a data directory, so every old claim is dead.

        The next heartbeat finishes the work, because only it knows the simulated time.
        """
        self.store.expire_all_leases()

    def recover_in_flight(self, virtual_now: str) -> dict[str, int]:
        """Finish work a crash interrupted, under the same policy checks as new work."""
        counts = {"recovered_mails": 0, "recovered_pilots": 0}
        if self.store.is_kill_switch_engaged()[0]:
            return counts  # checkpoints stay as they are until the owner resumes
        for cp in self.store.list_in_flight_checkpoints():
            state = cp["state"]
            if cp["agent_id"] == "outreach-agent":
                decision, _ = self._finish_outreach(state, virtual_now)
                agent = self.bundle.agents["outreach-agent"]
                ctx = self.assembler.assemble(
                    agent=agent, virtual_now=virtual_now, prospect_id=state["prospect_id"], product_id=state["product_id"]
                )
                self._trace(
                    virtual_now, "system.restart_recovery", agent, ctx,
                    "recover_in_flight_mail" if decision.allowed_now else "recovered_mail_not_sent",
                    tier=decision.tier, allowed=decision.allowed_now, pid=state["prospect_id"],
                    product_id=state["product_id"], reason=f"Resumed {cp['thread_id']}: {decision.reason}",
                )
                counts["recovered_mails"] += decision.allowed_now
            elif cp["agent_id"] == "pilot-delivery-agent":
                counts["recovered_pilots"] += self._submit_pilot(state["approval"], virtual_now)
        self.store.requeue_abandoned_jobs(virtual_now)
        return counts

    def run_heartbeat(self, virtual_now: str) -> dict[str, Any]:
        """Heartbeat wakes, checks pipeline, and acts ONLY if work is needed."""
        engaged, reason = self.store.is_kill_switch_engaged()
        if engaged:
            return {"status": "halted", "reason": reason, "acted": False}
        recovered = self.recover_in_flight(virtual_now)
        work = {
            "contact_decisions": self.apply_contact_decisions(virtual_now),
            # Replies first: one of them may be an opt-out.
            "replies_retried": self.retry_kept_replies(virtual_now),
            "researched": self.run_research_step(virtual_now),
            "outreach_sent": self.run_outreach_step(virtual_now),
            "pilots_submitted": self.process_approved_pilots(virtual_now),
            "pilots_polled": self.poll_pilots_and_notify(virtual_now),
        }
        trimmed = self.store.cleanup_done_jobs_only("outreach_queue")
        return {
            "status": "ok",
            "acted": any(recovered.values()) or any(work.values()),
            "recovered": recovered,
            **work,
            "done_jobs_trimmed": trimmed,
        }
