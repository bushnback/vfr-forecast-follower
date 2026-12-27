"""One-off: fill weather.db with about 4 weeks of past forecasts, TAFs and METARs.

    python3 load_history.py

Past forecasts come from Open-Meteo's archive (ECMWF, the model behind the long-range forecast), one
per day, and are saved with the source 'History'. TAFs and METARs come from aviationweather.gov, which
keeps about 30 days. Airports added in the app are included. Running it again adds only what is missing.
To remove the loaded forecasts: DELETE FROM forecasts WHERE source = 'History'
"""
import json
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from vfr import report
from vfr.airports import with_added
from vfr.sources import APP, AVIATION, TRUSTED
from vfr.store import DATABASE, Store

HERE = Path(__file__).resolve().parent
RUNS = "https://single-runs-api.open-meteo.com/v1/forecast"
DAYS = 28
READY_AFTER = 8 * 3600   # a midnight (UTC) run is published roughly 8 hours later
REPORT_HOURS = 120       # hours x airports in one METAR request: stays under the 400-report limit
PAUSE = 1.5
PUBLISHED = 10 * 60      # a TAF can be read about this long after its issue time


def get(url, params):
    time.sleep(PAUSE)
    request = urllib.request.Request(f"{url}?{urllib.parse.urlencode(params, safe=',:')}",
                                     headers={"User-Agent": APP})
    with urllib.request.urlopen(request, timeout=60, context=TRUSTED) as reply:
        return json.loads(reply.read() or b"[]")


def past_run(airports, run):
    """One archived forecast for every airport, in the app's own compact form."""
    fields = ["cloud_cover_low", "temperature_2m", "dew_point_2m", "wind_speed_10m", "precipitation"]
    data = get(RUNS, {
        "latitude": ",".join(str(a["lat"]) for a in airports.values()),
        "longitude": ",".join(str(a["lon"]) for a in airports.values()),
        "elevation": ",".join(str(a["elev_m"]) for a in airports.values()),
        "hourly": ",".join(fields), "models": "ecmwf_ifs", "wind_speed_unit": "ms", "timeformat": "unixtime",
        "run": run.strftime("%Y-%m-%dT%H:%M"), "forecast_days": 11})
    out = {}
    for code, place in zip(airports, data if isinstance(data, list) else [data]):
        hourly = place["hourly"]
        low, temp, dew, wind, rain = (hourly[f] for f in fields)
        out[code] = [[t, low[i], temp[i], dew[i], wind[i], rain[i + 1] if i + 1 < len(rain) else None]  # rain is for the hour before
                     for i, t in enumerate(hourly["time"]) if None not in (low[i], temp[i], dew[i], wind[i])]
    return out


def load_tafs(store, config, now, live, problems):
    """The last TAF issued before each day starts, saved as if collected when it came out."""
    zones = {}
    for code, airport in config["airports"].items():
        zones.setdefault(airport["tz"], []).append(code)
    first_start = min(start for start, _ in config["day_parts"].values())
    for zone, members in zones.items():
        for back in range(DAYS, -1, -1):
            day = (datetime.fromtimestamp(now, ZoneInfo(zone)) - timedelta(days=back)).date()
            before = report.local_time(day.isoformat(), first_start, zone) - PUBLISHED - 60
            wanted = [code for code in members if before < live[code]]
            if not wanted:
                continue
            try:
                when = datetime.fromtimestamp(before, timezone.utc).strftime("%Y%m%d_%H%M")
                for taf in get(AVIATION + "taf", {"ids": ",".join(wanted), "format": "json", "date": when}):
                    issued = datetime.fromisoformat(taf["issueTime"].replace("Z", "+00:00")).timestamp()
                    if issued <= before:
                        store.add_forecast(taf["icaoId"], "TAF", taf["rawTAF"], issued + PUBLISHED, taf)
            except Exception as error:
                problems.append(f"TAFs for {day}: {error}")


def main():
    config = json.loads((HERE / "config.json").read_text(encoding="utf-8"))
    store, now = Store(DATABASE), time.time()
    config = with_added(store, config)
    airports = config["airports"]
    metar_hours = max(1, REPORT_HOURS // len(airports))
    problems = []
    # Per airport: when the app started following it, and the past forecasts it already has.
    live = {code: now for code in airports} | {r["airport"]: r["t"] for r in store.rows(
        "SELECT airport, MIN(taken) AS t FROM forecasts WHERE source='Norway' GROUP BY airport")}
    have = {(r["airport"], r["issued"]) for r in store.rows("SELECT airport, issued FROM forecasts WHERE source='History'")}

    today = datetime.fromtimestamp(now, timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    for back in range(DAYS + max(config["forecast_columns"]) + 1, -1, -1):
        run = today - timedelta(days=back)
        issued, taken = run.strftime("%Y-%m-%dT%H:%M:%SZ"), run.timestamp() + READY_AFTER
        missing = {code: a for code, a in airports.items() if (code, issued) not in have and taken < live[code]}
        if not missing:
            continue
        try:
            for code, rows in past_run(missing, run).items():
                if rows:
                    store.add_forecast(code, "History", issued, taken, rows)
        except Exception as error:
            problems.append(f"Forecast of {run:%d %b}: {error}")
    print("Past forecasts done")

    codes, until = ",".join(airports), now
    while until > now - (DAYS + 1) * report.DAY:
        try:
            when = datetime.fromtimestamp(until, timezone.utc).strftime("%Y%m%d_%H%M")
            found = get(AVIATION + "metar", {"ids": codes, "format": "json", "hours": metar_hours, "date": when})
            store.add_metars(found)
            if len(found) >= 400:
                problems.append(f"METARs up to {when} may be incomplete ({len(found)} reports)")
        except Exception as error:
            problems.append(f"METARs up to {when}: {error}")
        until -= metar_hours * 3600
    print("METARs done")

    load_tafs(store, config, now, live, problems)
    print("TAFs done")
    print("\n".join(problems) or "No problems")


if __name__ == "__main__":
    main()
