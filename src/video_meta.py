"""When a video file was recorded, read from its MP4 / QuickTime header (no ffprobe needed).

Two sources, best first:

* ``com.apple.quicktime.creationdate`` (iPhones and some Android phones): local time with a
  UTC offset, written when recording starts. Precision 1 s.
* ``mvhd`` creation time: seconds since 1904-01-01. Meant to be UTC, but some cameras write
  local time, and some write the moment recording stopped. Precision 1 s.

Either is good for putting two phones' videos roughly side by side (to a second or so), not
for frame-accurate sync: line those up by eye on something both cameras see.
"""

from __future__ import annotations

import struct
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import BinaryIO, Dict, Iterator, Optional, Tuple

EPOCH_1904 = datetime(1904, 1, 1, tzinfo=timezone.utc)
MAX_MOOV_BYTES = 64 * 1024 * 1024
CONTAINERS = {b"moov", b"udta", b"meta", b"trak", b"mdia"}


def _atoms(fh: BinaryIO, start: int, end: int) -> Iterator[Tuple[bytes, int, int]]:
    """(type, payload start, payload end) of each atom between ``start`` and ``end``."""
    pos = start
    while pos + 8 <= end:
        fh.seek(pos)
        head = fh.read(8)
        if len(head) < 8:
            return
        size, kind = struct.unpack(">I4s", head)
        hdr = 8
        if size == 1:
            ext = fh.read(8)
            if len(ext) < 8:
                return
            size = struct.unpack(">Q", ext)[0]
            hdr = 16
        elif size == 0:
            size = end - pos
        if size < hdr or pos + size > end:
            return
        yield kind, pos + hdr, pos + size
        pos += size


def _find(fh: BinaryIO, start: int, end: int, kind: bytes) -> Optional[Tuple[int, int]]:
    for k, a, b in _atoms(fh, start, end):
        if k == kind:
            return a, b
    return None


def _mvhd_time(fh: BinaryIO, a: int, b: int) -> Optional[datetime]:
    fh.seek(a)
    data = fh.read(min(b - a, 32))
    if len(data) < 8:
        return None
    version = data[0]
    if version == 1 and len(data) >= 12:
        secs = struct.unpack(">Q", data[4:12])[0]
    else:
        secs = struct.unpack(">I", data[4:8])[0]
    if secs <= 0:
        return None
    try:
        t = EPOCH_1904 + timedelta(seconds=secs)
    except OverflowError:
        return None
    return t if t.year >= 2000 else None  # unset clocks give 1904 / 1970-ish dates


def _quicktime_keys(fh: BinaryIO, meta: Tuple[int, int]) -> Dict[str, str]:
    """String values of an ``mdta``-style meta atom (keys + ilst)."""
    a, b = meta
    keys_at = _find(fh, a, b, b"keys")
    ilst_at = _find(fh, a, b, b"ilst")
    if not keys_at or not ilst_at:
        # Some files put a 4-byte version/flags before the children (ISO 'meta' is a full box).
        keys_at = _find(fh, a + 4, b, b"keys")
        ilst_at = _find(fh, a + 4, b, b"ilst")
        if not keys_at or not ilst_at:
            return {}
    fh.seek(keys_at[0])
    raw = fh.read(keys_at[1] - keys_at[0])
    if len(raw) < 8:
        return {}
    count = struct.unpack(">I", raw[4:8])[0]
    names, pos = [], 8
    for _ in range(count):
        if pos + 8 > len(raw):
            break
        size = struct.unpack(">I", raw[pos:pos + 4])[0]
        if size < 8:
            break
        names.append(raw[pos + 8:pos + size].decode("utf-8", "replace"))
        pos += size
    out: Dict[str, str] = {}
    for kind, ia, ib in _atoms(fh, *ilst_at):
        idx = struct.unpack(">I", kind)[0]
        if not 1 <= idx <= len(names):
            continue
        data = _find(fh, ia, ib, b"data")
        if not data:
            continue
        fh.seek(data[0])
        payload = fh.read(min(data[1] - data[0], 4096))
        if len(payload) > 8 and struct.unpack(">I", payload[:4])[0] == 1:  # type 1 = UTF-8
            out[names[idx - 1]] = payload[8:].decode("utf-8", "replace")
    return out


def _parse_iso(text: str) -> Optional[datetime]:
    text = text.strip().replace("Z", "+00:00")
    if len(text) >= 5 and text[-5] in "+-" and text[-3] != ":":  # +0300 -> +03:00
        text = text[:-2] + ":" + text[-2:]
    try:
        t = datetime.fromisoformat(text)
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def recorded_at(path: str | Path) -> Optional[Dict[str, str]]:
    """``{"at": ISO-8601 UTC, "source": "quicktime_creationdate" | "mvhd"}``, or None."""
    p = Path(path)
    try:
        size = p.stat().st_size
        with open(p, "rb") as fh:
            moov = _find(fh, 0, size, b"moov")
            if not moov or moov[1] - moov[0] > MAX_MOOV_BYTES:
                return None
            meta = _find(fh, moov[0], moov[1], b"meta")
            if meta:
                keys = _quicktime_keys(fh, meta)
                t = _parse_iso(keys.get("com.apple.quicktime.creationdate", ""))
                if t is not None:
                    return {"at": t.astimezone(timezone.utc).isoformat(), "source": "quicktime_creationdate"}
            mvhd = _find(fh, moov[0], moov[1], b"mvhd")
            if mvhd:
                t = _mvhd_time(fh, *mvhd)
                if t is not None:
                    return {"at": t.isoformat(), "source": "mvhd"}
    except (OSError, struct.error):
        return None
    return None
