#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
EARTH WATCH OBSERVATORY // MODULAR PLANETARY & AIRSPACE TELEMETRY
Version: 0.1.0 (stdlib only)
"""

import csv
import html as html_lib
import json
import math
import os
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional


# ==============================================================================
# LOGGING AND CONFIG
# ==============================================================================
def utc_now():
    return datetime.now(timezone.utc)


def iso_utc(dt):
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def log(level, source, message):
    print(f"[{iso_utc(utc_now())}] [{level}] [{source}] {message}", flush=True)


def env_number(name, default, cast=float, minimum=None):
    """Read a numeric environment variable with fallback on invalid values."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = cast(raw)
    except ValueError:
        log("WARN", "CONFIG", f"{name}={raw!r} is not a valid number, using {default}")
        return default
    if minimum is not None and value < minimum:
        log("WARN", "CONFIG", f"{name}={raw!r} is below {minimum}, using {minimum}")
        return minimum
    return value


VERSION = "0.1.0"
SCHEMA_VERSION = 1
BASE_URL = os.environ.get("EWO_BASE_URL", "https://earth-watch.example.workers.dev").rstrip("/")
REPO_URL = os.environ.get("EWO_REPO_URL", "https://github.com/your-org/earth-watch-observatory")
OMW_URL = os.environ.get("EWO_OMW_URL", "https://omw.hartmut-nese.workers.dev")
CONTACT = os.environ.get("EWO_CONTACT", "admin@example.org")
ALERTS_TOKEN = os.environ.get("EWO_ALERTS_TOKEN", "").strip()
VALID_FOR_HOURS = env_number("EWO_VALID_FOR_HOURS", 1.5, float, 0.1)
MAX_JSON_BYTES = 10_000_000

# Browser-like User-Agent prevents overly aggressive WAF blocks on community ADS-B APIs
DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "application/json",
}
COMPLIANT_HEADERS = {
    "User-Agent": f"EarthWatchObservatory/{VERSION} ({CONTACT})",
    "Accept": "application/json",
}

HISTORY_FILE = "history.csv"
HISTORY_HEADER = [
    "timestamp", "composite", "airspace_load", "isr_count", "tanker_count",
    "logistics_count", "gnss_pct", "quake_count_m45", "quake_max_mag",
    "kp_index", "ua_oblasts_active",
]

# Dynamic weights: enabled sectors are normalized by their sum so optional feeds scale cleanly
BASE_WEIGHTS = {
    "airspace_east": 0.35,
    "ew_gnss": 0.25,
    "seismic": 0.20,
    "space_weather": 0.20,
    "ua_alerts": 0.20,
}

QUALITY_PENALTIES = {
    "adsb_mil": 30,
    "adsb_gnss": 25,
    "usgs_seismic": 20,
    "noaa_swpc": 15,
    "alerts_ua": 15,
}

# Non-overlapping bounding boxes checked in order: (key, label, lat_min, lat_max, lon_min, lon_max)
EAST_ZONES = [
    ("black_sea", "Black Sea", 40.8, 46.6, 27.5, 41.5),
    ("romania_flank", "Romania / Danube", 43.6, 48.5, 21.5, 29.8),
    ("poland_flank", "Poland / East", 49.0, 54.0, 17.5, 24.5),
    ("baltic_corridor", "Baltic / Kaliningrad", 54.0, 60.0, 15.0, 28.5),
]

# GNSS monitoring circles (max 250 nm radius for public ADS-B endpoints)
GNSS_ZONES = [
    ("black_sea_west", "Black Sea Coast", 43.8, 28.8, 250),
    ("baltic_suwalki", "Baltic / Suwalki", 54.6, 21.0, 250),
]
MIN_GNSS_SAMPLES = 8
GNSS_DEGRADED_NACP = 8

# Aircraft classification heuristics for military-flagged ADS-B targets
ISR_TYPES = {
    "RQ4", "Q4", "RC35", "R135", "E3CF", "E3TF", "E3", "P8", "E8",
    "U2", "CL60", "GLEX", "GLF5", "B350", "MQ9", "S100", "G550", "E737", "E7WW",
}
ISR_CALLSIGN_PREFIXES = ("FORTE", "HOMER", "JAKE", "REDEYE", "BRIO", "SENTRY", "OLIVE", "DUKE")
TANKER_TYPES = {"K35R", "K35E", "KC35", "KC46", "KC10", "A332", "A333", "KC30", "MRTT", "A310"}
TANKER_CALLSIGN_PREFIXES = ("LAGR", "HOBO", "NCHO", "QID", "PACK", "GOLD", "TEAL")
LOGISTICS_TYPES = {"C17", "C5M", "C130", "C30J", "A400", "A124", "IL76", "C295", "CN35"}


# ==============================================================================
# HELPERS
# ==============================================================================
def clamp(value, lo=0, hi=100):
    return max(lo, min(hi, value))


def to_float(x):
    if x is None or isinstance(x, bool):
        return None
    try:
        val = float(str(x).replace(",", "").strip())
        return val if math.isfinite(val) else None
    except (ValueError, TypeError):
        return None


def dig(obj, *path, default=None):
    for key in path:
        try:
            obj = obj[key]
        except (KeyError, IndexError, TypeError):
            return default
    return obj


def parse_ts(value):
    if not value or not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d %H:%M UTC").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


@dataclass
class FetchResult:
    data: object = None
    ok: bool = False
    status_code: Optional[int] = None
    error_type: Optional[str] = None
    error_message: Optional[str] = None


def fetch_json(url, source, timeout=12, headers=None, retries=1):
    req_headers = headers or DEFAULT_HEADERS
    last = FetchResult(error_type="UNKNOWN")
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, headers=req_headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                status = getattr(response, "status", 200)
                raw = response.read(MAX_JSON_BYTES + 1)
                if len(raw) > MAX_JSON_BYTES:
                    last = FetchResult(status_code=status, error_type="RESPONSE_TOO_LARGE",
                                       error_message="JSON response exceeds limit")
                else:
                    try:
                        return FetchResult(data=json.loads(raw.decode("utf-8")), ok=True, status_code=status)
                    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                        last = FetchResult(status_code=status, error_type="INVALID_JSON", error_message=str(exc))
        except urllib.error.HTTPError as exc:
            err = "HTTP_429" if exc.code == 429 else ("HTTP_5XX" if exc.code >= 500 else f"HTTP_{exc.code}")
            last = FetchResult(status_code=exc.code, error_type=err, error_message=str(exc))
            if exc.code < 500 and exc.code != 429:
                break
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", exc)
            err = "TIMEOUT" if "timed out" in str(reason).lower() else "NETWORK_ERROR"
            last = FetchResult(error_type=err, error_message=str(reason))
        except TimeoutError as exc:
            last = FetchResult(error_type="TIMEOUT", error_message=str(exc))
        except Exception as exc:
            last = FetchResult(error_type="NETWORK_ERROR", error_message=str(exc))
        if attempt < retries:
            time.sleep(1.5 * (2 ** attempt))
    log("WARN", source, f"{last.error_type}: {last.error_message or 'request failed'}")
    return last


def health(status="OK", error_type=None, detail=None):
    item = {"status": status}
    if error_type:
        item["error_type"] = error_type
    if detail:
        item["detail"] = detail
    return item


def fetch_adsb(lol_url, fi_url, source):
    """Query adsb.lol first and fall back to adsb.fi using the compatible readsb v2/v3 schema."""
    for provider, url in (("adsb.lol", lol_url), ("adsb.fi", fi_url)):
        res = fetch_json(url, f"{source}:{provider}", timeout=12)
        if res.ok and isinstance(res.data, dict):
            ac = res.data.get("ac")
            if ac is None:
                ac = res.data.get("aircraft")
            if isinstance(ac, list):
                return ac, provider, None
        time.sleep(1.1)
    return None, None, "UPSTREAM_UNAVAILABLE"


def load_recent_history(days=7):
    """Load numeric columns from the last N days of history.csv for baseline comparisons."""
    cols = {"airspace_load": [], "gnss_pct": []}
    if not os.path.exists(HISTORY_FILE):
        return cols
    cutoff = utc_now() - timedelta(days=days)
    try:
        with open(HISTORY_FILE, "r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                ts = parse_ts(row.get("timestamp"))
                if ts is None or ts < cutoff:
                    continue
                for col in cols:
                    val = to_float(row.get(col))
                    if val is not None:
                        cols[col].append(val)
    except OSError as exc:
        log("WARN", "HISTORY", f"could not read {HISTORY_FILE}: {exc}")
    return cols


def baseline_stats(current, series):
    if len(series) < 12:
        return None, None
    avg = sum(series) / len(series)
    ratio = round(current / avg, 2) if avg > 0 else None
    return round(avg, 2), ratio


# ==============================================================================
# SECTOR 1: EASTERN FLANK & BLACK SEA AIRSPACE (ADS-B MILITARY / ISR)
# ==============================================================================
def assign_east_zone(lat, lon):
    for key, _, lat_min, lat_max, lon_min, lon_max in EAST_ZONES:
        if lat_min <= lat <= lat_max and lon_min <= lon <= lon_max:
            return key
    return None


def classify_mil_aircraft(ac):
    ac_type = str(ac.get("t") or "").strip().upper()
    callsign = str(ac.get("flight") or "").strip().upper()
    if ac_type in ISR_TYPES or callsign.startswith(ISR_CALLSIGN_PREFIXES):
        return "isr"
    if ac_type in TANKER_TYPES or callsign.startswith(TANKER_CALLSIGN_PREFIXES):
        return "tanker"
    if ac_type in LOGISTICS_TYPES:
        return "logistics"
    return "other"


def get_airspace_east(feed_health, history):
    ac_list, provider, err = fetch_adsb(
        "https://api.adsb.lol/v2/mil",
        "https://opendata.adsb.fi/api/v2/mil",
        "ADSB_MIL",
    )
    if ac_list is None:
        feed_health["adsb_mil"] = health("FALLBACK", err)
        return {
            "score": 20,
            "provider": "fallback",
            "total_airborne": 0,
            "load": 0.0,
            "baseline_7d": None,
            "ratio_vs_7d": None,
            "roles": {"isr": 0, "tanker": 0, "logistics": 0, "other": 0},
            "zones": {k: {"label": lbl, "count": 0, "isr": 0} for k, lbl, *_ in EAST_ZONES},
            "notable": [],
            "fallback": True,
        }

    roles = {"isr": 0, "tanker": 0, "logistics": 0, "other": 0}
    zones = {k: {"label": lbl, "count": 0, "isr": 0} for k, lbl, *_ in EAST_ZONES}
    notable = []
    seen_hex = set()

    for ac in ac_list:
        if not isinstance(ac, dict):
            continue
        hex_id = str(ac.get("hex") or "").strip().lower()
        if not hex_id or hex_id in seen_hex:
            continue
        if ac.get("alt_baro") == "ground":
            continue
        seen_pos = to_float(ac.get("seen_pos"))
        if seen_pos is not None and seen_pos > 180:
            continue
        lat, lon = to_float(ac.get("lat")), to_float(ac.get("lon"))
        if lat is None or lon is None:
            continue
        zone_key = assign_east_zone(lat, lon)
        if zone_key is None:
            continue

        seen_hex.add(hex_id)
        role = classify_mil_aircraft(ac)
        roles[role] += 1
        zones[zone_key]["count"] += 1
        if role == "isr":
            zones[zone_key]["isr"] += 1
        if role in ("isr", "tanker") and len(notable) < 8:
            callsign = str(ac.get("flight") or "").strip() or hex_id.upper()
            ac_type = str(ac.get("t") or "").strip() or "MIL"
            notable.append(f"{callsign} ({ac_type})")

    load = round(roles["isr"] * 3.0 + roles["tanker"] * 2.0 + roles["logistics"] * 1.0 + roles["other"] * 0.5, 1)
    score = clamp(int(load * 5))
    avg_7d, ratio_7d = baseline_stats(load, history.get("airspace_load", []))
    detail = f"source: {provider}"
    if provider != "adsb.lol":
        detail += " (failover)"
    feed_health["adsb_mil"] = health("OK", None, detail)

    return {
        "score": score,
        "provider": provider,
        "total_airborne": len(seen_hex),
        "load": load,
        "baseline_7d": avg_7d,
        "ratio_vs_7d": ratio_7d,
        "roles": roles,
        "zones": zones,
        "notable": notable,
        "fallback": False,
    }


# ==============================================================================
# SECTOR 2: GNSS / ELECTRONIC WARFARE INTERFERENCE PROXY
# ==============================================================================
def get_ew_gnss(feed_health, history):
    zone_results = {}
    valid_pcts = []
    providers = set()
    any_fail = False

    for key, label, lat, lon, dist in GNSS_ZONES:
        # Respect public ADS-B rate limits (~1 req/sec) between regional lookups
        time.sleep(1.1)
        ac_list, provider, err = fetch_adsb(
            f"https://api.adsb.lol/v2/point/{lat}/{lon}/{dist}",
            f"https://opendata.adsb.fi/api/v3/lat/{lat}/lon/{lon}/dist/{dist}",
            f"ADSB_GNSS_{key.upper()}",
        )
        if ac_list is None:
            any_fail = True
            zone_results[key] = {"label": label, "samples": 0, "degraded": 0, "pct": None, "status": "FALLBACK"}
            continue

        providers.add(provider)
        samples = 0
        degraded = 0
        for ac in ac_list:
            if not isinstance(ac, dict):
                continue
            # Restrict to civilian ADS-B targets to avoid false positives from mil/MLAT transponders
            if ac.get("type") != "adsb_icao":
                continue
            db_flags = ac.get("dbFlags") or 0
            if isinstance(db_flags, int) and (db_flags & 1) != 0:
                continue
            if ac.get("alt_baro") == "ground":
                continue
            seen_pos = to_float(ac.get("seen_pos"))
            if seen_pos is not None and seen_pos > 120:
                continue
            nac_p = ac.get("nac_p")
            if isinstance(nac_p, bool) or not isinstance(nac_p, (int, float)):
                continue
            samples += 1
            if nac_p < GNSS_DEGRADED_NACP:
                degraded += 1

        if samples >= MIN_GNSS_SAMPLES:
            pct = round((degraded / samples) * 100.0, 1)
            valid_pcts.append(pct)
            status = "OBSERVED"
        else:
            pct = None
            status = "LOW_TRAFFIC"
        zone_results[key] = {"label": label, "samples": samples, "degraded": degraded, "pct": pct, "status": status}

    all_failed = any_fail and not providers
    if all_failed:
        feed_health["adsb_gnss"] = health("FALLBACK", "UPSTREAM_UNAVAILABLE")
        return {
            "score": 15,
            "max_degraded_pct": None,
            "baseline_7d": None,
            "zones": zone_results,
            "fallback": True,
        }

    max_pct = max(valid_pcts) if valid_pcts else None
    score = clamp(int(max_pct * 1.8)) if max_pct is not None else 0
    avg_7d, _ = baseline_stats(max_pct, history.get("gnss_pct", [])) if max_pct is not None else (None, None)

    if any_fail:
        feed_health["adsb_gnss"] = health("FALLBACK", "PARTIAL_OUTAGE", "one GNSS zone unavailable")
    elif max_pct is None:
        feed_health["adsb_gnss"] = health("OK", None, f"fewer than {MIN_GNSS_SAMPLES} civilian targets/zone")
    else:
        feed_health["adsb_gnss"] = health("OK", None, f"source: {', '.join(sorted(providers))}")

    return {
        "score": score,
        "max_degraded_pct": max_pct,
        "baseline_7d": avg_7d,
        "zones": zone_results,
        "fallback": any_fail,
    }


# ==============================================================================
# SECTOR 3: GLOBAL SEISMIC ACTIVITY (USGS M4.5+ 24H)
# ==============================================================================
def get_seismic(feed_health):
    url = "https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/4.5_day.geojson"
    res = fetch_json(url, "USGS_SEISMIC", timeout=10)
    features = dig(res.data, "features") if res.ok else None
    if not isinstance(features, list):
        feed_health["usgs_seismic"] = health("FALLBACK", res.error_type or "INVALID_RESPONSE")
        return {
            "score": 15,
            "count_m45": 12,
            "count_m60": 0,
            "tsunami_flags": 0,
            "max_mag": 5.0,
            "top_event": "Fallback baseline",
            "fallback": True,
        }

    count_m45 = len(features)
    count_m60 = 0
    tsunami_flags = 0
    max_mag = 0.0
    top_event = "None"

    for feat in features:
        props = feat.get("properties") if isinstance(feat, dict) else None
        if not isinstance(props, dict):
            continue
        mag = to_float(props.get("mag"))
        if mag is None:
            continue
        if mag >= 6.0:
            count_m60 += 1
        if props.get("tsunami") == 1:
            tsunami_flags += 1
        if mag > max_mag:
            max_mag = mag
            top_event = str(props.get("place") or "Unknown location")

    # Scale combines peak magnitude, major quakes, tsunami flags, and 24h event count
    mag_term = max(0.0, max_mag - 4.5) * 20.0
    score = clamp(int(mag_term + count_m60 * 15 + tsunami_flags * 25 + min(count_m45, 30) * 0.8))
    feed_health["usgs_seismic"] = health("OK")
    return {
        "score": score,
        "count_m45": count_m45,
        "count_m60": count_m60,
        "tsunami_flags": tsunami_flags,
        "max_mag": round(max_mag, 1),
        "top_event": top_event,
        "fallback": False,
    }


# ==============================================================================
# SECTOR 4: SPACE WEATHER (NOAA SWPC KP & R/S/G SCALES)
# ==============================================================================
def get_space_weather(feed_health):
    kp_res = fetch_json("https://services.swpc.noaa.gov/products/noaa-planetary-k-index.json", "NOAA_KP", timeout=10)
    sc_res = fetch_json("https://services.swpc.noaa.gov/products/noaa-scales.json", "NOAA_SCALES", timeout=10)

    kp = None
    if kp_res.ok and isinstance(kp_res.data, list) and kp_res.data:
        last = kp_res.data[-1]
        # Support both the newer array-of-dicts format and legacy array-of-lists format
        if isinstance(last, dict):
            kp = to_float(last.get("Kp"))
        elif isinstance(last, list) and len(last) >= 2:
            kp = to_float(last[1])

    r_scale = s_scale = g_scale = None
    if sc_res.ok and isinstance(sc_res.data, dict):
        cur = sc_res.data.get("0")
        if isinstance(cur, dict):
            r_scale = int(to_float(dig(cur, "R", "Scale")) or 0)
            s_scale = int(to_float(dig(cur, "S", "Scale")) or 0)
            g_scale = int(to_float(dig(cur, "G", "Scale")) or 0)

    fallback = kp is None or r_scale is None
    if fallback:
        feed_health["noaa_swpc"] = health("FALLBACK", kp_res.error_type or sc_res.error_type or "INVALID_RESPONSE")
        kp = kp if kp is not None else 2.0
        r_scale = r_scale if r_scale is not None else 0
        s_scale = s_scale if s_scale is not None else 0
        g_scale = g_scale if g_scale is not None else 0
    else:
        feed_health["noaa_swpc"] = health("OK")

    score = clamp(int(max(0.0, kp - 1.5) * 12 + max(r_scale, s_scale, g_scale) * 15))
    return {
        "score": score,
        "kp_index": round(kp, 2),
        "r_scale": r_scale,
        "s_scale": s_scale,
        "g_scale": g_scale,
        "fallback": fallback,
    }


# ==============================================================================
# SECTOR 5 (OPTIONAL): UKRAINE AIR RAID ALERTS (ALERTS.IN.UA)
# ==============================================================================
def get_ua_alerts(feed_health):
    if not ALERTS_TOKEN:
        feed_health["alerts_ua"] = health("DISABLED", None, "EWO_ALERTS_TOKEN not set")
        return None

    headers = {**COMPLIANT_HEADERS, "Authorization": f"Bearer {ALERTS_TOKEN}"}
    res = fetch_json("https://api.alerts.in.ua/v1/alerts/active.json", "ALERTS_UA", timeout=10, headers=headers)
    if not res.ok:
        feed_health["alerts_ua"] = health("FALLBACK", res.error_type)
        return {
            "score": 25,
            "active_oblasts": None,
            "air_raids": None,
            "fallback": True,
        }

    alerts = res.data if isinstance(res.data, list) else dig(res.data, "alerts")
    if not isinstance(alerts, list):
        feed_health["alerts_ua"] = health("FALLBACK", "INVALID_RESPONSE")
        return {
            "score": 25,
            "active_oblasts": None,
            "air_raids": None,
            "fallback": True,
        }

    oblasts = set()
    air_raids = 0
    for item in alerts:
        if not isinstance(item, dict):
            continue
        oblast_id = item.get("location_oblast_uid") or item.get("location_oblast")
        if oblast_id:
            oblasts.add(str(oblast_id))
        if item.get("alert_type") == "air_raid":
            air_raids += 1

    active_oblasts = len(oblasts)
    score = clamp(int(active_oblasts * 4.5))
    feed_health["alerts_ua"] = health("OK")
    return {
        "score": score,
        "active_oblasts": active_oblasts,
        "air_raids": air_raids,
        "fallback": False,
    }


# ==============================================================================
# DATA QUALITY & MAIN ENGINE
# ==============================================================================
def data_quality(feed_health):
    score = 100
    fallback = []
    for name, item in feed_health.items():
        if item["status"] == "FALLBACK":
            score -= QUALITY_PENALTIES.get(name, 10)
            fallback.append(name)
    score = clamp(score)
    status = "HIGH" if score >= 90 else ("MEDIUM" if score >= 70 else "LOW")
    return {
        "status": status,
        "score": score,
        "fallback_count": len(fallback),
        "degraded_feeds": fallback,
    }


def calculate_earth_watch():
    started = utc_now()
    history = load_recent_history(days=7)
    feed_health = {}

    sectors = {
        "airspace_east": get_airspace_east(feed_health, history),
        "ew_gnss": get_ew_gnss(feed_health, history),
        "seismic": get_seismic(feed_health),
        "space_weather": get_space_weather(feed_health),
    }
    ua_data = get_ua_alerts(feed_health)
    if ua_data is not None:
        sectors["ua_alerts"] = ua_data

    # Normalize weights across currently enabled sectors
    weight_sum = sum(BASE_WEIGHTS[k] for k in sectors)
    composite = round(sum(sectors[k]["score"] * BASE_WEIGHTS[k] for k in sectors) / weight_sum, 2)
    composite_score = int(math.floor(composite + 1e-9))
    quality = data_quality(feed_health)

    if composite < 25:
        status, color = "BASELINE", "#00ff66"
        desc = "Monitored global and Eastern Flank telemetry within routine baseline bounds."
    elif composite < 50:
        status, color = "ELEVATED", "#ffcc00"
        desc = "Moderate activity spike in one or more airspace, EW, tectonic or solar sectors."
    elif composite < 75:
        status, color = "HIGH ACTIVITY", "#ff6600"
        desc = "Sustained multi-sector elevation across monitored public telemetry feeds."
    else:
        status, color = "CRITICAL", "#ff0033"
        desc = "Extreme simultaneous activity across multiple planetary and regional sensors."

    generated = utc_now()
    result = {
        "schema_version": SCHEMA_VERSION,
        "version": VERSION,
        "timestamp": generated.strftime("%Y-%m-%d %H:%M UTC"),
        "generated_at": iso_utc(generated),
        "valid_until": iso_utc(generated + timedelta(hours=VALID_FOR_HOURS)),
        "run_status": "COMPLETE" if not quality["degraded_feeds"] else "DEGRADED",
        "run_duration_seconds": round((generated - started).total_seconds(), 2),
        "composite_score": composite_score,
        "composite_raw": composite,
        "status": status,
        "desc": desc,
        "color": color,
        "data_quality": quality,
        "feed_health": feed_health,
        "active_weights": {k: round(BASE_WEIGHTS[k] / weight_sum, 3) for k in sectors},
        "sectors": sectors,
    }
    log("INFO", "ENGINE",
        f"Composite={composite:.2f} Status={status} Quality={quality['score']} "
        f"Airspace={sectors['airspace_east']['total_airborne']} GNSS={sectors['ew_gnss']['max_degraded_pct']}")
    return result


# ==============================================================================
# EXPORT & RENDERING
# ==============================================================================
def zone_color(score):
    if score < 25:
        return "#1f6f43"
    if score < 50:
        return "#9c7a16"
    if score < 75:
        return "#b84b14"
    return "#9e1c2c"


def render_sector_svg(sectors):
    """Render a schematic inline SVG of the Eastern Flank sectors plus the unmonitored zone."""
    air = sectors["airspace_east"]
    ew = sectors["ew_gnss"]
    zones = air["zones"]
    ew_zones = ew["zones"]

    def box_style(air_key, gnss_key=None):
        z = zones[air_key]
        local_score = clamp(int((z["isr"] * 3.0 + z["count"] * 0.8) * 6))
        if gnss_key and ew_zones[gnss_key]["pct"] is not None:
            local_score = max(local_score, clamp(int(ew_zones[gnss_key]["pct"] * 1.8)))
        return zone_color(local_score), z["count"], z["isr"]

    bs_col, bs_cnt, bs_isr = box_style("black_sea", "black_sea_west")
    ro_col, ro_cnt, ro_isr = box_style("romania_flank")
    pl_col, pl_cnt, pl_isr = box_style("poland_flank")
    ba_col, ba_cnt, ba_isr = box_style("baltic_corridor", "baltic_suwalki")

    gnss_bs = ew_zones["black_sea_west"]["pct"]
    gnss_ba = ew_zones["baltic_suwalki"]["pct"]
    gnss_bs_txt = f"{gnss_bs}% GNSS" if gnss_bs is not None else "GNSS low sample"
    gnss_ba_txt = f"{gnss_ba}% GNSS" if gnss_ba is not None else "GNSS low sample"

    ua = sectors.get("ua_alerts")
    ua_txt = "UNMONITORED (NO CIVIL ADS-B)"
    ua_col = "#161b22"
    if ua and not ua.get("fallback") and ua.get("active_oblasts") is not None:
        ua_txt = f"NO ADS-B // ALERTS: {ua['active_oblasts']} OBLASTS"
        ua_col = "#3b171c" if ua["active_oblasts"] > 0 else "#161b22"

    return f"""
    <div class="posture-card">
        <div class="posture-title">Eastern Flank Schematic // Public ADS-B Perimeter &amp; Blind Spot</div>
        <svg viewBox="0 0 720 260" width="100%" style="display:block;max-width:720px;margin:auto;font-family:monospace;">
            <rect x="0" y="0" width="720" height="260" rx="6" fill="#090b0e"/>
            <!-- Baltic / Kaliningrad -->
            <rect x="40" y="20" width="210" height="80" rx="4" fill="{ba_col}" fill-opacity="0.35" stroke="{ba_col}" stroke-width="1.5"/>
            <text x="52" y="42" fill="#e2e8f0" font-size="12" font-weight="bold">BALTIC / KALININGRAD</text>
            <text x="52" y="62" fill="#cbd5e0" font-size="11">Mil: {ba_cnt} (ISR: {ba_isr})</text>
            <text x="52" y="80" fill="#a0aec0" font-size="11">{html_lib.escape(gnss_ba_txt)}</text>

            <!-- Poland East -->
            <rect x="40" y="112" width="170" height="120" rx="4" fill="{pl_col}" fill-opacity="0.35" stroke="{pl_col}" stroke-width="1.5"/>
            <text x="52" y="136" fill="#e2e8f0" font-size="12" font-weight="bold">POLAND / EAST</text>
            <text x="52" y="158" fill="#cbd5e0" font-size="11">Mil: {pl_cnt} (ISR: {pl_isr})</text>
            <text x="52" y="178" fill="#718096" font-size="10">Rzeszow corridor</text>

            <!-- Ukraine (unmonitored ADS-B blind spot) -->
            <rect x="225" y="65" width="250" height="105" rx="4" fill="{ua_col}" stroke="#4a5568" stroke-dasharray="5,4" stroke-width="1.5"/>
            <text x="350" y="112" text-anchor="middle" fill="#a0aec0" font-size="12" font-weight="bold">UKRAINE AIRSPACE</text>
            <text x="350" y="132" text-anchor="middle" fill="#718096" font-size="10">{html_lib.escape(ua_txt)}</text>

            <!-- Romania / Danube -->
            <rect x="225" y="182" width="180" height="60" rx="4" fill="{ro_col}" fill-opacity="0.35" stroke="{ro_col}" stroke-width="1.5"/>
            <text x="237" y="204" fill="#e2e8f0" font-size="12" font-weight="bold">ROMANIA / DANUBE</text>
            <text x="237" y="224" fill="#cbd5e0" font-size="11">Mil: {ro_cnt} (ISR: {ro_isr})</text>

            <!-- Black Sea -->
            <rect x="420" y="182" width="260" height="60" rx="4" fill="{bs_col}" fill-opacity="0.35" stroke="{bs_col}" stroke-width="1.5"/>
            <text x="432" y="204" fill="#e2e8f0" font-size="12" font-weight="bold">BLACK SEA PERIMETER</text>
            <text x="432" y="224" fill="#cbd5e0" font-size="11">Mil: {bs_cnt} (ISR: {bs_isr}) · {html_lib.escape(gnss_bs_txt)}</text>
        </svg>
    </div>"""


def sector_rows(s):
    air = s["airspace_east"]
    ew = s["ew_gnss"]
    eq = s["seismic"]
    sw = s["space_weather"]

    ratio_str = f" | {air['ratio_vs_7d']}x 7d avg" if air["ratio_vs_7d"] is not None else ""
    air_val = (
        f"Airborne: {air['total_airborne']} (ISR: {air['roles']['isr']}, "
        f"Tankers: {air['roles']['tanker']}, Log: {air['roles']['logistics']}){ratio_str}"
    )
    gnss_val = (
        f"Max degraded: {ew['max_degraded_pct']}% civilian ADS-B"
        if ew["max_degraded_pct"] is not None
        else "Insufficient civilian sample size"
    )
    eq_val = f"M4.5+ (24h): {eq['count_m45']} | Max: M{eq['max_mag']} ({eq['top_event']})"
    sw_val = f"Kp: {sw['kp_index']} | NOAA R{sw['r_scale']} S{sw['s_scale']} G{sw['g_scale']}"

    rows = [
        ("airspace_east", "Eastern Flank Airspace", f"Public mil ADS-B ({air['provider']})", air_val, air["score"], air["fallback"]),
        ("ew_gnss", "GNSS / EW Interference", "Civilian ADS-B NACp < 8 (Black Sea & Baltic)", gnss_val, ew["score"], ew["fallback"]),
        ("seismic", "Global Tectonic Activity", "USGS M4.5+ 24h GeoJSON", eq_val, eq["score"], eq["fallback"]),
        ("space_weather", "Space Weather", "NOAA SWPC Kp & R/S/G scales", sw_val, sw["score"], sw["fallback"]),
    ]
    if "ua_alerts" in s:
        ua = s["ua_alerts"]
        ua_val = (
            f"Active oblasts: {ua['active_oblasts']} (air raids: {ua['air_raids']})"
            if not ua["fallback"] else "Fallback baseline"
        )
        rows.append(("ua_alerts", "Ukraine Air Alerts", "alerts.in.ua active feed", ua_val, ua["score"], ua["fallback"]))
    return rows


def append_history(data):
    s = data["sectors"]
    air = s["airspace_east"]
    ew = s["ew_gnss"]
    eq = s["seismic"]
    sw = s["space_weather"]
    ua = s.get("ua_alerts")

    row = [
        data["timestamp"],
        data["composite_raw"],
        "" if air["fallback"] else air["load"],
        "" if air["fallback"] else air["roles"]["isr"],
        "" if air["fallback"] else air["roles"]["tanker"],
        "" if air["fallback"] else air["roles"]["logistics"],
        "" if ew["fallback"] or ew["max_degraded_pct"] is None else ew["max_degraded_pct"],
        "" if eq["fallback"] else eq["count_m45"],
        "" if eq["fallback"] else eq["max_mag"],
        "" if sw["fallback"] else sw["kp_index"],
        "" if (ua is None or ua["fallback"] or ua["active_oblasts"] is None) else ua["active_oblasts"],
    ]

    exists = os.path.exists(HISTORY_FILE) and os.path.getsize(HISTORY_FILE) > 0
    with open(HISTORY_FILE, "a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if not exists:
            writer.writerow(HISTORY_HEADER)
        writer.writerow(row)
        f.flush()
        os.fsync(f.fileno())


def render_text(data, rows):
    q = data["data_quality"]
    lines = [
        "",
        "=" * 72,
        f" EARTH WATCH OBSERVATORY // PLANETARY & AIRSPACE TELEMETRY // v{data['version']}",
        f" {data['timestamp']} // {data['run_status']} // VALID UNTIL {data['valid_until']}",
        "=" * 72,
        "",
        " SCOPE  : Experimental OSINT & planetary telemetry observer.",
        " NOTICE : Measures public transponder, seismic, solar & optional alert feeds.",
        "          Covert/transponder-off operations are invisible by design.",
        "",
        f" OVERALL STATUS : {data['status']} [Score: {data['composite_score']}/100]",
        f" DATA QUALITY   : {q['status']} [{q['score']}/100]",
        f" SUMMARY        : {data['desc']}",
        "",
        " --- SECTORS ---",
    ]
    for i, (key, title, feed, val, score, fb) in enumerate(rows, 1):
        tag = " [fallback]" if fb else ""
        lines.append(f" [{i}] {title:<24}: {score:>3}/100 | {val}{tag}")
    notable = data["sectors"]["airspace_east"]["notable"]
    if notable:
        lines += ["", f" NOTABLE ISR/TANKER TRACKS: {', '.join(notable)}"]
    lines += [
        "",
        " ATTRIBUTION: ADS-B data via adsb.lol / adsb.fi (ODbL 1.0); USGS; NOAA SWPC.",
        f" API  : curl -sL {BASE_URL}/earth.json",
        f" REPO : {REPO_URL}",
        "=" * 72,
        "",
    ]
    return "\n".join(lines)


def render_badge(data):
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="160" height="20">
    <mask id="a"><rect width="160" height="20" rx="3" fill="#fff"/></mask>
    <g mask="url(#a)">
        <path fill="#222" d="M0 0h95v20H0z"/>
        <path fill="{data['color']}" d="M95 0h65v20H95z"/>
    </g>
    <g fill="#fff" text-anchor="middle" font-family="monospace" font-size="11">
        <text x="47" y="14">EarthWatch</text>
        <text x="127" y="14" fill="#000" font-weight="bold">{data['composite_score']}/100</text>
    </g>
</svg>"""


HTML_CSS = """
        * { box-sizing: border-box; }
        body {
            background: #090b0e; color: #d1d5db;
            font-family: 'SF Mono', Consolas, 'Liberation Mono', Menlo, monospace;
            padding: 1.5rem 1rem; max-width: 920px; margin: auto; line-height: 1.5;
        }
        .header { border-bottom: 1px dashed #2d3748; padding-bottom: 1rem; margin-bottom: 1.5rem; }
        .header-links { margin-top: 0.8rem; font-size: 0.9rem; word-break: break-all; }
        .badge-sub { color: #718096; font-size: 0.8rem; }
        .scope-notice { color: #a0aec0; font-size: 0.8rem; margin-top: 0.3rem; }
        .status-box { border: 2px solid __COLOR__; background: #111419; padding: 1.4rem 1rem; margin-bottom: 1.5rem; text-align: center; border-radius: 4px; }
        .status-title { font-size: 1.5rem; color: __COLOR__; margin: 0 0 0.4rem 0; font-weight: bold; }
        .status-desc { color: #9ca3af; font-size: 0.95rem; max-width: 680px; margin: auto; }
        .quality { margin-top: 0.8rem; font-size: 0.85rem; font-weight: bold; }
        .q-high { color: #00ff66; } .q-medium { color: #ffcc00; } .q-low { color: #ff6600; }
        .posture-card { border: 1px solid #2d3748; background: #0d1117; padding: 1.25rem; margin-bottom: 1.5rem; border-radius: 4px; }
        .posture-title { font-size: 0.9rem; font-weight: bold; color: #e2e8f0; text-transform: uppercase; letter-spacing: 1px; border-bottom: 1px dashed #2d3748; padding-bottom: 0.5rem; margin-bottom: 0.9rem; }
        .table-container { width: 100%; overflow-x: auto; border: 1px solid #1a202c; border-radius: 4px; }
        .table { width: 100%; border-collapse: collapse; min-width: 640px; }
        .table td, .table th { padding: 0.75rem 0.6rem; text-align: left; border-bottom: 1px solid #1a202c; }
        .table th { color: #718096; font-size: 0.8rem; text-transform: uppercase; background: #0d1117; }
        .score-pill { font-weight: bold; padding: 2px 8px; border-radius: 3px; background: #1a202c; white-space: nowrap; }
        .tag-fallback { color: #f59e0b; font-size: 0.75rem; margin-left: 6px; }
        a { color: #63b3ed; text-decoration: none; }
        a:hover { text-decoration: underline; }
        .footer { margin-top: 2rem; border-top: 1px dashed #2d3748; padding-top: 1rem; font-size: 0.75rem; color: #718096; line-height: 1.6; }
        code { background: #1a202c; padding: 2px 6px; border-radius: 3px; color: #e2e8f0; }
"""


def render_html(data, rows):
    esc = html_lib.escape
    q = data["data_quality"]
    score = data["composite_score"]
    css = HTML_CSS.replace("__COLOR__", data["color"])
    quality_class = "q-" + q["status"].lower()
    degraded = f" // degraded: {esc(', '.join(q['degraded_feeds']))}" if q["degraded_feeds"] else ""
    omw_link = f' &nbsp;|&nbsp; <a href="{esc(OMW_URL)}" target="_blank" rel="noopener">[Market Weather]</a>' if OMW_URL else ""

    rows_html = "".join(
        f"""
                <tr>
                    <td><strong>{i}. {esc(title)}</strong></td>
                    <td>{esc(feed)}</td>
                    <td>{esc(val)}{'<span class="tag-fallback">[fallback]</span>' if fb else ''}</td>
                    <td><span class="score-pill">{pscore}/100</span></td>
                </tr>"""
        for i, (key, title, feed, val, pscore, fb) in enumerate(rows, 1)
    )

    notable = data["sectors"]["airspace_east"]["notable"]
    notable_html = (
        f'<div class="badge-sub" style="margin-top:0.8rem;">Notable ISR / Tanker tracks observed: {esc(", ".join(notable))}</div>'
        if notable else ""
    )
    svg_html = render_sector_svg(data["sectors"])

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Earth Watch ({score}/100)</title>
    <style>{css}</style>
</head>
<body>
    <div class="header">
        <strong>EARTH WATCH OBSERVATORY</strong><br>
        <span class="badge-sub">TIMESTAMP: {esc(data['timestamp'])} // {esc(data['run_status'])} // v{esc(data['version'])}</span><br>
        <div class="scope-notice">SCOPE: Modular OSINT &amp; planetary telemetry monitor. Unmonitored/transponder-off flights are invisible by design.</div>
        <div class="header-links">
            <a href="earth.json">[Raw JSON API]</a> &nbsp;|&nbsp;
            <a href="earth.txt">[Plaintext for cURL]</a> &nbsp;|&nbsp;
            <a href="badge.svg">[Live SVG Badge]</a> &nbsp;|&nbsp;
            <a href="{esc(REPO_URL)}" target="_blank" rel="noopener">[GitHub Repository]</a>{omw_link}
        </div>
    </div>

    <div class="status-box">
        <div class="status-title">{esc(data['status'])} (INDEX: {score}/100)</div>
        <div class="status-desc">{esc(data['desc'])}</div>
        <div class="quality {quality_class}">DATA QUALITY: {esc(q['status'])} ({q['score']}/100){degraded}</div>
    </div>

    {svg_html}

    <h3>MONITORED GLOBAL SECTORS</h3>
    <div class="table-container">
        <table class="table">
            <thead>
                <tr><th>Sector</th><th>Public Telemetry Source</th><th>Live Observation</th><th>Activity Index</th></tr>
            </thead>
            <tbody>{rows_html}
            </tbody>
        </table>
    </div>
    {notable_html}

    <div class="footer">
        Open planetary telemetry built with Python stdlib, GitHub Actions and Cloudflare Workers.<br>
        ATTRIBUTION: ADS-B data from adsb.lol / adsb.fi (ODbL 1.0); Seismic GeoJSON from USGS; Space Weather from NOAA SWPC.<br>
        CLI access: <code>curl -sL {esc(BASE_URL)}/earth.txt</code>
    </div>
</body>
</html>
"""


def atomic_write(path, content):
    """Write atomically via temp file + os.replace so readers never see partial files."""
    directory = os.path.dirname(os.path.abspath(path)) or "."
    fd, tmp = tempfile.mkstemp(prefix=f".{os.path.basename(path)}.", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def export_files(data):
    rows = sector_rows(data["sectors"])
    outputs = {
        "earth.txt": render_text(data, rows),
        "badge.svg": render_badge(data),
        "index.html": render_html(data, rows),
        "earth.json": json.dumps(data, indent=2, ensure_ascii=False),
    }
    for name in ("earth.txt", "badge.svg", "index.html", "earth.json"):
        atomic_write(name, outputs[name])
    try:
        append_history(data)
    except Exception as exc:
        log("ERROR", "HISTORY", f"could not append to {HISTORY_FILE}: {type(exc).__name__}: {exc}")


if __name__ == "__main__":
    log("INFO", "ENGINE", f"Running Earth Watch Observatory v{VERSION}")
    snapshot = calculate_earth_watch()
    export_files(snapshot)
    log("INFO", "ENGINE", f"Complete: {snapshot['composite_score']}/100 -> {snapshot['status']}")
