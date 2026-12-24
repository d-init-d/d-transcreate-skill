#!/usr/bin/env python3
"""
Adapter Build Script for d-transcreate-skill.

Installs one adapter into a destination project at the mirrored layout,
optionally bringing core/ alongside, and produces an install manifest.

Requirements: Python 3.8+ standard library only.
Exit codes: 0 success, 1 error, 2 conflict.
"""

import argparse
import hashlib
import json
import os
import shutil
import sys
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

VALID_PLATFORMS = (
    "portable",
    "codex",
    "claude-code",
    "cursor",
    "opencode",
    "antigravity",
    "generic",
)
VALID_MODES = ("copy", "symlink", "dry-run")
VALID_CORE_STRATEGIES = ("copy", "reference")
MANIFEST_FILENAME = ".d-transcreate-manifest.json"
VERSION_FILENAME = "VERSION"
METADATA_FILES = ("README.md", "LICENSE", "VERSION", "CHANGELOG.md")

EXIT_SUCCESS = 0
EXIT_ERROR = 1
EXIT_CONFLICT = 2


# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------


def get_repo_root():
    """Return the repository root (parent of the scripts/ directory)."""
    return Path(__file__).resolve().parent.parent


def get_pack_version(repo_root):
    """Return the skill pack version from VERSION, or 'unknown' if unavailable."""
    version_path = repo_root / VERSION_FILENAME
    try:
        version = version_path.read_text(encoding="utf-8").strip()
    except OSError:
        return "unknown"
    return version or "unknown"


def get_source_commit(repo_root):
    """Return the current git commit hash, or 'unknown' outside git."""
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
    return result.stdout.strip() or "unknown"


def sha256_file(filepath):
    """Compute SHA-256 hex digest of a file."""
    h = hashlib.sha256()
    with open(filepath, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()


def collect_files(directory):
    """
    Recursively collect all files under a directory.
    Returns a list of Path objects relative to the directory.
    """
    directory = Path(directory)
    results = []
    for root, _dirs, files in os.walk(directory):
        for fname in files:
            full = Path(root) / fname
            results.append(full.relative_to(directory))
    return sorted(results)


PORTABLE_ROOT_FILES = ("SKILL.md", "AGENTS.md")


def collect_portable_files(repo_root):
    """
    Collect the portable root file set (relative to repo_root): the root
    SKILL.md and AGENTS.md. Shared pack assets (memory/, templates/,
    scripts/book_ops.py), core/, and metadata files are handled separately.
    """
    results = []
    for name in PORTABLE_ROOT_FILES:
        if (repo_root / name).is_file():
            results.append(Path(name))
    return results


def collect_shared_asset_files(repo_root):
    """
    Collect shared pack assets installed for every platform (including portable):
    memory/, templates/, and scripts/book_ops.py.
    Returns a sorted list of Path objects relative to repo_root.
    """
    results = []
    for subdir_name in ("memory", "templates"):
        subdir = repo_root / subdir_name
        if subdir.is_dir():
            for rel in collect_files(subdir):
                results.append(Path(subdir_name) / rel)
    for script_name in ("book_ops.py", "quality_checks.py", "glossary_ops.py"):
        script_path = repo_root / "scripts" / script_name
        if script_path.is_file():
            results.append(Path("scripts") / script_name)
    return sorted(results)


def promote_staging(staging, dest):
    """Copy every file staged under `staging` into `dest`, preserving layout."""
    for src in sorted(staging.rglob("*")):
        if src.is_file():
            rel = src.relative_to(staging)
            dst = dest / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.is_symlink():
                dst.unlink()
            shutil.copy2(src, dst)


def rewrite_core_references(content, shared_core_path):
    """
    Rewrite relative path references to core/ in adapter file content
    to point at the shared core path instead.

    Handles patterns like:
      - core/d-transcreate.md
      - ../core/workflows/long-document.md
      - ../../core/schemas/glossary.md
    """
    import re

    # Normalize shared_core_path to use forward slashes for consistency
    shared = shared_core_path.replace("\\", "/")
    if not shared.endswith("/"):
        shared += "/"

    # Replace patterns like (../)*core/ with the shared path
    # This handles relative references from adapter files to core/
    pattern = r'(?:(?<=[\s`"\'(])|^)(\.\./)*core/'
    replacement = shared
    return re.sub(pattern, replacement, content)


def rewrite_core_paths_for_copy(content, rel_path):
    """
    Normalize every core/ reference in adapter file content to the
    project-root-relative form `core/...`.

    Agent runtimes (Claude Code, OpenCode, Cursor, Codex) resolve file
    paths mentioned in instructions against the project root (the process
    working directory), NOT against the location of the markdown file that
    mentions them. A depth-based prefix such as `../../core/...` therefore
    escapes the project at runtime and the worker silently loses its role
    prompt. With --core-strategy=copy, core/ is installed at the
    destination root, so the root-relative form is always correct.
    """
    import re

    # Collapse any (../)*core/ reference down to root-relative core/
    pattern = r'(?:(?<=[\s`"\'(])|^)(\.\./)*core/'
    return re.sub(pattern, "core/", content)


# ---------------------------------------------------------------------------
# Core logic
# ---------------------------------------------------------------------------


def detect_conflicts(adapter_files, core_files, metadata_files, shared_files, dest,
                     core_strategy, with_d_research=None):
    """
    Check which destination files already exist.
    Returns a list of conflicting destination paths.
    """
    conflicts = []
    for rel_path in adapter_files:
        dest_path = dest / rel_path
        if dest_path.exists() or dest_path.is_symlink():
            conflicts.append(str(rel_path))

    for rel_path in metadata_files:
        dest_path = dest / rel_path
        if dest_path.exists() or dest_path.is_symlink():
            conflicts.append(str(rel_path))

    for rel_path in shared_files:
        dest_path = dest / rel_path
        if dest_path.exists() or dest_path.is_symlink():
            conflicts.append(str(rel_path))

    if core_strategy == "copy":
        for rel_path in core_files:
            dest_path = dest / "core" / rel_path
            if dest_path.exists() or dest_path.is_symlink():
                conflicts.append(str(Path("core") / rel_path))

    if with_d_research is not None:
        mod_path = dest / "modules" / "d-research"
        if mod_path.exists() or mod_path.is_symlink():
            conflicts.append("modules/d-research")

    return conflicts


def execute_copy(adapter_dir, adapter_files, core_dir, core_files, metadata_files,
                 shared_files, dest, core_strategy, shared_core_path, force,
                 with_d_research=None):
    """
    Copy adapter files (and optionally core/) to destination.
    Returns list of file records for the manifest.
    """
    repo_root = get_repo_root()
    file_records = []

    for rel_path in adapter_files:
        src = adapter_dir / rel_path
        dst = dest / rel_path
        dst.parent.mkdir(parents=True, exist_ok=True)

        if core_strategy == "reference" and shared_core_path:
            # Read and rewrite core references for text files
            try:
                content = src.read_text(encoding="utf-8")
                rewritten = rewrite_core_references(content, shared_core_path)
                dst.write_text(rewritten, encoding="utf-8")
            except (UnicodeDecodeError, ValueError):
                # Binary file — just copy
                shutil.copy2(src, dst)
        elif core_strategy == "copy":
            # Rewrite relative core/ paths so they resolve in the destination layout
            try:
                content = src.read_text(encoding="utf-8")
                rewritten = rewrite_core_paths_for_copy(content, rel_path)
                dst.write_text(rewritten, encoding="utf-8")
            except (UnicodeDecodeError, ValueError):
                # Binary file — just copy
                shutil.copy2(src, dst)
        else:
            shutil.copy2(src, dst)

        file_records.append({
            "path": str(rel_path).replace("\\", "/"),
            "sha256": sha256_file(dst),
            "from": str(
                src.relative_to(repo_root)
            ).replace("\\", "/"),
        })

    if core_strategy == "copy":
        for rel_path in core_files:
            src = core_dir / rel_path
            dst = dest / "core" / rel_path
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

            file_records.append({
                "path": str(Path("core") / rel_path).replace("\\", "/"),
                "sha256": sha256_file(dst),
                "from": str(
                    src.relative_to(repo_root)
                ).replace("\\", "/"),
            })

    for rel_path in metadata_files:
        src = repo_root / rel_path
        dst = dest / rel_path
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

        file_records.append({
            "path": str(rel_path).replace("\\", "/"),
            "sha256": sha256_file(dst),
            "from": str(rel_path).replace("\\", "/"),
        })

    for rel_path in shared_files:
        src = repo_root / rel_path
        dst = dest / rel_path
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

        file_records.append({
            "path": str(rel_path).replace("\\", "/"),
            "sha256": sha256_file(dst),
            "from": str(rel_path).replace("\\", "/"),
        })

    if with_d_research is not None:
        mod_dst = dest / "modules" / "d-research"
        mod_dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(
            with_d_research,
            mod_dst,
            ignore=shutil.ignore_patterns(".git", "__pycache__", "node_modules", ".venv", ".pytest_cache"),
            dirs_exist_ok=True,
        )

    return file_records


def execute_symlink(adapter_dir, adapter_files, core_dir, core_files, metadata_files,
                    shared_files, dest, core_strategy, shared_core_path, force,
                    with_d_research=None):
    """
    Create symlinks from destination to source files.
    Returns list of file records for the manifest.
    """
    repo_root = get_repo_root()
    file_records = []

    for rel_path in adapter_files:
        src = adapter_dir / rel_path
        dst = dest / rel_path
        dst.parent.mkdir(parents=True, exist_ok=True)

        if dst.exists() or dst.is_symlink():
            dst.unlink()

        os.symlink(src.resolve(), dst)

        file_records.append({
            "path": str(rel_path).replace("\\", "/"),
            "sha256": sha256_file(src),
            "from": str(
                src.relative_to(repo_root)
            ).replace("\\", "/"),
        })

    if core_strategy == "copy":
        for rel_path in core_files:
            src = core_dir / rel_path
            dst = dest / "core" / rel_path
            dst.parent.mkdir(parents=True, exist_ok=True)

            if dst.exists() or dst.is_symlink():
                dst.unlink()

            os.symlink(src.resolve(), dst)

            file_records.append({
                "path": str(Path("core") / rel_path).replace("\\", "/"),
                "sha256": sha256_file(src),
                "from": str(
                    src.relative_to(repo_root)
                ).replace("\\", "/"),
            })

    for rel_path in metadata_files:
        src = repo_root / rel_path
        dst = dest / rel_path
        dst.parent.mkdir(parents=True, exist_ok=True)

        if dst.exists() or dst.is_symlink():
            dst.unlink()

        os.symlink(src.resolve(), dst)

        file_records.append({
            "path": str(rel_path).replace("\\", "/"),
            "sha256": sha256_file(src),
            "from": str(rel_path).replace("\\", "/"),
        })

    for rel_path in shared_files:
        src = repo_root / rel_path
        dst = dest / rel_path
        dst.parent.mkdir(parents=True, exist_ok=True)

        if dst.exists() or dst.is_symlink():
            dst.unlink()

        os.symlink(src.resolve(), dst)

        file_records.append({
            "path": str(rel_path).replace("\\", "/"),
            "sha256": sha256_file(src),
            "from": str(rel_path).replace("\\", "/"),
        })

    if with_d_research is not None:
        mod_dst = dest / "modules" / "d-research"
        mod_dst.parent.mkdir(parents=True, exist_ok=True)
        if mod_dst.is_symlink():
            mod_dst.unlink()
        elif mod_dst.exists():
            shutil.rmtree(mod_dst)
        os.symlink(with_d_research.resolve(), mod_dst)

    return file_records


def execute_dry_run(adapter_dir, adapter_files, core_dir, core_files, metadata_files,
                    shared_files, dest, core_strategy, shared_core_path,
                    with_d_research=None):
    """
    Print planned operations without writing anything.
    """
    repo_root = get_repo_root()

    print("=== DRY RUN: Planned operations ===\n")

    for rel_path in adapter_files:
        src = adapter_dir / rel_path
        dst = dest / rel_path
        src_display = str(src.relative_to(repo_root)).replace("\\", "/")
        dst_display = str(dst).replace("\\", "/")

        if core_strategy == "reference" and shared_core_path:
            print(f"  COPY (rewrite core refs): {src_display} -> {dst_display}")
        else:
            print(f"  COPY: {src_display} -> {dst_display}")

    if core_strategy == "copy":
        for rel_path in core_files:
            src = core_dir / rel_path
            dst = dest / "core" / rel_path
            src_display = str(src.relative_to(repo_root)).replace("\\", "/")
            dst_display = str(dst).replace("\\", "/")
            print(f"  COPY: {src_display} -> {dst_display}")

    for rel_path in metadata_files:
        src = repo_root / rel_path
        dst = dest / rel_path
        src_display = str(src.relative_to(repo_root)).replace("\\", "/")
        dst_display = str(dst).replace("\\", "/")
        print(f"  COPY: {src_display} -> {dst_display}")

    for rel_path in shared_files:
        src = repo_root / rel_path
        dst = dest / rel_path
        src_display = str(src.relative_to(repo_root)).replace("\\", "/")
        dst_display = str(dst).replace("\\", "/")
        print(f"  COPY: {src_display} -> {dst_display}")

    if with_d_research is not None:
        print(f"  MODULE: {with_d_research} -> {(dest / 'modules' / 'd-research').as_posix()}")

    if core_strategy == "reference" and shared_core_path:
        print(f"\n  Core references rewritten to: {shared_core_path}")

    total_files = (
        len(adapter_files)
        + (len(core_files) if core_strategy == "copy" else 0)
        + len(metadata_files)
        + len(shared_files)
    )
    print(f"\n  Total files: {total_files}")
    print("  Manifest: NOT written (dry-run mode)")


def write_manifest(dest, platform, mode, core_strategy, shared_core_path,
                   file_records, bundled_modules=None):
    """
    Write .d-transcreate-manifest.json to the destination.

    Required fields per validate_pack.py C11 check:
      manifest_version, target_platform, files
    """
    repo_root = get_repo_root()

    manifest = {
        "manifest_version": "1.0",
        "pack_version": get_pack_version(repo_root),
        "source_commit": get_source_commit(repo_root),
        "target_platform": platform,
        "mode": mode,
        "core_strategy": core_strategy,
        "build_timestamp": datetime.now(timezone.utc).isoformat(),
        "files": [{"path": r["path"], "sha256": r["sha256"]} for r in file_records],
    }

    if core_strategy == "reference" and shared_core_path:
        manifest["shared_core_path"] = shared_core_path
    if bundled_modules:
        manifest["bundled_modules"] = bundled_modules

    manifest_path = dest / MANIFEST_FILENAME
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    return manifest_path


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser():
    """Build the argument parser."""
    parser = argparse.ArgumentParser(
        prog="build_adapters",
        description="Install a d-transcreate adapter pack into a destination project.",
    )
    parser.add_argument(
        "--platform",
        required=True,
        choices=VALID_PLATFORMS,
        help="Target platform adapter to install.",
    )
    parser.add_argument(
        "--dest",
        required=True,
        type=str,
        help="Destination directory path.",
    )
    parser.add_argument(
        "--mode",
        choices=VALID_MODES,
        default="copy",
        help="Operation mode: copy, symlink, or dry-run. Default: copy.",
    )
    parser.add_argument(
        "--core-strategy",
        choices=VALID_CORE_STRATEGIES,
        default="copy",
        dest="core_strategy",
        help="How to handle core/ files: copy them to dest, or reference a shared path. Default: copy.",
    )
    parser.add_argument(
        "--shared-core-path",
        type=str,
        default=None,
        dest="shared_core_path",
        help="Path to shared core/ location. Used with --core-strategy=reference.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        default=False,
        help="Overwrite existing files without conflict check.",
    )
    parser.add_argument(
        "--validate-after-build",
        dest="validate_after_build",
        action="store_true",
        default=True,
        help="Run validate_pack.py against the destination after building (default: on).",
    )
    parser.add_argument(
        "--no-validate-after-build",
        dest="validate_after_build",
        action="store_false",
        help="Skip post-build validation.",
    )
    parser.add_argument(
        "--with-d-research",
        type=str,
        default=None,
        dest="with_d_research",
        help="Optional path to a local d-research-skill directory to bundle at <dest>/modules/d-research.",
    )
    return parser


def main():
    """Main entry point."""
    parser = build_parser()
    args = parser.parse_args()

    # Validate arguments
    if args.core_strategy == "reference" and not args.shared_core_path:
        print("ERROR: --shared-core-path is required when --core-strategy=reference",
              file=sys.stderr)
        sys.exit(EXIT_ERROR)

    repo_root = get_repo_root()
    core_dir = repo_root / "core"
    dest = Path(args.dest).resolve()

    if not core_dir.is_dir():
        print(f"ERROR: Core directory not found: {core_dir}", file=sys.stderr)
        sys.exit(EXIT_ERROR)

    with_d_research = None
    if args.with_d_research:
        with_d_research = Path(args.with_d_research).expanduser().resolve()
        if not with_d_research.is_dir():
            print(f"ERROR: --with-d-research directory not found: {with_d_research}",
                  file=sys.stderr)
            sys.exit(EXIT_ERROR)
        if not (with_d_research / "SKILL.md").is_file():
            print(f"ERROR: --with-d-research directory missing SKILL.md: {with_d_research}",
                  file=sys.stderr)
            sys.exit(EXIT_ERROR)

    # Resolve the installable file set for the requested platform.
    if args.platform == "portable":
        adapter_dir = repo_root
        adapter_files = collect_portable_files(repo_root)
    else:
        adapter_dir = repo_root / "adapters" / args.platform
        if not adapter_dir.is_dir():
            print(f"ERROR: Adapter directory not found: {adapter_dir}", file=sys.stderr)
            sys.exit(EXIT_ERROR)
        adapter_files = collect_files(adapter_dir)

    core_files = collect_files(core_dir) if args.core_strategy == "copy" else []
    metadata_files = [Path(p) for p in METADATA_FILES if (repo_root / p).is_file()]
    shared_files = collect_shared_asset_files(repo_root)

    if not adapter_files:
        print(f"ERROR: No installable files found for platform: {args.platform}",
              file=sys.stderr)
        sys.exit(EXIT_ERROR)

    # Dry-run mode: print and exit
    if args.mode == "dry-run":
        execute_dry_run(
            adapter_dir, adapter_files, core_dir, core_files, metadata_files,
            shared_files, dest, args.core_strategy, args.shared_core_path,
            with_d_research=with_d_research,
        )
        sys.exit(EXIT_SUCCESS)

    # Conflict detection (skip if --force)
    if not args.force:
        conflicts = detect_conflicts(
            adapter_files, core_files, metadata_files, shared_files, dest,
            args.core_strategy, with_d_research=with_d_research,
        )
        if conflicts:
            print("CONFLICT: The following files already exist at the destination:",
                  file=sys.stderr)
            for c in conflicts:
                print(f"  - {c}", file=sys.stderr)
            print("\nUse --force to overwrite.", file=sys.stderr)
            sys.exit(EXIT_CONFLICT)

    # Create destination directory
    dest.mkdir(parents=True, exist_ok=True)
    bundled_modules = ["modules/d-research"] if with_d_research is not None else None

    # Execute the operation. Copy mode prepares a full staging tree first, then
    # promotes it into the destination only after all staged files are ready.
    if args.mode == "copy":
        staging = Path(tempfile.mkdtemp(prefix="dtc-staging-"))
        try:
            file_records = execute_copy(
                adapter_dir, adapter_files, core_dir, core_files, metadata_files,
                shared_files, staging, args.core_strategy, args.shared_core_path,
                args.force, with_d_research=with_d_research,
            )
            write_manifest(
                staging, args.platform, args.mode, args.core_strategy,
                args.shared_core_path, file_records, bundled_modules=bundled_modules,
            )
            if with_d_research is not None:
                dest_mod = dest / "modules" / "d-research"
                if dest_mod.is_symlink():
                    dest_mod.unlink()
            promote_staging(staging, dest)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        manifest_path = dest / MANIFEST_FILENAME
    elif args.mode == "symlink":
        file_records = execute_symlink(
            adapter_dir, adapter_files, core_dir, core_files, metadata_files,
            shared_files, dest, args.core_strategy, args.shared_core_path,
            args.force, with_d_research=with_d_research,
        )
        manifest_path = write_manifest(
            dest, args.platform, args.mode, args.core_strategy,
            args.shared_core_path, file_records, bundled_modules=bundled_modules,
        )
    else:
        print(f"ERROR: Unknown mode: {args.mode}", file=sys.stderr)
        sys.exit(EXIT_ERROR)

    # Optional post-build validation
    if args.validate_after_build:
        validator = repo_root / "scripts" / "validate_pack.py"
        result = subprocess.run(
            [sys.executable, str(validator), str(dest)],
            capture_output=True, text=True,
        )
        if result.returncode != 0:
            print("ERROR: post-build validation failed:", file=sys.stderr)
            sys.stderr.write(result.stdout)
            sys.exit(EXIT_ERROR)

    # Summary
    print(f"Successfully installed {args.platform} adapter to: {dest}")
    print(f"  Mode: {args.mode}")
    print(f"  Core strategy: {args.core_strategy}")
    print(f"  Files written: {len(file_records)}")
    print(f"  Manifest: {manifest_path}")
    if args.validate_after_build:
        print("  Post-build validation: PASSED")

    sys.exit(EXIT_SUCCESS)


if __name__ == "__main__":
    main()
