#!/usr/bin/env python3
"""
quality_checks.py — Pure, deterministic QA and contract validation helpers for d-transcreate.

Python 3.8+ standard library only. All public entrypoints are pure (no file writes,
no network access; `check_manifest` performs read-only path containment/existence
and optional hash verification only when `workspace` is provided).

Frozen Public Interfaces (Card B):
  - check_fidelity(source, target, *, locale='', policy=None) -> List[Dict[str, Any]]
  - check_manifest(rows, scan_meta, *, workspace=None) -> List[Dict[str, Any]]
  - validate_ledger(records, *, schema_version='3.11') -> List[Dict[str, Any]]

Helium Caller Examples:
  findings = check_manifest(manifest_rows, scan_meta, workspace=workspace)
  findings = check_fidelity(
      source_text,
      target_text,
      locale=target_locale,
      policy={
          "chunk_id": cid,
          "source_locale": src_lang,
          "protected_names": ["Kaelen", "OpenAPI"],
      },
  )
  ledger_findings = validate_ledger(ledger_rows, schema_version="3.11")
"""

from collections import Counter
import csv
from datetime import datetime, timedelta, timezone
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple, Union
import unicodedata


# ---------------------------------------------------------------------------
# Public Constants & Schemas
# ---------------------------------------------------------------------------

FINDING_KEYS = (
    "code",
    "severity",
    "chunk_id",
    "location",
    "expected",
    "actual",
    "message",
)

# Severity semantics:
#   - "error"   : blocking (fails verify/merge gate)
#   - "review"  : reviewer-required (prevents auto-approval; requires explicit valid sign-off)
#   - "warning" : non-blocking advisory
VALID_SEVERITIES = ("error", "review", "warning")

MANIFEST_HEADER = (
    "chunk_id",
    "source_location",
    "word_or_page_range",
    "semantic_unit",
    "dependencies",
    "assigned_to",
    "status",
    "output_path",
    "qa_status",
    "notes",
)

# Exact canonical 37-column D Research v3.11.0 (v3.3 schema) header,
# matching scripts/book_ops.py:52-90 and d-research-skill v3.11.0 FIELDS_V3_3.
D_RESEARCH_LEDGER_37_HEADER = (
    "claim_id",
    "claim",
    "sub_question",
    "source_title",
    "source_url",
    "source_type",
    "date_published",
    "date_accessed",
    "access_method",
    "evidence",
    "quote_or_anchor",
    "contradiction",
    "confidence",
    "notes",
    "archive_url",
    "content_hash",
    "snapshot_status",
    "verifiability",
    "verifiability_note",
    "license_spdx",
    "robots_status",
    "prov_activity_id",
    "record_type",
    "source_access_class",
    "subject_class",
    "purpose_category",
    "policy_tier",
    "speaker_identity",
    "speaker_relationship",
    "content_origin",
    "lineage_id",
    "data_sensitivity",
    "discovery_disposition",
    "reporting_disposition",
    "redaction_class",
    "retention_until",
    "authorization_scope_hash",
)

D_RESEARCH_LEGACY_PREFIX_LENGTHS = (14, 19, 22, 23)
D_RESEARCH_ACCEPTED_HEADERS = tuple(
    D_RESEARCH_LEDGER_37_HEADER[:n] for n in (37, 23, 22, 19, 14)
)
D_RESEARCH_HEADER_SET = frozenset(D_RESEARCH_LEDGER_37_HEADER)

# Exact pinned upstream provenance for d-research-skill v3.11.0
D_RESEARCH_UPSTREAM_REF = "d-init-d/d-research-skill@47265c19e8d62040ec6b3f63337eca6cda8fd888"
D_RESEARCH_UPSTREAM_VALIDATOR_RELPATH = "scripts/evidence_ledger.py"
D_RESEARCH_UPSTREAM_VALIDATOR_SHA256 = (
    "3384abc3c6696832bb169acf7c2a710a325983242ecf8c6cc912b1c2becfef6e"
)

# Exact validation vocabulary from d-research-skill v3.11.0
# (commit 47265c19e8d62040ec6b3f63337eca6cda8fd888, scripts/evidence_ledger.py:120-305).
VALID_LEDGER_RECORD_TYPES = frozenset({"claim", "lead", "process", "blocker", ""})
VALID_SOURCE_TYPES = frozenset({
    "primary", "official", "dataset", "code", "pdf",
    "paper", "filing", "secondary", "community", "unknown",
})
VALID_CONFIDENCE = frozenset({"high", "medium", "low"})
VALID_CONTRADICTION = frozenset({"none", "possible", "direct", "unresolved", ""})
VALID_VERIFIABILITY = frozenset({
    "direct_api", "direct_api_deleted", "archive_snapshot",
    "screenshot_only", "unverified", "",
})
VALID_SNAPSHOT_STATUS = frozenset({
    "intact", "live_intact", "edited", "deleted", "access_denied",
    "rate_limited", "unavailable", "malformed", "unknown", "",
})
VALID_ROBOTS_STATUS = frozenset({
    "allowed", "disallowed", "unknown", "not_checked", "not_applicable", "",
})
VALID_SOURCE_ACCESS_CLASSES = frozenset({
    "standard_public", "public_reporting", "authorized_provider",
    "user_provided_private", "raw_leak_lead_only", "prohibited_secret", "",
})
VALID_SUBJECT_CLASSES = frozenset({
    "organization", "public_role_person", "private_person", "self",
    "minor", "infrastructure", "event", "unknown", "",
})
VALID_PURPOSE_CATEGORIES = frozenset({
    "general_research", "academic", "journalism", "public_interest",
    "due_diligence", "fraud_prevention", "low_risk_factual",
    "self_research", "self_audit", "defensive_security",
    "threat_intel", "incident_response", "authorized_pentest", "",
})
VALID_POLICY_TIERS = frozenset({"R0", "R1", "R2", "R3", "R4", "RX", ""})
VALID_SPEAKER_IDENTITIES = frozenset({
    "official", "verified_public_role", "claimed_identity",
    "pseudonymous", "anonymous", "unknown", "",
})
VALID_SPEAKER_RELATIONSHIPS = frozenset({
    "subject", "authorized_representative", "firsthand", "journalist",
    "secondhand", "commentary", "repost", "unknown", "",
})
VALID_CONTENT_ORIGINS = frozenset({
    "original", "firsthand", "quote", "repost", "screenshot", "unknown", "",
})
VALID_DATA_SENSITIVITY = frozenset({
    "public", "professional", "personal", "sensitive", "secret", "minor", "",
})
VALID_DISCOVERY_DISPOSITIONS = frozenset({
    "permitted", "evidence", "lead_only", "context_only",
    "contradiction", "discarded", "blocked", "prohibited", "",
})
VALID_REPORTING_DISPOSITIONS = frozenset({
    "main_findings", "non_official_unverified_leads", "context_only",
    "blocked_prohibited_sources", "redacted", "excluded", "prohibited", "",
})
VALID_REDACTION_CLASSES = frozenset({
    "none", "personal_contact", "residential", "government_id",
    "financial", "medical", "family_minor", "whereabouts",
    "secret", "other_pii", "",
})
REQUIRED_CANONICAL_POLICY_FIELDS = (
    "source_access_class",
    "subject_class",
    "purpose_category",
    "policy_tier",
    "data_sensitivity",
    "discovery_disposition",
    "reporting_disposition",
    "redaction_class",
)

# Regexes
_BLOCK_ANCHOR_RE = re.compile(r"^\s*<!--\s*@b(\d+)\s*-->\s*$", re.MULTILINE)
_FENCED_CODE_RE = re.compile(r"(?s)(?:```|~~~).*?(?:```|~~~)")
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_URL_RE = re.compile(r"https?://[^\s)>\]\"'`]+")
_MD_LINK_TARGET_RE = re.compile(r"\]\(([^)\s]+)\)")
_MD_FOOTNOTE_REF_RE = re.compile(r"\[\^([^\s\]]+)\](?!:)")
_EPUB_FRAG_REF_RE = re.compile(r"\]\(([^)\s]+#[A-Za-z0-9_.-]+)\)")
_SUP_FOOTNOTE_RE = re.compile(r"\^\{(\d+)\}")
_HEX64_RE = re.compile(r"^(?:sha256:)?[0-9a-fA-F]{64}$")
_SCOPE_HASH_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_LINEAGE_ID_RE = re.compile(r"^\S{1,128}$")
_RFC3339_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}"
    r"(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})$"
)
_LICENSE_SPDX_RE = re.compile(r"^[A-Za-z0-9.\-+]{1,64}$")
_PROV_ID_RE = re.compile(r"^\S{1,128}$")
_STRUCTURED_PROCESS_STATUS_RE = re.compile(
    r"\b(?:status|result|reason|fallback_result)\s*=\s*\S+",
    flags=re.IGNORECASE,
)

# Script leakage ranges for non-CJK targets
_NON_CJK_TARGETS = frozenset({"vi", "en", "fr", "de", "es", "pt", "it", "nl", "pl", "tr", "id"})
_LEAK_SCRIPT_PATTERNS = (
    ("CJK", re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff]{2,}")),
    ("Hangul", re.compile(r"[\uac00-\ud7af]{2,}")),
    ("Cyrillic", re.compile(r"[\u0400-\u04ff]{3,}")),
    ("Arabic", re.compile(r"[\u0600-\u06ff]{3,}")),
    ("Thai", re.compile(r"[\u0e00-\u0e7f]{3,}")),
)

# Comma-decimal locales (e.g., 1.234,56 or 12,5%)
_COMMA_DECIMAL_LOCALES = frozenset({"vi", "de", "fr", "es", "it", "pt", "nl", "pl", "ru", "tr", "id"})

# Structured numeric token regex: optional currency/sign prefix, digits with separators, optional % or unit
_CURRENCY_PREFIXES = r"(?:\$|€|£|¥|₫|USD|EUR|GBP|VND|JPY|CNY)"
_UNIT_SUFFIXES = (
    r"(?:%|‰|°[CF]?|km/h|m/s|km|cm|mm|mg|kg|ml|ms|ns|μs|us|"
    r"GB|MB|KB|TB|GiB|MiB|KiB|GHz|MHz|kHz|Hz|kW|MW|mA|kV|W|A|V|g|s|m|L|l|"
    r"USD|EUR|GBP|VND|JPY|CNY|bps|Mbps|Gbps)"
)
_NUMBER_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_])"
    r"(?P<sign>[+\-\u2212])?"
    r"(?P<curr>" + _CURRENCY_PREFIXES + r"\s?)?"
    r"(?P<num>\d+(?:[.,\u00a0 ]\d{3})*(?:[.,]\d+)?|\d+(?:[.,]\d+)?)"
    r"(?:\s?(?P<unit>" + _UNIT_SUFFIXES + r"))?"
    r"(?![A-Za-z0-9_])"
)


# ---------------------------------------------------------------------------
# Shared Helpers
# ---------------------------------------------------------------------------

def make_finding(
    code: str,
    severity: str,
    message: str,
    *,
    chunk_id: str = "",
    location: str = "",
    expected: Any = "",
    actual: Any = "",
) -> Dict[str, Any]:
    """Construct a JSON-serializable finding dict with the exact frozen 7-key schema."""
    if severity not in VALID_SEVERITIES:
        raise ValueError(f"Invalid severity '{severity}'; expected one of {VALID_SEVERITIES}")
    return {
        "code": str(code),
        "severity": str(severity),
        "chunk_id": "" if chunk_id is None else str(chunk_id),
        "location": "" if location is None else str(location),
        "expected": "" if expected is None else str(expected),
        "actual": "" if actual is None else str(actual),
        "message": str(message),
    }


def _strip_block_anchors(text: str) -> str:
    cleaned = _BLOCK_ANCHOR_RE.sub("", text)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _strip_code_and_anchors(text: str) -> str:
    s = _strip_block_anchors(text)
    s = _FENCED_CODE_RE.sub(" ", s)
    return s


def _strip_non_prose_for_numbers(text: str) -> str:
    s = _strip_code_and_anchors(text)
    s = _INLINE_CODE_RE.sub(" ", s)
    s = _MD_LINK_TARGET_RE.sub("]", s)
    s = _URL_RE.sub(" ", s)
    s = _MD_FOOTNOTE_REF_RE.sub(" ", s)
    s = _SUP_FOOTNOTE_RE.sub(" ", s)
    # Normalize simple Chinese/Japanese chapter ordinals only at line starts.
    # Do not discard chapter values or alter numeric statements within prose.
    digits = {c: i for i, c in enumerate("零一二三四五六七八九")}
    def chapter_ordinal(match):
        raw = match.group(2)
        if raw == "十":
            number = 10
        elif "十" in raw:
            left, right = raw.split("十", 1)
            number = (digits.get(left, 1) if left else 1) * 10 + (digits.get(right, 0) if right else 0)
        else:
            number = digits.get(raw)
        return match.group(1) + str(number) + match.group(3) if number is not None else match.group(0)
    s = re.sub(r"(?m)^(\s*(?:#{1,6}\s*)?第)([零一二三四五六七八九]|[一二三四五六七八九]?十[一二三四五六七八九]?)([章节節話回])", chapter_ordinal, s)
    return s


def _count_tables(text: str) -> int:
    tables = 0
    in_fence = False
    block_lines: List[str] = []

    def _flush(lines: List[str]) -> int:
        if len(lines) >= 2 and any(re.match(r"^\s*\|[\s:-]+\|", ln) for ln in lines):
            return 1
        return 0

    for line in _strip_block_anchors(text).splitlines():
        s = line.strip()
        if s.startswith("```") or s.startswith("~~~"):
            in_fence = not in_fence
            tables += _flush(block_lines)
            block_lines = []
            continue
        if not in_fence and s.startswith("|"):
            block_lines.append(s)
        else:
            tables += _flush(block_lines)
            block_lines = []
    tables += _flush(block_lines)
    return tables


def _locale_prefix(locale: str) -> str:
    if not locale:
        return ""
    return locale.strip().lower().replace("_", "-").split("-")[0]


def _normalize_sign(sign: str) -> str:
    if not sign:
        return ""
    if sign in ("-", "\u2212"):
        return "-"
    return "+"


def _parse_numeric_value(raw_num: str, locale_pref: str) -> Tuple[str, bool]:
    """
    Parse a raw numeric string into a canonical decimal string and an ambiguity flag.

    Returns (canonical_value, is_ambiguous).
    Ambiguity occurs on patterns like `1.234` or `1,234` (single separator followed by
    exactly 3 digits) when locale conventions could read it as either thousands or decimal.
    """
    s = raw_num.replace("\u00a0", "").replace(" ", "")
    has_dot = "." in s
    has_comma = "," in s

    if has_dot and has_comma:
        # Whichever appears last is the decimal separator.
        if s.rfind(",") > s.rfind("."):
            norm = s.replace(".", "").replace(",", ".")
        else:
            norm = s.replace(",", "")
        return _canonicalize_decimal_str(norm), False

    if has_comma and not has_dot:
        parts = s.split(",")
        if len(parts) > 2:
            # Multiple commas -> thousands separators (e.g. 1,234,567)
            return _canonicalize_decimal_str("".join(parts)), False
        # Single comma: if 3 trailing digits and leading != "0", ambiguous across locales
        if len(parts[1]) == 3 and parts[0] != "0":
            if locale_pref in _COMMA_DECIMAL_LOCALES:
                return _canonicalize_decimal_str(parts[0] + "." + parts[1]), True
            return _canonicalize_decimal_str(parts[0] + parts[1]), True
        # Otherwise decimal comma (e.g., 12,5 or 0,125)
        return _canonicalize_decimal_str(parts[0] + "." + parts[1]), False

    if has_dot and not has_comma:
        parts = s.split(".")
        if len(parts) > 2:
            # Multiple dots -> thousands separators (e.g. 1.234.567)
            return _canonicalize_decimal_str("".join(parts)), False
        if len(parts[1]) == 3 and parts[0] != "0":
            if locale_pref in _COMMA_DECIMAL_LOCALES:
                return _canonicalize_decimal_str(parts[0] + parts[1]), True
            return _canonicalize_decimal_str(parts[0] + "." + parts[1]), True
        return _canonicalize_decimal_str(s), False

    return _canonicalize_decimal_str(s), False


def _canonicalize_decimal_str(s: str) -> str:
    if "." in s:
        whole, frac = s.split(".", 1)
        whole = whole.lstrip("0") or "0"
        frac = frac.rstrip("0")
        return f"{whole}.{frac}" if frac else whole
    return s.lstrip("0") or "0"


def _extract_numeric_tokens(
    text: str, locale_pref: str
) -> Tuple[Counter, Dict[str, List[str]], Set[str]]:
    """
    Extract multiset of canonical numeric signatures `(sign, canonical_val, unit_or_curr)`.
    Also returns raw surface forms per signature and a set of digit-only ambiguous values.
    """
    cleaned = _strip_non_prose_for_numbers(text)
    counts: Counter = Counter()
    samples: Dict[str, List[str]] = {}
    ambiguous_sigs: Set[str] = set()

    for m in _NUMBER_TOKEN_RE.finditer(cleaned):
        sign = _normalize_sign(m.group("sign") or "")
        curr = (m.group("curr") or "").strip().upper()
        raw_num = m.group("num") or ""
        unit = (m.group("unit") or "").strip()

        # Skip bare single-digit list markers at start of line like "1. Item"
        start_pos = m.start()
        line_start = cleaned.rfind("\n", 0, start_pos) + 1
        prefix_on_line = cleaned[line_start:start_pos]
        if (
            not sign
            and not curr
            and not unit
            and raw_num.isdigit()
            and len(raw_num) <= 2
            and prefix_on_line.strip() == ""
            and m.end() < len(cleaned)
            and cleaned[m.end() : m.end() + 2] in (". ", ") ")
        ):
            continue

        val, is_amb = _parse_numeric_value(raw_num, locale_pref)
        unit_key = unit if unit else curr
        sig = f"{sign}{val}{unit_key}"
        counts[sig] += 1
        samples.setdefault(sig, []).append(m.group(0).strip())
        if is_amb:
            ambiguous_sigs.add(sig)

    return counts, samples, ambiguous_sigs


def _extract_prose_for_unchanged_check(text: str) -> str:
    s = _strip_code_and_anchors(text)
    s = _INLINE_CODE_RE.sub(" ", s)
    s = _URL_RE.sub(" ", s)
    s = _MD_LINK_TARGET_RE.sub("]", s)
    s = re.sub(r"[#*_>`~\[\](){}|]", " ", s)
    s = unicodedata.normalize("NFC", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _strip_heading_lines(text: str) -> str:
    """Remove Markdown ATX heading lines so translated headings cannot mask an unchanged body."""
    cleaned = _strip_code_and_anchors(text)
    kept = [
        ln for ln in cleaned.splitlines()
        if not re.match(r"^\s*#{1,6}\s+.*$", ln)
    ]
    return "\n".join(kept).strip()


def _split_body_paragraphs(text: str) -> List[str]:
    """Split non-code, non-heading, non-table body into substantive paragraphs."""
    body = _strip_heading_lines(text)
    if not body:
        return []
    raw_paras = re.split(r"\n\s*\n", body)
    paras: List[str] = []
    for raw in raw_paras:
        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
        if not lines:
            continue
        # Skip pure Markdown pipe tables or thematic breaks
        if all(ln.startswith("|") for ln in lines):
            continue
        if all(re.match(r"^[-*_]{3,}$", ln) for ln in lines):
            continue
        norm = _extract_prose_for_unchanged_check(raw)
        if norm:
            paras.append(norm)
    return paras


def _is_substantive_prose(
    prose: str,
    min_words: int,
    protected_names: Sequence[str] = (),
) -> bool:
    """Return True when `prose` is substantive natural-language prose rather than pure identifiers/names."""
    scan = prose
    for name in protected_names:
        n_str = unicodedata.normalize("NFC", str(name).strip())
        if n_str:
            scan = scan.replace(n_str, " ")
    words = [w for w in scan.split() if any(ch.isalpha() for ch in w)]
    if len(words) >= min_words and any(w[0].islower() for w in words):
        return True
    # Also detect non-Latin (e.g. CJK/Hangul/Cyrillic/Arabic/Thai) substantive paragraphs
    non_latin_chars = [
        ch for ch in scan
        if ch.isalpha() and ord(ch) >= 0x0400
    ]
    if len(non_latin_chars) >= max(min_words * 2, 10):
        return True
    return False


def _is_unicode_word_char(ch: str) -> bool:
    """Return True for Unicode letters, combining marks, numbers, or underscore."""
    if not ch:
        return False
    if ch == "_":
        return True
    cat = unicodedata.category(ch)
    return bool(cat) and cat[0] in ("L", "M", "N")


def _is_no_space_script_char(ch: str) -> bool:
    """Return True for scripts that commonly omit inter-word spaces (CJK, Kana, Thai, Lao, Khmer, Myanmar, Tibetan)."""
    if not ch:
        return False
    cp = ord(ch)
    return (
        0x3040 <= cp <= 0x30FF      # Hiragana / Katakana
        or 0x3400 <= cp <= 0x4DBF   # CJK Extension A
        or 0x4E00 <= cp <= 0x9FFF   # CJK Unified Ideographs
        or 0xF900 <= cp <= 0xFAFF   # CJK Compatibility Ideographs
        or 0x20000 <= cp <= 0x2FA1F # CJK Extensions B-F / Compat
        or 0x0E00 <= cp <= 0x0EFF   # Thai / Lao
        or 0x0F00 <= cp <= 0x0FFF   # Tibetan
        or 0x1000 <= cp <= 0x109F   # Myanmar
        or 0x1780 <= cp <= 0x17FF   # Khmer
    )


def _check_protected_name_presence(name: str, text: str) -> str:
    """
    NFC Unicode word-boundary presence check for declared protected names/identifiers.

    Returns:
      - "present"   : exact NFC match found with valid Unicode word boundaries.
      - "uncertain" : match found only embedded inside adjacent non-space-delimited
                      script characters (e.g., CJK/Thai) where word segmentation
                      cannot be proven offline; caller should route to explicit review.
      - "absent"    : no boundary-valid occurrence found.
    """
    n_nfc = unicodedata.normalize("NFC", name)
    t_nfc = unicodedata.normalize("NFC", text)
    if not n_nfc:
        return "absent"

    has_no_space_script = any(_is_no_space_script_char(ch) for ch in n_nfc)
    start_word = _is_unicode_word_char(n_nfc[0])
    end_word = _is_unicode_word_char(n_nfc[-1])

    saw_unbounded_no_space = False
    pos = 0
    while True:
        idx = t_nfc.find(n_nfc, pos)
        if idx == -1:
            break
        end_idx = idx + len(n_nfc)
        left_ch = t_nfc[idx - 1] if idx > 0 else ""
        right_ch = t_nfc[end_idx] if end_idx < len(t_nfc) else ""

        left_ok = (not start_word) or (not _is_unicode_word_char(left_ch))
        right_ok = (not end_word) or (not _is_unicode_word_char(right_ch))

        if left_ok and right_ok:
            return "present"

        if has_no_space_script:
            left_no_space_adj = (not left_ok) and _is_no_space_script_char(left_ch)
            right_no_space_adj = (not right_ok) and _is_no_space_script_char(right_ch)
            if (left_ok or left_no_space_adj) and (right_ok or right_no_space_adj):
                saw_unbounded_no_space = True

        pos = idx + 1

    if saw_unbounded_no_space:
        return "uncertain"
    return "absent"


def _name_present(name: str, text: str) -> bool:
    """Boundary-aware NFC presence check for declared protected names/identifiers."""
    return _check_protected_name_presence(name, text) == "present"


def _is_within_workspace(workspace: Path, candidate: Path) -> bool:
    """Python 3.8-compatible containment check using resolved paths."""
    try:
        ws_real = os.path.realpath(str(workspace))
        cand_real = os.path.realpath(str(candidate))
        return os.path.commonpath([ws_real, cand_real]) == ws_real
    except ValueError:
        # Different drives on Windows
        return False


def _sha256_file_readonly(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(65536), b""):
            h.update(block)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# 1. check_fidelity
# ---------------------------------------------------------------------------

def check_fidelity(
    source: str,
    target: str,
    *,
    locale: str = "",
    policy: Optional[Mapping[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """
    Pure deterministic fidelity and omission detector comparing `source` against `target`.

    Scope honesty: checks structural, anchor, numeric, URL, footnote, table,
    script-leakage, protected-name, and unchanged-body parity. Does NOT prove
    semantic translation equivalence; semantic uncertainty is explicitly routed
    to human/peer review (`severity="review"`).

    Supported `policy` keys (all optional):
      - chunk_id (str): Chunk identifier attached to findings. Default "".
      - source_locale (str): Source language/locale tag (e.g. "en", "zh"). Default "".
      - check_anchors (bool): Verify `<!-- @bN -->` block anchor parity. Default True.
      - check_numbers (bool): Verify signed/unit/%/repeated numeric parity. Default True.
      - check_urls (bool): Verify source URL preservation. Default True.
      - check_footnotes (bool): Verify Markdown/EPUB/superscript footnote refs. Default True.
      - check_tables (bool): Verify Markdown pipe-table count parity. Default True.
      - check_script_leakage (bool): Detect untranslated foreign scripts. Default True.
      - check_unchanged_target (bool): Route unchanged substantive prose to `review`. Default True.
      - unchanged_min_words (int): Minimum prose words to trigger unchanged check. Default 5.
      - protected_names (Sequence[str]): Proper names/identifiers to verify (missing -> `review`).
      - allow_extra_numbers (bool): If True, added numbers do not trigger `FID_NUM_MISMATCH`. Default False.
    """
    pol = dict(policy) if policy else {}
    chunk_id = str(pol.get("chunk_id", "") or "")
    tgt_pref = _locale_prefix(locale)
    src_pref = _locale_prefix(str(pol.get("source_locale", "") or ""))

    findings: List[Dict[str, Any]] = []

    # 1. Block-anchor parity (<!-- @bN -->)
    if pol.get("check_anchors", True):
        src_anchors = _BLOCK_ANCHOR_RE.findall(source)
        tgt_anchors = _BLOCK_ANCHOR_RE.findall(target)
        if src_anchors:
            src_set = set(src_anchors)
            tgt_counts = Counter(tgt_anchors)
            missing = [a for a in src_anchors if a not in tgt_counts]
            # Preserve first-seen order without duplicates
            seen_m: Set[str] = set()
            for a in missing:
                if a in seen_m:
                    continue
                seen_m.add(a)
                findings.append(
                    make_finding(
                        "FID_ANCHOR_MISSING",
                        "error",
                        f"Source block anchor <!-- @b{a} --> missing in target",
                        chunk_id=chunk_id,
                        location=f"@b{a}",
                        expected=f"<!-- @b{a} -->",
                        actual="",
                    )
                )
            for a, cnt in sorted(tgt_counts.items(), key=lambda kv: int(kv[0])):
                if cnt > 1 and a in src_set:
                    findings.append(
                        make_finding(
                            "FID_ANCHOR_DUP",
                            "error",
                            f"Duplicate block anchor <!-- @b{a} --> appears {cnt} times in target",
                            chunk_id=chunk_id,
                            location=f"@b{a}",
                            expected="1",
                            actual=str(cnt),
                        )
                    )

    # 2. Numeric parity (signs, units, %, repeated counts, locale separators)
    if pol.get("check_numbers", True):
        src_nums, src_samples, src_amb = _extract_numeric_tokens(source, src_pref or "en")
        tgt_nums, tgt_samples, tgt_amb = _extract_numeric_tokens(target, tgt_pref or "en")
        allow_extra = bool(pol.get("allow_extra_numbers", False))

        # Check ambiguous locale cross-match (e.g. EN "1,234" vs VI "1.234")
        all_sigs = sorted(set(src_nums.keys()) | set(tgt_nums.keys()))
        # Build alternate-digit-only map for ambiguous tokens
        def _digits_and_meta(sig: str) -> str:
            return sig.replace(".", "").replace(",", "")

        unresolved_missing: Dict[str, int] = {}
        unresolved_extra: Dict[str, int] = {}
        for sig in all_sigs:
            sc = src_nums.get(sig, 0)
            tc = tgt_nums.get(sig, 0)
            if sc > tc:
                unresolved_missing[sig] = sc - tc
            elif tc > sc:
                unresolved_extra[sig] = tc - sc

        # Pair ambiguous locale-separator differences (same sign/digits/unit, different dot/comma)
        matched_amb_missing: Set[str] = set()
        matched_amb_extra: Set[str] = set()
        for msig, mdiff in list(unresolved_missing.items()):
            for esig, ediff in list(unresolved_extra.items()):
                if esig in matched_amb_extra:
                    continue
                if (msig in src_amb or esig in tgt_amb) and _digits_and_meta(msig) == _digits_and_meta(esig):
                    findings.append(
                        make_finding(
                            "FID_SEMANTIC_UNCERTAIN",
                            "review",
                            f"Ambiguous locale numeric formatting between source '{src_samples.get(msig, [msig])[0]}' "
                            f"and target '{tgt_samples.get(esig, [esig])[0]}'; requires reviewer verification",
                            chunk_id=chunk_id,
                            location="numbers",
                            expected=src_samples.get(msig, [msig])[0],
                            actual=tgt_samples.get(esig, [esig])[0],
                        )
                    )
                    if mdiff == ediff:
                        matched_amb_missing.add(msig)
                        matched_amb_extra.add(esig)
                    break

        for sig in sorted(unresolved_missing):
            if sig in matched_amb_missing:
                continue
            sc = src_nums.get(sig, 0)
            tc = tgt_nums.get(sig, 0)
            findings.append(
                make_finding(
                    "FID_NUM_MISMATCH",
                    "error",
                    f"Numeric token '{sig}' count mismatch (expected {sc}, found {tc})",
                    chunk_id=chunk_id,
                    location="numbers",
                    expected=f"{sig} x{sc}",
                    actual=f"{sig} x{tc}",
                )
            )

        if not allow_extra:
            for sig in sorted(unresolved_extra):
                if sig in matched_amb_extra:
                    continue
                sc = src_nums.get(sig, 0)
                tc = tgt_nums.get(sig, 0)
                findings.append(
                    make_finding(
                        "FID_NUM_MISMATCH",
                        "error",
                        f"Added numeric token '{sig}' in target (expected {sc}, found {tc})",
                        chunk_id=chunk_id,
                        location="numbers",
                        expected=f"{sig} x{sc}",
                        actual=f"{sig} x{tc}",
                    )
                )

    # 3. URL fidelity
    if pol.get("check_urls", True):
        s_clean = _strip_code_and_anchors(source)
        t_clean = _strip_code_and_anchors(target)
        src_urls = sorted({u.rstrip(".,;:!?") for u in _URL_RE.findall(s_clean)})
        tgt_urls = {u.rstrip(".,;:!?") for u in _URL_RE.findall(t_clean)}
        for url in src_urls:
            if url not in tgt_urls:
                findings.append(
                    make_finding(
                        "FID_URL_MISSING",
                        "error",
                        f"Source URL missing in target: {url}",
                        chunk_id=chunk_id,
                        location="urls",
                        expected=url,
                        actual="",
                    )
                )
        extra_urls = sorted(tgt_urls - set(src_urls))
        for url in extra_urls:
            findings.append(
                make_finding(
                    "FID_SEMANTIC_UNCERTAIN",
                    "review",
                    f"Target contains URL not present in source: {url}",
                    chunk_id=chunk_id,
                    location="urls",
                    expected="",
                    actual=url,
                )
            )

    # 4. Footnote & inline fragment-anchor fidelity
    if pol.get("check_footnotes", True):
        s_clean = _strip_code_and_anchors(source)
        t_clean = _strip_code_and_anchors(target)
        src_md_fn = sorted(set(_MD_FOOTNOTE_REF_RE.findall(s_clean)))
        tgt_md_fn = set(_MD_FOOTNOTE_REF_RE.findall(t_clean))
        for fn_id in src_md_fn:
            if fn_id not in tgt_md_fn:
                findings.append(
                    make_finding(
                        "FID_FOOTNOTE_MISSING",
                        "error",
                        f"Markdown footnote reference '[^{fn_id}]' missing in target",
                        chunk_id=chunk_id,
                        location=f"[^{fn_id}]",
                        expected=f"[^{fn_id}]",
                        actual="",
                    )
                )

        src_epub_fn = sorted(set(_EPUB_FRAG_REF_RE.findall(s_clean)))
        tgt_epub_fn = set(_EPUB_FRAG_REF_RE.findall(t_clean))
        for ref in src_epub_fn:
            if ref not in tgt_epub_fn:
                findings.append(
                    make_finding(
                        "FID_FOOTNOTE_MISSING",
                        "error",
                        f"EPUB inline link/footnote target '{ref}' missing in target",
                        chunk_id=chunk_id,
                        location=ref,
                        expected=ref,
                        actual="",
                    )
                )

        src_sup_fn = sorted(set(_SUP_FOOTNOTE_RE.findall(s_clean)))
        tgt_sup_fn = set(_SUP_FOOTNOTE_RE.findall(t_clean))
        for sup_id in src_sup_fn:
            if sup_id not in tgt_sup_fn:
                findings.append(
                    make_finding(
                        "FID_FOOTNOTE_MISSING",
                        "error",
                        f"Superscript footnote marker '^{{{sup_id}}}' missing in target",
                        chunk_id=chunk_id,
                        location=f"^{{{sup_id}}}",
                        expected=f"^{{{sup_id}}}",
                        actual="",
                    )
                )

    # 5. Table parity
    if pol.get("check_tables", True):
        s_tables = _count_tables(source)
        t_tables = _count_tables(target)
        if s_tables > 0 and t_tables < s_tables:
            findings.append(
                make_finding(
                    "FID_TABLE_DROP",
                    "error",
                    f"Markdown table count dropped from {s_tables} to {t_tables}",
                    chunk_id=chunk_id,
                    location="tables",
                    expected=str(s_tables),
                    actual=str(t_tables),
                )
            )

    # 6. Script leakage (non-CJK targets)
    if pol.get("check_script_leakage", True) and tgt_pref in _NON_CJK_TARGETS:
        t_scan = _strip_code_and_anchors(target)
        t_scan = _INLINE_CODE_RE.sub(" ", t_scan)
        # Allow short parenthetical original-script glosses like (原文)
        t_scan = re.sub(r"\([^)\n]{1,45}\)", " ", t_scan)
        for script_name, pat in _LEAK_SCRIPT_PATTERNS:
            m = pat.search(t_scan)
            if m:
                findings.append(
                    make_finding(
                        "FID_SCRIPT_LEAK",
                        "error",
                        f"Untranslated {script_name} script detected in '{tgt_pref}' output: '{m.group(0)[:20]}'",
                        chunk_id=chunk_id,
                        location="script",
                        expected=tgt_pref,
                        actual=m.group(0)[:20],
                    )
                )
                break

    protected_names = tuple(pol.get("protected_names") or ())

    # 7. Unchanged target body/paragraph prose detection -> route to reviewer (`review`)
    if pol.get("check_unchanged_target", True) and (not src_pref or src_pref != tgt_pref):
        min_words = int(pol.get("unchanged_min_words", 5))
        s_prose = _extract_prose_for_unchanged_check(source)
        t_prose = _extract_prose_for_unchanged_check(target)
        s_body_prose = _extract_prose_for_unchanged_check(_strip_heading_lines(source))
        t_body_prose = _extract_prose_for_unchanged_check(_strip_heading_lines(target))

        whole_flagged = False
        if (
            s_prose
            and s_prose == t_prose
            and _is_substantive_prose(s_prose, min_words, protected_names)
        ):
            findings.append(
                make_finding(
                    "FID_UNCHANGED_TARGET",
                    "review",
                    "Target prose is identical to source prose; requires reviewer confirmation",
                    chunk_id=chunk_id,
                    location="body",
                    expected="translated prose",
                    actual=t_prose[:80],
                )
            )
            whole_flagged = True
        elif (
            s_body_prose
            and s_body_prose == t_body_prose
            and _is_substantive_prose(s_body_prose, min_words, protected_names)
        ):
            findings.append(
                make_finding(
                    "FID_UNCHANGED_TARGET",
                    "review",
                    "Target body prose is identical to source body despite heading changes; "
                    "requires reviewer confirmation",
                    chunk_id=chunk_id,
                    location="body",
                    expected="translated body prose",
                    actual=t_body_prose[:80],
                )
            )
            whole_flagged = True

        if not whole_flagged:
            src_paras = _split_body_paragraphs(source)
            tgt_paras = _split_body_paragraphs(target)
            tgt_para_set = set(tgt_paras)
            for p_idx, sp in enumerate(src_paras, 1):
                if not _is_substantive_prose(sp, min_words, protected_names):
                    continue
                if sp in tgt_para_set or (t_body_prose and sp in t_body_prose):
                    findings.append(
                        make_finding(
                            "FID_UNCHANGED_TARGET",
                            "review",
                            f"Body paragraph {p_idx} appears untranslated/unchanged from source; "
                            f"requires reviewer confirmation",
                            chunk_id=chunk_id,
                            location=f"paragraph:{p_idx}",
                            expected="translated paragraph",
                            actual=sp[:80],
                        )
                    )

    # 8. Protected proper names / identifiers -> route absence to reviewer (`review`)
    if protected_names:
        s_nfc = unicodedata.normalize("NFC", _strip_code_and_anchors(source))
        t_nfc = unicodedata.normalize("NFC", _strip_code_and_anchors(target))
        for name in protected_names:
            n_str = unicodedata.normalize("NFC", str(name).strip())
            if not n_str:
                continue
            src_status = _check_protected_name_presence(n_str, s_nfc)
            if src_status in ("present", "uncertain"):
                tgt_status = _check_protected_name_presence(n_str, t_nfc)
                if tgt_status == "absent":
                    findings.append(
                        make_finding(
                            "FID_SEMANTIC_UNCERTAIN",
                            "review",
                            f"Protected name/identifier '{n_str}' from source not preserved verbatim in target; "
                            f"requires reviewer verification",
                            chunk_id=chunk_id,
                            location="names",
                            expected=n_str,
                            actual="",
                        )
                    )
                elif tgt_status == "uncertain":
                    findings.append(
                        make_finding(
                            "FID_SEMANTIC_UNCERTAIN",
                            "review",
                            f"Protected name/identifier '{n_str}' appears only inside adjacent non-space-delimited "
                            f"script characters in target; boundary segmentation requires reviewer verification",
                            chunk_id=chunk_id,
                            location="names",
                            expected=n_str,
                            actual="uncertain-boundary",
                        )
                    )

    return findings


# ---------------------------------------------------------------------------
# 2. check_manifest
# ---------------------------------------------------------------------------

def check_manifest(
    rows: Sequence[Mapping[str, str]],
    scan_meta: Mapping[str, Any],
    *,
    workspace: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """
    Pure manifest & checkpoint integrity checker compatible with baseline
    `chunk-manifest.csv` (MANIFEST_HEADER) and `.book-scan-meta.json`.

    Read-only path containment, file existence, and optional digest verification
    run only when `workspace` is provided. Baseline manifests without hash fields
    remain fully valid; no hashes or approvals are invented.
    """
    findings: List[Dict[str, Any]] = []
    ws_path = Path(workspace).expanduser().resolve() if workspace is not None else None

    meta_chunks_raw = scan_meta.get("chunks", []) if isinstance(scan_meta, Mapping) else []
    meta_by_id: Dict[str, Mapping[str, Any]] = {}
    for c in meta_chunks_raw:
        if isinstance(c, Mapping) and str(c.get("chunk_id", "")).strip():
            meta_by_id[str(c["chunk_id"]).strip()] = c

    seen_ids: Set[str] = set()
    for idx, row in enumerate(rows, 1):
        cid = str(row.get("chunk_id", "")).strip()
        loc = f"row:{idx}"
        if cid:
            seen_ids.add(cid)

        status = str(row.get("status", "")).strip().lower()
        if status != "done":
            findings.append(
                make_finding(
                    "MAN_STATUS_NOT_DONE",
                    "error",
                    f"Chunk status is '{status}' (expected 'done')",
                    chunk_id=cid,
                    location=loc,
                    expected="done",
                    actual=status,
                )
            )

        out_rel = str(row.get("output_path", "")).strip()
        if not out_rel:
            findings.append(
                make_finding(
                    "MAN_OUTPUT_MISSING",
                    "error",
                    "Chunk has empty output_path",
                    chunk_id=cid,
                    location=loc,
                    expected="workspace-relative output file",
                    actual="",
                )
            )
            continue

        out_p = Path(out_rel)
        # Containment check even before workspace I/O for obvious parent traversal
        if ws_path is not None:
            resolved_out = out_p if out_p.is_absolute() else (ws_path / out_p)
            if not _is_within_workspace(ws_path, resolved_out):
                findings.append(
                    make_finding(
                        "MAN_PATH_ESCAPE",
                        "error",
                        f"output_path escapes workspace boundary: {out_rel}",
                        chunk_id=cid,
                        location=loc,
                        expected=f"path inside {ws_path}",
                        actual=out_rel,
                    )
                )
                continue

            if not resolved_out.is_file():
                findings.append(
                    make_finding(
                        "MAN_OUTPUT_MISSING",
                        "error",
                        f"Translated output file missing: {out_rel}",
                        chunk_id=cid,
                        location=loc,
                        expected=out_rel,
                        actual="missing",
                    )
                )
                continue

            # Optional output_sha256 check (only when caller/extension supplies it)
            exp_out_sha = str(row.get("output_sha256", "")).strip().lower()
            if exp_out_sha:
                actual_out_sha = _sha256_file_readonly(resolved_out).lower()
                if actual_out_sha != exp_out_sha:
                    findings.append(
                        make_finding(
                            "MAN_HASH_STALE",
                            "error",
                            f"Output file SHA-256 mismatch for {out_rel}",
                            chunk_id=cid,
                            location=loc,
                            expected=exp_out_sha,
                            actual=actual_out_sha,
                        )
                    )
        else:
            # Pure path-shape escape check when workspace is None
            norm_parts = Path(out_rel.replace("\\", "/")).parts
            if out_p.is_absolute() or ".." in norm_parts:
                findings.append(
                    make_finding(
                        "MAN_PATH_ESCAPE",
                        "error",
                        f"output_path must be workspace-relative without '..': {out_rel}",
                        chunk_id=cid,
                        location=loc,
                        expected="workspace-relative path",
                        actual=out_rel,
                    )
                )

        # Optional source_sha256 check from scan_meta (legacy-compatible)
        if ws_path is not None and cid in meta_by_id:
            cmeta = meta_by_id[cid]
            exp_src_sha = str(cmeta.get("source_sha256", "")).strip().lower()
            src_rel = str(cmeta.get("source_chunk_path", "")).strip()
            if exp_src_sha and src_rel:
                src_p = ws_path / src_rel
                if _is_within_workspace(ws_path, src_p) and src_p.is_file():
                    actual_src_sha = _sha256_file_readonly(src_p).lower()
                    if actual_src_sha != exp_src_sha:
                        findings.append(
                            make_finding(
                                "MAN_HASH_STALE",
                                "error",
                                f"Source chunk SHA-256 changed since scan for {src_rel}",
                                chunk_id=cid,
                                location=src_rel,
                                expected=exp_src_sha,
                                actual=actual_src_sha,
                            )
                        )

    # Ensure every scanned chunk exists in manifest
    for cid in sorted(meta_by_id):
        if cid not in seen_ids:
            findings.append(
                make_finding(
                    "MAN_MISSING_CHUNK",
                    "error",
                    f"Scanned chunk '{cid}' missing from chunk-manifest.csv",
                    chunk_id=cid,
                    location="chunk-manifest.csv",
                    expected=cid,
                    actual="missing",
                )
            )

    return findings


# ---------------------------------------------------------------------------
# 3. validate_ledger
# ---------------------------------------------------------------------------

def _is_valid_license_spdx(value: str) -> bool:
    if not value or value == "NOASSERTION":
        return True
    if value.startswith("LicenseRef-"):
        tail = value[len("LicenseRef-"):]
        return bool(tail and _LICENSE_SPDX_RE.match(tail))
    return bool(_LICENSE_SPDX_RE.match(value))


def _parse_rfc3339_datetime(value: str) -> Optional[datetime]:
    """
    Parse an RFC3339 timestamp with explicit timezone offset on Python 3.8+.
    Rejects impossible calendar dates (e.g. 2026-02-30), invalid times, and
    naive timestamps lacking a timezone designator.
    """
    if not value or not _RFC3339_RE.fullmatch(value):
        return None
    norm = value[:-1] + "+00:00" if value.endswith("Z") else value
    m = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})\.(\d{1,6})([+-]\d{2}:\d{2})$", norm)
    if m:
        norm = f"{m.group(1)}.{m.group(2).ljust(6, '0')}{m.group(3)}"
    try:
        parsed = datetime.fromisoformat(norm)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _parse_retention_anchor(value: str) -> Optional[datetime]:
    """Parse date_accessed (YYYY-MM-DD or RFC3339) into UTC datetime for R3 retention checks."""
    if not value:
        return None
    dt = _parse_rfc3339_datetime(value)
    if dt is not None:
        return dt
    norm = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(norm)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _delegate_upstream_canonical_validator(
    records: Sequence[Mapping[str, Any]],
    upstream_validator_path: Optional[Union[str, Path]],
) -> List[Dict[str, Any]]:
    """
    Delegate strict canonical v3.11.0 validation to a pinned offline copy of
    d-research-skill@47265c19e8d62040ec6b3f63337eca6cda8fd888 scripts/evidence_ledger.py.
    Fails closed (`LED_UPSTREAM_UNAVAILABLE`, error) if no pinned validator is
    provided, if SHA-256 provenance mismatches, or if the local runtime cannot
    execute the pinned upstream validator. Never performs network calls or
    mutates caller files/sidecars.
    """
    if upstream_validator_path is None:
        return [
            make_finding(
                "LED_UPSTREAM_UNAVAILABLE",
                "error",
                f"Canonical v3.11.0 validation requires a pinned offline upstream validator "
                f"({D_RESEARCH_UPSTREAM_REF} {D_RESEARCH_UPSTREAM_VALIDATOR_RELPATH}); "
                f"local offline diagnostics alone cannot certify upstream policy equivalence",
                location="ledger",
                expected=f"sha256:{D_RESEARCH_UPSTREAM_VALIDATOR_SHA256}",
                actual="not_provided",
            )
        ]

    vpath = Path(upstream_validator_path).expanduser().resolve()
    if not vpath.is_file():
        return [
            make_finding(
                "LED_UPSTREAM_UNAVAILABLE",
                "error",
                f"Pinned upstream validator file not found: {vpath}",
                location="ledger",
                expected=f"sha256:{D_RESEARCH_UPSTREAM_VALIDATOR_SHA256}",
                actual="missing_file",
            )
        ]

    actual_sha = _sha256_file_readonly(vpath)
    if actual_sha != D_RESEARCH_UPSTREAM_VALIDATOR_SHA256:
        return [
            make_finding(
                "LED_UPSTREAM_UNAVAILABLE",
                "error",
                f"Upstream validator SHA-256 mismatch; refusing unpinned validator "
                f"(expected {D_RESEARCH_UPSTREAM_REF})",
                location="ledger",
                expected=D_RESEARCH_UPSTREAM_VALIDATOR_SHA256,
                actual=actual_sha,
            )
        ]

    if sys.version_info < (3, 10):
        return [
            make_finding(
                "LED_UPSTREAM_UNAVAILABLE",
                "error",
                f"Pinned upstream v3.11.0 validator requires Python 3.10+ "
                f"(current runtime: {sys.version_info.major}.{sys.version_info.minor})",
                location="ledger",
                expected="Python >= 3.10",
                actual=f"{sys.version_info.major}.{sys.version_info.minor}",
            )
        ]

    with tempfile.TemporaryDirectory(prefix="dtc-upstream-ledger-") as tmp_dir:
        tmp_csv = Path(tmp_dir) / "evidence-ledger.csv"
        with tmp_csv.open("w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(D_RESEARCH_LEDGER_37_HEADER))
            writer.writeheader()
            for rec in records:
                writer.writerow({k: ("" if rec.get(k) is None else str(rec.get(k))) for k in D_RESEARCH_LEDGER_37_HEADER})
        res = subprocess.run(
            [sys.executable, str(vpath), "validate", "--file", str(tmp_csv)],
            capture_output=True,
            text=True,
        )

    if res.returncode == 0:
        return []

    raw_err = (res.stderr or res.stdout or "").strip()
    lines = [ln.strip() for ln in raw_err.splitlines() if ln.strip()]
    if not lines:
        return [
            make_finding(
                "LED_UPSTREAM_REJECTED",
                "error",
                f"Pinned upstream v3.11.0 validator failed with exit code {res.returncode}",
                location="ledger",
                expected="upstream exit 0",
                actual=f"exit {res.returncode}",
            )
        ]
    out: List[Dict[str, Any]] = []
    for ln in lines:
        m = re.match(r"^line\s+(\d+):\s*(.*)$", ln)
        loc = f"record:{int(m.group(1)) - 1}" if m else "ledger"
        msg = m.group(2) if m else ln
        out.append(
            make_finding(
                "LED_UPSTREAM_REJECTED",
                "error",
                f"Upstream v3.11.0 validator rejected record: {msg}",
                location=loc,
                expected="valid upstream v3.11.0 canonical ledger",
                actual=msg[:80],
            )
        )
    return out


def validate_ledger(
    records: Sequence[Mapping[str, Any]],
    *,
    schema_version: str = "3.11",
    record_format: Optional[str] = None,
    mode: str = "draft",
    upstream_validator_path: Optional[Union[str, Path]] = None,
) -> List[Dict[str, Any]]:
    """
    Pure validator for D Research v3.11.0 compatible evidence ledgers
    (reference: d-research-skill commit 47265c19e8d62040ec6b3f63337eca6cda8fd888).

    Modes:
      - `mode="draft"` (default): partial offline diagnostics only for draft sparse
        translation JSONL, legacy 14/19/22/23-column CSV, and draft 37-column CSV
        ledgers without manufacturing policy classifications. Explicitly NOT release
        or upstream D Research assurance. Invalid/contradictory populated fields emit
        `severity="error"` (blocking writes); incomplete 37-column policy fields emit
        `LED_POLICY_INCOMPLETE` (`severity="review"`).
      - `mode="canonical"`: strict upstream canonical 37-column CSV contract. Rejects
        draft sparse JSONL, legacy headers, and reordered/incomplete headers clearly
        (`LED_SCHEMA_INVALID`, `severity="error"`). Delegates true upstream policy
        certification offline to the pinned v3.11.0 upstream validator when
        `upstream_validator_path` is provided and its SHA-256 matches
        `D_RESEARCH_UPSTREAM_VALIDATOR_SHA256`; otherwise fails closed with
        `LED_UPSTREAM_UNAVAILABLE` (`severity="error"`) rather than claiming exact
        upstream policy equivalence.

    Helium caller note (`scripts/book_ops.py`):
      Existing callers invoking `validate_ledger(records, schema_version="3.11")` or
      `validate_ledger(records, record_format="jsonl")` continue to use `mode="draft"`
      with zero breaking signature changes. Callers requesting strict upstream
      canonical assurance should pass `mode="canonical"` and `upstream_validator_path`.

    Never manufactures hashes, HMACs, classifications, authorization, or assurance.
    """
    if mode not in ("draft", "canonical"):
        raise ValueError(f"Invalid validate_ledger mode '{mode}'; expected 'draft' or 'canonical'")

    findings: List[Dict[str, Any]] = []
    if not records:
        if mode == "canonical":
            findings.extend(_delegate_upstream_canonical_validator(records, upstream_validator_path))
        return findings

    # Classify schema shape across records: uniform CSV header vs. draft sparse JSONL
    key_tuples = [tuple(rec.keys()) for rec in records if isinstance(rec, Mapping)]
    uniform_keys = record_format != "jsonl" and len(set(key_tuples)) == 1 and len(key_tuples) == len(records)

    has_policy_cols = False
    is_legacy_header = False
    legacy_emitted = False
    canonical_shape_ok = False

    if mode == "canonical":
        if record_format == "jsonl":
            findings.append(
                make_finding(
                    "LED_SCHEMA_INVALID",
                    "error",
                    "Canonical mode rejects draft sparse JSONL; strict 37-column CSV records are required",
                    location="header",
                    expected="37-column CSV header",
                    actual="jsonl",
                )
            )
        elif not uniform_keys:
            findings.append(
                make_finding(
                    "LED_SCHEMA_INVALID",
                    "error",
                    "Canonical mode requires uniform 37-column records in exact v3.11.0 column order",
                    location="header",
                    expected="uniform 37-column v3.11.0 header",
                    actual="non-uniform/sparse records",
                )
            )
        else:
            hdr = key_tuples[0]
            if hdr == D_RESEARCH_LEDGER_37_HEADER:
                has_policy_cols = True
                canonical_shape_ok = True
            elif hdr in D_RESEARCH_ACCEPTED_HEADERS:
                is_legacy_header = True
                findings.append(
                    make_finding(
                        "LED_SCHEMA_INVALID",
                        "error",
                        f"Canonical mode rejects legacy {len(hdr)}-column header; "
                        f"use mode='draft' for legacy readability or provide exact 37-column v3.11.0 header",
                        location="header",
                        expected="37-column v3.11.0 header",
                        actual=f"legacy {len(hdr)} columns",
                    )
                )
            else:
                unknown = [str(k) for k in hdr if k not in D_RESEARCH_HEADER_SET]
                if unknown:
                    findings.append(
                        make_finding(
                            "LED_SCHEMA_INVALID",
                            "error",
                            f"Unknown ledger column(s): {', '.join(unknown[:5])}",
                            location="header",
                            expected="exact 37-column v3.11.0 header",
                            actual=", ".join(unknown[:5]),
                        )
                    )
                else:
                    findings.append(
                        make_finding(
                            "LED_SCHEMA_INVALID",
                            "error",
                            f"Canonical mode rejects sparse or reordered header ({len(hdr)} columns); "
                            f"exact 37-column v3.11.0 column order is required",
                            location="header",
                            expected="exact 37-column v3.11.0 header",
                            actual=f"{len(hdr)} columns (sparse/reordered)",
                        )
                    )
    elif uniform_keys:
        hdr = key_tuples[0]
        if hdr == D_RESEARCH_LEDGER_37_HEADER:
            has_policy_cols = True
        elif hdr in D_RESEARCH_ACCEPTED_HEADERS:
            is_legacy_header = True
            findings.append(
                make_finding(
                    "LED_SCHEMA_LEGACY",
                    "warning",
                    f"Legacy {len(hdr)}-column evidence ledger header detected "
                    f"(canonical D Research {schema_version} uses 37 columns; "
                    f"missing record_type defaults to 'claim')",
                    location="header",
                    expected="37 columns",
                    actual=f"{len(hdr)} columns",
                )
            )
            legacy_emitted = True
        else:
            unknown = [k for k in hdr if k not in D_RESEARCH_HEADER_SET]
            if unknown:
                findings.append(
                    make_finding(
                        "LED_SCHEMA_INVALID",
                        "error",
                        f"Unknown ledger column(s): {', '.join(unknown[:5])}",
                        location="header",
                        expected="subset of canonical 37-column header",
                        actual=", ".join(unknown[:5]),
                    )
                )
            elif len(hdr) >= 14:
                findings.append(
                    make_finding(
                        "LED_SCHEMA_INVALID",
                        "error",
                        f"Non-canonical {len(hdr)}-column CSV header does not match exact "
                        f"37-column or accepted legacy 14/19/22/23-column prefixes",
                        location="header",
                        expected="exact 14, 19, 22, 23, or 37 column prefix",
                        actual=f"{len(hdr)} columns",
                    )
                )
            # Else (< 14 known canonical keys): draft sparse JSONL shape

    seen_claim_ids: Dict[str, int] = {}

    for idx, rec in enumerate(records, 1):
        loc = f"record:{idx}"
        if not isinstance(rec, Mapping):
            findings.append(
                make_finding(
                    "LED_SCHEMA_INVALID",
                    "error",
                    "Ledger entry must be a mapping/object",
                    location=loc,
                    expected="dict",
                    actual=type(rec).__name__,
                )
            )
            continue

        row_is_37 = has_policy_cols or (tuple(rec.keys()) == D_RESEARCH_LEDGER_37_HEADER)
        row_is_legacy = is_legacy_header or (
            not uniform_keys
            and len(rec.keys()) in D_RESEARCH_LEGACY_PREFIX_LENGTHS
            and tuple(rec.keys()) in D_RESEARCH_ACCEPTED_HEADERS
        )

        # Check unknown keys on non-uniform/sparse JSONL rows
        if not uniform_keys:
            unknown_keys = [str(k) for k in rec.keys() if k not in D_RESEARCH_HEADER_SET]
            if unknown_keys:
                findings.append(
                    make_finding(
                        "LED_SCHEMA_INVALID",
                        "error",
                        f"Unknown ledger field(s): {', '.join(unknown_keys[:5])}",
                        location=loc,
                        expected="canonical D Research v3.11 fields",
                        actual=", ".join(unknown_keys[:5]),
                    )
                )
            elif row_is_legacy and not legacy_emitted:
                findings.append(
                    make_finding(
                        "LED_SCHEMA_LEGACY",
                        "warning",
                        f"Legacy {len(rec.keys())}-column evidence ledger record detected",
                        location=loc,
                        expected="37 columns",
                        actual=f"{len(rec.keys())} columns",
                    )
                )
                legacy_emitted = True

        def _s(field: str) -> str:
            v = rec.get(field, "")
            return "" if v is None else str(v).strip()

        cid = _s("claim_id")
        if not cid:
            findings.append(
                make_finding(
                    "LED_MISSING_REQUIRED",
                    "error",
                    "Missing required 'claim_id'",
                    location=loc,
                    expected="non-empty claim_id",
                    actual="",
                )
            )
        else:
            if cid in seen_claim_ids:
                findings.append(
                    make_finding(
                        "LED_DUP_CLAIM_ID",
                        "error",
                        f"Duplicate claim_id '{cid}' (first seen at record:{seen_claim_ids[cid]})",
                        location=loc,
                        expected="unique claim_id",
                        actual=cid,
                    )
                )
            else:
                seen_claim_ids[cid] = idx

        rt = _s("record_type").lower()
        if rt not in VALID_LEDGER_RECORD_TYPES:
            findings.append(
                make_finding(
                    "LED_SCHEMA_INVALID",
                    "error",
                    f"Invalid record_type '{rt}' (expected claim, lead, process, blocker, or blank)",
                    location=loc,
                    expected="claim|lead|process|blocker|''",
                    actual=rt,
                )
            )
        if rt == "lead" and row_is_legacy:
            findings.append(
                make_finding(
                    "LED_SCHEMA_INVALID",
                    "error",
                    "record_type='lead' requires the 37-column v3.3 header",
                    location=loc,
                    expected="37-column header",
                    actual="legacy header",
                )
            )

        effective_rt = rt or "claim"
        claim_val = _s("claim")
        evidence_val = _s("evidence")
        notes_val = _s("notes")
        source_url = _s("source_url")
        source_title = _s("source_title")

        if effective_rt == "claim" and not claim_val and not evidence_val:
            findings.append(
                make_finding(
                    "LED_MISSING_REQUIRED",
                    "error",
                    "Claim record missing both 'claim' and 'evidence' text",
                    location=loc,
                    expected="non-empty claim or evidence",
                    actual="",
                )
            )

        # Populated enum validation (exact D Research v3.11.0 vocabulary)
        source_type = _s("source_type").lower()
        confidence = _s("confidence").lower()
        contradiction = _s("contradiction").lower()
        verifiability = _s("verifiability").lower()
        snapshot_status = _s("snapshot_status").lower()
        robots_status = _s("robots_status").lower()
        license_spdx = _s("license_spdx")
        prov_activity_id = _s("prov_activity_id")

        source_access_class = _s("source_access_class").lower()
        subject_class = _s("subject_class").lower()
        purpose_category = _s("purpose_category").lower()
        policy_tier = _s("policy_tier").upper()
        speaker_identity = _s("speaker_identity").lower()
        speaker_relationship = _s("speaker_relationship").lower()
        content_origin = _s("content_origin").lower()
        lineage_id = _s("lineage_id")
        data_sensitivity = _s("data_sensitivity").lower()
        discovery_disposition = _s("discovery_disposition").lower()
        reporting_disposition = _s("reporting_disposition").lower()
        redaction_class = _s("redaction_class").lower()
        retention_until = _s("retention_until")
        scope_hash = _s("authorization_scope_hash")

        enum_checks = (
            ("source_type", source_type, VALID_SOURCE_TYPES | {""}),
            ("confidence", confidence, VALID_CONFIDENCE | {""}),
            ("contradiction", contradiction, VALID_CONTRADICTION),
            ("verifiability", verifiability, VALID_VERIFIABILITY),
            ("snapshot_status", snapshot_status, VALID_SNAPSHOT_STATUS),
            ("robots_status", robots_status, VALID_ROBOTS_STATUS),
            ("source_access_class", source_access_class, VALID_SOURCE_ACCESS_CLASSES),
            ("subject_class", subject_class, VALID_SUBJECT_CLASSES),
            ("purpose_category", purpose_category, VALID_PURPOSE_CATEGORIES),
            ("policy_tier", policy_tier, VALID_POLICY_TIERS),
            ("speaker_identity", speaker_identity, VALID_SPEAKER_IDENTITIES),
            ("speaker_relationship", speaker_relationship, VALID_SPEAKER_RELATIONSHIPS),
            ("content_origin", content_origin, VALID_CONTENT_ORIGINS),
            ("data_sensitivity", data_sensitivity, VALID_DATA_SENSITIVITY),
            ("discovery_disposition", discovery_disposition, VALID_DISCOVERY_DISPOSITIONS),
            ("reporting_disposition", reporting_disposition, VALID_REPORTING_DISPOSITIONS),
            ("redaction_class", redaction_class, VALID_REDACTION_CLASSES),
        )
        for field_name, value, allowed in enum_checks:
            if value not in allowed:
                findings.append(
                    make_finding(
                        "LED_POLICY_INVALID",
                        "error",
                        f"Invalid {field_name} '{value}' (not in D Research v3.11.0 vocabulary)",
                        location=f"{loc}:{field_name}",
                        expected="|".join(sorted(x for x in allowed if x)),
                        actual=value,
                    )
                )

        if license_spdx and not _is_valid_license_spdx(license_spdx):
            findings.append(
                make_finding(
                    "LED_POLICY_INVALID",
                    "error",
                    f"Invalid license_spdx '{license_spdx}'",
                    location=f"{loc}:license_spdx",
                    expected="SPDX identifier, NOASSERTION, or LicenseRef-...",
                    actual=license_spdx,
                )
            )
        if prov_activity_id and not _PROV_ID_RE.match(prov_activity_id):
            findings.append(
                make_finding(
                    "LED_POLICY_INVALID",
                    "error",
                    f"Invalid prov_activity_id '{prov_activity_id[:32]}'",
                    location=f"{loc}:prov_activity_id",
                    expected="non-whitespace token <= 128 chars",
                    actual=prov_activity_id[:32],
                )
            )
        if lineage_id and not _LINEAGE_ID_RE.match(lineage_id):
            findings.append(
                make_finding(
                    "LED_POLICY_INVALID",
                    "error",
                    f"Invalid lineage_id '{lineage_id[:32]}'",
                    location=f"{loc}:lineage_id",
                    expected="non-whitespace token <= 128 chars",
                    actual=lineage_id[:32],
                )
            )
        parsed_retention = _parse_rfc3339_datetime(retention_until) if retention_until else None
        if retention_until and parsed_retention is None:
            findings.append(
                make_finding(
                    "LED_POLICY_INVALID",
                    "error",
                    f"Invalid retention_until '{retention_until}' (must be a valid RFC3339 calendar datetime with timezone)",
                    location=f"{loc}:retention_until",
                    expected="valid RFC3339 timestamp with timezone (e.g. YYYY-MM-DDTHH:MM:SSZ)",
                    actual=retention_until,
                )
            )

        # Validate hashes only when populated (blank = unpopulated, NOT fabricated)
        content_hash = _s("content_hash")
        if content_hash and not _HEX64_RE.fullmatch(content_hash):
            findings.append(
                make_finding(
                    "LED_HASH_INVALID",
                    "error",
                    f"Invalid content_hash format '{content_hash[:32]}'",
                    location=f"{loc}:content_hash",
                    expected="64-hex SHA-256 or sha256:<64-hex>",
                    actual=content_hash[:32],
                )
            )
        if scope_hash and not _SCOPE_HASH_RE.fullmatch(scope_hash):
            findings.append(
                make_finding(
                    "LED_HASH_INVALID",
                    "error",
                    f"Invalid authorization_scope_hash format '{scope_hash[:32]}'",
                    location=f"{loc}:authorization_scope_hash",
                    expected="sha256:<64-lowercase-hex>",
                    actual=scope_hash[:32],
                )
            )

        # Contradictory reporting/discovery/policy combinations (always blocking errors)
        if reporting_disposition == "main_findings" and effective_rt != "claim":
            findings.append(
                make_finding(
                    "LED_POLICY_CONTRADICTION",
                    "error",
                    f"reporting_disposition='main_findings' requires record_type='claim' (got '{effective_rt}')",
                    location=f"{loc}:reporting_disposition",
                    expected="record_type=claim",
                    actual=f"record_type={effective_rt}",
                )
            )
        if reporting_disposition == "non_official_unverified_leads" and effective_rt != "lead":
            findings.append(
                make_finding(
                    "LED_POLICY_CONTRADICTION",
                    "error",
                    f"reporting_disposition='non_official_unverified_leads' requires record_type='lead' (got '{effective_rt}')",
                    location=f"{loc}:reporting_disposition",
                    expected="record_type=lead",
                    actual=f"record_type={effective_rt}",
                )
            )
        if discovery_disposition == "lead_only" and effective_rt != "lead":
            findings.append(
                make_finding(
                    "LED_POLICY_CONTRADICTION",
                    "error",
                    f"discovery_disposition='lead_only' requires record_type='lead' (got '{effective_rt}')",
                    location=f"{loc}:discovery_disposition",
                    expected="record_type=lead",
                    actual=f"record_type={effective_rt}",
                )
            )
        if data_sensitivity in {"personal", "sensitive"} and redaction_class in {"", "none"}:
            findings.append(
                make_finding(
                    "LED_POLICY_CONTRADICTION",
                    "error",
                    f"data_sensitivity='{data_sensitivity}' requires a non-'none' redaction_class",
                    location=f"{loc}:redaction_class",
                    expected="specific redaction_class",
                    actual=redaction_class or "blank",
                )
            )
        if policy_tier in {"R0", "R1"} and effective_rt in {"claim", "lead"}:
            if subject_class in {"public_role_person", "private_person", "self", "minor"}:
                findings.append(
                    make_finding(
                        "LED_POLICY_CONTRADICTION",
                        "error",
                        f"{policy_tier} person rows must use R2 or R3 (subject_class='{subject_class}')",
                        location=f"{loc}:policy_tier",
                        expected="R2 or R3",
                        actual=policy_tier,
                    )
                )
            if (
                data_sensitivity
                and data_sensitivity not in {"public", "professional"}
                and not (
                    effective_rt == "lead"
                    and source_access_class == "raw_leak_lead_only"
                    and data_sensitivity in {"personal", "sensitive"}
                )
            ):
                findings.append(
                    make_finding(
                        "LED_POLICY_CONTRADICTION",
                        "error",
                        f"{policy_tier} permits only public/professional data (got '{data_sensitivity}')",
                        location=f"{loc}:data_sensitivity",
                        expected="public|professional",
                        actual=data_sensitivity,
                    )
                )
        if policy_tier == "R2":
            if subject_class and subject_class not in {"public_role_person", "private_person", "self"}:
                findings.append(
                    make_finding(
                        "LED_POLICY_CONTRADICTION",
                        "error",
                        f"R2 requires a person/self subject_class (got '{subject_class}')",
                        location=f"{loc}:subject_class",
                        expected="public_role_person|private_person|self",
                        actual=subject_class,
                    )
                )
            if (
                effective_rt in {"claim", "lead"}
                and data_sensitivity
                and data_sensitivity not in {"public", "professional"}
            ):
                findings.append(
                    make_finding(
                        "LED_POLICY_CONTRADICTION",
                        "error",
                        f"R2 permits only public/professional data (got '{data_sensitivity}')",
                        location=f"{loc}:data_sensitivity",
                        expected="public|professional",
                        actual=data_sensitivity,
                    )
                )
        if policy_tier == "R3" and subject_class and subject_class not in {"self", "organization"}:
            findings.append(
                make_finding(
                    "LED_POLICY_CONTRADICTION",
                    "error",
                    f"R3 requires self or organization subject_class (got '{subject_class}')",
                    location=f"{loc}:subject_class",
                    expected="self|organization",
                    actual=subject_class,
                )
            )
        social_values = (speaker_identity, speaker_relationship, content_origin)
        if any(social_values) and not all(social_values):
            findings.append(
                make_finding(
                    "LED_POLICY_CONTRADICTION",
                    "error",
                    "Social classification requires speaker_identity, speaker_relationship, and content_origin together",
                    location=f"{loc}:social",
                    expected="all 3 social fields populated or all blank",
                    actual=f"({speaker_identity},{speaker_relationship},{content_origin})",
                )
            )
        if (content_origin in {"quote", "repost", "screenshot"} or speaker_relationship == "repost") and not lineage_id:
            findings.append(
                make_finding(
                    "LED_POLICY_CONTRADICTION",
                    "error",
                    "Derivative social evidence (quote/repost/screenshot) requires lineage_id",
                    location=f"{loc}:lineage_id",
                    expected="non-empty lineage_id",
                    actual="",
                )
            )
        prohibited_for_evidence = (
            data_sensitivity in {"secret", "minor"}
            or subject_class == "minor"
            or source_access_class == "prohibited_secret"
            or policy_tier == "RX"
            or discovery_disposition == "prohibited"
            or reporting_disposition == "prohibited"
        )
        if prohibited_for_evidence and effective_rt in {"claim", "lead"}:
            findings.append(
                make_finding(
                    "LED_POLICY_CONTRADICTION",
                    "error",
                    "Prohibited/secret/minor/RX material cannot use record_type='claim' or 'lead'",
                    location=f"{loc}:record_type",
                    expected="process|blocker",
                    actual=effective_rt,
                )
            )
        if prohibited_for_evidence and reporting_disposition == "main_findings":
            findings.append(
                make_finding(
                    "LED_POLICY_CONTRADICTION",
                    "error",
                    "Prohibited/secret/minor/RX material cannot report under main_findings",
                    location=f"{loc}:reporting_disposition",
                    expected="blocked_prohibited_sources|excluded|prohibited",
                    actual=reporting_disposition,
                )
            )
        if policy_tier in {"R3", "R4"}:
            if not scope_hash:
                findings.append(
                    make_finding(
                        "LED_POLICY_CONTRADICTION",
                        "error",
                        f"{policy_tier} requires authorization_scope_hash",
                        location=f"{loc}:authorization_scope_hash",
                        expected="sha256:<64-lowercase-hex>",
                        actual="",
                    )
                )
            if not retention_until:
                findings.append(
                    make_finding(
                        "LED_POLICY_CONTRADICTION",
                        "error",
                        f"{policy_tier} requires retention_until",
                        location=f"{loc}:retention_until",
                        expected="RFC3339 timestamp with timezone",
                        actual="",
                    )
                )
        if policy_tier == "R3" and retention_until:
            anchor_dt = _parse_retention_anchor(_s("date_accessed"))
            if anchor_dt is None:
                findings.append(
                    make_finding(
                        "LED_POLICY_CONTRADICTION",
                        "error",
                        "R3 requires a valid date_accessed to enforce the 30-day retention limit",
                        location=f"{loc}:date_accessed",
                        expected="valid ISO date or RFC3339 timestamp",
                        actual=_s("date_accessed"),
                    )
                )
            elif parsed_retention is not None and parsed_retention > anchor_dt + timedelta(days=30):
                findings.append(
                    make_finding(
                        "LED_POLICY_CONTRADICTION",
                        "error",
                        "R3 retention_until exceeds the 30-day maximum from date_accessed",
                        location=f"{loc}:retention_until",
                        expected="<= date_accessed + 30 days",
                        actual=retention_until,
                    )
                )

        # Canonical 37-column policy completeness vs draft sparse translation ledger
        if row_is_37:
            missing_policy = [
                fn for fn in REQUIRED_CANONICAL_POLICY_FIELDS if not _s(fn)
            ]
            if missing_policy:
                findings.append(
                    make_finding(
                        "LED_POLICY_INCOMPLETE",
                        "error" if mode == "canonical" else "review",
                        f"37-column row missing canonical policy field(s): {', '.join(missing_policy)} "
                        f"(draft translation ledger only; not upstream D Research release assurance)",
                        location=loc,
                        expected="all 8 canonical policy fields populated",
                        actual=", ".join(missing_policy),
                    )
                )

        if mode == "canonical":
            if not claim_val:
                findings.append(
                    make_finding(
                        "LED_MISSING_REQUIRED",
                        "error",
                        "Canonical ledger row missing required 'claim'",
                        location=f"{loc}:claim",
                        expected="non-empty claim",
                        actual="",
                    )
                )
            if not source_url and effective_rt == "claim":
                findings.append(
                    make_finding(
                        "LED_MISSING_REQUIRED",
                        "error",
                        "Canonical claim row missing required 'source_url'",
                        location=f"{loc}:source_url",
                        expected="non-empty source_url",
                        actual="",
                    )
                )
            if (
                not source_url
                and effective_rt == "lead"
                and source_access_class != "raw_leak_lead_only"
            ):
                findings.append(
                    make_finding(
                        "LED_MISSING_REQUIRED",
                        "error",
                        "Canonical lead row missing required 'source_url'",
                        location=f"{loc}:source_url",
                        expected="non-empty source_url",
                        actual="",
                    )
                )
            if effective_rt in {"process", "blocker"}:
                if not (source_url or source_title):
                    findings.append(
                        make_finding(
                            "LED_MISSING_REQUIRED",
                            "error",
                            f"Canonical {effective_rt} row needs source_url or source_title",
                            location=loc,
                            expected="source_url or source_title",
                            actual="",
                        )
                    )
                if not (notes_val or evidence_val):
                    findings.append(
                        make_finding(
                            "LED_MISSING_REQUIRED",
                            "error",
                            f"Canonical {effective_rt} row needs a reason in evidence or notes",
                            location=loc,
                            expected="evidence or notes",
                            actual="",
                        )
                    )
                if (
                    not any((snapshot_status, robots_status, verifiability))
                    and _STRUCTURED_PROCESS_STATUS_RE.search(notes_val) is None
                ):
                    findings.append(
                        make_finding(
                            "LED_MISSING_REQUIRED",
                            "error",
                            f"Canonical {effective_rt} row needs a status field or structured status/result in notes",
                            location=loc,
                            expected="snapshot_status/robots_status/verifiability or notes status=...",
                            actual="",
                        )
                    )

    if mode == "canonical":
        if canonical_shape_ok:
            findings.extend(_delegate_upstream_canonical_validator(records, upstream_validator_path))
        elif upstream_validator_path is None:
            findings.extend(_delegate_upstream_canonical_validator(records, None))

    return findings
