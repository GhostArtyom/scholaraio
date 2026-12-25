"""Check image path correctness of Markdown files anywhere under ``workspace/``.

Image references are resolved as paths relative to the Markdown file's own
directory (so ``../../data/libraries/...`` climbs out of whatever project
subtree the file lives in).  Any link whose target does not exist on disk —
or that is not a relative filesystem path (http(s), data:, absolute, ...) —
is reported.

By default, check first and ask for confirmation before repairing broken links
with a unique existing target after a change in ancestor depth or a move across
reviewed. Use --fix to repair without prompting. The directories _system, .stfolder,
and .stversions are always skipped. Other hidden directories are skipped unless
--include-hidden is given.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import tempfile
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

SKIPPED_DIRS = {"_system", ".stfolder", ".stversions"}

# Markdown: ![alt](url) — capture the url, ignoring ![] inside the alt text.
MD_IMG_RE = re.compile(r"!\[(?:[^\]\\]|\\.)*\]\(([^)]+)\)")
# HTML fallback: <img src="...">
HTML_SRC_RE = re.compile(r'<img\s+[^>]*\bsrc\s*=\s*["\']([^"\']+)["\']', re.IGNORECASE)


def iter_md_files(root: Path, include_hidden: bool = False):
    """Yield every ``*.md`` file under ``root`` (recursive).

    Excluded directories are pruned before descending, including explicitly
    supplied roots. include_hidden only enables other hidden directories.
    """
    if not root.exists():
        return
    if any(part in SKIPPED_DIRS for part in root.parts):
        return
    if root.is_file():
        if root.suffix == ".md":
            yield root
        return
    for directory, dirs, files in os.walk(root):
        dirs[:] = [name for name in dirs if name not in SKIPPED_DIRS and (include_hidden or not name.startswith("."))]
        for name in files:
            if name.endswith(".md"):
                yield Path(directory) / name


def image_link_spans(text: str):
    """Yield exact target spans to preserve surrounding Markdown and HTML."""
    for match in MD_IMG_RE.finditer(text):
        target = re.match(r"\s*(?:<([^>]+)>|(\S+))", match.group(1))
        if target:
            group = 1 if target.group(1) is not None else 2
            yield match.start(1) + target.start(group), match.start(1) + target.end(group)
    for match in HTML_SRC_RE.finditer(text):
        yield match.start(1), match.end(1)


def extract_image_links(text: str):
    """Yield (start_line, raw_target) for every image reference in the markdown text."""
    for start, end in image_link_spans(text):
        yield text[:start].count("\n") + 1, text[start:end]


def find_repo_root(md_path: Path) -> Path:
    """Walk up from md_path to the first ancestor containing a ``.git`` marker.

    Falls back to the parent of the nearest ``workspace`` ancestor, and finally
    to ``/``.  Used only for best-effort resolution of absolute image paths.
    """
    for parent in md_path.parents:
        if (parent / ".git").exists():
            return parent
        if parent.name == "workspace" and parent.parent.exists():
            return parent.parent
    return md_path.parents[-1]


def _relative_to(path: str | Path, md_path: str | Path) -> str:
    """Return ``path`` expressed relative to the directory of ``md_path``.

    Unlike :meth:`Path.relative_to`, this works even when ``path`` is not a
    descendant of the markdown directory (e.g. a sibling ``data/`` tree) by
    climbing up with ``..`` components — mirroring how the image link itself
    is written in the markdown.  Falls back to the absolute path on failure.
    """
    try:
        return os.path.relpath(Path(path).resolve(), Path(md_path).resolve())
    except (ValueError, OSError):
        return str(path)


def classify(md_path: Path, target: str):
    """Return (status, resolved_or_reason). status in {ok, broken, external, fragment_only}."""
    if not target:
        return "broken", "empty image target"
    if target.startswith("#"):
        return "fragment_only", target
    if urlsplit(target).scheme or target.startswith("//"):
        return "external", target
    target_path = unquote(urlsplit(target).path)
    if target_path.startswith("/"):
        # Absolute path — resolve from repo root as a best effort.
        resolved = (find_repo_root(md_path) / target_path.lstrip("/")).resolve()
    else:
        resolved = (md_path.parent / target_path).resolve()
    if resolved.is_file():
        return "ok", str(resolved)
    return "broken", str(resolved)


def find_repair(md_path: Path, target: str) -> str | None:
    """Find a unique file while preserving the target's full non-parent suffix."""
    if classify(md_path, target)[0] != "broken":
        return None
    url = urlsplit(target)
    parts = list(Path(unquote(url.path)).parts)
    while parts and parts[0] in {"/", ".", ".."}:
        parts.pop(0)
    if not parts or any(part in SKIPPED_DIRS for part in parts):
        return None

    suffix = Path(*parts)
    repo_root = find_repo_root(md_path)
    candidates = set()
    for base in md_path.parents:
        for candidate in (base / suffix, base / "reviewed" / suffix):
            if candidate.is_file():
                candidates.add(candidate.resolve())
        if parts[0] == "reviewed" and (base / Path(*parts[1:])).is_file():
            candidates.add((base / Path(*parts[1:])).resolve())
        if base == repo_root:
            break
    if len(candidates) != 1:
        return None
    replacement = quote(os.path.relpath(candidates.pop(), md_path.parent), safe="/.-_~")
    if url.query:
        replacement += "?" + url.query
    if "#" in target:
        replacement += "#" + url.fragment
    return replacement


def repair_file(md_path: Path):
    """Repair uniquely resolved links and return (line, old_target, new_target)."""
    with md_path.open(encoding="utf-8", newline="") as handle:
        text = handle.read()
    repairs = []
    updated = text
    for start, end in sorted(image_link_spans(text), reverse=True):
        target = text[start:end]
        replacement = find_repair(md_path, target)
        if replacement is not None:
            repairs.append((text[:start].count("\n") + 1, target, replacement))
            updated = updated[:start] + replacement + updated[end:]
    if repairs:
        descriptor, name = tempfile.mkstemp(dir=md_path.parent, prefix=f".{md_path.name}.", suffix=".tmp")
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
                handle.write(updated)
                handle.flush()
                os.fsync(handle.fileno())
            temporary.chmod(md_path.stat().st_mode & 0o777)
            os.replace(temporary, md_path)
        finally:
            temporary.unlink(missing_ok=True)
    return list(reversed(repairs))


def check_file(md_path: Path):
    """Return (broken, external, ok_count) for this markdown file."""
    text = md_path.read_text(encoding="utf-8", errors="replace")
    broken, external, ok_count = [], [], 0
    for line, target in extract_image_links(text):
        status, detail = classify(md_path, target)
        if status == "ok":
            ok_count += 1
        elif status == "broken":
            broken.append((line, target, detail))
        else:
            external.append((line, target, status))
    return broken, external, ok_count


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "root",
        nargs="?",
        type=Path,
        default=Path("workspace"),
        help="root to scan for .md files (default: workspace)",
    )
    parser.add_argument(
        "--report-external",
        action="store_true",
        help="also list http(s)/data:/mailto:/fragment image links (skipped by default)",
    )
    parser.add_argument(
        "--include-hidden",
        action="store_true",
        help="scan other hidden dirs too (always skips _system, .stfolder, .stversions)",
    )
    parser.add_argument("--fix", action="store_true", help="repair uniquely resolved broken links without prompting")
    args = parser.parse_args(argv)

    total_files = total_broken = total_external = total_ok = total_fixed = 0
    repairable_files = []
    repairable_count = 0

    md_files = sorted(iter_md_files(args.root.resolve(), args.include_hidden))
    for md in md_files:
        total_files += 1
        repairs = repair_file(md) if args.fix else []
        total_fixed += len(repairs)
        broken, external, ok_count = check_file(md)
        total_ok += ok_count
        total_broken += len(broken)
        total_external += len(external)

        if broken:
            print(f"  ✗ {_relative_to(md, Path.cwd())}")
            if not args.fix:
                count = sum(find_repair(md, target) is not None for _, target, _ in broken)
                if count:
                    repairable_count += count
                    repairable_files.append(md)
        if external and args.report_external:
            print(f"  ~ {_relative_to(md, Path.cwd())}  ({len(external)} external/fragment links)")
            for line, target, status in external:
                print(f"    line {line}: {status.upper():<13} {target}")

    if repairable_files:
        try:
            answer = input(f"\nRepair {repairable_count} image link(s) in {len(repairable_files)} file(s)? [y/N] ")
        except (EOFError, KeyboardInterrupt):
            answer = ""
            print()
        if answer.strip().lower() in {"y", "yes"}:
            for md in repairable_files:
                before_broken, _, before_ok = check_file(md)
                repairs = repair_file(md)
                total_fixed += len(repairs)
                after_broken, _, after_ok = check_file(md)
                total_broken += len(after_broken) - len(before_broken)
                total_ok += after_ok - before_ok

    print("\n--- summary ---")
    print(f"files scanned : {total_files}")
    print(f"images ok     : {total_ok}")
    print(f"repaired refs : {total_fixed}")
    print(f"broken refs   : {total_broken}")
    print(f"external links: {total_external}")

    return 1 if total_broken else 0


if __name__ == "__main__":
    sys.exit(main())
