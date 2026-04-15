#!/usr/bin/env python3
"""Build a renamed backup of 1491.50 using native names from rdr_natives Lua namespaces.

"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Dict, Iterable, List, Tuple
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

GITHUB_API_NAMESPACES = "https://api.github.com/repos/Sarbatore/rdr_natives/contents/namespaces?ref=main"
INVOKE_HASH_RE = re.compile(r"Citizen\.InvokeNative\s*\(\s*(0[xX][0-9A-Fa-f]+)")
FUNCTION_RE = re.compile(
    r"\b(local\s+)?function\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(",
    flags=re.IGNORECASE,
)
HEX_DIGITS = set("0123456789abcdefABCDEF")


def log(message: str) -> None:
    # Flush each line so users can see progress in real time on long runs.
    print(message, flush=True)


def http_get_text(url: str) -> str:
    req = Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "rdr2-native-backup-script",
        },
    )
    with urlopen(req, timeout=30) as response:
        charset = response.headers.get_content_charset() or "utf-8"
        return response.read().decode(charset, errors="replace")


def list_lua_files() -> List[Tuple[str, str]]:
    payload = json.loads(http_get_text(GITHUB_API_NAMESPACES))
    lua_files: List[Tuple[str, str]] = []

    for entry in payload:
        if entry.get("type") != "file":
            continue
        name = entry.get("name", "")
        if not name.endswith(".lua"):
            continue
        download_url = entry.get("download_url")
        if not download_url:
            continue
        lua_files.append((name, download_url))

    return sorted(lua_files)


def normalize_hash(value: str) -> str:
    return "0x" + value[2:].upper()


def pascal_to_upper_snake(name: str) -> str:
    s1 = re.sub(r"(.)([A-Z][a-z]+)", r"\1_\2", name)
    s2 = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s1)
    return s2.upper()


def to_c_symbol(lua_name: str) -> str:
    return "_" + pascal_to_upper_snake(lua_name)


def extract_hash_mappings(lua_content: str) -> Dict[str, str]:
    mapping: Dict[str, str] = {}

    matches = list(FUNCTION_RE.finditer(lua_content))
    for idx, match in enumerate(matches):
        is_local = bool(match.group(1))
        fn_name = match.group(2)

        if is_local:
            continue
        if fn_name.lower().startswith("n_0x"):
            continue

        start = match.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(lua_content)
        block = lua_content[start:end]

        hash_match = INVOKE_HASH_RE.search(block)
        if not hash_match:
            continue

        native_hash = normalize_hash(hash_match.group(1))
        mapping.setdefault(native_hash, fn_name)

    return mapping


def build_symbol_map(hash_to_name: Dict[str, str]) -> Dict[str, str]:
    return {native_hash: to_c_symbol(fn_name) for native_hash, fn_name in hash_to_name.items()}


def collect_global_named_natives(progress: bool = True) -> Tuple[Dict[str, str], List[str]]:
    hash_to_name: Dict[str, str] = {}
    conflicts: List[str] = []

    lua_files = list_lua_files()
    total = len(lua_files)
    if progress:
        log(f"[1/3] Downloading and parsing {total} namespace files from GitHub...")

    for idx, (filename, url) in enumerate(lua_files, start=1):
        content = http_get_text(url)
        partial = extract_hash_mappings(content)

        for native_hash, fn_name in partial.items():
            existing = hash_to_name.get(native_hash)
            if existing and existing != fn_name:
                conflicts.append(
                    f"{native_hash}: keeping '{existing}', ignoring '{fn_name}' from {filename}"
                )
                continue
            hash_to_name[native_hash] = fn_name

        if progress and (idx == total or idx % 25 == 0):
            log(f"  - Namespaces processed: {idx}/{total}")

    return hash_to_name, conflicts


def replace_hash_literals(text: str, hash_to_symbol: Dict[str, str], cache: Dict[str, str]) -> Tuple[str, int]:
    pieces: List[str] = []
    copy_start = 0
    search_pos = 0
    changed = 0
    text_length = len(text)

    while True:
        prefix_pos = text.find("_0", search_pos)
        if prefix_pos == -1:
            break

        if prefix_pos > 0 and (text[prefix_pos - 1].isalnum() or text[prefix_pos - 1] == "_"):
            search_pos = prefix_pos + 1
            continue

        if prefix_pos + 2 >= text_length or text[prefix_pos + 2] not in "xX":
            search_pos = prefix_pos + 1
            continue

        end = prefix_pos + 3
        while end < text_length and text[end] in HEX_DIGITS:
            end += 1

        if end == prefix_pos + 3 or (end < text_length and (text[end].isalnum() or text[end] == "_")):
            search_pos = prefix_pos + 1
            continue

        token = text[prefix_pos:end]
        replacement = cache.get(token)
        if replacement is None:
            native_hash = normalize_hash(token[1:])
            replacement = hash_to_symbol.get(native_hash, token)
            cache[token] = replacement

        pieces.append(text[copy_start:prefix_pos])
        pieces.append(replacement)
        if replacement != token:
            changed += 1
        copy_start = end
        search_pos = end

    pieces.append(text[copy_start:])
    return "".join(pieces), changed


def copy_and_replace(
    source_dir: Path,
    output_dir: Path,
    hash_to_name: Dict[str, str],
    overwrite: bool,
    progress: bool = True,
) -> Tuple[int, int]:
    if not source_dir.exists() or not source_dir.is_dir():
        raise FileNotFoundError(f"Source directory not found: {source_dir}")

    if output_dir.exists():
        if not overwrite:
            raise FileExistsError(
                f"Output directory already exists: {output_dir}. Use --overwrite to replace it."
            )
        if progress:
            log(f"[2/3] Removing existing output directory: {output_dir}")
        shutil.rmtree(output_dir)

    if progress:
        log(f"[2/3] Copying source tree from {source_dir} to {output_dir}...")
    shutil.copytree(source_dir, output_dir)

    if not hash_to_name:
        return 0, 0

    hash_to_symbol = build_symbol_map(hash_to_name)
    if not hash_to_symbol:
        return 0, 0

    files_changed = 0
    replacements_total = 0
    c_files = list(output_dir.rglob("*.c"))
    total_c_files = len(c_files)
    replacement_cache: Dict[str, str] = {}

    if progress:
        log(f"[3/3] Replacing native hashes in {total_c_files} .c files...")

    for idx, c_file in enumerate(c_files, start=1):
        original_bytes = c_file.read_bytes()
        original_text = original_bytes.decode("latin-1")
        updated_text, count = replace_hash_literals(original_text, hash_to_symbol, replacement_cache)

        if count > 0:
            c_file.write_bytes(updated_text.encode("latin-1"))
            files_changed += 1
            replacements_total += count

        if progress and (idx == total_c_files or idx % 200 == 0):
            log(f"  - .c files processed: {idx}/{total_c_files}")

    return files_changed, replacements_total


def save_mapping_report(output_dir: Path, hash_to_name: Dict[str, str], conflicts: Iterable[str]) -> None:
    report_path = output_dir / "native_hash_mapping.json"
    report = {
        "count": len(hash_to_name),
        "mappings": {
            native_hash: {
                "luaName": fn_name,
                "cName": to_c_symbol(fn_name),
            }
            for native_hash, fn_name in sorted(hash_to_name.items())
        },
        "conflicts": list(conflicts),
    }
    report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Create a renamed backup of RDR2 decompiled scripts")
    parser.add_argument(
        "--source",
        default="1491.50",
        help="Local source directory to copy (default: 1491.50)",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Backup directory (default: <source>_backup_natives)",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Delete output directory if it already exists",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress progress logs during long-running stages",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    source_dir = Path(args.source)
    output_dir = Path(args.output) if args.output else Path(f"{source_dir.name}_backup_natives")
    show_progress = not args.quiet
    started_at = time.perf_counter()

    try:
        hash_to_name, conflicts = collect_global_named_natives(progress=show_progress)
        files_changed, replacements_total = copy_and_replace(
            source_dir=source_dir,
            output_dir=output_dir,
            hash_to_name=hash_to_name,
            overwrite=args.overwrite,
            progress=show_progress,
        )
        save_mapping_report(output_dir, hash_to_name, conflicts)
    except (HTTPError, URLError) as exc:
        print(f"Network error while downloading lua files: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # Keep script practical for command-line usage.
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(f"Downloaded and parsed mappings: {len(hash_to_name)}")
    print(f"Backup created at: {output_dir}")
    print(f".c files updated: {files_changed}")
    print(f"Hash replacements applied: {replacements_total}")
    print(f"Elapsed time: {time.perf_counter() - started_at:.1f}s")

    if conflicts:
        print(f"Conflicts encountered: {len(conflicts)}")
        print("See native_hash_mapping.json for details.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
