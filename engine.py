#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
EARTH WATCH OBSERVATORY // MODULAR PLANETARY & AIRSPACE TELEMETRY
Version: 0.5.1 (stdlib only)

Changes in 0.5.1:
  - Migrates history.csv in-place via DictReader/DictWriter (after creating a
    backup) instead of rotating compatible history on schema additions.
  - Reads history.csv by column name across COMPATIBLE_SCHEMAS so baselines
    survive future sector expansions.
"""

import csv
import html as html_lib
import json
import math
import os
import shutil
import tempfile
import time
import urllib.error
import urllib.parse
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


VERSION = "0.5.1"
SCHEMA_VERSION = 1
HISTORY_SCHEMA_VERSION = "0.5"
COMPATIBLE_SCHEMAS = {"0.4", "0.5"}

BASE_URL = os.environ.get("EWO_BASE_URL", "https://ewo.hartmut-nese.workers.dev").rstrip("/")
REPO_URL = os.environ.get("EWO_REPO_URL", "https://github.com/your-org/earth-watch-observatory")
OMW_URL = os.environ.get("EWO_OMW_URL", "https://omw.hartmut-nese.workers.dev")
CONTACT_ENV = os.environ.get("EWO_CONTACT", "").strip()
CONTACT = CONTACT_ENV or "https://ewo.hartmut-nese.workers.dev"
ADSB_UA = os.environ.get("EWO_ADSB_UA", "").strip() or f"EarthWatchObservatory/{VERSION} ({CONTACT})"
ALERTS_TOKEN = os.environ.get("EWO_ALERTS_TOKEN", "").strip()

VALID_FOR_HOURS = env_number("EWO_VALID_FOR_HOURS", 1.5, float, 0.1)
STATE_MAX_AGE_HOURS = env_number("EWO_STATE_MAX_AGE_HOURS", 4.0, float, 0.1)
RECOVERY_CONFIRMATIONS = env_number("EWO_RECOVERY_CONFIRMATIONS", 2, int, 1)
MAX_LOW_COV_FREEZE_RUNS = env_number("EWO_MAX_LOW_COV_FREEZE_RUNS", 6, int, 1)
MAX_JSON_BYTES = 10_000_000

COMPLIANT_HEADERS = {
    "User-Agent": f"EarthWatchObservatory/{VERSION} ({CONTACT})",
    "Accept": "application/json",
}
ADSB_HEADERS = {
    "User-Agent": ADSB_UA,
    "Accept": "application/json",
}

STATE_FILE = "state.json"
HISTORY_FILE = "history.csv"
HISTORY_HEADER = [
    "timestamp", "schema_ver", "composite", "active_sectors",
    "airspace_score", "airspace_load", "isr_count", "tanker_count",
    "logistics_count", "gnss_score", "gnss_pct", "gnss_ci_low",
    "quake_count_m45", "quake_max_mag", "kp_index", "ua_oblasts_active",
]

# Theater composite weights (normalized dynamically across active sectors with a valid score)
THEATER_WEIGHTS = {
    "airspace_east": 0.50,
    "ew_gnss": 0.35,
    "ua_alerts": 0.30,
}

# Hysteresis bands for theater status transitions
STATUS_SEVERITY = {"BASELINE": 0, "ELEVATED": 1, "HIGH ACTIVITY": 2, "CRITICAL": 3}
STATUS_STYLE = {
    "BASELINE": ("#00ff66", "Monitored Eastern Flank telemetry within routine baseline bounds."),
    "ELEVATED": ("#ffcc00", "Moderate activity spike in one or more theater telemetry sectors."),
    "HIGH ACTIVITY": ("#ff6600", "Sustained multi-sector elevation across Eastern Flank telemetry feeds."),
    "CRITICAL": ("#ff0033", "Extreme simultaneous elevation across Eastern Flank airspace, EW or alert sensors."),
}

ELEVATED_ENTER_BASE = 30.0
ELEVATED_STAY_BASE = 24.0
ELEVATED_ENTER_SINGLE_SHIFT = 15.0
ELEVATED_STAY_SINGLE_SHIFT = 12.0

QUALITY_PENALTIES = {
    "adsb_mil": 35,
    "adsb_gnss": 30,
    "alerts_ua": 20,
    "usgs_seismic": 10,
    "noaa_swpc": 10,
}

MIN_GLOBAL_MIL_TARGETS = 5
MIN_GNSS_SAMPLES = 8
GNSS_DEGRADED_NACP = 8
GNSS_WINDOW_HOURS = 2.0
GNSS_WINDOW_RUNS = 3
SMOOTHING_WINDOW_RUNS = 3
BASELINE_EXCLUDE_HOURS = 8
TIME_BUCKET_MIN_SAMPLES = 8

# Non-overlapping bounding boxes checked in order: (key, label, lat_min, lat_max, lon_min, lon_max)
EAST_ZONES = [
    ("romania_flank", "Romania / Danube", 43.6, 48.3, 22.0, 28.5),
    ("black_sea", "Black Sea", 41.1, 46.4, 28.5, 41.5),
    ("poland_flank", "Poland / East", 49.3, 54.0, 20.5, 24.5),
    ("baltic_corridor", "Baltic / Kaliningrad", 54.0, 59.5, 17.5, 28.5),
]

# Regional ADS-B point queries (250 nm = 463 km radius); all sub-cell corners fit inside the circle
GNSS_QUERIES = [
    (
        "black_sea_query", 43.2, 30.8, 250,
        [
            ("black_sea_south", "South Crimea / Black Sea", 41.2, 45.5, 30.5, 34.5),
            ("danube_west", "Danube / West Black Sea", 41.2, 45.5, 26.8, 30.5),
        ],
    ),
    (
        "baltic_query", 55.5, 20.5, 250,
        [
            ("kaliningrad_suwalki", "Kaliningrad / Suwalki", 53.2, 56.0, 18.0, 24.2),
            ("baltic_sea", "Central Baltic", 56.0, 58.8, 16.5, 24.2),
        ],
    ),
]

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


def median(values):
    if not values:
        return None
    s = sorted(values)
    n = len(s)
    mid = n // 2
    return s[mid] if n % 2 == 1 else (s[mid - 1] + s[mid]) / 2.0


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
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        pass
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
    req_headers = headers or COMPLIANT_HEADERS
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


def fetch_adsb(lol_url, fi_url, source, min_items=0, allow_empty=False):
    """Query adsb.lol first and fail over to adsb.fi on errors or suspiciously empty answers."""
    last_err = "UPSTREAM_UNAVAILABLE"
    empty_fallback = None
    for provider, url in (("adsb.lol", lol_url), ("adsb.fi", fi_url)):
        res = fetch_json(url, f"{source}:{provider}", timeout=12, headers=ADSB_HEADERS)
        if res.ok and isinstance(res.data, dict):
            ac = res.data.get("ac")
            if ac is None:
                ac = res.data.get("aircraft")
            if isinstance(ac, list):
                if len(ac) >= min_items:
                    return ac, provider, None
                if allow_empty and empty_fallback is None:
                    empty_fallback = (ac, provider)
                last_err = "EMPTY_FEED"
                log("WARN", f"{source}:{provider}", f"small/empty feed ({len(ac)} items < {min_items})")
            else:
                last_err = "INVALID_RESPONSE"
        elif res.error_type:
            last_err = res.error_type
        time.sleep(1.1)
    if empty_fallback is not None:
        return empty_fallback[0], empty_fallback[1], None
    return None, None, last_err


def wilson_ci95(degraded, samples):
    """Compute percentage and Wilson 95% confidence interval [lo, hi] in percent."""
    if samples <= 0:
        return None, None, None
    z = 1.96
    p = degraded / samples
    z2 = z * z
    denom = 1.0 + z2 / samples
    center = (p + z2 / (2.0 * samples)) / denom
    margin = (z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * samples)) / samples)) / denom
    lo = clamp(round((center - margin) * 100.0, 1), 0.0, 100.0)
    hi = clamp(round((center + margin) * 100.0, 1), 0.0, 100.0)
    return round(p * 100.0, 1), lo, hi


# ==============================================================================
# PREVIOUS STATE & TIME-BUCKET MEDIAN BASELINES
# ==============================================================================
def read_local_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def previous_state():
    """Load recent state, preferring local state.json / earth.json before cache-busted remote fetch."""
    loaders = (
        lambda: read_local_json(STATE_FILE),
        lambda: read_local_json("earth.json"),
        lambda: fetch_json(
            f"{BASE_URL}/earth.json?cb={int(time.time())}",
            "PREVIOUS_STATE",
            timeout=6,
            headers={**COMPLIANT_HEADERS, "Cache-Control": "no-cache"},
            retries=0,
        ).data,
    )
    for load in loaders:
        try:
            prev = load()
        except Exception:
            prev = None
        ts = parse_ts(dig(prev, "generated_at") or dig(prev, "timestamp"))
        if ts and utc_now() - ts <= timedelta(hours=STATE_MAX_AGE_HOURS):
            return prev
    return None


def load_history_records(days=30):
    """Load compatible schema_ver history entries from history.csv by column name."""
    records = []
    if not os.path.exists(HISTORY_FILE):
        return records
    cutoff = utc_now() - timedelta(days=days)
    try:
        with open(HISTORY_FILE, "r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            if not reader.fieldnames or "schema_ver" not in reader.fieldnames:
                log("INFO", "HISTORY", "history.csv has no schema_ver column; skipping legacy rows")
                return records
            for row in reader:
                if (row.get("schema_ver") or "").strip() not in COMPATIBLE_SCHEMAS:
                    continue
                ts = parse_ts(row.get("timestamp"))
                if ts is None or ts < cutoff:
                    continue
                records.append({
                    "ts": ts,
                    "airspace_load": to_float(row.get("airspace_load")),
                    "gnss_ci_low": to_float(row.get("gnss_ci_low")),
                    "ua_oblasts_active": to_float(row.get("ua_oblasts_active")),
                })
    except OSError as exc:
        log("WARN", "HISTORY", f"could not read {HISTORY_FILE}: {exc}")
    return records


def compute_baseline(current, records, field, now):
    """Compare against median of matching hour/weekday bucket, excluding the last 8 hours."""
    if current is None or not records:
        return None, None, "collecting"

    cur_weekend = now.weekday() >= 5
    cur_hour = now.hour
    cutoff_recent = now - timedelta(hours=BASELINE_EXCLUDE_HOURS)
    cutoff_7d = now - timedelta(days=7)
    bucket = []
    rolling_7d = []

    for rec in records:
        val = rec.get(field)
        if val is None:
            continue
        ts = rec["ts"]
        # Exclude recent hours so an ongoing escalation does not pull its own baseline up
        if ts >= cutoff_recent:
            continue
        if ts >= cutoff_7d:
            rolling_7d.append(val)
        if (ts.weekday() >= 5) == cur_weekend:
            hour_diff = abs(ts.hour - cur_hour)
            if min(hour_diff, 24 - hour_diff) <= 2:
                bucket.append(val)

    if len(bucket) >= TIME_BUCKET_MIN_SAMPLES:
        med = median(bucket)
        ratio = round(current / med, 2) if med and med > 0 else None
        return round(med, 2), ratio, "time_of_week_median"
    if len(rolling_7d) >= 12:
        med = median(rolling_7d)
        ratio = round(current / med, 2) if med and med > 0 else None
        return round(med, 2), ratio, "rolling_7d_median"
    return None, None, "collecting"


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


def score_airspace(load, baseline):
    """Score airspace load relative to baseline when available, using a floor for quiet hours."""
    abs_score = clamp(int(load * 2.5))
    if baseline is None:
        return abs_score, "absolute_warmup"
    eff_base = max(baseline, 3.0)
    ratio = load / eff_base
    rel_score = clamp(int(ratio * 15) if ratio <= 1.0 else int(15 + (ratio - 1.0) * 35))
    return clamp(int(0.70 * rel_score + 0.30 * abs_score)), "baseline_relative"


def get_airspace_east(feed_health, records, now):
    ac_list, provider, err = fetch_adsb(
        "https://api.adsb.lol/v2/mil",
        "https://opendata.adsb.fi/api/v2/mil",
        "ADSB_MIL",
        min_items=MIN_GLOBAL_MIL_TARGETS,
        allow_empty=False,
    )
    if ac_list is None:
        feed_health["adsb_mil"] = health("FALLBACK", err)
        return {
            "score": None,
            "score_mode": "fallback",
            "provider": "fallback",
            "global_mil_targets": 0,
            "total_airborne": 0,
            "load": 0.0,
            "baseline": None,
            "ratio_vs_baseline": None,
            "baseline_mode": "fallback",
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
    avg_base, ratio_base, base_mode = compute_baseline(load, records, "airspace_load", now)
    score, score_mode = score_airspace(load, avg_base)

    detail = f"source: {provider}; global mil: {len(ac_list)}"
    if provider != "adsb.lol":
        detail += " (failover)"
    feed_health["adsb_mil"] = health("OK", None, detail)

    return {
        "score": score,
        "score_mode": score_mode,
        "provider": provider,
        "global_mil_targets": len(ac_list),
        "total_airborne": len(seen_hex),
        "load": load,
        "baseline": avg_base,
        "ratio_vs_baseline": ratio_base,
        "baseline_mode": base_mode,
        "roles": roles,
        "zones": zones,
        "notable": notable,
        "fallback": False,
    }


# ==============================================================================
# SECTOR 2: GNSS / EW INTERFERENCE (UNIQUE HEX UNION + WILSON 95% CI)
# ==============================================================================
def valid_recent_gnss_runs(prev, now):
    runs = dig(prev, "gnss_runs", default=[])
    if not isinstance(runs, list):
        return []
    cutoff = now - timedelta(hours=GNSS_WINDOW_HOURS)
    kept = []
    for run in runs:
        if not isinstance(run, dict):
            continue
        ts = parse_ts(run.get("ts"))
        cells = run.get("cells")
        if ts and ts >= cutoff and isinstance(cells, dict):
            kept.append(run)
    return kept[-(GNSS_WINDOW_RUNS - 1):]


def score_gnss(ci_low, baseline):
    """Return None under low coverage; otherwise combine absolute floor with baseline ratio."""
    if ci_low is None:
        return None, "low_coverage"
    abs_score = clamp(int(ci_low * 1.8))
    if baseline is None:
        return abs_score, "absolute_warmup"
    eff_base = max(baseline, 5.0)
    ratio = ci_low / eff_base
    rel_score = clamp(int(ratio * 12) if ratio <= 1.0 else int(12 + (ratio - 1.0) * 30))
    return clamp(int(0.50 * abs_score + 0.50 * rel_score)), "baseline_relative"


def get_ew_gnss(feed_health, prev, records, now):
    prior_runs = valid_recent_gnss_runs(prev, now)
    current_cells_hex = {}
    cell_labels = {}
    providers = set()
    failed_queries = 0

    for query_name, lat, lon, dist, sub_cells in GNSS_QUERIES:
        time.sleep(1.1)
        ac_list, provider, err = fetch_adsb(
            f"https://api.adsb.lol/v2/point/{lat}/{lon}/{dist}",
            f"https://opendata.adsb.fi/api/v2/lat/{lat}/lon/{lon}/dist/{dist}",
            f"ADSB_GNSS_{query_name.upper()}",
            min_items=1,
            allow_empty=True,
        )
        for ckey, clabel, *_ in sub_cells:
            cell_labels[ckey] = clabel

        if ac_list is None:
            failed_queries += 1
            continue

        providers.add(provider)
        for ckey, _, *_ in sub_cells:
            current_cells_hex[ckey] = {}

        seen_in_query = set()
        for ac in ac_list:
            if not isinstance(ac, dict):
                continue
            hex_id = str(ac.get("hex") or "").strip().lower()
            if not hex_id or hex_id in seen_in_query:
                continue
            # Restrict to civilian ADS-B targets to prevent false positives from mil/MLAT transponders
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
            clat, clon = to_float(ac.get("lat")), to_float(ac.get("lon"))
            if clat is None or clon is None:
                continue

            for ckey, _, lat_min, lat_max, lon_min, lon_max in sub_cells:
                if lat_min <= clat <= lat_max and lon_min <= clon <= lon_max:
                    seen_in_query.add(hex_id)
                    current_cells_hex[ckey][hex_id] = bool(nac_p < GNSS_DEGRADED_NACP)
                    break

    all_failed = failed_queries == len(GNSS_QUERIES)
    partial_fail = 0 < failed_queries < len(GNSS_QUERIES)

    gnss_runs = prior_runs + ([{"ts": iso_utc(now), "cells": current_cells_hex}] if current_cells_hex else [])
    gnss_runs = gnss_runs[-GNSS_WINDOW_RUNS:]

    cells_out = {}
    total_current_samples = 0

    for ckey, clabel in cell_labels.items():
        cur_map = current_cells_hex.get(ckey)
        cur_samples = len(cur_map) if isinstance(cur_map, dict) else 0
        total_current_samples += cur_samples

        # Deduplicate across the window: mark hex degraded if degraded in any run in the cell
        unique_hex = {}
        runs_used = 0
        for run in gnss_runs:
            c_map = dig(run, "cells", ckey)
            if isinstance(c_map, dict):
                runs_used += 1
                for h_id, is_deg in c_map.items():
                    unique_hex[h_id] = unique_hex.get(h_id, False) or bool(is_deg)

        agg_samples = len(unique_hex)
        agg_degraded = sum(1 for deg in unique_hex.values() if deg)

        if cur_map is None and agg_samples < MIN_GNSS_SAMPLES:
            cells_out[ckey] = {
                "label": clabel, "samples": 0, "unique_samples": agg_samples,
                "unique_degraded": agg_degraded, "runs_used": runs_used,
                "pct": None, "ci_low": None, "ci_high": None, "status": "FALLBACK",
            }
            continue

        if agg_samples >= MIN_GNSS_SAMPLES:
            pct, ci_lo, ci_hi = wilson_ci95(agg_degraded, agg_samples)
            status = "OBSERVED" if cur_map is not None else "CACHED_WINDOW"
        else:
            pct = ci_lo = ci_hi = None
            status = "LOW_COVERAGE"

        cells_out[ckey] = {
            "label": clabel,
            "samples": cur_samples,
            "unique_samples": agg_samples,
            "unique_degraded": agg_degraded,
            "runs_used": runs_used,
            "pct": pct,
            "ci_low": ci_lo,
            "ci_high": ci_hi,
            "status": status,
        }

    # Derive all peak metrics from the same cell so pct always matches [ci_low, ci_high]
    peak_cell = max(
        (c for c in cells_out.values() if c["ci_low"] is not None),
        key=lambda c: c["ci_low"],
        default=None,
    )
    max_pct = peak_cell["pct"] if peak_cell else None
    max_ci_low = peak_cell["ci_low"] if peak_cell else None
    max_ci_high = peak_cell["ci_high"] if peak_cell else None
    peak_label = peak_cell["label"] if peak_cell else None

    observed_count = sum(1 for c in cells_out.values() if c["status"] == "OBSERVED")
    usable_count = sum(1 for c in cells_out.values() if c["ci_low"] is not None)

    if all_failed:
        feed_health["adsb_gnss"] = health("FALLBACK", "UPSTREAM_UNAVAILABLE")
        return {
            "score": None,
            "score_mode": "fallback",
            "max_degraded_pct": None,
            "max_ci_low": None,
            "max_ci_high": None,
            "peak_cell": None,
            "current_samples": 0,
            "observed_cells": 0,
            "total_cells": len(cells_out),
            "baseline": None,
            "baseline_mode": "fallback",
            "zones": cells_out,
            "fallback": True,
            "partial_fallback": False,
        }, prior_runs

    avg_base, _, base_mode = compute_baseline(max_ci_low, records, "gnss_ci_low", now)
    score, score_mode = score_gnss(max_ci_low, avg_base)

    if partial_fail:
        feed_health["adsb_gnss"] = health(
            "FALLBACK", "PARTIAL_OUTAGE",
            f"{observed_count}/{len(cells_out)} sub-cells live",
        )
    elif observed_count == 0 or observed_count < len(cells_out) / 2:
        feed_health["adsb_gnss"] = health(
            "LOW_COVERAGE", None,
            f"only {observed_count}/{len(cells_out)} sub-cells reached {MIN_GNSS_SAMPLES} unique aircraft",
        )
    else:
        feed_health["adsb_gnss"] = health(
            "OK", None,
            f"{observed_count}/{len(cells_out)} sub-cells observed; source: {', '.join(sorted(providers))}",
        )

    # Keep partial outage in the composite if at least one sub-cell yielded a score
    return {
        "score": score,
        "score_mode": score_mode,
        "max_degraded_pct": max_pct,
        "max_ci_low": max_ci_low,
        "max_ci_high": max_ci_high,
        "peak_cell": peak_label,
        "current_samples": total_current_samples,
        "observed_cells": usable_count,
        "total_cells": len(cells_out),
        "baseline": avg_base,
        "baseline_mode": base_mode,
        "zones": cells_out,
        "fallback": False,
        "partial_fallback": partial_fail,
    }, gnss_runs


# ==============================================================================
# SECTOR 3 (OPTIONAL): UKRAINE AIR RAID ALERTS (ALERTS.IN.UA)
# ==============================================================================
def score_ua_alerts(active_oblasts, baseline):
    """Score active Ukrainian oblast alerts relative to baseline when available."""
    abs_score = clamp(int(active_oblasts * 2.5))
    if baseline is None:
        return abs_score, "absolute_warmup"
    eff_base = max(baseline, 3.0)
    ratio = active_oblasts / eff_base
    rel_score = clamp(int(ratio * 15) if ratio <= 1.0 else int(15 + (ratio - 1.0) * 35))
    return clamp(int(0.65 * rel_score + 0.35 * abs_score)), "baseline_relative"


def get_ua_alerts(feed_health, records, now):
    if not ALERTS_TOKEN:
        feed_health["alerts_ua"] = health("DISABLED", None, "EWO_ALERTS_TOKEN not set")
        return None

    headers = {**COMPLIANT_HEADERS, "Authorization": f"Bearer {ALERTS_TOKEN}"}
    res = fetch_json("https://api.alerts.in.ua/v1/alerts/active.json", "ALERTS_UA", timeout=10, headers=headers)
    if not res.ok:
        feed_health["alerts_ua"] = health("FALLBACK", res.error_type)
        return {
            "score": None, "score_mode": "fallback", "active_oblasts": None,
            "air_raids": None, "baseline": None, "baseline_mode": "fallback", "fallback": True,
        }

    alerts = res.data if isinstance(res.data, list) else dig(res.data, "alerts")
    if not isinstance(alerts, list):
        feed_health["alerts_ua"] = health("FALLBACK", "INVALID_RESPONSE")
        return {
            "score": None, "score_mode": "fallback", "active_oblasts": None,
            "air_raids": None, "baseline": None, "baseline_mode": "fallback", "fallback": True,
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
    avg_base, _, base_mode = compute_baseline(active_oblasts, records, "ua_oblasts_active", now)
    score, score_mode = score_ua_alerts(active_oblasts, avg_base)
    feed_health["alerts_ua"] = health("OK")
    return {
        "score": score,
        "score_mode": score_mode,
        "active_oblasts": active_oblasts,
        "air_raids": air_raids,
        "baseline": avg_base,
        "baseline_mode": base_mode,
        "fallback": False,
    }


# ==============================================================================
# PLANETARY CONTEXT (SEISMIC & SPACE WEATHER - EXCLUDED FROM THEATER INDEX)
# ==============================================================================
def get_seismic(feed_health):
    url = "https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/4.5_day.geojson"
    res = fetch_json(url, "USGS_SEISMIC", timeout=10)
    features = dig(res.data, "features") if res.ok else None
    if not isinstance(features, list):
        feed_health["usgs_seismic"] = health("FALLBACK", res.error_type or "INVALID_RESPONSE")
        return {
            "score": None, "count_m45": None, "count_m60": None, "tsunami_flags": None,
            "max_mag": None, "top_event": "Unavailable", "fallback": True,
        }

    count_m45 = len(features)
    count_m60 = tsunami_flags = 0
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

    mag_term = max(0.0, max_mag - 4.5) * 20.0
    score = clamp(int(mag_term + count_m60 * 15 + tsunami_flags * 25 + min(count_m45, 30) * 0.8))
    feed_health["usgs_seismic"] = health("OK")
    return {
        "score": score, "count_m45": count_m45, "count_m60": count_m60,
        "tsunami_flags": tsunami_flags, "max_mag": round(max_mag, 1),
        "top_event": top_event, "fallback": False,
    }


def get_space_weather(feed_health):
    kp_res = fetch_json("https://services.swpc.noaa.gov/products/noaa-planetary-k-index.json", "NOAA_KP", timeout=10)
    sc_res = fetch_json("https://services.swpc.noaa.gov/products/noaa-scales.json", "NOAA_SCALES", timeout=10)

    kp = None
    if kp_res.ok and isinstance(kp_res.data, list) and kp_res.data:
        last = kp_res.data[-1]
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
        return {
            "score": None, "kp_index": None,
            "r_scale": None, "s_scale": None, "g_scale": None, "fallback": True,
        }

    feed_health["noaa_swpc"] = health("OK")
    score = clamp(int(max(0.0, kp - 1.5) * 12 + max(r_scale, s_scale, g_scale) * 15))
    return {
        "score": score, "kp_index": round(kp, 2),
        "r_scale": r_scale, "s_scale": s_scale, "g_scale": g_scale, "fallback": False,
    }


# ==============================================================================
# DATA QUALITY & CONFIRMED-UP / SLOW-DOWN STATUS HYSTERESIS
# ==============================================================================
def data_quality(feed_health, ew_gnss):
    score = 100
    fallback, low_cov = [], []
    for name, item in feed_health.items():
        penalty = QUALITY_PENALTIES.get(name, 10)
        if item["status"] == "FALLBACK":
            if name == "adsb_gnss" and ew_gnss.get("partial_fallback"):
                score -= penalty // 2
            else:
                score -= penalty
            fallback.append(name)
        elif item["status"] == "LOW_COVERAGE":
            if name == "adsb_gnss":
                obs = ew_gnss.get("observed_cells", 0)
                score -= 20 if obs == 0 else 15
            else:
                score -= min(15, penalty // 2)
            low_cov.append(name)
    score = clamp(score)
    status = "HIGH" if score >= 90 else ("MEDIUM" if score >= 70 else "LOW")
    degraded = [n for n in feed_health if n in fallback or n in low_cov]
    return {
        "status": status,
        "score": score,
        "fallback_count": len(fallback),
        "low_coverage_count": len(low_cov),
        "degraded_feeds": degraded,
    }


def make_thresholds(single_sector):
    """Build dynamic enter/stay bands; shift ELEVATED upward when only one sector is active."""
    enter_el = ELEVATED_ENTER_BASE + (ELEVATED_ENTER_SINGLE_SHIFT if single_sector else 0.0)
    stay_el = ELEVATED_STAY_BASE + (ELEVATED_STAY_SINGLE_SHIFT if single_sector else 0.0)
    enter_bands = [("CRITICAL", 75.0), ("HIGH ACTIVITY", 50.0), ("ELEVATED", enter_el)]
    stay_thresholds = {"CRITICAL": 68.0, "HIGH ACTIVITY": 44.0, "ELEVATED": stay_el}
    return enter_bands, stay_thresholds


def band_for_score(val, enter_bands):
    for label, enter_limit in enter_bands:
        if val >= enter_limit:
            return label
    return "BASELINE"


def classify_with_hysteresis(confirmed_raw, smoothed_raw, prev, hard_fallback, low_cov_only, enter_bands, stay_thresholds):
    """Escalate on 2-run confirmed score; cap cold starts at ELEVATED; step down after confirmations."""
    prev_trans = dig(prev, "transition", default={})
    prev_status = dig(prev, "status")
    if prev_status not in STATUS_SEVERITY:
        prev_status = "BASELINE"
        cold_start = True
    else:
        cold_start = False

    up_score = max(confirmed_raw, smoothed_raw)
    prev_sev = STATUS_SEVERITY[prev_status]

    candidate = "BASELINE"
    for label, enter_limit in enter_bands:
        lbl_sev = STATUS_SEVERITY[label]
        if lbl_sev > prev_sev:
            if up_score >= enter_limit:
                candidate = label
                break
        elif lbl_sev == prev_sev:
            if smoothed_raw >= stay_thresholds[label] or confirmed_raw >= enter_limit:
                candidate = label
                break
        else:
            if smoothed_raw >= enter_limit:
                candidate = label
                break

    # Cap cold-start escalation at ELEVATED until a second run confirms higher severity
    capped_cold_start = False
    if cold_start and STATUS_SEVERITY[candidate] > STATUS_SEVERITY["ELEVATED"]:
        candidate = "ELEVATED"
        capped_cold_start = True

    cand_sev = STATUS_SEVERITY[candidate]
    prev_freeze_runs = int(to_float(prev_trans.get("low_cov_freeze_runs")) or 0)
    wants_step_down = (not cold_start) and (cand_sev < prev_sev)

    # Hard outages always block step-downs; low GNSS coverage blocks up to MAX_LOW_COV_FREEZE_RUNS
    frozen_fallback = False
    frozen_low_cov = False
    uncertain_recovery = False
    low_cov_freeze_runs = 0

    if wants_step_down and hard_fallback:
        candidate = prev_status
        frozen_fallback = True
    elif wants_step_down and low_cov_only:
        if prev_freeze_runs < MAX_LOW_COV_FREEZE_RUNS:
            candidate = prev_status
            frozen_low_cov = True
            low_cov_freeze_runs = prev_freeze_runs + 1
        else:
            low_cov_freeze_runs = prev_freeze_runs
            uncertain_recovery = True

    cand_sev = STATUS_SEVERITY[candidate]

    if cold_start or cand_sev >= prev_sev:
        return candidate, {
            "previous_status": prev_status,
            "candidate_status": candidate,
            "required_runs": RECOVERY_CONFIRMATIONS,
            "confirmed_runs": 0,
            "recovering": False,
            "recovery_target": None,
            "frozen_on_fallback": frozen_fallback,
            "frozen_on_low_coverage": frozen_low_cov,
            "low_cov_freeze_runs": low_cov_freeze_runs,
            "uncertain_recovery": False,
            "cold_start": cold_start,
            "capped_cold_start": capped_cold_start,
            "status_changed": (not cold_start) and (candidate != prev_status),
        }

    streak = 0
    target = candidate
    if prev_trans.get("recovering") and prev_trans.get("previous_status") == prev_status:
        streak = int(to_float(prev_trans.get("confirmed_runs")) or 0)
        old_target = prev_trans.get("recovery_target")
        if old_target in STATUS_SEVERITY and STATUS_SEVERITY[old_target] > STATUS_SEVERITY[target]:
            target = old_target
    streak += 1

    if streak >= RECOVERY_CONFIRMATIONS:
        done = streak if target == candidate else 0
        return target, {
            "previous_status": prev_status,
            "candidate_status": candidate,
            "required_runs": RECOVERY_CONFIRMATIONS,
            "confirmed_runs": done,
            "recovering": False,
            "recovery_target": None,
            "frozen_on_fallback": False,
            "frozen_on_low_coverage": False,
            "low_cov_freeze_runs": 0,
            "uncertain_recovery": uncertain_recovery,
            "cold_start": False,
            "capped_cold_start": False,
            "status_changed": True,
        }

    return prev_status, {
        "previous_status": prev_status,
        "candidate_status": candidate,
        "required_runs": RECOVERY_CONFIRMATIONS,
        "confirmed_runs": streak,
        "recovering": True,
        "recovery_target": target,
        "frozen_on_fallback": False,
        "frozen_on_low_coverage": False,
        "low_cov_freeze_runs": low_cov_freeze_runs,
        "uncertain_recovery": uncertain_recovery,
        "cold_start": False,
        "capped_cold_start": False,
        "status_changed": False,
    }


# ==============================================================================
# MAIN ENGINE
# ==============================================================================
def calculate_earth_watch():
    started = utc_now()
    if not CONTACT_ENV:
        log("WARN", "CONFIG", "EWO_CONTACT not set; using default project URL in User-Agent")

    prev = previous_state()
    records = load_history_records(days=30)
    feed_health = {}

    airspace = get_airspace_east(feed_health, records, started)
    ew_gnss, gnss_runs = get_ew_gnss(feed_health, prev, records, started)
    sectors = {
        "airspace_east": airspace,
        "ew_gnss": ew_gnss,
    }
    ua_data = get_ua_alerts(feed_health, records, started)
    if ua_data is not None:
        sectors["ua_alerts"] = ua_data

    context = {
        "seismic": get_seismic(feed_health),
        "space_weather": get_space_weather(feed_health),
    }

    # Exclude fallback or low-coverage sectors (score is None) from weight normalization
    active = [k for k in sectors if not sectors[k]["fallback"] and sectors[k]["score"] is not None]
    prev_recent = dig(prev, "transition", "recent_composites", default=[])
    recent_composites = [to_float(x) for x in prev_recent if to_float(x) is not None] if isinstance(prev_recent, list) else []

    if active:
        weight_sum = sum(THEATER_WEIGHTS[k] for k in active)
        composite_raw = round(sum(sectors[k]["score"] * THEATER_WEIGHTS[k] for k in active) / weight_sum, 2)
        recent_composites = (recent_composites + [composite_raw])[-SMOOTHING_WINDOW_RUNS:]
        smoothed_raw = round(sum(recent_composites) / len(recent_composites), 2)
        active_weights = {k: round(THEATER_WEIGHTS[k] / weight_sum, 3) for k in active}
        all_theater_fallback = False
    else:
        # Hold the last valid smoothed score when no theater sector has a usable score
        held = to_float(dig(prev, "smoothed_raw"))
        if held is None:
            held = to_float(dig(prev, "composite_raw")) or 0.0
        composite_raw = round(held, 2)
        smoothed_raw = round(held, 2)
        active_weights = {}
        all_theater_fallback = True

    single_sector = len(active) < 2
    enter_bands, stay_thresholds = make_thresholds(single_sector)

    # Require 2 consecutive elevated runs (confirmed_raw) to cut single-run noise escalations
    prev_raw = to_float(dig(prev, "composite_raw"))
    confirmed_raw = round(min(composite_raw, prev_raw), 2) if prev_raw is not None else composite_raw

    hard_fallback = (
        airspace["fallback"]
        or airspace["score"] is None
        or ew_gnss["fallback"]
        or bool(ew_gnss.get("partial_fallback"))
    )
    low_cov_only = (
        not hard_fallback
        and (ew_gnss["score"] is None or feed_health.get("adsb_gnss", {}).get("status") == "LOW_COVERAGE")
    )
    status, transition = classify_with_hysteresis(
        confirmed_raw, smoothed_raw, prev, hard_fallback, low_cov_only,
        enter_bands, stay_thresholds,
    )
    transition["recent_composites"] = recent_composites
    transition["confirmed_raw"] = confirmed_raw
    transition["elevated_thresholds"] = {
        "enter": enter_bands[2][1],
        "stay": stay_thresholds["ELEVATED"],
        "single_sector": single_sector,
    }

    # Show max(confirmed, smoothed) when a 2-run escalation places status above smoothed_raw's band
    if STATUS_SEVERITY[status] > STATUS_SEVERITY[band_for_score(smoothed_raw, enter_bands)] and confirmed_raw > smoothed_raw:
        display_raw = max(confirmed_raw, smoothed_raw)
    else:
        display_raw = smoothed_raw
    composite_score = int(math.floor(display_raw + 1e-9))

    color, desc = STATUS_STYLE[status]
    quality = data_quality(feed_health, ew_gnss)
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
        "composite_raw": composite_raw,
        "confirmed_raw": confirmed_raw,
        "smoothed_raw": smoothed_raw,
        "display_raw": display_raw,
        "all_theater_fallback": all_theater_fallback,
        "status": status,
        "desc": desc,
        "color": color,
        "data_quality": quality,
        "feed_health": feed_health,
        "transition": transition,
        "active_weights": active_weights,
        "sectors": sectors,
        "context": context,
    }
    state_payload = {
        "version": VERSION,
        "generated_at": result["generated_at"],
        "composite_raw": composite_raw,
        "smoothed_raw": smoothed_raw,
        "status": status,
        "transition": transition,
        "gnss_runs": gnss_runs,
    }
    log("INFO", "ENGINE",
        f"TheaterRaw={composite_raw:.2f} Confirmed={confirmed_raw:.2f} Smoothed={smoothed_raw:.2f} "
        f"Display={composite_score} Status={status} Single={single_sector} Quality={quality['score']} "
        f"Airspace={airspace['total_airborne']} GNSS_CI_Low={ew_gnss['max_ci_low']}")
    return result, state_payload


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


def fmt_gnss_cell(cell):
    if cell["status"] == "FALLBACK":
        return "fallback"
    if cell["pct"] is None:
        return f"low ({cell['unique_samples']})"
    return f"{cell['pct']}% [{cell['ci_low']}-{cell['ci_high']}%]"


def render_sector_svg(sectors):
    """Render a schematic inline SVG of the Eastern Flank sectors plus the unmonitored zone."""
    air = sectors["airspace_east"]
    ew = sectors["ew_gnss"]
    zones = air["zones"]
    ew_cells = ew["zones"]

    def air_box(air_key, gnss_keys=()):
        z = zones[air_key]
        local_score = clamp(int((z["isr"] * 3.0 + z["count"] * 0.8) * 4))
        for gkey in gnss_keys:
            c = ew_cells.get(gkey)
            if c and c.get("ci_low") is not None:
                local_score = max(local_score, clamp(int(c["ci_low"] * 1.8)))
        return zone_color(local_score), z["count"], z["isr"]

    bs_col, bs_cnt, bs_isr = air_box("black_sea", ("black_sea_south",))
    ro_col, ro_cnt, ro_isr = air_box("romania_flank", ("danube_west",))
    pl_col, pl_cnt, pl_isr = air_box("poland_flank")
    ba_col, ba_cnt, ba_isr = air_box("baltic_corridor", ("kaliningrad_suwalki", "baltic_sea"))

    gnss_kal = fmt_gnss_cell(ew_cells["kaliningrad_suwalki"])
    gnss_bs = fmt_gnss_cell(ew_cells["black_sea_south"])
    gnss_dan = fmt_gnss_cell(ew_cells["danube_west"])

    ua = sectors.get("ua_alerts")
    ua_txt = "UNMONITORED (NO CIVIL ADS-B)"
    ua_col = "#161b22"
    if ua and not ua.get("fallback") and ua.get("active_oblasts") is not None:
        ua_txt = f"NO ADS-B // ALERTS: {ua['active_oblasts']} OBLASTS"
        ua_col = "#3b171c" if ua["active_oblasts"] > 0 else "#161b22"

    return f"""
    <div class="posture-card">
        <div class="posture-title">Eastern Flank Schematic // Public ADS-B Perimeter &amp; EW Sub-Cells</div>
        <svg viewBox="0 0 720 265" width="100%" style="display:block;max-width:720px;margin:auto;font-family:monospace;">
            <rect x="0" y="0" width="720" height="265" rx="6" fill="#090b0e"/>
            <!-- Baltic / Kaliningrad -->
            <rect x="40" y="18" width="235" height="82" rx="4" fill="{ba_col}" fill-opacity="0.35" stroke="{ba_col}" stroke-width="1.5"/>
            <text x="52" y="39" fill="#e2e8f0" font-size="12" font-weight="bold">BALTIC / KALININGRAD</text>
            <text x="52" y="58" fill="#cbd5e0" font-size="11">Mil: {ba_cnt} (ISR: {ba_isr})</text>
            <text x="52" y="77" fill="#a0aec0" font-size="10">Suwalki GNSS: {html_lib.escape(gnss_kal)}</text>

            <!-- Poland East -->
            <rect x="40" y="112" width="170" height="130" rx="4" fill="{pl_col}" fill-opacity="0.35" stroke="{pl_col}" stroke-width="1.5"/>
            <text x="52" y="136" fill="#e2e8f0" font-size="12" font-weight="bold">POLAND / EAST</text>
            <text x="52" y="158" fill="#cbd5e0" font-size="11">Mil: {pl_cnt} (ISR: {pl_isr})</text>
            <text x="52" y="178" fill="#718096" font-size="10">Eastern corridor</text>

            <!-- Ukraine (unmonitored ADS-B blind spot) -->
            <rect x="225" y="65" width="250" height="102" rx="4" fill="{ua_col}" stroke="#4a5568" stroke-dasharray="5,4" stroke-width="1.5"/>
            <text x="350" y="110" text-anchor="middle" fill="#a0aec0" font-size="12" font-weight="bold">UKRAINE AIRSPACE</text>
            <text x="350" y="130" text-anchor="middle" fill="#718096" font-size="10">{html_lib.escape(ua_txt)}</text>

            <!-- Romania / Danube -->
            <rect x="225" y="178" width="205" height="68" rx="4" fill="{ro_col}" fill-opacity="0.35" stroke="{ro_col}" stroke-width="1.5"/>
            <text x="237" y="199" fill="#e2e8f0" font-size="12" font-weight="bold">ROMANIA / DANUBE</text>
            <text x="237" y="218" fill="#cbd5e0" font-size="11">Mil: {ro_cnt} (ISR: {ro_isr})</text>
            <text x="237" y="235" fill="#a0aec0" font-size="10">GNSS: {html_lib.escape(gnss_dan)}</text>

            <!-- Black Sea -->
            <rect x="442" y="178" width="238" height="68" rx="4" fill="{bs_col}" fill-opacity="0.35" stroke="{bs_col}" stroke-width="1.5"/>
            <text x="454" y="199" fill="#e2e8f0" font-size="12" font-weight="bold">BLACK SEA PERIMETER</text>
            <text x="454" y="218" fill="#cbd5e0" font-size="11">Mil: {bs_cnt} (ISR: {bs_isr})</text>
            <text x="454" y="235" fill="#a0aec0" font-size="10">South GNSS: {html_lib.escape(gnss_bs)}</text>
        </svg>
    </div>"""


def sector_rows(s):
    air = s["airspace_east"]
    ew = s["ew_gnss"]

    if air["fallback"]:
        air_val = "Upstream unavailable (excluded from composite)"
    else:
        if air["ratio_vs_baseline"] is not None:
            base_txt = f" | {air['ratio_vs_baseline']}x ({air['baseline_mode'].replace('_', ' ')})"
        else:
            base_txt = " | collecting baseline"
        air_val = (
            f"Airborne: {air['total_airborne']} (ISR: {air['roles']['isr']}, "
            f"Tankers: {air['roles']['tanker']}, Log: {air['roles']['logistics']}){base_txt}"
        )

    if ew["fallback"]:
        gnss_val = "Upstream unavailable (excluded from composite)"
    elif ew["max_degraded_pct"] is not None:
        part_tag = " [partial outage]" if ew.get("partial_fallback") else ""
        gnss_val = (
            f"{ew['peak_cell']}: {ew['max_degraded_pct']}% "
            f"[95% CI: {ew['max_ci_low']}-{ew['max_ci_high']}%] "
            f"({ew['observed_cells']}/{ew['total_cells']} cells, {ew['current_samples']} live){part_tag}"
        )
    else:
        gnss_val = f"Low civilian coverage ({ew['current_samples']} live samples across sub-cells; excluded)"

    rows = [
        ("airspace_east", "Eastern Flank Airspace", f"Public mil ADS-B ({air['provider']})", air_val, air["score"], air["fallback"]),
        ("ew_gnss", "GNSS / EW Interference", "Civilian ADS-B NACp < 8 (unique hex)", gnss_val, ew["score"], ew["fallback"] or ew.get("partial_fallback")),
    ]
    if "ua_alerts" in s:
        ua = s["ua_alerts"]
        ua_val = (
            f"Active oblasts: {ua['active_oblasts']} (air raids: {ua['air_raids']})"
            if not ua["fallback"] else "Upstream unavailable (excluded from composite)"
        )
        rows.append(("ua_alerts", "Ukraine Air Alerts", "alerts.in.ua active feed", ua_val, ua["score"], ua["fallback"]))
    return rows


def context_rows(ctx):
    eq = ctx["seismic"]
    sw = ctx["space_weather"]
    eq_val = "Upstream unavailable" if eq["fallback"] else f"M4.5+ (24h): {eq['count_m45']} | Max: M{eq['max_mag']} ({eq['top_event']})"
    sw_val = "Upstream unavailable" if sw["fallback"] else f"Kp: {sw['kp_index']} | NOAA R{sw['r_scale']} S{sw['s_scale']} G{sw['g_scale']}"
    return [
        ("seismic", "Global Tectonic Activity", "USGS M4.5+ 24h GeoJSON", eq_val, eq["score"], eq["fallback"]),
        ("space_weather", "Space Weather", "NOAA SWPC Kp & R/S/G scales", sw_val, sw["score"], sw["fallback"]),
    ]


def append_history(data):
    s = data["sectors"]
    ctx = data["context"]
    air = s["airspace_east"]
    ew = s["ew_gnss"]
    eq = ctx["seismic"]
    sw = ctx["space_weather"]
    ua = s.get("ua_alerts")

    row = [
        data["timestamp"],
        HISTORY_SCHEMA_VERSION,
        "" if data["all_theater_fallback"] else data["composite_raw"],
        "+".join(data["active_weights"].keys()),
        "" if air["fallback"] or air["score"] is None else air["score"],
        "" if air["fallback"] else air["load"],
        "" if air["fallback"] else air["roles"]["isr"],
        "" if air["fallback"] else air["roles"]["tanker"],
        "" if air["fallback"] else air["roles"]["logistics"],
        "" if ew["fallback"] or ew["score"] is None else ew["score"],
        "" if ew["fallback"] or ew["max_degraded_pct"] is None else ew["max_degraded_pct"],
        "" if ew["fallback"] or ew["max_ci_low"] is None else ew["max_ci_low"],
        "" if eq["fallback"] else eq["count_m45"],
        "" if eq["fallback"] else eq["max_mag"],
        "" if sw["fallback"] else sw["kp_index"],
        "" if (ua is None or ua["fallback"] or ua["active_oblasts"] is None) else ua["active_oblasts"],
    ]

    # Migrate existing CSV in-place when columns are added so baseline history survives upgrades
    exists = os.path.exists(HISTORY_FILE) and os.path.getsize(HISTORY_FILE) > 0
    if exists:
        with open(HISTORY_FILE, "r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            header = reader.fieldnames
            old_rows = list(reader) if header and "timestamp" in header and header != HISTORY_HEADER else None

        if not header or "timestamp" not in header:
            backup = f"history_legacy_{utc_now().strftime('%Y%m%d_%H%M%S')}.csv"
            log("INFO", "HISTORY", f"rotating unrecognized {HISTORY_FILE} to {backup}")
            os.replace(HISTORY_FILE, backup)
            exists = False
        elif header != HISTORY_HEADER:
            backup = f"history_backup_{utc_now().strftime('%Y%m%d_%H%M%S')}.csv"
            shutil.copy2(HISTORY_FILE, backup)
            log("INFO", "HISTORY", f"migrating {HISTORY_FILE} header to {HISTORY_SCHEMA_VERSION} (backup: {backup})")
            directory = os.path.dirname(os.path.abspath(HISTORY_FILE)) or "."
            fd, tmp_path = tempfile.mkstemp(prefix=".history.", suffix=".tmp", dir=directory)
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
                    writer = csv.DictWriter(
                        f, fieldnames=HISTORY_HEADER, restval="", extrasaction="ignore"
                    )
                    writer.writeheader()
                    writer.writerows(old_rows)
                    f.flush()
                    os.fsync(f.fileno())
                os.chmod(tmp_path, 0o644)
                os.replace(tmp_path, HISTORY_FILE)
            except Exception:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
                raise

    with open(HISTORY_FILE, "a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if not exists:
            writer.writerow(HISTORY_HEADER)
        writer.writerow(row)
        f.flush()
        os.fsync(f.fileno())


def render_text(data, t_rows, c_rows):
    q = data["data_quality"]
    tr = data["transition"]
    th = tr.get("elevated_thresholds", {})
    mode_tag = f" [single-sector {th.get('enter', 45):g}/{th.get('stay', 36):g}]" if th.get("single_sector") else ""
    lines = [
        "",
        "=" * 74,
        f" EARTH WATCH OBSERVATORY // EASTERN FLANK & PLANETARY CONTEXT // v{data['version']}",
        f" {data['timestamp']} // {data['run_status']} // VALID UNTIL {data['valid_until']}",
        "=" * 74,
        "",
        " SCOPE  : Experimental OSINT & planetary telemetry observer.",
        " NOTICE : Measures public transponder, seismic, solar & optional alert feeds.",
        "          Covert/transponder-off operations are invisible by design.",
        "",
        f" THEATER STATUS : {data['status']} [Index: {data['composite_score']}/100 | Raw: {data['composite_raw']} | Confirmed: {data['confirmed_raw']} | Smoothed: {data['smoothed_raw']}]{mode_tag}",
        f" DATA QUALITY   : {q['status']} [{q['score']}/100]",
        f" SUMMARY        : {data['desc']}",
    ]
    if tr.get("capped_cold_start"):
        lines.append(" COLD START     : Capped at ELEVATED until a second run confirms higher severity")
    if tr.get("frozen_on_low_coverage"):
        lines.append(f" HOLD           : Low GNSS coverage freeze ({tr['low_cov_freeze_runs']}/{MAX_LOW_COV_FREEZE_RUNS} runs)")
    elif tr.get("recovering"):
        unc = " [uncertain: low GNSS coverage]" if tr.get("uncertain_recovery") else ""
        lines.append(f" HYSTERESIS     : Recovery pending ({tr['confirmed_runs']}/{tr['required_runs']} confirmations toward {tr['recovery_target']}){unc}")
    elif tr.get("uncertain_recovery"):
        lines.append(" HYSTERESIS     : Step-down completed under prolonged low GNSS coverage (uncertain)")
    lines += ["", " --- THEATER SECTORS (IN COMPOSITE) ---"]
    for i, (key, title, feed, val, score, fb) in enumerate(t_rows, 1):
        tag = " [fallback]" if fb else ""
        score_txt = "  n/a" if score is None else f"{score:>3}/100"
        lines.append(f" [{i}] {title:<24}: {score_txt} | {val}{tag}")
    lines += ["", " --- PLANETARY CONTEXT (EXCLUDED FROM THEATER INDEX) ---"]
    for i, (key, title, feed, val, score, fb) in enumerate(c_rows, 1):
        tag = " [fallback]" if fb else ""
        score_txt = "  n/a" if score is None else f"{score:>3}/100"
        lines.append(f" [{i}] {title:<24}: {score_txt} | {val}{tag}")
    notable = data["sectors"]["airspace_east"]["notable"]
    if notable:
        lines += ["", f" NOTABLE ISR/TANKER TRACKS: {', '.join(notable)}"]
    lines += [
        "",
        " ATTRIBUTION: ADS-B data via https://adsb.lol (ODbL 1.0) & https://adsb.fi (non-commercial); USGS; NOAA SWPC.",
        f" API  : curl -sL {BASE_URL}/earth.json",
        f" REPO : {REPO_URL}",
        "=" * 74,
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
        .table-container { width: 100%; overflow-x: auto; border: 1px solid #1a202c; border-radius: 4px; margin-bottom: 1.5rem; }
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


def render_table_rows(rows):
    esc = html_lib.escape
    return "".join(
        f"""
                <tr>
                    <td><strong>{i}. {esc(title)}</strong></td>
                    <td>{esc(feed)}</td>
                    <td>{esc(val)}{'<span class="tag-fallback">[fallback]</span>' if fb else ''}</td>
                    <td><span class="score-pill">{'n/a' if pscore is None else f'{pscore}/100'}</span></td>
                </tr>"""
        for i, (key, title, feed, val, pscore, fb) in enumerate(rows, 1)
    )


def render_favicon_href(color):
    """Build a status-colored radar/earth SVG data URI for the browser tab."""
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
        f'<rect width="64" height="64" rx="14" fill="#090b0e"/>'
        f'<circle cx="32" cy="32" r="22" fill="none" stroke="{color}" stroke-width="5" stroke-opacity="0.45"/>'
        f'<circle cx="32" cy="32" r="12" fill="none" stroke="{color}" stroke-width="4.5"/>'
        f'<circle cx="32" cy="32" r="5" fill="{color}"/>'
        f'</svg>'
    )
    return "data:image/svg+xml," + urllib.parse.quote(svg, safe="")


def render_html(data, t_rows, c_rows):
    esc = html_lib.escape
    q = data["data_quality"]
    tr = data["transition"]
    th = tr.get("elevated_thresholds", {})
    score = data["composite_score"]
    css = HTML_CSS.replace("__COLOR__", data["color"])
    quality_class = "q-" + q["status"].lower()
    degraded = f" // degraded: {esc(', '.join(q['degraded_feeds']))}" if q["degraded_feeds"] else ""
    omw_link = f' &nbsp;|&nbsp; <a href="{esc(OMW_URL)}" target="_blank" rel="noopener">[Market Weather]</a>' if OMW_URL else ""

    notes_lines = []
    if th.get("single_sector"):
        notes_lines.append(f'Single-sector mode active (ELEVATED thresholds shifted to {th.get("enter", 45):g}/{th.get("stay", 36):g})')
    if tr.get("capped_cold_start"):
        notes_lines.append("Cold start: status capped at ELEVATED until a second run confirms higher severity")
    if tr.get("frozen_on_low_coverage"):
        notes_lines.append(f'Hold: low GNSS coverage ({tr["low_cov_freeze_runs"]}/{MAX_LOW_COV_FREEZE_RUNS} runs)')
    elif tr.get("recovering"):
        unc = " · uncertain (low GNSS)" if tr.get("uncertain_recovery") else ""
        notes_lines.append(f'Hysteresis: recovery pending ({tr["confirmed_runs"]}/{tr["required_runs"]} runs toward {esc(tr["recovery_target"])}{unc})')
    elif tr.get("uncertain_recovery"):
        notes_lines.append("Step-down completed under prolonged low GNSS coverage (uncertain)")
    hyst_line = "".join(f'<div class="badge-sub" style="margin-top:0.35rem;">{line}</div>' for line in notes_lines)

    notable = data["sectors"]["airspace_east"]["notable"]
    notable_html = (
        f'<div class="badge-sub" style="margin-bottom:1.5rem;">Notable ISR / Tanker tracks observed: {esc(", ".join(notable))}</div>'
        if notable else ""
    )
    svg_html = render_sector_svg(data["sectors"])

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Earth Watch ({score}/100)</title>
    <link rel="icon" type="image/svg+xml" href="{render_favicon_href(data['color'])}">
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
        <div class="status-title">{esc(data['status'])} (THEATER INDEX: {score}/100)</div>
        <div class="status-desc">{esc(data['desc'])}</div>
        <div class="badge-sub" style="margin-top:0.4rem;">Raw: {data['composite_raw']} · Confirmed: {data['confirmed_raw']} · 3-run smoothed: {data['smoothed_raw']}</div>
        {hyst_line}
        <div class="quality {quality_class}">DATA QUALITY: {esc(q['status'])} ({q['score']}/100){degraded}</div>
    </div>

    {svg_html}

    <h3>THEATER SECTORS (IN COMPOSITE INDEX)</h3>
    <div class="table-container">
        <table class="table">
            <thead>
                <tr><th>Sector</th><th>Public Telemetry Source</th><th>Live Observation</th><th>Activity Index</th></tr>
            </thead>
            <tbody>{render_table_rows(t_rows)}
            </tbody>
        </table>
    </div>
    {notable_html}

    <h3>PLANETARY CONTEXT (EXCLUDED FROM THEATER INDEX)</h3>
    <div class="table-container">
        <table class="table">
            <thead>
                <tr><th>Context Feed</th><th>Source</th><th>Live Observation</th><th>Context Score</th></tr>
            </thead>
            <tbody>{render_table_rows(c_rows)}
            </tbody>
        </table>
    </div>

    <div class="footer">
        Open planetary telemetry built with Python stdlib, GitHub Actions and Cloudflare Workers.<br>
        ATTRIBUTION: ADS-B data via <a href="https://adsb.lol" target="_blank" rel="noopener">adsb.lol</a> (ODbL 1.0) and <a href="https://adsb.fi" target="_blank" rel="noopener">adsb.fi</a> (non-commercial); Seismic GeoJSON from USGS; Space Weather from NOAA SWPC.<br>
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


def export_files(data, state_payload):
    t_rows = sector_rows(data["sectors"])
    c_rows = context_rows(data["context"])
    outputs = {
        "earth.txt": render_text(data, t_rows, c_rows),
        "badge.svg": render_badge(data),
        "index.html": render_html(data, t_rows, c_rows),
        "earth.json": json.dumps(data, indent=2, ensure_ascii=False),
        STATE_FILE: json.dumps(state_payload, indent=2, ensure_ascii=False),
    }
    for name in ("earth.txt", "badge.svg", "index.html", "earth.json", STATE_FILE):
        atomic_write(name, outputs[name])
    try:
        append_history(data)
    except Exception as exc:
        log("ERROR", "HISTORY", f"could not append to {HISTORY_FILE}: {type(exc).__name__}: {exc}")


if __name__ == "__main__":
    log("INFO", "ENGINE", f"Running Earth Watch Observatory v{VERSION}")
    snapshot, state = calculate_earth_watch()
    export_files(snapshot, state)
    log("INFO", "ENGINE", f"Complete: {snapshot['composite_score']}/100 -> {snapshot['status']}")
