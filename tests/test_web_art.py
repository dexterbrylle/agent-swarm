"""Check the dashboard sprite contract without a runtime image dependency."""

import json
import re
import struct
import zlib
from pathlib import Path

import pytest

ART = Path(__file__).resolve().parents[1] / "web" / "src" / "art"
FAMILIES = ("claude", "codex", "agy", "pi", "lead")
POSES = ("idle", "working", "done", "failed")


def decode_sheet(data):
    """Read the sheets' indexed PNG format (two pixels per byte)."""
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    chunks = {}
    offset = 8
    while offset < len(data):
        size, tag = struct.unpack_from(">I4s", data, offset)
        start = offset + 8
        end = start + size
        payload = data[start:end]
        assert zlib.crc32(tag + payload) == struct.unpack_from(">I", data, end)[0]
        chunks[tag] = chunks.get(tag, b"") + payload
        offset = end + 4
    assert tag == b"IEND"
    width, height, *format_fields = struct.unpack(">IIBBBBB", chunks[b"IHDR"])
    assert (width, height) == (384, 256)
    assert format_fields == [4, 3, 0, 0, 0]

    colors = list(struct.iter_unpack("BBB", chunks[b"PLTE"]))
    alpha = chunks[b"tRNS"].ljust(len(colors), b"\xff")
    assert set(alpha) == {0, 255}
    palette = [(*rgb, a) for rgb, a in zip(colors, alpha, strict=True)]
    raw = zlib.decompress(chunks[b"IDAT"])
    stride = 1 + width // 2
    assert len(raw) == height * stride
    rows = []
    previous = bytes(stride - 1)
    for start in range(0, len(raw), stride):
        method = raw[start]
        assert method <= 4
        packed = bytearray(raw[start + 1 : start + stride])
        for i, value in enumerate(packed):
            left = packed[i - 1] if i else 0
            up = previous[i]
            corner = previous[i - 1] if i else 0
            if method == 4:  # Paeth picks the closest neighbor in this tie order.
                estimate = left + up - corner
                prediction = min((left, up, corner), key=lambda n: abs(n - estimate))
            else:
                prediction = (0, left, up, (left + up) // 2)[method]
            packed[i] = (value + prediction) % 256
        previous = packed
        rows.append([palette[index] for byte in packed for index in (byte >> 4, byte & 15)])
    return rows


@pytest.mark.parametrize("family", FAMILIES)
def test_sprite_sheet(family):
    data = (ART / f"art-{family}.png").read_bytes()
    assert len(data) <= 40 * 1024
    rows = decode_sheet(data)
    assert len({pixel for row in rows for pixel in row}) <= 32
    for top, bottom in zip(rows[::2], rows[1::2], strict=True):
        assert top == bottom
        assert top[::2] == top[1::2]

    seen = set()
    for y, pose in enumerate(POSES):
        for x in range(6):
            cell = tuple(
                tuple(row[x * 64 : (x + 1) * 64 : 2])
                for row in rows[y * 64 : (y + 1) * 64 : 2]
            )
            assert cell not in seen, (pose, x)
            seen.add(cell)
            occupied = [
                (i, j)
                for j, row in enumerate(cell)
                for i, pixel in enumerate(row)
                if pixel[3]
            ]
            assert occupied, (pose, x)
            assert all(0 < i < 31 and 0 < j < 31 for i, j in occupied), (pose, x)


def test_character_directory():
    cast = json.loads((ART / "characters.json").read_text(encoding="utf-8"))
    assert set(cast) == set(FAMILIES)
    ids = set()
    names = set()
    for family, entries in cast.items():
        assert isinstance(entries, list) and len(entries) == 6, family
        for entry in entries:
            assert set(entry) == {"id", "name", "personality", "lines"}
            assert re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", entry["id"])
            assert entry["id"] not in ids
            ids.add(entry["id"])
            name = entry["name"]
            assert isinstance(name, str) and name.strip()
            assert name.strip().casefold() not in names
            names.add(name.strip().casefold())
            assert isinstance(entry["personality"], str) and entry["personality"].strip()
            assert set(entry["lines"]) == set(POSES)
            for line in entry["lines"].values():
                assert isinstance(line, str) and line.strip()
                assert line.isprintable() and len(line) <= 40, (name, line)
