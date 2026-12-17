"""
SkyGuide Weather Agent - console application for Windows, macOS and Linux.

Weather:  Open-Meteo (no API key)
Advice:   Groq LLM API
Email:    Gmail SMTP

Install:  py -m pip install requests
Run:      py weather_agent.py

Credentials are never written in this file. Menu option 4 saves them to a
".env" file next to this script. Do not share that file.
"""

import ctypes
import getpass
import hashlib
import html
import json
import logging
import os
import re
import smtplib
import ssl
import sys
import threading
import time
import webbrowser
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr
from pathlib import Path

try:
    import requests
except ImportError:
    sys.exit("The 'requests' package is missing. Run:  py -m pip install requests")

# ---------------------------------------------------------------------------
# LOCATION: edit these to the exact spot where you are staying.
# In Google Maps, right-click the spot to copy its latitude and longitude.
# The values below are Coimbatore city centre.
# ---------------------------------------------------------------------------
LOCATION_NAME = "Coimbatore, Tamil Nadu, India (city centre)"
LATITUDE = 11.0168
LONGITUDE = 76.9558

APP_NAME = "SkyGuide Weather Agent"
IST = timezone(timedelta(hours=5, minutes=30), "IST")  # India has no daylight saving
DEFAULT_TIME = "07:30"
DEFAULT_MODEL = "openai/gpt-oss-120b"
GRACE_MINUTES = 15      # a slot missed by less than this is still sent
MAX_ATTEMPTS = 3        # attempts per scheduled slot
RETRY_SECONDS = 120

BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"
LOG_FILE = BASE_DIR / "weather_agent.log"
SENT_DIR = BASE_DIR / "sent_records"
PREVIEW_FILE = BASE_DIR / "email_preview.html"

FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
GROQ_BASE = "https://api.groq.com/openai/v1"
SMTP_HOST, SMTP_PORT = "smtp.gmail.com", 465

WEATHER_CODES = {
    0: "Clear sky", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Fog", 48: "Freezing fog", 51: "Light drizzle", 53: "Drizzle",
    55: "Heavy drizzle", 56: "Freezing drizzle", 57: "Heavy freezing drizzle",
    61: "Light rain", 63: "Rain", 65: "Heavy rain", 66: "Freezing rain",
    67: "Heavy freezing rain", 71: "Light snow", 73: "Snow", 75: "Heavy snow",
    77: "Snow grains", 80: "Light rain showers", 81: "Rain showers",
    82: "Violent rain showers", 85: "Snow showers", 86: "Heavy snow showers",
    95: "Thunderstorm", 96: "Thunderstorm with hail",
    99: "Thunderstorm with heavy hail",
}

log = logging.getLogger("skyguide")


class AgentError(Exception):
    """An error with a message that is safe to show to the user."""


class NotSent(Exception):
    """The connection was lost before this receiver's email was attempted."""


# ---------------------------------------------------------------- settings ---

SETTING_KEYS = ("YOUR_NAME", "GMAIL_ADDRESS", "GMAIL_APP_PASSWORD",
                "RECEIVER_EMAILS", "GROQ_API_KEY", "GROQ_MODEL")


def load_settings(path=None):
    """Read KEY=VALUE lines from .env; real environment variables win."""
    path = path or ENV_FILE
    values = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip().strip('"').strip("'")
    for key in SETTING_KEYS:
        if os.environ.get(key):
            values[key] = os.environ[key]
    return values


def save_settings(values, path=None):
    path = path or ENV_FILE
    lines = ["# SkyGuide private settings. Do not share or upload this file."]
    lines += [f"{k}={values.get(k, '')}" for k in SETTING_KEYS]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def valid_email(address):
    return bool(re.fullmatch(r"[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+", address))


def receivers(settings):
    items = re.split(r"[,;]", settings.get("RECEIVER_EMAILS", ""))
    unique = []
    for item in (i.strip() for i in items):
        if valid_email(item) and item.lower() not in [u.lower() for u in unique]:
            unique.append(item)
    return unique


def missing_email_settings(settings):
    missing = []
    if not valid_email(settings.get("GMAIL_ADDRESS", "")):
        missing.append("sender Gmail address (menu 4)")
    if not settings.get("GMAIL_APP_PASSWORD"):
        missing.append("Gmail App Password (menu 4)")
    if not receivers(settings):
        missing.append("at least one receiver (menu 5)")
    return missing


# ---------------------------------------------------------------- location ---

def parse_coordinates(lat_text, lon_text):
    try:
        lat, lon = float(lat_text), float(lon_text)
    except ValueError:
        raise AgentError("Latitude and longitude must be numbers, such as 11.0168 and 76.9558.")
    if not -90 <= lat <= 90:
        raise AgentError("Latitude must be between -90 and 90.")
    if not -180 <= lon <= 180:
        raise AgentError("Longitude must be between -180 and 180.")
    return lat, lon


def get_json(url, params):
    """GET with three attempts for temporary failures."""
    for attempt in range(3):
        try:
            response = requests.get(url, params=params, timeout=20)
            if response.status_code < 500 and response.status_code != 429:
                if response.status_code != 200:
                    raise AgentError(f"The weather service rejected the request (HTTP {response.status_code}).")
                return response.json()
            problem = f"HTTP {response.status_code}"
        except requests.RequestException as error:
            problem = type(error).__name__
        except ValueError:
            problem = "unreadable response"
        if attempt < 2:
            time.sleep(2 * (attempt + 1))
    raise AgentError(f"Could not reach the weather service ({problem}). Check your internet connection.")


def search_places(name):
    data = get_json(GEOCODE_URL, {"name": name, "count": 5, "language": "en"})
    places = []
    for item in data.get("results") or []:
        label = ", ".join(p for p in (item.get("name"), item.get("admin1"), item.get("country")) if p)
        places.append({"name": label, "lat": item["latitude"], "lon": item["longitude"]})
    return places


# ----------------------------------------------------------------- weather ---

def condition(code):
    return WEATHER_CODES.get(code, "Not available")


def fetch_weather(location, now=None):
    params = {
        "latitude": location["lat"],
        "longitude": location["lon"],
        "current": "temperature_2m,apparent_temperature,relative_humidity_2m,"
                   "precipitation,weather_code,wind_speed_10m,wind_gusts_10m",
        "hourly": "temperature_2m,precipitation_probability,weather_code,wind_speed_10m",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,"
                 "precipitation_probability_max,sunrise,sunset,uv_index_max",
        "timezone": "auto",
        "forecast_days": 3,
    }
    return parse_weather(get_json(FORECAST_URL, params), location, now)


def parse_weather(data, location, now=None):
    """Validate the API response and reduce it to what the app needs."""
    try:
        current = data["current"]
        hourly, daily = data["hourly"], data["daily"]
        offset = timezone(timedelta(seconds=data["utc_offset_seconds"]))
        for field in ("temperature_2m", "weather_code", "wind_speed_10m"):
            if current.get(field) is None:
                raise KeyError(field)
        local_now = (now or datetime.now(timezone.utc)).astimezone(offset)
        this_hour = local_now.strftime("%Y-%m-%dT%H:00")

        def at(block, key, index):
            values = block.get(key) or []
            return values[index] if index < len(values) else None

        hours = []
        for i, stamp in enumerate(hourly["time"]):
            if stamp >= this_hour and len(hours) < 16:
                hours.append({
                    "time": stamp.replace("T", " "),
                    "temperature_c": at(hourly, "temperature_2m", i),
                    "rain_probability_percent": at(hourly, "precipitation_probability", i),
                    "condition": condition(at(hourly, "weather_code", i)),
                    "wind_kmh": at(hourly, "wind_speed_10m", i),
                })
        days = []
        for i, day in enumerate(daily["time"]):
            days.append({
                "date": day,
                "condition": condition(at(daily, "weather_code", i)),
                "max_c": at(daily, "temperature_2m_max", i),
                "min_c": at(daily, "temperature_2m_min", i),
                "rain_probability_percent": at(daily, "precipitation_probability_max", i),
                "sunrise": (at(daily, "sunrise", i) or "")[11:] or None,
                "sunset": (at(daily, "sunset", i) or "")[11:] or None,
                "uv_index_max": at(daily, "uv_index_max", i),
            })
        if not hours or not days:
            raise KeyError("forecast")
    except (KeyError, TypeError, AttributeError):
        raise AgentError("The weather response was incomplete, so no report was made. Please try again.")

    return {
        "location": location["name"],
        "latitude": location["lat"],
        "longitude": location["lon"],
        "local_time": local_now.strftime("%d %b %Y, %I:%M %p (UTC%z)"),
        "current": {
            "condition": condition(current["weather_code"]),
            "temperature_c": current["temperature_2m"],
            "feels_like_c": current.get("apparent_temperature"),
            "humidity_percent": current.get("relative_humidity_2m"),
            "rain_probability_percent": hours[0]["rain_probability_percent"],
            "precipitation_mm": current.get("precipitation"),
            "wind_kmh": current["wind_speed_10m"],
            "wind_gusts_kmh": current.get("wind_gusts_10m"),
        },
        "next_hours": hours,
        "daily": days,
    }


def show(value, unit=""):
    return "Not available" if value is None else f"{value}{unit}"


def summary_rows(weather):
    now, today = weather["current"], weather["daily"][0]
    return [
        ("Condition", now["condition"]),
        ("Temperature", show(now["temperature_c"], " C")),
        ("Feels like", show(now["feels_like_c"], " C")),
        ("Humidity", show(now["humidity_percent"], "%")),
        ("Rain chance this hour", show(now["rain_probability_percent"], "%")),
        ("Highest rain chance today", show(today["rain_probability_percent"], "%")),
        ("Wind", show(now["wind_kmh"], " km/h")),
        ("Wind gusts", show(now["wind_gusts_kmh"], " km/h")),
        ("Today's range", f"{show(today['min_c'], ' C')} to {show(today['max_c'], ' C')}"),
        ("Sunrise / Sunset", f"{show(today['sunrise'])} / {show(today['sunset'])}"),
        ("Highest UV index today", show(today["uv_index_max"])),
    ]


def forecast_lines(weather):
    return [f"{d['date']}: {d['condition']}, {show(d['min_c'], ' C')} to {show(d['max_c'], ' C')}, "
            f"rain chance {show(d['rain_probability_percent'], '%')}" for d in weather["daily"]]


# ------------------------------------------------------------------ advice ---

SYSTEM_PROMPT = """You are a travel weather advisor. Use ONLY the JSON weather data given.
Never invent conditions, forecasts, warnings, traffic or road information.
If something is missing, say it is not available. Times are local to the place.
Reply in plain text with exactly these seven lines, one or two short sentences each:
Going out: ...
Umbrella or raincoat: ...
Car or bike: ...
Outdoor activities: ...
Postpone plans: ...
Precautions: ...
Best time to travel: ...
The best time must be chosen from the hours listed in the data.
No emojis, no markdown, no extra lines."""


def clean_advice(text):
    text = re.sub(r"[*#`_]", "", text)
    text = re.sub("[\U0001F000-\U0001FAFF☀-➿️‍]", "", text)
    return "\n".join(line.strip() for line in text.splitlines() if line.strip())


def groq_request(method, path, key, **kwargs):
    try:
        response = requests.request(method, GROQ_BASE + path, timeout=60,
                                    headers={"Authorization": f"Bearer {key}"}, **kwargs)
    except requests.RequestException as error:
        raise AgentError(f"Could not reach Groq ({type(error).__name__}).")
    hints = {401: "The API key was not accepted.", 403: "This key may not use this model.",
             404: "The model was not found. Check GROQ_MODEL.",
             429: "The Groq rate limit was reached. Try again later."}
    if response.status_code != 200:
        hint = hints.get(response.status_code, "Check the model name and try again.")
        raise AgentError(f"Groq error (HTTP {response.status_code}). {hint}")
    try:
        return response.json()
    except ValueError:
        raise AgentError("Groq returned an unreadable response.")


def get_advice(weather, settings):
    key = settings.get("GROQ_API_KEY")
    if not key:
        raise AgentError("No Groq API key is set. Add it in menu 4.")
    model = settings.get("GROQ_MODEL") or DEFAULT_MODEL
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps(weather)},
        ],
        "temperature": 0.2,
        "max_completion_tokens": 2000,
    }
    if "gpt-oss" in model:
        body["reasoning_effort"] = "low"
        body["include_reasoning"] = False
    data = groq_request("POST", "/chat/completions", key, json=body)
    try:
        text = clean_advice(data["choices"][0]["message"]["content"] or "")
    except (KeyError, IndexError, TypeError):
        text = ""
    if not text:
        raise AgentError("Groq returned an empty answer.")
    return text


def build_report(location, settings):
    """Weather is required. Advice is optional: the report says so if it fails."""
    weather = fetch_weather(location)
    try:
        advice, note = get_advice(weather, settings), None
    except AgentError as error:
        advice, note = None, str(error)
        log.warning("Advice unavailable: %s", error)
    return {"weather": weather, "advice": advice, "note": note, "created": time.time()}


# ------------------------------------------------------------------- email ---

NO_ADVICE = "AI travel advice is not available for this report. Please judge from the weather details above."


def subject_for(report):
    w = report["weather"]
    place = w["location"].split(",")[0]
    return (f"Weather report for {place}: {w['current']['condition']}, "
            f"{w['current']['temperature_c']} C")


def advice_rows(report):
    if not report["advice"]:
        return [("Note", NO_ADVICE)]
    rows = []
    for line in report["advice"].splitlines():
        label, sep, value = line.partition(":")
        rows.append((label, value.strip()) if sep and len(label) < 30 else ("", line))
    return rows


def text_email(report, sender_name):
    w = report["weather"]
    lines = ["WEATHER AND TRAVEL REPORT", "",
             f"Location: {w['location']}",
             f"Coordinates: {w['latitude']}, {w['longitude']}",
             f"Report time: {w['local_time']}", "", "WEATHER SUMMARY"]
    lines += [f"  {label}: {value}" for label, value in summary_rows(w)]
    lines += ["", "FORECAST"] + [f"  {line}" for line in forecast_lines(w)]
    lines += ["", "TRAVEL GUIDANCE (AI generated)"]
    lines += [f"  {label}: {value}" if label else f"  {value}" for label, value in advice_rows(report)]
    lines += ["", "Regards,", sender_name or APP_NAME, "",
              "Weather data: Open-Meteo.com. Model estimates may differ from conditions on the ground."]
    return "\n".join(lines)


def html_email(report, sender_name):
    """Table-only layout with soft colours and dark readable text."""
    w, e = report["weather"], html.escape
    cell = "padding:7px 14px;border-bottom:1px solid #e6eaee;font-size:14px;vertical-align:top;"

    def heading(title):
        return (f'<tr><td colspan="2" style="padding:12px 14px;background:#e8eef3;'
                f'font-size:15px;font-weight:bold;">{e(title)}</td></tr>')

    def row(label, value):
        if not label:
            return f'<tr><td colspan="2" style="{cell}">{e(value)}</td></tr>'
        return (f'<tr><td width="34%" style="{cell}color:#55636f;">{e(label)}</td>'
                f'<td style="{cell}">{e(value)}</td></tr>')

    rows = [heading("Location"),
            row("Place", w["location"]),
            row("Coordinates", f"{w['latitude']}, {w['longitude']}"),
            row("Report time", w["local_time"]),
            heading("Weather summary")]
    rows += [row(*item) for item in summary_rows(w)]
    rows.append(heading("Forecast"))
    rows += [row("", line) for line in forecast_lines(w)]
    rows.append(heading("Travel guidance (AI generated)"))
    rows += [row(*item) for item in advice_rows(report)]
    footer = ('<tr><td colspan="2" style="padding:12px 14px;font-size:12px;color:#66727d;">'
              f'Regards,<br>{e(sender_name or APP_NAME)}<br><br>Weather data: Open-Meteo.com. '
              'Model estimates may differ from conditions on the ground.</td></tr>')
    return ('<!DOCTYPE html><html><head><meta charset="utf-8"></head>'
            '<body style="margin:0;padding:0;background:#f4f6f8;">'
            '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
            'style="background:#f4f6f8;font-family:Arial,Helvetica,sans-serif;color:#2f3b45;">'
            '<tr><td align="center" style="padding:20px 8px;">'
            '<table role="presentation" width="600" cellpadding="0" cellspacing="0" '
            'style="width:100%;max-width:600px;background:#ffffff;border:1px solid #dde3e8;">'
            '<tr><td colspan="2" style="padding:18px 14px;background:#d9e4ec;font-size:19px;'
            'font-weight:bold;">Weather and Travel Report</td></tr>'
            + "".join(rows) + footer +
            "</table></td></tr></table></body></html>")


def build_message(report, settings, recipient):
    name = settings.get("YOUR_NAME", "")
    message = EmailMessage()
    message["Subject"] = subject_for(report)
    message["From"] = formataddr((name or APP_NAME, settings["GMAIL_ADDRESS"]))
    message["To"] = recipient
    message.set_content(text_email(report, name))
    message.add_alternative(html_email(report, name), subtype="html")
    return message


def smtp_connect(settings):
    try:
        server = smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=30,
                                  context=ssl.create_default_context())
    except (OSError, smtplib.SMTPException) as error:
        raise AgentError(f"Could not connect to Gmail ({type(error).__name__}). "
                         "Check your internet connection, firewall or antivirus.")
    try:
        server.login(settings["GMAIL_ADDRESS"],
                     settings["GMAIL_APP_PASSWORD"].replace(" ", ""))
    except smtplib.SMTPAuthenticationError:
        server.close()
        raise AgentError("Gmail rejected the login. Use a 16-character App Password, "
                         "not your normal password (menu 4).")
    except (OSError, smtplib.SMTPException, UnicodeError) as error:
        server.close()
        raise AgentError(f"Gmail login failed ({type(error).__name__}).")
    return server


def send_report(report, settings, addresses):
    """Send one private message per receiver. Returns (sent, failed)."""
    sent, failed = [], []
    server = smtp_connect(settings)
    try:
        for position, address in enumerate(addresses):
            try:
                server.send_message(build_message(report, settings, address))
                sent.append(address)
                log.info("Email sent to %s", address)
            except (OSError, smtplib.SMTPException, UnicodeError) as error:
                failed.append((address, error))
                log.error("Email to %s failed: %s", address, type(error).__name__)
                if isinstance(error, (OSError, smtplib.SMTPServerDisconnected)) \
                        and not isinstance(error, smtplib.SMTPResponseException) \
                        and not isinstance(error, smtplib.SMTPRecipientsRefused):
                    failed += [(rest, NotSent()) for rest in addresses[position + 1:]]
                    break
    finally:
        try:
            server.quit()
        except (OSError, smtplib.SMTPException):
            pass
    return sent, failed


# --------------------------------------------------------------- scheduler ---

def claim_path(slot, address):
    digest = hashlib.sha256(address.lower().encode()).hexdigest()[:16]
    return SENT_DIR / f"{slot:%Y%m%d_%H%M}_{digest}"


def claim(slot, address):
    """Atomically reserve a slot and receiver. False if already taken."""
    SENT_DIR.mkdir(exist_ok=True)
    try:
        claim_path(slot, address).open("x").close()
        return True
    except FileExistsError:
        return False


def release(slot, address):
    claim_path(slot, address).unlink(missing_ok=True)


def parse_times(text):
    times = set()
    for part in text.split(","):
        match = re.fullmatch(r"\s*([01]?\d|2[0-3]):([0-5]\d)\s*", part)
        if not match:
            raise AgentError("Use 24-hour times such as 07:30 or 07:30,17:00.")
        times.add((int(match[1]), int(match[2])))
    return sorted(times)


def parse_days(text):
    text = text.strip().lower()
    if text in ("", "daily"):
        return set(range(7))
    if text == "weekdays":
        return set(range(5))
    names = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
    chosen = [part.strip()[:3] for part in text.split(",")]
    if not all(part in names for part in chosen):
        raise AgentError("Type daily, weekdays, or days such as mon,wed,fri.")
    return {names.index(part) for part in chosen}


class Scheduler:
    def __init__(self, location, settings, times, days):
        self.location, self.settings = dict(location), dict(settings)
        self.times, self.days = times, days
        self.started = datetime.now(IST).replace(second=0, microsecond=0)
        self.attempts, self.next_try, self.done = {}, {}, set()
        self.last_status = "Waiting for the first scheduled time."
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)

    def due_slots(self, now):
        slots = []
        for day_offset in (1, 0):  # yesterday covers slots just before midnight
            day = (now - timedelta(days=day_offset)).date()
            if day.weekday() not in self.days:
                continue
            for hour, minute in self.times:
                slot = datetime(day.year, day.month, day.day, hour, minute, tzinfo=IST)
                if slot >= self.started and timedelta(0) <= now - slot <= timedelta(minutes=GRACE_MINUTES):
                    slots.append(slot)
        return slots

    def next_run(self, now):
        for day_offset in range(8):
            day = (now + timedelta(days=day_offset)).date()
            if day.weekday() in self.days:
                for hour, minute in self.times:
                    slot = datetime(day.year, day.month, day.day, hour, minute, tzinfo=IST)
                    if slot > now:
                        return slot
        return None

    def status(self, text):
        self.last_status = f"{datetime.now(IST):%d %b %H:%M:%S} - {text}"
        log.info("Schedule: %s", text)
        print(f"\n[Schedule] {self.last_status}")

    def run_slot(self, slot, now):
        if slot in self.done or now < self.next_try.get(slot, now):
            return
        pending = [a for a in receivers(self.settings) if claim(slot, a)]
        if not pending:
            self.done.add(slot)
            self.status(f"{slot:%H:%M} report was already sent; skipped to avoid a duplicate.")
            return
        self.attempts[slot] = self.attempts.get(slot, 0) + 1
        retry = []
        try:
            report = build_report(self.location, self.settings)
            sent, failed = send_report(report, self.settings, pending)
            # Retry only clear refusals. After a dropped connection the mail may
            # already have gone, so the claim is kept to avoid a duplicate.
            for address, error in failed:
                if isinstance(error, (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused,
                                      smtplib.SMTPDataError, NotSent)):
                    retry.append(address)
            self.status(f"{slot:%H:%M} report: {len(sent)} sent, {len(failed)} failed.")
        except AgentError as error:  # raised before anything was sent
            retry = pending
            self.status(f"{slot:%H:%M} report not sent. {error}")
        except Exception as error:  # keep the scheduler alive
            log.exception("Unexpected scheduler error")
            self.status(f"{slot:%H:%M} stopped by {type(error).__name__}. See weather_agent.log.")
        for address in retry:
            release(slot, address)
        if retry and self.attempts[slot] < MAX_ATTEMPTS:
            self.next_try[slot] = now + timedelta(seconds=RETRY_SECONDS)
        else:
            self.done.add(slot)

    def run(self):
        keep_awake(True)
        try:
            while not self.stop_event.is_set():
                now = datetime.now(IST)
                for slot in self.due_slots(now):
                    self.run_slot(slot, now)
                self.stop_event.wait(5)
        finally:
            keep_awake(False)

    def start(self):
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        self.thread.join(timeout=90)

    @property
    def active(self):
        return self.thread.is_alive()


def keep_awake(on):
    """On Windows, stop idle sleep while the schedule is running."""
    if os.name == "nt":
        flags = 0x80000000 | (0x00000001 if on else 0)
        ctypes.windll.kernel32.SetThreadExecutionState(flags)


def clean_old_records(days=14):
    if SENT_DIR.exists():
        limit = time.time() - days * 86400
        for path in SENT_DIR.iterdir():
            if path.stat().st_mtime < limit:
                path.unlink(missing_ok=True)


# ----------------------------------------------------------------- console ---

def ask(prompt, default=""):
    suffix = f" [{default}]" if default else ""
    return input(f"{prompt}{suffix}: ").strip() or default


def confirm(prompt):
    return input(f"{prompt} (yes/no): ").strip().lower() in ("y", "yes")


def title(text):
    print(f"\n{'=' * 62}\n  {text}\n{'=' * 62}")


class App:
    def __init__(self):
        self.settings = load_settings()
        self.location = {"name": LOCATION_NAME, "lat": LATITUDE, "lon": LONGITUDE}
        self.location_confirmed = False
        self.report = None
        self.scheduler = None
        self.last_manual = {}

    def confirm_location(self):
        if self.location_confirmed:
            return True
        print(f"\nLocation: {self.location['name']}")
        print(f"Coordinates: {self.location['lat']}, {self.location['lon']}")
        self.location_confirmed = confirm("Is this the correct location?")
        if not self.location_confirmed:
            print("Choose menu 1 to change it.")
        return self.location_confirmed

    def configure_location(self):
        title("Location")
        print(f"Current: {self.location['name']} ({self.location['lat']}, {self.location['lon']})")
        print("1. Enter coordinates\n2. Search by city or town\n3. Use the coordinates in the code\n4. Back")
        choice = ask("Choose")
        if choice == "1":
            lat, lon = parse_coordinates(ask("Latitude"), ask("Longitude"))
            new = {"name": ask("Name for this place", "My location"), "lat": lat, "lon": lon}
        elif choice == "2":
            name = ask("City or town")
            if len(name) < 2:
                raise AgentError("Type at least two letters.")
            places = search_places(name)
            if not places:
                raise AgentError("No matching place. Try another spelling or enter coordinates.")
            for number, place in enumerate(places, 1):
                print(f"{number}. {place['name']} ({place['lat']}, {place['lon']})")
            pick = ask("Number (blank to cancel)")
            if not pick.isdigit() or not 1 <= int(pick) <= len(places):
                print("Location not changed.")
                return
            new = places[int(pick) - 1]
        elif choice == "3":
            new = {"name": LOCATION_NAME, "lat": LATITUDE, "lon": LONGITUDE}
        else:
            return
        self.location, self.location_confirmed, self.report = new, False, None
        if self.confirm_location() and self.scheduler and self.scheduler.active:
            print("The running schedule still uses the old place. Set it again in menu 8.")

    def current_report(self, refresh=False):
        """Reuse a report for 30 minutes so preview and sent email match."""
        if not self.confirm_location():
            return None
        if refresh or not self.report or time.time() - self.report["created"] > 1800:
            print("Fetching weather and travel advice...")
            self.report = build_report(self.location, self.settings)
        return self.report

    def show_weather(self):
        if not self.confirm_location():
            return
        weather = fetch_weather(self.location)
        title("Current weather")
        print(f"{weather['location']}\nCoordinates: {weather['latitude']}, {weather['longitude']}")
        print(f"Time: {weather['local_time']}\n")
        for label, value in summary_rows(weather):
            print(f"  {label:<28}{value}")
        print("\nForecast")
        for line in forecast_lines(weather):
            print(f"  {line}")

    def show_advice(self):
        report = self.current_report(refresh=True)
        if report:
            title("Travel guidance")
            print(report["advice"] or f"Advice not available. {report['note']}")

    def configure_email(self):
        title("Email and API settings")
        print("Press Enter to keep a value. Passwords and keys are hidden as you type.")
        new = dict(self.settings)
        new["YOUR_NAME"] = ask("Your name (shown on emails)", new.get("YOUR_NAME", ""))
        address = ask("Your Gmail address", new.get("GMAIL_ADDRESS", ""))
        if address and not valid_email(address):
            raise AgentError("That is not a valid email address. Nothing was saved.")
        new["GMAIL_ADDRESS"] = address
        for key, label in (("GMAIL_APP_PASSWORD", "Gmail App Password"), ("GROQ_API_KEY", "Groq API key")):
            state = "already set" if new.get(key) else "not set"
            new[key] = getpass.getpass(f"{label} ({state}): ").strip() or new.get(key, "")
        new["GROQ_MODEL"] = ask("Groq model", new.get("GROQ_MODEL") or DEFAULT_MODEL)
        self.save(new)

    def configure_receivers(self):
        title("Receivers")
        print("Current:", ", ".join(receivers(self.settings)) or "none")
        text = ask("New list, separated by commas (blank to keep)")
        if not text:
            return
        parts = [p.strip() for p in re.split(r"[,;]", text) if p.strip()]
        bad = [p for p in parts if not valid_email(p)]
        if bad or not parts:
            raise AgentError(f"Invalid address: {', '.join(bad) or text}. Nothing was changed.")
        self.save(dict(self.settings, RECEIVER_EMAILS=",".join(parts)))

    def save(self, new):
        if confirm("Save these settings to the .env file on this computer?"):
            save_settings(new)
            print("Saved.")
        else:
            print("Kept for this session only.")
        self.settings, self.report = new, None
        if self.scheduler and self.scheduler.active:
            print("The running schedule uses the old settings. Set it again in menu 8.")

    def preview(self):
        report = self.current_report()
        if not report:
            return None
        title("Email preview")
        print(f"From:    {self.settings.get('GMAIL_ADDRESS') or '(not set)'}")
        print(f"To:      {', '.join(receivers(self.settings)) or '(not set)'}")
        print(f"Subject: {subject_for(report)}\n")
        print(text_email(report, self.settings.get("YOUR_NAME", "")))
        if report["note"]:
            print(f"\nAdvice problem: {report['note']}")
        PREVIEW_FILE.write_text(html_email(report, self.settings.get("YOUR_NAME", "")), encoding="utf-8")
        if confirm("\nOpen the designed email in your browser?"):
            webbrowser.open(PREVIEW_FILE.as_uri())
        return report

    def send_now(self):
        missing = missing_email_settings(self.settings)
        if missing:
            raise AgentError("Please add first: " + "; ".join(missing))
        report = self.preview()
        if not report:
            return
        addresses = receivers(self.settings)
        recent = [a for a in addresses if time.time() - self.last_manual.get(a, 0) < 600]
        if recent:
            print(f"Note: already sent in the last 10 minutes to {', '.join(recent)}.")
        if not confirm(f"Send this email to {len(addresses)} receiver(s)?"):
            print("Not sent.")
            return
        sent, failed = send_report(report, self.settings, addresses)
        for address in sent:
            self.last_manual[address] = time.time()
            print(f"Sent: {address}")
        for address, error in failed:
            print(f"Failed: {address} ({type(error).__name__}). Check your Sent folder before retrying.")

    def configure_schedule(self):
        title("Schedule (India time)")
        if self.scheduler and self.scheduler.active:
            nxt = self.scheduler.next_run(datetime.now(IST))
            print(f"Active. Next email: {nxt:%a %d %b, %H:%M}")
            print(f"Last status: {self.scheduler.last_status}")
            if not confirm("Stop this schedule (to remove or change it)?"):
                return
            self.scheduler.stop()
            self.scheduler = None
            print("Schedule stopped.")
            if not confirm("Set a new schedule?"):
                return
        missing = missing_email_settings(self.settings)
        if missing:
            raise AgentError("Please add first: " + "; ".join(missing))
        if not self.confirm_location():
            return
        times = parse_times(ask("Time(s), 24-hour", DEFAULT_TIME))
        days = parse_days(ask("Days: daily, weekdays, or e.g. mon,wed", "daily"))
        scheduler = Scheduler(self.location, self.settings, times, days)
        nxt = scheduler.next_run(datetime.now(IST))
        names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
        print(f"\nPlace:      {self.location['name']}")
        print(f"Times:      {', '.join(f'{h:02d}:{m:02d}' for h, m in times)} IST")
        print(f"Days:       {', '.join(names[d] for d in sorted(days))}")
        print(f"Receivers:  {', '.join(receivers(self.settings))}")
        print(f"First send: {nxt:%a %d %b, %H:%M}")
        print("\nScheduled emails are sent automatically, without a preview.")
        if confirm("Activate this schedule?"):
            scheduler.start()
            self.scheduler = scheduler
            print("Schedule active. Keep this window open and the computer on.")
        else:
            print("Schedule not activated.")

    def test_connections(self):
        title("Connection tests (no email is sent)")

        def check(label, action):
            try:
                print(f"  PASS  {label}: {action()}")
            except AgentError as error:
                print(f"  FAIL  {label}: {error}")

        weather = []

        def test_weather():
            weather.append(fetch_weather(self.location))
            return f"{weather[0]['current']['temperature_c']} C at {self.location['name']}"

        def test_advice():
            if not weather:
                raise AgentError("Skipped because the weather test failed.")
            get_advice(weather[0], self.settings)
            return f"advice received from {self.settings.get('GROQ_MODEL') or DEFAULT_MODEL}"

        def test_gmail():
            if not (self.settings.get("GMAIL_ADDRESS") and self.settings.get("GMAIL_APP_PASSWORD")):
                raise AgentError("Sender address or App Password is missing (menu 4).")
            smtp_connect(self.settings).quit()
            return "login accepted"

        check("Open-Meteo", test_weather)
        check("Groq", test_advice)
        check("Gmail SMTP", test_gmail)

    def run(self):
        title(APP_NAME)
        print("  Live weather for your location, AI travel guidance and")
        print("  scheduled email reports. Start with menu 4, 5 and then 9.")
        actions = {
            "1": self.configure_location, "2": self.show_weather, "3": self.show_advice,
            "4": self.configure_email, "5": self.configure_receivers, "6": self.preview,
            "7": self.send_now, "8": self.configure_schedule, "9": self.test_connections,
        }
        while True:
            active = self.scheduler and self.scheduler.active
            print(f"\n--- Menu --- (schedule: {'ON' if active else 'OFF'})")
            print(" 1. Location              6. Preview email\n"
                  " 2. Show weather          7. Send email now\n"
                  " 3. Travel guidance       8. Schedule\n"
                  " 4. Email and API setup   9. Test connections\n"
                  " 5. Receivers             0. Exit")
            try:
                choice = input("Choose: ").strip()
                if choice == "0":
                    if active and not confirm("Exiting stops the schedule. Exit?"):
                        continue
                    break
                action = actions.get(choice)
                if action:
                    action()
                else:
                    print("Please type a number from 0 to 9.")
            except AgentError as error:
                print(f"\nProblem: {error}")
            except (KeyboardInterrupt, EOFError):
                print("\nClosing.")
                break
            except OSError as error:
                log.exception("File or system error")
                print(f"\nFile or system problem: {error}")
        if self.scheduler:
            self.scheduler.stop()
        print("Goodbye.")


def main():
    logging.basicConfig(filename=LOG_FILE, level=logging.INFO, encoding="utf-8",
                        format="%(asctime)s %(levelname)s %(message)s")
    clean_old_records()
    App().run()


if __name__ == "__main__":
    main()