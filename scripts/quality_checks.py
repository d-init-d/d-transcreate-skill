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
import hashlib
import os
from pathlib import Path
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple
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

# Exact valid record_type values from d-research-skill v3.11.0 scripts/evidence_ledger.py:120.
VALID_LEDGER_RECORD_TYPES = frozenset({"claim", "lead", "process", "blocker", ""})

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
    Pure fidelity and omission detector comparing `source` against `target`.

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

    # 7. Unchanged target prose detection -> route to reviewer (`review`)
    if pol.get("check_unchanged_target", True) and (not src_pref or src_pref != tgt_pref):
        min_words = int(pol.get("unchanged_min_words", 5))
        s_prose = _extract_prose_for_unchanged_check(source)
        t_prose = _extract_prose_for_unchanged_check(target)
        s_words = [w for w in s_prose.split() if any(ch.isalpha() for ch in w)]
        # Exclude pure identifier/proper-noun/short-title strings (all TitleCase/ALLCAPS/code-like)
        has_lowercase_prose = any(w[0].islower() for w in s_words)
        if s_prose and s_prose == t_prose and len(s_words) >= min_words and has_lowercase_prose:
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

    # 8. Protected proper names / identifiers -> route absence to reviewer (`review`)
    protected_names = pol.get("protected_names") or ()
    if protected_names:
        s_nfc = unicodedata.normalize("NFC", _strip_code_and_anchors(source))
        t_nfc = unicodedata.normalize("NFC", _strip_code_and_anchors(target))
        for name in protected_names:
            n_str = unicodedata.normalize("NFC", str(name).strip())
            if not n_str:
                continue
            if n_str in s_nfc and n_str not in t_nfc:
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

def validate_ledger(
    records: Sequence[Mapping[str, Any]],
    *,
    schema_version: str = "3.11",
    record_format: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    Pure validator for D Research v3.11.0 compatible evidence ledgers.

    Accepts:
      - Canonical 37-column CSV records (D_RESEARCH_LEDGER_37_HEADER).
      - Exact legacy CSV prefixes of length 14, 19, 22, or 23 -> emits `LED_SCHEMA_LEGACY` (warning).
      - Sparse JSONL records whose keys are a valid subset of the 37 canonical columns.

    Rejects (`LED_SCHEMA_INVALID`, error):
      - Unknown column names or non-prefix CSV headers.
      - Invalid `record_type` outside {"claim", "lead", "process", "blocker", ""}.
    Never manufactures hashes, HMACs, or assurance upgrades.
    """
    findings: List[Dict[str, Any]] = []
    if not records:
        return findings

    # Classify schema shape across records: uniform CSV header vs. sparse JSONL
    key_tuples = [tuple(rec.keys()) for rec in records if isinstance(rec, Mapping)]
    uniform_keys = record_format != "jsonl" and len(set(key_tuples)) == 1 and len(key_tuples) == len(records)

    legacy_emitted = False
    if uniform_keys:
        hdr = key_tuples[0]
        if hdr == D_RESEARCH_LEDGER_37_HEADER:
            pass  # Canonical 37-column v3.11/v3.3 header
        elif hdr in D_RESEARCH_ACCEPTED_HEADERS:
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
                # Full/medium-width CSV header that is NOT one of the exact accepted prefixes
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
            # Else (< 14 known canonical keys): valid sparse JSONL record shape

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
            elif len(rec.keys()) in D_RESEARCH_LEGACY_PREFIX_LENGTHS and tuple(rec.keys()) in D_RESEARCH_ACCEPTED_HEADERS:
                if not legacy_emitted:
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

        cid = str(rec.get("claim_id", "") or "").strip()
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

        raw_rt = rec.get("record_type", "")
        rt = "" if raw_rt is None else str(raw_rt).strip().lower()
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

        effective_rt = rt or "claim"
        claim_val = str(rec.get("claim", "") or "").strip()
        evidence_val = str(rec.get("evidence", "") or "").strip()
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

        # Validate content_hash only when populated (blank = unpopulated, NOT fabricated)
        content_hash = str(rec.get("content_hash", "") or "").strip()
        if content_hash and not _HEX64_RE.fullmatch(content_hash):
            findings.append(
                make_finding(
                    "LED_HASH_INVALID",
                    "error",
                    f"Invalid content_hash format '{content_hash[:32]}'",
                    location=loc,
                    expected="64-hex SHA-256 or sha256:<64-hex>",
                    actual=content_hash[:32],
                )
            )

        scope_hash = str(rec.get("authorization_scope_hash", "") or "").strip()
        if scope_hash and not _SCOPE_HASH_RE.fullmatch(scope_hash):
            findings.append(
                make_finding(
                    "LED_HASH_INVALID",
                    "error",
                    f"Invalid authorization_scope_hash format '{scope_hash[:32]}'",
                    location=loc,
                    expected="sha256:<64-lowercase-hex>",
                    actual=scope_hash[:32],
                )
            )

    return findings
