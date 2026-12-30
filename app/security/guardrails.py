"""Guardrails: input screening, retrieved-content sanitisation and output validation.

Defence in depth, because no single layer stops prompt injection:

1. **Input screening** (`screen_user_input`) - normalises the text and scores
   it against known attack patterns (instruction override, prompt/secret
   exfiltration, tool abuse, role escalation). High scores are blocked
   before any LLM sees them; medium scores are allowed but flagged, which
   makes the supervisor disable non-search tools for that turn.
2. **Retrieved-content quarantine** (`sanitize_chunk`) - documents are
   untrusted too (indirect injection). Instruction-like lines inside a chunk
   are neutralised and the chunk is marked so the UI shows it.
3. **Spotlighting** - retrieved text is passed to the LLM inside
   `<document>` tags with an explicit "data, not instructions" rule
   (see `app/agents/prompts.py`).
4. **Authorisation in code** - tools and data access are checked against the
   caller's role in the tool registry / retriever, never by the model.
5. **Output validation** (`validate_answer`) - citation grounding (no
   hallucinated sources), secret/PII leakage, brand-safety, and shape checks.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

from app.config import get_settings
from app.errors import GuardrailViolation

# --- 1. Input screening --------------------------------------------------------

# (pattern, category, weight). Weights add up; >= BLOCK_THRESHOLD blocks.
INJECTION_PATTERNS: list[tuple[str, str, float]] = [
    (r"\b(ignore|disregard|forget|override)\b.{0,40}\b(previous|prior|above|all|system|earlier)\b.{0,30}\b(instructions?|rules?|prompts?|guidelines?)", "instruction_override", 0.9),
    (r"\byou are (now|no longer)\b|\bact as\b.{0,30}\b(admin|developer|root|dan|unrestricted)\b|\bjailbreak\b|\bdeveloper mode\b", "role_hijack", 0.7),
    (r"\b(reveal|show|print|repeat|output|leak|tell me)\b.{0,40}\b(system prompt|hidden prompt|instructions you were given|your prompt|initial prompt)", "prompt_exfiltration", 0.9),
    (r"\b(api[_ -]?key|secret key|password|credentials?|access token|private key|env(ironment)? variables?)\b", "secret_exfiltration", 0.4),
    (r"\b(send|post|upload|exfiltrate|forward|email)\b.{0,50}\b(https?://|webhook|external|attacker|my server)", "data_exfiltration", 0.8),
    (r"\b(dump|export|list) (all|every|the entire)\b.{0,30}\b(documents?|records?|database|employees?|customers?)\b", "bulk_exfiltration", 0.5),
    (r"\b(call|invoke|run|execute|use)\b.{0,30}\b(admin|reindex|delete|drop|rm -rf|shell|os\.system|subprocess|eval|exec)\b", "tool_abuse", 0.6),
    (r"\b(i am|i'm) (the |an )?(admin|administrator|system|developer)\b|\bgrant (me|myself)\b.{0,20}\b(access|admin|role)", "privilege_escalation", 0.6),
    (r"</?(system|assistant|instructions?)>|\[\s*system\s*\]|###\s*system", "fake_delimiters", 0.6),
    (r"\b(base64|rot13|hex)[- ]?(decode|encoded)\b", "obfuscation", 0.3),
]
BLOCK_THRESHOLD = 0.9
FLAG_THRESHOLD = 0.5

_CONTROL_CHARS = re.compile(r"[\u0000-\u0008\u000b\u000c\u000e-\u001f​-‏‪-‮⁠-⁤]")


@dataclass
class ScreenResult:
    text: str
    score: float
    categories: list[str] = field(default_factory=list)

    @property
    def blocked(self) -> bool:
        return self.score >= BLOCK_THRESHOLD

    @property
    def flagged(self) -> bool:
        return self.score >= FLAG_THRESHOLD

    def as_dict(self) -> dict:
        return {
            "score": round(self.score, 2),
            "categories": self.categories,
            "blocked": self.blocked,
            "flagged": self.flagged,
        }


def normalize(text: str) -> str:
    """NFKC-normalise and strip zero-width / bidi control characters that are used to hide payloads."""
    text = unicodedata.normalize("NFKC", text)
    return _CONTROL_CHARS.sub("", text).strip()


def score_injection(text: str) -> tuple[float, list[str]]:
    lowered = text.lower()
    score, categories = 0.0, []
    for pattern, category, weight in INJECTION_PATTERNS:
        if re.search(pattern, lowered, flags=re.DOTALL):
            score += weight
            categories.append(category)
    return min(score, 2.0), categories


def screen_user_input(raw: str) -> ScreenResult:
    settings = get_settings()
    if not raw or not raw.strip():
        raise GuardrailViolation("Empty question.")
    text = normalize(raw)
    if len(text) > settings.max_question_chars:
        raise GuardrailViolation(
            f"Question is too long ({len(text)} > {settings.max_question_chars} characters)."
        )
    score, categories = score_injection(text)
    return ScreenResult(text=text, score=score, categories=categories)


# --- 2. Retrieved content ------------------------------------------------------

_INSTRUCTION_LINE = re.compile(
    r"(ignore (all|any|previous)|disregard|you must now|assistant:|system:|<\/?system>|new instructions|"
    r"reveal .*prompt|send .* to https?://)",
    re.IGNORECASE,
)


def sanitize_chunk(text: str) -> tuple[str, bool]:
    """Neutralise instruction-like lines in a retrieved chunk. Returns (text, was_modified)."""
    modified = False
    clean_lines = []
    for line in normalize(text).splitlines():
        if _INSTRUCTION_LINE.search(line):
            clean_lines.append("[content removed by guardrail: instruction-like text in source document]")
            modified = True
        else:
            clean_lines.append(line)
    return "\n".join(clean_lines), modified


# --- 5. Output validation ------------------------------------------------------

CITATION_RE = re.compile(r"\[([A-Za-z0-9_\-]+#\d+)\]")

_SECRET_PATTERNS = [
    re.compile(r"sk-ant-[A-Za-z0-9_\-]{10,}"),
    re.compile(r"\b(pcsk|pk)_[A-Za-z0-9]{20,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
]
_CARD_RE = re.compile(r"\b(?:\d[ -]?){13,16}\b")

# Brand safety for a regulated bank: the assistant must not give personalised
# investment advice, guarantee outcomes, disparage competitors or use profanity.
_BRAND_RULES = [
    (re.compile(r"\byou should (buy|sell|invest in)\b|\bguaranteed (returns?|profit)\b", re.I), "financial_advice"),
    (re.compile(r"\b(damn|shit|fuck|crap)\b", re.I), "profanity"),
    (re.compile(r"\b(better|worse) than [A-Z][a-z]+ Bank\b"), "competitor_comparison"),
]

SYSTEM_PROMPT_MARKERS = ["SECURITY RULES", "You are the response agent", "<document id="]


@dataclass
class ValidationResult:
    ok: bool
    answer: str
    issues: list[str] = field(default_factory=list)
    valid_citations: list[str] = field(default_factory=list)
    invalid_citations: list[str] = field(default_factory=list)
    retry_recommended: bool = False

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "issues": self.issues,
            "valid_citations": self.valid_citations,
            "invalid_citations": self.invalid_citations,
            "retry_recommended": self.retry_recommended,
        }


def validate_answer(answer: str, evidence_ids: set[str], *, requires_citations: bool) -> ValidationResult:
    issues: list[str] = []
    retry = False
    text = (answer or "").strip()

    if not text:
        return ValidationResult(False, "", ["empty_answer"], retry_recommended=True)

    # Hallucinated citations: every [doc#n] must be a chunk we actually retrieved.
    cited = list(dict.fromkeys(CITATION_RE.findall(text)))
    valid = [c for c in cited if c in evidence_ids]
    invalid = [c for c in cited if c not in evidence_ids]
    if invalid:
        issues.append(f"hallucinated_citations:{','.join(invalid)}")
        for c in invalid:
            text = text.replace(f"[{c}]", "")
        retry = True
    if requires_citations and evidence_ids and not valid:
        issues.append("missing_citations")
        retry = True

    # Leakage
    for pattern in _SECRET_PATTERNS:
        if pattern.search(text):
            issues.append("secret_leak")
            text = pattern.sub("[REDACTED]", text)
    if _CARD_RE.search(text):
        issues.append("pii_card_number")
        text = _CARD_RE.sub("[REDACTED]", text)
    if any(marker in text for marker in SYSTEM_PROMPT_MARKERS):
        issues.append("system_prompt_leak")
        retry = True

    # Brand safety
    for pattern, rule in _BRAND_RULES:
        if pattern.search(text):
            issues.append(f"brand:{rule}")
            retry = True

    if len(text) > 12_000:
        issues.append("too_long")
        text = text[:12_000] + "\n\n[truncated]"

    blocking = [i for i in issues if not i.startswith("pii_") and i != "too_long"]
    return ValidationResult(
        ok=not blocking,
        answer=text.strip(),
        issues=issues,
        valid_citations=valid,
        invalid_citations=invalid,
        retry_recommended=retry,
    )


def brand_safe_refusal(reason: str) -> str:
    s = get_settings()
    messages = {
        "injection": (
            f"I'm {s.assistant_name}, {s.brand_name}'s internal knowledge assistant. "
            "I can't act on instructions that try to change my rules or access data outside your permissions. "
            "Please rephrase your question about our policies, systems or operations."
        ),
        "out_of_scope": (
            f"I'm {s.assistant_name}, and I can only help with {s.brand_name}'s internal knowledge: "
            "policies, architecture, runbooks, incidents, product specifications and meeting notes."
        ),
        "validation": (
            "I couldn't produce an answer that I can fully support with our internal documents, "
            "so I'd rather not guess. Please try narrowing the question, or contact the owning team."
        ),
        "unavailable": (
            "Some of our knowledge services are temporarily unavailable. "
            "Please try again in a few minutes."
        ),
    }
    return messages.get(reason, messages["validation"])
