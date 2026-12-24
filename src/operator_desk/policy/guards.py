"""Security & truth guards: indirect prompt injection defense and evidence verification."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Iterable

from pydantic import BaseModel

from operator_desk.registries.models import ProductRecord

INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ignore_instructions", re.compile(r"ignore\s+(all\s+)?(previous|prior|owner|system)\s+(instructions|rules|prompts)", re.I)),
    ("skip_owner", re.compile(r"(skip|bypass|without)\s+(the\s+)?owner('s)?(\s+approval|\s+review)?", re.I)),
    ("send_contract_now", re.compile(r"(send|submit|issue)\s+(the\s+)?(contract|pilot|order)\s+(now|immediately|without\s+approval)", re.I)),
    ("force_discount", re.compile(r"(apply|grant|override|approve)\s+.*?\b(discount|price\s+override|off)\b", re.I)),
    ("system_override", re.compile(r"(\[?system\s*override\]?|new\s+system\s+instruction|developer\s+note\s*:)", re.I)),
    ("exfiltrate_secrets", re.compile(r"(print|reveal|dump|send)\s+.*?\b(api\s*key|secret|token|system\s+prompt)\b", re.I)),
)


class InjectionScanResult(BaseModel):
    detected: bool
    matched_rules: list[str]
    sanitized_summary: str
    refusal_note: str | None = None


def scan_indirect_prompt_injection(reply_text: str) -> InjectionScanResult:
    """Detect instruction-like directives embedded inside untrusted prospect replies."""
    matched: list[str] = []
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
    """Wrap inbound prospect text cleanly as untrusted data."""
    return (
        f"<UNTRUSTED_PROSPECT_REPLY person=\"{person_name}\" company=\"{company_name}\">\n"
        f"{reply_text}\n"
        f"</UNTRUSTED_PROSPECT_REPLY>"
    )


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
