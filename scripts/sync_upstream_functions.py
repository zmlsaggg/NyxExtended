#!/usr/bin/env python3
"""Safely merge upstream Nyx runtime code without replacing the fork's UI or settings.

Only Python runtime modules under nyx/, their non-Forge tests, and requirements.txt
are eligible. Every file is merged against the last successfully synced upstream
revision. Overlapping hunks keep the fork's version while independent upstream
hunks are still applied. True add/add collisions are left for manual resolution.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
META = ROOT / ".github" / "upstream-sync.json"
EXCLUDED_NYX = {
    "nyx/brains.json",          # user/provider configuration
}
EXCLUDED_TEST_PREFIXES = (
    "test_forge_",              # research experiments, not runtime features
)


def git(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=ROOT, text=True, encoding="utf-8",
        errors="replace", capture_output=True, check=check,
    )


def allowed(path: str) -> bool:
    if path == "requirements.txt":
        return True
    if path.startswith("nyx/") and path.endswith(".py"):
        return path not in EXCLUDED_NYX
    if path.startswith("tests/") and path.endswith(".py"):
        name = Path(path).name
        return not name.startswith(EXCLUDED_TEST_PREFIXES)
    return False


def show(ref: str, path: str) -> str | None:
    result = git("show", f"{ref}:{path}", check=False)
    return result.stdout if result.returncode == 0 else None


def write_summary(updated: list[str], conflicts: list[str], skipped: list[str]) -> None:
    lines = ["### Nyx upstream function sync"]
    lines.append(f"- Updated runtime/test files: **{len(updated)}**")
    lines.append(f"- Conflicts kept on the fork version: **{len(conflicts)}**")
    lines.append(f"- Local-only/deleted files left untouched: **{len(skipped)}**")
    for title, items in (("Updated", updated), ("Conflicts", conflicts), ("Skipped", skipped)):
        if items:
            lines.append(f"\n**{title}:**")
            lines.extend(f"- {p}" for p in items)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as out:
            out.write("\n".join(lines) + "\n")


def set_output(key: str, value: str) -> None:
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as out:
            out.write(f"{key}={value}\n")


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: sync_upstream_functions.py <upstream-ref>", file=sys.stderr)
        return 2
    upstream_ref = sys.argv[1]
    recorded = None
    try:
        recorded = json.loads(META.read_text(encoding="utf-8")).get("upstream_sha")
    except (OSError, ValueError, AttributeError):
        pass
    if recorded:
        base_ref = recorded
    else:
        base_ref = git("merge-base", "HEAD", upstream_ref).stdout.strip()

    changed_paths = git("diff", "--name-only", f"{base_ref}..{upstream_ref}").stdout.splitlines()
    candidates = sorted(p for p in changed_paths if allowed(p))
    updated: list[str] = []
    conflicts: list[str] = []
    hard_conflicts: list[str] = []
    skipped: list[str] = []

    for path in candidates:
        base = show(base_ref, path)
        theirs = show(upstream_ref, path)
        ours_path = ROOT / path
        ours = ours_path.read_text(encoding="utf-8") if ours_path.exists() else None

        # Upstream deletions never delete a local file; local deletions stay local too.
        if theirs is None or (base is not None and ours is None):
            skipped.append(path)
            continue
        if ours is None:
            if base is None:
                ours_path.parent.mkdir(parents=True, exist_ok=True)
                ours_path.write_text(theirs, encoding="utf-8", newline="")
                updated.append(path)
            else:
                skipped.append(path)
            continue
        if base is None:
            if ours == theirs:
                continue
            conflicts.append(path)
            hard_conflicts.append(path)
            continue
        if ours == theirs or theirs == base:
            continue
        if ours == base:
            ours_path.write_text(theirs, encoding="utf-8", newline="")
            updated.append(path)
            continue

        # A true three-way merge. Never write files containing conflict markers.
        with tempfile.TemporaryDirectory(prefix="nyx-upstream-") as directory:
            tmp = Path(directory)
            base_file, ours_file, theirs_file = tmp / "base", tmp / "ours", tmp / "theirs"
            base_file.write_text(base, encoding="utf-8", newline="")
            ours_file.write_text(ours, encoding="utf-8", newline="")
            theirs_file.write_text(theirs, encoding="utf-8", newline="")
            result = subprocess.run(
                ["git", "merge-file", "-p", "-L", "NyxExtended", "-L", "upstream-base",
                 "-L", "Kryzern/Nyx", str(ours_file), str(base_file), str(theirs_file)],
                cwd=ROOT, text=True, encoding="utf-8", errors="replace", capture_output=True,
            )
        if result.returncode == 0:
            if result.stdout != ours:
                ours_path.write_text(result.stdout, encoding="utf-8", newline="")
                updated.append(path)
        elif result.returncode == 1:
            # Keep overlapping local hunks, but still apply every independent upstream hunk.
            # --ours resolves only the conflicting sections; the rest of the 3-way merge remains.
            conflicts.append(path)
            with tempfile.TemporaryDirectory(prefix="nyx-upstream-ours-") as directory:
                tmp = Path(directory)
                base_partial, ours_partial, theirs_partial = tmp / "base", tmp / "ours", tmp / "theirs"
                base_partial.write_text(base, encoding="utf-8", newline="")
                ours_partial.write_text(ours, encoding="utf-8", newline="")
                theirs_partial.write_text(theirs, encoding="utf-8", newline="")
                partial = subprocess.run(
                    ["git", "merge-file", "-p", "--ours", "-L", "NyxExtended", "-L", "upstream-base",
                     "-L", "Kryzern/Nyx", str(ours_partial), str(base_partial), str(theirs_partial)],
                    cwd=ROOT, text=True, encoding="utf-8", errors="replace", capture_output=True,
                )
            if partial.returncode != 0:
                print(f"git merge-file --ours failed for {path}: {partial.stderr}", file=sys.stderr)
                return 2
            if partial.stdout != ours:
                ours_path.write_text(partial.stdout, encoding="utf-8", newline="")
                updated.append(path)
        else:
            print(f"git merge-file failed for {path}: {result.stderr}", file=sys.stderr)
            return 2

    # Baseline advances after all merge-file conflicts have been locally resolved with --ours.
    # A true add/add collision has no common base and is left for manual resolution/retry.
    if not hard_conflicts:
        META.parent.mkdir(parents=True, exist_ok=True)
        next_meta = json.dumps({"upstream_sha": upstream_ref}, indent=2) + "\n"
        previous_meta = META.read_text(encoding="utf-8") if META.exists() else None
        if previous_meta != next_meta:
            META.write_text(next_meta, encoding="utf-8", newline="")
            updated.append(".github/upstream-sync.json")

    runtime_changed = any(path != ".github/upstream-sync.json" for path in updated)
    write_summary(updated, conflicts, skipped)
    set_output("changed", "true" if updated else "false")
    set_output("runtime_changed", "true" if runtime_changed else "false")
    if conflicts:
        print("Overlapping hunks kept from NyxExtended; independent upstream hunks were still merged:")
        for path in conflicts:
            print(f"  - {path}")
    if hard_conflicts:
        print("Add/add collisions with no common base remain for manual resolution:")
        for path in hard_conflicts:
            print(f"  - {path}")
    if updated:
        print("Merged:")
        for path in updated:
            print(f"  - {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
