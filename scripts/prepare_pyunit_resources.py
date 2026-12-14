#!/usr/bin/env python3
"""Cache the three tiny official fixtures used by gem5 Python unit tests.

Run with host Python 3 before tests/run_pyunit.py. No guest kernel, disk
image, or other simulation resource is downloaded. Valid cache entries are
used without network access; --offline fails if a fixture is missing.
"""

import argparse
import hashlib
import io
import os
from pathlib import Path
import sys
import tarfile
import tempfile
import urllib.request


REPO = Path(__file__).resolve().parents[1]
CACHE = REPO / "tests" / "gem5" / "resources"
BASE_URL = "https://dist.gem5.org/dist/develop/"
FILE_RESOURCES = (
    (
        "looppoint-pinpoint-csv-resource",
        "pinpoints/x86-matrix-multiply-omp-100-8-global-pinpoints-20230127",
        13542,
        "199ab22dd463dc70ee2d034bfe045082",
    ),
    (
        "looppoint-json-restore-resource-region-1-example",
        "looppoints/x86-matrix-multiply-omp-100-8-looppoint-json-20230128",
        7495,
        "efb85ebdf90c5cee655bf2e05ae7692a",
    ),
)
SIMPOINT_PATH = CACHE / "simpoint-directory-example"
SIMPOINT_URL = "simpoints/x86-print-this-15000-simpoints-20221013.tar"
SIMPOINT_TAR_SIZE = 10240
SIMPOINT_TAR_MD5 = "99811ff1d3c965872397bc3b740542c1"
SIMPOINT_DIR_MD5 = "3fcffe3956c8a95e3fb82e232e2b41fb"
SIMPOINT_MEMBERS = {
    "simpoint.simpt": (9, "e0149fc1a4481984fa6772eeec874179"),
    "simpoint.weight": (16, "6bb214435948f27318b77a6f0fb9d476"),
}


def digest(data):
    return hashlib.md5(data).hexdigest()


def validate_bytes(data, size, md5, label):
    actual_md5 = digest(data)
    if len(data) != size or actual_md5 != md5:
        raise RuntimeError(
            f"Invalid {label}: bytes={len(data)}, md5={actual_md5}; "
            f"expected bytes={size}, md5={md5}"
        )


def cached(path, size, md5):
    if path.is_symlink():
        raise RuntimeError(f"Refusing to replace or follow cached symlink: {path}")
    if not path.exists():
        return False
    if not path.is_file() or path.stat().st_size != size:
        raise RuntimeError(f"Existing cache entry has unexpected type/size; preserved: {path}")
    try:
        validate_bytes(path.read_bytes(), size, md5, str(path))
    except RuntimeError as exc:
        raise RuntimeError(f"Existing mismatched cache entry preserved: {path}\n{exc}") from exc
    return True


def download(relative_url, size, md5, offline):
    if offline:
        raise RuntimeError(f"Missing cached fixture in --offline mode: {relative_url}")
    url = BASE_URL + relative_url
    print(f"Download {url} ({size} bytes)", flush=True)
    request = urllib.request.Request(url, headers={"User-Agent": "SimTHLink-pyunit-fixtures/1"})
    with urllib.request.urlopen(request, timeout=30) as response:
        length = response.headers.get("Content-Length")
        if length is not None and int(length) != size:
            raise RuntimeError(f"Unexpected Content-Length for {url}: {length}")
        # Every transfer has an exact known bound, far below 10 MB.
        data = response.read(size + 1)
    validate_bytes(data, size, md5, url)
    return data


def atomic_install(path, data, size, md5):
    validate_bytes(data, size, md5, str(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            prefix=".pyunit-fixture-", dir=path.parent, delete=False
        ) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write(data)
            temporary.flush()
            os.fsync(temporary.fileno())
        try:
            # Atomic installation without overwriting an existing destination.
            os.link(temporary_path, path)
        except FileExistsError:
            if not cached(path, size, md5):
                raise RuntimeError(f"Cache entry appeared during installation: {path}")
        print(f"Verified {path}: {size} bytes, md5={md5}", flush=True)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def prepare_simpoints(offline):
    if SIMPOINT_PATH.is_symlink() or (
        SIMPOINT_PATH.exists() and not SIMPOINT_PATH.is_dir()
    ):
        raise RuntimeError(f"Existing non-directory cache entry preserved: {SIMPOINT_PATH}")
    present = {
        name: cached(SIMPOINT_PATH / name, size, md5)
        for name, (size, md5) in SIMPOINT_MEMBERS.items()
    }
    if not all(present.values()):
        data = download(SIMPOINT_URL, SIMPOINT_TAR_SIZE, SIMPOINT_TAR_MD5, offline)
        # Do not extract paths, links, or any unspecified archive members.
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
            members = archive.getmembers()
            if len(members) != len(SIMPOINT_MEMBERS) or {
                member.name for member in members
            } != set(SIMPOINT_MEMBERS):
                raise RuntimeError("Unexpected members in official SimPoint fixture")
            payloads = {}
            for member in members:
                size, md5 = SIMPOINT_MEMBERS[member.name]
                if not member.isfile() or member.size != size:
                    raise RuntimeError(f"Unexpected SimPoint member type/size: {member.name}")
                with archive.extractfile(member) as stream:
                    payload = stream.read(size + 1)
                validate_bytes(payload, size, md5, member.name)
                payloads[member.name] = payload
            for name, payload in payloads.items():
                if not present[name]:
                    size, md5 = SIMPOINT_MEMBERS[name]
                    atomic_install(SIMPOINT_PATH / name, payload, size, md5)

    directory_hash = hashlib.md5()
    for name, (size, md5) in sorted(SIMPOINT_MEMBERS.items()):
        if not cached(SIMPOINT_PATH / name, size, md5):
            raise RuntimeError(f"Missing SimPoint member after preparation: {name}")
        directory_hash.update(name.encode())
        directory_hash.update((SIMPOINT_PATH / name).read_bytes())
    if directory_hash.hexdigest() != SIMPOINT_DIR_MD5:
        raise RuntimeError("Unexpected combined SimPoint fixture hash")
    extras = sorted(path.name for path in SIMPOINT_PATH.iterdir() if path.name not in SIMPOINT_MEMBERS)
    if extras:
        print(f"Preserved unrelated SimPoint directory entries: {extras}", flush=True)
    print(f"Cache verified {SIMPOINT_PATH}: fixture md5_dir={SIMPOINT_DIR_MD5}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true", help="require an already populated cache")
    args = parser.parse_args()

    # Validate all preexisting single-file targets before installing anything.
    present = {
        name: cached(CACHE / name, size, md5)
        for name, _, size, md5 in FILE_RESOURCES
    }
    for name, relative_url, size, md5 in FILE_RESOURCES:
        target = CACHE / name
        if present[name]:
            print(f"Cache hit {target}: {size} bytes, md5={md5}", flush=True)
        else:
            payload = download(relative_url, size, md5, args.offline)
            atomic_install(target, payload, size, md5)
    prepare_simpoints(args.offline)
    print("Python unit-test fixtures ready; no guest images downloaded.", flush=True)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError, ValueError, tarfile.TarError) as error:
        print(f"Fixture preparation failed: {error}", file=sys.stderr)
        sys.exit(1)
