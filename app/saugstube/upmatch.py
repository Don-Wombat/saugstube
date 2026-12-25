"""Abgleich fuer den Upgrade-Scan: wer ist der Kuenstler, wonach wird gesucht, passt ein Release (mit Grund, wenn nicht).

Rework 2026-11-08 (Nutzer: "viele Songs finde ich bei Hinzufuegen in besserer Qualitaet, der Scan findet sie nicht"). Gefunden:
- Releases ohne Format im Namen ("Kuenstler-Album-WEB-2019") galten als unpassend; das Format steht aber oft nur in der
  Prowlarr-Kategorie (3040 = Lossless). Unbekanntes Format ist jetzt erlaubt, die Pruefung nach dem Download entscheidet.
- YouTube/SoundCloud-Metadaten: Kuenstler ist oft der Kanal ("KraftklubVEVO", Label, Promo-Kanal), der echte Kuenstler steht
  im Titel ("Kuenstler - Titel"). Daraus werden mehrere Annahmen (Ident) gebildet.
- Kuenstlerabgleich verlangte Woerter ab 3 Zeichen ("K.I.Z", "AC/DC", "M83" fielen durch) und scheiterte an Akzenten
  ("Beyoncé" / "Beyonce"), "&" / "and" und Compilations ("VA-...").
- Eine einzige Suchanfrage je Titel; jetzt bis zu drei (Kuenstler + Titel, Hauptkuenstler + Titel, nur Titel).
"""
import difflib
import re
import unicodedata
from dataclasses import dataclass, field

from . import albums
from .i18n import tr

STOP = {"the", "and", "der", "die", "das", "und", "feat", "featuring", "ft", "official", "video", "audio", "music", "lyrics",
        "lyric", "version", "original", "mix", "radio", "edit", "extended", "remastered", "remaster", "with", "von", "les", "los"}
# Zusaetze ohne Klammern, die bei YouTube/SoundCloud am Titel haengen
TITLE_JUNK = re.compile(r"\s*(\||//|#|【|「).*$|\b(official\s+(music\s+)?video|official\s+audio|lyrics?\s+video|visuali[sz]er|"
                        r"free\s+(dl|download)|out\s+now|premiere|full\s+hd|\bhq\b|\bhd\b|\b4k\b|clip\s+officiel)\b", re.I)
CHANNEL_JUNK = re.compile(r"\s*(-\s*topic|vevo|official|offiziell|music|records|tv)\s*$", re.I)
ARTIST_SPLIT = re.compile(r"\s+(?:feat\.?|ft\.?|featuring|&|x|×|and|und|vs\.?|with|,)\s+|\s*,\s*", re.I)
# Video in Audio-Kategorien ("DVDRip-x264", "DTS Video Clip"): enthaelt keine Audiodateien (Auswertung 2026-11-08)
VIDEO = re.compile(r"\b(dvd(rip|r|9|5)?|bd(rip)?|blu-?ray|x26[45]|h\.?26[45]|hevc|xvid|divx|1080[pi]|720p|2160p|4k|uhd|web-?rip|hdtv|"
                   r"mkv|mp4|avi|video\s*clips?|music\s*videos?|concert\s*film|ntsc|pal)\b", re.I)
VA = re.compile(r"^(va|v\.a\.|various( artists)?)\b", re.I)
LOSSLESS_CATS, MP3_CATS = {3040}, {3010}


def fold(s: str) -> str:
    """Kleinschreibung, ohne Akzente, & -> and, Satzzeichen und _ . als Leerzeichen."""
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).lower().replace("&", " and ").replace("ß", "ss")
    return re.sub(r"[\W_]+", " ", s).strip()


def compact(s: str) -> str:
    return fold(s).replace(" ", "")


def words(s: str) -> list[str]:
    return [w for w in fold(s).split() if len(w) >= 2 and w not in STOP]


def base_title(artist: str, title: str) -> str:
    """Titel ohne Kuenstlernamen, ohne Klammerzusaetze (Remix, feat., Official Video) und ohne Kanal-Zusaetze."""
    t = re.sub(r"[\(\[\{][^\)\]\}]*[\)\]\}]", " ", title or "")
    t = TITLE_JUNK.sub(" ", t)

    def tidy(x: str) -> str:
        x = re.sub(r"\b(feat|ft)\.?\s.*$", " ", x, flags=re.I)
        return re.sub(r"\s+", " ", x).strip(" -–—:")
    out = tidy(re.sub(rf"(?<!\w){re.escape(artist)}(?!\w)", " ", t, flags=re.I)) if artist else ""   # ganze Woerter: "Muse" nicht aus "Muscle"
    return out or tidy(t)   # Titel heisst wie der Kuenstler ("Black Sabbath – Black Sabbath"): nicht leer zuruecklassen


def clean_artist(a: str) -> str:
    a = unicodedata.normalize("NFKC", a or "").strip()               # "DUEJA， KXXMA" (breites Komma) trennt sonst nicht
    a = re.sub(r"^\d{1,2}\.\s+(?=\S)", "", a)                        # "1. Blue Swede" (Nummer aus einer Titelliste)
    a = re.sub(r"(?<=[a-z])VEVO$", "", a)                            # "KraftklubVEVO"
    return CHANNEL_JUNK.sub("", a).strip(" -–")


def split_artists(a: str) -> list[str]:
    return [p.strip() for p in ARTIST_SPLIT.split(a or "") if p and p.strip()]


@dataclass
class Ident:
    artist: str
    title: str                     # voller Titel (mit Fassung, z. B. "Track (X Remix)") fuer die Fassungspruefung
    base: str = ""                 # Titel ohne Zusaetze fuer Suche und Vergleich
    artists: list[str] = field(default_factory=list)

    def __post_init__(self):
        self.base = self.base or base_title(self.artist, self.title)
        self.artists = self.artists or split_artists(self.artist)


def identify(artist: str, title: str, channel: str = "") -> list[Ident]:
    """Annahmen ueber Kuenstler und Titel, wahrscheinlichste zuerst."""
    artist, title = clean_artist(artist or channel), (title or "").strip()
    out: list[Ident] = []
    m = re.match(r"^(.+?)\s+[-–—]\s+(.+)$", TITLE_JUNK.sub("", title))
    if m:
        left, right = m.group(1).strip(), m.group(2).strip()
        if artist and compact(artist) and compact(artist) in compact(left):
            out.append(Ident(left, right))            # "A & B - Titel" mit Kuenstler A: der linke Teil ist vollstaendiger
        elif artist and compact(artist) and compact(artist) in compact(right) and not compact(artist) in compact(left):
            out.append(Ident(artist, left))           # vertauscht ("Titel - Kuenstler")
        else:
            out.append(Ident(left, right))            # Kanal ist Label/Promo, der Kuenstler steht im Titel
            if artist:
                out.append(Ident(artist, title))
    if not out:
        out.append(Ident(artist, title))
    seen, uniq = set(), []
    for i in out:
        key = (compact(i.artist), compact(i.base))
        if key not in seen and i.base:
            seen.add(key)
            uniq.append(i)
    return uniq


def clean_query(q: str) -> str:
    """Suchbegriff ohne Satzzeichen, an denen Indexer scheitern (auch typografische aus MusicBrainz: ’ “ ‐)."""
    q = re.sub(r"[\"'!?¿¡*:;,’‘“”´`]+", " ", (q or "").replace("‐", "-").replace("–", "-"))
    return re.sub(r"\s+", " ", q).strip()


def _add(out: list[str], q: str) -> None:
    q = clean_query(q)
    if q and q.lower() not in (x.lower() for x in out):
        out.append(q)


# ASCII-Schreibweise fuer Indexer: Release-Namen im Usenet sind fast immer ASCII
# ("Die.Aerzte", "Kesha", "Pink"), die Suche ging aber mit "Die Ärzte", "Ke$ha", "P!nk" (-> "P nk") an Prowlarr. 25 % der
# Titel ohne Treffer hatten solche Zeichen (Auswertung 2026-11-29).
_TRANSLIT = str.maketrans({"Ä": "Ae", "Ö": "Oe", "Ü": "Ue", "ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss", "ẞ": "SS",
                           "Ø": "O", "ø": "o", "Æ": "AE", "æ": "ae", "Œ": "OE", "œ": "oe", "Ł": "L", "ł": "l", "Đ": "D",
                           "đ": "d", "Þ": "Th", "þ": "th", "Ð": "D", "ð": "d", "ı": "i"})


def ascii_name(q: str) -> str:
    """Suchbegriff in ASCII: Umlaute umschreiben (Ä -> Ae), Akzente weg (Ÿ -> Y), Vollbreite normalisieren, "$"/"!" zwischen
    Buchstaben als s/i lesen (Ke$ha, P!nk), am Wortende weglassen (bbno$), uebrige Zeichen (†, Emoji, unsichtbare) weg."""
    q = unicodedata.normalize("NFKC", q or "").translate(_TRANSLIT)
    q = re.sub(r"(?<=[A-Za-z])\$(?=[A-Za-z])", "s", q)
    q = re.sub(r"(?<=[A-Za-z])!(?=[A-Za-z])", "i", q)
    q = unicodedata.normalize("NFKD", q)
    q = "".join(c for c in q if not unicodedata.combining(c))
    q = re.sub(r"[^\x20-\x7E]+", " ", q).replace("$", " ")
    return clean_query(q)


def with_ascii(raw: list[str], limit: int | None = None) -> list[str]:
    """Suchen (aus den unbereinigten Begriffen, sonst waere "P!nk" schon "P nk"), jede direkt gefolgt von ihrer
    ASCII-Schreibweise, wenn die abweicht (kostet nur dann eine Abfrage mehr). limit zaehlt nur die Originale."""
    seen: list[str] = []
    out: list[str] = []
    for q in raw:
        before = len(seen)
        _add(seen, q)
        if len(seen) == before:
            continue                      # gleiche Suche wie eine fruehere
        if limit is not None and len(seen) > limit:
            break
        _add(out, q)
        _add(out, ascii_name(q))
    return out


def with_spellings(names: list[str]) -> list[str]:
    """Namen fuer den Abgleich mit Release-Namen: jeder wie geschrieben, dahinter seine ASCII-Schreibweise, wenn die beim
    Vergleich abweicht. Sonst verwarf der Abgleich genau die Treffer der ASCII-Suche ("Die Ärzte" -> "diearzte" gegen
    "Die.Aerzte" -> "dieaerzte", "P!nk" -> "pnk" gegen "Pink"; Review 2026-12-05)."""
    out: list[str] = []
    for n in names:
        for v in (n, ascii_name(n)):
            if v and compact(v) and compact(v) not in (compact(x) for x in out):
                out.append(v)
    return out


def _title_ok(i: Ident) -> bool:
    return len(words(i.base)) >= 2 and len(compact(i.base)) >= 8


def title_queries(idents: list[Ident], limit: int = 1) -> list[str]:
    """Nur der Titel, wenn er eindeutig genug ist: ein Wort allein ("Heartbreak") liefert nur Rauschen."""
    return with_ascii([i.base for i in idents if _title_ok(i)], limit)


def queries(idents: list[Ident], limit: int = 3, title_only: bool = True) -> list[str]:
    """Suchanfragen wie von Hand: Kuenstler + Titel, Hauptkuenstler + Titel, nur Titel (title_only, wenn eindeutig genug).
    Der Upgrade-Scan fragt die Titel-Suche getrennt ab (title_queries), erst nach der Album-Suche.
    limit zaehlt die Originale; jede bekommt ihre ASCII-Variante dahinter, wenn die abweicht."""
    raw = [f"{i.artist} {i.base}" for i in idents]
    raw += [f"{i.artists[0]} {i.base}" for i in idents if len(i.artists) > 1]
    if title_only:
        raw += [i.base for i in idents if _title_ok(i)]
    return with_ascii(raw, limit)


def release_format(title: str, categories=None) -> tuple[str | None, int]:
    """Format aus dem Release-Namen, sonst aus der Prowlarr-Kategorie (3040 Lossless). (None, 0) = unbekannt."""
    fmt, level = albums.release_format(title)
    if level:
        return fmt, level
    ids = set()
    for c in categories or []:
        if isinstance(c, dict):
            ids.add(c.get("id"))
            ids.update(s.get("id") for s in c.get("subCategories") or [] if isinstance(s, dict))
        elif isinstance(c, int):
            ids.add(c)
    if ids & LOSSLESS_CATS:
        return "FLAC", 4
    return None, 0


def _artist_part(release: str) -> str:
    """Kuenstler im Release-Namen: Szene-Format "Kuenstler-Titel-...-GRUPPE" bzw. "Kuenstler - Titel"; Jahr/Format vorne weg."""
    t = re.sub(r"^\s*([\(\[]\s*(\d{4}|flac|mp3)[^\)\]]*[\)\]]\s*)+", "", (release or "").replace("_", " "), flags=re.I)
    parts = re.split(r"\s+[-–]\s+", t, maxsplit=1)
    if len(parts) == 1:
        parts = t.split("-", 1)
    return parts[0]


def artist_match(artist: str, release: str) -> str:
    """'front' (Kuenstler vorne), 'any' (irgendwo im Namen), 'va' (Compilation), '' (fehlt)."""
    if not artist:
        return ""
    part = _artist_part(release)
    candidates = with_spellings([artist] + split_artists(artist)[:1])   # "Die Ärzte" passt auch zu "Die.Aerzte-..."

    def found(a: str, hay: str) -> bool:
        # kurze Namen ("A", "K.I.Z", "M83") nur als ganzes Wort, sonst trifft "a" jedes Release
        ca, hw = compact(a), fold(hay).split()
        if not ca:
            return False
        if len(ca) >= 4 and ca in compact(hay):
            return True
        aw = fold(a).split()
        return bool(aw) and (ca in hw or " ".join(aw) in " ".join(hw) and all(w in hw for w in aw))
    if any(found(a, part) for a in candidates):
        return "front"
    anywhere = any(found(a, release) for a in candidates)
    if VA.match(fold(release)):
        # Compilation nur, wenn der Kuenstler im Namen steht: "VA-Cups (...)" war eine Fassung von Jean Simone, nicht vom
        # gesuchten Kuenstler (Scan 2026-11-08); der Titel allein reicht nicht
        return "va" if anywhere else ""
    return "any" if anywhere else ""


def title_match(base: str, release: str) -> bool:
    return any(_title_match(b, release) for b in with_spellings([base]))


def _title_match(base: str, release: str) -> bool:
    tw = words(base)
    if not tw:
        return bool(compact(base)) and compact(base) in compact(release)
    rel = fold(release).split()
    return sum(w in rel for w in tw) / len(tw) >= 0.6 or (len(compact(base)) >= 5 and compact(base) in compact(release))


@dataclass
class Verdict:
    score: float | None
    reason: str = ""               # Grund, wenn unpassend: format, fremd, kuenstler, fassung
    fmt: str | None = None
    level: int = 0


REASONS = {"video": "Video statt Musik", "format": "Format zu schlecht", "fremd": "Karaoke/Cover/Tribute", "kuenstler": "anderer Künstler",
           "fassung": "andere Fassung", "versucht": "schon versucht"}


# Klammerzusaetze im Release-Namen, die dieselbe Aufnahme meinen. Alles andere ("(chill)", "(30th Anniversary)") ist oft
# eine andere Fassung: kein Ausschluss, aber Abzug, damit die schlichte Veroeffentlichung gewinnt.
PLAIN_BRACKET = re.compile(r"^\W*(feat|ft|featuring|with|prod|from|theme|aus dem|bonus|incl|explicit|clean|single|ep|lp|album|"
                           r"original|radio|extended|deluxe|expanded|special|limited|vinyl|cd[sm]?|vls|web|flac|mp3|digital|promo|"
                           r"import|reissue|mono|stereo|\d)|\b(edition|remaster(ed)?|version|mix|edit|bit|khz|kbps|records?)\b", re.I)
PENALTY_VARIANT = 12     # groesser als eine Formatstufe (10): die richtige Aufnahme in MP3 320 schlaegt die fragliche in FLAC
PENALTY_ARTIST = {"front": 0, "any": 12, "va": 6}   # "any": anderer Kuenstler vorne, gesuchter nur erwaehnt (oft Cover)


def odd_brackets(release: str, ident: Ident) -> list[str]:
    """Klammerzusaetze im Release-Namen, die weder zum gesuchten Titel gehoeren noch dieselbe Aufnahme meinen."""
    own = set(fold(f"{ident.title} {ident.artist}").split())
    out = []
    for g in re.findall(r"[\(\[]([^\)\]]+)[\)\]]", (release or "").replace("_", " ")):
        if PLAIN_BRACKET.search(g) or set(fold(g).split()) <= own:
            continue
        out.append(g.strip())
    return out


def same_artist(want: str, *tagged: str) -> bool:
    """Steht der gesuchte Kuenstler in den Tags der Datei (Kuenstler, Album-Kuenstler)? Ohne Tags: ja (nicht pruefbar).
    Einer der gesuchten Kuenstler reicht ("Timbaland, Keri Hilson" / "Timbaland feat. Keri Hilson"); kleine Abweichungen
    der Schreibweise ("P!nk" / "Pink", "Ke$ha" / "Kesha") zaehlen als gleich."""
    have = [x for x in tagged if x and compact(x) and compact(x) not in ("va", "various", "variousartists", "verschiedene",
                                                                         "verschiedeneinterpreten", "unknownartist")]
    wants = [w for w in dict.fromkeys([want] + split_artists(want)) if compact(w)]
    if not have or not wants:
        return True
    pool = []
    for h in have:
        pool += [h] + split_artists(h)
    for w in wants:
        cw = compact(w)
        for h in pool:
            ch = compact(h)
            if cw == ch or (len(cw) >= 4 and cw in ch) or (len(ch) >= 4 and ch in cw) \
                    or difflib.SequenceMatcher(None, cw, ch).ratio() >= 0.8:
                return True
    return False


def evaluate(r: dict, ident: Ident, min_level: int = 3) -> Verdict:
    """Passung eines Prowlarr-Treffers fuer einen Titel. Unbekanntes Format ist erlaubt (Pruefung nach dem Download)."""
    from .upgrades import _version_tags, other_act, version_ok   # Regeln fuer Fassung/Fremd-Darbietung bleiben dort
    name = r.get("title") or ""
    fmt, level = release_format(name, r.get("categories"))
    if level and level < min_level:
        return Verdict(None, "format", fmt, level)
    if other_act(name, f"{ident.artist} {ident.title}"):
        return Verdict(None, "fremd", fmt, level)
    if VIDEO.search(name.replace("_", " ").replace(".", " ")) and not re.search(r"flac|mp3|\baac\b|alac", name, re.I):
        return Verdict(None, "video", fmt, level)
    am = artist_match(ident.artist, name)
    th = title_match(ident.base, name)
    if not am or (am in ("any", "va") and not th):
        return Verdict(None, "kuenstler", fmt, level)
    # Gesuchter Remix: nur pruefen, wenn der Titel im Namen steht (im Album steht der Remixer nicht im Release-Namen).
    # Gesuchtes Original: immer ("Kuenstler-Remixes Vol. 2", "Kuenstler-Live in Berlin" enthalten es nicht).
    if (th or not _version_tags(ident.title)) and not version_ok(ident.title, name, ident.artist)[0]:
        return Verdict(None, "fassung", fmt, level)
    size_gb = (r.get("size") or 0) / 1e9
    score = (level or 3) * 10 - (5 if not level else 0) + (8 if th else 0) + min(r.get("grabs") or 0, 50) / 25 \
        - (3 if size_gb > 3 else 0) - PENALTY_ARTIST[am] - (PENALTY_VARIANT if odd_brackets(name, ident) else 0)
    return Verdict(score, "", fmt, level)


def summary(counts: dict, hits: int) -> str:
    if not hits:
        return tr("keine Treffer im Usenet")
    parts = [f"{n}× {REASONS.get(k, k)}" for k, n in sorted(counts.items(), key=lambda x: -x[1]) if n]
    return f"{hits} Treffer, keiner passt" + (f" ({', '.join(parts)})" if parts else "")
