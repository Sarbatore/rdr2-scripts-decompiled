#!/usr/bin/env python3
"""Build a renamed backup of 1491.50 using native names from rdr_natives Lua namespaces.

Workflow:
1) Download every .lua file in https://github.com/Sarbatore/rdr_natives/tree/main/namespaces
2) Extract non-local function names that do NOT start with N_0x/N_0X
3) Map each wrapper to its Citizen.InvokeNative(0x...) hash
4) Copy source folder to a backup folder and replace hash literals in .c files
   with UPPER_SNAKE_CASE symbols derived from Lua PascalCase names
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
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


def collect_global_named_natives() -> Tuple[Dict[str, str], List[str]]:
    hash_to_name: Dict[str, str] = {}
    conflicts: List[str] = []

    for filename, url in list_lua_files():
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

    return hash_to_name, conflicts


def build_replacer(hash_to_name: Dict[str, str]):
    if not hash_to_name:
        return None, None

    ordered_hashes = sorted(hash_to_name.keys(), key=len, reverse=True)
    prefixed_hashes = ["_" + h for h in ordered_hashes]
    pattern = re.compile(
        r"\b(?:" + "|".join(re.escape(h) for h in prefixed_hashes) + r")\b",
        re.IGNORECASE,
    )

    def repl(match: re.Match[str]) -> str:
        norm = normalize_hash(match.group(0)[1:])
        fn_name = hash_to_name[norm]
        return to_c_symbol(fn_name)

    return pattern, repl


def copy_and_replace(
    source_dir: Path,
    output_dir: Path,
    hash_to_name: Dict[str, str],
    overwrite: bool,
) -> Tuple[int, int]:
    if not source_dir.exists() or not source_dir.is_dir():
        raise FileNotFoundError(f"Source directory not found: {source_dir}")

    if output_dir.exists():
        if not overwrite:
            raise FileExistsError(
                f"Output directory already exists: {output_dir}. Use --overwrite to replace it."
            )
        shutil.rmtree(output_dir)

    shutil.copytree(source_dir, output_dir)

    pattern, repl = build_replacer(hash_to_name)
    if not pattern:
        return 0, 0

    files_changed = 0
    replacements_total = 0

    for c_file in output_dir.rglob("*.c"):
        original_bytes = c_file.read_bytes()
        original_text = original_bytes.decode("latin-1")
        updated_text, count = pattern.subn(repl, original_text)

        if count > 0:
            c_file.write_bytes(updated_text.encode("latin-1"))
            files_changed += 1
            replacements_total += count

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
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    source_dir = Path(args.source)
    output_dir = Path(args.output) if args.output else Path(f"{source_dir.name}_backup_natives")

    try:
        hash_to_name, conflicts = collect_global_named_natives()
        files_changed, replacements_total = copy_and_replace(
            source_dir=source_dir,
            output_dir=output_dir,
            hash_to_name=hash_to_name,
            overwrite=args.overwrite,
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

    if conflicts:
        print(f"Conflicts encountered: {len(conflicts)}")
        print("See native_hash_mapping.json for details.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
