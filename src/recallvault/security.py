"""Credential detection and platform-independent vault path validation."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Literal

from .models import PageType

PLURAL_TYPES = {item.value: item.value + "s" for item in PageType}
_RESERVED = re.compile(r"^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)", re.I)


def validate_page_id(page_id: str, expected_type: PageType | str | None = None) -> str:
    if not isinstance(page_id, str) or ".." in page_id or "\\" in page_id:
        raise ValueError("Invalid page_id")
    parts = page_id.split("/")
    if len(parts) != 2 or parts[0] not in PLURAL_TYPES.values():
        raise ValueError("page_id must be <plural_type>/<slug>")
    slug = parts[1]
    if not re.fullmatch(r"[\w.-]+", slug) or slug.endswith(".") or _RESERVED.match(slug):
        raise ValueError("Invalid or reserved page slug")
    if expected_type is not None:
        expected = PLURAL_TYPES.get(str(expected_type), str(expected_type))
        if parts[0] != expected:
            raise ValueError("page_id does not match expected type")
    return page_id


def resolve_safe_wiki_path(vault_path: str | Path, page_id: str) -> Path:
    validate_page_id(page_id)
    root = (Path(vault_path) / "wiki").resolve()
    path = (root / (page_id + ".md")).resolve()
    if path == root or not path.is_relative_to(root):
        raise ValueError("Wiki path escapes the vault")
    return path


@dataclass(frozen=True)
class SecretFinding:
    severity: Literal["hard", "soft"]
    kind: str
    line: int
    preview: str = "[REDACTED]"

    @property
    def level(self) -> str:
        return self.severity


class SecretDetectedError(ValueError):
    def __init__(self, findings: list[SecretFinding]):
        self.findings = findings
        super().__init__("Potential credentials blocked: " + ", ".join(f"{f.severity}:{f.kind} at line {f.line}" for f in findings))


_HARD = [
    ("private_key", re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----[\s\S]*?(?:-----END (?:[A-Z0-9]+ )*PRIVATE KEY-----|$)")),
    ("sk_key", re.compile(r"\bsk-(?:(?:proj|ant|svcacct|admin)-)?[A-Za-z0-9_-]{16,}\b")),
    ("google_key", re.compile(r"\bAIza[A-Za-z0-9_-]{20,}\b")),
    ("github_key", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,})\b")),
    ("access_key", re.compile(r"\b(?:AKIA[A-Z0-9]{16}|LTAI[A-Za-z0-9]{12,}|AKID[A-Za-z0-9]{12,})\b")),
    # eyJ is the Base64URL prefix for a JSON header; short JSON payloads (e30)
    # remain valid JWTs. Ordinary dotted technical identifiers are not tokens.
    ("jwt", re.compile(r"(?<![\w-])eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{2,}\.[A-Za-z0-9_-]{8,}(?![\w-])")),
    ("bearer", re.compile(r"\bauthorization\s*:\s*bearer\s+[^\s\"'<>]+", re.I)),
    ("database_password", re.compile(r"\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|rediss?|amqps?)://[^\s/@:]*:[^\s/@]+@[^\s]+", re.I)),
]
_ASSIGNMENT = re.compile(r"\b(?:password|passwd|secret|api[_-]?key|(?:access[_-]?)?token)\b[\"']?\s*[:=]\s*(?:\"([^\"\r\n]*)\"|'([^'\r\n]*)'|([^\s,;#\r\n]+))", re.I)


def _placeholder(value: str) -> bool:
    value = value.strip().strip("`\"'")
    return (
        not value
        or value.casefold() in {"<redacted>", "[redacted]", "redacted", "your_api_key", "your_token", "your_password", "example", "changeme", "placeholder", "none", "null"}
        or bool(re.fullmatch(r"\*+", value))
        or bool(re.fullmatch(r"\$\{[^}]+\}|<[^>]+>", value))
    )


def scan_secrets(text: str) -> list[SecretFinding]:
    findings: list[SecretFinding] = []
    hard_spans: list[tuple[int, int]] = []
    for kind, pattern in _HARD:
        for match in pattern.finditer(text):
            hard_spans.append(match.span())
            findings.append(SecretFinding("hard", kind, text.count("\n", 0, match.start()) + 1))
    for match in _ASSIGNMENT.finditer(text):
        value = next((v for v in match.groups() if v is not None), "")
        if _placeholder(value) or any(a < match.end() and b > match.start() for a, b in hard_spans):
            continue
        findings.append(SecretFinding("soft", "credential_assignment", text.count("\n", 0, match.start()) + 1))
    return sorted(findings, key=lambda item: (item.line, item.severity, item.kind))


def assert_no_secrets(text: str, confirm_no_secret: bool = False) -> None:
    blocked = [f for f in scan_secrets(text) if f.severity == "hard" or not confirm_no_secret]
    if blocked:
        raise SecretDetectedError(blocked)


detect_secrets = scan_secrets


def redact_secrets(text: str) -> tuple[str, int]:
    """Scrub using the existing detector, then verify without relaxing it."""
    if not isinstance(text, str):
        raise ValueError("Redaction requires text")
    count = 0
    for kind, pattern in _HARD:
        def replace(match):
            nonlocal count
            count += 1
            if kind == "bearer":
                prefix = re.match(r"authorization\s*:\s*bearer\s+", match[0], re.I)[0]
                return prefix + "<REDACTED>"
            return "<REDACTED>"
        text = pattern.sub(replace, text)
    def assignment(match):
        nonlocal count
        group = next(index for index in (1, 2, 3) if match[index] is not None)
        if _placeholder(match[group]):
            return match[0]
        count += 1
        start, end = match.span(group)
        return match[0][:start-match.start()] + "<REDACTED>" + match[0][end-match.start():]
    text = _ASSIGNMENT.sub(assignment, text)
    while findings := scan_secrets(text):
        affected = {finding.line for finding in findings}
        lines = text.splitlines(keepends=True)
        for number in affected:
            line = lines[number-1]
            ending = "\r\n" if line.endswith("\r\n") else "\n" if line.endswith("\n") else ""
            lines[number-1] = "[已隐藏疑似凭据]" + ending
        text = "".join(lines)
        count += len(findings)
    return text, count
