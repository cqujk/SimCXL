#!/usr/bin/env python3
"""Optionally preserve an official STREAM reference with provenance/SHA-256.

The executable driver does not depend on this download. No downloaded file
or provenance is reported as present until the transfer actually succeeds.
"""
import argparse
import hashlib
import json
from pathlib import Path
from urllib.request import urlopen


DEFAULT_URL = "https://www.cs.virginia.edu/stream/FTP/Code/stream.c"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=DEFAULT_URL)
    parser.add_argument("--sha256", help="Require this expected reference hash")
    parser.add_argument("--output", type=Path,
                        default=Path(__file__).with_name("upstream"))
    parser.add_argument("--timeout", type=float, default=20)
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error("timeout must be positive")
    data = urlopen(args.url, timeout=args.timeout).read()
    digest = hashlib.sha256(data).hexdigest()
    if args.sha256 and args.sha256.lower() != digest:
        raise RuntimeError("reference SHA-256 did not match the requested source")
    if b"STREAM" not in data or b"Copyright" not in data:
        raise RuntimeError("response does not resemble the licensed STREAM source")
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "stream.c").write_bytes(data)
    source = {"upstream_url": DEFAULT_URL, "download_url": args.url,
              "sha256": digest, "bytes": len(data)}
    (args.output / "source.json").write_text(json.dumps(source, indent=2) + "\n")
    print(json.dumps(source, indent=2))


if __name__ == "__main__":
    main()
