"""Small, optional, password-protected training view. No Garmin data at login."""
import asyncio
import datetime
import hashlib
import hmac
import html
import secrets
import time
from collections import deque
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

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
        + '<form method="post" action="/alfred/logout"><button>Wyloguj</button></form>'
    )


def build_view(password: str, mcp_token: str, allowed_hosts: list[str]):
    # A missing, weak, or reused secret disables only this optional view.
    if len(password) < 32 or not password.strip() or password == mcp_token:
        return None
    key = password.encode("utf-8")
    signing_key = hmac.new(key, b"garmin-alfred-session-v1", hashlib.sha256).digest()
    trusted = set(allowed_hosts)
    attempts = deque()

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
            response = await dashboard() if valid(request.cookies.get(COOKIE, "")) else login()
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
                    value = f"{int(time.time()) + SESSION_SECONDS}.{secrets.token_hex(16)}"
                    response = RedirectResponse(VIEW_PATH, status_code=303, headers=HEADERS)
                    response.set_cookie(
                        COOKIE, f"{value}.{sign(value)}", path=VIEW_PATH,
                        secure=True, httponly=True, samesite="strict", max_age=SESSION_SECONDS,
                    )
                else:
                    response = login("Nieprawidłowe dane logowania.", 401)
        elif path == VIEW_PATH + "/logout" and method == "POST":
            response = RedirectResponse(VIEW_PATH, status_code=303, headers=HEADERS)
            response.delete_cookie(COOKIE, path=VIEW_PATH, secure=True, httponly=True, samesite="strict")
        else:
            response = Response(status_code=404, headers=HEADERS)
        await response(scope, receive, send)

    return view
