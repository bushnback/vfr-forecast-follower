"""VFR Forecast Follower. Run `python3 app.py` (`python app.py` on Windows), adding `collect` for a single update.

Settings for a server come from the environment: VFR_DATA, VFR_LISTEN, VFR_ADDRESS and VFR_CONTACT (see README.md).
"""
import gzip
import ipaddress
import json
import logging
import os
import signal
import sys
import threading
import time
import webbrowser
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from urllib.parse import parse_qsl, urlparse

from vfr import airports, history, report
from vfr.collect import collect, refresh_airport, refresh_metars
from vfr.sources import Sources
from vfr.store import DATABASE, Store

HERE = Path(__file__).resolve().parent
STORE = Store(DATABASE)
CONFIG = json.loads((HERE / "config.json").read_text(encoding="utf-8"))
PERMANENT = set(CONFIG["airports"])
CONFIG = airports.with_added(STORE, CONFIG)
SOURCES = Sources(STORE, os.environ.get("VFR_CONTACT") or CONFIG["contact"])
LISTEN = os.environ.get("VFR_LISTEN") or "127.0.0.1"
LOCAL = {f"localhost:{CONFIG['port']}", f"127.0.0.1:{CONFIG['port']}"}
HOSTS = LOCAL | {h.strip().lower() for h in os.environ.get("VFR_ADDRESS", "").split(",") if h.strip()}
MAX_SLOTS = 30
MAX_BODY = 20_000
UPDATE_WAIT = 20 * 60  # "Update now" is for everyone, but not more often than this. The sources have little new before then.

VISIT_DAYS = 30
VISITS = logging.getLogger("visits")  # one line for each time the page is opened, next to the database; a new file every day
VISITS.addHandler(TimedRotatingFileHandler(DATABASE.parent / "visits.log", when="midnight", backupCount=VISIT_DAYS, encoding="utf-8", delay=True, utc=True))
VISITS.setLevel(logging.INFO)
VISITS.propagate = False


def new_slot(data):
    """The morning, midday or afternoon of a day, for the visitor's browser to remember."""
    airport = CONFIG["airports"].get(data.get("airport"))
    if not airport or data.get("rules") not in CONFIG["rules"]:
        raise ValueError("Choose an airport and a rule set.")
    try:
        day = date.fromisoformat(str(data.get("date")))
    except ValueError:
        raise ValueError("Choose a date.") from None
    if abs((day - date.today()).days) > CONFIG["days_ahead"] + 2:
        raise ValueError("That day is too far away.")
    part = next((p for p in report.day_parts(airport, day, CONFIG) if p["name"] == data.get("part")), None)
    if not part:
        raise ValueError("That part of the day can't be followed.")
    if part["start"] <= time.time():
        raise ValueError("That part of the day has already started.")
    return {"airport": data["airport"], "start": part["start"], "end": part["end"], "rules_name": data["rules"],
            "note": part["name"], "created": int(time.time())}


def read_slots(slots):
    """The slots a browser sent, checked. Any that make no sense are left out."""
    if not isinstance(slots, list) or len(slots) > MAX_SLOTS:
        raise ValueError(f"You can follow up to {MAX_SLOTS} slots.")
    good, now = [], time.time()
    for s in slots:
        try:
            start, end, created = (int(s[k]) for k in ("start", "end", "created"))
            if s["airport"] in CONFIG["airports"] and 0 < end - start <= 24 * 3600 and abs(start - now) < 400 * 86400:
                good.append({"id": f"{s['airport']} {start}", "airport": s["airport"], "start": start, "end": end, "created": created,
                             "rules_name": s["rules_name"], "rules": CONFIG["rules"][s["rules_name"]], "note": str(s["note"])[:20]})
        except (KeyError, TypeError, ValueError, OverflowError):
            pass
    return good


saved, saving = {}, {}


def remember(key, seconds, work):
    """Work something out once for everybody who asks within a few seconds or minutes."""
    with saving.setdefault(key, threading.Lock()):
        kept = saved.get(key)  # airport_now may remove it at any moment
        if not kept or kept[0] < time.time():
            kept = saved[key] = (time.time() + seconds, json.dumps(work()).encode())
        return kept[1]


def airport_now(code, limits):
    """The newest METAR and TAF, fetched because someone is looking."""
    now = time.time()
    new = refresh_airport(STORE, SOURCES, code, now)
    if new:  # the table of days has to be worked out again
        for key in [k for k in list(saved) if k[0] == code]:
            saved.pop(key, None)
    return {"new": new, "current": report.current_weather(STORE, code, limits, now), "taf": report.current_taf(STORE, code, now),
                "due": report.metar_due(STORE, code, now)}


updating, last_update = threading.Lock(), 0


def update_now():
    """Fetch everything because someone asked."""
    global last_update
    if not updating.acquire(blocking=False):
        raise ValueError("An update is already running. Try again in a moment.")
    try:
        wait = last_update + UPDATE_WAIT - time.time()
        if wait > 0:
            raise ValueError(f"The weather was updated a moment ago. You can update again in {int(wait // 60) + 1} min.")
        last_update = time.time()
        errors = collect(STORE, SOURCES, CONFIG)
        saved.clear()
        return errors
    finally:
        updating.release()


def scheduler():
    """Collect the forecasts and the METARs, each every few hours, and at start-up if a round was missed."""
    while True:
        last = (STORE.get_meta("last_collect") or {}).get("time", 0)
        if time.time() - last >= CONFIG["collect_every_hours"] * 3600:
            try:
                collect(STORE, SOURCES, CONFIG, metars=False)
            except Exception as error:
                STORE.set_meta("last_collect", {"time": int(time.time()), "errors": [str(error)]})
        if time.time() - (STORE.get_meta("metars_until") or 0) >= CONFIG["metar_every_hours"] * 3600:
            try:
                refresh_metars(STORE, SOURCES, CONFIG)
            except Exception as error:
                print(f"METAR update failed, trying again in 5 minutes: {error}")
                time.sleep(240)
        time.sleep(60)


airport_added = threading.Event()


def history_loader():
    """Fill in the past weather of added airports, without holding up the regular updates."""
    while True:
        airport_added.clear()
        try:
            if history.load_waiting(STORE, CONFIG, PERMANENT, time.time()):
                saved.clear()
                continue  # another may have been added meanwhile
        except Exception as error:
            print(f"Past weather could not be loaded, trying again in 5 minutes: {error}")
        airport_added.wait(300)


class Handler(BaseHTTPRequestHandler):
    timeout = 30  # seconds for a slow or silent visitor

    def reply(self, body, status=200, kind="application/json"):
        body = body if isinstance(body, bytes) else json.dumps(body).encode()
        small = len(body) > 2000 and "gzip" in (self.headers.get("Accept-Encoding") or "").lower()
        if small:  # the table of days becomes about 17 times smaller
            body = gzip.compress(body, 5)
        self.send_response(status)
        if small:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Type", f"{kind}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def allowed(self):
        """Only pages opened at this computer's own address, or one named in VFR_ADDRESS, may use the app."""
        if (self.headers.get("Host") or "").lower() in HOSTS:
            return True
        self.reply({"error": "This address is not allowed. Add it to VFR_ADDRESS."}, 403)
        return False

    def owner(self):
        """Opened on the computer or server it runs on, not through a proxy: may remove airports."""
        return (self.headers.get("Host") or "").lower() in LOCAL and not any(
            self.headers.get(h) for h in ("Cf-Connecting-Ip", "X-Forwarded-For", "Forwarded"))

    def visitor(self):
        """Tells visitors apart when limiting attempts. Behind Cloudflare it names the real address."""
        try:
            address = ipaddress.ip_address(self.headers.get("Cf-Connecting-Ip") or self.client_address[0])
        except ValueError:
            return "unknown"
        return str(address if address.version == 4 else ipaddress.ip_network((address, 64), strict=False))

    def log_visit(self, size):
        """In the usual web server format, then the country. Only visits through Cloudflare, so not the owner's or health checks."""
        if not self.headers.get("Cf-Connecting-Ip"):
            return
        def clean(name):
            return "".join(c for c in self.headers.get(name) or "-" if c.isprintable() and c not in '"\\')[:300] or "-"
        address = clean("Cf-Connecting-Ip").replace(" ", "")
        when = time.strftime("%d/%b/%Y:%H:%M:%S +0000", time.gmtime())
        VISITS.info(f'{address} - - [{when}] "GET / HTTP/1.1" 200 {size} "{clean("Referer")}" "{clean("User-Agent")}" {clean("Cf-Ipcountry")}')

    def do_GET(self):
        if not self.allowed():
            return
        url = urlparse(self.path)
        query = dict(parse_qsl(url.query))
        if url.path == "/":
            page = (HERE / "static" / "index.html").read_bytes()
            self.reply(page, kind="text/html")
            self.log_visit(len(page))
        elif url.path == "/api/state":
            loading = history.waiting(STORE, CONFIG, PERMANENT, time.time())
            self.reply({"airports": {k: {**a, "added": k not in PERMANENT, "loading": k in loading} for k, a in CONFIG["airports"].items()}, "rules": CONFIG["rules"], "every": CONFIG["collect_every_hours"], "metar_every": CONFIG["metar_every_hours"],
                        "last_collect": STORE.get_meta("last_collect"), "metars_until": STORE.get_meta("metars_until"), "now": int(time.time()), "columns": CONFIG["forecast_columns"], "days_ahead": CONFIG["days_ahead"], "day_parts": CONFIG["day_parts"],
                        "owner": self.owner(), "max_slots": MAX_SLOTS, "stats": bool(STORE.get_meta("stats_page"))})
        elif url.path == "/api/days" and query.get("airport") in CONFIG["airports"] and query.get("rules") in CONFIG["rules"]:
            code, limits, now = query["airport"], CONFIG["rules"][query["rules"]], time.time()
            self.reply(remember((code, query["rules"]), 45, lambda: {
                "days": report.airport_view(STORE, CONFIG, code, limits, now),
                "current": report.current_weather(STORE, code, limits, now), "taf": report.current_taf(STORE, code, now),
                "due": report.metar_due(STORE, code, now)}))
        elif url.path == "/api/now" and query.get("airport") in CONFIG["airports"] and query.get("rules") in CONFIG["rules"]:
            code, limits = query["airport"], CONFIG["rules"][query["rules"]]
            self.reply(remember(("now", code, query["rules"]), 60, lambda: airport_now(code, limits)))
        elif url.path == "/stats" and STORE.get_meta("stats_page"):  # the owner's own page about the visits, on a private address
            self.send_response(302)
            self.send_header("Location", STORE.get_meta("stats_page"))
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
        elif url.path == "/api/question":
            self.reply(airports.ask())
        elif url.path == "/api/analysis" and query.get("rules", "") in ("", *CONFIG["rules"]) \
                and query.get("airport", "") in ("", *CONFIG["airports"]):
            airport, limits = query.get("airport", ""), query.get("rules", "")
            self.reply(remember(("analysis", airport, limits), 300,
                                lambda: report.analysis(STORE, CONFIG, time.time(), airport, limits)))
        else:
            self.reply({"error": "Not found"}, 404)

    def do_POST(self):
        if not self.allowed():
            return
        if self.headers.get("Content-Type") != "application/json":
            return self.reply({"error": "Not allowed"}, 403)
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 <= length <= MAX_BODY:
                return self.reply({"error": "That is too much data."}, 413)
            data = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(data, dict):
                raise ValueError("That request makes no sense.")
            if self.path == "/api/airports/delete" and not self.owner():
                self.reply({"error": "Only the owner can do that."}, 403)
            elif self.path == "/api/slots/new":
                self.reply(new_slot(data))
            elif self.path == "/api/slots":
                self.reply({"slots": report.bookings_view(STORE, CONFIG, read_slots(data.get("slots")), time.time())})
            elif self.path == "/api/slots/analysis":
                self.reply(report.analysis(STORE, CONFIG, time.time(), str(data.get("airport") or ""), bookings=read_slots(data.get("slots"))))
            elif self.path == "/api/airports":
                try:
                    code = airports.add(STORE, SOURCES, CONFIG, data, self.visitor())
                    airport_added.set()
                    self.reply({"code": code})
                except ValueError as error:  # a used question comes back with a new one
                    self.reply({"error": str(error), "question": data.get("question") not in airports.questions and airports.ask()}, 400)
            elif self.path == "/api/airports/delete":
                airports.remove(STORE, CONFIG, str(data["code"]))
                self.reply({})
            elif self.path == "/api/collect":
                self.reply({"errors": update_now()})
            else:
                self.reply({"error": "Not found"}, 404)
        except (ValueError, KeyError, TypeError) as error:
            self.reply({"error": str(error)}, 400)

    def log_message(self, *args):
        pass


class Server(ThreadingHTTPServer):
    # Lets Linux and Mac restart at once. On Windows it would let a second copy start unnoticed.
    allow_reuse_address = os.name != "nt"


def main():
    if sys.argv[1:] == ["collect"]:
        errors = collect(STORE, SOURCES, CONFIG)
        print("Collected." if not errors else "Finished with problems:\n" + "\n".join(errors))
        return
    address = f"http://localhost:{CONFIG['port']}"
    try:
        server = Server((LISTEN, CONFIG["port"]), Handler)
    except OSError:
        print(f"The app is already running (or port {CONFIG['port']} is in use): {address}")
        return
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # lets a container stop at once
    threading.Thread(target=scheduler, daemon=True).start()
    threading.Thread(target=history_loader, daemon=True).start()
    print(f"VFR Forecast Follower: {address}  (Ctrl+C to stop)")
    if "--no-browser" not in sys.argv:
        webbrowser.open(address)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
