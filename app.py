"""VFR Forecast Follower. Run `python3 app.py` (`python app.py` on Windows), adding `collect` for a single update.

Settings for a server come from the environment: VFR_DATA, VFR_LISTEN, VFR_ADDRESS and VFR_CONTACT (see README.md).
"""
import json
import os
import signal
import sys
import threading
import time
import webbrowser
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlparse

from vfr import airports, report
from vfr.collect import collect, refresh_metars
from vfr.sources import Sources
from vfr.store import DATABASE, Store

HERE = Path(__file__).resolve().parent
STORE = Store(DATABASE)
CONFIG = json.loads((HERE / "config.json").read_text(encoding="utf-8"))
PERMANENT = set(CONFIG["airports"])
CONFIG = airports.with_added(STORE, CONFIG)
SOURCES = Sources(STORE, os.environ.get("VFR_CONTACT") or CONFIG["contact"])
LISTEN = os.environ.get("VFR_LISTEN") or "127.0.0.1"
HOSTS = {f"localhost:{CONFIG['port']}", f"127.0.0.1:{CONFIG['port']}"}
HOSTS |= {h.strip().lower() for h in os.environ.get("VFR_ADDRESS", "").split(",") if h.strip()}


def add_booking(data):
    """Follow the morning, midday or afternoon of a day. The code calls a followed slot a booking."""
    airport, limits = CONFIG["airports"].get(data.get("airport")), CONFIG["rules"].get(data.get("rules"))
    if not airport or not limits:
        raise ValueError("Choose an airport and a rule set.")
    try:
        day = date.fromisoformat(str(data.get("date")))
    except ValueError:
        raise ValueError("Choose a date.") from None
    parts = report.day_parts(airport, day, CONFIG)
    part = next((p for p in parts if p["name"] == data.get("part") and not p["dark"]), None)
    if not part:
        raise ValueError("That part of the day can't be followed.")
    if part["start"] <= time.time():
        raise ValueError("That part of the day has already started.")
    if any(b["airport"] == data["airport"] and b["start"] == part["start"] for b in STORE.bookings()):
        raise ValueError("You already follow that slot.")
    STORE.add_booking(data["airport"], part["start"], part["end"], data["rules"], limits, part["name"])


def scheduler():
    """Collect at start-up if a round was missed, then every few hours, with METARs in between."""
    while True:
        last = (STORE.get_meta("last_collect") or {}).get("time", 0)
        if time.time() - last >= CONFIG["collect_every_hours"] * 3600:
            try:
                collect(STORE, SOURCES, CONFIG)
            except Exception as error:
                STORE.set_meta("last_collect", {"time": int(time.time()), "errors": [str(error)]})
        elif time.time() - (STORE.get_meta("metars_until") or 0) >= CONFIG["metar_every_minutes"] * 60:
            try:
                refresh_metars(STORE, SOURCES, CONFIG)
            except Exception as error:
                print(f"METAR update failed, trying again in 5 minutes: {error}")
                time.sleep(240)
        time.sleep(60)


class Handler(BaseHTTPRequestHandler):
    def reply(self, body, status=200, kind="application/json"):
        body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", f"{kind}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def allowed(self):
        """Only pages opened at this computer's own address, or one named in VFR_ADDRESS, may use the app."""
        if (self.headers.get("Host") or "").lower() in HOSTS:
            return True
        self.reply({"error": "This address is not allowed. Add it to VFR_ADDRESS."}, 403)
        return False

    def do_GET(self):
        if not self.allowed():
            return
        url = urlparse(self.path)
        query = dict(parse_qsl(url.query))
        if url.path == "/":
            self.reply((HERE / "static" / "index.html").read_bytes(), kind="text/html")
        elif url.path == "/api/state":
            self.reply({"airports": {k: {**a, "added": k not in PERMANENT} for k, a in CONFIG["airports"].items()}, "rules": CONFIG["rules"], "every": CONFIG["collect_every_hours"],
                        "last_collect": STORE.get_meta("last_collect"), "now": int(time.time()), "columns": CONFIG["forecast_columns"], "days_ahead": CONFIG["days_ahead"], "day_parts": CONFIG["day_parts"],
                        "bookings": report.bookings_view(STORE, CONFIG, time.time())})
        elif url.path == "/api/days" and query.get("airport") in CONFIG["airports"] and query.get("rules") in CONFIG["rules"]:
            code, limits, now = query["airport"], CONFIG["rules"][query["rules"]], time.time()
            self.reply({"days": report.airport_view(STORE, CONFIG, code, limits, now),
                        "current": report.current_weather(STORE, code, limits, now)})
        elif url.path == "/api/question":
            self.reply(airports.ask())
        elif url.path == "/api/analysis" and query.get("rules", "") in ("", *CONFIG["rules"]):
            self.reply(report.analysis(STORE, CONFIG, time.time(), query.get("airport", ""), query.get("rules", ""),
                                       query.get("only") == "bookings"))
        else:
            self.reply({"error": "Not found"}, 404)

    def do_POST(self):
        if not self.allowed():
            return
        if self.headers.get("Content-Type") != "application/json":
            return self.reply({"error": "Not allowed"}, 403)
        try:
            data = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            if self.path == "/api/bookings":
                add_booking(data)
                self.reply({})
            elif self.path == "/api/bookings/delete":
                STORE.run("DELETE FROM bookings WHERE id=?", int(data["id"]))
                self.reply({})
            elif self.path == "/api/airports":
                try:
                    self.reply({"code": airports.add(STORE, SOURCES, CONFIG, data)})
                except ValueError as error:  # a used question comes back with a new one
                    self.reply({"error": str(error), "question": data.get("question") not in airports.questions and airports.ask()}, 400)
            elif self.path == "/api/airports/delete":
                airports.remove(STORE, CONFIG, data["code"])
                self.reply({})
            elif self.path == "/api/collect":
                self.reply({"errors": collect(STORE, SOURCES, CONFIG)})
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
    print(f"VFR Forecast Follower: {address}  (Ctrl+C to stop)")
    if "--no-browser" not in sys.argv:
        webbrowser.open(address)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
