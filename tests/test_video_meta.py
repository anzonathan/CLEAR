"""Recording time from MP4 / QuickTime headers (src.video_meta)."""

from __future__ import annotations

import struct
from datetime import datetime, timezone

from src.video_meta import EPOCH_1904, recorded_at


def atom(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), kind) + payload


def mvhd(t: datetime) -> bytes:
    secs = int((t - EPOCH_1904).total_seconds())
    return atom(b"mvhd", b"\x00\x00\x00\x00" + struct.pack(">II", secs, secs) + b"\x00" * 88)


def apple_meta(value: str) -> bytes:
    key = b"com.apple.quicktime.creationdate"
    keys = atom(b"keys", b"\x00\x00\x00\x00" + struct.pack(">I", 1) + struct.pack(">I4s", 8 + len(key), b"mdta") + key)
    data = atom(b"data", struct.pack(">II", 1, 0) + value.encode())
    ilst = atom(b"ilst", atom(struct.pack(">I", 1), data))
    return atom(b"meta", atom(b"hdlr", b"\x00" * 24) + keys + ilst)


def write(tmp_path, moov_children: bytes, moov_last=True):
    ftyp = atom(b"ftyp", b"qt  \x00\x00\x00\x00qt  ")
    mdat = atom(b"mdat", b"\x00" * 1000)
    moov = atom(b"moov", moov_children)
    p = tmp_path / "v.mov"
    p.write_bytes(ftyp + (mdat + moov if moov_last else moov + mdat))
    return p


def test_quicktime_creationdate_wins_and_keeps_offset(tmp_path):
    p = write(tmp_path, mvhd(datetime(2026, 11, 4, 13, 40, tzinfo=timezone.utc)) + apple_meta("2026-11-04T16:28:22+0300"))
    assert recorded_at(p) == {"at": "2026-11-04T13:28:22+00:00", "source": "quicktime_creationdate"}


def test_mvhd_fallback_with_moov_first(tmp_path):
    p = write(tmp_path, mvhd(datetime(2026, 11, 4, 9, 0, 5, tzinfo=timezone.utc)), moov_last=False)
    assert recorded_at(p) == {"at": "2026-11-04T09:00:05+00:00", "source": "mvhd"}


def test_unset_or_unreadable(tmp_path):
    assert recorded_at(write(tmp_path, mvhd(EPOCH_1904.replace(year=1904)))) is None
    junk = tmp_path / "junk.mp4"
    junk.write_bytes(b"not a video at all")
    assert recorded_at(junk) is None
    assert recorded_at(tmp_path / "missing.mp4") is None
