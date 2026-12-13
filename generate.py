#!/usr/bin/env python3
"""
AltPluto — self-contained Pluto TV playlist + EPG generator (live + VOD).

Best-of-both of matthuisman's scraper (multi-region + self-hosted EPG + VOD)
and BuddyChewChew's provider (no-VPN playout host + HD web profile).

Writes into OUTDIR:
  pluto_<region>.m3u / .xml            live channels + guide, per region
  pluto_all.m3u / .xml                 merged live, grouped by country
  pluto_ondemand_<region>.m3u / .xml   VOD movies as channels (if enabled)

The workflow gzips the .xml files, so guide URLs end in .xml.gz.
"""

import os
import re
import sys
import html
import json
import time
import requests
from datetime import datetime, timezone, timedelta

# ──────────────────────────────── CONFIG ────────────────────────────────────
# Fixed alt device id — keeps AltPluto separate from your main Pluto repo.
CLIENT_ID = "5d75112c-a468-4689-aaaf-aa74836101d2"

# Raw GitHub base for the guides (used in each .m3u's url-tvg). Trailing slash.
# Includes /output/ because OUTDIR is ./output. Change repo name if needed.
XTVG_BASE = "https://raw.githubusercontent.com/s-digweed/AltPluto/main/output/"

# region code -> an IP in that country (your config.json mapping). Add more here.
REGIONS = {
    "us": "45.50.96.71",  "uk": "51.89.255.67",  "ca": "23.227.38.65",
    "de": "91.107.201.140", "fr": "51.210.0.1",  "es": "82.98.134.10",
    "it": "82.50.39.1",   "mx": "187.174.0.1",   "ar": "181.5.200.1",
    "br": "179.93.224.1", "cl": "186.78.49.1",   "no": "62.50.173.1",
    "se": "80.217.1.1",   "dk": "62.44.180.1",
}

REGION_LABELS = {
    "us": "United States", "uk": "United Kingdom", "ca": "Canada", "de": "Germany",
    "fr": "France", "es": "Spain", "it": "Italy", "mx": "Mexico", "ar": "Argentina",
    "br": "Brazil", "cl": "Chile", "no": "Norway", "se": "Sweden", "dk": "Denmark",
}

OUTDIR      = "output"     # matches your config's ./output
GROUP_BY    = "country"    # "genre" (Pluto categories) or anything else = country label
REGIONALIZE = False        # your setting. True = suffix ids with -<region> (cleaner merged EPG)
WRITE_ALL   = True

# VPN mode: set env PLUTO_VPN=1 (the WireGuard workflow does this). The runner's
# real egress IP is already in-region, so we send NO X-Forwarded-For — the IPs in
# REGIONS are then ignored and only the region CODES/labels are used.
USE_VPN = os.getenv("PLUTO_VPN") == "1"

# ---- VOD / on-demand ----
ENABLE_ONDEMAND  = True
ONDEMAND_REGIONS = ["us", "uk", "ca"]  # each region gets its own pluto_ondemand_<region>.m3u (per-file size limit, not combined)
# ─────────────────────────────────────────────────────────────────────────────

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36")

PLAYOUT = "https://ipv4.pluto.tv/api/tn/video/playout/v2"   # no-VPN host
QUALITY = ("&quality=720p&deviceMake=chrome&deviceType=web&deviceModel=web"
           "&deviceVersion=133.0.0&architecture=x86_64&buildVersion=1.0.0"
           "&includeExtendedEvents=true&masterJWTPassthrough=true")

S = requests.Session()
S.headers.update({
    "accept": "*/*", "accept-language": "en-US,en;q=0.9",
    "origin": "https://pluto.tv", "referer": "https://pluto.tv/", "user-agent": UA,
})
TIMEOUT = 30

# Pluto series names that arrive truncated or wrong -> name shown in the guide.
# Display-only: internal keys (episode-number decoding, year lookup) keep Pluto's name.
TITLE_FIX = {
    "Sabrina The Animated": "Sabrina: The Animated Series",   # Y2Kids TV (US)
}


def auth(token, xff):
    h = {"authorization": f"Bearer {token}"}
    if xff:
        h["X-Forwarded-For"] = xff
    return h


def boot(xff):
    """serverSideAds=false + modern chrome/web profile = HD renditions + a JWT
    that ipv4.pluto.tv honours regardless of viewer IP (no VPN). If a channel
    ever demands DRM, blank drmCapabilities below to ''."""
    params = {
        "appName": "web", "appVersion": "8.1.0", "deviceVersion": "133.0.0",
        "deviceModel": "web", "deviceMake": "chrome", "deviceType": "web",
        "clientID": CLIENT_ID, "clientModelNumber": "1.0.0",
        "channelID": "5a4d3a00ad95e4718ae8d8db", "serverSideAds": "false",
        "constraints": "", "drmCapabilities": "widevine:L3", "blockingMode": "",
        "clientTime": datetime.now(timezone.utc).isoformat(),
    }
    d = S.get("https://boot.pluto.tv/v4/start", params=params,
              headers=({"X-Forwarded-For": xff} if xff else {}), timeout=TIMEOUT).json()
    return d.get("sessionToken", ""), d.get("stitcherParams", "")


def playout_url(path, token, stitcher):
    return f"{PLAYOUT}{path}?{stitcher}&jwt={token}{QUALITY}"


def esc(s):
    return html.escape(str(s or ""), quote=True)


def parse_dt(s):
    s = (s or "").strip()
    for fmt in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ",
                "%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            dt = datetime.strptime(s, fmt)
            return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
        except ValueError:
            continue
    return None


def xmltv_time(dt):
    return dt.strftime("%Y%m%d%H%M%S +0000")


def movie_year(*objs):
    """Release year. Pluto's true release lives at episode.clip.originalReleaseDate
    (ISO datetime); fall back to a couple of plainer fields if ever present."""
    for o in objs:
        if not isinstance(o, dict):
            continue
        cand = (o.get("clip") or {}).get("originalReleaseDate") or o.get("originalReleaseDate")
        # reject the epoch-0 "1970-01-01" placeholder these channels use (not a real year)
        if isinstance(cand, str) and cand[:4].isdigit() and not cand.startswith("1970-01-01"):
            y = int(cand[:4])
            if 1900 < y < 2100:
                return y
        for k in ("year", "releaseYear"):
            v = o.get(k)
            if isinstance(v, int) and 1900 < v < 2100:
                return v
            if isinstance(v, str) and len(v) == 4 and v.isdigit():
                return int(v)
    return None


# ── Release year from TMDB when Pluto has none ───────────────────────────────
# Some movie channels (Hallmark/Lifetime holiday, Universal Monsters, MovieSphere,
# 50 Cent Action...) ship no originalReleaseDate (or the 1970 placeholder), so their
# films had no "(Year)". We ask TMDB for the title; when several films share the
# exact title we pick the one whose overview best matches Pluto's description, and
# give up (no year) rather than guess. Every year must be backed by a description
# match, so a news/sports/music block that shares a film's title gets none. TMDB
# is searched in the guide's language; films it can't place in English guides go
# to OMDb. Results live in movie_years.json: hits are kept for good, misses are
# re-checked after 30 days. Needs TMDB_API_KEY (+ OMDB_API_KEY2 for the fallback).
TMDB_KEY        = os.getenv("TMDB_API_KEY", "").strip()
YEAR_CACHE_FILE = "movie_years.json"
YEAR_BUDGET     = int(os.getenv("TMDB_YEAR_BUDGET", "600"))   # TMDB calls per run
OMDB_KEY        = os.getenv("OMDB_API_KEY2", "").strip()      # shared with Jpuffle5/CN Classic
OMDB_YEAR_BUDGET = int(os.getenv("OMDB_YEAR_BUDGET", "80"))   # OMDb calls per run (5 runs/day)
_year_cache     = None
_year_stats     = {"calls": 0, "omdb": 0, "tmdb_found": 0, "omdb_found": 0}
_STOP = set("a an the and or of to in on at for with by from his her their its is are was "
            "be as into who that this when after but not out up he she they it his him has had "
            "have new one two all can will about more most what where while "
            # es / pt / it / fr / de / nordic filler so other languages don't fake a match
            "una uno los las del con por para que sus como pero mas más entre sobre cuando "
            "um uma dos das com pelo pela seu sua ele ela não nao mais "
            "gli della dello degli nel nella per che suo sua una sono "
            "les des une est dans pour par sur son ses aux qui avec "
            "der die das und ein eine einen einem mit von den dem sich ist auf aus nach als "
            "och det att som med til och den har ikke".split())

# Year lookups only run on MOVIE channels: Pluto files the channel under a film
# category (Movies, Películas, Filme, Horror, Westerns...) or its name says so
# (Hallmark Movies & More, MovieSphere, Cine..., Universal Monsters). Everything
# else - PBS, docs, reality, news, sports, kids TV - never gets a looked-up year.
FILM_CAT_RE = re.compile(
    r"movie|film|pel[ií]cula|cine|kino|horror|terror|thriller|western|action|acci[oó]n|a[cç][aã]o"
    r"|sci-?fi|ciencia ficci|romance|romcom|crime|krimi", re.I)
FILM_NAME_RE = re.compile(
    r"movie|film|pel[ií]cula|cine|kino|cinema|monsters|westerns?\b|action\b|acci[oó]n|horror|terror"
    r"|thriller|sci-?fi|screen classics|hallmark|lifetime|lionsgate|paramount|mgm|miramax|sony", re.I)
NOFILM_CAT_RE = re.compile(
    r"news|noticias|nachrichten|notizie|nouvelles|not[ií]cias|nyheter|info"
    r"|sport|deporte|esporte|music|m[uú]sica|musik|musique|shopping|compras"
    r"|weather|wetter|gaming|games|juegos|podcast", re.I)
NOFILM_NAME_RE = re.compile(
    r"\bnews\b|noticias|nachrichten|weather|wetter|sports?\b|deportes|qvc|\bhsn\b"
    r"|bloomberg|cbs news|nbc news|abc news|fox weather|\bfifa\b|\bnfl\b|\bnba\b|\bnhl\b|\bmlb\b"
    r"|\bufc\b|\bpga\b|dazn|darts|snooker|golf|tennis|hockey|rugby|boxing|boxeo|wrestling|\bwwe\b", re.I)

TMDB_LANG = {"us": "en-US", "uk": "en-GB", "ca": "en-CA", "de": "de-DE", "fr": "fr-FR",
             "es": "es-ES", "it": "it-IT", "mx": "es-MX", "ar": "es-AR", "cl": "es-CL",
             "br": "pt-BR", "no": "no-NO", "se": "sv-SE", "dk": "da-DK"}
YEAR_CACHE_VER = "v5"     # bump to throw away old guesses

def _norm_t(t):
    t = html.unescape(t or "").lower().replace("&", "and")
    return re.sub(r"[^a-z0-9]", "", t)

def _words(t):
    """content words, lightly stemmed (sweethearts == sweetheart), any language"""
    out = set()
    for w in re.findall(r"[^\W\d_]{3,}", html.unescape(t or "").lower()):
        if w in _STOP:
            continue
        out.add(w[:-1] if w.endswith("s") and len(w) > 4 else w)
    return out

def _load_year_cache():
    global _year_cache
    if _year_cache is None:
        try:
            with open(YEAR_CACHE_FILE, encoding="utf-8") as f:
                _year_cache = {k: v for k, v in json.load(f).items() if k.startswith(YEAR_CACHE_VER + "|")}
        except Exception:
            _year_cache = {}
    return _year_cache

def save_year_cache():
    if _year_cache is not None:
        with open(YEAR_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(_year_cache, f, ensure_ascii=False, indent=0, sort_keys=True)
    if TMDB_KEY or OMDB_KEY:
        st = _year_stats
        print(f"==> film years: TMDB {st['calls']} lookups / {st['tmdb_found']} found · "
              f"OMDb {st['omdb']} lookups / {st['omdb_found']} found"
              f"{'' if OMDB_KEY else ' (no OMDB_API_KEY2 secret)'}")

MIN_MATCH = 2    # shared description words needed to accept a film's year

# Hand-checked answers that beat any lookup: title -> year, or 0 = never add a year
# (a series Pluto slots like a film). Add a line whenever a guide shows a wrong year.
YEAR_PIN = {
    "Abduction": 2011,                     # Taylor Lautner; TMDB also has a 2026 film
    "It Came from Outer Space": 1953,      # Universal original, not the 2022 remake
    "SvampeBob Firkant": 0,                # SpongeBob series on Nick Norway/Denmark
    "SvampBob Fyrkant": 0,                 # ... and Sweden
    "Nature": 0,                           # PBS series (Krakatau episode got a film's year)
}
_PIN = None      # normalised YEAR_PIN, built on first use

_NOT_NAMES = {"hallmark", "original", "movie", "movies", "hall", "fame", "christmas", "holiday",
              "new", "york", "los", "angeles", "united", "states", "world", "war", "the", "and"}

def _cast_names(desc):
    """Surnames of actors Pluto credits, the way its blurbs do it:
    '... composer (Herbert Lom) ...' or 'Dolph Lundgren stars as ...' -> {'lom'} / {'lundgren'}.
    Plain capitalised pairs ('Muay Thai', 'Secret Service') don't count."""
    d = html.unescape(desc or "")
    out = set()
    for inner in re.findall(r"\(([^)]{3,80})\)", d):            # (Herbert Lom) / (Kurt Russell, Goldie Hawn)
        for a, b in re.findall(r"\b([A-Z][a-z]+)\s+([A-Z][\w'-]{1,})", inner):
            if a.lower() not in _NOT_NAMES:
                out.add(_norm_t(b))
    for a, b in re.findall(r"\b([A-Z][a-z]+)\s+([A-Z][\w'-]+)\s+(?:stars|leads|plays|co-stars)\b", d):
        if a.lower() not in _NOT_NAMES:
            out.add(_norm_t(b))
    return out

def _tmdb_credits_match(movie_id, names):
    """True if any of the surnames is in the film's TMDB cast (top 20) or directors.
    Unknown (no id / API trouble) counts as a match, so a hiccup never blocks a year."""
    if not movie_id or not TMDB_KEY:
        return True
    _year_stats["calls"] += 1
    try:
        j = S.get(f"https://api.themoviedb.org/3/movie/{movie_id}/credits", timeout=TIMEOUT,
                  params={"api_key": TMDB_KEY}).json()
    except Exception:
        return True
    people = [c.get("name", "") for c in (j.get("cast") or [])[:20]]
    people += [c.get("name", "") for c in (j.get("crew") or []) if c.get("job") == "Director"]
    blob = _norm_t(" ".join(people))
    return any(n in blob for n in names)

def _omdb_year(title, desc):
    """OMDb fallback (English guides only): exact title AND its plot must share
    words with Pluto's description. -> year, 0 (no match), None (not asked)"""
    if not OMDB_KEY or _year_stats["omdb"] >= OMDB_YEAR_BUDGET:
        return None
    _year_stats["omdb"] += 1
    try:
        j = S.get("https://www.omdbapi.com/", timeout=TIMEOUT,
                  params={"apikey": OMDB_KEY, "t": html.unescape(title), "type": "movie", "plot": "short"}).json()
    except Exception:
        return None
    if "limit" in str(j.get("Error", "")).lower():
        _year_stats["omdb"] = OMDB_YEAR_BUDGET; return None
    if j.get("Response") != "True" or _norm_t(j.get("Title")) != _norm_t(title):
        return 0
    if len((_words(desc) - _words(title)) & _words(j.get("Plot"))) < MIN_MATCH:
        return 0
    # OMDb only ever returns ONE film per title, so remakes are a trap: Pluto's
    # "Phantom of the Opera ... Herbert Lom" (1962) matched the 1943 Claude Rains
    # film on plot words alone. When Pluto names actors, at least one of them
    # must be in OMDb's cast/crew, otherwise it's a different version.
    names = _cast_names(desc)
    if names:
        credits = _norm_t(" ".join(str(j.get(k) or "") for k in ("Actors", "Director", "Writer", "Plot")))
        if not any(n in credits for n in names):
            return 0
    y = (j.get("Year") or "")[:4]
    return int(y) if y.isdigit() else 0

def lookup_year(title, desc="", region="us"):
    """Year for a film Pluto gave none for, or None. TMDB first (in the guide's
    language), OMDb for English guides when TMDB can't place it. A year is only
    accepted when the film's own description shares at least MIN_MATCH words with
    Pluto's - that keeps news/sports/music blocks that happen to share a film's
    title (60 Minutes, BBC News, Joyful Noise...) from getting a bogus year."""
    global _PIN
    if _PIN is None:
        _PIN = {_norm_t(k): v for k, v in YEAR_PIN.items()}
    pin = _PIN.get(_norm_t(title))
    if pin is not None:
        return pin or None
    if not (TMDB_KEY or OMDB_KEY) or not title or not desc:
        return None
    lang = TMDB_LANG.get(region, "en-US")
    english = lang.startswith("en")
    cache = _load_year_cache()
    key = f"{YEAR_CACHE_VER}|{_norm_t(title)}|{_norm_t(desc)[:40]}"
    hit = cache.get(key)
    if hit and hit.get("y"):
        return hit["y"]
    fresh = hit and time.time() - hit.get("t", 0) < 30 * 86400
    if fresh and (hit.get("o") or not OMDB_KEY or not english):
        return None                                    # every source already said no
    y = None
    if not fresh and TMDB_KEY:
        if _year_stats["calls"] >= YEAR_BUDGET:
            return None
        _year_stats["calls"] += 1
        try:
            r = S.get("https://api.themoviedb.org/3/search/movie", timeout=TIMEOUT,
                      params={"api_key": TMDB_KEY, "query": html.unescape(title),
                              "include_adult": "false", "language": lang})
            res = (r.json().get("results") or []) if r.status_code == 200 else None
        except Exception:
            res = None
        if res is None:
            return None                                # network/API trouble: try next run
        # words of the title itself don't count as evidence ("Game of the Week",
        # "Shopping", "Swimsuit" all repeat their title in the description)
        want, dw = _norm_t(title), _words(desc) - _words(title)
        cands = [m for m in res if (m.get("release_date") or "")[:4].isdigit()
                 and want in (_norm_t(m.get("title")), _norm_t(m.get("original_title")))]
        scored = sorted(((len(dw & _words(m.get("overview"))), m.get("popularity") or 0, m) for m in cands),
                        key=lambda x: (x[0], x[1]), reverse=True)
        if scored and scored[0][0] >= MIN_MATCH and (len(scored) == 1 or scored[0][0] > scored[1][0]):
            best = scored[0][2]
            # Pluto names an actor? then TMDB's pick must have them in its credits
            # (stops e.g. Wes Chatham's "Born to Fight" from getting the 1936 film's year)
            names = _cast_names(desc)
            if not names or _tmdb_credits_match(best.get("id"), names):
                y = int(best["release_date"][:4])
                _year_stats["tmdb_found"] += 1
    asked_omdb = bool(hit and hit.get("o"))
    if not y and english and not asked_omdb:
        oy = _omdb_year(title, desc)
        if oy is not None:
            asked_omdb = True
            if oy:
                y = oy; _year_stats["omdb_found"] += 1
    cache[key] = {"y": y, "t": hit["t"] if fresh else time.time(), "o": asked_omdb}
    return y


def add_year(title, yr):
    t = title or ""
    if yr and not re.search(r'\(\d{4}\)\s*$', t):   # don't double up if already there
        return f"{t} ({yr})"
    return t


def is_movie(ep, series):
    stype = (series.get("type") or "").lower()
    if stype in ("film", "movie"):
        return True
    # Virtual channels tag EVERYTHING "live" (movies, series, news), so type is
    # useless here. A movie = long AND no real episode position (S/E 0 or 1).
    # Long TV episodes (e.g. MST3K S7E2, 105min) are excluded by number>1.
    dur_min = (ep.get("duration") or 0) / 60000.0
    s, n = ep.get("season"), ep.get("number")
    return dur_min >= 75 and s in (None, 0, 1) and n in (None, 0, 1)


# ─────────────────────────────── LIVE TV ────────────────────────────────────
def get_categories(token, xff):
    data = S.get("https://service-channels.clusters.pluto.tv/v2/guide/categories",
                 headers=auth(token, xff), timeout=TIMEOUT).json().get("data", [])
    cat = {}
    for c in data:
        for cid in c.get("channelIDs", []):
            cat[cid] = c.get("name", "Pluto TV")
    return cat


def get_channels(token, xff):
    data = S.get("https://service-channels.clusters.pluto.tv/v2/guide/channels",
                 params={"offset": "0", "limit": "1000", "sort": "number:asc"},
                 headers=auth(token, xff), timeout=TIMEOUT).json().get("data", [])
    cats = get_categories(token, xff)
    out = []
    for c in data:
        cid, name = c.get("id"), c.get("name")
        if not cid or not name:
            continue
        imgs = c.get("images", []) or []
        logo = next((i.get("url") for i in imgs if i.get("type") == "colorLogoPNG"), None) \
            or (imgs[0].get("url") if imgs else "")
        out.append({"id": cid, "name": name, "number": c.get("number", 0),
                    "logo": logo or "", "group": cats.get(cid, "Pluto TV")})
    return out


def get_timelines(token, xff, channel_ids):
    """Rolling ~28h window (now-1h .. now+27h), 4h slices, 30 channels/call."""
    data = []
    for offset in range(-1, 24, 4):
        d = datetime.now(timezone.utc) + timedelta(hours=offset)
        start = d.strftime("%Y-%m-%dT%H:%M:%S.000Z")
        for i in range(0, len(channel_ids), 30):
            try:
                r = S.get("https://service-channels.clusters.pluto.tv/v2/guide/timelines",
                          params={"start": start, "duration": "240",
                                  "channelIds": ",".join(channel_ids[i:i + 30])},
                          headers=auth(token, xff), timeout=TIMEOUT)
                data.extend(r.json().get("data", []))
            except Exception as e:
                print(f"    WARN timeline chunk: {e}")
    return data


def rid(cid, region):
    return f"{cid}-{region}" if REGIONALIZE else cid


def _season_prefixed(season, number):
    """Remainder when an episode number carries its season in front ("302" in season 3
    -> 2, "1514" in season 15 -> 14, "3029" in season 3 -> 29), else None."""
    if not (isinstance(season, int) and isinstance(number, int) and season > 0 and number >= 100):
        return None
    n, p = str(number), str(season)
    if not n.startswith(p) or len(n) - len(p) < 2:
        return None
    rest = int(n[len(p):])
    return rest if rest > 0 else None


def fix_episode_number(season, number, season_numbers):
    """Pluto's international feeds (seen on DK/NO/SE/DE/FR...: Frasier, South Park, iCarly,
    COPS...) often write the episode as season+episode glued together - S03 E302 is
    really S03 E02. Undo that, without touching genuinely long seasons (telenovelas,
    daily shows with S01 E180):
      - season 2+: a number that starts with the season digits and is >= 100 is decoded;
      - season 1:  only if every number seen for that show's season 1 on this channel is
                   >= 100 (so it's an encoding, not a long run) and the result is <= 40
                   (and the caller only asks for episodes that have an episode title)."""
    rest = _season_prefixed(season, number)
    if rest is None:
        return number
    if season >= 2:
        return rest
    if season_numbers and min(season_numbers) >= 100 and rest <= 40:
        return rest
    return number


# Music-video channels: their "episodes" are rotating clip playlists, so Pluto's
# S/E is meaningless (Vevo is stamped S93 E45, E47...; MTV Classic "80s Hits" S01 E06
# "Episode 6"). No episode-num on these, and the filler "Episode N" sub-title goes too;
# artist-list sub-titles ("Madonna / Prince / ...") are kept. Concert and music-doc
# channels (Live Music, Concert Channel, Qello) are NOT listed: those are real shows.
MUSIC_CLIP_RE = re.compile(
    r"^(Vevo|XITE)\b|TikTok Radio|CMT Equal Play|Yo! MTV|Stingray|ZenLIFE"
    r"|^MTV (Biggest Pop|Spankin|Flow Latino|Rocks|Hits|Classic$|[0-9]{2}s)")
# Ambience channels (fireplaces, scenic loops): a "(2024)" on "Crackling Fireplace"
# is noise - never add a year there, whoever supplies it.
AMBIENCE_RE = re.compile(
    r"fireplace|kamin|chimenea|lareira|yule ?log|aquarium|cityscapes|holidayscapes"
    r"|landscapes|paisajes|paisagens|zenlife|slow ?tv|ambien", re.I)
# Sports channels (live or replayed games/matches): Pluto's season/episode numbers
# there are meaningless (Barça 24H, UFC, NFL Channel...) - no S/E. Pluto's own
# category or the channel name decides; word boundaries keep "Conflict" (nfl),
# "Dilemma" (mma) and "BritBox" (box) out.
SPORTS_CAT_RE = re.compile(r"sport|deporte|esporte", re.I)
SPORTS_NAME_RE = re.compile(
    r"\bsports?\b|\bdeportes?\b|\besportes?\b|e-?sports?\b|\bfifa\b|\bnfl\b|\bnba\b|\bnhl\b|\bmlb\b"
    r"|\bufc\b|\bpga\b|\bdazn\b|\bdarts\b|snooker|\bgolf|\btennis\b|hockey|\brugby\b|\bboxing\b"
    r"|\bboxeo\b|wrestling|\bwwe\b|\bnxt\b|\btna\b|bar[cç]a\b|real madrid|f[uú]tbol|\bfootball\b"
    r"|soccer|\bmma\b|bellator|\bpbr\b|cricket|willow|ridepass|nascar|\bf1\b", re.I)

FILLER_SUB_RE = re.compile(r"^(Episode|Episodio|Épisode|Folge|Afsnit|Episódio)\s*\d+$", re.I)

# Sub-titles that are only an episode number ("Episode 5", "Avsnitt 12", "Temporada 1, Episodio 3",
# "Pingu EP 12", "Acorralada: Episodio 4"): pointless next to the S/E badge, so they go when
# there IS an S/E. A double ("Episode 3 & 4") instead turns the badge into "S01 E03-04".
_EPW = (r"(?:episodes?|episodios?|épisodes?|episódios?|avsnitt|afsnit|folge|aflevering|jakso|odcinek"
        r"|cap[ií]tulos?|kapitel|eps?\.?)")
_SEASONW = r"(?:season|saison|temporada|serie|staffel|stagione|säsong|sæson|sesong|kausi)"
EPNUM_SUB_RE = re.compile(
    rf"^\s*(?:(?P<show>.+?)\s*[:\-–—]?\s+)??(?:{_SEASONW}\s*\d+\s*[,:\-]?\s*)?{_EPW}\s*:?\s*#?\s*"
    rf"(?P<a>\d+)(?:\s*(?:&|and|y|e|og|och|und|et|-|–|/)\s*(?P<b>\d+))?\s*$", re.I)
# Pluto's own promo/card blocks ("Pluto TV Hibernation Movies", "Ciné Charme by Pluto TV",
# "Fillers Pluto TV ES"): their S/E is filler.
PLUTO_BLOCK_RE = re.compile(r"\bpluto\s*tv\b", re.I)


def epnum_sub(subtitle, title):
    """-> (first, second) if the sub-title is only an episode number (second None unless a
    double), else None. A leading show name only counts if it is the programme's own title."""
    m = EPNUM_SUB_RE.match(subtitle or "")
    if not m:
        return None
    show = (m.group("show") or "").strip(" :-–—").lower()
    if show and show != (title or "").strip().lower():
        return None
    return int(m.group("a")), (int(m.group("b")) if m.group("b") else None)


def build_region(region, xff):
    print(f"==> live {region}")
    token, stitcher = boot(xff)
    if not token:
        print(f"    skip {region}: no token"); return None
    channels = get_channels(token, xff)
    if not channels:
        print(f"    skip {region}: no channels"); return None
    print(f"    {len(channels)} channels")
    timelines = get_timelines(token, xff, [c["id"] for c in channels])

    # Flag channels whose S/E is a BOGUS constant (e.g. CBC news stamped S01 E01 on
    # every show). A channel is placeholder only if ALL its non-movie episodes share
    # one (season,number) across >=3 entries; channels with varied real S/E are kept.
    _se, _cnt = {}, {}
    for t in timelines:
        cid0 = t.get("channelId")
        if not cid0:
            continue
        for e in t.get("timelines", []):
            ep0 = e.get("episode", {}) or {}
            if is_movie(ep0, ep0.get("series", {}) or {}):
                continue
            s0, n0 = ep0.get("season"), ep0.get("number")
            if isinstance(s0, int) and isinstance(n0, int) and s0 > 0 and n0 > 0:
                _se.setdefault(cid0, set()).add((s0, n0))
                _cnt[cid0] = _cnt.get(cid0, 0) + 1
    placeholder_cids = {c0 for c0 in _se if len(_se[c0]) == 1 and _cnt[c0] >= 3}

    # every episode number seen per (channel, show, season) - lets fix_episode_number()
    # tell a glued "season+episode" number from a genuinely long season
    _nums = {}
    for t in timelines:
        cid0 = t.get("channelId")
        for e in t.get("timelines", []) if cid0 else []:
            ep0 = e.get("episode", {}) or {}
            s0, n0 = ep0.get("season"), ep0.get("number")
            if isinstance(s0, int) and isinstance(n0, int) and n0 > 0:
                show0 = ((ep0.get("series", {}) or {}).get("name")) or e.get("title", "")
                _nums.setdefault((cid0, show0, s0), set()).add(n0)

    music_cids = {c["id"] for c in channels if MUSIC_CLIP_RE.search(c["name"])}
    # channels whose Pluto category can't hold films: no TMDB/OMDb year lookups there
    nofilm_cids = {c["id"] for c in channels
                   if c["id"] in music_cids or NOFILM_CAT_RE.search(c.get("group") or "")
                   or NOFILM_NAME_RE.search(c["name"])
                   or not (FILM_CAT_RE.search(c.get("group") or "") or FILM_NAME_RE.search(c["name"]))}
    ambience_cids = {c["id"] for c in channels if AMBIENCE_RE.search(c["name"])}
    sports_cids = {c["id"] for c in channels
                   if SPORTS_CAT_RE.search(c.get("group") or "") or SPORTS_NAME_RE.search(c["name"])}
    if music_cids:
        print(f"    {len(music_cids)} music-video channels: no S/E")
    if sports_cids or ambience_cids:
        print(f"    {len(sports_cids)} sports channels: no S/E · {len(ambience_cids)} ambience channels: no year")

    m3u, ch_meta = [], []
    for c in channels:
        grp = c["group"] if GROUP_BY == "genre" else REGION_LABELS.get(region, region.upper())
        path = f"/stitch/hls/channel/{c['id']}/master.m3u8"
        m3u.append(f'#EXTINF:-1 tvg-id="{esc(rid(c["id"], region))}" tvg-logo="{esc(c["logo"])}" '
                   f'tvg-chno="{c["number"]}" group-title="{esc(grp)}",{c["name"]}\n'
                   f'{playout_url(path, token, stitcher)}')
        ch_meta.append({"id": rid(c["id"], region), "name": c["name"],
                        "number": c["number"], "logo": c["logo"]})

    pr = []
    # The timeline is fetched in 4h slices, so the programme straddling each slice
    # boundary is returned TWICE. Keep one per (channel, start) — duplicates break
    # IPTVBoss (its export goes blank past the first duplicate) even though TiviMate
    # tolerates them when reading the raw XML.
    seen_starts = set()
    for t in timelines:
        cid = t.get("channelId")
        if not cid:
            continue
        for e in sorted(t.get("timelines", []), key=lambda x: x.get("start", "")):
            st, sp = parse_dt(e.get("start")), parse_dt(e.get("stop"))
            if not st or not sp:
                continue
            if (cid, st) in seen_starts:
                continue
            seen_starts.add((cid, st))
            ep = e.get("episode", {}) or {}
            series = ep.get("series", {}) or {}
            title = series.get("name") or e.get("title", "")
            shown = TITLE_FIX.get(title, title)           # display-only fix for Pluto's truncated names
            subtitle = ep.get("name", "") or ""
            season, number = ep.get("season"), ep.get("number")
            desc = ep.get("description", "") or ""
            icon = ((series.get("tile", {}) or {}).get("path", "")) or ""
            p = f'<programme start="{xmltv_time(st)}" stop="{xmltv_time(sp)}" channel="{esc(rid(cid, region))}">'
            if cid in music_cids:
                if FILLER_SUB_RE.match(subtitle.strip()):
                    subtitle = ""
                season = number = None                    # clip playlists: no S/E
            if cid in sports_cids:
                season = number = None                    # games/matches: no S/E
            if cid in ambience_cids:                      # fireplace & co: plain title, nothing else
                p += f'<title lang="en">{esc(shown)}</title>'
            elif is_movie(ep, series):
                # movies: title + year, no sub-title / episode-num
                yr = movie_year(ep, series) or (None if cid in nofilm_cids else lookup_year(title, desc, region))
                p += f'<title lang="en">{esc(add_year(shown, yr))}</title>'
            else:
                p += f'<title lang="en">{esc(shown)}</title>'
                if PLUTO_BLOCK_RE.search(title) or PLUTO_BLOCK_RE.search(shown):
                    season = number = None                # Pluto promo/card block: filler S/E
                    if PLUTO_BLOCK_RE.search(subtitle) or re.search(r"daytime card", subtitle, re.I):
                        subtitle = ""                     # card name as sub-title ("… - Daytime Card 30min")
                # season 1 is only decoded for proper episodes (with an episode title):
                # untitled weekly news/talk shows can genuinely be past episode 100
                if (isinstance(season, int) and isinstance(number, int) and season > 0
                        and (season >= 2 or subtitle)):
                    number = fix_episode_number(season, number, _nums.get((cid, title, season)))
                has_se = (isinstance(season, int) and isinstance(number, int) and season > 0
                          and number > 0 and cid not in placeholder_cids)
                ep_label = f"E{number:02d}" if has_se else ""
                if has_se:
                    en = epnum_sub(subtitle, title)
                    if en:                                # "Episode 5" next to S/E: pointless
                        a, b = en
                        if b and a == season * 100 + number and b > a:   # "Episode 305 & 306" = S03
                            a, b = a - season * 100, b - season * 100
                        if b and a == number and b > a:
                            ep_label = f"E{a:02d}-{b:02d}"    # double: S01 E03-04
                            subtitle = ""
                        elif not b:
                            subtitle = ""
                if subtitle and subtitle != title:
                    p += f'<sub-title lang="en">{esc(subtitle)}</sub-title>'
                if has_se:
                    p += f'<episode-num system="onscreen">S{season:02d} {ep_label}</episode-num>'
                    p += f'<episode-num system="xmltv_ns">{season - 1}.{number - 1}.</episode-num>'
            if desc:
                p += f'<desc lang="en">{esc(desc)}</desc>'
            if icon:
                p += f'<icon src="{esc(icon)}"/>'
            pr.append(p + '</programme>')
    print(f"    {len(pr)} programmes")
    return m3u, ch_meta, pr


# ─────────────────────────────── VOD / ON-DEMAND ────────────────────────────
# NOTE: VOD no-VPN is best-effort — BuddyChewChew never did VOD, so the ipv4
# playout host for VOD paths is unverified. Test one movie before trusting it.
def vod_categories(token, xff):
    return S.get("https://service-vod.clusters.pluto.tv/v4/vod/categories",
                 params={"includeItems": "false", "offset": "1000", "page": "1", "sort": "number:asc"},
                 headers=auth(token, xff), timeout=TIMEOUT).json().get("categories", [])


def vod_items(token, xff, cat_id):
    return S.get(f"https://service-vod.clusters.pluto.tv/v4/vod/categories/{cat_id}/items",
                 params={"offset": "0", "page": "1"}, headers=auth(token, xff), timeout=TIMEOUT).json()


def vod_item(token, xff, item_id):
    d = S.get("https://service-vod.clusters.pluto.tv/v4/vod/items",
              params={"ids": item_id}, headers=auth(token, xff), timeout=TIMEOUT).json()
    return d[0] if isinstance(d, list) and d else {}


def build_ondemand(region, xff):
    print(f"==> VOD {region}")
    token, stitcher = boot(xff)
    if not token:
        print(f"    skip VOD {region}: no token"); return None
    cats = vod_categories(token, xff)
    if not cats:
        print(f"    skip VOD {region}: no categories"); return None

    start = xmltv_time(datetime.now(timezone.utc) - timedelta(days=1))
    stop = xmltv_time(datetime.now(timezone.utc) + timedelta(days=1))
    chno = 9000
    m3u, ch_meta, pr = [], [], []

    for c in cats:
        if not c:
            continue
        catname = c.get("name", "Movies")
        try:
            items = vod_items(token, xff, c["_id"]).get("items", [])
        except Exception as e:
            print(f"    WARN VOD cat {catname}: {e}"); continue
        for it in items:
            if it.get("type") != "movie":
                continue
            iid = it.get("_id")
            if not iid:
                continue
            try:
                v = vod_item(token, xff, iid)
            except Exception:
                continue
            if not v:
                continue
            stitched = v.get("stitched", {}) or {}
            path = stitched.get("path")
            if not path:
                hls = next((p for p in (stitched.get("paths", []) or []) if p.get("type") == "hls"), None)
                path = hls.get("path") if hls else None
            if not path:
                continue
            logo = (v.get("featuredImage", {}) or {}).get("path", "") or ""
            oid = rid(iid, region)
            vname = add_year(v.get("name", ""), movie_year(v, v.get("series", {}) or {}))  # VOD = movies
            m3u.append(f'#EXTINF:-1 tvg-id="{esc(oid)}" tvg-logo="{esc(logo)}" '
                       f'tvg-chno="{chno}" group-title="{esc(catname)}",{vname}\n'
                       f'{playout_url(path, token, stitcher)}')
            ch_meta.append({"id": oid, "name": vname, "number": chno, "logo": logo})
            pr.append(f'<programme start="{start}" stop="{stop}" channel="{esc(oid)}">'
                      f'<title lang="en">{esc(vname)}</title>'
                      + (f'<desc lang="en">{esc(v.get("description", ""))}</desc>' if v.get("description") else "")
                      + (f'<icon src="{esc(logo)}"/>' if logo else "") + '</programme>')
            chno += 1
    print(f"    {len(ch_meta)} VOD items")
    return m3u, ch_meta, pr


# ─────────────────────────────── WRITERS ────────────────────────────────────
def write_m3u(path, body_lines):
    header = f'#EXTM3U url-tvg="{XTVG_BASE}{os.path.basename(path)[:-4]}.xml.gz"\n'
    with open(path, "w", encoding="utf-8") as f:
        f.write(header + "\n".join(body_lines) + "\n")


def _channel_xml(m):
    return (f'<channel id="{esc(m["id"])}"><display-name>{esc(m["name"])}</display-name>'
            f'<lcn>{m["number"]}</lcn>'
            + (f'<icon src="{esc(m["logo"])}"/>' if m["logo"] else "") + '</channel>')


_PR_KEY = re.compile(r'<programme start="([^"]*)"[^>]*channel="([^"]*)"')


def dedupe_programmes(pr_xml):
    """Keep the first programme per (channel, start). Duplicates come from 4h-slice
    seams and from the same channel id appearing in several regions; IPTVBoss
    chokes on them (export goes blank past the first duplicate)."""
    seen, out = set(), []
    for p in pr_xml:
        m = _PR_KEY.search(p)
        key = (m.group(2), m.group(1)) if m else p
        if key in seen:
            continue
        seen.add(key); out.append(p)
    return out


def write_epg(path, ch_meta, pr_xml):
    pr_xml = dedupe_programmes(pr_xml)
    seen, ch_xml = set(), []
    for m in ch_meta:                       # dedupe channel defs by id
        if m["id"] in seen:
            continue
        seen.add(m["id"]); ch_xml.append(_channel_xml(m))
    with open(path, "w", encoding="utf-8") as f:
        f.write('<?xml version="1.0" encoding="UTF-8"?>\n<tv generator-info-name="AltPluto">\n'
                + "\n".join(ch_xml) + "\n" + "\n".join(pr_xml) + "\n</tv>\n")


def merge_from_disk():
    """VPN mode runs one region per process, so build pluto_all by reading the
    per-region files back off disk (regions in REGIONS order)."""
    all_m3u = []
    for region in REGIONS:
        f = os.path.join(OUTDIR, f"pluto_{region}.m3u")
        if not os.path.exists(f):
            continue
        label = REGION_LABELS.get(region, region.upper())
        with open(f, encoding="utf-8") as fh:
            for line in fh:
                line = line.rstrip("\n")
                if line.startswith("#EXTINF"):
                    all_m3u.append(re.sub(r'group-title="[^"]*"', f'group-title="{esc(label)}"', line))
                elif line and not line.startswith("#EXTM3U"):
                    all_m3u.append(line)
    write_m3u(os.path.join(OUTDIR, "pluto_all.m3u"), all_m3u)

    seen, ch, pr = set(), [], []
    for region in REGIONS:
        f = os.path.join(OUTDIR, f"pluto_{region}.xml")
        if not os.path.exists(f):
            continue
        with open(f, encoding="utf-8") as fh:
            for line in fh:
                line = line.rstrip("\n")
                if line.startswith("<channel "):
                    m = re.search(r'id="([^"]*)"', line)
                    key = m.group(1) if m else line
                    if key in seen:
                        continue
                    seen.add(key); ch.append(line)
                elif line.startswith("<programme "):
                    pr.append(line)
    pr = dedupe_programmes(pr)
    with open(os.path.join(OUTDIR, "pluto_all.xml"), "w", encoding="utf-8") as fh:
        fh.write('<?xml version="1.0" encoding="UTF-8"?>\n<tv generator-info-name="AltPluto">\n'
                 + "\n".join(ch) + "\n" + "\n".join(pr) + "\n</tv>\n")
    print(f"==> merged {len(ch)} channels / {len(pr)} programmes into pluto_all")


# ── updates.log — rolling 7-day, per-country channel changes ─────────────────
# Before a region's M3U is overwritten, last run's copy (already in the repo) is
# compared with the new one by tvg-id: new id = Added, missing id = Removed, same
# id with a different name = Renamed. Changes accumulate per DAY in
# updates_state.json (several runs on one day merge into one date), days older than
# UPDATES_DAYS are pruned, and Updates.log is re-rendered newest day first.
UPDATES_LOG   = "updates.log"
UPDATES_STATE = "updates_state.json"
UPDATES_DAYS  = 7
_EXTINF = re.compile(r'^#EXTINF:-?\d+((?:\s+[\w-]+="[^"]*")*)\s*,(.*)$')


def m3u_names(lines):
    """{tvg-id: channel name} from M3U lines (a line may carry '\\n' + URL)."""
    out = {}
    for chunk in lines:
        for line in chunk.split("\n"):
            m = _EXTINF.match(line.strip())
            if not m:
                continue
            tid = re.search(r'tvg-id="([^"]*)"', m.group(1))
            name = html.unescape(m.group(2)).strip()
            if tid and tid.group(1):
                out[tid.group(1)] = name
    return out


def read_m3u_names(path):
    try:
        with open(path, encoding="utf-8") as f:
            return m3u_names(f.read().splitlines())
    except FileNotFoundError:
        return None


def diff_region(old, new):
    added   = [new[i] for i in new.keys() - old.keys()]
    removed = [old[i] for i in old.keys() - new.keys()]
    renamed = [[old[i], new[i]] for i in old.keys() & new.keys() if old[i] != new[i]]
    return added, removed, renamed


def _merge(lst, items):
    for it in items:
        if it not in lst:
            lst.append(it)


def render_updates_log(state):
    order = {r: n for n, r in enumerate(REGIONS)}
    out = [f"AltPluto channel changes - last {UPDATES_DAYS} days (newest first)",
           "Times in UTC. A date only appears if something changed that day.", ""]
    if not state:
        out.append("No channel changes in the last week.")
    for day in sorted(state, reverse=True):
        d = datetime.strptime(day, "%Y-%m-%d").strftime("%m/%d/%Y")
        out += ["=" * 40, d, "=" * 40, ""]
        for region in sorted(state[day], key=lambda r: order.get(r, 99)):
            rec = state[day][region]
            out.append(region.upper())
            for w in rec.get("warn", []):
                out.append(f"!! {w}")
            for note in rec.get("note", []):
                out.append(note)
            sections = []
            if rec.get("added"):
                sections.append(["Added"] + [f"+ {n}" for n in sorted(rec["added"], key=str.lower)])
            if rec.get("removed"):
                sections.append(["Removed"] + [f"- {n}" for n in sorted(rec["removed"], key=str.lower)])
            if rec.get("renamed"):
                sections.append(["Renamed"] + [f"~ {a} to {b}" for a, b in
                                               sorted(rec["renamed"], key=lambda x: x[0].lower())])
            for sec in sections:
                out.append("")
                out += sec
            out.append("")
            out.append("")
    return "\n".join(out).rstrip() + "\n"


def write_updates_log(changes, now=None):
    """changes: list of (region, old_names_or_None, new_names)."""
    now = now or datetime.now(timezone.utc)
    today = now.strftime("%Y-%m-%d")
    try:
        with open(UPDATES_STATE, encoding="utf-8") as f:
            state = json.load(f)
    except Exception:
        state = {}
    logged = 0
    for region, old, new in changes:
        if old is None:
            rec = state.setdefault(today, {}).setdefault(region, {})
            _merge(rec.setdefault("note", []),
                   [f"First snapshot ({len(new)} channels) - nothing to compare yet"])
            logged += 1
            continue
        added, removed, renamed = diff_region(old, new)
        if not (added or removed or renamed):
            continue
        rec = state.setdefault(today, {}).setdefault(region, {})
        if old and len(removed) > 0.5 * len(old):
            _merge(rec.setdefault("warn", []),
                   [f"{now:%H:%M} run: {len(removed)} of {len(old)} channels missing - "
                    "possibly a partial fetch, check the Actions log"])
        _merge(rec.setdefault("added", []), added)
        _merge(rec.setdefault("removed", []), removed)
        _merge(rec.setdefault("renamed", []), renamed)
        logged += 1
    cutoff = (now - timedelta(days=UPDATES_DAYS - 1)).strftime("%Y-%m-%d")
    state = {d: v for d, v in state.items() if d >= cutoff and v}
    with open(UPDATES_STATE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1, sort_keys=True)
    with open(UPDATES_LOG, "w", encoding="utf-8") as f:
        f.write(render_updates_log(state))
    print(f"==> Updates.log: {logged} region(s) changed this run; "
          f"{len(state)} day(s) in the 7-day window")


# ── status page (status.json for status.html in the PlexTV repo) ─────────────
def write_status(failed=()):
    """Every channel per country from the per-region M3Us on disk, plus freshness."""
    try:
        from status_page import update_status, epg_stats
    except ImportError:
        print("status_page.py missing - status page skipped"); return
    regions = {}
    for region in REGIONS:
        f = os.path.join(OUTDIR, f"pluto_{region}.m3u")
        if not os.path.exists(f):
            continue
        rows = []
        with open(f, encoding="utf-8") as fh:
            for line in fh:
                m = _EXTINF.match(line.strip())
                if not m:
                    continue
                attrs = dict(re.findall(r'([\w-]+)="([^"]*)"', m.group(1)))
                cid = attrs.get("tvg-id") or attrs.get("channel-id")
                if not cid:
                    continue
                rows.append({"id": cid, "name": html.unescape(m.group(2)).strip(),
                             "logo": attrs.get("tvg-logo", ""), "group": "",
                             "status": "free", "detail": "AltPluto · 720p"})
        regions[region] = {"name": REGION_LABELS.get(region, region.upper()), "channels": rows}
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    notes = ["Every AltPluto channel plays without a VPN (Pluto caps these streams at 720p)"]
    if failed:
        notes.append("Failed this run (kept last good playlist): " + ", ".join(r.upper() for r in failed))
    health = {"repo": "s-digweed/AltPluto", "every_h": 6,
              "m3u_updated": now, "epg_updated": now, "notes": notes}
    health.update(epg_stats(os.path.join(OUTDIR, "pluto_all.xml")))
    update_status("Pluto TV (AltPluto)", regions, "status.json", "status_state.json", health=health)


def main():
    os.makedirs(OUTDIR, exist_ok=True)
    if "--merge" in sys.argv:          # VPN workflow calls this after all regions
        merge_from_disk(); write_status(); return
    force_all = "--all" in sys.argv
    env_region = os.getenv("PLUTO_REGION", "").lower().strip()
    regions = list(REGIONS) if (force_all or not env_region) else [env_region]

    all_m3u, all_ch, all_pr = [], [], []
    changes, failed = [], []
    for region in regions:
        xff = None if USE_VPN else REGIONS.get(region)
        if not USE_VPN and not xff:
            print(f"!! no IP for region '{region}'"); continue
        try:
            res = build_region(region, xff)
        except Exception as e:
            print(f"    ERROR live {region}: {e}"); res = None
        if res:
            m3u, ch_meta, pr = res
            m3u_path = os.path.join(OUTDIR, f"pluto_{region}.m3u")
            changes.append((region, read_m3u_names(m3u_path), m3u_names(m3u)))
            write_m3u(m3u_path, m3u)
            write_epg(os.path.join(OUTDIR, f"pluto_{region}.xml"), ch_meta, pr)
            label = REGION_LABELS.get(region, region.upper())
            for line in m3u:
                if line.startswith("#EXTINF"):
                    line = re.sub(r'group-title="[^"]*"', f'group-title="{esc(label)}"', line)
                all_m3u.append(line)
            all_ch.extend(ch_meta); all_pr.extend(pr)
        else:
            failed.append(region)

        if ENABLE_ONDEMAND and region in ONDEMAND_REGIONS:
            try:
                vres = build_ondemand(region, xff)
            except Exception as e:
                print(f"    ERROR VOD {region}: {e}"); vres = None
            if vres:
                vm, vch, vpr = vres
                write_m3u(os.path.join(OUTDIR, f"pluto_ondemand_{region}.m3u"), vm)
                write_epg(os.path.join(OUTDIR, f"pluto_ondemand_{region}.xml"), vch, vpr)

    if WRITE_ALL and len(regions) > 1:
        write_m3u(os.path.join(OUTDIR, "pluto_all.m3u"), all_m3u)
        write_epg(os.path.join(OUTDIR, "pluto_all.xml"), all_ch, all_pr)
        print("==> wrote pluto_all.m3u / pluto_all.xml")

    save_year_cache()
    write_updates_log(changes)
    if len(regions) > 1:               # single-region VPN passes report via --merge
        write_status(failed)


if __name__ == "__main__":
    main()
