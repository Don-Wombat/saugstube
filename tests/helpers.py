"""Hilfen fuer Tests: minimale gueltige FLAC-Datei ohne ffmpeg (nur STREAMINFO, mutagen kann sie lesen und taggen)."""
import struct
from pathlib import Path


def make_flac(path: Path, seconds: int = 120, rate: int = 44100) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    samples = seconds * rate
    # 20 Bit Rate | 3 Bit Kanaele-1 | 5 Bit Bits-1 | 36 Bit Samples
    packed = (rate << 44) | (1 << 41) | (15 << 36) | samples
    info = struct.pack(">HH", 4096, 4096) + b"\0\0\0" + b"\0\0\0" + packed.to_bytes(8, "big") + b"\0" * 16
    path.write_bytes(b"fLaC" + bytes([0x80, 0, 0, len(info)]) + info)
    return path
