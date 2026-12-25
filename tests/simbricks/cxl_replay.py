"""Prepare CPU data references, before caches, for the two-host SE runner."""
import gzip
import hashlib
import struct


def prepare(path, dest, host, placement, limit, window_size):
    # Offsets refer to the original region; never fold addresses modulo capacity.
    digest = hashlib.sha256()
    lines = set()
    pages = {}
    pattern = bytes([0x5a if host else 0xa5]) * 8
    records = ops = writes = size = span = checksum = 0
    opener = gzip.open if path.suffix == '.gz' else open
    with opener(path, 'rb') as src, dest.open('wb') as stream:
        for number, raw in enumerate(src, 1):
            digest.update(raw)
            fields = raw.partition(b'#')[0].split()
            if not fields:
                continue
            try:
                mode, addr, width = fields
                offset, width = int(addr, 0), int(width, 0)
                if mode not in (b'R', b'W') or not 1 <= width <= 64 or offset < 0:
                    raise ValueError('expected R/W nonnegative_offset size_in_1..64')
                if offset + width > min(window_size, 1 << 32):
                    raise ValueError('access outside selected CXL window')
            except ValueError as exc:
                raise ValueError(f'{path}:{number}: {exc}') from exc
            records += 1
            size += width
            span = max(span, offset + width)
            lines.update(range(offset // 64, (offset + width - 1) // 64 + 1))
            write = mode == b'W'
            while width:
                n = min(8, 1 << (width.bit_length() - 1))
                ops += 1
                if ops > 8_000_000:
                    raise ValueError('trace too large for SE local RAM; use --limit')
                writes += write
                stream.write(struct.pack('<IBBH', offset, n, write, 0))
                if placement == 'pool':
                    value = 0
                    for j in range(n):
                        page, idx = divmod(offset + j, 4096)
                        if page not in pages:
                            pages[page] = bytearray(4096)
                        if write:
                            pages[page][idx] = pattern[j]
                        else:
                            value |= pages[page][idx] << (8 * j)
                    if not write:
                        checksum = (checksum * 131 + value) % (1 << 64)
                offset += n
                width -= n
            if records == limit:
                break
    if not records:
        raise ValueError(f'{path}: no data references')
    mapped = (span + 4095) & ~4095
    if mapped > window_size:
        raise ValueError('page-aligned mapping exceeds CXL window')
    return dict(path=str(path.resolve()), input_prefix_sha256=digest.hexdigest(),
                placement=placement, records=records, ops=ops, writes=writes,
                bytes=size, unique_lines=len(lines), mapped_bytes=mapped,
                expected_hash=f'{checksum:016x}' if placement == 'pool' else None)
