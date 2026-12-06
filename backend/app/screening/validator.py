"""Deterministic certificate validation. The LLM only proposes quotes; every status here is decided by Python.

Precedence for one candidate certificate: identity doubt (holder / evidence source) -> NEEDS_HUMAN_REVIEW,
then MISMATCH (wrong standard version), EXPIRED, insufficient remaining validity (MISMATCH), other doubt -> review.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date

from app.agents.tender_extractor import normalize
from app.schemas.enums import DocumentClass, ValidationStatus
from app.screening.dates import add_months, find_dates, range_end

CERT_CLASSES = {
    DocumentClass.X_CERTIFICATION.value, DocumentClass.Y_CERTIFICATION.value,
    DocumentClass.Z_CERTIFICATION.value, DocumentClass.OTHER_CERTIFICATION.value,
}
_LEGAL = {"ltd", "limited", "inc", "incorporated", "llc", "gmbh", "pvt", "private", "corp", "corporation", "co",
          "plc", "sa", "ag", "bv", "llp", "company", "the"}
_NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
                 "ten": 10, "eleven": 11, "twelve": 12, "eighteen": 18, "twenty four": 24, "twenty-four": 24}
_PERIOD = re.compile(r"\b(\d+|" + "|".join(_NUMBER_WORDS) + r")[\s-]*(?:\(\s*\w+\s*\)[\s-]*)?(month|year)s?\b", re.I)
_ABOUT_VALIDITY = re.compile(r"valid|remain|expir", re.I)
_REMAINING = re.compile(r"\b(?:remain\w*|left|beyond|after|from the|at least|minimum)\b", re.I)
_OTHER_PERIOD = re.compile(r"\b(?:issue|issuance|issued\s+(?!by\b)\w+|obtain\w*|award\w*|ago|since|last|past|previous|preceding|experience|total|period of)\b", re.I)
# words a validity rule can consist of; any other word means the sentence also asks for something else
_RULE_WORDS = set("a all an any are as at be bid bids before beyond certificate certificates certification certifications "
                  "closing current currently date delivery due each every for from future has have in is left minimum least must of "
                  "on opening period remain remaining remains shall should submission tender the their there time to validity "
                  "valid with after".split())
_NOT_IN_FORCE = re.compile(
    r"\b(?:suspended|suspension|withdrawn|revoked|cancell?ed|not\s+(?:(?:yet|currently|been)\s+)*certified|"
    r"no\s+longer\s+(?:certified|valid)|applied\s+for|under\s+process|certification\s+(?:is\s+)?(?:pending|in\s+progress))\b", re.I)
_CONDITIONAL_BEFORE = re.compile(r"\b(?:may|might|can|could|shall|will|would|to)\s+(?:(?:also|then)\s+)?be\b|"
                                 r"\b(?:if|unless|in case|in the event|liable to|subject to|right to)\b", re.I)
_CONDITIONAL_AFTER = re.compile(r"\b(?:if|in case|in the event)\b", re.I)
_PLAIN_VALID = re.compile(r"^\s*(must be |shall be |to be )?(currently |presently )?valid( and (current|unexpired|in force))?"
                          r"( (on|at|as of|on or before) (the )?(bid|tender|submission)( due| closing)? date)?\s*\.?\s*$", re.I)


@dataclass
class RequirementSpec:
    code: str
    mandatory: bool
    standard: str | None
    version: str | None
    certificate_name: str | None
    conditions: list[str] = field(default_factory=list)


@dataclass
class Candidate:
    document_id: str
    document_name: str
    document_category: str
    page_number: int
    supporting_text: str
    expiry_text: str | None
    holder_name: str | None
    certificate_number: str | None
    issuer: str | None
    grounded: bool  # supporting_text found verbatim in retrieved text
    document_text: str = ""  # whole document the quote came from, checked for "suspended", "withdrawn" etc.


@dataclass
class Verdict:
    status: ValidationStatus
    reasons: list[str]
    evidence: dict | None = None


def squash(s: str) -> str:
    return re.sub(r"[\s:\-_/.]", "", s.lower())


def token_in(token: str, text: str) -> bool:
    return bool(token) and squash(token) in squash(text)


def required_token(spec: RequirementSpec) -> str | None:
    return spec.standard or spec.certificate_name


def cert_version(standard: str, quote: str) -> str | None:
    """Revision/year written right after the standard identifier in the quote, if any."""
    pat = r"\s*".join(re.escape(part) for part in re.findall(r"[A-Za-z]+|\d+", standard))
    m = re.search(pat, quote, re.I)
    if not m:
        return None
    tail = quote[m.end(): m.end() + 24]
    for rx in (r"^:\s*(\d{4})\b", r"^\s*[:\-]\s*(\d{4})\b", r"^([A-Z])\b", r"^\s*,?\s*Rev(?:ision)?\.?\s*([A-Z])\b",
               r"^\s*\(?(?:edition|ed\.?|version|v)?\s*(\d{4})\)?"):
        t = re.match(rx, tail, re.I if "Rev" in rx or "edition" in rx else 0)
        if t:
            return t.group(1)
    return None


def _name_key(name: str) -> str:
    name = re.sub(r"^\s*m\s*/\s*s\b\.?|\(\s*p\s*\)", " ", name, flags=re.I).replace("&", " and ")
    words = [w for w in re.findall(r"[a-z0-9]+", name.lower()) if w not in _LEGAL]
    return " ".join(words)


def holder_matches(holder: str, vendor_name: str) -> bool:
    """Same name once legal-form words are ignored. A merely similar name ("Star" / "Starlight", or an extra word such
    as "Components") may be a different company, so it is left to a human."""
    h, v = _name_key(holder), _name_key(vendor_name)
    return bool(h and v and h == v)


def status_concerns(text: str, about: str | None = None) -> list[str]:
    """Words saying a certificate is not in force. Conditional boilerplate ("may be withdrawn if ...") is ignored.
    With `about`, only sentences that also name that standard or certificate count."""
    found: list[str] = []
    for sentence in (re.split(r"(?<=[.!?])\s+|\n\s*\n", text) if about else [text]):
        if about and not token_in(about, sentence):
            continue
        for m in _NOT_IN_FORCE.finditer(sentence):
            before = " ".join(re.split(r"[.!?;:]", sentence[:m.start()])[-1].split())[-80:]
            after = re.split(r"[.!?;\n]", sentence[m.end():])[0][:60]
            if _CONDITIONAL_BEFORE.search(before) or _CONDITIONAL_AFTER.search(after):
                continue
            word = " ".join(m.group(0).lower().split())
            if word not in found:
                found.append(word)
    return found


def _remaining_months(condition: str) -> int | None:
    """Months of validity a condition says must remain, or None if it does not clearly say that. Certificate age,
    total validity period and the like are not remaining validity."""
    periods = _PERIOD.findall(condition)
    if len(periods) != 1 or _OTHER_PERIOD.search(condition):
        return None
    if not (_ABOUT_VALIDITY.search(condition) and _REMAINING.search(condition)):
        return None
    count, unit = periods[0]
    n = _NUMBER_WORDS.get(count.lower()) or int(count)
    return n * 12 if unit.lower() == "year" else n


def min_remaining_months(conditions: list[str]) -> tuple[int | None, list[str]]:
    """(months required, conditions we could not interpret). Plain 'must be valid' is covered by the expiry check."""
    months: int | None = None
    unknown: list[str] = []
    for c in conditions:
        n = _remaining_months(c)
        if n:
            months = max(months or 0, n)
            if set(re.findall(r"[a-z]+", _PERIOD.sub(" ", c).lower())) - _RULE_WORDS:
                unknown.append(c)  # the months are applied, and a person checks the rest
        elif not _PLAIN_VALID.match(c):
            unknown.append(c)
    return months, unknown


def validate_candidate(spec: RequirementSpec, cand: Candidate, *, vendor_name: str, as_of: date,
                       global_conditions: list[str], vendor_texts: Sequence[str] = ()) -> Verdict:
    ev = {
        "document_id": cand.document_id, "document_name": cand.document_name, "page_number": cand.page_number,
        "supporting_text": cand.supporting_text, "expiry_text": cand.expiry_text, "holder_name": cand.holder_name,
        "certificate_number": cand.certificate_number, "issuer": cand.issuer, "expiry_date": None, "version_found": None,
    }
    doubt: list[str] = []
    identity: list[str] = []
    token = required_token(spec)

    if not cand.grounded:
        return Verdict(ValidationStatus.NEEDS_HUMAN_REVIEW, ["Quoted certificate text not found verbatim in vendor documents"], ev)
    if cand.document_category not in CERT_CLASSES:
        identity.append(f"Evidence comes from a non-certificate document ({cand.document_category})")
    if token and not token_in(token, cand.supporting_text):
        identity.append(f"Quoted text does not name the required standard/certificate '{token}'")
    if not cand.holder_name:
        identity.append("Certificate holder not identified")
    elif not holder_matches(cand.holder_name, vendor_name):
        identity.append(f"Certificate holder '{cand.holder_name}' does not match vendor '{vendor_name}'")
    if identity:
        return Verdict(ValidationStatus.NEEDS_HUMAN_REVIEW, identity, ev)

    concerns = status_concerns(f"{cand.supporting_text}\n\n{cand.document_text}")
    for text in vendor_texts:  # a notice elsewhere in the submission that names this certificate
        concerns += [w for w in status_concerns(text, about=token) if token and w not in concerns]
    if concerns:
        doubt.append(f"The submitted text says '{', '.join(concerns)}'; confirm the certificate is in force")

    # version
    if spec.standard and spec.version:
        found = cert_version(spec.standard, cand.supporting_text)
        ev["version_found"] = found
        if found is None:
            doubt.append(f"Could not read the version of {spec.standard} from the certificate (required {spec.version})")
        elif found.lower() != spec.version.lower():
            return Verdict(ValidationStatus.MISMATCH,
                           [f"Certificate is {spec.standard} {found}; tender requires {spec.version}"], ev)

    # expiry
    expiry: date | None = None
    if cand.expiry_text:
        dates, bad = find_dates(range_end(cand.expiry_text) or cand.expiry_text)
        if len(dates) == 1 and not bad:
            expiry = dates[0]
        else:
            doubt.append("Expiry date ambiguous or not parseable from the quoted text")
    else:
        doubt.append("No expiry date found on the certificate")
    if expiry:
        ev["expiry_date"] = expiry.isoformat()
        if expiry < as_of:
            return Verdict(ValidationStatus.EXPIRED, [f"Certificate expired on {expiry.isoformat()} (reference {as_of.isoformat()})"], ev)
        months, unknown = min_remaining_months(spec.conditions + global_conditions)
        if months and expiry < add_months(as_of, months):
            return Verdict(ValidationStatus.MISMATCH,
                           [f"Certificate expires {expiry.isoformat()}, less than the required {months} months after {as_of.isoformat()}"], ev)
        doubt.extend(f"Condition cannot be checked automatically: {u}" for u in unknown)
    if doubt:
        return Verdict(ValidationStatus.NEEDS_HUMAN_REVIEW, doubt, ev)
    return Verdict(ValidationStatus.COMPLIANT, ["All deterministic checks passed"], ev)


_RANK = {ValidationStatus.COMPLIANT: 0, ValidationStatus.NEEDS_HUMAN_REVIEW: 1, ValidationStatus.EXPIRED: 2,
         ValidationStatus.MISMATCH: 3, ValidationStatus.MISSING: 4}


def best_verdict(verdicts: list[Verdict]) -> Verdict:
    """If a vendor shows several certificates, the best one counts (e.g. renewed cert beats an old expired one)."""
    return min(verdicts, key=lambda v: _RANK[v.status])
