"""Qualitaets-Strang: vier Felder Opus · AAC 160 · MP3 320 · FLAC.

Stufe 1 Opus (YouTube, ~130 kbit/s) · 2 AAC 160 (SoundCloud) und sonstiges Verlustbehaftetes · 3 MP3 320 · 4 verlustfrei.
FLAC wird als Opus 256 gespeichert (Entscheidung 2): Opus ab 200 kbit/s gilt deshalb als Stufe 4 ("aus FLAC").
"""
from .i18n import tr

LOSSLESS_FMTS = ("flac", "alac", "wav", "aiff", "wavpack", "ape")   # library.info: WAVE/AIFF/WavPack/MonkeysAudio
LEVELS = [(1, "Opus", "opus"), (2, "AAC 160", "aac"), (3, "MP3 320", "mp3"), (4, "FLAC", "flac")]
NAMES = {n: label for n, label, _ in LEVELS}


def level(fmt: str | None, kbps: int | None) -> int:
    fmt, kbps = (fmt or "").lower(), kbps or 0
    if not fmt:
        return 0
    if fmt in LOSSLESS_FMTS or (fmt == "opus" and kbps >= 200):
        return 4
    if fmt == "mp3" and kbps >= 300:
        return 3
    if fmt in ("aac", "mp3") or (fmt == "vorbis" and kbps >= 150):
        return 2
    return 1


def label(fmt: str | None, kbps: int | None) -> str:
    fmt = (fmt or "").lower()
    if not fmt:
        return "–"
    if fmt == "opus" and (kbps or 0) >= 200:
        return f"opus {kbps} " + tr("(aus FLAC)")
    return f"{fmt} {kbps}" if kbps else fmt


# SQL-Ausdruck derselben Regeln (fuer Filter und Verteilung direkt in der DB)
SQL_LEVEL = """CASE
  WHEN format IS NULL OR format='' THEN 0
  WHEN format IN ('flac','alac','wav','aiff','wavpack','ape') OR (format='opus' AND COALESCE(bitrate,0)>=200) THEN 4
  WHEN format='mp3' AND COALESCE(bitrate,0)>=300 THEN 3
  WHEN format IN ('aac','mp3') OR (format='vorbis' AND COALESCE(bitrate,0)>=150) THEN 2
  ELSE 1 END"""
