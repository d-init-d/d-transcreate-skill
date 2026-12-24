#!/usr/bin/env python3
"""
glossary_ops.py — Pure, deterministic glossary sync planner for d-transcreate.

Python 3.8+ standard library only. Zero file writes, zero network calls.

Frozen Public Interface (Card B):
  - plan_glossary_sync(rows, proposals, *, domain='all', policy=None) -> Dict[str, Any]

Result Dict Schema:
  - rows (List[Dict[str, str]])      : NFC-normalized, deterministically ordered merged rows
  - added (int)                      : count of newly added rows
  - updated (int)                    : count of existing rows whose metadata merged cleanly
  - skipped_duplicates (int)         : count of identical duplicate proposals skipped
  - conflicts (List[Dict[str, str]]) : conflicting proposals (NEVER auto-approved or promotable)
  - auto_approved (List[Dict[str, str]]) : rows promoted from proposed -> approved by policy
  - promotable (List[Dict[str, str]]): approved high-confidence non-conflicting reusable rows
  - findings (List[Dict[str, Any]])  : shared 7-key findings (GLS_CONFLICT, GLS_MALFORMED, GLS_PROMOTE_BLOCKED)
  - glossary_sha256 (str)            : deterministic SHA-256 of canonical merged rows
  - idempotent (bool)                : True iff applying `proposals` caused zero state mutations

Helium Persistence & Caller Plan (`scripts/book_ops.py`):
  1. Read existing `<workspace>/glossary.csv` rows, `<workspace>/glossary-inbox.jsonl` proposals,
     and any open conflict records from `<workspace>/glossary-conflicts.jsonl`.
  2. Pass `policy={"approve_clean": approve_clean, "include_proper_nouns": include_proper_nouns,
     "blocked_keys": blocked_keys, "existing_conflicts": open_conflicts}` into `plan_glossary_sync`.
  3. Abort all writes if any finding has `severity == "error"`.
  4. When `plan["idempotent"]` is True and `plan["conflicts"]` equals persisted open conflicts,
     perform an exact byte no-op (do not rewrite `glossary.csv` or `glossary-conflicts.jsonl`).
  5. Otherwise atomically write `plan["rows"]` to `glossary.csv` and persist `plan["conflicts"]`
     to `glossary-conflicts.jsonl` (never clearing open conflicts just because inbox is empty).
  6. Promote only `plan["promotable"]` to Tier-1 shared memory when `--promote` is requested.
"""

import csv
import hashlib
import io
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple
import unicodedata

try:
    from quality_checks import make_finding
except ImportError:
    from scripts.quality_checks import make_finding


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

GLOSSARY_HEADER = (
    "term",
    "preferred_translation",
    "forbidden_translation",
    "term_class",
    "context",
    "source_location",
    "evidence",
    "confidence",
    "status",
    "notes",
)

COMMON_DOMAIN_TERMS = frozenset({
    "prologue", "epilogue", "preface", "foreword", "afterword",
    "footnote", "appendix", "table of contents", "acknowledgement",
    "glossary", "pseudonym", "narrator",
})

PROJECT_ONLY_TERM_CLASSES = frozenset({
    "proper-name", "proper_name", "proper-noun", "proper_noun", "character", "place",
    "person", "organization", "work-specific", "location", "magic_skill", "rank_title",
    "brand", "acronym_project",
})

ALLOWED_GLOSSARY_STATUSES = frozenset({"proposed", "approved", "needs-review", "rejected"})


# ---------------------------------------------------------------------------
# Normalization & Helpers
# ---------------------------------------------------------------------------

def _nfc(value: Any) -> str:
    if value is None:
        return ""
    text = unicodedata.normalize("NFC", str(value))
    return " ".join(text.strip().split())


def _normalize_row(raw: Mapping[str, Any], default_status: str = "proposed") -> Dict[str, str]:
    row = {col: _nfc(raw.get(col, "")) for col in GLOSSARY_HEADER}
    if not row["term_class"]:
        row["term_class"] = "concept"
    if not row["confidence"]:
        row["confidence"] = "medium"
    else:
        row["confidence"] = row["confidence"].lower()
    if not row["status"]:
        row["status"] = default_status
    else:
        row["status"] = row["status"].lower()
    return row


def _glossary_key(row: Mapping[str, str]) -> Tuple[str, str]:
    return (_nfc(row.get("term", "")).lower(), _nfc(row.get("context", "")).lower())


def _row_matches_domain(row: Mapping[str, str], domain: str) -> bool:
    dom = _nfc(domain or "all").lower()
    if dom in ("", "all"):
        return True
    if _nfc(row.get("term", "")).lower() in COMMON_DOMAIN_TERMS:
        return True

    tclass = _nfc(row.get("term_class", "")).lower()
    meta_txt = " ".join([
        _nfc(row.get("context", "")),
        _nfc(row.get("notes", "")),
        _nfc(row.get("evidence", "")),
    ]).lower()
    is_fantasy_lore = any(
        kw in meta_txt for kw in ("fantasy", "lore", "wuxia", "xianxia", "magic", "story_bible", "fiction")
    )

    if dom == "technical":
        return tclass != "legal-term" and not is_fantasy_lore
    if dom == "legal":
        return tclass != "technical-term" and not is_fantasy_lore
    if dom == "fiction":
        return tclass not in {"technical-term", "legal-term"}
    if dom == "general":
        return not is_fantasy_lore and tclass not in {"technical-term", "legal-term"}
    return True


def _is_project_specific(row: Mapping[str, str]) -> bool:
    tclass = _nfc(row.get("term_class", "")).lower()
    if tclass in PROJECT_ONLY_TERM_CLASSES:
        return True
    notes = _nfc(row.get("notes", "")).lower()
    return any(tag in notes for tag in ("[no-promote]", "project-only", "story-specific"))


def _merge_semicolon_list(existing: str, incoming: str) -> Tuple[str, bool]:
    existing_items = [_nfc(x) for x in existing.split(";") if _nfc(x)]
    incoming_items = [_nfc(x) for x in incoming.split(";") if _nfc(x)]
    seen = {x.lower() for x in existing_items}
    changed = False
    for item in incoming_items:
        if item.lower() not in seen:
            existing_items.append(item)
            seen.add(item.lower())
            changed = True
    return "; ".join(existing_items), changed


def _canonical_glossary_sha256(rows: Sequence[Mapping[str, str]]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(GLOSSARY_HEADER), lineterminator="\n")
    writer.writeheader()
    for r in rows:
        writer.writerow({col: r.get(col, "") for col in GLOSSARY_HEADER})
    return hashlib.sha256(buf.getvalue().encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Public Pure Interface
# ---------------------------------------------------------------------------

def plan_glossary_sync(
    rows: Sequence[Mapping[str, str]],
    proposals: Sequence[Mapping[str, Any]],
    *,
    domain: str = "all",
    policy: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Pure, idempotent glossary synchronization planner.

    Supported `policy` keys (all optional):
      - approve_clean (bool): Auto-approve non-conflicting `proposed` rows with
        confidence in {"high", "medium"}. Default False.
      - include_proper_nouns (bool): Allow project-specific classes into `promotable`. Default False.
      - filter_by_domain (bool): Exclude incoming proposals that do not match `domain`. Default False.
    """
    pol = dict(policy) if policy else {}
    approve_clean = bool(pol.get("approve_clean", False))
    include_proper_nouns = bool(pol.get("include_proper_nouns", False))
    filter_by_domain = bool(pol.get("filter_by_domain", False))

    merged: List[Dict[str, str]] = []
    index: Dict[Tuple[str, str], int] = {}
    findings: List[Dict[str, Any]] = []
    conflicts: List[Dict[str, Any]] = []
    seen_conflict_sigs: Set[Tuple[str, str, str, str]] = set()
    conflict_keys: Set[Tuple[str, str]] = set()

    for bk in pol.get("blocked_keys", ()):
        if isinstance(bk, (tuple, list)) and len(bk) == 2:
            conflict_keys.add((_nfc(bk[0]).lower(), _nfc(bk[1]).lower()))

    # Carry forward previously persisted open conflicts so clearing inbox never drops them
    for prev_c in pol.get("existing_conflicts", ()):
        if not isinstance(prev_c, Mapping):
            continue
        p_term = _nfc(prev_c.get("term", ""))
        p_ctx = _nfc(prev_c.get("context", ""))
        p_exp = _nfc(prev_c.get("existing_preferred", ""))
        p_inc = _nfc(prev_c.get("incoming_preferred", ""))
        if not p_term:
            continue
        k = (p_term.lower(), p_ctx.lower())
        conflict_keys.add(k)
        sig = (p_term.lower(), p_ctx.lower(), p_exp, p_inc)
        if sig not in seen_conflict_sigs:
            seen_conflict_sigs.add(sig)
            conflicts.append(dict(prev_c))

    def _record_conflict(entry: Dict[str, Any]) -> None:
        sig = (
            _nfc(entry.get("term", "")).lower(),
            _nfc(entry.get("context", "")).lower(),
            _nfc(entry.get("existing_preferred", "")),
            _nfc(entry.get("incoming_preferred", "")),
        )
        if sig not in seen_conflict_sigs:
            seen_conflict_sigs.add(sig)
            conflicts.append(entry)

    # Load and NFC-normalize existing rows deterministically
    for idx, raw in enumerate(rows, 1):
        if not isinstance(raw, Mapping):
            findings.append(
                make_finding(
                    "GLS_MALFORMED",
                    "error",
                    "Existing glossary row is not a mapping",
                    location=f"row:{idx}",
                    expected="dict",
                    actual=type(raw).__name__,
                )
            )
            continue
        norm = _normalize_row(raw, default_status="proposed")
        if not norm["term"]:
            continue
        k = _glossary_key(norm)
        if k in index:
            # Preserve first existing row; detect internal conflict
            existing = merged[index[k]]
            if existing["preferred_translation"] != norm["preferred_translation"]:
                conflict_keys.add(k)
                _record_conflict({
                    "term": norm["term"],
                    "context": norm["context"],
                    "existing_preferred": existing["preferred_translation"],
                    "incoming_preferred": norm["preferred_translation"],
                    "source": f"row:{idx}",
                })
                findings.append(
                    make_finding(
                        "GLS_CONFLICT",
                        "review",
                        f"Conflicting existing glossary translations for '{norm['term']}'",
                        location=f"row:{idx}",
                        expected=existing["preferred_translation"],
                        actual=norm["preferred_translation"],
                    )
                )
            continue
        index[k] = len(merged)
        merged.append(norm)

    added = 0
    updated = 0
    skipped_duplicates = 0

    for p_idx, prop in enumerate(proposals, 1):
        loc = f"proposal:{p_idx}"
        if not isinstance(prop, Mapping):
            findings.append(
                make_finding(
                    "GLS_MALFORMED",
                    "error",
                    "Glossary proposal must be a mapping/object",
                    location=loc,
                    expected="dict",
                    actual=type(prop).__name__,
                )
            )
            continue

        cand = _normalize_row(prop, default_status="proposed")
        if cand["status"] != "needs-review":
            cand["status"] = "proposed"
        if not cand["term"] or not cand["preferred_translation"]:
            findings.append(
                make_finding(
                    "GLS_MALFORMED",
                    "error",
                    "Glossary proposal missing required 'term' or 'preferred_translation'",
                    location=loc,
                    expected="non-empty term and preferred_translation",
                    actual=f"term='{cand['term']}', preferred='{cand['preferred_translation']}'",
                )
            )
            continue

        if not cand["source_location"]:
            cand["source_location"] = "inbox"
        if not cand["evidence"]:
            cand["evidence"] = "worker-inbox"

        if filter_by_domain and not _row_matches_domain(cand, domain):
            skipped_duplicates += 1
            continue

        k = _glossary_key(cand)
        if k in index:
            existing = merged[index[k]]
            if existing["preferred_translation"] != cand["preferred_translation"]:
                conflict_keys.add(k)
                _record_conflict({
                    "term": cand["term"],
                    "context": cand["context"],
                    "existing_preferred": existing["preferred_translation"],
                    "incoming_preferred": cand["preferred_translation"],
                    "source": loc,
                    "incoming_row": dict(cand),
                })
                findings.append(
                    make_finding(
                        "GLS_CONFLICT",
                        "review",
                        f"Conflicting preferred_translation for '{cand['term']}': "
                        f"'{existing['preferred_translation']}' vs '{cand['preferred_translation']}'",
                        location=loc,
                        expected=existing["preferred_translation"],
                        actual=cand["preferred_translation"],
                    )
                )
            else:
                # Merge non-conflicting metadata (forbidden_translation, notes) idempotently
                row_changed = False
                if cand["forbidden_translation"]:
                    new_forb, ch = _merge_semicolon_list(
                        existing["forbidden_translation"], cand["forbidden_translation"]
                    )
                    if ch:
                        existing["forbidden_translation"] = new_forb
                        row_changed = True
                if cand["notes"] and cand["notes"].lower() not in existing["notes"].lower():
                    existing["notes"] = (
                        f"{existing['notes']}; {cand['notes']}" if existing["notes"] else cand["notes"]
                    )
                    row_changed = True
                if row_changed:
                    updated += 1
                else:
                    skipped_duplicates += 1
        else:
            index[k] = len(merged)
            merged.append(cand)
            added += 1

    # Mark non-approved conflicted rows as needs-review so a cleared inbox cannot
    # silently auto-approve them, while NEVER silently mutating a prior `approved` status.
    review_changed = 0
    for r in merged:
        k = _glossary_key(r)
        if r["status"] == "needs-review":
            conflict_keys.add(k)
        elif k in conflict_keys and r["status"] != "approved":
            r["status"] = "needs-review"
            review_changed += 1

    # Auto-approve only clean, non-conflicting proposed rows
    auto_approved: List[Dict[str, str]] = []
    if approve_clean:
        for r in merged:
            k = _glossary_key(r)
            if (
                k not in conflict_keys
                and r["status"] == "proposed"
                and r["confidence"] in {"high", "medium"}
            ):
                r["status"] = "approved"
                auto_approved.append(dict(r))

    # Deterministic sort by (nfc_lower(term), nfc_lower(context))
    merged.sort(key=_glossary_key)

    # Compute promotable rows: approved + high confidence + non-conflicting + reusable
    promotable: List[Dict[str, str]] = []
    for r in merged:
        k = _glossary_key(r)
        if r["status"] != "approved" or r["confidence"] != "high":
            continue
        if k in conflict_keys:
            findings.append(
                make_finding(
                    "GLS_PROMOTE_BLOCKED",
                    "warning",
                    f"Promotion blocked for '{r['term']}' due to active glossary conflict",
                    location="promote",
                    expected="conflict-free term",
                    actual=r["term"],
                )
            )
            continue
        if any(tag in r["notes"].lower() for tag in ("[no-promote]", "project-only", "story-specific")) or (not include_proper_nouns and _is_project_specific(r)):
            findings.append(
                make_finding(
                    "GLS_PROMOTE_BLOCKED",
                    "warning",
                    f"Promotion skipped for project-specific term '{r['term']}' ({r['term_class']})",
                    location="promote",
                    expected="reusable domain term",
                    actual=r["term_class"],
                )
            )
            continue
        if not _row_matches_domain(r, domain):
            continue
        promotable.append(dict(r))

    glossary_sha256 = _canonical_glossary_sha256(merged)
    idempotent = (added == 0 and updated == 0 and len(auto_approved) == 0 and review_changed == 0)

    return {
        "rows": merged,
        "added": added,
        "updated": updated,
        "skipped_duplicates": skipped_duplicates,
        "conflicts": conflicts,
        "auto_approved": auto_approved,
        "promotable": promotable,
        "findings": findings,
        "glossary_sha256": glossary_sha256,
        "idempotent": idempotent,
    }
