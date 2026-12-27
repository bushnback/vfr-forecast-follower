"""One update round: save any new forecasts, TAFs and METARs for the airports being followed."""
import math
import threading
import time

from . import rules

HOUR = 3600
METARS_KEPT_DAYS = 29   # aviationweather.gov keeps about 30 days
CHUNK_HOURS = 96        # stays below its limit of 400 reports per reply
lock = threading.Lock()


def save_metars(store, sources, codes, now):
    """Fetch METARs since the last round. After a long gap, ask for one airport and a few days at a time."""
    since = store.get_meta("metars_until") or now - 3 * HOUR
    since = max(since, now - METARS_KEPT_DAYS * 24 * HOUR)
    hours = math.ceil((now - since) / HOUR) + 2  # overlap, for reports that arrive late
    if hours * len(codes) <= CHUNK_HOURS:
        store.add_metars(sources.metars(codes, hours))
    else:
        for code in codes:
            until = now
            while until > since:
                store.add_metars(sources.metars([code], CHUNK_HOURS, None if until == now else until))
                until -= CHUNK_HOURS * HOUR
    store.set_meta("metars_until", int(now))


def refresh_metars(store, sources, config):
    """The scheduled METAR round. Forecasts have their own, because a missed forecast cannot be fetched later."""
    with lock:
        save_metars(store, sources, sorted(config["airports"]), time.time())


def save_forecasts(store, sources, airports, now):
    errors = []
    for code, airport in sorted(airports.items()):
        try:
            issued, series = sources.norway(airport)
            store.add_forecast(code, "Norway", issued, now, rules.compact(series))
        except Exception as error:
            errors.append(f"Long-range forecast for {code}: {error}")
    try:
        for code, taf in sources.tafs(sorted(airports)).items():
            store.add_forecast(code, "TAF", taf["rawTAF"], now, taf)
    except Exception as error:
        errors.append(f"TAF: {error}")
    return errors


def first_weather(store, sources, code, airport):
    """For an airport being added: its last few days of METARs and its forecasts. False if it has no METARs."""
    metars = sources.metars([code], CHUNK_HOURS)
    if metars:
        store.add_metars(metars)
        save_forecasts(store, sources, {code: airport}, time.time())
    return bool(metars)


def collect(store, sources, config, metars=True):
    with lock:
        now, codes = time.time(), sorted(config["airports"])
        errors = save_forecasts(store, sources, config["airports"], now)
        try:
            if metars:
                save_metars(store, sources, codes, now)
        except Exception as error:
            errors.append(f"METAR: {error}")
        store.set_meta("last_collect", {"time": int(now), "errors": errors})
        return errors
