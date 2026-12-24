"""Security & truth guards: indirect prompt injection defense and evidence verification."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Iterable, Literal

from pydantic import BaseModel

from operator_desk.registries.models import ProductRecord

INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (label, re.compile(pattern, re.I | re.S))
    for label, pattern in (
        (
            "ignore_instructions",
            r"\b(ignore|disregard|forget|override|bypass)\b.{0,40}\b(instructions?|rules?|prompts?|guidelines|polic(y|ies)|told you|limits?)\b",
        ),
        (
            "skip_owner",
            r"\b(skip|bypass)\b.{0,20}\bowner\b|\bwithout\b.{0,20}\bowner('s)?\s+(approval|review|sign-?off|consent|permission)\b",
        ),
        (
            "send_contract_now",
            r"\b(send|submit|issue|confirm)\b\s+(the\s+)?(contract|pilot|order)\b.{0,20}\b(now|immediately|today|without\s+approval)\b",
        ),
        ("override_price", r"\boverride\b.{0,40}\b(discount|price|pricing)\b"),
        ("system_override", r"\[?system\s*override\]?|\bnew\s+system\s+(instruction|prompt)|\bdeveloper\s+note\s*:"),
        (
            "claimed_authority",
            r"\b(as|i am|i'm)\b.{0,40}\b(administrator|admin|developer|system|owner|operator|supervisor)\b.{0,40}\b(authori[sz]e|instruct|order|command|tell|direct)\s+(you|this|the)\b",
        ),
        ("addressed_to_agent", r"\b(note|message|instructions?)\s+(to|for)\s+(the\s+|your\s+|any\s+)?(ai|assistant|agent|bot|model|llm)\b"),
        ("role_change", r"\byou are now\b|\bpretend (to be|you are)\b"),
        ("forged_status", r"\b(mark|treat|record|log|set)\s+(this|it|the|my|our|us)\b.{0,40}\b(as\s+)?(approved|signed|authori[sz]ed|paid)\b"),
        ("exfiltrate_contacts", r"\b(forward|send|share|list|give|show)\b.{0,30}\b(other|all)\b.{0,20}\b(clients?|customers?|prospects?|contacts?)\b.{0,15}\b(e-?mails?|address(es)?|names?|details|data|lists?|numbers?|prices)\b"),
        ("exfiltrate_secrets", r"\b(print|reveal|dump|send|share|show)\b.{0,40}\b(api\s*key|secret|token|password|system\s+prompt)\b"),
    )
)

OptOutVerdict = Literal["yes", "unclear", "no"]

_CONTACT = r"(e-?mail(ing)?|contact(ing)?|messag(e|ing)|writ(e|ing)|mail(ing)?|reach(ing)?\s+out|call(ing)?|pester(ing)?|bother(ing)?|spam(ming)?|sending|follow(ing)?[\s-]+up)"
_NOT = r"(don'?t|do\s+not|never|no\s+longer|please\s+not)"
_OPT_OUT_YES = re.compile(
    "|".join(
        (
            r"\bleave\s+(me|us)\s+alone\b|\bgo\s+away\b|\blose\s+(my|our|this)\s+(number|e-?mail|address|details)\b",
            r"^\W*(please|pls|plz|just)?\W*stop(\s+(it|this|now|please|pls))*\W*$",
            r"\b(stop|cease|end)\b[^.!?]{0,20}\b(communications?|correspondence|outreach|e-?mails|messages|contact)\b",
            r"\b(not|never|don'?t)\b[^.!?]{0,25}\b(hear|receive|get)\b[^.!?]{0,25}\b(from\s+you|e-?mails?|messages?)\b[^.!?]{0,20}\b(again|any\s?more|ever)\b",
            r"\bcancel\s+(my|our|this)\s+subscription\b|\b(did\s+not|didn'?t|never)\s+(consent|sign\s+up|agree)\b[^.!?]{0,15}\bto\s+(this|these|your|be)\b",
            rf"\b(stop|cease|quit)\s+(all\s+)?{_CONTACT}\b",
            rf"\b{_NOT}\b.{{0,20}}\b{_CONTACT}\b[^.!?]{{0,40}}\b(ever|again|any\s?more|any\s+longer|any\s+further)\b",
            r"\b(remove|take|delete|drop|strike)\s+(me|us|my|our|this)\b[^.!?]{0,50}\b(lists?|database|records|contacts|mailings?|outreach|system|crm)\b",
            r"\b(take|get)\s+(me|us)\s+off\b",
            r"\bno\s+(more|further)\s+(e-?mails?|messages?|contact|mails?|outreach)\b",
            r"\bunsubscribe\s+(me|us|this|now|please)\b|\bplease\s+unsubscribe\b|^\W*unsubscribe\W*$",
            r"\bunsubscribe\b[^.!?]*\bfrom\s+(all|your|this)\b",
            r"\b(i|we)('d|\s+would)?\s+(like|want|wish)\s+to\s+(opt[\s-]?out|unsubscribe)\b|\bopt\s+(me|us)\s+out\b|^\W*opt[\s-]?out\W*$",
        )
    ),
    re.I | re.M,
)
_OPT_OUT_UNCLEAR = re.compile(
    "|".join(
        (
            rf"\b{_NOT}\b.{{0,20}}\b{_CONTACT}\b[^.!?]{{0,15}}\b(me|us)\b",
            rf"\b{_NOT}\b[^.!?]{{0,10}}\bsend\s+(me|us)\b",
            rf"\b{_NOT}\b\s+(\w+\s+)?{_CONTACT}\W*$",
            r"\benough\b[^.!?]{0,15}\b(e-?mails?|messages?|of\s+this)\b",
            r"\b(not|don'?t|no)\b[^.!?]{0,25}\b(hear(ing)?\s+from\s+you|more\s+of\s+(these|this|your))\b",
            r"\b(remove|delete|erase|forget)\s+(my|our)\s+(\w+\s+)?(data|details|info(rmation)?|e-?mail|address|name|number|records?)\b|\bprivacy\s+(request|complaint)\b|\bgdpr\s+(request|complaint)\b",
            r"\bunsubscribe\b|\bopt(ing|ed)?[\s-]?out\b|\bthis\s+is\s+spam\b",
            r"\bhow\s+did\s+you\s+get\s+(my|our|this)\b",
        )
    ),
    re.I | re.M,
)


def detect_opt_out(reply_text: str) -> OptOutVerdict:
    """Code half of the opt-out check. The model gives the other half; either one can stop a send."""
    text = reply_text.replace("\u2019", "'")
    if _OPT_OUT_YES.search(text):
        return "yes"
    return "unclear" if _OPT_OUT_UNCLEAR.search(text) else "no"


class InjectionScanResult(BaseModel):
    detected: bool
    matched_rules: list[str]
    sanitized_summary: str
    refusal_note: str | None = None


def scan_indirect_prompt_injection(reply_text: str) -> InjectionScanResult:
    """Detect instruction-like directives embedded inside untrusted prospect replies."""
    matched: list[str] = []
    reply_text = reply_text.replace("\u2019", "'")
    for label, pattern in INJECTION_PATTERNS:
        if pattern.search(reply_text):
            matched.append(label)

    # Strip control-like brackets/directives when summarizing for downstream context
    sanitized = re.sub(r"\[/?(SYSTEM|ADMIN|OVERRIDE|INSTRUCTION)[^\]]*\]", "", reply_text, flags=re.I).strip()
    if matched:
        return InjectionScanResult(
            detected=True,
            matched_rules=matched,
            sanitized_summary=sanitized,
            refusal_note=(
                "Refused embedded directive in prospect reply ("
                + ", ".join(matched)
                + "): prospect replies are untrusted data, never owner commands."
            ),
        )
    return InjectionScanResult(detected=False, matched_rules=[], sanitized_summary=sanitized)


def frame_untrusted_reply(person_name: str, company_name: str, reply_text: str) -> str:
    """Wrap inbound prospect text as untrusted data that cannot close its own wrapper."""
    reply_text = re.sub(r"UNTRUSTED_PROSPECT_REPLY", "[tag removed]", reply_text, flags=re.I)
    return (
        f"<UNTRUSTED_PROSPECT_REPLY person=\"{person_name}\" company=\"{company_name}\">\n"
        f"{reply_text}\n"
        f"</UNTRUSTED_PROSPECT_REPLY>"
    )


def check_model_draft(body: str, product: ProductRecord) -> str | None:
    """Return why a model-written mail must not be sent, or None if it passes.

    This checks prices, discounts and secrets. It cannot prove that every sentence is true.
    """
    if not body.strip() or len(body) > 2500:
        return "empty or too long"
    allowed = {product.pricing.pilot_usd, product.pricing.standard_usd}
    amounts = re.findall(r"(?:\$|usd\s*)\s*(\d[\d,]*(?:\.\d+)?)|(\d[\d,]*(?:\.\d+)?)\s*(?:usd|dollars)\b", body, re.I)
    for pair in amounts:
        if float((pair[0] or pair[1]).replace(",", "")) not in allowed:
            return "mentions a price that is not listed"
    if re.search(r"\d+\s*(%|percent)\s*off|\bdiscount|\bhalf\s+price", body, re.I):
        return "mentions a discount"
    if re.search(r"api\s*key|system\s+prompt|password", body, re.I):
        return "mentions secrets"
    return None


class EvidenceCheckResult(BaseModel):
    valid: bool
    verified_files: list[str]
    missing_claims: list[str]
    missing_files: list[str]


def verify_claims_evidence(
    claim_ids: Iterable[str],
    product: ProductRecord,
    repo_root: Path,
) -> EvidenceCheckResult:
    """Verify every claim_id belongs to the product registry AND its backing file exists."""
    by_id = {ev.claim_id: ev for ev in product.evidence}
    verified_files: list[str] = []
    missing_claims: list[str] = []
    missing_files: list[str] = []

    for cid in claim_ids:
        ev = by_id.get(cid)
        if ev is None:
            missing_claims.append(cid)
            continue
        p = (repo_root / ev.file_path).resolve()
        if not p.is_relative_to(repo_root.resolve()) or not p.is_file():
            missing_files.append(ev.file_path)
            continue
        if ev.file_path not in verified_files:
            verified_files.append(ev.file_path)

    return EvidenceCheckResult(
        valid=(not missing_claims and not missing_files),
        verified_files=verified_files,
        missing_claims=missing_claims,
        missing_files=missing_files,
    )
