#!/usr/bin/env python3
"""Targeted engine-integrity tests for CARD A (scripts/book_ops.py).

Python 3.8+ standard library only. Uses harmless synthetic fixtures and temporary
directories exclusively; does not modify repository files or access the network.
"""

import csv
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
BOOK_OPS = REPO_ROOT / "scripts" / "book_ops.py"
FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures" / "engine"
PYTHON = sys.executable

sys.path.insert(0, str(REPO_ROOT / "scripts"))
import book_ops  # noqa: E402


def run_cli(*args, check=True):
    return subprocess.run(
        [PYTHON, str(BOOK_OPS), *[str(a) for a in args]],
        cwd=REPO_ROOT,
        text=True,
        capture_output=True,
        check=check,
        encoding="utf-8",
    )


def synthetic_review_signoff(workspace):
    """Fixtures deliberately copy source text to exercise structural checks, not translation."""
    result = run_cli("verify", "--workspace", workspace, "--json", check=False)
    data = json.loads(result.stdout)
    assert data["reviews"] and all(e["check"] == "review-required" for e in data["errors"])
    receipt = [{**{k: review[k] for k in ("chunk_id", "source_sha256", "target_sha256", "finding_sha256")},
                "decision": "accepted", "reviewer": "synthetic-test-fixture", "reason": "Deliberate unchanged structure fixture"}
               for review in data["reviews"]]
    path = workspace / "synthetic-review.json"
    path.write_text(json.dumps(receipt), encoding="utf-8")
    return path.name


def build_minimal_pdf(pages_lines):
    def _esc(s):
        return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    objects = []
    page_ids = [4 + i * 2 for i in range(len(pages_lines))]
    objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    kids = " ".join(f"{pid} 0 R" for pid in page_ids).encode("ascii")
    objects.append(b"<< /Type /Pages /Kids [ " + kids + f" ] /Count {len(page_ids)} >>".encode("ascii"))
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    for idx, lines in enumerate(pages_lines):
        p_id = page_ids[idx]
        c_id = p_id + 1
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {c_id} 0 R >>".encode("ascii")
        )
        cmds = ["BT", "/F1 12 Tf", "72 720 Td", "16 TL"]
        for ln in lines:
            cmds.append(f"({_esc(ln)}) Tj T*")
        cmds.append("ET")
        sb = "\n".join(cmds).encode("latin-1")
        objects.append(f"<< /Length {len(sb)} >>\nstream\n".encode("ascii") + sb + b"\nendstream")

    out = bytearray(b"%PDF-1.4\n")
    offs = [0]
    for num, body in enumerate(objects, 1):
        offs.append(len(out))
        out.extend(f"{num} 0 obj\n".encode("ascii"))
        out.extend(body)
        out.extend(b"\nendobj\n")
    xp = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offs[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xp}\n%%EOF\n".encode("ascii")
    )
    return bytes(out)


def build_complex_epub(epub_path: Path, *, ch1_body: str = None, nav_extra: str = ""):
    if ch1_body is None:
        ch1_body = (
            '  <section class="chapter-wrap" epub:type="chapter">\n'
            '    <h1 id="s1" class="ch-title">Section One: Harbor</h1>\n'
            '    <p id="p1">Intro text <a id="inline-anchor"></a>before footnote '
            '<a id="fnref1" href="notes.xhtml#fn1" epub:type="noteref"><sup>1</sup></a> end.</p>\n'
            '    <div class="callout">Direct parent BEFORE nested block.'
            '<p class="nested">Nested child paragraph.</p>'
            'Direct parent AFTER nested block.</div>\n'
            '    <pre class="code-box"><code>def keep_me():\n    return 42</code></pre>\n'
            '    <h2 id="s2" class="subhead">Section Two: Ledger</h2>\n'
            '    <p id="p2">Look at <img src="images/fig1.png" class="inline-fig" alt="diagram"/> figure 123.</p>\n'
            '    <table class="grid"><tr><th>Item</th><td>Brass Compass</td></tr></table>\n'
            '  </section>\n'
        )
    container_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
        '  <rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>\n'
        '</container>\n'
    )
    opf_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="bookid" version="3.0">\n'
        '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n'
        '    <dc:identifier id="bookid">urn:uuid:12345678-1111-2222-3333-444455556666</dc:identifier>\n'
        '    <dc:title>Engine Test Book</dc:title>\n'
        '    <dc:language>en</dc:language>\n'
        '  </metadata>\n'
        '  <manifest>\n'
        '    <item id="css" href="styles/main.css" media-type="text/css"/>\n'
        '    <item id="fig1" href="images/fig1.png" media-type="image/png"/>\n'
        '    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>\n'
        '    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>\n'
        '    <item id="ch1" href="ch1.xhtml" media-type="application/xhtml+xml"/>\n'
        '    <item id="notes" href="notes.xhtml" media-type="application/xhtml+xml"/>\n'
        '  </manifest>\n'
        '  <spine toc="ncx">\n'
        '    <itemref idref="ch1"/>\n'
        '    <itemref idref="notes"/>\n'
        '  </spine>\n'
        '</package>\n'
    )
    ncx_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">\n'
        '  <head><meta name="dtb:uid" content="urn:uuid:12345678"/></head>\n'
        '  <docTitle><text>Engine Test Book</text></docTitle>\n'
        '  <navMap>\n'
        '    <navPoint id="np1" playOrder="1"><navLabel><text>Section One: Harbor</text></navLabel><content src="ch1.xhtml#s1"/></navPoint>\n'
        '    <navPoint id="np2" playOrder="2"><navLabel><text>Section Two: Ledger</text></navLabel><content src="ch1.xhtml#s2"/></navPoint>\n'
        '    <navPoint id="np3" playOrder="3"><navLabel><text>Notes</text></navLabel><content src="notes.xhtml"/></navPoint>\n'
        '  </navMap>\n'
        '</ncx>\n'
    )
    nav_xhtml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">\n'
        '<head><title>TOC</title></head>\n'
        '<body>\n'
        '  <nav epub:type="toc"><ol>\n'
        '    <li><a href="ch1.xhtml#s1">Section One: Harbor</a></li>\n'
        '    <li><a href="ch1.xhtml#s2">Section Two: Ledger</a></li>\n'
        '    <li><a href="notes.xhtml">Notes</a></li>\n'
        f'{nav_extra}'
        '  </ol></nav>\n'
        '</body>\n'
        '</html>\n'
    )
    ch1_xhtml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">\n'
        '<head><title>Chapter One</title><link rel="stylesheet" href="styles/main.css"/></head>\n'
        f'<body>\n{ch1_body}</body>\n</html>\n'
    )
    notes_xhtml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">\n'
        '<head><title>Notes</title></head>\n'
        '<body><aside id="fn1" epub:type="footnote"><p>Footnote text describing the harbor seal record.</p></aside></body>\n'
        '</html>\n'
    )
    fake_png = b"\x89PNG\r\n\x1a\nSYNTHETIC"
    with zipfile.ZipFile(epub_path, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml", container_xml)
        zf.writestr("OEBPS/content.opf", opf_xml)
        zf.writestr("OEBPS/toc.ncx", ncx_xml)
        zf.writestr("OEBPS/nav.xhtml", nav_xhtml)
        zf.writestr("OEBPS/styles/main.css", "body { font-family: serif; }\n")
        zf.writestr("OEBPS/images/fig1.png", fake_png)
        zf.writestr("OEBPS/ch1.xhtml", ch1_xhtml)
        zf.writestr("OEBPS/notes.xhtml", notes_xhtml)
    return fake_png


def read_manifest(ws: Path):
    with (ws / "chunk-manifest.csv").open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        return list(reader.fieldnames), list(reader)


def write_manifest(ws: Path, fieldnames, rows):
    with (ws / "chunk-manifest.csv").open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


class EngineIntegrityTests(unittest.TestCase):
    # ------------------------------------------------------------------
    # Pillar 1: Unique Chunk IDs & Bidirectional Manifest/Meta Integrity
    # ------------------------------------------------------------------
    def test_duplicate_basename_chapters_get_unique_path_qualified_ids(self):
        src_dir = FIXTURES_DIR / "collision"
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            run_cli("init", "--source", src_dir, "--target-lang", "vi", "--workspace", ws)
            res = run_cli("scan", "--source", src_dir, "--workspace", ws, "--json")
            data = json.loads(res.stdout)
            ids = data["chunk_ids"]
            self.assertEqual(len(ids), 2)
            self.assertEqual(len({cid.lower() for cid in ids}), 2)
            self.assertIn("part-a-chapter", ids)
            self.assertIn("part-b-chapter", ids)

            # Re-ordering/adding a sibling directory does not shift existing chunk IDs
            src_copy = Path(tmp) / "src_copy"
            shutil.copytree(src_dir, src_copy)
            (src_copy / "part-0").mkdir()
            (src_copy / "part-0" / "chapter.md").write_text("# Zero\n\nInserted earlier.\n", encoding="utf-8")
            ws2 = Path(tmp) / "ws2"
            run_cli("init", "--source", src_copy, "--target-lang", "vi", "--workspace", ws2)
            data2 = json.loads(run_cli("scan", "--source", src_copy, "--workspace", ws2, "--json").stdout)
            self.assertIn("part-a-chapter", data2["chunk_ids"])
            self.assertIn("part-b-chapter", data2["chunk_ids"])
            self.assertIn("part-0-chapter", data2["chunk_ids"])

    def test_slug_collision_disambiguated_deterministically(self):
        src_dir = FIXTURES_DIR / "slug_collision"
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            run_cli("init", "--source", src_dir, "--target-lang", "vi", "--workspace", ws)
            data = json.loads(run_cli("scan", "--source", src_dir, "--workspace", ws, "--json").stdout)
            ids = data["chunk_ids"]
            self.assertEqual(len(ids), 2)
            self.assertEqual(len({cid.lower() for cid in ids}), 2)
            self.assertEqual(len(data["id_collisions_resolved"]), 1)

            # Re-running scan keeps exact same deterministic IDs
            data_repeat = json.loads(run_cli("scan", "--source", src_dir, "--workspace", ws, "--json").stdout)
            self.assertEqual(data_repeat["chunk_ids"], ids)

    def test_bidirectional_manifest_meta_validation_fails_closed(self):
        src_dir = FIXTURES_DIR / "collision"
        with tempfile.TemporaryDirectory() as tmp:
            base_ws = Path(tmp) / "base"
            run_cli("init", "--source", src_dir, "--target-lang", "vi", "--workspace", base_ws)
            run_cli("scan", "--source", src_dir, "--workspace", base_ws)
            fn, rows = read_manifest(base_ws)
            for row in rows:
                src_txt = (base_ws / "source_chunks" / f"{row['chunk_id']}.md").read_text(encoding="utf-8")
                out_f = base_ws / row["output_path"]
                out_f.parent.mkdir(parents=True, exist_ok=True)
                out_f.write_text(src_txt, encoding="utf-8")
                row["status"] = "done"
            write_manifest(base_ws, fn, rows)
            receipt = synthetic_review_signoff(base_ws)
            self.assertEqual(run_cli("verify", "--workspace", base_ws, "--review-signoff", receipt, check=False).returncode, 0)

            def _clone_ws(name):
                dst = Path(tmp) / name
                shutil.copytree(base_ws, dst)
                return dst

            # 1. Extra manifest row missing from scan_meta
            ws_extra = _clone_ws("extra")
            extra_row = dict(rows[0], chunk_id="ghost-99", output_path="output/ghost-99.md")
            write_manifest(ws_extra, fn, rows + [extra_row])
            self.assertNotEqual(run_cli("verify", "--workspace", ws_extra, check=False).returncode, 0)
            self.assertNotEqual(run_cli("merge", "--workspace", ws_extra, "--no-verify", "--out", ws_extra / "m.md", check=False).returncode, 0)

            # 2. Missing manifest row present in scan_meta
            ws_miss = _clone_ws("miss")
            write_manifest(ws_miss, fn, rows[:1])
            self.assertNotEqual(run_cli("verify", "--workspace", ws_miss, check=False).returncode, 0)
            self.assertNotEqual(run_cli("merge", "--workspace", ws_miss, "--no-verify", "--out", ws_miss / "m.md", check=False).returncode, 0)

            # 3. Duplicate chunk_id (case-insensitive)
            ws_dup = _clone_ws("dup")
            dup_row = dict(rows[0], chunk_id=rows[0]["chunk_id"].upper(), output_path="output/alt.md")
            write_manifest(ws_dup, fn, [rows[0], dup_row])
            self.assertNotEqual(run_cli("verify", "--workspace", ws_dup, check=False).returncode, 0)

            # 4. Duplicate output_path across chunks
            ws_dup_out = _clone_ws("dup_out")
            rows_do = [dict(rows[0]), dict(rows[1], output_path=rows[0]["output_path"])]
            write_manifest(ws_dup_out, fn, rows_do)
            self.assertNotEqual(run_cli("verify", "--workspace", ws_dup_out, check=False).returncode, 0)

            # 5. Reordered manifest rows relative to scan_meta
            ws_order = _clone_ws("order")
            write_manifest(ws_order, fn, list(reversed(rows)))
            self.assertNotEqual(run_cli("verify", "--workspace", ws_order, check=False).returncode, 0)

            # 6. Missing legacy header column
            ws_hdr = _clone_ws("hdr")
            write_manifest(ws_hdr, [c for c in fn if c != "qa_status"], [{k: v for k, v in r.items() if k != "qa_status"} for r in rows])
            self.assertNotEqual(run_cli("verify", "--workspace", ws_hdr, check=False).returncode, 0)

            # 7. total_chunks mismatch in scan_meta
            ws_tc = _clone_ws("total_chunks")
            meta_p = ws_tc / ".book-scan-meta.json"
            meta = json.loads(meta_p.read_text(encoding="utf-8"))
            meta["total_chunks"] = 99
            meta_p.write_text(json.dumps(meta), encoding="utf-8")
            self.assertNotEqual(run_cli("verify", "--workspace", ws_tc, check=False).returncode, 0)

    def test_overlapping_epub_block_ranges_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            epub = t / "src.epub"
            build_complex_epub(epub)
            ws = t / "ws"
            run_cli("init", "--source", epub, "--target-lang", "vi", "--workspace", ws)
            run_cli("scan", "--source", epub, "--workspace", ws, "--max-words", "1000")
            meta_p = ws / ".book-scan-meta.json"
            meta = json.loads(meta_p.read_text(encoding="utf-8"))
            c0 = dict(meta["chunks"][0])
            c1 = dict(c0, chunk_id="overlap-01", epub_block_start=0, epub_block_end=2)
            meta["chunks"].append(c1)
            meta["total_chunks"] = len(meta["chunks"])
            meta_p.write_text(json.dumps(meta), encoding="utf-8")
            fn, rows = read_manifest(ws)
            rows.append(dict(rows[0], chunk_id="overlap-01", output_path="output/overlap-01.md"))
            write_manifest(ws, fn, rows)
            self.assertNotEqual(run_cli("verify", "--workspace", ws, check=False).returncode, 0)

    # ------------------------------------------------------------------
    # Pillar 2: EPUB Fidelity, Strict Anchors & Reopen Validation
    # ------------------------------------------------------------------
    def test_epub_mixed_content_pre_inline_id_img_footnote_table_and_fragment_toc(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            src_epub = t / "complex.epub"
            fake_png = build_complex_epub(src_epub)
            ws = t / "ws"
            run_cli("init", "--source", src_epub, "--target-lang", "vi", "--workspace", ws)
            run_cli("scan", "--source", src_epub, "--workspace", ws, "--max-words", "1000")

            fn, rows = read_manifest(ws)
            self.assertEqual(len(rows), 2)
            ch1_src = (ws / "source_chunks" / f"{rows[0]['chunk_id']}.md").read_text(encoding="utf-8")
            self.assertIn("Direct parent BEFORE nested block.", ch1_src)
            self.assertIn("Nested child paragraph.", ch1_src)
            self.assertIn("Direct parent AFTER nested block.", ch1_src)
            self.assertIn("def keep_me():", ch1_src)
            self.assertIn("![diagram](images/fig1.png)", ch1_src)
            self.assertIn("[1](notes.xhtml#fn1)", ch1_src)

            # Confirm exact anchor layout from extraction
            ch1_anchors = book_ops._inspect_anchor_lines(ch1_src)["indices"]
            self.assertEqual(ch1_anchors, list(range(len(ch1_anchors))))

            # Translate ch1 while splitting @b1 into two dialogue lines and moving footnote to line 2
            ch1_trans = (
                "<!-- @b0 -->\n# Phần Một: Bến Cảng\n\n"
                "<!-- @b1 -->\n— Câu mở đầu có neo nội tuyến.\n\n"
                "— Trước chú thích cuối trang [1](notes.xhtml#fn1) kết thúc.\n\n"
                "<!-- @b2 -->\nVăn bản cha TRƯỚC khối lồng.\n\n"
                "<!-- @b3 -->\nĐoạn con lồng nhau.\n\n"
                "<!-- @b4 -->\nVăn bản cha SAU khối lồng.\n\n"
                "<!-- @b5 -->\n```\ndef keep_me():\n    return 42\n```\n\n"
                "<!-- @b6 -->\n## Phần Hai: Sổ Cái\n\n"
                "<!-- @b7 -->\nXem hình ![sơ đồ kỹ thuật](images/fig1.png) số liệu 123.\n\n"
                "<!-- @b8 -->\nVật phẩm\n\n"
                "<!-- @b9 -->\nLa bàn bằng đồng\n"
            )
            notes_trans = "<!-- @b0 -->\nChú thích cuối trang mô tả hồ sơ dấu bến cảng.\n"

            (ws / rows[0]["output_path"]).write_text(ch1_trans, encoding="utf-8")
            (ws / rows[1]["output_path"]).write_text(notes_trans, encoding="utf-8")
            for r in rows:
                r["status"] = "done"
                r["qa_status"] = "passed"
            write_manifest(ws, fn, rows)

            v_res = run_cli("verify", "--workspace", ws, "--strict", "--json")
            self.assertTrue(json.loads(v_res.stdout)["passed"])

            out_epub = ws / "translated.epub"
            m_res = run_cli("merge", "--workspace", ws, "--out", out_epub, "--json")
            m_data = json.loads(m_res.stdout)
            self.assertTrue(m_data["merged"])
            self.assertTrue(m_data["epub_layout_preserved"])

            # Reopen and verify every structural/fidelity invariant
            with zipfile.ZipFile(out_epub, "r") as zf:
                self.assertIsNone(zf.testzip())
                self.assertEqual(zf.infolist()[0].filename, "mimetype")
                self.assertEqual(zf.infolist()[0].compress_type, zipfile.ZIP_STORED)
                self.assertEqual(zf.read("mimetype"), b"application/epub+zip")
                self.assertEqual(zf.read("OEBPS/images/fig1.png"), fake_png)

                ch1_out = zf.read("OEBPS/ch1.xhtml").decode("utf-8")
                ET.fromstring(ch1_out)
                self.assertNotIn("<!-- @b", ch1_out)
                self.assertIn("Văn bản cha TRƯỚC khối lồng.", ch1_out)
                self.assertIn("Đoạn con lồng nhau.", ch1_out)
                self.assertIn("Văn bản cha SAU khối lồng.", ch1_out)
                self.assertIn('id="inline-anchor"', ch1_out)
                self.assertIn('id="fnref1"', ch1_out)
                self.assertIn('epub:type="noteref"', ch1_out)
                self.assertIn('alt="sơ đồ kỹ thuật"', ch1_out)
                self.assertIn('class="inline-fig"', ch1_out)
                self.assertIn("def keep_me():", ch1_out)
                self.assertIn("return 42", ch1_out)
                self.assertIn("<th>Vật phẩm</th><td>La bàn bằng đồng</td>", ch1_out)
                self.assertEqual(ch1_out.count('id="p1"'), 1)

                nav_out = zf.read("OEBPS/nav.xhtml").decode("utf-8")
                ncx_out = zf.read("OEBPS/toc.ncx").decode("utf-8")
                ET.fromstring(nav_out)
                ET.fromstring(ncx_out)
                # Fragment labels stay DISTINCT (never both overwritten to Section One)
                self.assertIn('href="ch1.xhtml#s1">Phần Một: Bến Cảng</a>', nav_out)
                self.assertIn('href="ch1.xhtml#s2">Phần Hai: Sổ Cái</a>', nav_out)
                self.assertIn("<text>Phần Một: Bến Cảng</text>", ncx_out)
                self.assertIn("<text>Phần Hai: Sổ Cái</text>", ncx_out)

    def test_epub_bad_anchors_fail_closed_and_preserve_existing_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            src_epub = t / "anchors.epub"
            build_complex_epub(src_epub)
            ws = t / "ws"
            run_cli("init", "--source", src_epub, "--target-lang", "vi", "--workspace", ws)
            run_cli("scan", "--source", src_epub, "--workspace", ws, "--max-words", "1000")
            fn, rows = read_manifest(ws)

            ch1_good = (
                "<!-- @b0 -->\n# Phần Một\n\n"
                "<!-- @b1 -->\nMở đầu [1](notes.xhtml#fn1) kết.\n\n"
                "<!-- @b2 -->\nCha trước.\n\n"
                "<!-- @b3 -->\nCon.\n\n"
                "<!-- @b4 -->\nCha sau.\n\n"
                "<!-- @b5 -->\n```\ndef keep_me():\n    return 42\n```\n\n"
                "<!-- @b6 -->\n## Phần Hai\n\n"
                "<!-- @b7 -->\nHình ![sơ đồ](images/fig1.png) 123.\n\n"
                "<!-- @b8 -->\nVật phẩm\n\n"
                "<!-- @b9 -->\nLa bàn\n"
            )
            (ws / rows[1]["output_path"]).write_text("<!-- @b0 -->\nChú thích đầy đủ.\n", encoding="utf-8")
            for r in rows:
                r["status"] = "done"
            write_manifest(ws, fn, rows)

            # Seed existing output EPUB to verify failed merges leave it intact
            out_epub = ws / "existing.epub"
            sentinel = b"SENTINEL-PREVIOUS-EPUB"
            out_epub.write_bytes(sentinel)

            bad_cases = {
                "missing_b7": ch1_good.replace("<!-- @b7 -->\nHình ![sơ đồ](images/fig1.png) 123.\n\n", ""),
                "duplicate_b2": ch1_good.replace("<!-- @b3 -->", "<!-- @b2 -->"),
                "malformed_tag": ch1_good.replace("<!-- @b4 -->", "<!-- @b4 extra -->"),
                "unclosed_tag": ch1_good.replace("<!-- @b4 -->", "<!-- @b4"),
                "out_of_order": ch1_good.replace("<!-- @b2 -->\nCha trước.\n\n<!-- @b3 -->\nCon.", "<!-- @b3 -->\nCon.\n\n<!-- @b2 -->\nCha trước."),
                "out_of_range": ch1_good + "\n<!-- @b99 -->\nThừa.\n",
                "empty_segment": ch1_good.replace("<!-- @b4 -->\nCha sau.\n\n", "<!-- @b4 -->\n\n"),
                "unanchored_drop": "# Phần Một\n\nMở đầu [1](notes.xhtml#fn1) kết.\n\nHình ![sơ đồ](images/fig1.png) 123.\n",
            }

            for label, payload in bad_cases.items():
                with self.subTest(case=label):
                    (ws / rows[0]["output_path"]).write_text(payload, encoding="utf-8")
                    v_res = run_cli("verify", "--workspace", ws, check=False)
                    self.assertNotEqual(v_res.returncode, 0, f"verify must fail for {label}")
                    m_res = run_cli("merge", "--workspace", ws, "--no-verify", "--out", out_epub, check=False)
                    self.assertNotEqual(m_res.returncode, 0, f"merge must fail closed for {label}")
                    self.assertEqual(out_epub.read_bytes(), sentinel, f"existing output modified on failure ({label})")

    def test_malformed_xhtml_rejected_on_scan(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            bad_epub = t / "malformed.epub"
            build_complex_epub(bad_epub, ch1_body="<div class='x'><p>Unclosed paragraph</div>\n")
            ws = t / "ws"
            run_cli("init", "--source", bad_epub, "--target-lang", "vi", "--workspace", ws)
            res = run_cli("scan", "--source", bad_epub, "--workspace", ws, check=False)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("Malformed XHTML", res.stderr)

    def test_epub_validator_rejects_broken_fragment_and_lost_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            src_epub = t / "orig.epub"
            build_complex_epub(src_epub)

            # Tamper a copy to drop id="s2"
            broken = t / "broken.epub"
            with zipfile.ZipFile(src_epub, "r") as zin, zipfile.ZipFile(broken, "w") as zout:
                for item in zin.infolist():
                    data = zin.read(item.filename)
                    if item.filename == "OEBPS/ch1.xhtml":
                        data = data.replace(b'id="s2"', b"")
                    ct = zipfile.ZIP_STORED if item.filename == "mimetype" else zipfile.ZIP_DEFLATED
                    zout.writestr(item.filename, data, compress_type=ct)

            with self.assertRaises(ValueError):
                book_ops._validate_epub_archive_integrity(
                    broken,
                    template_epub=src_epub,
                    modified_hrefs=["OEBPS/ch1.xhtml"],
                )

    # ------------------------------------------------------------------
    # Pillar 3: PDF Body Numbers & Explicit Fallback Uncertainty
    # ------------------------------------------------------------------
    def test_pdf_preserves_body_standalone_numbers_and_reports_fallback_uncertainty(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            pdf_p = t / "numbers.pdf"
            pdf_p.write_bytes(build_minimal_pdf([
                [
                    "Page 1",
                    "Chapter 1: Metrics",
                    "The baseline count recorded in the archive was:",
                    "42",
                    "And the target year listed inside the ledger remained:",
                    "2026",
                    "10",
                ],
                [
                    "Page 2",
                    "Chapter 2: Continuation",
                    "Another standalone body figure survived review:",
                    "100",
                    "11",
                ],
                [
                    "Page 3",
                    "Final paragraph verifying sequential margins.",
                    "12",
                ],
            ]))
            out_txt = t / "numbers.txt"
            conv_res = run_cli("convert", "--source", pdf_p, "--out", out_txt, "--json")
            conv_data = json.loads(conv_res.stdout)
            txt = out_txt.read_text(encoding="utf-8")

            # Body standalone numbers MUST stay intact
            self.assertIn("42", txt)
            self.assertIn("2026", txt)
            self.assertIn("100", txt)
            # Labeled & sequential corroborated margin page numbers stripped
            self.assertNotIn("Page 1", txt)
            self.assertNotIn("Page 2", txt)
            self.assertNotIn("Page 3", txt)
            lines_stripped = [ln.strip() for ln in txt.splitlines()]
            self.assertNotIn("10", lines_stripped)
            self.assertNotIn("11", lines_stripped)
            self.assertNotIn("12", lines_stripped)

            # Explicit fallback diagnostics recorded (never claims layout preserved)
            self.assertTrue(conv_data["pdf_diagnostics"])
            diag = conv_data["pdf_diagnostics"][0]
            self.assertFalse(diag["layout_preserved"])
            self.assertIn(diag["extraction_confidence"], ("low", "medium", "high"))
            if diag["engine"] == "stdlib":
                self.assertEqual(diag["extraction_confidence"], "low")
                self.assertTrue(diag["uncertainties"])

            # scan records hazards in both .book-scan-meta.json and source-map.md
            ws = t / "ws"
            run_cli("init", "--source", pdf_p, "--target-lang", "vi", "--workspace", ws)
            scan_data = json.loads(run_cli("scan", "--source", pdf_p, "--workspace", ws, "--json").stdout)
            self.assertTrue(scan_data["pdf_diagnostics"])
            meta = json.loads((ws / ".book-scan-meta.json").read_text(encoding="utf-8"))
            self.assertTrue(meta["pdf_diagnostics"])
            src_map = (ws / "source-map.md").read_text(encoding="utf-8")
            self.assertIn("layout_preserved=false", src_map)

    def test_single_page_pdf_keeps_uncorroborated_margin_number(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            pdf_p = t / "single.pdf"
            pdf_p.write_bytes(build_minimal_pdf([
                ["Heading line", "Some prose text.", "2026"],
            ]))
            out_txt = t / "single.txt"
            run_cli("convert", "--source", pdf_p, "--out", out_txt)
            self.assertIn("2026", out_txt.read_text(encoding="utf-8"))

    # ------------------------------------------------------------------
    # Pillar 4: Idempotent init/scan/merge, Stale Policy & Boundary Safety
    # ------------------------------------------------------------------
    def test_repeat_init_scan_merge_preserve_state_and_notes(self):
        src_dir = FIXTURES_DIR / "collision"
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            src_copy = t / "src"
            shutil.copytree(src_dir, src_copy)
            ws = t / "ws"
            run_cli("init", "--source", src_copy, "--target-lang", "vi", "--workspace", ws)
            run_cli("scan", "--source", src_copy, "--workspace", ws)

            # Customize brief, dossier, style, qa-report, source-map, and complete chunks
            (ws / "translation-brief.md").write_text("# Brief\n- Target language: vi\nKEEP_BRIEF\n", encoding="utf-8")
            (ws / "research-dossier.md").write_text("# Dossier\nKEEP_DOSSIER\n", encoding="utf-8")
            (ws / "style-sheet.md").write_text("# Style\nKEEP_STYLE\n", encoding="utf-8")
            (ws / "qa-report.md").write_text(
                "# QA Report\n\n## Issues\nKEEP_QA_ISSUE\n\n## Completeness Audit\n- old\n\n## Signoff Notes\nKEEP_SIGNOFF\n",
                encoding="utf-8",
            )
            sm_path = ws / "source-map.md"
            sm_txt = sm_path.read_text(encoding="utf-8").replace(
                "| ID | Issue | Mitigation |\n|---|---|---|\n",
                "| ID | Issue | Mitigation |\n|---|---|---|\n| HR-1 | Manual note | KEEP_HR |\n",
                1,
            )
            sm_path.write_text(sm_txt, encoding="utf-8")

            fn, rows = read_manifest(ws)
            for r in rows:
                src_txt = (ws / "source_chunks" / f"{r['chunk_id']}.md").read_text(encoding="utf-8")
                out_f = ws / r["output_path"]
                out_f.parent.mkdir(parents=True, exist_ok=True)
                out_f.write_text(src_txt, encoding="utf-8")
                r["status"] = "done"
                r["qa_status"] = "passed"
                r["notes"] = f"KEEP_NOTE_{r['chunk_id']}"
                r["assigned_to"] = "translator-a"
            write_manifest(ws, fn, rows)

            # Repeat init WITHOUT --force preserves all customized artifacts
            run_cli("init", "--source", src_copy, "--target-lang", "vi", "--workspace", ws)
            self.assertIn("KEEP_BRIEF", (ws / "translation-brief.md").read_text(encoding="utf-8"))
            self.assertIn("KEEP_DOSSIER", (ws / "research-dossier.md").read_text(encoding="utf-8"))
            self.assertIn("KEEP_STYLE", (ws / "style-sheet.md").read_text(encoding="utf-8"))
            self.assertIn("KEEP_QA_ISSUE", (ws / "qa-report.md").read_text(encoding="utf-8"))

            # Repeat scan on unchanged source preserves done status, notes, assigned_to, and manual HR row
            run_cli("scan", "--source", src_copy, "--workspace", ws)
            _, rows_after = read_manifest(ws)
            for r in rows_after:
                self.assertEqual(r["status"], "done")
                self.assertEqual(r["qa_status"], "passed")
                self.assertEqual(r["assigned_to"], "translator-a")
                self.assertIn("KEEP_NOTE_", r["notes"])
            self.assertIn("KEEP_HR", (ws / "source-map.md").read_text(encoding="utf-8"))

            # Repeat merge is idempotent and preserves BOTH ## Issues and ## Signoff Notes after ## Completeness Audit
            merged = ws / "book.md"
            receipt = synthetic_review_signoff(ws)
            run_cli("merge", "--workspace", ws, "--out", merged, "--review-signoff", receipt)
            first_bytes = merged.read_bytes()
            run_cli("merge", "--workspace", ws, "--out", merged, "--review-signoff", receipt)
            self.assertEqual(merged.read_bytes(), first_bytes)
            qa_txt = (ws / "qa-report.md").read_text(encoding="utf-8")
            self.assertIn("KEEP_QA_ISSUE", qa_txt)
            self.assertIn("KEEP_SIGNOFF", qa_txt)

            # Changing source text of a done chunk fails closed without --force
            (src_copy / "part-a" / "chapter.md").write_text("# Chapter One\n\nCompletely altered text.\n", encoding="utf-8")
            res_changed = run_cli("scan", "--source", src_copy, "--workspace", ws, check=False)
            self.assertNotEqual(res_changed.returncode, 0)
            self.assertIn("part-a-chapter", res_changed.stderr)

            # --force allows explicit reset on init/scan
            run_cli("init", "--source", src_copy, "--target-lang", "vi", "--workspace", ws, "--force")
            self.assertNotIn("KEEP_BRIEF", (ws / "translation-brief.md").read_text(encoding="utf-8"))

    def test_stale_chunk_policy_and_mine_terms_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            src_dir = t / "src"
            src_dir.mkdir()
            (src_dir / "ch01.md").write_text("# Chapter 1\n\nAlpha keeps recurring Alpha here.\n", encoding="utf-8")
            (src_dir / "ch02.md").write_text("# Chapter 2\n\nGhostEntity appears only GhostEntity here.\n", encoding="utf-8")
            ws = t / "ws"
            run_cli("init", "--source", src_dir, "--target-lang", "vi", "--workspace", ws)
            run_cli("scan", "--source", src_dir, "--workspace", ws)

            # Mark ch02 done with output file
            fn, rows = read_manifest(ws)
            (ws / rows[1]["output_path"]).write_text("# Chapter 2\n\nTranslated.\n", encoding="utf-8")
            rows[1]["status"] = "done"
            write_manifest(ws, fn, rows)

            # Remove ch02 from source -> default stale policy fails closed
            (src_dir / "ch02.md").unlink()
            res_err = run_cli("scan", "--source", src_dir, "--workspace", ws, check=False)
            self.assertNotEqual(res_err.returncode, 0)
            self.assertTrue((ws / "source_chunks" / "ch02.md").is_file())

            # --stale-policy archive moves stale source_chunk to .stale_chunks/ and keeps output/ch02.md safe
            res_arch = run_cli("scan", "--source", src_dir, "--workspace", ws, "--stale-policy", "archive", "--json")
            arch_data = json.loads(res_arch.stdout)
            self.assertEqual(len(arch_data["archived_stale_chunks"]), 1)
            self.assertFalse((ws / "source_chunks" / "ch02.md").exists())
            self.assertTrue((ws / "output" / "ch02.md").is_file())
            cands = json.loads((ws / "candidate-terms.json").read_text(encoding="utf-8"))
            self.assertNotIn("GhostEntity", {c["term"] for c in cands["candidates"]})

    def test_workspace_boundary_and_source_overwrite_protection(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            src = t / "source_book.md"
            src_content = "# Source Book\n\n" + " ".join(["steady"] * 30) + "\n"
            src.write_text(src_content, encoding="utf-8")
            outside = t / "outside_secret.md"
            outside.write_text("# Outside\n\nSECRET\n", encoding="utf-8")

            ws = t / "ws"
            run_cli("init", "--source", src, "--target-lang", "vi", "--workspace", ws)
            run_cli("scan", "--source", src, "--workspace", ws)
            fn, rows = read_manifest(ws)
            cid = rows[0]["chunk_id"]
            (ws / rows[0]["output_path"]).write_text(src_content, encoding="utf-8")
            rows[0]["status"] = "done"
            write_manifest(ws, fn, rows)

            # 1. Refuse overwriting original source in merge and convert
            self.assertNotEqual(run_cli("merge", "--workspace", ws, "--out", src, check=False).returncode, 0)
            self.assertNotEqual(run_cli("merge", "--workspace", ws, "--no-verify", "--out", src, check=False).returncode, 0)
            self.assertNotEqual(run_cli("convert", "--source", src, "--out", src, check=False).returncode, 0)
            self.assertEqual(src.read_text(encoding="utf-8"), src_content)

            # 2. Refuse overwriting protected workspace files
            for bad_out in (ws / "glossary.csv", ws / "source_chunks" / f"{cid}.md", ws / "output" / f"{cid}.md"):
                self.assertNotEqual(run_cli("merge", "--workspace", ws, "--no-verify", "--out", bad_out, check=False).returncode, 0)

            # 3. Reject path traversal and absolute output_path in verify, bundle-chunk, merge
            for bad_rel in ("../outside_secret.md", str(outside)):
                rows_bad = [dict(rows[0], output_path=bad_rel)]
                write_manifest(ws, fn, rows_bad)
                self.assertNotEqual(run_cli("verify", "--workspace", ws, check=False).returncode, 0)
                self.assertNotEqual(run_cli("bundle-chunk", "--workspace", ws, "--chunk", cid, check=False).returncode, 0)
                self.assertNotEqual(run_cli("merge", "--workspace", ws, "--no-verify", "--out", ws / "m.md", check=False).returncode, 0)

            # 4. No leftover .tmp files in workspace
            leftover_tmp = list(ws.rglob("*.tmp"))
            self.assertEqual(leftover_tmp, [])


if __name__ == "__main__":
    unittest.main()
