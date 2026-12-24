#!/usr/bin/env python3
"""
Offline contract test suite for Card B pure interfaces and packaging invariants.
Python 3.8+ standard library only; zero network calls; synthetic fixtures only.
"""

import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
FIXTURE_PATH = REPO_ROOT / "tests" / "fixtures" / "quality" / "synthetic_cases.json"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from quality_checks import (  # noqa: E402
    D_RESEARCH_LEDGER_37_HEADER,
    FINDING_KEYS,
    VALID_SEVERITIES,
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
        row["record_type"] = "claim"
        row.update(overrides)
        return row

    def test_canonical_37_column_and_valid_record_types(self):
        rows = [
            self._make_37_row(claim_id="C001", record_type="claim", content_hash="a" * 64),
            self._make_37_row(claim_id="C002", record_type="lead", claim=""),
            self._make_37_row(claim_id="C003", record_type="process", claim=""),
            self._make_37_row(claim_id="C004", record_type="blocker", claim=""),
            self._make_37_row(claim_id="C005", record_type="", claim="Blank record_type defaults to claim"),
        ]
        findings = validate_ledger(rows, schema_version="3.11")
        _assert_finding_schema(self, findings)
        self.assertEqual(findings, [])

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


if __name__ == "__main__":
    unittest.main()
