#!/usr/bin/env python3
"""Export an external simulator UAPI using THLink public identifiers.

Only identifier names and comments change; types, field order, constants and
ioctl definitions keep the external kernel's ABI. The source stays untouched.
"""
from __future__ import annotations

import argparse
import re
from pathlib import Path


def detect_prefix(text: str) -> tuple[str, str]:
    candidates = []
    for prefix in re.findall(
        r"^\s*#\s*define\s+([A-Za-z][A-Za-z0-9_]*)_ABI_VERSION\b",
        text, re.MULTILINE,
    ):
        if re.search(
            rf"^\s*#\s*define\s+{re.escape(prefix)}_IOCTL_MAGIC\b",
            text, re.MULTILINE,
        ):
            candidates.append(prefix)
    if len(candidates) != 1:
        raise ValueError("expected one ABI prefix with *_ABI_VERSION and *_IOCTL_MAGIC")
    macro_prefix = candidates[0]
    structure = re.search(r"\bstruct\s+([A-Za-z][A-Za-z0-9_]*)_caps\b", text)
    if not structure or structure.group(1).lower() != macro_prefix.lower():
        raise ValueError("ABI macro and *_caps structure prefixes disagree")
    return macro_prefix, structure.group(1)


def discover_uapi(linux_source: Path) -> Path:
    candidates = []
    for header in sorted((linux_source / "include/uapi/linux").glob("*.h")):
        try:
            detect_prefix(header.read_text(encoding="utf-8"))
        except (ValueError, UnicodeError):
            continue
        candidates.append(header)
    if len(candidates) != 1:
        raise ValueError("expected one external simulator UAPI; specify --linux-uapi-header")
    return candidates[0]


def export_uapi(source: Path, destination: Path) -> dict[str, str]:
    text = source.read_text(encoding="utf-8")
    macro_prefix, structure_prefix = detect_prefix(text)
    license_id = re.search(r"SPDX-License-Identifier:\s*([^\r\n*]+)", text)
    # External comments may describe their own product. Preserve the license,
    # and generate a neutral copy containing only the public THLink names.
    text = re.sub(r"/\*.*?\*/|//[^\n]*",
                  lambda match: "\n" * match.group(0).count("\n") or " ",
                  text, flags=re.DOTALL)

    def rename(match: re.Match[str]) -> str:
        token = match.group(0)
        token = token.replace(macro_prefix, "THLinkSIM")
        if structure_prefix != macro_prefix:
            token = token.replace(structure_prefix, "THLinksim")
        return token

    text = re.sub(r"[A-Za-z_][A-Za-z0-9_]*", rename, text)
    license_line = (f"/* SPDX-License-Identifier: {license_id.group(1).strip()} */\n"
                    if license_id else "")
    text = license_line + "/* Generated from an external kernel UAPI. */\n" + text.lstrip()
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(text, encoding="utf-8")
    return {"source": str(source.resolve()), "macro_prefix": macro_prefix,
            "module_prefix": structure_prefix,
            "objects_config": f"CONFIG_{macro_prefix}_OBJECTS"}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--linux-source", type=Path)
    parser.add_argument("--linux-uapi-header", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--print-config-symbol", action="store_true")
    args = parser.parse_args()
    if args.linux_uapi_header is None and args.linux_source is None:
        parser.error("provide --linux-source or --linux-uapi-header")
    source = args.linux_uapi_header or discover_uapi(args.linux_source)
    if args.print_config_symbol:
        macro_prefix, _ = detect_prefix(source.read_text(encoding="utf-8"))
        print(f"CONFIG_{macro_prefix}_OBJECTS")
    else:
        if args.output is None:
            parser.error("provide --output")
        metadata = export_uapi(source, args.output)
        print(f"External UAPI: {metadata['source']} -> {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
