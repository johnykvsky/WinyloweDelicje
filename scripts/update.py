#!/usr/bin/env python3
"""
Winylowe Delicje — Meeting database updater script.

Usage:
  python3 scripts/update.py [--force]
      Default mode:
      1) Reads update/update.json.
      2) Checks for a double run against the last meeting in js/data.js.
      3) Fetches missing metadata (releaseYear, genre, durationSeconds, cover)
         from existing data, curated lists, iTunes, Deezer, and MusicBrainz.
      4) Downloads and optimizes album covers to assets/covers/.
      5) Displays summary in the terminal.
      6) Updates update/update.json with the enriched data.

  python3 scripts/update.py --run
      Execution mode:
      1) Validates update/update.json for all required fields and existing covers.
      2) Checks for a double run.
      3) Appends the new meeting to js/data.js with incremented id, number, and spotkanie.
      4) Displays confirmation.
"""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import unicodedata
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple
from PIL import Image

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UPDATE_JSON_PATH = os.path.join(BASE_DIR, "update", "update.json")
DATA_JS_PATH = os.path.join(BASE_DIR, "js", "data.js")
COVERS_DIR = os.path.join(BASE_DIR, "assets", "covers")

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
TARGET_MIN_SIDE = 200
JPEG_QUALITY = 85

CANONICAL_GENRES = [
    "Blues",
    "Folk",
    "Hard Rock",
    "Inne",
    "Jazz",
    "Metal",
    "Musical",
    "Muzyka elektroniczna",
    "Muzyka klasyczna",
    "OST",
    "Poezja śpiewana",
    "Pop",
    "Rock",
    "Rock progresywny",
]

MONTH_MAP = {
    "styczeń": 1, "stycznia": 1, "styczen": 1, "styczniu": 1,
    "luty": 2, "lutego": 2, "lutym": 2,
    "marzec": 3, "marca": 3, "marcu": 3,
    "kwiecień": 4, "kwietnia": 4, "kwiecien": 4, "kwietniu": 4,
    "maj": 5, "maja": 5, "maju": 5,
    "czerwiec": 6, "czerwca": 6, "czerwcu": 6,
    "lipiec": 7, "lipca": 7, "lipcu": 7,
    "sierpień": 8, "sierpnia": 8, "sierpien": 8, "sierpniu": 8,
    "wrzesień": 9, "września": 9, "wrzesien": 9, "wrześniu": 9,
    "październik": 10, "października": 10, "pazdziernik": 10, "październiku": 10,
    "listopad": 11, "listopada": 11, "listopadzie": 11,
    "grudzień": 12, "grudnia": 12, "grudzien": 12, "grudniu": 12,
}

# Curated durations for specific releases (seconds)
CURATED_DURATIONS_SEC: Dict[Tuple[str, str], int] = {
    ("Czesław Niemen", "Enigmatic"): 38 * 60 + 26,
    ("Dave Brubeck", "Time Out"): 38 * 60 + 35,
    ("Dave Brubeck Quartet", "Time Out"): 38 * 60 + 35,
    ("The Dave Brubeck Quartet", "Time Out"): 38 * 60 + 35,
}

# Known overrides for search queries
CANONICAL_OVERRIDES: Dict[Tuple[str, str], Tuple[str, str]] = {
    ("Czesław Niemen oraz Akwarele", "Dziwny Jest Ten Świat"): ("Czesław Niemen", "Dziwny jest ten świat"),
    ("Czesław Niemen oraz Akwarele", "Sukces"): ("Czesław Niemen", "Sukces"),
    ("Dave Brubeck", "Time Out"): ("The Dave Brubeck Quartet", "Time Out"),
}

VERIFIED_DIRECT_URLS: Dict[Tuple[str, str], str] = {
    ("Dave Brubeck", "Time Out"): "https://cdn-images.dzcdn.net/images/cover/b4feccfbc112a63f3934663a3c8fafc0/1000x1000-000000-80-0-0.jpg",
    ("The Dave Brubeck Quartet", "Time Out"): "https://cdn-images.dzcdn.net/images/cover/b4feccfbc112a63f3934663a3c8fafc0/1000x1000-000000-80-0-0.jpg",
}


def norm(s: str) -> str:
    if not s:
        return ""
    pl_map = str.maketrans("ąćęłńóśźżĄĆĘŁŃÓŚŹŻ", "acelnoszzacelnoszz")
    s = s.translate(pl_map)
    s = unicodedata.normalize("NFD", s)
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    s = s.lower()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def tokens(s: str) -> set:
    n = norm(s)
    stop = {"the", "and", "of", "in", "to", "a", "an", "for", "on", "at", "by", "with", "oraz"}
    toks = {t for t in n.split() if t not in stop and len(t) > 1}
    return toks if toks else (set(n.split()) if n else set())


def artist_matches(expected_artist: str, candidate_artist: str) -> bool:
    cand_norm = norm(candidate_artist)
    exp_norm = norm(expected_artist)
    if not cand_norm or not exp_norm:
        return False
    banned = ["tribute", "karaoke", "lullaby", "8-bit", "twinkle", "backing track"]
    for bad in banned:
        if bad in cand_norm and bad not in exp_norm:
            return False
    if exp_norm == cand_norm or exp_norm in cand_norm or cand_norm in exp_norm:
        return True
    exp_toks = tokens(expected_artist)
    cand_toks = tokens(candidate_artist)
    if exp_toks and cand_toks and len(exp_toks & cand_toks) >= min(2, len(exp_toks)):
        return True
    return False


def album_matches(expected_album: str, candidate_album: str) -> bool:
    cand_norm = norm(candidate_album)
    exp_norm = norm(expected_album)
    if not cand_norm or not exp_norm:
        return False
    for bad in ["tribute", "karaoke", "lullaby", "8 bit", "in the style"]:
        if bad in cand_norm and bad not in exp_norm:
            return False
    cand_clean = re.sub(
        r"\b(remaster(ed)?|deluxe|expanded|anniversary|edition|version|bonus|special|legacy)\b",
        "",
        cand_norm,
    ).strip()
    cand_clean = re.sub(r"\s+", " ", cand_clean)
    if cand_clean == exp_norm or exp_norm in (cand_norm, cand_clean):
        # Check that candidate does not contain distinct sequel/unrelated words
        banned_extras = {"further", "another", "part", "vol", "volume", "trio", "greatest"}
        cand_toks = tokens(cand_clean)
        exp_toks = tokens(expected_album)
        if any(b in cand_toks and b not in exp_toks for b in banned_extras):
            return False
        return True

    banned_extras = {"further", "another", "part", "vol", "volume", "live", "trio", "greatest"}
    cand_toks = tokens(candidate_album)
    exp_toks = tokens(expected_album)
    if any(b in cand_toks and b not in exp_toks for b in banned_extras):
        return False

    if (exp_norm in cand_norm or cand_clean in exp_norm) and len(cand_clean) >= max(2, len(exp_norm) // 2):
        if len(exp_toks) <= 2 and cand_toks != exp_toks:
            return False
        return True

    if exp_toks and cand_toks:
        overlap = exp_toks & cand_toks
        if len(overlap) == len(exp_toks) and len(cand_toks) == len(exp_toks):
            return True
    return False


def slugify(artist: str, album: str) -> str:
    raw = f"{artist}-{album}".lower()
    pl_map = str.maketrans("ąćęłńóśźż", "acelnoszz")
    raw = raw.translate(pl_map)
    slug = re.sub(r"[^a-z0-9]+", "-", raw).strip("-")
    h = hashlib.md5(f"{artist}|{album}".encode("utf-8")).hexdigest()[:8]
    return f"{slug[:60]}-{h}"


def format_duration(seconds: int) -> str:
    if not seconds:
        return "0:00"
    m = seconds // 60
    s = seconds % 60
    return f"{m}:{s:02d}"


def parse_meeting_date(meeting_str: str) -> Tuple[Optional[str], Optional[str]]:
    """Extract (year, month_number_str) from strings like 'Listopad 2026', '2026-11', '11.2026'."""
    if not meeting_str:
        return None, None
    s = meeting_str.strip()

    # Look for 4-digit year
    year_match = re.search(r"\b(19\d\d|20\d\d)\b", s)
    year = year_match.group(1) if year_match else None

    # Check words for Polish month names
    tokens_lower = [t.lower() for t in re.findall(r"[A-Za-zżźćńółęąśŻŹĆĄŚĘŁÓŃ]+", s)]
    month = None
    for tok in tokens_lower:
        if tok in MONTH_MAP:
            month = str(MONTH_MAP[tok])
            break

    # If no word matched, look for numeric month 1-12
    if not month:
        nums = [m for m in re.findall(r"\b([1-9]|0[1-9]|1[0-2])\b", s) if m != year]
        if nums:
            month = str(int(nums[0]))

    return year, month


def map_genre_to_canonical(raw_genre: str) -> Optional[str]:
    if not raw_genre:
        return None
    g = raw_genre.strip()
    if g in CANONICAL_GENRES:
        return g

    g_lower = g.lower()
    if any(k in g_lower for k in ["cool jazz", "jazz", "bop", "swing", "modal jazz", "hard bop", "fusion"]):
        return "Jazz"
    if any(k in g_lower for k in ["blues", "delta blues", "chicago blues"]):
        return "Blues"
    if any(k in g_lower for k in ["progressive rock", "prog rock", "prog-rock", "art rock", "symphonic rock"]):
        return "Rock progresywny"
    if any(k in g_lower for k in ["hard rock", "classic hard rock"]):
        return "Hard Rock"
    if any(k in g_lower for k in ["metal", "heavy metal", "thrash", "death metal"]):
        return "Metal"
    if any(k in g_lower for k in ["electronic", "ambient", "synth", "techno", "electro", "berlin-school", "krautrock"]):
        return "Muzyka elektroniczna"
    if any(k in g_lower for k in ["classical", "klasyczna", "symphony", "orchestra", "concerto", "baroque", "chopin"]):
        return "Muzyka klasyczna"
    if any(k in g_lower for k in ["soundtrack", "original motion picture"]) or re.search(r"\b(ost|score)\b", g_lower):
        return "OST"
    if any(k in g_lower for k in ["musical"]):
        return "Musical"
    if any(k in g_lower for k in ["poezja śpiewana", "poezja spiewana"]):
        return "Poezja śpiewana"
    if any(k in g_lower for k in ["folk"]):
        return "Folk"
    if re.search(r"\bpop\s*[/&-]\s*rock\b|\brock\s*[/&-]\s*pop\b", g_lower):
        return "Rock"
    if any(k in g_lower for k in ["pop", "disco", "dance"]):
        return "Pop"
    if any(k in g_lower for k in ["rock", "rock & roll"]):
        return "Rock"

    return "Inne"


def fetch_json(url: str, timeout: int = 10) -> Optional[dict]:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception:
        return None


def optimize_image_file(filepath: str) -> bool:
    """Resize image to min-side TARGET_MIN_SIDE (200px) and save as high-quality progressive RGB JPEG."""
    try:
        with Image.open(filepath) as img:
            w, h = img.size
            if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                rgba = img.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (25, 28, 36))
                bg.paste(rgba, mask=rgba.split()[3])
                img = bg
            elif img.mode != "RGB":
                img = img.convert("RGB")

            short_side = min(w, h)
            if short_side > TARGET_MIN_SIDE:
                scale = TARGET_MIN_SIDE / float(short_side)
                new_w = max(TARGET_MIN_SIDE, int(round(w * scale)))
                new_h = max(TARGET_MIN_SIDE, int(round(h * scale)))
                img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)

            tmp_path = filepath + ".tmp.jpg"
            img.save(tmp_path, format="JPEG", quality=JPEG_QUALITY, optimize=True, progressive=True)
        os.replace(tmp_path, filepath)
        return True
    except Exception as e:
        print(f"  [!] Błąd optymalizacji okładki {filepath}: {e}")
        return False


def download_and_optimize_image(url: str, dest_path: str) -> bool:
    """Download to a temp file, optimize it, and only then move it into place.

    On any failure the temp file is removed, so no broken or partial cover
    is left at dest_path (and an existing cover there is kept intact).
    """
    os.makedirs(os.path.dirname(dest_path), exist_ok=True)
    part_path = dest_path + ".part"

    def _valid_download() -> bool:
        return os.path.exists(part_path) and os.path.getsize(part_path) >= 1000

    try:
        ok = False
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=15) as resp, open(part_path, "wb") as f:
                f.write(resp.read())
            ok = _valid_download()
        except Exception:
            ok = False

        if not ok:
            try:
                subprocess.run(
                    ["curl", "-fsSL", "-A", USER_AGENT, "-o", part_path, url],
                    check=True,
                    timeout=15,
                )
                ok = _valid_download()
            except Exception:
                ok = False

        if not ok or not optimize_image_file(part_path):
            return False
        os.replace(part_path, dest_path)
        return True
    finally:
        for leftover in (part_path, part_path + ".tmp.jpg"):
            if os.path.exists(leftover):
                try:
                    os.remove(leftover)
                except OSError:
                    pass


def search_itunes(artist: str, album: str) -> Dict[str, Any]:
    res: Dict[str, Any] = {}
    s_art, s_alb = CANONICAL_OVERRIDES.get((artist, album), (artist, album))
    for country in ("PL", "US", "GB"):
        q = urllib.parse.quote(f"{s_art} {s_alb}")
        url = f"https://itunes.apple.com/search?term={q}&country={country}&entity=album&limit=10"
        data = fetch_json(url)
        if not data:
            continue
        for r in data.get("results", []):
            cand_art = r.get("artistName", "")
            cand_alb = r.get("collectionName", "")
            if (artist_matches(artist, cand_art) or artist_matches(s_art, cand_art)) and (
                album_matches(album, cand_alb) or album_matches(s_alb, cand_alb)
            ):
                art_url = r.get("artworkUrl100", "")
                if art_url:
                    res["cover_url"] = art_url.replace("100x100bb", "600x600bb")
                rel_date = r.get("releaseDate", "")
                if rel_date and len(rel_date) >= 4:
                    res["releaseYear"] = rel_date[:4]
                genre = r.get("primaryGenreName", "")
                if genre:
                    res["genre_raw"] = genre

                coll_id = r.get("collectionId")
                if coll_id:
                    songs_data = fetch_json(f"https://itunes.apple.com/lookup?id={coll_id}&entity=song")
                    if songs_data:
                        total_ms = sum(
                            int(item.get("trackTimeMillis", 0))
                            for item in songs_data.get("results", [])
                            if item.get("wrapperType") == "track"
                        )
                        if total_ms > 0:
                            res["durationSeconds"] = total_ms // 1000
                return res
    return res


def search_deezer(artist: str, album: str) -> Dict[str, Any]:
    res: Dict[str, Any] = {}
    s_art, s_alb = CANONICAL_OVERRIDES.get((artist, album), (artist, album))
    for raw_q in (f'artist:"{s_art}" album:"{s_alb}"', f'artist:"{artist}" album:"{album}"', f"{s_art} {s_alb}"):
        q = urllib.parse.quote(raw_q)
        url = f"https://api.deezer.com/search/album?q={q}&limit=5"
        data = fetch_json(url)
        if not data:
            continue
        for r in data.get("data", []):
            cand_art = (r.get("artist") or {}).get("name", "")
            cand_alb = r.get("title", "")
            if (artist_matches(artist, cand_art) or artist_matches(s_art, cand_art)) and (
                album_matches(album, cand_alb) or album_matches(s_alb, cand_alb)
            ):
                alb_id = r.get("id")
                if alb_id:
                    detail = fetch_json(f"https://api.deezer.com/album/{alb_id}")
                    if detail:
                        res["cover_url"] = detail.get("cover_xl") or detail.get("cover_big")
                        rel_date = detail.get("release_date", "")
                        if rel_date and len(rel_date) >= 4:
                            res["releaseYear"] = rel_date[:4]
                        dur = int(detail.get("duration") or 0)
                        if dur > 0:
                            res["durationSeconds"] = dur
                        genres_data = (detail.get("genres") or {}).get("data", [])
                        if genres_data:
                            res["genre_raw"] = genres_data[0].get("name", "")
                        return res
    return res


def search_musicbrainz(artist: str, album: str) -> Dict[str, Any]:
    res: Dict[str, Any] = {}
    s_art, s_alb = CANONICAL_OVERRIDES.get((artist, album), (artist, album))
    for query_str in (
        f'artist:"{s_art}" AND releasegroup:"{s_alb}"',
        f'artist:"{artist}" AND releasegroup:"{album}"',
    ):
        q = urllib.parse.quote(query_str)
        url = f"https://musicbrainz.org/ws/2/release-group/?query={q}&fmt=json&limit=5"
        data = fetch_json(url)
        if not data:
            continue
        for rg in data.get("release-groups", []):
            rg_id = rg.get("id")
            rg_title = rg.get("title", "")
            ac = rg.get("artist-credit", [])
            cand_art = " ".join(
                c.get("name", "") or (c.get("artist") or {}).get("name", "")
                for c in ac
                if isinstance(c, dict)
            )
            if (artist_matches(artist, cand_art) or artist_matches(s_art, cand_art)) and (
                album_matches(album, rg_title) or album_matches(s_alb, rg_title)
            ):
                first_rel = rg.get("first-release-date", "")
                if first_rel and len(first_rel) >= 4:
                    res["releaseYear"] = first_rel[:4]
                caa_url = f"https://coverartarchive.org/release-group/{rg_id}/front-500"
                try:
                    req = urllib.request.Request(caa_url, headers={"User-Agent": USER_AGENT})
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        if resp.status == 200:
                            res["cover_url"] = caa_url
                except Exception:
                    pass
                tags = rg.get("tags", [])
                if tags:
                    res["genre_raw"] = tags[0].get("name", "")
                return res
    return res


def read_data_js() -> List[dict]:
    if not os.path.exists(DATA_JS_PATH):
        raise FileNotFoundError(f"Missing {DATA_JS_PATH}")
    with open(DATA_JS_PATH, "r", encoding="utf-8") as f:
        text = f.read()
    prefix = "window.WINYLOWE_DATA = "
    idx = text.find(prefix)
    if idx == -1:
        raise ValueError(f"Could not find '{prefix}' in {DATA_JS_PATH}")
    json_str = text[idx + len(prefix):].rstrip().rstrip(";")
    return json.loads(json_str)


def write_data_js(meetings: List[dict]):
    with open(DATA_JS_PATH, "w", encoding="utf-8") as f:
        f.write("// Winylowe Delicje — meetings and albums dataset (covers, genres, durations)\n")
        f.write("window.WINYLOWE_DATA = " + json.dumps(meetings, ensure_ascii=False, indent=2) + ";\n")


def check_double_run(update_albums: List[dict], meetings: List[dict]) -> Tuple[bool, Optional[dict]]:
    """Compare update_albums with the last non-special meeting albums."""
    last_meeting = None
    for m in reversed(meetings):
        if not m.get("isSpecial"):
            last_meeting = m
            break

    if not last_meeting:
        return False, None

    last_albums = [
        (norm(a.get("artist", "")), norm(a.get("album", "")))
        for a in last_meeting.get("albums", [])
    ]
    cur_albums = [
        (norm(a.get("artist", "")), norm(a.get("album", "")))
        for a in update_albums
    ]

    if cur_albums and cur_albums == last_albums:
        return True, last_meeting
    return False, None


def find_album_in_db(artist: str, album: str, db_cache: dict) -> Optional[dict]:
    """Find existing album in the local database (exact, canonical override, or fuzzy match)."""
    # 1. Exact normalized match
    k = (norm(artist), norm(album))
    if k in db_cache:
        return db_cache[k]

    # 2. Canonical override match
    s_art, s_alb = CANONICAL_OVERRIDES.get((artist, album), (artist, album))
    k_override = (norm(s_art), norm(s_alb))
    if k_override in db_cache:
        return db_cache[k_override]

    # 3. Fuzzy match against all existing entries in database
    for (cand_art, cand_alb), info in db_cache.items():
        if (artist_matches(artist, info["artist"]) or artist_matches(s_art, info["artist"])) and (
            album_matches(album, info["album"]) or album_matches(s_alb, info["album"])
        ):
            return info
    return None


def enrich_album(album_dict: dict, db_cache: dict, force: bool = False) -> dict:
    artist = album_dict.get("artist", "").strip()
    album = album_dict.get("album", "").strip()
    print(f"\n-> Sprawdzam: {artist} – \"{album}\"")

    if force:
        album_dict.pop("releaseYear", None)
        album_dict.pop("genre", None)
        album_dict.pop("durationSeconds", None)
        album_dict.pop("cover", None)

    # Najpierw sprawdzamy, czy artysta i album już znajdują się w naszej lokalnej bazie spotkań
    # (z --force pomijamy lokalne źródła i pobieramy wszystko z sieci)
    cached = None if force else find_album_in_db(artist, album, db_cache)
    if cached:
        print(f"  [OK] Znaleziono album w dotychczasowej bazie spotkań ({cached.get('artist')} – \"{cached.get('album')}\")")

    # 1. releaseYear
    if not album_dict.get("releaseYear") and cached and cached.get("releaseYear"):
        album_dict["releaseYear"] = str(cached["releaseYear"])
        print(f"  [OK] Rok wydania (z bazy): {album_dict['releaseYear']}")

    # 2. genre
    if not album_dict.get("genre") and cached and cached.get("genre"):
        album_dict["genre"] = cached["genre"]
        print(f"  [OK] Gatunek (z bazy): {album_dict['genre']}")

    # 3. durationSeconds
    if not album_dict.get("durationSeconds"):
        if (artist, album) in CURATED_DURATIONS_SEC:
            album_dict["durationSeconds"] = CURATED_DURATIONS_SEC[(artist, album)]
            print(f"  [OK] Czas trwania (z listy kuratorskiej): {format_duration(album_dict['durationSeconds'])}")
        elif cached and cached.get("durationSeconds"):
            album_dict["durationSeconds"] = int(cached["durationSeconds"])
            print(f"  [OK] Czas trwania (z bazy): {format_duration(album_dict['durationSeconds'])}")

    # 4. cover
    if not album_dict.get("cover"):
        if cached and cached.get("cover") and os.path.exists(os.path.join(BASE_DIR, cached["cover"])):
            album_dict["cover"] = cached["cover"]
            print(f"  [OK] Okładka (z bazy): {album_dict['cover']}")
        else:
            slug = slugify(artist, album)
            candidate_cover = f"assets/covers/{slug}.jpg"
            if not force and os.path.exists(os.path.join(BASE_DIR, candidate_cover)):
                album_dict["cover"] = candidate_cover
                print(f"  [OK] Okładka (istnieje już w assets/covers/): {album_dict['cover']}")

    # If any info is still missing, query external APIs
    needs_online = (
        not album_dict.get("releaseYear")
        or not album_dict.get("genre")
        or not album_dict.get("durationSeconds")
        or not album_dict.get("cover")
    )

    if needs_online:
        print("  [...] Pobieram brakujące metadane z serwisów muzycznych (iTunes, Deezer, MusicBrainz)...")
        itunes_data = search_itunes(artist, album)
        deezer_data = search_deezer(artist, album)
        mb_data = search_musicbrainz(artist, album)

        # releaseYear: collect all valid 4-digit years and pick the earliest (original release year)
        if not album_dict.get("releaseYear"):
            candidate_years = []
            for src in (itunes_data, mb_data, deezer_data):
                y = src.get("releaseYear")
                if y and y.isdigit() and 1920 <= int(y) <= 2030:
                    candidate_years.append(int(y))
            if candidate_years:
                album_dict["releaseYear"] = str(min(candidate_years))
                print(f"  [OK] Rok wydania (oryginalne wydanie): {album_dict['releaseYear']}")

        # durationSeconds
        if not album_dict.get("durationSeconds"):
            dur = deezer_data.get("durationSeconds") or itunes_data.get("durationSeconds")
            if dur:
                album_dict["durationSeconds"] = int(dur)
                print(f"  [OK] Czas trwania: {format_duration(album_dict['durationSeconds'])}")

        # genre: check iTunes and Deezer
        if not album_dict.get("genre"):
            for raw_g in (itunes_data.get("genre_raw"), deezer_data.get("genre_raw"), mb_data.get("genre_raw")):
                mapped = map_genre_to_canonical(raw_g)
                if mapped:
                    album_dict["genre"] = mapped
                    print(f"  [OK] Gatunek: {mapped} (z serwisu: \"{raw_g}\")")
                    break

        # cover
        if not album_dict.get("cover"):
            s_art, s_alb = CANONICAL_OVERRIDES.get((artist, album), (artist, album))
            cover_url = (
                VERIFIED_DIRECT_URLS.get((artist, album))
                or VERIFIED_DIRECT_URLS.get((s_art, s_alb))
                or itunes_data.get("cover_url")
                or deezer_data.get("cover_url")
                or mb_data.get("cover_url")
            )
            if cover_url:
                slug = slugify(artist, album)
                rel_path = f"assets/covers/{slug}.jpg"
                full_dest = os.path.join(BASE_DIR, rel_path)
                print(f"  [...] Pobieram i optymalizuję okładkę...")
                if download_and_optimize_image(cover_url, full_dest):
                    album_dict["cover"] = rel_path
                    print(f"  [OK] Zapisano i zoptymalizowano okładkę: {rel_path}")
                else:
                    print(f"  [!] Nie udało się pobrać okładki z: {cover_url}")

    # --force: jeśli nie udało się pobrać nowej okładki, zostawiamy dotychczasową
    if force and not album_dict.get("cover"):
        existing = f"assets/covers/{slugify(artist, album)}.jpg"
        if os.path.exists(os.path.join(BASE_DIR, existing)):
            album_dict["cover"] = existing
            print(f"  [OK] Pozostawiono dotychczasową okładkę: {existing}")

    return album_dict


def run_default(force: bool = False):
    print("=" * 65)
    print("  Winylowe Delicje — Weryfikacja i pobieranie metadanych")
    print("=" * 65)

    if not os.path.exists(UPDATE_JSON_PATH):
        print(f"BŁĄD: Nie znaleziono pliku {UPDATE_JSON_PATH}")
        sys.exit(1)

    with open(UPDATE_JSON_PATH, "r", encoding="utf-8") as f:
        update_data = json.load(f)

    meetings = read_data_js()

    albums = update_data.get("albums", [])
    if not albums:
        print("BŁĄD: Plik update.json nie zawiera żadnych pozycji w liście 'albums'.")
        sys.exit(1)

    # 1. Double run check
    is_double, last_m = check_double_run(albums, meetings)
    if is_double:
        print("\n[!] OSTRZEŻENIE: Wykryto próbę dodania tego samego spotkania (double run)!")
        print(f"    Ostatnie spotkanie w bazie to #{last_m.get('number')} (Spotkanie {last_m.get('spotkanie')}),")
        print("    które zawiera dokładnie taki sam zestaw płyt:")
        for alb in last_m.get("albums", []):
            print(f"      - {alb.get('artist')} – {alb.get('album')}")
        print("\nZatwierdzenie wstrzymane. Zmień zawartość update/update.json przed aktualizacją.")
        sys.exit(1)

    # Parse meeting month / year
    meeting_label = update_data.get("meeting", "")
    parsed_year, parsed_month = parse_meeting_date(meeting_label)
    if parsed_year and not update_data.get("year"):
        update_data["year"] = parsed_year
    if parsed_month and not update_data.get("month"):
        update_data["month"] = parsed_month

    # 2. Build cache of all known albums in data.js
    db_cache = {}
    for m in meetings:
        for a in m.get("albums", []):
            art = a.get("artist", "")
            alb = a.get("album", "")
            k = (norm(art), norm(alb))
            if k not in db_cache:
                db_cache[k] = {
                    "artist": art,
                    "album": alb,
                    "releaseYear": a.get("releaseYear"),
                    "genre": a.get("genre"),
                    "durationSeconds": a.get("durationSeconds"),
                    "cover": a.get("cover"),
                }

    # 3. Enrich each album
    enriched_albums = []
    for idx, alb in enumerate(albums, start=1):
        alb["slot"] = idx
        enriched_albums.append(enrich_album(alb, db_cache, force=force))

    update_data["albums"] = enriched_albums

    # 4. Save back to update.json
    with open(UPDATE_JSON_PATH, "w", encoding="utf-8") as f:
        json.dump(update_data, f, ensure_ascii=False, indent=2)
        f.write("\n")

    print("\n" + "=" * 65)
    print("PODSUMOWANIE DANYCH SPOTKANIA (zapisane do update/update.json):")
    print(f"Spotkanie: {update_data.get('meeting', 'brak')} -> Rok: {update_data.get('year')}, Miesiąc: {update_data.get('month')}")
    print("-" * 65)
    for a in update_data["albums"]:
        print(f"Slot {a.get('slot')}: {a.get('artist')} – \"{a.get('album')}\"")
        print(f"   Rok wydania:  {a.get('releaseYear') or 'BRAK'}")
        print(f"   Gatunek:      {a.get('genre') or 'BRAK'}")
        print(f"   Czas trwania: {format_duration(a.get('durationSeconds', 0))} ({a.get('durationSeconds', 0)} s)")
        cov = a.get('cover') or 'BRAK'
        cov_exists = os.path.exists(os.path.join(BASE_DIR, cov)) if cov != 'BRAK' else False
        cov_status = "istnieje na dysku" if cov_exists else "BRAK PLIKU"
        print(f"   Okładka:      {cov} [{cov_status}]")
    print("=" * 65)
    print("Wszystkie dane zostały zaktualizowane w pliku update/update.json.")
    print("Możesz je teraz zweryfikować lub ręcznie poprawić w update/update.json.")
    print("Gdy wszystko się zgadza, uruchom skrypt z flagą wdrożenia:")
    print("    python3 scripts/update.py --run")
    print("=" * 65)


def run_deployment():
    print("=" * 65)
    print("  Winylowe Delicje — Wdrażanie spotkania do bazy danych (--run)")
    print("=" * 65)

    if not os.path.exists(UPDATE_JSON_PATH):
        print(f"BŁĄD: Nie znaleziono pliku {UPDATE_JSON_PATH}")
        sys.exit(1)

    with open(UPDATE_JSON_PATH, "r", encoding="utf-8") as f:
        update_data = json.load(f)

    meetings = read_data_js()

    albums = update_data.get("albums", [])
    if not albums:
        print("BŁĄD: Plik update.json nie zawiera listy albumów.")
        sys.exit(1)

    # 1. Double run check
    is_double, last_m = check_double_run(albums, meetings)
    if is_double:
        print("\n[BŁĄD] Double run! To spotkanie jest już ostatnim wpisem w bazie danych.")
        print(f"#{last_m.get('number')} (Spotkanie {last_m.get('spotkanie')})")
        sys.exit(1)

    # 2. Year & Month check
    year = update_data.get("year")
    month = update_data.get("month")
    if not year or not month:
        parsed_year, parsed_month = parse_meeting_date(update_data.get("meeting", ""))
        year = year or parsed_year
        month = month or parsed_month

    if not year or not month:
        print(f"BŁĄD: Nie określono roku i miesiąca dla spotkania: {update_data.get('meeting')}")
        print("Upewnij się, że pole 'meeting' zawiera miesiąc i rok lub podaj 'year' i 'month' w update.json.")
        sys.exit(1)

    # 3. Rigorous validation of every album
    missing_errors = []
    for idx, a in enumerate(albums, start=1):
        artist = a.get("artist", "").strip()
        album = a.get("album", "").strip()
        label = f"Album {idx} ({artist or 'brak wykonawcy'} – {album or 'brak tytułu'})"

        if not artist:
            missing_errors.append(f"{label}: brak pola 'artist'")
        if not album:
            missing_errors.append(f"{label}: brak pola 'album'")
        if not a.get("releaseYear"):
            missing_errors.append(f"{label}: brak pola 'releaseYear'")
        if not a.get("genre"):
            missing_errors.append(f"{label}: brak pola 'genre'")
        if not a.get("durationSeconds") or int(a.get("durationSeconds", 0)) <= 0:
            missing_errors.append(f"{label}: brak lub nieprawidłowe 'durationSeconds'")

        cov = a.get("cover", "")
        if not cov:
            missing_errors.append(f"{label}: brak ścieżki okładki w polu 'cover'")
        else:
            full_cov = os.path.join(BASE_DIR, cov)
            if not os.path.exists(full_cov):
                missing_errors.append(f"{label}: plik okładki nie istnieje ({cov})")

    if missing_errors:
        print("\n[BŁĄD WERYFIKACJI] Nie można dodać spotkania. Wykryto braki:")
        for err in missing_errors:
            print(f"  - {err}")
        print("\nUruchom najpierw 'python3 scripts/update.py' lub uzupełnij brakujące pola w update.json.")
        sys.exit(1)

    # 4. Calculate next IDs
    # - next id: max existing id + 1
    max_id = max((m.get("id", 0) for m in meetings), default=0)
    next_id = max_id + 1

    # - next number & spotkanie: look at last non-special meeting
    last_non_special = None
    for m in reversed(meetings):
        if not m.get("isSpecial"):
            last_non_special = m
            break

    if last_non_special:
        last_number = int(last_non_special.get("number", 0))
        last_spotkanie = int(last_non_special.get("spotkanie", 0))
        next_number = last_number + 1
        next_spotkanie = last_spotkanie + 1
    else:
        next_number = 1
        next_spotkanie = 1

    # 5. Build new meeting object
    new_meeting = {
        "id": next_id,
        "number": str(next_number),
        "year": str(year),
        "month": str(int(month)),
        "spotkanie": str(next_spotkanie),
        "isSpecial": False,
        "albums": [
            {
                "slot": i + 1,
                "artist": a["artist"].strip(),
                "album": a["album"].strip(),
                "releaseYear": str(a["releaseYear"]).strip(),
                "cover": a["cover"].strip(),
                "genre": a["genre"].strip(),
                "durationSeconds": int(a["durationSeconds"]),
            }
            for i, a in enumerate(albums)
        ],
    }

    # 6. Save to data.js
    meetings.append(new_meeting)
    write_data_js(meetings)

    print("\n[SUKCES] Spotkanie zostało pomyślnie dodane do bazy danych!")
    print(f"  Numer wiersza: #{next_number}")
    print(f"  Spotkanie:     Spotkanie {next_spotkanie}")
    print(f"  Data:          {month}.{year} ({update_data.get('meeting', '')})")
    print(f"  ID rekordu:    {next_id}")
    print("  Albumy:")
    for a in new_meeting["albums"]:
        print(f"    - Slot {a['slot']}: {a['artist']} – \"{a['album']}\" ({a['releaseYear']}, {a['genre']}, {format_duration(a['durationSeconds'])})")
    print("\nPlik js/data.js został zaktualizowany i zmiany są widoczne na stronie.")


def main():
    parser = argparse.ArgumentParser(description="Winylowe Delicje — Spotkania updater")
    parser.add_argument("--run", action="store_true", help="Zweryfikuj i wdróż nowe spotkanie do bazy danych")
    parser.add_argument("--force", action="store_true", help="Wymuś ponowne pobranie metadanych z sieci")
    args = parser.parse_args()

    if args.run:
        run_deployment()
    else:
        run_default(force=args.force)


if __name__ == "__main__":
    main()
