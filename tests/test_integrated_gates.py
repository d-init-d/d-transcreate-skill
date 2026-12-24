"""Regression tests for the two integrated implementation cards (synthetic data only)."""
import csv
import json
import tempfile
import unittest
from pathlib import Path

from test_engine_integrity import run_cli, read_manifest, write_manifest, synthetic_review_signoff


class IntegratedGates(unittest.TestCase):
    def workspace(self, directory):
        root = Path(directory)
        source = root / "chapter.md"
        source.write_text("# A chapter\n\nThe battery delivers 140 W and remains stable throughout the test.\n", encoding="utf-8")
        ws = root / "ws"
        run_cli("init", "--source", source, "--source-lang", "en", "--target-lang", "vi", "--workspace", ws)
        run_cli("scan", "--source", source, "--workspace", ws)
        return ws

    def test_review_bound_to_exact_source_and_target_and_merge_cannot_skip(self):
        with tempfile.TemporaryDirectory() as temp:
            ws = self.workspace(temp)
            header, rows = read_manifest(ws)
            self.assertEqual(len(rows), 1)
            row = rows[0]
            src = ws / "source_chunks" / (row["chunk_id"] + ".md")
            out = ws / row["output_path"]
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(src.read_bytes())
            row["status"] = "done"
            row["qa_status"] = "passed"
            write_manifest(ws, header, rows)
            merged = ws / "merged.md"
            merged.write_text("sentinel", encoding="utf-8")
            self.assertNotEqual(run_cli("merge", "--workspace", ws, "--no-verify", "--out", merged, check=False).returncode, 0)
            self.assertEqual(merged.read_text(encoding="utf-8"), "sentinel")
            signoff = synthetic_review_signoff(ws)
            run_cli("merge", "--workspace", ws, "--review-signoff", signoff, "--out", merged)
            good = merged.read_bytes()
            # Same prose, changed bytes: signoff must be stale.
            out.write_bytes(out.read_bytes() + b"\n")
            self.assertNotEqual(run_cli("merge", "--workspace", ws, "--review-signoff", signoff, "--no-verify", "--out", merged, check=False).returncode, 0)
            self.assertEqual(merged.read_bytes(), good)
            out.write_text("# Chuong\n\nPin cung cấp 140 A và ổn định trong suốt bài kiểm tra.\n", encoding="utf-8")
            bad = run_cli("verify", "--workspace", ws, "--json", check=False)
            self.assertNotEqual(bad.returncode, 0)
            self.assertTrue(any(f["code"] == "FID_NUM_MISMATCH" for f in json.loads(bad.stdout)["qa_findings"]))
            src.write_bytes(src.read_bytes() + b"\n")
            self.assertNotEqual(run_cli("merge", "--workspace", ws, "--no-verify", "--out", merged, check=False).returncode, 0)

    def test_conflicts_survive_cleared_inbox_and_worker_cannot_approve(self):
        with tempfile.TemporaryDirectory() as temp:
            ws = self.workspace(temp)
            inbox = ws / "glossary-inbox.jsonl"
            memory = Path(temp) / "memory.csv"
            proposals = [{"term": "test-token", "preferred_translation": "first", "confidence": "high", "status": "approved"}]
            inbox.write_text(json.dumps(proposals[0]) + "\n", encoding="utf-8")
            run_cli("sync-glossary", "--workspace", ws, "--memory", memory, "--promote")
            with (ws / "glossary.csv").open(encoding="utf-8", newline="") as f:
                row = next(r for r in csv.DictReader(f) if r["term"] == "test-token")
            self.assertEqual(row["status"], "proposed")
            proposals.append({**proposals[0], "preferred_translation": "second"})
            inbox.write_text("\n".join(json.dumps(p) for p in proposals) + "\n", encoding="utf-8")
            run_cli("sync-glossary", "--workspace", ws, "--memory", memory, "--approve-clean", "--promote")
            conflict = ws / "glossary-conflicts.jsonl"
            first = conflict.read_bytes()
            inbox.write_text("", encoding="utf-8")
            run_cli("sync-glossary", "--workspace", ws, "--memory", memory, "--approve-clean", "--promote")
            self.assertEqual(conflict.read_bytes(), first)
            with (ws / "glossary.csv").open(encoding="utf-8", newline="") as f:
                self.assertEqual(next(r for r in csv.DictReader(f) if r["term"] == "test-token")["status"], "needs-review")
            if memory.exists():
                self.assertNotIn("test-token", memory.read_text(encoding="utf-8"))

    def test_ledger_no_fabrication_repeat_no_write_malformed_fails_without_changes(self):
        with tempfile.TemporaryDirectory() as temp:
            ws = self.workspace(temp)
            jsonl = ws / "evidence-ledger.jsonl"
            ledger = ws / "evidence-ledger.csv"
            row = {"claim_id": "C001", "evidence": "synthetic evidence"}
            jsonl.write_text(json.dumps(row) + "\n", encoding="utf-8")
            run_cli("sync-glossary", "--workspace", ws)
            with ledger.open(encoding="utf-8", newline="") as f:
                got = list(csv.DictReader(f))[0]
            self.assertEqual(got["claim_id"], "C001")
            for key in ("claim", "source_access_class", "policy_tier", "content_hash", "data_sensitivity"):
                self.assertEqual(got[key], "")
            before = (ledger.read_bytes(), jsonl.read_bytes(), (ws / "glossary.csv").read_bytes())
            run_cli("sync-glossary", "--workspace", ws)
            self.assertEqual(before, (ledger.read_bytes(), jsonl.read_bytes(), (ws / "glossary.csv").read_bytes()))
            jsonl.write_text("{malformed\n", encoding="utf-8")
            self.assertNotEqual(run_cli("sync-glossary", "--workspace", ws, check=False).returncode, 0)
            self.assertEqual(ledger.read_bytes(), before[0])
            self.assertEqual((ws / "glossary.csv").read_bytes(), before[2])
