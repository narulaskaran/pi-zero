#!/usr/bin/env python3
"""
Home Edit - shared-home weather and reminder board
"""

import io
import hashlib
import json
import logging
import threading
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from flask import Flask, send_file, request, jsonify
from PIL import Image, ImageDraw
import home_edit
from config_loader import load_yaml_config

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(name)s: %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)
logger = logging.getLogger(__name__)

try:
    from shared_presence_state import SharedPresenceState
except ImportError:
    SharedPresenceState = None

try:
    import overlay_store
except ImportError:
    overlay_store = None

app = Flask(__name__)

# ============ CONFIG ============
SCRIPT_DIR = Path(__file__).parent.resolve()


def load_config():
    return load_yaml_config(SCRIPT_DIR / "config.yaml")


REFRESH_POLICY_VERSION = "shared-presence-30-90-90-v1"
REFRESH_HOME_SECONDS = 1800
REFRESH_AWAY_SECONDS = 5400
REFRESH_NIGHT_SECONDS = 5400
NEW_YORK = ZoneInfo("America/New_York")
DEFAULT_NIGHT_HOURS = {"start": 1, "end": 7}


def _night_hours(config):
    """Return valid configured night hours, or the safe 1am-7am defaults."""
    refresh_config = config.get("refresh_rate") if isinstance(config, dict) else None
    value = refresh_config.get("night_hours") if isinstance(refresh_config, dict) else None
    if not isinstance(value, dict):
        return dict(DEFAULT_NIGHT_HOURS)
    start, end = value.get("start"), value.get("end")
    if (isinstance(start, bool) or isinstance(end, bool)
            or not isinstance(start, int) or not isinstance(end, int)
            or not 0 <= start <= 23 or not 0 <= end <= 23):
        return dict(DEFAULT_NIGHT_HOURS)
    return {"start": start, "end": end}


def _is_night(local_now, hours):
    start, end = hours["start"], hours["end"]
    if start == end:
        return False
    if start < end:
        return start <= local_now.hour < end
    return local_now.hour >= start or local_now.hour < end


def refresh_policy(now=None):
    """Return (seconds, reason, night_hours) using fresh shared presence only.

    Naive datetimes are interpreted as New York local time. Missing, stale, or
    unreadable shared state is unknown and conservatively uses the home rate;
    this reader never scans the network or invokes the legacy detector.
    """
    config = load_config()
    hours = _night_hours(config if isinstance(config, dict) else {})
    if now is None:
        local_now = datetime.now(NEW_YORK)
    elif now.tzinfo is None:
        local_now = now.replace(tzinfo=NEW_YORK)
    else:
        local_now = now.astimezone(NEW_YORK)

    if _is_night(local_now, hours):
        return REFRESH_NIGHT_SECONDS, "night", hours

    is_home = None
    try:
        if SharedPresenceState is not None:
            state_home, _timestamp, is_stale = SharedPresenceState.read_state()
            if not is_stale and isinstance(state_home, bool):
                is_home = state_home
    except Exception as exc:
        logger.warning("Shared presence unavailable; using conservative home refresh: %s", exc)

    if is_home is True:
        return REFRESH_HOME_SECONDS, "home", hours
    if is_home is False:
        return REFRESH_AWAY_SECONDS, "away", hours
    return REFRESH_HOME_SECONDS, "unknown", hours


def calculate_refresh_rate(now=None):
    """Return the effective refresh interval in seconds."""
    return refresh_policy(now)[0]


# ============ DATA ============
WEATHER_CACHE_TTL_SECONDS = 900
AIR_CACHE_TTL_SECONDS = 900
ERROR_CACHE_TTL_SECONDS = 60
CACHE_WARM_INTERVAL_SECONDS = 720  # Refresh every 12 min so 15-min caches stay warm between 30-min wakes

_weather_cache = {}
_weather_lock = threading.Lock()
_air_cache = {}
_air_lock = threading.Lock()
_cache_warmer_started = False
_cache_warmer_lock = threading.Lock()


def _station_coords(config=None):
    """Return configured (lat, lon) for the primary station with NYC fallback."""
    if config is None:
        config = load_config()
    if not isinstance(config, dict):
        config = {}
    station = (config.get("stations") or config.get("stops") or [{}])[0]
    return station.get("lat", 40.78), station.get("lon", -73.97)


def _cached_fetch(
    cache,
    lock,
    key,
    fetcher,
    ttl_seconds,
    error_ttl_seconds=ERROR_CACHE_TTL_SECONDS,
    force=False,
):
    """Thread-safe TTL cache for upstream HTTP fetches; short-caches failures.

    Network I/O runs outside ``lock`` so background cache refreshes never block
    incoming ``/display.bmp`` requests. When ``force=True``, a failed refresh
    preserves an existing non-None cached value instead of blanking the display.
    """
    with lock:
        now = time.monotonic()
        item = cache.get(key)
        if not force and item and now - item[0] < item[2]:
            return item[1]
    try:
        value = fetcher()
        with lock:
            cache[key] = (time.monotonic(), value, ttl_seconds)
        return value
    except (requests.RequestException, OSError, ValueError):
        with lock:
            existing = cache.get(key)
            if force and existing and existing[1] is not None:
                return existing[1]
            cache[key] = (time.monotonic(), None, error_ttl_seconds)
        return None


def get_weather(lat, lon, force=False):
    """Open-Meteo weather forecast. Cached for 15 minutes."""
    def _fetch():
        url = "https://api.open-meteo.com/v1/forecast"
        params = {
            "latitude": lat,
            "longitude": lon,
            "current": ["temperature_2m", "apparent_temperature", "weather_code"],
            "daily": ["weather_code", "temperature_2m_max", "temperature_2m_min", "precipitation_probability_max", "sunrise", "sunset"],
            "temperature_unit": "fahrenheit",
            "timezone": "auto",
            "forecast_days": 8,
        }
        r = requests.get(url, params=params, timeout=5)
        r.raise_for_status()
        return r.json()

    return _cached_fetch(
        _weather_cache, _weather_lock, (lat, lon), _fetch, WEATHER_CACHE_TTL_SECONDS, force=force
    )


# ============ DRAWING HELPERS ============
def get_air_quality(lat, lon, force=False):
    """Modeled US AQI. Cache for 15 minutes; never label an old failed reading current."""
    def _fetch():
        response = requests.get(
            "https://air-quality-api.open-meteo.com/v1/air-quality",
            params={"latitude": lat, "longitude": lon, "current": "us_aqi"},
            timeout=5,
        )
        response.raise_for_status()
        return response.json().get("current", {}).get("us_aqi")

    return _cached_fetch(
        _air_cache, _air_lock, (lat, lon), _fetch, AIR_CACHE_TTL_SECONDS, force=force
    )


def refresh_upstream_caches():
    """Proactively refresh weather + AQI caches off the HTTP request path."""
    lat, lon = _station_coords()
    get_weather(lat, lon, force=True)
    get_air_quality(lat, lon, force=True)


def start_cache_warmer(interval_seconds=CACHE_WARM_INTERVAL_SECONDS):
    """Start a single daemon thread that keeps weather & AQI caches warm."""
    global _cache_warmer_started
    with _cache_warmer_lock:
        if _cache_warmer_started:
            return
        _cache_warmer_started = True

    def _loop():
        while True:
            try:
                refresh_upstream_caches()
            except Exception as exc:
                logger.warning(f"Background cache refresh failed: {exc}")
            time.sleep(interval_seconds)

    thread = threading.Thread(target=_loop, name="upstream-cache-warmer", daemon=True)
    thread.start()


def draw_overlay(img, draw, overlay):
    """Editorial overlay treatment; store/expiry/priority behavior remains unchanged."""
    image_path = overlay_store.get_image(overlay["id"]) if overlay.get("has_image") else None
    home_edit.draw_overlay(img, overlay, image_path)


RENDERER_VERSION = "field-notes-2-weekday-art"


def _prepare_display_data(now=None, weather=None):
    """Fetch weather, AQI, and one active-overlay snapshot for rendering and ETag checks."""
    now = now or datetime.now(home_edit.art_catalog.TIMEZONE)
    lat, lon = _station_coords()
    if weather is None:
        weather = get_weather(lat, lon)
    aqi = get_air_quality(lat, lon)
    try:
        active = overlay_store.active() if overlay_store is not None else []
        active.sort(key=lambda o: (o.get("priority", 0), o.get("created_at", "")), reverse=True)
        fullscreen = next((o for o in active if o.get("slot") == "fullscreen"), None)
        reminders = [o for o in active if o.get("slot") in ("sidebar", "banner")]
        records = [fullscreen] if fullscreen else reminders
        for record in records:
            if record.get("has_image"):
                record["_image_path"] = overlay_store.get_image(record["id"])
    except Exception as exc:
        logger.error(f"Overlay lookup failed, showing base dashboard: {exc}")
        fullscreen, reminders = None, []
    return now, weather, aqi, fullscreen, reminders


def _render_display_data(now, weather, aqi, fullscreen, reminders, battery_percent=None):
    """Render prepared dashboard inputs into an 800x480 grayscale PIL image."""
    if fullscreen:
        img = home_edit.render(now, weather, aqi, battery_percent)
        draw_overlay(img, ImageDraw.Draw(img), fullscreen)
        return img
    return home_edit.render(now, weather, aqi, battery_percent, reminders=reminders)


def _overlay_image_sig(record):
    path = record.get("_image_path")
    if not path:
        return None
    try:
        st = Path(path).stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return str(path)


def _battery_etag_bucket(battery_percent):
    """Bucket battery into 5% steps above 10% so 1% jitter does not force e-ink redraws."""
    if battery_percent is None:
        return None
    if battery_percent <= 10:
        return battery_percent
    return (battery_percent // 5) * 5


def _compute_display_etag(now, weather, aqi, fullscreen, reminders, battery_percent=None):
    """Compute a content-based ETag excluding the UPDATED clock."""
    local_now = home_edit.art_catalog.local_day(now)
    current = (weather or {}).get("current", {})
    day_idx = home_edit.forecast_index(weather, local_now)
    try:
        art_sha = home_edit.art_catalog.artwork_for(local_now).get("sha256")
    except (OSError, ValueError, KeyError):
        art_sha = "fallback"

    if fullscreen:
        overlay_sig = [("fullscreen", fullscreen.get("id"), fullscreen.get("title"),
                        fullscreen.get("text"), _overlay_image_sig(fullscreen))]
    else:
        overlay_sig = [
            (r.get("id"), r.get("slot"), r.get("priority"), r.get("title"),
             r.get("text"), _overlay_image_sig(r))
            for r in reminders
        ]

    payload = {
        "v": RENDERER_VERSION,
        "render": "mono-ft-v1",
        "date": local_now.date().isoformat(),
        "art": art_sha,
        "temp": home_edit._degree(current.get("temperature_2m")),
        "code": current.get("weather_code"),
        "feels": home_edit._degree(current.get("apparent_temperature")),
        "hi": home_edit._degree(home_edit._daily(weather, "temperature_2m_max", day_idx)),
        "lo": home_edit._degree(home_edit._daily(weather, "temperature_2m_min", day_idx)),
        "rain": home_edit._number(home_edit._daily(weather, "precipitation_probability_max", day_idx)),
        "aqi": home_edit._number(aqi),
        "bat": _battery_etag_bucket(battery_percent),
        "overlays": overlay_sig,
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:16]
    return f'"{digest}"'


def _etag_matches(if_none_match, etag):
    """Return True if an HTTP If-None-Match header matches etag."""
    if not if_none_match:
        return False
    for token in if_none_match.split(","):
        candidate = token.strip()
        if candidate.startswith("W/"):
            candidate = candidate[2:].strip()
        if candidate == "*" or candidate == etag:
            return True
    return False


def _refresh_minutes_safe():
    """Return effective refresh interval in minutes, falling back to 30 on error."""
    try:
        return max(1, calculate_refresh_rate() // 60)
    except Exception as e:
        logger.error(f"Error calculating refresh rate: {e}")
        return 30


def generate_image(battery_percent=None, now=None, weather=None, subway=None, refresh_seconds=None):
    """Render Field Notes with one active-overlay snapshot and no transit fetch."""
    now, weather, aqi, fullscreen, reminders = _prepare_display_data(now=now, weather=weather)
    return _render_display_data(now, weather, aqi, fullscreen, reminders, battery_percent=battery_percent)


@app.route("/refresh-rate")
def get_refresh_rate():
    """Return the current refresh rate in minutes as JSON.

    The Arduino firmware expects {"refresh_minutes": N} where N is the
    number of minutes to sleep between display updates. The internal
    calculate_refresh_rate() returns seconds, so we convert here.
    """
    try:
        refresh_seconds = calculate_refresh_rate()
        refresh_minutes = max(1, refresh_seconds // 60)
        logger.debug(f"Returning refresh_minutes={refresh_minutes} to Arduino")
        return jsonify({"refresh_minutes": refresh_minutes})
    except Exception as e:
        # On error, return a safe default (30 minutes)
        logger.error(f"Error in get_refresh_rate: {e}")
        return jsonify({"refresh_minutes": 30, "error": str(e)}), 500


@app.route("/status")
def get_status():
    """Debug endpoint showing current presence detection state."""
    try:
        config = load_config()
        if not isinstance(config, dict):
            config = {}

        status = {
            "timestamp": datetime.now().isoformat(),
            "architecture": "shared_state_file",
            "note": "Presence detection handled by Waveshare display (every 45s)",
            "overlay_api": overlay_store is not None,
            "layout": "home_edit",
            "renderer_version": RENDERER_VERSION,
            "renderer_sha256": hashlib.sha256(Path(home_edit.__file__).read_bytes()).hexdigest(),
            "active_overlays": len(overlay_store.active()) if overlay_store else 0,
        }

        try:
            status['artwork'] = home_edit.art_catalog.status(datetime.now(home_edit.art_catalog.TIMEZONE))
            status['art_module_sha256'] = hashlib.sha256(Path(home_edit.art_catalog.__file__).read_bytes()).hexdigest()
        except (OSError, ValueError, KeyError) as exc:
            status['artwork'] = {'error': str(exc), 'fallback': 'The Rhinoceros'}

        # Get shared state info
        if SharedPresenceState is not None:
            shared_state_info = SharedPresenceState.get_state_info()
            status["shared_state"] = shared_state_info

            # Get current presence from shared state
            is_home, timestamp, is_stale = SharedPresenceState.read_state()
            if is_home is not None:
                status["is_home"] = is_home
                status["is_home_source"] = "shared_state" if not is_stale else "shared_state_stale"
        else:
            status["shared_state"] = {"error": "SharedPresenceState module not available"}

        refresh_seconds, policy_reason, night_hours = refresh_policy()
        status["current_refresh_seconds"] = refresh_seconds
        status["current_refresh_minutes"] = refresh_seconds // 60
        status["refresh_policy_version"] = REFRESH_POLICY_VERSION
        status["refresh_policy_reason"] = policy_reason
        status["refresh_policy_timezone"] = "America/New_York"
        status["refresh_policy_night_hours"] = night_hours
        status["server_sha256"] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        intervals = {
            "fast": REFRESH_HOME_SECONDS,
            "slow": REFRESH_AWAY_SECONDS,
            "night": REFRESH_NIGHT_SECONDS,
        }
        status["effective_intervals"] = intervals
        status["configured_intervals"] = intervals
        staged = _staged_firmware()
        status["staged_firmware"] = (
            {"version": staged["version"], "md5": staged["md5"], "size": staged["size"]}
            if staged else None
        )

        return jsonify(status)
    except Exception as e:
        logger.error(f"Error in get_status: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/overlays", methods=["GET"])
def list_overlays():
    """List unexpired overlays. ?active=1 filters to currently-rendering ones."""
    if overlay_store is None:
        return jsonify({"error": "overlay_store module not available"}), 500
    if request.args.get("active"):
        return jsonify({"overlays": overlay_store.active()})
    return jsonify({"overlays": overlay_store.list_all()})


@app.route("/overlay", methods=["POST"])
def create_overlay():
    """Push an overlay card to the display.

    JSON body:
      slot: "banner" (footer strip) | "sidebar" (right column) |
            "fullscreen" (whole body, header stays) — default "banner"
      title: short heading (optional)
      text: body text, word-wrapped (optional)
      image_b64: base64 PNG/JPEG, rendered dithered 1-bit (optional)
      ttl_seconds: lifetime, default 3600, capped at 7 days
      expires_at / starts_at: ISO timestamps (alternative to ttl)
      priority: int, higher wins when a slot has multiple overlays
      id: optional stable id — re-posting the same id replaces the overlay

    At least one of title/text/image_b64 is required. The e-ink display
    picks the change up on its next scheduled 30-minute poll.
    """
    if overlay_store is None:
        return jsonify({"error": "overlay_store module not available"}), 500
    try:
        payload = request.get_json(force=True, silent=False)
    except Exception:
        return jsonify({"error": "body must be valid JSON"}), 400
    try:
        overlay = overlay_store.add(payload)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    logger.info(f"Overlay added: {overlay['id']} slot={overlay['slot']} expires={overlay['expires_at']}")
    return jsonify(overlay), 201


@app.route("/overlay/<overlay_id>", methods=["DELETE"])
def delete_overlay(overlay_id):
    if overlay_store is None:
        return jsonify({"error": "overlay_store module not available"}), 500
    if overlay_store.remove(overlay_id):
        logger.info(f"Overlay removed: {overlay_id}")
        return jsonify({"deleted": overlay_id})
    return jsonify({"error": "not found"}), 404


@app.route("/overlays", methods=["DELETE"])
def clear_overlays():
    if overlay_store is None:
        return jsonify({"error": "overlay_store module not available"}), 500
    n = overlay_store.clear()
    logger.info(f"Overlays cleared: {n}")
    return jsonify({"cleared": n})


# ============ STAGED PULL-OTA FIRMWARE ============
FIRMWARE_DIR = Path(__file__).parent / "firmware"
_firmware_cache = {"sig": None, "data": None}
_firmware_lock = threading.Lock()


def _staged_firmware():
    """Return metadata for a staged reTerminal pull-OTA binary, or None."""
    meta_path = FIRMWARE_DIR / "metadata.json"
    bin_path = FIRMWARE_DIR / "reterminal.bin"
    try:
        meta_st = meta_path.stat()
        bin_st = bin_path.stat()
    except OSError:
        return None

    sig = (str(FIRMWARE_DIR), meta_st.st_mtime_ns, bin_st.st_mtime_ns, bin_st.st_size)
    with _firmware_lock:
        if _firmware_cache["sig"] == sig:
            return _firmware_cache["data"]

    try:
        meta = json.loads(meta_path.read_text())
        version = str(meta.get("version", "")).strip()
        if not version or len(version) > 47 or bin_st.st_size < 65536:
            data = None
        else:
            actual_md5 = hashlib.md5(bin_path.read_bytes()).hexdigest()
            expected_md5 = str(meta.get("md5", "")).strip().lower()
            if expected_md5 and expected_md5 != actual_md5:
                logger.warning("Staged firmware MD5 mismatch; ignoring staged binary")
                data = None
            else:
                data = {
                    "version": version,
                    "md5": actual_md5,
                    "size": bin_st.st_size,
                    "path": bin_path,
                }
    except (OSError, ValueError, TypeError) as exc:
        logger.warning(f"Ignoring invalid staged firmware metadata: {exc}")
        data = None

    with _firmware_lock:
        _firmware_cache["sig"] = sig
        _firmware_cache["data"] = data
    return data


def _staged_firmware_headers(device_fw):
    """Return pull-OTA response headers only when a newer/different build is staged."""
    if not device_fw:
        return {}
    staged = _staged_firmware()
    if not staged or staged["version"] == device_fw.strip():
        return {}
    return {
        "X-Firmware-Version": staged["version"],
        "X-Firmware-MD5": staged["md5"],
    }


@app.route("/firmware.bin")
def serve_firmware_bin():
    """Serve staged reTerminal ESP32-S3 pull-OTA firmware image."""
    staged = _staged_firmware()
    if not staged:
        return jsonify({"error": "no staged firmware"}), 404
    response = send_file(staged["path"], mimetype="application/octet-stream")
    response.headers["X-Firmware-Version"] = staged["version"]
    response.headers["X-Firmware-MD5"] = staged["md5"]
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/display.bmp")
def serve_bmp():
    # Get optional battery parameter (0-100)
    battery_param = request.args.get("battery", type=int)

    # Validate battery parameter
    if battery_param is not None:
        if not (0 <= battery_param <= 100):
            battery_param = None  # Invalid value, ignore it

    now, weather, aqi, fullscreen, reminders = _prepare_display_data()
    etag = _compute_display_etag(now, weather, aqi, fullscreen, reminders, battery_percent=battery_param)
    refresh_minutes = _refresh_minutes_safe()
    common_headers = {
        "ETag": etag,
        "X-Refresh-Minutes": str(refresh_minutes),
        "Cache-Control": "no-cache",
    }
    common_headers.update(_staged_firmware_headers(request.args.get("fw")))

    if _etag_matches(request.headers.get("If-None-Match"), etag):
        return "", 304, common_headers

    img = _render_display_data(now, weather, aqi, fullscreen, reminders, battery_percent=battery_param)

    # Convert to 1-bit B&W (~48KB) without whole-canvas dithering: text uses
    # FreeType 1-bit monochrome rasterization, weekday art is pre-binarized in
    # art_catalog, and overlay images are dithered in isolation in home_edit.
    img = img.convert("1", dither=Image.Dither.NONE)

    b = io.BytesIO()
    img.save(b, "BMP")
    b.seek(0)
    response = send_file(b, mimetype="image/bmp")
    for k, v in common_headers.items():
        response.headers[k] = v
    return response


@app.route("/display.png")
def serve_png():
    img = generate_image()
    if request.args.get("mono", "").lower() in ("1", "true", "yes"):
        img = img.convert("1", dither=Image.Dither.NONE)
    b = io.BytesIO()
    img.save(b, "PNG")
    b.seek(0)
    return send_file(b, mimetype="image/png")


if __name__ == "__main__":
    # Load server config from config.yaml
    config = load_config()
    server_config = config.get("server", {})
    host = server_config.get("host", "0.0.0.0")
    port = server_config.get("port", 5000)

    logger.info("Presence detection handled by Waveshare display (shared state file)")
    logger.info(f"Starting background weather/AQI cache warmer (every {CACHE_WARM_INTERVAL_SECONDS}s)")
    start_cache_warmer()
    logger.info(f"Starting Flask server on {host}:{port}")
    app.run(host=host, port=port)
