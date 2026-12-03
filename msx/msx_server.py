#!/usr/bin/env python3
"""
SmartTV-Hub local server for Media Station X (macOS).
Serves MSX JSON menus, cleaned IPTV playlists, live JustWatch releases,
Khujand weather + Hanafi prayer times, local assets, and a CORS-safe HLS proxy.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import http.server
import json
import os
import re
import socketserver
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

HOST = os.environ.get("MSX_HOST", "127.0.0.1")
PORT = int(os.environ.get("MSX_PORT", "8765"))
BASE_URL = f"http://{HOST}:{PORT}"

ROOT_DIR = Path(__file__).resolve().parent.parent
MSX_DIR = Path(__file__).resolve().parent
CACHE_DIR = MSX_DIR / "cache"
CACHE_DIR.mkdir(parents=True, exist_ok=True)

PLAYLISTS_DIR = ROOT_DIR / "playlists"
WALLPAPERS_DIR = ROOT_DIR / "wallpapers"
BANNERS_DIR = ROOT_DIR / "tools" / "assets"

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

PLAYLIST_CATALOG = [
    ("tv", "Телевидение", "01_Телевидение.m3u", "Основные и федеральные ТВ-каналы"),
    ("cinema", "Кино и Сериалы", "02_Кино_и_Сериалы.m3u", "Фильмовые и сериальные каналы"),
    ("sport", "Спорт", "03_Спорт.m3u", "Матч ТВ, Eurosport, UFC и спортивные трансляции"),
    ("science", "Познавательные", "04_Познавательные.m3u", "Discovery, National Geographic, история и наука"),
    ("kids", "Детские", "05_Детские.m3u", "Мультфильмы и детские каналы"),
    ("cis", "Все каналы СНГ", "06_Все_Каналы_СНГ.m3u", "Подборка каналов стран СНГ"),
    ("unified", "Единый плейлист", "00_Единый_Плейлист_Все_Каналы.m3u", "Очищенный единый плейлист"),
    ("master", "Мастер плейлист", "00_Мастер_Плейлист_Все_Рабочие_Каналы.m3u", "Все рабочие каналы по группам"),
]

# Simple thread-safe in-memory + disk TTL cache
_CACHE_LOCK = threading.Lock()
_MEM_CACHE: dict[str, tuple[float, Any]] = {}

_SSL_CTX = ssl.create_default_context()


def cache_get(key: str, ttl_sec: int) -> Any | None:
    now = time.time()
    with _CACHE_LOCK:
        entry = _MEM_CACHE.get(key)
        if entry and (now - entry[0]) < ttl_sec:
            return entry[1]
    disk_file = CACHE_DIR / f"{hashlib.md5(key.encode()).hexdigest()}.json"
    if disk_file.exists():
        try:
            raw = json.loads(disk_file.read_text(encoding="utf-8"))
            if (now - raw.get("ts", 0)) < ttl_sec:
                val = raw.get("data")
                with _CACHE_LOCK:
                    _MEM_CACHE[key] = (raw["ts"], val)
                return val
        except Exception:
            pass
    return None


def cache_set(key: str, data: Any) -> None:
    now = time.time()
    with _CACHE_LOCK:
        _MEM_CACHE[key] = (now, data)
    disk_file = CACHE_DIR / f"{hashlib.md5(key.encode()).hexdigest()}.json"
    try:
        disk_file.write_text(
            json.dumps({"ts": now, "data": data}, ensure_ascii=False),
            encoding="utf-8",
        )
    except Exception:
        pass


def fetch_json(url: str, method: str = "GET", body: bytes | None = None, headers: dict[str, str] | None = None, timeout: int = 8) -> Any:
    req = urllib.request.Request(url, data=body, method=method)
    req.add_header("User-Agent", USER_AGENT)
    if headers:
        for k, v in headers.items():
            req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=timeout, context=_SSL_CTX) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


# ---------------------------------------------------------------------------
# M3U Playlist Parser
# ---------------------------------------------------------------------------
_ATTR_RE = re.compile(r'([\w-]+)\s*=\s*"([^"]*)"')
_PLAYLIST_CACHE: dict[str, tuple[float, list[dict[str, str]]]] = {}


def parse_m3u(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    mtime = path.stat().st_mtime
    cached = _PLAYLIST_CACHE.get(str(path))
    if cached and cached[0] == mtime:
        return cached[1]

    channels: list[dict[str, str]] = []
    cur_meta: dict[str, str] | None = None
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return []

    for line in lines:
        s = line.strip()
        if not s:
            continue
        if s.startswith("#EXTINF:"):
            attrs = dict(_ATTR_RE.findall(s))
            comma_idx = s.rfind(",")
            name = s[comma_idx + 1 :].strip() if comma_idx != -1 else "Канал"
            cur_meta = {
                "name": name or "Канал",
                "group": attrs.get("group-title", "Общие") or "Общие",
                "logo": attrs.get("tvg-logo", ""),
            }
        elif s.startswith("#"):
            continue
        elif "://" in s:
            meta = cur_meta or {"name": s.rsplit("/", 1)[-1] or "Поток", "group": "Общие", "logo": ""}
            channels.append(
                {
                    "name": meta["name"],
                    "group": meta["group"],
                    "logo": meta["logo"],
                    "url": s,
                }
            )
            cur_meta = None

    _PLAYLIST_CACHE[str(path)] = (mtime, channels)
    return channels


def get_playlist_by_slug(slug: str) -> tuple[str, list[dict[str, str]]] | None:
    for s, title, filename, _ in PLAYLIST_CATALOG:
        if s == slug:
            return title, parse_m3u(PLAYLISTS_DIR / filename)
    return None


def make_channel_item(ch: dict[str, str]) -> dict[str, Any]:
    raw_url = ch["url"]
    proxied = f"{BASE_URL}/proxy?url={urllib.parse.quote(raw_url, safe='')}"
    action = f"video:{proxied}"
    item: dict[str, Any] = {
        "title": ch["name"],
        "titleFooter": ch["group"],
        "playerLabel": ch["name"],
        "action": action,
        "properties": {
            "button:content:icon": "play-arrow",
            "button:content:label": "Смотреть",
            "control:type": "video",
        },
    }
    if ch.get("logo"):
        item["image"] = ch["logo"]
        item["imageFiller"] = "default"
    else:
        item["icon"] = "live-tv"
    return item


# ---------------------------------------------------------------------------
# JustWatch Releases (matching SmartOs Launcher ReleasesManager)
# ---------------------------------------------------------------------------
def get_justwatch_releases() -> list[dict[str, Any]]:
    cached = cache_get("justwatch_releases", ttl_sec=6 * 3600)
    if cached:
        return cached

    query = (
        "query P($country: Country!, $language: Language!, $first: Int!, $filter: TitleFilter) {"
        " popularTitles(country: $country, filter: $filter, first: $first, sortBy: TRENDING, sortRandomSeed: 0) {"
        " edges { node { id objectType content(country: $country, language: $language) {"
        " title originalReleaseYear shortDescription genres { shortName } backdrops { backdropUrl } scoring { imdbScore }"
        " } } } } }"
    )
    year_now = max(dt.datetime.now().year, 2025)
    combined: list[dict[str, Any]] = []
    seen_titles: set[str] = set()

    for obj_type, type_ru in (("MOVIE", "ФИЛЬМ"), ("SHOW", "СЕРИАЛ")):
        variables = {
            "country": "RU",
            "language": "ru",
            "first": 20,
            "filter": {
                "objectTypes": [obj_type],
                "releaseYear": {"min": year_now - 1, "max": year_now},
            },
        }
        payload = json.dumps({"query": query, "variables": variables}).encode("utf-8")
        try:
            res = fetch_json(
                "https://apis.justwatch.com/graphql",
                method="POST",
                body=payload,
                headers={"Content-Type": "application/json; charset=utf-8", "Accept": "application/json"},
                timeout=8,
            )
            edges = (
                res.get("data", {})
                .get("popularTitles", {})
                .get("edges", [])
            )
            for edge in edges:
                node = edge.get("node") or {}
                c = node.get("content") or {}
                title = (c.get("title") or "").strip()
                if not title or title in seen_titles:
                    continue
                seen_titles.add(title)
                backdrops = c.get("backdrops") or []
                img = ""
                if backdrops:
                    raw_b = backdrops[0].get("backdropUrl") or ""
                    if raw_b:
                        img = "https://images.justwatch.com" + raw_b.replace("{profile}", "s640").replace("{format}", "jpg")
                score = (c.get("scoring") or {}).get("imdbScore")
                year = c.get("originalReleaseYear") or ""
                desc = (c.get("shortDescription") or "").strip()
                meta_parts = [type_ru]
                if year:
                    meta_parts.append(str(year))
                if score:
                    meta_parts.append(f"★ {score}")
                combined.append(
                    {
                        "title": title,
                        "meta": " • ".join(meta_parts),
                        "description": desc,
                        "image": img,
                    }
                )
        except Exception:
            continue

    if combined:
        cache_set("justwatch_releases", combined)
    return combined


# ---------------------------------------------------------------------------
# Khujand Weather & Hanafi Prayer Times
# ---------------------------------------------------------------------------
_WMO_CODES = {
    0: "Ясно",
    1: "Преимущественно ясно",
    2: "Переменная облачность",
    3: "Пасмурно",
    45: "Туман",
    48: "Изморозь",
    51: "Лёгкая морось",
    61: "Небольшой дождь",
    63: "Дождь",
    65: "Сильный дождь",
    71: "Небольшой снег",
    73: "Снег",
    80: "Ливень",
    95: "Гроза",
}


def get_khujand_weather() -> dict[str, Any]:
    cached = cache_get("khujand_weather", ttl_sec=900)
    if cached:
        return cached
    url = (
        "https://api.open-meteo.com/v1/forecast?"
        "latitude=40.2826&longitude=69.6222"
        "&current=temperature_2m,relative_humidity_2m,wind_speed_10m,weather_code"
        "&daily=sunrise,sunset&timezone=Asia%2FDushanbe&forecast_days=1"
    )
    try:
        data = fetch_json(url, timeout=6)
        cur = data.get("current", {})
        daily = data.get("daily", {})
        sunrise = (daily.get("sunrise") or [""])[0][-5:]
        sunset = (daily.get("sunset") or [""])[0][-5:]
        code = int(cur.get("weather_code", 0))
        out = {
            "temp": round(float(cur.get("temperature_2m", 0))),
            "humidity": cur.get("relative_humidity_2m", "-"),
            "wind": cur.get("wind_speed_10m", "-"),
            "desc": _WMO_CODES.get(code, "Облачно"),
            "sunrise": sunrise,
            "sunset": sunset,
        }
        cache_set("khujand_weather", out)
        return out
    except Exception:
        return {"temp": "—", "humidity": "—", "wind": "—", "desc": "Нет данных", "sunrise": "—", "sunset": "—"}


def get_khujand_prayers() -> dict[str, str]:
    today = dt.date.today().isoformat()
    cached = cache_get(f"khujand_prayers_{today}", ttl_sec=12 * 3600)
    if cached:
        return cached
    url = "https://api.aladhan.com/v1/timingsByCity?city=Khujand&country=Tajikistan&method=1&school=1"
    try:
        data = fetch_json(url, timeout=6)
        t = data.get("data", {}).get("timings", {})
        out = {
            "Фаджр": t.get("Fajr", "—")[:5],
            "Восход": t.get("Sunrise", "—")[:5],
            "Зухр": t.get("Dhuhr", "—")[:5],
            "Аср": t.get("Asr", "—")[:5],
            "Магриб": t.get("Maghrib", "—")[:5],
            "Иша": t.get("Isha", "—")[:5],
        }
        cache_set(f"khujand_prayers_{today}", out)
        return out
    except Exception:
        return {"Фаджр": "—", "Зухр": "—", "Аср": "—", "Магриб": "—", "Иша": "—"}


# ---------------------------------------------------------------------------
# MSX JSON Builders
# ---------------------------------------------------------------------------
def build_start_json() -> dict[str, Any]:
    return {
        "name": "SmartTV-Hub",
        "version": "1.0.0",
        "parameter": f"menu:{BASE_URL}/msx/menu.json",
        "background": f"{BASE_URL}/assets/wallpapers/001.jpg",
        "welcome": "none",
        "dictionary": f"{BASE_URL}/msx/dictionary.json",
    }


def build_dictionary_json() -> dict[str, Any]:
    return {
        "SETTINGS": "Настройки",
        "SEARCH": "Поиск",
        "MENU": "Меню",
        "BACK": "Назад",
    }


def build_menu_json() -> dict[str, Any]:
    menu_items: list[dict[str, Any]] = [
        {
            "icon": "movie",
            "label": "Новинки кино",
            "data": f"{BASE_URL}/msx/releases.json",
        },
        {
            "icon": "search",
            "label": "Поиск каналов",
            "data": f"{BASE_URL}/msx/search_prompt.json",
        },
        {
            "icon": "apps",
            "label": "Сервисы и видео",
            "data": f"{BASE_URL}/msx/apps.json",
        },
        {
            "icon": "wb-sunny",
            "label": "Худжанд · Погода и Намаз",
            "data": f"{BASE_URL}/msx/khujand.json",
        },
        {"type": "separator", "label": "ТВ КАНАЛЫ"},
    ]

    for slug, title, filename, _ in PLAYLIST_CATALOG:
        path = PLAYLISTS_DIR / filename
        count = len(parse_m3u(path))
        icon = "live-tv"
        if slug == "cinema":
            icon = "theaters"
        elif slug == "sport":
            icon = "sports-soccer"
        elif slug == "kids":
            icon = "child-care"
        elif slug == "science":
            icon = "explore"
        elif slug == "master":
            icon = "view-list"

        data_url = (
            f"{BASE_URL}/msx/master_groups.json"
            if slug == "master"
            else f"{BASE_URL}/msx/iptv/{slug}.json"
        )
        menu_items.append(
            {
                "icon": icon,
                "label": f"{title} ({count})",
                "data": data_url,
            }
        )

    return {
        "headline": "SmartTV-Hub",
        "background": f"{BASE_URL}/assets/wallpapers/001.jpg",
        "menu": menu_items,
    }


def build_releases_json() -> dict[str, Any]:
    releases = get_justwatch_releases()
    items: list[dict[str, Any]] = []
    for r in releases:
        q = urllib.parse.quote(r["title"])
        kp_url = f"https://www.kinopoisk.ru/index.php?kp_query={q}"
        yt_url = f"https://www.youtube.com/results?search_query={q}+смотреть+онлайн"
        vk_url = f"https://vkvideo.ru/?q={q}"
        items.append(
            {
                "title": r["title"],
                "titleFooter": r["meta"],
                "image": r["image"],
                "imageFiller": "cover",
                "action": f"panel:{BASE_URL}/msx/release_detail.json?title={q}",
                "properties": {
                    "button:content:label": "Выбрать где смотреть",
                    "button:content:icon": "open-in-new",
                },
                "data": {
                    "kp": kp_url,
                    "yt": yt_url,
                    "vk": vk_url,
                },
            }
        )
    if not items:
        items.append(
            {
                "title": "Нет подключения к JustWatch",
                "titleFooter": "Проверьте интернет-соединение",
                "icon": "error-outline",
            }
        )
    return {
        "type": "pages",
        "headline": "Рекомендации и новинки кино",
        "background": f"{BASE_URL}/assets/wallpapers/002.jpg",
        "template": {
            "type": "separate",
            "layout": "0,0,3,2",
            "imageFiller": "cover",
            "color": "msx-glass",
        },
        "items": items,
    }


def build_release_detail_json(title: str) -> dict[str, Any]:
    releases = get_justwatch_releases()
    match = next((r for r in releases if r["title"] == title), None)
    desc = match["description"] if match and match.get("description") else "Выберите сервис для поиска и просмотра:"
    meta = match["meta"] if match else ""
    q = urllib.parse.quote(title)
    return {
        "type": "list",
        "headline": title,
        "caption": meta,
        "template": {
            "type": "button",
            "layout": "0,0,6,1",
            "color": "msx-glass",
        },
        "items": [
            {
                "icon": "info-outline",
                "title": "Описание",
                "label": desc[:220] + ("..." if len(desc) > 220 else ""),
            },
            {
                "icon": "play-circle-filled",
                "title": "Найти в VK Видео",
                "action": f"link:https://vkvideo.ru/?q={q}",
            },
            {
                "icon": "ondemand-video",
                "title": "Найти в YouTube",
                "action": f"link:https://www.youtube.com/results?search_query={q}",
            },
            {
                "icon": "movie",
                "title": "Открыть на Кинопоиске",
                "action": f"link:https://www.kinopoisk.ru/index.php?kp_query={q}",
            },
            {
                "icon": "search",
                "title": "Найти в Google",
                "action": f"link:https://www.google.com/search?q={q}+смотреть+онлайн",
            },
        ],
    }


def build_apps_json() -> dict[str, Any]:
    services = [
        ("VK Видео", "https://vkvideo.ru", "custom_vk_banner.png", "Видео ВКонтакте", "play-circle-filled"),
        ("YouTube", "https://www.youtube.com", "custom_yt_banner.png", "Видеохостинг", "ondemand-video"),
        ("Иви", "https://www.ivi.ru", "", "Онлайн-кинотеатр", "movie"),
        ("Кинопоиск", "https://hd.kinopoisk.ru", "", "Фильмы и сериалы", "theaters"),
        ("Rutube", "https://rutube.ru", "", "Видеохостинг", "live-tv"),
        ("HDRezka", "https://hdrezka.ag", "custom_hdrezka_banner.png", "Каталог кино", "movie-filter"),
        ("ZONA", "https://w140.zona.plus", "custom_zona_banner.png", "Фильмы и сериалы", "local-movies"),
        ("IPTV на Mac", f"menu:{BASE_URL}/msx/iptv/tv.json", "custom_iptv_banner.png", "Телеканалы", "tv"),
    ]
    items: list[dict[str, Any]] = []
    for name, target, banner_file, desc, fallback_icon in services:
        action = target if target.startswith("menu:") else f"link:{target}"
        it: dict[str, Any] = {
            "title": name,
            "titleFooter": desc,
            "action": action,
        }
        if banner_file and (BANNERS_DIR / banner_file).exists():
            it["image"] = f"{BASE_URL}/assets/banners/{banner_file}"
            it["imageFiller"] = "default"
        else:
            it["icon"] = fallback_icon
        items.append(it)

    return {
        "type": "pages",
        "headline": "Сервисы и видео",
        "background": f"{BASE_URL}/assets/wallpapers/003.jpg",
        "template": {
            "type": "separate",
            "layout": "0,0,3,2",
            "color": "msx-glass",
        },
        "items": items,
    }


def build_khujand_json() -> dict[str, Any]:
    w = get_khujand_weather()
    p = get_khujand_prayers()
    now_str = dt.datetime.now().strftime("%H:%M · %d.%m.%Y")
    items = [
        {
            "icon": "schedule",
            "label": f"Худжанд · {now_str}",
            "stamp": "ТАДЖИКИСТАН",
        },
        {
            "icon": "wb-sunny",
            "label": f"Погода: {w['temp']}°C · {w['desc']} · Ветер {w['wind']} м/с",
            "stamp": f"Влажн. {w['humidity']}%",
        },
        {
            "icon": "brightness-5",
            "label": f"Восход {w['sunrise']} · Закат {w['sunset']}",
            "stamp": "СОЛНЦЕ",
        },
    ]
    for pname, ptime in p.items():
        items.append(
            {
                "icon": "access-time",
                "label": f"Намаз · {pname} (Ханафи)",
                "stamp": ptime,
            }
        )
    return {
        "type": "list",
        "headline": "Худжанд · Погода и Намаз",
        "background": f"{BASE_URL}/assets/wallpapers/001.jpg",
        "template": {
            "type": "button",
            "layout": "0,0,6,1",
            "color": "msx-glass",
        },
        "items": items,
    }


def build_iptv_category_json(slug: str, group_filter: str | None = None) -> dict[str, Any]:
    res = get_playlist_by_slug(slug)
    if not res:
        return {"type": "list", "headline": "Плейлист не найден", "items": []}
    title, channels = res
    if group_filter is not None:
        channels = [c for c in channels if c["group"] == group_filter]
        headline = f"{title} · {group_filter}"
    else:
        headline = title

    items = [make_channel_item(c) for c in channels[:600]]
    return {
        "type": "pages",
        "headline": f"{headline} ({len(channels)})",
        "background": f"{BASE_URL}/assets/wallpapers/002.jpg",
        "template": {
            "type": "separate",
            "layout": "0,0,3,2",
            "imageFiller": "default",
            "color": "msx-glass",
        },
        "items": items,
    }


def build_master_groups_json() -> dict[str, Any]:
    channels = parse_m3u(PLAYLISTS_DIR / "00_Мастер_Плейлист_Все_Рабочие_Каналы.m3u")
    counts: dict[str, int] = {}
    for ch in channels:
        g = ch["group"]
        counts[g] = counts.get(g, 0) + 1
    sorted_groups = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0].lower()))
    items = []
    for g, cnt in sorted_groups:
        qg = urllib.parse.quote(g, safe="")
        items.append(
            {
                "icon": "folder",
                "label": g,
                "stamp": str(cnt),
                "action": f"content:{BASE_URL}/msx/iptv/master.json?group={qg}",
            }
        )
    return {
        "type": "pages",
        "headline": f"Мастер плейлист · Группы ({len(sorted_groups)})",
        "background": f"{BASE_URL}/assets/wallpapers/002.jpg",
        "template": {
            "type": "button",
            "layout": "0,0,4,1",
            "color": "msx-glass",
        },
        "items": items,
    }


def build_search_prompt_json() -> dict[str, Any]:
    return {
        "type": "list",
        "headline": "Поиск каналов",
        "template": {
            "type": "button",
            "layout": "0,0,6,1",
            "color": "msx-glass",
        },
        "items": [
            {
                "icon": "search",
                "title": "Ввести название канала...",
                "action": f"input:search|{BASE_URL}/msx/search.json?q={{INPUT}}",
            },
            {
                "icon": "tv",
                "title": "Быстрый фильтр: Первый / Россия / НТВ / ТНТ / СТС",
                "action": f"content:{BASE_URL}/msx/search.json?q=Россия",
            },
            {
                "icon": "sports-soccer",
                "title": "Быстрый фильтр: Матч / Спорт / UFC",
                "action": f"content:{BASE_URL}/msx/search.json?q=Матч",
            },
            {
                "icon": "movie",
                "title": "Быстрый фильтр: Кино / ТВ1000 / VIP",
                "action": f"content:{BASE_URL}/msx/search.json?q=Кино",
            },
        ],
    }


def build_search_results_json(q: str) -> dict[str, Any]:
    q_low = q.strip().lower()
    channels = parse_m3u(PLAYLISTS_DIR / "00_Мастер_Плейлист_Все_Рабочие_Каналы.m3u")
    matched: list[dict[str, str]] = []
    seen: set[str] = set()
    for ch in channels:
        if q_low in ch["name"].lower() or q_low in ch["group"].lower():
            if ch["url"] not in seen:
                seen.add(ch["url"])
                matched.append(ch)
                if len(matched) >= 200:
                    break
    items = [make_channel_item(c) for c in matched]
    if not items:
        items.append({"icon": "search-off", "title": f"Ничего не найдено по запросу «{q}»"})
    return {
        "type": "pages",
        "headline": f"Поиск: «{q}» ({len(matched)})",
        "background": f"{BASE_URL}/assets/wallpapers/002.jpg",
        "template": {
            "type": "separate",
            "layout": "0,0,3,2",
            "imageFiller": "default",
            "color": "msx-glass",
        },
        "items": items,
    }


# ---------------------------------------------------------------------------
# HTTP Handler with CORS + HLS/Stream Proxy
# ---------------------------------------------------------------------------
class MSXHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        # Keep logs concise
        sys.stderr.write(f"[MSX] {self.address_string()} - {format % args}\n")

    def _send_cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self._send_cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _send_json(self, data: Any, status: int = 200) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._send_cors_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_static(self, file_path: Path) -> None:
        if not file_path.exists() or not file_path.is_file():
            self.send_error(404, "Not Found")
            return
        ext = file_path.suffix.lower()
        ctype = {
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".png": "image/png",
            ".json": "application/json; charset=utf-8",
            ".m3u": "audio/x-mpegurl; charset=utf-8",
            ".m3u8": "application/vnd.apple.mpegurl",
        }.get(ext, "application/octet-stream")
        data = file_path.read_bytes()
        self.send_response(200)
        self._send_cors_headers()
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "public, max-age=3600")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _handle_proxy(self, target_url: str) -> None:
        if not target_url.startswith(("http://", "https://")):
            self.send_error(400, "Invalid target URL")
            return
        req = urllib.request.Request(target_url, method="GET")
        req.add_header("User-Agent", USER_AGENT)
        if "Range" in self.headers:
            req.add_header("Range", self.headers["Range"])
        try:
            with urllib.request.urlopen(req, timeout=12, context=_SSL_CTX) as resp:
                status = resp.status
                ctype = resp.headers.get("Content-Type", "application/octet-stream")
                final_url = resp.geturl()

                is_m3u8 = (
                    "mpegurl" in ctype.lower()
                    or final_url.split("?")[0].lower().endswith(".m3u8")
                    or target_url.split("?")[0].lower().endswith(".m3u8")
                )

                if is_m3u8:
                    raw = resp.read().decode("utf-8", errors="replace")
                    rewritten_lines: list[str] = []
                    for line in raw.splitlines():
                        s = line.strip()
                        if not s:
                            rewritten_lines.append(line)
                        elif s.startswith("#"):
                            if 'URI="' in s:
                                def _repl(m: re.Match[str]) -> str:
                                    abs_u = urllib.parse.urljoin(final_url, m.group(1))
                                    return f'URI="{BASE_URL}/proxy?url={urllib.parse.quote(abs_u, safe="")}"'
                                s = re.sub(r'URI="([^"]+)"', _repl, s)
                            rewritten_lines.append(s)
                        else:
                            abs_u = urllib.parse.urljoin(final_url, s)
                            rewritten_lines.append(
                                f"{BASE_URL}/proxy?url={urllib.parse.quote(abs_u, safe='')}"
                            )
                    out_bytes = ("\n".join(rewritten_lines) + "\n").encode("utf-8")
                    self.send_response(200)
                    self._send_cors_headers()
                    self.send_header("Content-Type", "application/vnd.apple.mpegurl; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Content-Length", str(len(out_bytes)))
                    self.end_headers()
                    self.wfile.write(out_bytes)
                    return

                self.send_response(status)
                self._send_cors_headers()
                self.send_header("Content-Type", ctype)
                clen = resp.headers.get("Content-Length")
                if clen:
                    self.send_header("Content-Length", clen)
                crange = resp.headers.get("Content-Range")
                if crange:
                    self.send_header("Content-Range", crange)
                self.end_headers()

                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except urllib.error.HTTPError as e:
            self.send_error(e.code, str(e.reason))
        except Exception as e:
            self.send_error(502, f"Proxy error: {e}")

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path in ("/", "/start.json", "/msx/start.json"):
            return self._send_json(build_start_json())
        if path == "/msx/dictionary.json":
            return self._send_json(build_dictionary_json())
        if path == "/msx/menu.json":
            return self._send_json(build_menu_json())
        if path == "/msx/releases.json":
            return self._send_json(build_releases_json())
        if path == "/msx/release_detail.json":
            title = (qs.get("title") or [""])[0]
            return self._send_json(build_release_detail_json(title))
        if path == "/msx/apps.json":
            return self._send_json(build_apps_json())
        if path == "/msx/khujand.json":
            return self._send_json(build_khujand_json())
        if path == "/msx/master_groups.json":
            return self._send_json(build_master_groups_json())
        if path == "/msx/search_prompt.json":
            return self._send_json(build_search_prompt_json())
        if path == "/msx/search.json":
            q = (qs.get("q") or [""])[0]
            return self._send_json(build_search_results_json(q))
        if path.startswith("/msx/iptv/") and path.endswith(".json"):
            slug = path[len("/msx/iptv/") : -len(".json")]
            group = (qs.get("group") or [None])[0]
            return self._send_json(build_iptv_category_json(slug, group))
        if path.startswith("/assets/wallpapers/"):
            name = Path(path).name
            return self._serve_static(WALLPAPERS_DIR / name)
        if path.startswith("/assets/banners/"):
            name = Path(path).name
            return self._serve_static(BANNERS_DIR / name)
        if path == "/proxy":
            target = (qs.get("url") or [""])[0]
            return self._handle_proxy(target)
        if path == "/health":
            return self._send_json({"ok": True, "port": PORT})

        self.send_error(404, "Not Found")


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main() -> None:
    srv = ThreadingHTTPServer((HOST, PORT), MSXHandler)
    print(f"SmartTV-Hub MSX server listening on {BASE_URL}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
