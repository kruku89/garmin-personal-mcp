"""Small, optional, password-protected training view. No Garmin data at login."""
import asyncio
import datetime
import hashlib
import hmac
import html
import inspect
import json
import math
import secrets
import time
from collections import deque
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from pydantic import TypeAdapter, ValidationError
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from . import server

VIEW_PATH = "/alfred"
COOKIE = "__Secure-alfred-garmin"
SESSION_SECONDS = 7 * 86400
HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
    "Referrer-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
    "X-Robots-Tag": "noindex, nofollow",
}
RIDE_FIELDS = (
    ("Początek", ("startTimeLocal", "startTimeGmt"), ""),
    ("Czas (s)", ("duration", "durationInSeconds", "timerDuration"), ""),
    ("Dystans (m)", ("distance", "distanceInMeters"), ""),
    ("Średnia moc (W)", ("averagePower", "avgPower"), ""),
    ("Średnie tętno", ("averageHR", "averageHeartRate"), ""),
    ("Aktywne kalorie (kcal)", ("calories", "activeKilocalories"), ""),
)
SLEEP_FIELDS = (
    ("Data", ("calendarDate", "date", "summaryDate"), ""),
    ("Czas snu (s)", ("sleepTimeSeconds", "sleepDurationInSeconds", "totalSleepSeconds"), ""),
    ("Ocena snu", ("sleepScore", "overallScore"), ""),
)
HRV_FIELDS = (
    ("Data", ("calendarDate", "date", "summaryDate"), ""),
    ("Ostatnia noc (ms)", ("lastNightAvg", "lastNightAverage", "averageHrv"), ""),
    ("Średnia z 7 dni (ms)", ("weeklyAvg", "weeklyAverage"), ""),
    ("Status", ("status", "hrvStatus"), ""),
)


def page(body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(
        '<!doctype html><html lang="pl"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        "<title>Garmin dla Alfreda</title><main><h1>Garmin dla Alfreda</h1>"
        + body + "</main></html>", status_code=status, headers=HEADERS,
    )


def login(message: str = "", status: int = 200) -> HTMLResponse:
    return page(
        ("<p>" + html.escape(message) + "</p>" if message else "")
        + '<form method="post" action="/alfred/login">'
        '<p><label>Użytkownik <input name="username" autocomplete="username" required></label></p>'
        '<p><label>Hasło <input type="password" name="password" autocomplete="current-password" required></label></p>'
        '<button type="submit">Zaloguj</button></form>', status,
    )


def find_value(record, names, depth=4):
    if not isinstance(record, dict) or depth == 0:
        return None
    for name in names:
        value = record.get(name)
        if isinstance(value, (str, int, float)) and not isinstance(value, bool):
            return value
    for value in record.values():
        if isinstance(value, dict):
            found = find_value(value, names, depth - 1)
            if found is not None:
                return found
    return None


def section(title, record, fields):
    if isinstance(record, BaseException):
        return f"<h2>{title}</h2><p>Garmin nie zwrócił danych.</p>"
    rows = []
    for label, keys, suffix in fields:
        value = find_value(record, keys)
        if value is not None:
            rows.append(f"<dt>{label}</dt><dd>{html.escape(str(value)[:100])}{suffix}</dd>")
    listing = "<dl>" + "".join(rows) + "</dl>" if rows else "<p>Brak danych.</p>"
    return f"<h2>{title}</h2>{listing}"


async def dashboard():
    today = datetime.datetime.now(ZoneInfo("Europe/Warsaw")).date().isoformat()
    rides, sleep, hrv = await asyncio.gather(
        server.garmin_search_activities(activity_type="cycling", limit=1),
        server.garmin_get_sleep(today),
        server.garmin_get_hrv(today),
        return_exceptions=True,
    )
    if isinstance(rides, dict):
        rows = rides.get("results")
        rides = rows[0] if isinstance(rows, list) and rows else None
    return page(
        "<p>Dane Garmin, stan na " + today + " (czas polski).</p>"
        + section("Ostatnia jazda", rides, RIDE_FIELDS)
        + section("Ostatnia noc", sleep, SLEEP_FIELDS)
        + section("HRV", hrv, HRV_FIELDS)
        + catalog()
        + "<p>Sesja odnawia się po każdym odczycie przeglądu.</p>"
        + '<form method="post" action="/alfred/logout"><button>Wyloguj</button></form>'
    )


# Fixed read-only catalog. Never dispatch a caller-supplied arbitrary attribute.
READ_TOOLS = {
    "garmin_get_day": "Przegląd dnia",
    "garmin_get_daily_summary": "Podsumowanie dnia",
    "garmin_get_daily_summaries": "Historia podsumowań",
    "garmin_get_steps": "Kroki",
    "garmin_get_stress": "Stres",
    "garmin_get_hydration": "Nawodnienie",
    "garmin_get_body_battery": "Body Battery",
    "garmin_get_heart_rate": "Tętno",
    "garmin_get_spo2": "SpO₂",
    "garmin_get_wellness_activities": "Aktywności wellness",
    "garmin_get_sleep": "Szczegóły snu",
    "garmin_get_sleep_summaries": "Historia snu",
    "garmin_get_hrv": "HRV jednej nocy",
    "garmin_get_hrv_summaries": "Historia HRV",
    "garmin_get_weight": "Masa i skład ciała",
    "garmin_get_weight_goals": "Cele masy ciała",
    "garmin_get_food_log": "Dziennik żywienia",
    "garmin_search_activities": "Wyszukiwanie treningów",
    "garmin_get_activity": "Szczegóły treningu",
    "garmin_get_activity_workouts": "Plan zrealizowanego treningu",
    "garmin_get_profile": "Ustawienia profilu",
    "garmin_get_heart_rate_zones": "Strefy tętna",
    "garmin_get_fitness_age": "Wiek sprawnościowy",
    "garmin_get_menstrual_cycle": "Podsumowanie cyklu",
    "garmin_get_menstrual_day": "Dzienny zapis cyklu",
}
DATA_LIMIT = 256 * 1024
DATE_ARGS = {"start", "end", "date", "today"}


def catalog():
    forms = []
    for name, title in READ_TOOLS.items():
        spec = inspect.signature(getattr(server, name))
        params = ", ".join(spec.parameters) or "brak"
        example = '{"activity_id": 123}' if "activity_id" in spec.parameters else "{}"
        forms.append(
            f'<details><summary>{title}</summary><form method="post" action="/alfred">'
            f'<input type="hidden" name="tool" value="{name}">'
            f'<p><code>{name}</code> · Parametry: {html.escape(params)}</p>'
            f'<label>Parametry JSON <textarea name="args" maxlength="3000">{example}</textarea></label> '
            "<button>Pobierz</button></form></details>"
        )
    return "<h2>Szczegółowe dane Garmin</h2><p>Odczyt pojedynczej kategorii. Zakres do 31 dni.</p>" + "".join(forms)


def valid_scalar(value):
    if isinstance(value, str):
        return len(value) <= 160 and not any(ord(ch) < 32 for ch in value)
    if type(value) is float:
        return math.isfinite(value) and abs(value) <= 10**12
    if type(value) is int:
        return abs(value) <= 10**16
    return value is None or type(value) is bool


def validate_args(function, args):
    if not isinstance(args, dict):
        raise ValueError
    signature = inspect.signature(function)
    bound = signature.bind(**args)
    safe = {}
    local_today = datetime.datetime.now(ZoneInfo("Europe/Warsaw")).date()

    for name, value in bound.arguments.items():
        value = TypeAdapter(signature.parameters[name].annotation).validate_python(value, strict=True)
        if isinstance(value, list):
            if len(value) > 30 or not all(valid_scalar(item) for item in value):
                raise ValueError
        elif not valid_scalar(value):
            raise ValueError
        if name in DATE_ARGS and value is not None:
            date = datetime.date.fromisoformat(value)
            if value != date.isoformat() or date > local_today or date.year < 1989:
                raise ValueError
        if name in ("activity_id", "meal_id") and value is not None and value < 1:
            raise ValueError
        if name in ("north", "south") and value is not None and abs(value) > 90:
            raise ValueError
        if name in ("east", "west") and value is not None and abs(value) > 180:
            raise ValueError
        if name in ("limit", "offset", "chunks") and value is not None:
            low, high = {"limit": (1, 50), "offset": (0, 100000), "chunks": (1, 96)}[name]
            if not low <= value <= high:
                raise ValueError
        safe[name] = value

    if safe.get("start"):
        first = datetime.date.fromisoformat(safe["start"])
        last = datetime.date.fromisoformat(safe["end"]) if safe.get("end") else local_today
        if not 0 <= (last - first).days < 31:
            raise ValueError
    # The first-day dashboard and optional filters agree on Warsaw local dates.
    if "date" in signature.parameters and safe.get("date") is None:
        safe["date"] = local_today.isoformat()
    if "today" in signature.parameters and safe.get("today") is None:
        safe["today"] = local_today.isoformat()
    if "end" in signature.parameters and safe.get("end") is None:
        if function.__name__ != "garmin_search_activities" or safe.get("start"):
            safe["end"] = local_today.isoformat()
    if safe.get("include_media"):
        raise ValueError
    return safe


def private_key(key):
    k = "".join(ch for ch in key.casefold() if ch.isalnum())
    return (
        k in {
            "authorization", "password", "token", "accesstoken", "refreshtoken",
            "apikey", "clientsecret", "serverauthtoken", "alfredgarminpassword",
            "email", "emailaddress", "location", "locationname", "city",
            "position", "positionlat", "positionlong", "positionlng",
            "lat", "lon", "lng", "geopoints", "gpspoints", "route", "track",
        }
        or any(part in k for part in (
            "latitude", "longitude", "coordinate", "polyline", "geopoint",
            "gpspoint", "latlng", "latlon", "image", "photo", "thumbnail",
        ))
        or k.endswith("url")
    )


def clean_result(value, depth=0):
    if depth > 30:
        return None
    if isinstance(value, dict):
        return {
            k: (
                "Garmin nie zwrócił danych dla tej części."
                if k.casefold() in {"error", "exception"} else clean_result(v, depth + 1)
            )
            for k, v in value.items()
            if isinstance(k, str) and not private_key(k)
        }
    if isinstance(value, list):
        return [clean_result(v, depth + 1) for v in value]
    if isinstance(value, str) and any(
        marker in value.casefold() for marker in ("https://", "http://", "data:image/")
    ):
        return "[Pominięto odnośnik lub obraz]"
    return value


async def tool_view(request, in_flight):
    back = '<p><a href="/alfred">Wróć do przeglądu</a></p>'
    try:
        values = parse_qs(await form_body(request), max_num_fields=2, keep_blank_values=True, strict_parsing=True)
        names = values.get("tool", [])
        entries = values.get("args", [])
        if len(names) != 1 or len(entries) != 1 or names[0] not in READ_TOOLS:
            raise ValueError
        name = names[0]
        function = getattr(server, name)
        args = validate_args(function, json.loads(entries[0]))
    except (TypeError, ValueError, UnicodeError, RecursionError, ValidationError):
        return page(back + "<p>Nieznana kategoria lub nieprawidłowe parametry.</p>", 400)
    if in_flight.locked():
        return page(back + "<p>Trwa inny odczyt. Spróbuj za chwilę.</p>", 429)
    try:
        async with in_flight:
            result = await function(**args)
        payload = json.dumps(clean_result(result), ensure_ascii=False, indent=2)
    except Exception:
        return page(back + "<p>Garmin nie zwrócił danych.</p>", 502)
    if len(payload.encode("utf-8")) > DATA_LIMIT:
        return page(back + "<p>Wynik jest za duży. Wybierz krótszy zakres lub pomiń próbki.</p>", 413)
    return page(back + f"<h2>{READ_TOOLS[name]}</h2><pre>{html.escape(payload)}</pre>")


async def form_body(request):
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > 4096:
            raise ValueError
        data.extend(chunk)
    return data.decode()


def build_view(password: str, mcp_token: str, allowed_hosts: list[str]):
    # A missing, weak, or reused secret disables only this optional view.
    if len(password) < 32 or not password.strip() or password == mcp_token:
        return None
    key = password.encode("utf-8")
    signing_key = hmac.new(key, b"garmin-alfred-session-v1", hashlib.sha256).digest()
    trusted = set(allowed_hosts)
    attempts = deque()
    in_flight = asyncio.Lock()

    def sign(value: str) -> str:
        return hmac.new(signing_key, value.encode("ascii"), hashlib.sha256).hexdigest()

    def valid(cookie: str) -> bool:
        try:
            expiry, nonce, sig = cookie.split(".")
            if not expiry.isascii() or not expiry.isdigit() or len(expiry) > 12:
                return False
            if len(nonce) != 32 or len(sig) != 64 or not nonce.isascii() or not sig.isascii():
                return False
            now = int(time.time())
            return now < int(expiry) <= now + SESSION_SECONDS and hmac.compare_digest(
                sig, sign(f"{expiry}.{nonce}")
            )
        except (ValueError, UnicodeError):
            return False

    def renew_session(response):
        value = f"{int(time.time()) + SESSION_SECONDS}.{secrets.token_hex(16)}"
        response.set_cookie(
            COOKIE, f"{value}.{sign(value)}", path=VIEW_PATH,
            secure=True, httponly=True, samesite="strict", max_age=SESSION_SECONDS,
        )

    async def view(scope, receive, send):
        request = Request(scope, receive)
        path, method = scope["path"], scope["method"]
        origin = request.headers.get("origin", "")
        try:
            host = urlsplit(origin).hostname if origin else None
        except ValueError:
            host = None
        same_origin = host in trusted and origin.startswith("https://")
        # A browser can omit Origin or serialize it as null. In that case
        # accept only same-origin Fetch Metadata on the configured host.
        request_host = request.headers.get("host", "").split(":", 1)[0].lower()
        if origin in ("", "null") and request_host in trusted:
            same_origin = request.headers.get("sec-fetch-site") == "same-origin"
        if method == "POST" and not same_origin:
            response = page("<p>Niedozwolone żądanie.</p>", 403)
        elif path == VIEW_PATH and method == "GET":
            if valid(request.cookies.get(COOKIE, "")):
                response = await dashboard()
                renew_session(response)
            else:
                response = login()
        elif path == VIEW_PATH and method == "POST":
            response = (
                await tool_view(request, in_flight)
                if valid(request.cookies.get(COOKIE, "")) else login("Zaloguj ponownie.", 401)
            )
        elif path == VIEW_PATH + "/login" and method == "POST":
            now = time.monotonic()
            while attempts and now - attempts[0] >= 60:
                attempts.popleft()
            if len(attempts) >= 8:
                response = login("Za dużo prób. Odczekaj minutę.", 429)
            else:
                attempts.append(now)
                data = bytearray()
                async for chunk in request.stream():
                    data.extend(chunk)
                    if len(data) > 4096:
                        break
                values = {}
                if len(data) <= 4096:
                    try:
                        values = parse_qs(data.decode(), max_num_fields=4)
                    except (UnicodeError, ValueError):
                        pass
                match = hmac.compare_digest(values.get("password", [""])[0].encode("utf-8"), key)
                if values.get("username") == ["alfred"] and match:
                    response = RedirectResponse(VIEW_PATH, status_code=303, headers=HEADERS)
                    renew_session(response)
                else:
                    response = login("Nieprawidłowe dane logowania.", 401)
        elif path == VIEW_PATH + "/logout" and method == "POST":
            response = RedirectResponse(VIEW_PATH, status_code=303, headers=HEADERS)
            response.delete_cookie(COOKIE, path=VIEW_PATH, secure=True, httponly=True, samesite="strict")
        else:
            response = Response(status_code=404, headers=HEADERS)
        await response(scope, receive, send)

    return view
