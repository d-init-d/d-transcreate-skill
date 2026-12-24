#!/usr/bin/env python3
"""
Offline contract test suite for Card B pure interfaces and packaging invariants.
Python 3.8+ standard library only; zero network calls; synthetic fixtures only.
"""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unicodedata
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
FIXTURE_PATH = REPO_ROOT / "tests" / "fixtures" / "quality" / "synthetic_cases.json"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from quality_checks import (  # noqa: E402
    D_RESEARCH_LEDGER_37_HEADER,
    D_RESEARCH_UPSTREAM_VALIDATOR_SHA256,
    FINDING_KEYS,
    VALID_SEVERITIES,
    _check_protected_name_presence,
    _name_present,
    _parse_rfc3339_datetime,
    check_fidelity,
    check_manifest,
    validate_ledger,
)
from glossary_ops import (  # noqa: E402
    GLOSSARY_HEADER,
    plan_glossary_sync,
)


def _assert_finding_schema(test_case: unittest.TestCase, findings):
    test_case.assertIsInstance(findings, list)
    for f in findings:
        test_case.assertIsInstance(f, dict)
        test_case.assertEqual(tuple(f.keys()), FINDING_KEYS)
        test_case.assertIn(f["severity"], VALID_SEVERITIES)
        # Must be JSON-serializable
        json.dumps(f)


class TestQualityChecksFidelity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixtures = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))

    def test_clean_vi_numbers_anchors_urls_footnotes_tables(self):
        case = self.fixtures["fidelity_cases"]["clean_vi_numbers_and_anchors"]
        findings = check_fidelity(
            case["source"],
            case["target"],
            locale=case["locale"],
            policy={"chunk_id": "ch01", "source_locale": case["source_locale"]},
        )
        _assert_finding_schema(self, findings)
        self.assertEqual(findings, [])

    def test_sign_unit_percent_and_repeated_count_mismatch(self):
        case = self.fixtures["fidelity_cases"]["sign_unit_repeat_mismatch"]
        findings = check_fidelity(
            case["source"],
            case["target"],
            locale=case["locale"],
            policy={"chunk_id": "ch02", "source_locale": case["source_locale"]},
        )
        _assert_finding_schema(self, findings)
        codes = {f["code"] for f in findings}
        self.assertIn("FID_NUM_MISMATCH", codes)
        # Ensure sign (-15% vs +15%), unit (200km vs 200m), repeat (10% x2 vs x1), and added (99%) are flagged
        msgs = "\n".join(f["message"] for f in findings)
        self.assertIn("-15%", msgs)
        self.assertIn("200km", msgs)
        self.assertIn("10%", msgs)
        self.assertIn("99%", msgs)
        self.assertTrue(all(f["severity"] == "error" for f in findings if f["code"] == "FID_NUM_MISMATCH"))

    def test_ambiguous_locale_number_routes_to_review(self):
        case = self.fixtures["fidelity_cases"]["ambiguous_locale_separator"]
        findings = check_fidelity(
            case["source"],
            case["target"],
            locale=case["locale"],
            policy={"chunk_id": "ch03", "source_locale": case["source_locale"]},
        )
        _assert_finding_schema(self, findings)
        self.assertTrue(any(f["code"] == "FID_SEMANTIC_UNCERTAIN" and f["severity"] == "review" for f in findings))
        self.assertFalse(any(f["code"] == "FID_NUM_MISMATCH" for f in findings))

    def test_unchanged_prose_routes_to_review_while_legitimate_identifier_passes(self):
        case = self.fixtures["fidelity_cases"]["unchanged_prose_vs_legit_identifier"]
        prose_findings = check_fidelity(
            case["prose_source"],
            case["prose_target"],
            locale=case["locale"],
            policy={"chunk_id": "ch04", "source_locale": case["source_locale"]},
        )
        _assert_finding_schema(self, prose_findings)
        self.assertTrue(any(f["code"] == "FID_UNCHANGED_TARGET" and f["severity"] == "review" for f in prose_findings))

        ident_findings = check_fidelity(
            case["ident_source"],
            case["ident_target"],
            locale=case["locale"],
            policy={"chunk_id": "ch04b", "source_locale": case["source_locale"]},
        )
        _assert_finding_schema(self, ident_findings)
        self.assertFalse(any(f["code"] == "FID_UNCHANGED_TARGET" for f in ident_findings))

    def test_anchors_footnotes_urls_tables_and_script_leak(self):
        case = self.fixtures["fidelity_cases"]["anchors_footnotes_urls_tables_leak"]
        findings = check_fidelity(
            case["source"],
            case["target"],
            locale=case["locale"],
            policy={"chunk_id": "ch05", "source_locale": case["source_locale"]},
        )
        _assert_finding_schema(self, findings)
        codes = {f["code"] for f in findings}
        self.assertIn("FID_ANCHOR_MISSING", codes)
        self.assertIn("FID_ANCHOR_DUP", codes)
        self.assertIn("FID_URL_MISSING", codes)
        self.assertIn("FID_FOOTNOTE_MISSING", codes)
        self.assertIn("FID_TABLE_DROP", codes)
        self.assertIn("FID_SCRIPT_LEAK", codes)

    def test_protected_names_missing_routes_to_review(self):
        findings = check_fidelity(
            "Kaelen met Lyra at the gate.",
            "Anh ấy gặp Lyra ở cổng.",
            locale="vi",
            policy={"chunk_id": "ch06", "source_locale": "en", "protected_names": ["Kaelen", "Lyra"]},
        )
        _assert_finding_schema(self, findings)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["code"], "FID_SEMANTIC_UNCERTAIN")
        self.assertEqual(findings[0]["severity"], "review")
        self.assertEqual(findings[0]["expected"], "Kaelen")
        # Positive control: protected name preserved verbatim -> no finding
        ok = check_fidelity(
            "Kaelen met Lyra at the gate.",
            "Kaelen gặp Lyra ở cổng.",
            locale="vi",
            policy={"chunk_id": "ch06b", "source_locale": "en", "protected_names": ["Kaelen", "Lyra"]},
        )
        self.assertEqual(ok, [])
        # Boundary safety: Kaelenwood must NOT satisfy protected name Kaelen
        boundary = check_fidelity(
            "Kaelen entered the hall.",
            "Kaelenwood bước vào đại sảnh.",
            locale="vi",
            policy={"chunk_id": "ch06c", "source_locale": "en", "protected_names": ["Kaelen"]},
        )
        self.assertTrue(any(f["code"] == "FID_SEMANTIC_UNCERTAIN" and f["expected"] == "Kaelen" for f in boundary))

    def test_translated_heading_unchanged_body_paired_controls(self):
        neg = self.fixtures["fidelity_cases"]["translated_heading_unchanged_body_negative"]
        neg_findings = check_fidelity(
            neg["source"],
            neg["target"],
            locale=neg["locale"],
            policy={"chunk_id": "ch07", "source_locale": neg["source_locale"]},
        )
        _assert_finding_schema(self, neg_findings)
        self.assertTrue(any(f["code"] == "FID_UNCHANGED_TARGET" and f["severity"] == "review" for f in neg_findings))

        pos = self.fixtures["fidelity_cases"]["translated_heading_translated_body_positive"]
        pos_findings = check_fidelity(
            pos["source"],
            pos["target"],
            locale=pos["locale"],
            policy={"chunk_id": "ch07b", "source_locale": pos["source_locale"]},
        )
        _assert_finding_schema(self, pos_findings)
        self.assertEqual(pos_findings, [])

    def test_partial_untranslated_paragraph_paired_controls(self):
        neg = self.fixtures["fidelity_cases"]["partial_untranslated_paragraph_negative"]
        neg_findings = check_fidelity(
            neg["source"],
            neg["target"],
            locale=neg["locale"],
            policy={"chunk_id": "ch08", "source_locale": neg["source_locale"]},
        )
        _assert_finding_schema(self, neg_findings)
        self.assertTrue(
            any(
                f["code"] == "FID_UNCHANGED_TARGET"
                and f["severity"] == "review"
                and f["location"] == "paragraph:2"
                for f in neg_findings
            )
        )

        pos = self.fixtures["fidelity_cases"]["partial_untranslated_paragraph_positive"]
        pos_findings = check_fidelity(
            pos["source"],
            pos["target"],
            locale=pos["locale"],
            policy={"chunk_id": "ch08b", "source_locale": pos["source_locale"]},
        )
        _assert_finding_schema(self, pos_findings)
        self.assertEqual(pos_findings, [])

    def test_protected_names_unicode_vietnamese_and_nospace_scripts(self):
        # Multiword Vietnamese positive control (exact word boundary)
        vn_pos = self.fixtures["fidelity_cases"]["protected_name_vietnamese_multiword_positive"]
        res_pos = check_fidelity(
            vn_pos["source"],
            vn_pos["target"],
            locale=vn_pos["locale"],
            policy={
                "chunk_id": "ch09a",
                "source_locale": vn_pos["source_locale"],
                "protected_names": vn_pos["protected_names"],
            },
        )
        self.assertEqual(res_pos, [])

        # Multiword Vietnamese negative control ("Nguyễn Văn An" must NOT satisfy "Nguyễn Văn A")
        vn_neg = self.fixtures["fidelity_cases"]["protected_name_vietnamese_multiword_negative"]
        res_neg = check_fidelity(
            vn_neg["source"],
            vn_neg["target"],
            locale=vn_neg["locale"],
            policy={
                "chunk_id": "ch09b",
                "source_locale": vn_neg["source_locale"],
                "protected_names": vn_neg["protected_names"],
            },
        )
        _assert_finding_schema(self, res_neg)
        self.assertTrue(
            any(f["code"] == "FID_SEMANTIC_UNCERTAIN" and f["severity"] == "review" and f["expected"] == "Nguyễn Văn A" for f in res_neg)
        )

        # NFD input normalizes to NFC before boundary check
        nfd_name = unicodedata.normalize("NFD", "Nguyễn Văn A")
        self.assertTrue(_name_present(nfd_name, "Ông Nguyễn Văn A phát biểu."))
        self.assertFalse(_name_present(nfd_name, "Ông Nguyễn Văn An phát biểu."))
        self.assertFalse(_name_present("John Smith", "John Smithson arrived."))
        self.assertTrue(_name_present("John Smith", "Dr. John Smith, PhD arrived."))

        # Non-space-delimited CJK bounded positive control -> no finding
        cjk_pos = self.fixtures["fidelity_cases"]["protected_name_nospace_cjk_bounded_positive"]
        res_cjk_pos = check_fidelity(
            cjk_pos["source"],
            cjk_pos["target"],
            locale=cjk_pos["locale"],
            policy={
                "chunk_id": "ch09c",
                "source_locale": cjk_pos["source_locale"],
                "protected_names": cjk_pos["protected_names"],
            },
        )
        self.assertEqual(res_cjk_pos, [])

        # Non-space-delimited CJK & Thai embedded inside adjacent script chars -> explicit review
        for key, cid, exp in (
            ("protected_name_nospace_cjk_uncertain_boundary", "ch09d", "東京"),
            ("protected_name_nospace_thai_uncertain_boundary", "ch09e", "กรุงเทพ"),
        ):
            case = self.fixtures["fidelity_cases"][key]
            self.assertEqual(_check_protected_name_presence(exp, case["target"]), "uncertain")
            findings = check_fidelity(
                case["source"],
                case["target"],
                locale=case["locale"],
                policy={
                    "chunk_id": cid,
                    "source_locale": case["source_locale"],
                    "protected_names": case["protected_names"],
                },
            )
            _assert_finding_schema(self, findings)
            self.assertTrue(
                any(
                    f["code"] == "FID_SEMANTIC_UNCERTAIN"
                    and f["severity"] == "review"
                    and f["expected"] == exp
                    and f["actual"] == "uncertain-boundary"
                    for f in findings
                ),
                msg=f"Expected uncertain-boundary review for {key}, got {findings}",
            )


class TestQualityChecksManifest(unittest.TestCase):
    def test_baseline_manifest_without_hashes_is_valid(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "output").mkdir()
            (ws / "output" / "ch01.md").write_text("Translated text.\n", encoding="utf-8")
            rows = [
                {
                    "chunk_id": "ch01",
                    "source_location": "book.epub#ch01.xhtml",
                    "word_or_page_range": "100 words",
                    "semantic_unit": "Chapter 1",
                    "dependencies": "",
                    "assigned_to": "coordinator",
                    "status": "done",
                    "output_path": "output/ch01.md",
                    "qa_status": "passed",
                    "notes": "",
                }
            ]
            scan_meta = {
                "version": "1.1.0",
                "scanned_at": "2026-12-24T00:00:00Z",
                "source": "book.epub",
                "source_epub_template": ".source-template.epub",
                "max_words": 1500,
                "total_chunks": 1,
                "total_words": 100,
                "converted_sources": [],
                "chunks": [
                    {
                        "chunk_id": "ch01",
                        "source_file": "book.epub#ch01.xhtml",
                        "source_chunk_path": "source_chunks/ch01.md",
                        "source_words": 100,
                        "source_chars": 500,
                        "source_paragraphs": 3,
                        "source_headings": 1,
                        "source_tables": 0,
                        "epub_href": "ch01.xhtml",
                        "epub_block_start": 0,
                        "epub_block_end": 3,
                    }
                ],
            }
            findings = check_manifest(rows, scan_meta, workspace=ws)
            _assert_finding_schema(self, findings)
            self.assertEqual(findings, [])

    def test_manifest_errors_missing_status_escape_missing_file_and_stale_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "source_chunks").mkdir()
            (ws / "output").mkdir()
            src_f = ws / "source_chunks" / "ch01.md"
            src_f.write_text("modified source\n", encoding="utf-8")
            out_f = ws / "output" / "ch01.md"
            out_f.write_text("translated\n", encoding="utf-8")

            rows = [
                {"chunk_id": "ch01", "status": "done", "output_path": "output/ch01.md"},
                {"chunk_id": "ch02", "status": "in_progress", "output_path": "../../escape.md"},
                {"chunk_id": "ch03", "status": "done", "output_path": "output/missing.md"},
            ]
            scan_meta = {
                "chunks": [
                    {
                        "chunk_id": "ch01",
                        "source_chunk_path": "source_chunks/ch01.md",
                        "source_sha256": "0" * 64,
                    },
                    {"chunk_id": "ch04", "source_chunk_path": "source_chunks/ch04.md"},
                ]
            }
            findings = check_manifest(rows, scan_meta, workspace=ws)
            _assert_finding_schema(self, findings)
            codes = {f["code"] for f in findings}
            self.assertIn("MAN_HASH_STALE", codes)
            self.assertIn("MAN_STATUS_NOT_DONE", codes)
            self.assertIn("MAN_PATH_ESCAPE", codes)
            self.assertIn("MAN_OUTPUT_MISSING", codes)
            self.assertIn("MAN_MISSING_CHUNK", codes)


class TestQualityChecksLedger(unittest.TestCase):
    def _make_37_row(self, **overrides):
        row = {col: "" for col in D_RESEARCH_LEDGER_37_HEADER}
        row["claim_id"] = "C001"
        row["claim"] = "Verified claim"
        row["source_url"] = "https://example.org/spec"
        row["record_type"] = "claim"
        row["source_access_class"] = "standard_public"
        row["subject_class"] = "organization"
        row["purpose_category"] = "general_research"
        row["policy_tier"] = "R0"
        row["data_sensitivity"] = "public"
        row["discovery_disposition"] = "evidence"
        row["reporting_disposition"] = "main_findings"
        row["redaction_class"] = "none"
        row.update(overrides)
        return row

    def test_canonical_37_column_and_valid_record_types(self):
        rows = [
            self._make_37_row(claim_id="C001", record_type="claim", content_hash="a" * 64),
            self._make_37_row(
                claim_id="C002",
                record_type="lead",
                discovery_disposition="lead_only",
                reporting_disposition="non_official_unverified_leads",
            ),
            self._make_37_row(
                claim_id="C003",
                record_type="process",
                discovery_disposition="context_only",
                reporting_disposition="context_only",
                evidence="HTTP 200 OK",
                snapshot_status="intact",
            ),
            self._make_37_row(
                claim_id="C004",
                record_type="blocker",
                discovery_disposition="blocked",
                reporting_disposition="blocked_prohibited_sources",
                notes="status=blocked; robots disallowed",
                robots_status="disallowed",
            ),
            self._make_37_row(claim_id="C005", record_type="", claim="Blank record_type defaults to claim"),
        ]
        # Draft mode passes offline diagnostics cleanly
        draft_findings = validate_ledger(rows, schema_version="3.11", mode="draft")
        _assert_finding_schema(self, draft_findings)
        self.assertEqual(draft_findings, [])

        # Canonical mode without pinned upstream validator MUST fail closed (never claim upstream equivalence)
        canon_findings = validate_ledger(rows, schema_version="3.11", mode="canonical")
        _assert_finding_schema(self, canon_findings)
        self.assertEqual(len(canon_findings), 1)
        self.assertEqual(canon_findings[0]["code"], "LED_UPSTREAM_UNAVAILABLE")
        self.assertEqual(canon_findings[0]["severity"], "error")

    def test_canonical_rejects_sparse_legacy_and_reordered_shapes(self):
        # 1. Draft sparse JSONL rejected in canonical mode
        sparse_jsonl = [{"claim_id": "J1", "evidence": "Sparse draft note"}]
        self.assertEqual(validate_ledger(sparse_jsonl, record_format="jsonl", mode="draft"), [])
        f_jsonl = validate_ledger(sparse_jsonl, record_format="jsonl", mode="canonical")
        _assert_finding_schema(self, f_jsonl)
        self.assertTrue(any(f["code"] == "LED_SCHEMA_INVALID" and f["severity"] == "error" for f in f_jsonl))

        # 2. Legacy 14-column CSV readable in draft (warning), rejected in canonical (error)
        legacy_row = {col: "" for col in D_RESEARCH_LEDGER_37_HEADER[:14]}
        legacy_row["claim_id"] = "L1"
        legacy_row["claim"] = "Legacy claim"
        f_leg_draft = validate_ledger([legacy_row], mode="draft")
        self.assertTrue(any(f["code"] == "LED_SCHEMA_LEGACY" and f["severity"] == "warning" for f in f_leg_draft))
        f_leg_canon = validate_ledger([legacy_row], mode="canonical")
        self.assertTrue(any(f["code"] == "LED_SCHEMA_INVALID" and f["severity"] == "error" for f in f_leg_canon))

        # 3. Reordered 37-column header rejected in canonical mode
        base_row = self._make_37_row(claim_id="R1")
        reordered_keys = list(reversed(D_RESEARCH_LEDGER_37_HEADER))
        reordered_row = {k: base_row[k] for k in reordered_keys}
        f_reord = validate_ledger([reordered_row], mode="canonical")
        _assert_finding_schema(self, f_reord)
        self.assertTrue(any(f["code"] == "LED_SCHEMA_INVALID" and f["severity"] == "error" for f in f_reord))

    def test_rfc3339_retention_parsing_and_policy_consistency(self):
        # Valid RFC3339 timestamps (Z, offset, fractional seconds)
        self.assertIsNotNone(_parse_rfc3339_datetime("2026-03-15T10:30:00Z"))
        self.assertIsNotNone(_parse_rfc3339_datetime("2026-03-15T10:30:00.5+07:00"))
        self.assertIsNotNone(_parse_rfc3339_datetime("2026-03-15T10:30:00.123456-05:00"))
        # Impossible calendar dates, bad offsets, and naive timestamps MUST fail
        self.assertIsNone(_parse_rfc3339_datetime("2026-02-30T10:30:00Z"))
        self.assertIsNone(_parse_rfc3339_datetime("2026-13-01T00:00:00Z"))
        self.assertIsNone(_parse_rfc3339_datetime("2026-03-15T25:00:00Z"))
        self.assertIsNone(_parse_rfc3339_datetime("2026-03-15T10:30:00+25:00"))
        self.assertIsNone(_parse_rfc3339_datetime("2026-03-15T10:30:00"))

        # Synthetic valid R3 organization row within 30-day retention window (no sensitive data)
        valid_r3 = self._make_37_row(
            claim_id="R3_OK",
            policy_tier="R3",
            subject_class="organization",
            purpose_category="due_diligence",
            data_sensitivity="public",
            date_accessed="2026-03-01",
            retention_until="2026-03-20T00:00:00Z",
            authorization_scope_hash="sha256:" + ("a" * 64),
        )
        self.assertEqual(validate_ledger([valid_r3], mode="draft"), [])

        # Invalid calendar date + R3 retention > 30d + derivative social missing lineage_id + RX claim
        bad_rows = [
            self._make_37_row(claim_id="RET_BAD", retention_until="2026-02-30T00:00:00Z"),
            self._make_37_row(
                claim_id="R3_OVER",
                policy_tier="R3",
                subject_class="organization",
                date_accessed="2026-03-01",
                retention_until="2026-04-15T00:00:00Z",
                authorization_scope_hash="sha256:" + ("b" * 64),
            ),
            self._make_37_row(
                claim_id="SOC_DERIV",
                speaker_identity="official",
                speaker_relationship="repost",
                content_origin="repost",
                lineage_id="",
            ),
            self._make_37_row(claim_id="RX_CLAIM", policy_tier="RX", record_type="claim"),
        ]
        findings = validate_ledger(bad_rows, mode="draft")
        _assert_finding_schema(self, findings)
        locs = {f["location"] for f in findings}
        self.assertIn("record:1:retention_until", locs)
        self.assertIn("record:2:retention_until", locs)
        self.assertIn("record:3:lineage_id", locs)
        self.assertIn("record:4:record_type", locs)

    def test_pinned_upstream_delegation_rejects_tampered_and_matches_pinned_if_present(self):
        valid_row = self._make_37_row(claim_id="UP1")
        # Tampered/unpinned validator file MUST fail closed with SHA-256 mismatch
        with tempfile.TemporaryDirectory() as tmp:
            fake_val = Path(tmp) / "evidence_ledger.py"
            fake_val.write_text("# unpinned stub\n", encoding="utf-8")
            findings = validate_ledger([valid_row], mode="canonical", upstream_validator_path=fake_val)
            _assert_finding_schema(self, findings)
            self.assertEqual(len(findings), 1)
            self.assertEqual(findings[0]["code"], "LED_UPSTREAM_UNAVAILABLE")
            self.assertEqual(findings[0]["expected"], D_RESEARCH_UPSTREAM_VALIDATOR_SHA256)

        # If exact pinned upstream v3.11.0 validator is present locally (offline), verify real delegation
        pinned_local = Path("/tmp/b2_dresearch/evidence_ledger.py")
        if pinned_local.is_file() and sys.version_info >= (3, 10):
            self.assertEqual(
                validate_ledger([valid_row], mode="canonical", upstream_validator_path=pinned_local),
                [],
            )
            bad_ret = self._make_37_row(claim_id="UP_BAD", retention_until="2026-02-30T00:00:00Z")
            up_bad = validate_ledger([bad_ret], mode="canonical", upstream_validator_path=pinned_local)
            self.assertTrue(any(f["code"] == "LED_UPSTREAM_REJECTED" and f["severity"] == "error" for f in up_bad))

    def test_draft_incomplete_policy_is_review_not_release_assurance_and_canonical_errors(self):
        incomplete = {col: "" for col in D_RESEARCH_LEDGER_37_HEADER}
        incomplete["claim_id"] = "D001"
        incomplete["evidence"] = "Draft translation research note"
        draft_findings = validate_ledger([incomplete], schema_version="3.11", mode="draft")
        _assert_finding_schema(self, draft_findings)
        self.assertEqual(len(draft_findings), 1)
        self.assertEqual(draft_findings[0]["code"], "LED_POLICY_INCOMPLETE")
        self.assertEqual(draft_findings[0]["severity"], "review")

        canon_findings = validate_ledger([incomplete], schema_version="3.11", mode="canonical")
        _assert_finding_schema(self, canon_findings)
        self.assertTrue(any(f["code"] == "LED_POLICY_INCOMPLETE" and f["severity"] == "error" for f in canon_findings))

    def test_policy_contradictions_and_invalid_enums_rejected(self):
        bad_rows = [
            self._make_37_row(claim_id="B1", record_type="process", reporting_disposition="main_findings"),
            self._make_37_row(claim_id="B2", record_type="claim", discovery_disposition="lead_only"),
            self._make_37_row(
                claim_id="B3",
                policy_tier="R0",
                subject_class="private_person",
                data_sensitivity="personal",
                redaction_class="none",
            ),
            self._make_37_row(claim_id="B4", policy_tier="R9", reporting_disposition="invented_bucket"),
        ]
        findings = validate_ledger(bad_rows, schema_version="3.11", mode="draft")
        _assert_finding_schema(self, findings)
        codes = {f["code"] for f in findings}
        self.assertIn("LED_POLICY_CONTRADICTION", codes)
        self.assertIn("LED_POLICY_INVALID", codes)
        self.assertTrue(all(f["severity"] == "error" for f in findings))

    def test_legacy_prefixes_14_19_22_23_emit_warning(self):
        for n in (14, 19, 22, 23):
            cols = D_RESEARCH_LEDGER_37_HEADER[:n]
            row = {c: "" for c in cols}
            row["claim_id"] = f"L{n}"
            row["claim"] = "Legacy claim"
            findings = validate_ledger([row], schema_version="3.11")
            _assert_finding_schema(self, findings)
            self.assertEqual(len(findings), 1, f"Expected single legacy warning for {n}-col")
            self.assertEqual(findings[0]["code"], "LED_SCHEMA_LEGACY")
            self.assertEqual(findings[0]["severity"], "warning")

    def test_sparse_jsonl_not_confused_with_arbitrary_csv(self):
        sparse = [
            {"claim_id": "J1", "evidence": "Sparse JSONL evidence"},
            {"claim_id": "J2", "claim": "Another", "source_url": "https://example.org", "record_type": "lead"},
        ]
        findings = validate_ledger(sparse, schema_version="3.11")
        _assert_finding_schema(self, findings)
        self.assertEqual(findings, [])

    def test_invalid_schema_dup_id_and_bad_hashes(self):
        # 16-column non-prefix CSV header
        cols16 = D_RESEARCH_LEDGER_37_HEADER[:16]
        r1 = {c: "" for c in cols16}
        r1["claim_id"] = "C1"
        r1["claim"] = "A"
        r1["content_hash"] = "not-a-valid-sha256"
        r2 = dict(r1)
        findings = validate_ledger([r1, r2], schema_version="3.11")
        _assert_finding_schema(self, findings)
        codes = {f["code"] for f in findings}
        self.assertIn("LED_SCHEMA_INVALID", codes)
        self.assertIn("LED_DUP_CLAIM_ID", codes)
        self.assertIn("LED_HASH_INVALID", codes)

    def test_invalid_record_type_rejected(self):
        bad = self._make_37_row(claim_id="C9", record_type="rumor")
        findings = validate_ledger([bad], schema_version="3.11")
        _assert_finding_schema(self, findings)
        self.assertTrue(any(f["code"] == "LED_SCHEMA_INVALID" and f["severity"] == "error" for f in findings))


class TestGlossaryOpsContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixtures = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))

    def test_nfc_merge_conflict_never_auto_approved_or_promoted_and_idempotent(self):
        gcase = self.fixtures["glossary_cases"]
        res = plan_glossary_sync(
            gcase["existing_rows"],
            gcase["proposals"],
            domain="technical",
            policy={"approve_clean": True},
        )
        # Verify exact result keys
        expected_keys = {
            "rows", "added", "updated", "skipped_duplicates", "conflicts",
            "auto_approved", "promotable", "findings", "glossary_sha256", "idempotent",
        }
        self.assertEqual(set(res.keys()), expected_keys)
        _assert_finding_schema(self, res["findings"])

        # NFD proposal merged forbidden_translation + notes into existing "rate limit"
        self.assertEqual(res["added"], 1)  # idempotent
        self.assertEqual(res["updated"], 1)  # rate limit metadata merge
        self.assertEqual(len(res["conflicts"]), 1)
        self.assertEqual(res["conflicts"][0]["term"], "rate limit")

        # Conflicting term MUST NOT enter promotable; proper-name Kaelen also blocked
        promotable_terms = {r["term"] for r in res["promotable"]}
        self.assertNotIn("rate limit", promotable_terms)
        self.assertNotIn("Kaelen", promotable_terms)
        self.assertIn("idempotent", promotable_terms)

        # Clean proposal "idempotent" auto-approved; conflicting term never auto-approved
        auto_terms = {r["term"] for r in res["auto_approved"]}
        self.assertIn("idempotent", auto_terms)
        self.assertNotIn("rate limit", auto_terms)

        # Malformed proposal emitted GLS_MALFORMED
        codes = {f["code"] for f in res["findings"]}
        self.assertIn("GLS_MALFORMED", codes)
        self.assertIn("GLS_CONFLICT", codes)
        self.assertIn("GLS_PROMOTE_BLOCKED", codes)
        self.assertFalse(res["idempotent"])

        # Re-applying non-conflicting valid proposals to merged rows is idempotent
        clean_props = [gcase["proposals"][0], gcase["proposals"][1]]
        res2 = plan_glossary_sync(
            res["rows"],
            clean_props,
            domain="technical",
            policy={"approve_clean": True},
        )
        self.assertTrue(res2["idempotent"])
        self.assertEqual(res2["glossary_sha256"], res["glossary_sha256"])

    def test_prior_approved_preserved_on_conflict_and_open_conflicts_survive_empty_inbox(self):
        existing = [
            {
                "term": "rate limit",
                "preferred_translation": "giới hạn tần suất",
                "forbidden_translation": "",
                "term_class": "technical-term",
                "context": "API",
                "source_location": "ch01",
                "evidence": "official-doc",
                "confidence": "high",
                "status": "approved",
                "notes": "",
            }
        ]
        # Worker tries to self-approve a conflicting translation and a new term
        proposals = [
            {
                "term": "rate limit",
                "preferred_translation": "giới hạn tốc độ",
                "term_class": "technical-term",
                "context": "API",
                "confidence": "high",
                "status": "approved",
            },
            {
                "term": "circuit breaker",
                "preferred_translation": "bộ ngắt mạch",
                "term_class": "technical-term",
                "context": "API",
                "confidence": "high",
                "status": "approved",
            },
        ]
        # Default policy (approve_clean=False): worker status='approved' MUST NOT auto-approve
        res1 = plan_glossary_sync(existing, proposals, domain="technical")
        by_term = {r["term"]: r for r in res1["rows"]}
        self.assertEqual(by_term["rate limit"]["status"], "approved")  # prior approval NOT silently mutated
        self.assertEqual(by_term["circuit breaker"]["status"], "proposed")  # worker cannot self-approve
        self.assertEqual(len(res1["conflicts"]), 1)
        self.assertEqual(res1["promotable"], [])  # conflicted approved term blocked from promotion

        # Cleared inbox with existing_conflicts persisted: conflict stays open and blocks promotion
        res2 = plan_glossary_sync(
            res1["rows"],
            [],
            domain="technical",
            policy={"approve_clean": True, "existing_conflicts": res1["conflicts"]},
        )
        self.assertEqual(len(res2["conflicts"]), 1)
        self.assertNotIn("rate limit", {r["term"] for r in res2["promotable"]})
        self.assertIn("circuit breaker", {r["term"] for r in res2["promotable"]})


class TestPackagingAndValidatorHardening(unittest.TestCase):
    def test_build_adapters_includes_card_b_modules_and_c11_detects_tamper(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "portable"
            r = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "scripts" / "build_adapters.py"),
                    "--platform", "portable",
                    "--dest", str(dest),
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(r.returncode, 0, msg=r.stdout + r.stderr)
            self.assertTrue((dest / "scripts" / "quality_checks.py").is_file())
            self.assertTrue((dest / "scripts" / "glossary_ops.py").is_file())

            # Tamper an installed file and confirm validate_pack.py C11 fails
            target = dest / "scripts" / "quality_checks.py"
            target.write_text(target.read_text(encoding="utf-8") + "\n# tamper\n", encoding="utf-8")
            v = subprocess.run(
                [sys.executable, str(REPO_ROOT / "scripts" / "validate_pack.py"), str(dest)],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(v.returncode, 0)
            self.assertIn("C11", v.stdout)

    def test_rewrite_core_regex_does_not_corrupt_score_or_urls(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("build_adapters", REPO_ROOT / "scripts" / "build_adapters.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        sample = "Keep score/a.md and https://example.com/core/docs untouched, rewrite ../../core/d-transcreate.md."
        out_copy = mod.rewrite_core_paths_for_copy(sample, Path("a.md"))
        self.assertIn("score/a.md", out_copy)
        self.assertIn("https://example.com/core/docs", out_copy)
        self.assertIn("rewrite core/d-transcreate.md", out_copy)

        out_ref = mod.rewrite_core_references(sample, "/shared/core")
        self.assertIn("score/a.md", out_ref)
        self.assertIn("https://example.com/core/docs", out_ref)
        self.assertIn("rewrite /shared/core/d-transcreate.md", out_ref)

    def test_nested_destination_and_alias_transaction(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("build_adapters", REPO_ROOT / "scripts" / "build_adapters.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            stage = root / "stage"
            stage.mkdir()
            (stage / "a.txt").write_text("fixture", encoding="utf-8")
            nested = root / "new-parent" / "new-mid" / "new-dest"
            def fail(_):
                raise ValueError("synthetic validation failure")
            with self.assertRaises(ValueError):
                mod.promote_staging(stage, nested, post_promote_check=fail)
            self.assertFalse((root / "new-parent").exists())
            mod.promote_staging(stage, nested)
            self.assertEqual((nested / "a.txt").read_text(encoding="utf-8"), "fixture")
            real = root / "real-parent"
            real.mkdir()
            alias = root / "alias-parent"
            os.symlink(real, alias, target_is_directory=True)
            alias_dest = alias / "nested" / "install"
            mod.promote_staging(stage, alias_dest)
            self.assertEqual((real / "nested" / "install" / "a.txt").read_text(encoding="utf-8"), "fixture")
            self.assertTrue(alias.is_symlink())
            dest = root / "cli-parent" / "portable"
            res = subprocess.run([sys.executable, str(REPO_ROOT/"scripts"/"build_adapters.py"), "--platform", "portable", "--dest", str(dest), "--force"], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertTrue((dest / ".d-transcreate-manifest.json").is_file())

    def test_promote_staging_rolls_back_on_failure(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("build_adapters", REPO_ROOT / "scripts" / "build_adapters.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as tmp:
            staging = Path(tmp) / "staging"
            dest = (Path(tmp) / "dest").resolve()
            staging.mkdir()
            dest.mkdir()
            (dest / "a.txt").write_text("original-a", encoding="utf-8")
            (staging / "a.txt").write_text("new-a", encoding="utf-8")
            (staging / "b.txt").write_text("new-b", encoding="utf-8")

            orig_copy2 = mod.shutil.copy2
            calls = {"n": 0}
            def flaky_copy2(src, dst, *args, **kwargs):
                if Path(src).name == "b.txt" and Path(dst).parent == dest:
                    raise OSError("simulated disk failure")
                return orig_copy2(src, dst, *args, **kwargs)

            mod.shutil.copy2 = flaky_copy2
            try:
                with self.assertRaises(OSError):
                    mod.promote_staging(staging, dest)
            finally:
                mod.shutil.copy2 = orig_copy2

            # Rollback restored a.txt and did not leave b.txt
            self.assertEqual((dest / "a.txt").read_text(encoding="utf-8"), "original-a")
            self.assertFalse((dest / "b.txt").exists())

    def _snapshot_tree(self, root: Path):
        snap = {}
        for p in sorted(root.rglob("*")):
            rel = str(p.relative_to(root)).replace("\\", "/")
            if p.is_symlink():
                snap[rel] = ("symlink", os.readlink(p), None)
            elif p.is_dir():
                snap[rel] = ("dir", None, None)
            else:
                st = p.stat()
                snap[rel] = ("file", p.read_bytes(), (st.st_mode & 0o777, int(st.st_mtime)))
        return snap

    def test_transactional_copy_reference_symlink_and_post_validation_rollback(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("build_adapters", REPO_ROOT / "scripts" / "build_adapters.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp).resolve()
            old_mod_target = tmp_p / "old-d-research"
            old_mod_target.mkdir()
            (old_mod_target / "SKILL.md").write_text("# old d-research\n", encoding="utf-8")

            new_mod_target = tmp_p / "new-d-research"
            new_mod_target.mkdir()
            (new_mod_target / "SKILL.md").write_text("# new d-research\n", encoding="utf-8")

            dest = tmp_p / "dest"
            dest.mkdir()
            (dest / "notes").mkdir()
            (dest / "notes" / "keep.txt").write_text("user-unrelated-data", encoding="utf-8")
            (dest / ".d-transcreate-manifest.json").write_text('{"prior": true}\n', encoding="utf-8")
            (dest / "modules").mkdir()
            os.symlink(old_mod_target, dest / "modules" / "d-research", target_is_directory=True)

            before_snap = self._snapshot_tree(dest)

            # Case A: Post-promotion validation failure rolls back replaced module symlink, manifest, and staged dirs
            staging = tmp_p / "stage_val_fail"
            staging.mkdir()
            (staging / ".d-transcreate-manifest.json").write_text('{"new": true}\n', encoding="utf-8")
            (staging / "modules" / "d-research").mkdir(parents=True)
            (staging / "modules" / "d-research" / "SKILL.md").write_text("# staged new\n", encoding="utf-8")
            (staging / "newdir").mkdir()
            (staging / "newdir" / "added.txt").write_text("should-be-removed", encoding="utf-8")

            def fail_validate(_d):
                raise mod.PostPromoteValidationError("simulated post-promote validation failure")

            with self.assertRaises(mod.PostPromoteValidationError):
                mod.promote_staging(
                    staging,
                    dest,
                    replace_dirs=(Path("modules") / "d-research",),
                    post_promote_check=fail_validate,
                )
            self.assertEqual(self._snapshot_tree(dest), before_snap)

            # Case B: Symlink mode CLI build succeeds cleanly with --validate-after-build
            sym_dest = tmp_p / "sym_dest"
            sym_res = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "scripts" / "build_adapters.py"),
                    "--platform", "codex",
                    "--dest", str(sym_dest),
                    "--mode", "symlink",
                    "--with-d-research", str(new_mod_target),
                    "--validate-after-build",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(sym_res.returncode, 0, msg=sym_res.stdout + sym_res.stderr)
            self.assertTrue((sym_dest / "modules" / "d-research").is_symlink())
            self.assertTrue((sym_dest / "SKILL.md").is_symlink())

            # Case C: Symlink-mode staging promotion failure rolls back prior dest cleanly
            sym_stage = tmp_p / "sym_stage"
            sym_stage.mkdir()
            os.symlink(new_mod_target, sym_stage / "modules_link", target_is_directory=True)
            (sym_stage / "z_trigger.txt").write_text("boom", encoding="utf-8")

            orig_copy2 = mod.shutil.copy2
            def fail_on_trigger(src, dst, *args, **kwargs):
                if Path(src).name == "z_trigger.txt" and str(dst).startswith(str(dest)):
                    raise OSError("simulated symlink-mode promotion error")
                return orig_copy2(src, dst, *args, **kwargs)

            mod.shutil.copy2 = fail_on_trigger
            try:
                with self.assertRaises(OSError):
                    mod.promote_staging(
                        sym_stage,
                        dest,
                        replace_dirs=(Path("modules") / "d-research",),
                    )
            finally:
                mod.shutil.copy2 = orig_copy2
            self.assertEqual(self._snapshot_tree(dest), before_snap)

            # Case D: Reference strategy copy build with valid relative shared core succeeds
            shared_core_dir = tmp_p / "shared" / "core"
            shutil.copytree(REPO_ROOT / "core", shared_core_dir)
            ref_dest = tmp_p / "ref_dest"
            ref_res = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "scripts" / "build_adapters.py"),
                    "--platform", "codex",
                    "--dest", str(ref_dest),
                    "--mode", "copy",
                    "--core-strategy", "reference",
                    "--shared-core-path", str(shared_core_dir),
                    "--validate-after-build",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(ref_res.returncode, 0, msg=ref_res.stdout + ref_res.stderr)
            self.assertTrue((ref_dest / ".d-transcreate-manifest.json").is_file())

            # Case E: Reference strategy with missing shared core fails post-promote validation AND rolls back dest
            ref_fail = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "scripts" / "build_adapters.py"),
                    "--platform", "codex",
                    "--dest", str(dest),
                    "--mode", "copy",
                    "--core-strategy", "reference",
                    "--shared-core-path", "../nonexistent/core",
                    "--force",
                    "--validate-after-build",
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(ref_fail.returncode, 0)
            self.assertEqual(self._snapshot_tree(dest), before_snap)

    def test_incomplete_rollback_preserves_backup_and_non_dir_dest_fails_closed(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("build_adapters", REPO_ROOT / "scripts" / "build_adapters.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp).resolve()
            not_a_dir = tmp_p / "regular_file.txt"
            not_a_dir.write_text("do-not-touch", encoding="utf-8")
            res = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "scripts" / "build_adapters.py"),
                    "--platform", "codex",
                    "--dest", str(not_a_dir),
                    "--force",
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertEqual(not_a_dir.read_text(encoding="utf-8"), "do-not-touch")

            staging = tmp_p / "stage"
            dest = tmp_p / "dest"
            staging.mkdir()
            dest.mkdir()
            (dest / "a.txt").write_text("precious-original", encoding="utf-8")
            (staging / "a.txt").write_text("new-a", encoding="utf-8")
            (staging / "b.txt").write_text("new-b", encoding="utf-8")

            orig_copy2 = mod.shutil.copy2
            def fail_write_and_restore(src, dst, *args, **kwargs):
                if Path(src).name == "b.txt" and Path(dst).parent == dest:
                    raise OSError("simulated promotion error")
                if "dtc-rollback-" in str(src) and Path(dst) == dest / "a.txt":
                    raise OSError("simulated rollback restore error")
                return orig_copy2(src, dst, *args, **kwargs)

            mod.shutil.copy2 = fail_write_and_restore
            preserved_bk = None
            try:
                with self.assertRaises(mod.RollbackIncompleteError) as ctx:
                    mod.promote_staging(staging, dest)
                preserved_bk = ctx.exception.backup_dir
                self.assertTrue(preserved_bk.is_dir())
                self.assertIn("RECOVERY: Incomplete rollback", str(ctx.exception))
                self.assertEqual((preserved_bk / "files" / "a.txt").read_text(encoding="utf-8"), "precious-original")
            finally:
                mod.shutil.copy2 = orig_copy2
                if preserved_bk and preserved_bk.exists():
                    shutil.rmtree(preserved_bk, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
