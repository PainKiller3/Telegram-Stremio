"""
Helper utilities for the /library catalog explorer.
Provides fast aggregated stats, paginated list queries with rich metadata tags,
and full single-item inspection with playable/stremio links.
"""

from __future__ import annotations

import re
import time
from typing import Any, Dict, List, Optional

import PTN

from Backend import db
from Backend.helper.metadata import resolve_cover_url
from Backend.helper.settings_manager import SettingsManager
from Backend.logger import LOGGER

# In-memory short-lived cache for ledger stats (5 minutes)
_STATS_CACHE: Dict[str, Any] = {"data": None, "expires": 0}

# In-memory LRU-style cache for library query pages (TTL: 3 minutes)
_QUERY_CACHE: Dict[str, tuple[float, dict]] = {}
_ITEM_CACHE: Dict[str, tuple[float, dict]] = {}
_CACHE_MAX_ENTRIES = 300
_CACHE_TTL = 180  # 3 minutes


def clear_library_cache() -> None:
    """Invalidates all in-memory caches for the library ledger and queries."""
    global _STATS_CACHE, _QUERY_CACHE, _ITEM_CACHE
    _STATS_CACHE = {"data": None, "expires": 0}
    _QUERY_CACHE.clear()
    _ITEM_CACHE.clear()


def _get_from_cache(cache: dict, key: str) -> Optional[dict]:
    now = time.time()
    if key in cache:
        exp, val = cache[key]
        if now < exp:
            return val
        del cache[key]
    return None


def _set_in_cache(cache: dict, key: str, val: dict, ttl: int = _CACHE_TTL) -> None:
    if len(cache) >= _CACHE_MAX_ENTRIES:
        # Prune oldest 20%
        oldest = sorted(cache.keys(), key=lambda k: cache[k][0])[: _CACHE_MAX_ENTRIES // 5]
        for k in oldest:
            cache.pop(k, None)
    cache[key] = (time.time() + ttl, val)


# Unified ISO 639-1 language registry: (code, display label, safe filename tokens)
_LANGUAGE_CATALOG = [
    ("en", "English", ("english", "eng")),
    ("hi", "Hindi", ("hindi", "hin")),
    ("ta", "Tamil", ("tamil", "tam")),
    ("te", "Telugu", ("telugu", "tel")),
    ("ml", "Malayalam", ("malayalam",)),
    ("kn", "Kannada", ("kannada",)),
    ("mr", "Marathi", ("marathi",)),
    ("pa", "Punjabi", ("punjabi",)),
    ("bn", "Bengali", ("bengali", "bangla")),
    ("gu", "Gujarati", ("gujarati",)),
    ("ur", "Urdu", ("urdu",)),
    ("or", "Odia", ("odia", "oriya")),
    ("as", "Assamese", ("assamese",)),
    ("bho", "Bhojpuri", ("bhojpuri",)),
    ("ja", "Japanese", ("japanese", "jpn")),
    ("ko", "Korean", ("korean",)),
    ("zh", "Chinese", ("chinese", "mandarin", "cantonese")),
    ("es", "Spanish", ("spanish", "espanol")),
    ("fr", "French", ("french", "francais")),
    ("de", "German", ("german", "deutsch")),
    ("it", "Italian", ("italian", "italiano")),
    ("pt", "Portuguese", ("portuguese", "portugues")),
    ("ru", "Russian", ("russian",)),
    ("ar", "Arabic", ("arabic",)),
    ("tr", "Turkish", ("turkish",)),
    ("th", "Thai", ("thai",)),
    ("id", "Indonesian", ("indonesian",)),
    ("ms", "Malay", ("malay",)),
    ("vi", "Vietnamese", ("vietnamese",)),
    ("tl", "Filipino", ("filipino", "tagalog")),
    ("fa", "Persian", ("persian", "farsi")),
    ("pl", "Polish", ("polish",)),
    ("nl", "Dutch", ("dutch",)),
    ("sv", "Swedish", ("swedish",)),
    ("da", "Danish", ("danish",)),
    ("no", "Norwegian", ("norwegian",)),
    ("nb", "Norwegian", ()),
    ("fi", "Finnish", ("finnish",)),
    ("uk", "Ukrainian", ("ukrainian",)),
    ("he", "Hebrew", ("hebrew",)),
    ("el", "Greek", ("greek",)),
    ("cs", "Czech", ("czech",)),
    ("ro", "Romanian", ("romanian",)),
    ("hu", "Hungarian", ("hungarian",)),
]

_LANG_LABELS: Dict[str, str] = {code: label for code, label, _ in _LANGUAGE_CATALOG}
_LANG_ALIASES: Dict[str, tuple] = {code: aliases for code, _, aliases in _LANGUAGE_CATALOG if aliases}
_NAME_TO_LANG: Dict[str, str] = {}
_TOKEN_TO_LANG: Dict[str, str] = {}
for _code, _label, _aliases in _LANGUAGE_CATALOG:
    _NAME_TO_LANG.setdefault(_code, _code)
    _NAME_TO_LANG.setdefault(_label.lower(), _code)
    for _alias in _aliases:
        _NAME_TO_LANG.setdefault(_alias, _code)
        _TOKEN_TO_LANG[_alias] = _code

# Canonical ISO aliases for merged display (e.g. Norwegian Bokmal -> Norwegian, Chinese variants -> Chinese)
_CANONICAL_LANG_MAP = {"nb": "no", "nn": "no", "cn": "zh"}
_IGNORED_LANG_CODES = {"", "xx", "und", "zxx", "none", "null", "n/a"}

_ALL_LANG_TOKENS_SORTED = sorted(_TOKEN_TO_LANG.keys(), key=len, reverse=True)
_ALL_LANG_ALIAS_RE = re.compile(
    r"(?<![a-z0-9])(" + "|".join(re.escape(t) for t in _ALL_LANG_TOKENS_SORTED) + r")(?![a-z0-9])",
    re.IGNORECASE,
)


def _normalize_lang_code(raw: Optional[str]) -> str:
    """Normalize ISO language codes or full language names to a canonical lowercase code."""
    if not raw:
        return ""
    val = str(raw).strip().lower()
    if val in _IGNORED_LANG_CODES:
        return ""
    if val in _NAME_TO_LANG:
        code = _NAME_TO_LANG[val]
        return _CANONICAL_LANG_MAP.get(code, code)
    base = re.split(r"[-_]", val)[0]
    if base in _IGNORED_LANG_CODES:
        return ""
    if base in _NAME_TO_LANG:
        code = _NAME_TO_LANG[base]
        return _CANONICAL_LANG_MAP.get(code, code)
    if re.fullmatch(r"[a-z]{2,3}", base):
        return _CANONICAL_LANG_MAP.get(base, base)
    return ""


def get_language_label(code: str) -> str:
    """Return a human-friendly label for a normalized language code."""
    norm = _normalize_lang_code(code) or str(code or "").strip().lower()
    if norm in _LANG_LABELS:
        return _LANG_LABELS[norm]
    return norm.upper() if norm else "Unknown"


def _detect_filename_lang_codes(filename: str) -> List[str]:
    """Detect canonical language codes mentioned in a release filename."""
    if not filename:
        return []
    found: List[str] = []
    for m in _ALL_LANG_ALIAS_RE.finditer(filename):
        code = _TOKEN_TO_LANG.get(m.group(1).lower(), "")
        if code and code not in found:
            found.append(code)
    return found


_UHD_QUAL_RE = re.compile(r"(?<![a-z0-9])(?:2160p?|4k|uhd)(?![a-z0-9])", re.IGNORECASE)
_LOWER_RES_RE = re.compile(r"(?<![a-z0-9])(?:1440p|1080p|720p|576p|480p|360p|ds4k)(?![a-z0-9])", re.IGNORECASE)
_UHD_NAME_PATTERN = (
    r"(?<![a-z0-9])2160p?(?![a-z0-9])"
    r"|^(?!.*(?<![a-z0-9])(?:1440p|1080p|720p|576p|480p|360p|ds4k)(?![a-z0-9])).*(?<![a-z0-9])(?:4k|uhd)(?![a-z0-9])"
)
_UHD_NAME_RE = re.compile(_UHD_NAME_PATTERN, re.IGNORECASE)


def _is_uhd_file(quality: Optional[str], name: Optional[str]) -> bool:
    """Return True only when a file is genuinely 2160p/4K UHD (not 1080p with 4K site tags or DS4K)."""
    q = str(quality or "").strip()
    n = str(name or "").strip()
    if q:
        if _LOWER_RES_RE.search(q):
            return False
        if _UHD_QUAL_RE.search(q):
            return True
    if not n:
        return False
    return bool(_UHD_NAME_RE.search(n))


def parse_filename_meta(filename: str) -> Dict[str, Any]:
    """Parse resolution, codec, audio, source, and languages from video filename."""
    if not filename:
        return {
            "res": "",
            "codec": "",
            "quality": "",
            "audio": "",
            "langs": [],
        }

    p = PTN.parse(filename)
    res = str(p.get("resolution") or "")
    fl = filename.lower()
    if not res:
        if _UHD_NAME_RE.search(filename):
            res = "2160p"
        elif re.search(r"(?<![a-z0-9])1440p(?![a-z0-9])", fl):
            res = "1440p"
        elif re.search(r"(?<![a-z0-9])1080p(?![a-z0-9])", fl):
            res = "1080p"
        elif re.search(r"(?<![a-z0-9])720p(?![a-z0-9])", fl):
            res = "720p"
        elif re.search(r"(?<![a-z0-9])480p(?![a-z0-9])", fl):
            res = "480p"

    codec = str(p.get("codec") or "")
    if not codec:
        if "x265" in fl or "hevc" in fl or "h265" in fl or "h.265" in fl:
            codec = "HEVC"
        elif "x264" in fl or "h264" in fl or "avc" in fl or "h.264" in fl:
            codec = "H.264"
        elif "av1" in fl:
            codec = "AV1"

    quality = str(p.get("quality") or "")
    if not quality:
        if "web-dl" in fl or "webdl" in fl:
            quality = "WEB-DL"
        elif "webr" in fl:
            quality = "WEBRip"
        elif "bluray" in fl or "bdrip" in fl:
            quality = "BluRay"

    audio = str(p.get("audio") or "")
    if not audio:
        if "atmos" in fl:
            audio = "Atmos"
        elif "ddp" in fl or "eac3" in fl:
            audio = "DDP"
        elif "ac3" in fl or "dd" in fl:
            audio = "DD"
        elif "dts" in fl:
            audio = "DTS"
        elif "aac" in fl:
            audio = "AAC"

    langs: List[str] = []
    lang = p.get("language")
    if isinstance(lang, str) and lang:
        langs.append(get_language_label(lang) if _normalize_lang_code(lang) else lang.capitalize())
    elif isinstance(lang, list):
        for l in lang:
            if isinstance(l, str) and l:
                label = get_language_label(l) if _normalize_lang_code(l) else l.capitalize()
                if label not in langs:
                    langs.append(label)

    for code in _detect_filename_lang_codes(filename):
        label = get_language_label(code)
        if label not in langs:
            langs.append(label)

    for l_key, l_val in (("dual", "Dual Audio"), ("multi", "Multi Audio")):
        if re.search(rf"(?<![a-z0-9]){l_key}(?![a-z0-9])", fl) and l_val not in langs:
            langs.append(l_val)

    return {
        "res": res,
        "codec": codec,
        "quality": quality,
        "audio": audio,
        "langs": langs,
    }


def extract_media_summary(doc: dict, media_type: str) -> dict:
    """Extract card representation including quality tags, language badges, and file counts."""
    tmdb_id = doc.get("tmdb_id")
    db_index = doc.get("db_index", 1)
    imdb_id = doc.get("imdb_id") or ""
    title = doc.get("title_english") or doc.get("title") or "Unknown"
    release_year = doc.get("release_year")
    poster = resolve_cover_url(doc.get("poster") or "")
    backdrop = resolve_cover_url(doc.get("backdrop") or "")
    rating = doc.get("rating")
    genres = doc.get("genres") or []
    orig_lang = (doc.get("original_language") or "").strip().lower()

    has_uhd = False
    file_count = 0
    season_count = 0
    episodes_count = 0

    if media_type == "movie":
        telegram_files = doc.get("telegram") or []
        file_count = len(telegram_files)
        for f in telegram_files:
            if _is_uhd_file(f.get("quality"), f.get("name")):
                has_uhd = True
    else:
        seasons = doc.get("seasons") or []
        season_count = len(seasons)
        for s in seasons:
            for ep in (s.get("episodes") or []):
                episodes_count += 1
                for f in (ep.get("telegram") or []):
                    file_count += 1
                    if _is_uhd_file(f.get("quality"), f.get("name")):
                        has_uhd = True

    key = f"{media_type}-{db_index}-{tmdb_id}"
    return {
        "key": key,
        "type": media_type,
        "tmdb_id": tmdb_id,
        "db_index": db_index,
        "imdb_id": imdb_id,
        "title": title,
        "release_year": release_year,
        "poster": poster,
        "backdrop": backdrop,
        "rating": rating,
        "genres": genres[:3] if genres else [],
        "files": file_count,
        "original_language": orig_lang,
        "uhd": has_uhd,
        "seasons": season_count if media_type in ("tv", "series") else None,
        "episodes": episodes_count if media_type in ("tv", "series") else None,
    }


async def get_library_stats() -> dict:
    """Calculates or fetches cached stats for the ledger bar."""
    now = time.time()
    if _STATS_CACHE["data"] and now < _STATS_CACHE["expires"]:
        return _STATS_CACHE["data"]

    movies_count = 0
    shows_count = 0
    lang_counts: Dict[str, int] = {}
    storage_keys = [k for k in db.dbs.keys() if k.startswith("storage_")]

    def _tally_doc_langs(orig: Optional[str], names: List[str]) -> None:
        doc_langs = set()
        norm = _normalize_lang_code(orig)
        if norm:
            doc_langs.add(norm)
        for fname in names:
            for code in _detect_filename_lang_codes(fname):
                doc_langs.add(code)
        for code in doc_langs:
            lang_counts[code] = lang_counts.get(code, 0) + 1

    for k in storage_keys:
        try:
            m_c = await db.dbs[k]["movie"].count_documents({"telegram.0": {"$exists": True}})
            s_c = await db.dbs[k]["tv"].count_documents({"seasons.episodes.telegram.0": {"$exists": True}})
            movies_count += m_c
            shows_count += s_c

            async for doc in db.dbs[k]["movie"].find(
                {"telegram.0": {"$exists": True}},
                {"_id": 0, "original_language": 1, "telegram.name": 1},
            ):
                names = [str(f.get("name") or "") for f in (doc.get("telegram") or []) if f.get("name")]
                _tally_doc_langs(doc.get("original_language"), names)

            async for doc in db.dbs[k]["tv"].find(
                {"seasons.episodes.telegram.0": {"$exists": True}},
                {"_id": 0, "original_language": 1, "seasons.episodes.telegram.name": 1},
            ):
                names = [
                    str(f.get("name") or "")
                    for s in (doc.get("seasons") or [])
                    for ep in (s.get("episodes") or [])
                    for f in (ep.get("telegram") or [])
                    if f.get("name")
                ]
                _tally_doc_langs(doc.get("original_language"), names)
        except Exception as e:
            LOGGER.debug(f"[Library] Error counting docs in {k}: {e}")

    # Count active tokens / users safely matching admin/access logic
    active_users = 0
    try:
        from datetime import datetime
        now_dt = datetime.utcnow()
        sub_on = bool(SettingsManager.current().subscription)
        tokens = await db.get_all_api_tokens()

        # Map subscribers for rapid subscription checking
        subscriber_map = {}
        if sub_on:
            try:
                for u in await db.get_all_subscribers():
                    subscriber_map[str(u.get("_id"))] = u
            except Exception:
                pass

        seen_user_ids = set()

        for t in tokens:
            token_user_id = t.get("user_id")
            uid_str = str(token_user_id) if token_user_id is not None else None
            user = None
            if uid_str:
                seen_user_ids.add(uid_str)
                user = subscriber_map.get(uid_str)
                if not user:
                    try:
                        user = await db.get_user(int(token_user_id))
                    except Exception:
                        pass

            is_admin = bool(t.get("is_admin")) or (uid_str and db._is_owner(int(token_user_id)))
            lifetime = bool(t.get("subscription_exempt"))
            token_expiry = t.get("expires_at")
            user_sub_expiry = user.get("subscription_expiry") if user else None
            sub_status = user.get("subscription_status") if user else None

            if not sub_on:
                is_expired = False
            elif is_admin or lifetime:
                is_expired = False
            elif token_expiry is not None:
                # token_expiry can be datetime or timestamp
                exp_dt = datetime.fromtimestamp(token_expiry) if isinstance(token_expiry, (int, float)) else token_expiry
                is_expired = exp_dt < now_dt
            elif user and sub_status == "active" and user_sub_expiry:
                exp_dt = datetime.fromtimestamp(user_sub_expiry) if isinstance(user_sub_expiry, (int, float)) else user_sub_expiry
                is_expired = exp_dt < now_dt
            else:
                is_expired = True

            if not is_expired:
                active_users += 1

        # Also count subscribers who don't have a token doc yet but have active sub
        if sub_on:
            for uid_str, u in subscriber_map.items():
                if uid_str not in seen_user_ids:
                    if db.is_subscription_active(u, now_dt):
                        active_users += 1

    except Exception as e:
        LOGGER.debug(f"[Library] Error counting active users: {e}")

    languages = [
        {"code": code, "label": get_language_label(code), "count": count}
        for code, count in sorted(
            lang_counts.items(),
            key=lambda kv: (-kv[1], get_language_label(kv[0]).lower()),
        )
        if count > 0
    ]

    stats = {
        "movies": movies_count,
        "shows": shows_count,
        "total_titles": movies_count + shows_count,
        "active_users": max(active_users, 1),
        "languages": languages,
        "updated_at": int(now),
    }

    _STATS_CACHE["data"] = stats
    _STATS_CACHE["expires"] = now + 300  # 5 minutes
    return stats


def _build_language_regex(lang_code: str) -> Optional[str]:
    """Build a safe regex matching full audio/language tokens for the given language."""
    aliases = list(_LANG_ALIASES.get(lang_code) or ())
    label = _LANG_LABELS.get(lang_code, "").lower()
    if label and label not in aliases:
        aliases.append(label)
    # Include canonical sub-codes mapped to this language (e.g. nb/nn -> no)
    for sub_code, parent_code in _CANONICAL_LANG_MAP.items():
        if parent_code == lang_code:
            for a in _LANG_ALIASES.get(sub_code, ()):
                if a not in aliases:
                    aliases.append(a)
    if not aliases:
        return None
    joined = "|".join(re.escape(a) for a in sorted(set(aliases), key=len, reverse=True))
    return rf"(?<![a-z0-9])(?:{joined})(?![a-z0-9])"


def _doc_matches_language(doc: dict, lang_code: str) -> bool:
    """Verify whether a title matches a language via original_language or release filenames."""
    if not lang_code:
        return True
    if _normalize_lang_code(doc.get("original_language")) == lang_code:
        return True
    fname_re = _build_language_regex(lang_code)
    if not fname_re:
        return False
    pattern = re.compile(fname_re, re.IGNORECASE)
    for f in (doc.get("telegram") or []):
        if pattern.search(str(f.get("name") or "")):
            return True
    for s in (doc.get("seasons") or []):
        for ep in (s.get("episodes") or []):
            for f in (ep.get("telegram") or []):
                if pattern.search(str(f.get("name") or "")):
                    return True
    return False


def _resolve_filter_params(filter_tag: str, lang: str, uhd: bool) -> tuple[str, bool]:
    """Resolve explicit lang/uhd parameters while preserving legacy filter=... values."""
    tag = (filter_tag or "all").strip().lower()
    resolved_uhd = bool(uhd) or tag == "uhd"
    resolved_lang = _normalize_lang_code(lang)
    if not resolved_lang and tag not in ("", "all", "uhd"):
        resolved_lang = _normalize_lang_code(tag)
    return resolved_lang, resolved_uhd


def _build_db_filters(lang_code: str = "", uhd: bool = False) -> tuple[dict, dict]:
    """Construct MongoDB filters combining language (original + dubbed filename) and 4K quality."""
    movie_clauses: List[dict] = [{"telegram.0": {"$exists": True}}]
    tv_clauses: List[dict] = [{"seasons.episodes.telegram.0": {"$exists": True}}]

    if lang_code:
        # Match canonical ISO code, variants like 'en-US'/'nb', or full English name in original_language
        lang_codes = [lang_code] + [k for k, v in _CANONICAL_LANG_MAP.items() if v == lang_code]
        orig_pattern = "|".join(re.escape(c) for c in lang_codes)
        label = _LANG_LABELS.get(lang_code, "")
        orig_regex = (
            rf"^(?:(?:{orig_pattern})(?:$|[-_])|{re.escape(label)}$)"
            if label
            else rf"^(?:{orig_pattern})(?:$|[-_])"
        )
        orig_match = {"original_language": {"$regex": orig_regex, "$options": "i"}}
        fname_regex = _build_language_regex(lang_code)
        if fname_regex:
            movie_clauses.append({"$or": [orig_match, {"telegram.name": {"$regex": fname_regex, "$options": "i"}}]})
            tv_clauses.append({"$or": [orig_match, {"seasons.episodes.telegram.name": {"$regex": fname_regex, "$options": "i"}}]})
        else:
            movie_clauses.append(orig_match)
            tv_clauses.append(orig_match)

    if uhd:
        uhd_file_match = {
            "$or": [
                {"quality": {"$regex": r"(?<![a-z0-9])(?:2160p?|4k|uhd)(?![a-z0-9])", "$options": "i"}},
                {
                    "name": {"$regex": _UHD_NAME_PATTERN, "$options": "i"},
                    "quality": {"$not": {"$regex": r"(?<![a-z0-9])(?:1440p|1080p|720p|576p|480p|360p|ds4k)(?![a-z0-9])", "$options": "i"}},
                },
            ]
        }
        movie_clauses.append({"telegram": {"$elemMatch": uhd_file_match}})
        tv_clauses.append({"seasons.episodes.telegram": {"$elemMatch": uhd_file_match}})

    movie_f = movie_clauses[0] if len(movie_clauses) == 1 else {"$and": movie_clauses}
    tv_f = tv_clauses[0] if len(tv_clauses) == 1 else {"$and": tv_clauses}
    return movie_f, tv_f


async def query_library_list(
    media_type: str = "all",
    filter_tag: str = "all",
    sort_by: str = "recent",
    query: str = "",
    page: int = 1,
    page_size: int = 36,
    lang: str = "",
    uhd: bool = False,
) -> dict:
    """
    Paginated search and filter query across movies and tv shows in TeleStremio.
    Supports in-memory caching for lightning fast pagination & filter switches.
    """
    lang_code, uhd_only = _resolve_filter_params(filter_tag, lang, uhd)
    cache_key = f"{media_type}:{lang_code}:{int(uhd_only)}:{sort_by}:{query}:{page}:{page_size}"
    cached = _get_from_cache(_QUERY_CACHE, cache_key)
    if cached:
        return cached

    movie_filter, tv_filter = _build_db_filters(lang_code, uhd_only)

    # 1. Search Query Branch
    if query and query.strip():
        q = query.strip()
        m_type = None if media_type == "all" else ("tv" if media_type in ("tv", "series") else "movie")

        search_res = await db.search_documents(
            query=q,
            page=page,
            page_size=page_size,
            extra_filter=tv_filter if m_type == "tv" else (movie_filter if m_type == "movie" else None),
            media_type=m_type,
            extra_movie_filter=movie_filter,
            extra_tv_filter=tv_filter,
        )
        raw_items = search_res.get("results") or []
        total = search_res.get("total_count", 0)

        items = []
        for doc in raw_items:
            m_t = doc.get("media_type") or ("tv" if "seasons" in doc else "movie")
            summary = extract_media_summary(doc, m_t)
            if not summary["files"]:
                continue
            if lang_code and not _doc_matches_language(doc, lang_code):
                continue
            if uhd_only and not summary["uhd"]:
                continue
            items.append(summary)

        stats = await get_library_stats()
        out = {
            "total": total,
            "page": page,
            "page_size": page_size,
            "pages": max(1, (total + page_size - 1) // page_size),
            "items": items,
            "stats": stats,
        }
        _set_in_cache(_QUERY_CACHE, cache_key, out)
        return out

    # 2. Browse / Paginated Sort Branch
    if sort_by == "title":
        sort_params = [("title", "asc")]
    elif sort_by == "year":
        sort_params = [("release_year", "desc")]
    else:
        sort_params = [("updated_on", "desc")]

    items = []
    total = 0

    if media_type == "movie":
        res = await db.sort_movies(sort_params, page, page_size, extra_filter=movie_filter)
        total = res.get("total_count", 0)
        for doc in res.get("movies", []):
            summary = extract_media_summary(doc, "movie")
            if not summary["files"]:
                continue
            items.append(summary)
    elif media_type in ("tv", "series"):
        res = await db.sort_tv_shows(sort_params, page, page_size, extra_filter=tv_filter)
        total = res.get("total_count", 0)
        for doc in res.get("tv_shows", []):
            summary = extract_media_summary(doc, "tv")
            if not summary["files"]:
                continue
            items.append(summary)
    else:
        half = max(1, page_size // 2)
        m_res = await db.sort_movies(sort_params, page, half, extra_filter=movie_filter)
        t_res = await db.sort_tv_shows(sort_params, page, half, extra_filter=tv_filter)
        total = m_res.get("total_count", 0) + t_res.get("total_count", 0)

        for doc in m_res.get("movies", []):
            summary = extract_media_summary(doc, "movie")
            if not summary["files"]:
                continue
            items.append(summary)

        for doc in t_res.get("tv_shows", []):
            summary = extract_media_summary(doc, "tv")
            if not summary["files"]:
                continue
            items.append(summary)

    stats = await get_library_stats()
    out = {
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": max(1, (total + page_size - 1) // page_size),
        "items": items,
        "stats": stats,
    }
    _set_in_cache(_QUERY_CACHE, cache_key, out)
    return out


async def get_library_item_details(key: str) -> Optional[dict]:
    """
    Fetch comprehensive item detail for modal preview, including seasons,
    episodes, file codecs, stream urls, and deep links.
    key format: 'movie-{db_index}-{tmdb_id}' or 'tv-{db_index}-{tmdb_id}'
    """
    cached = _get_from_cache(_ITEM_CACHE, key)
    if cached:
        return cached

    parts = key.split("-")
    if len(parts) < 3:
        return None

    media_type = parts[0]
    try:
        db_index = int(parts[1])
        tmdb_id = int(parts[2])
    except ValueError:
        return None

    db_key = f"storage_{db_index}"
    if db_key not in db.dbs:
        return None

    col_name = "tv" if media_type in ("tv", "series") else "movie"
    doc = await db.dbs[db_key][col_name].find_one({"tmdb_id": tmdb_id})
    if not doc:
        return None

    title = doc.get("title_english") or doc.get("title") or "Unknown"
    imdb_id = doc.get("imdb_id") or ""
    poster = resolve_cover_url(doc.get("poster") or "")
    backdrop = resolve_cover_url(doc.get("backdrop") or "")

    stremio_type = "series" if col_name == "tv" else "movie"
    stremio_id = imdb_id or f"tmdb:{tmdb_id}"
    stremio_open_url = f"/open/stremio/{col_name}/{stremio_id}"
    nuvio_open_url = f"/open/nuvio/{col_name}/{stremio_id}"
    stremio_web_url = f"https://web.stremio.com/#/detail/{stremio_type}/{stremio_id}"

    result = {
        "key": key,
        "type": col_name,
        "tmdb_id": tmdb_id,
        "db_index": db_index,
        "imdb_id": imdb_id,
        "title": title,
        "original_title": doc.get("original_title"),
        "original_language": doc.get("original_language"),
        "release_year": doc.get("release_year"),
        "poster": poster,
        "backdrop": backdrop,
        "description": doc.get("description") or doc.get("overview") or "",
        "genres": doc.get("genres") or [],
        "rating": doc.get("rating"),
        "logo": resolve_cover_url(doc.get("logo") or ""),
        "runtime": doc.get("runtime"),
        "stremio_url": stremio_open_url,
        "nuvio_url": nuvio_open_url,
        "stremio_web_url": stremio_web_url,
        "imdb_url": f"https://www.imdb.com/title/{imdb_id}" if imdb_id else None,
        "tmdb_url": f"https://www.themoviedb.org/{'tv' if col_name == 'tv' else 'movie'}/{tmdb_id}",
    }

    if col_name == "movie":
        files = []
        for f in (doc.get("telegram") or []):
            fname = f.get("name") or f"{title}.mkv"
            meta = parse_filename_meta(fname)
            res_val = meta["res"] or f.get("quality") or "HD"
            files.append({
                "name": fname,
                "res": res_val,
                "codec": meta["codec"],
                "quality": meta["quality"],
                "audio": meta["audio"],
                "langs": meta["langs"],
            })
        result["files"] = files
    else:
        seasons_data = []
        for s in (doc.get("seasons") or []):
            sn = s.get("season_number") or 0
            episodes_data = []
            for ep in (s.get("episodes") or []):
                en = ep.get("episode_number") or 0
                ep_files = []
                for f in (ep.get("telegram") or []):
                    fname = f.get("name") or f"Episode {en}.mkv"
                    meta = parse_filename_meta(fname)
                    res_val = meta["res"] or f.get("quality") or "HD"
                    ep_files.append({
                        "name": fname,
                        "res": res_val,
                        "codec": meta["codec"],
                        "quality": meta["quality"],
                        "audio": meta["audio"],
                        "langs": meta["langs"],
                    })
                episodes_data.append({
                    "n": en,
                    "title": ep.get("title") or f"Episode {en}",
                    "released": ep.get("released") or "",
                    "backdrop": resolve_cover_url(ep.get("episode_backdrop") or ""),
                    "overview": ep.get("overview") or "",
                    "files": ep_files,
                })
            episodes_data.sort(key=lambda ep: ep["n"])
            seasons_data.append({
                "n": sn,
                "title": s.get("title") or f"Season {sn}",
                "episodes": episodes_data,
            })
        seasons_data.sort(key=lambda s: s["n"])
        result["seasons"] = seasons_data

    _set_in_cache(_ITEM_CACHE, key, result, ttl=300)
    return result
