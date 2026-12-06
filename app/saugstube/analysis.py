"""Pruefungen fuer Upgrades: Klangvergleich per Fingerabdruck, Erkennung falscher FLACs, Hoerproben.

- Fingerabdruck: Chromaprint (fpcalc -raw), je 32-Bit-Wert ~0,12 s. Vergleich ueber die beste Verschiebung (+-60 Werte, ~7 s):
  Anteil gleicher Bits. Gleiche Aufnahme ~0,85-1,0, verschiedene Stuecke ~0,5. Schwelle FP_OK (ermittelt mit Testpaaren,
  bei Bedarf in der .env anpassen).
- Spektrum: 60 s Mono-PCM per ffmpeg, gemitteltes Leistungsspektrum (numpy-FFT). Gesucht wird eine Abbruchkante: der Pegel
  faellt um >= 20 dB und bleibt bis 21,5 kHz unten. Liegt sie unter 19 kHz, ist das FLAC vermutlich aus einer MP3
  (128 kbit/s: ~16-17 kHz, 192: ~18-19 kHz, 320 und Opus: ~20 kHz; echtes FLAC: keine Kante). Mit echter Musik geprueft
  (2026-11-07): FLAC aus MP3 128 -> Kante bei 16,5 kHz, FLAC aus Opus -> 20 kHz.
- Hoerproben: 30 s ab 40 % der Laenge, AAC 128 kbit/s in .m4a (spielt in allen Browsern).
"""
import logging
import os
import subprocess
from pathlib import Path

import numpy as np

from .config import settings

log = logging.getLogger("saugstube.analysis")
FP_OK = float(os.environ.get("FP_OK", "0.75"))
CUTOFF_SUSPECT_KHZ = 19.0


def fingerprint(path: Path, seconds: int = 180) -> list[int] | None:
    try:
        r = subprocess.run(["fpcalc", "-raw", "-length", str(seconds), str(path)], capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return None
    for line in r.stdout.splitlines():
        if line.startswith("FINGERPRINT="):
            return [int(x) & 0xFFFFFFFF for x in line.split("=", 1)[1].split(",") if x]
    return None


def compare(a: list[int] | None, b: list[int] | None, max_shift: int = 60, min_overlap: int = 40) -> float | None:
    """Anteil gleicher Bits (0..1) bei der besten Verschiebung; None, wenn zu wenig Daten."""
    if not a or not b:
        return None
    x, y = np.array(a, dtype=np.uint32), np.array(b, dtype=np.uint32)
    best = None
    for shift in range(-max_shift, max_shift + 1):
        xs, ys = (x[shift:], y) if shift >= 0 else (x, y[-shift:])
        n = min(len(xs), len(ys))
        if n < min_overlap:
            continue
        diff = np.bitwise_xor(xs[:n], ys[:n])
        bits = np.unpackbits(diff.view(np.uint8)).sum()
        score = 1.0 - bits / (n * 32)
        best = score if best is None or score > best else best
    return None if best is None else round(float(best), 3)


def _pcm(path: Path, start: float, seconds: int = 60, rate: int = 44100) -> np.ndarray | None:
    cmd = ["ffmpeg", "-nostdin", "-loglevel", "error", "-ss", f"{start:.1f}", "-t", str(seconds), "-i", str(path),
           "-ac", "1", "-ar", str(rate), "-f", "f32le", "-"]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode or not r.stdout:
        return None
    return np.frombuffer(r.stdout, dtype=np.float32)


def spectrum_cutoff(path: Path, length: float | None = None) -> dict | None:
    """{'cutoff_khz', 'drop_db', 'suspect'}; None, wenn nicht messbar."""
    rate, n = 44100, 8192
    pcm = _pcm(path, max(0.0, (length or 0) * 0.25), 60, rate)
    if pcm is None or len(pcm) < n * 8:
        return None
    frames = len(pcm) // n
    win = np.hanning(n).astype(np.float32)
    spec = np.zeros(n // 2 + 1)
    for i in range(frames):
        spec += np.abs(np.fft.rfft(pcm[i * n:(i + 1) * n] * win)) ** 2
    db = 10 * np.log10(spec / frames + 1e-20)
    freqs = np.fft.rfftfreq(n, 1 / rate)
    level = lambda lo, hi: float(np.median(db[(freqs >= lo) & (freqs < hi)]))  # noqa: E731
    # Abbruchkante: erste Frequenz ab 12 kHz, ueber der der Pegel um >= 20 dB unter dem der 1,5 kHz davor liegt und dort bleibt
    for f0 in range(12000, 21500, 250):
        before = level(f0 - 1500, f0)
        after = max(level(f, f + 250) for f in range(f0 + 500, 21500, 250)) if f0 + 500 < 21500 else before
        if before - after >= 20:
            cutoff = round(f0 / 1000, 2)
            return {"cutoff_khz": cutoff, "drop_db": round(before - after, 1), "suspect": cutoff < CUTOFF_SUSPECT_KHZ}
    return {"cutoff_khz": 22.0, "drop_db": 0.0, "suspect": False}


def preview(path: Path, dest: Path, length: float | None = None) -> bool:
    dest.parent.mkdir(parents=True, exist_ok=True)
    start = max(0.0, (length or 60) * 0.4)
    tmp = dest.with_name(f".{dest.name}.tmp")
    cmd = ["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-ss", f"{start:.1f}", "-t", "30", "-i", str(path), "-vn",
           "-ac", "2", "-c:a", "aac", "-b:a", "128k", "-f", "mp4", str(tmp)]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return False
    if r.returncode:
        tmp.unlink(missing_ok=True)
        return False
    os.replace(tmp, dest)
    return True


def preview_path(name: str) -> Path:
    """Nur Dateinamen aus dem eigenen Ordner (kein Pfad von aussen)."""
    p = (settings.previews_dir / os.path.basename(name)).resolve()
    if p.parent != settings.previews_dir.resolve():
        raise ValueError("ungueltige Hoerprobe")
    return p
