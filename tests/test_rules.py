"""Run with: python -m unittest discover tests"""
import contextlib
import io
import json
import sys
import tempfile
import time
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from vfr import airports, collect, history, report, rules  # noqa: E402
from vfr.store import Store  # noqa: E402

CONFIG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
CONFIG["day_parts"] = {"Morning": ["09:00", "12:00"], "Midday": ["12:00", "15:00"], "Afternoon": ["15:00", "18:00"]}  # whatever the app uses
EASA, CASA, FAA = (CONFIG["rules"][k] for k in ("EASA", "CASA", "FAA"))
T0 = int(datetime(2027, 1, 1, tzinfo=timezone.utc).timestamp())
H = 3600


def norway(low=10, temp=20, dew=8, rain=0.0, wind=3, step=1, count=12):
    period = "next_1_hours" if step == 1 else "next_6_hours"
    return [{"time": datetime.fromtimestamp(T0 + i * step * H, timezone.utc).isoformat().replace("+00:00", "Z"),
             "data": {"instant": {"details": {"cloud_area_fraction_low": low, "air_temperature": temp,
                                              "dew_point_temperature": dew, "wind_speed": wind}},
                      period: {"details": {"precipitation_amount": rain}}}} for i in range(count)]


def guess(start=T0 + 3 * H, end=T0 + 6 * H, limits=CASA, **weather):
    return rules.guess(rules.compact(norway(**weather)), start, end, limits, CONFIG["guess"])


def metar(vis="6+", clouds=(), wind=5, t=0, **extra):
    return {"icaoId": "TEST", "obsTime": T0 + t, "rawOb": "TEST", "visib": vis,
            "clouds": [{"cover": c, "base": b} for c, b in clouds], "wspd": wind, **extra}


def group(start, end, change=None, vis="6+", clouds=(), prob=None, until=None):
    return {"timeFrom": T0 + start * H, "timeTo": T0 + end * H, "timeBec": until and T0 + until * H,
            "fcstChange": change, "probability": prob, "visib": vis, "wspd": 5, "wgst": None, "vertVis": None,
            "clouds": [{"cover": c, "base": b} for c, b in clouds]}


def taf(*groups, end=24):
    return {"validTimeFrom": T0, "validTimeTo": T0 + end * H, "rawTAF": "TAF TEST", "fcsts": list(groups)}


class Guess(unittest.TestCase):
    def test_clear_dry_day_is_likely(self):
        self.assertEqual(guess()["call"], "likely")

    def test_heavy_low_cloud_matters_only_with_a_low_base(self):
        self.assertEqual(guess(low=100)["call"], "likely")                      # base well above the limit
        self.assertEqual(guess(low=100, temp=12, dew=9)["call"], "unlikely")    # 1,200 ft base

    def test_every_guess_is_likely_or_unlikely(self):
        self.assertEqual(guess(low=60)["call"], "likely")                       # broken cloud, but high enough
        self.assertEqual(guess(low=60, temp=12, dew=9)["call"], "unlikely")     # 1,200 ft base
        self.assertEqual(guess(low=60, rain=1)["call"], "unlikely")
        self.assertEqual(guess(temp=8.5, dew=8, wind=1)["call"], "unlikely")    # mist

    def test_a_low_base_or_rain_does_not_matter_without_cloud(self):
        self.assertEqual(guess(low=0, temp=12, dew=9)["call"], "likely")
        self.assertEqual(guess(low=20, rain=1)["call"], "likely")

    def test_very_damp_air_without_cloud_is_likely_but_barely(self):
        damp = guess(low=0, temp=-0.5, dew=-0.9, wind=3.94)                     # Helsinki, 29 Dec 2026: it was not VFR
        self.assertEqual((damp["call"], damp["damp"]), ("likely", True))
        for days in (1, 3, 5, 7, 9):
            self.assertLessEqual(rules.certainty(damp["strength"], days * 24), 0.55)
        self.assertEqual(rules.certainty(damp["strength"], 5 * 24), 0.55)
        calm = guess(low=0, temp=-0.5, dew=-0.9, wind=1)                        # the mist rule still decides
        self.assertEqual((calm["call"], calm["damp"]), ("unlikely", True))
        self.assertFalse(guess(low=100, temp=1, dew=0.6)["damp"])               # with cloud the base estimate says it
        self.assertFalse(guess(low=0, temp=3, dew=2)["damp"])

    def test_ceiling_minimum_of_the_rule_set_matters(self):
        self.assertEqual(guess(low=60, temp=12.5, dew=8, limits=CASA)["call"], "unlikely")  # 1,800 ft base
        self.assertEqual(guess(low=60, temp=12.5, dew=8, limits=EASA)["call"], "likely")

    def test_six_hour_steps_spread_the_rain(self):
        self.assertEqual(guess(T0 + 6 * H, T0 + 9 * H, step=6, rain=6)["signals"]["rain"]["value"], 1.0)

    def test_only_values_that_were_sent_are_used(self):
        rows = [[T0 + h * H, low, temp, 5, 3, 0] for h, low, temp in ((0, 0, 10), (6, 20, 12), (12, 60, 16))]
        def at(first, last, opening=True):
            return rules.guess(rows, T0 + first * H, T0 + last * H, EASA, CONFIG["guess"], opening)
        self.assertEqual((at(5, 8)["temp"], at(5, 8)["times"]), ([12, 12], [T0 + 6 * H]))   # one value
        self.assertEqual((at(5, 13)["temp"], at(5, 13)["low_cloud"]), ([12, 16], [20, 60]))  # two: a range
        self.assertEqual(at(3, 6)["times"], [T0 + 6 * H])  # on a boundary: the part that ends there
        self.assertIsNone(at(6, 9, opening=False))         # not the one that starts
        self.assertEqual(at(6, 9)["times"], [T0 + 6 * H])  # unless the day starts there
        self.assertIsNone(at(8, 11))                                                         # none

    def test_rain_after_the_period_does_not_count(self):
        rows = [[T0, 50, 10, 5, 3, 0.2], [T0 + 6 * H, 50, 10, 5, 3, 3.0], [T0 + 12 * H, 50, 10, 5, 3, 0]]
        rain = lambda first, last: rules.guess(rows, T0 + first * H, T0 + last * H, EASA, CONFIG["guess"])["signals"]["rain"]["value"]
        self.assertEqual((rain(3, 6), rain(6, 9)), (0.2, 3.0))

    def test_archive_is_cut_back_to_the_live_steps(self):
        rows = [[T0 + h * H, 0, 10, 5, 3, 1.0 if h == 13 else 0] for h in range(24)]
        out = rules.as_sent(rows, T0 + 6 * H)
        self.assertEqual([(r[0] - T0) // H for r in out], [0, 1, 2, 3, 4, 5, 6, 12, 18])
        self.assertAlmostEqual(out[7][5], 1 / 6, 3)

    def test_slot_past_the_end_of_the_feed_has_no_guess(self):
        self.assertIsNone(guess(start=T0 + 12 * H, end=T0 + 15 * H))


class Verdict(unittest.TestCase):
    def result(self, limits, *reports):
        return rules.verdict(reports, limits)["result"]

    def test_limits(self):
        self.assertEqual(self.result(EASA, metar(3.11, [("BKN", 1500)])), "vfr")
        self.assertEqual(self.result(EASA, metar(3.0)), "not_vfr")
        self.assertEqual(self.result(FAA, metar(3.0, [("OVC", 1000)])), "vfr")
        self.assertEqual(self.result(CASA, metar(clouds=[("BKN", 1900)])), "not_vfr")

    def test_scattered_cloud_is_not_a_ceiling(self):
        self.assertEqual(self.result(CASA, metar(clouds=[("SCT", 300)])), "vfr")

    def test_mixed_and_missing(self):
        self.assertEqual(self.result(EASA, metar(), metar(1)), "partly")
        self.assertEqual(self.result(EASA), "no_data")
        self.assertEqual(self.result(EASA, metar(clouds=[("BKN", None)])), "no_data")

    def test_worst_figures_are_reported(self):
        out = rules.verdict([metar(3.11, [("BKN", 2500)], wind=5), metar("6+", [("OVC", 1800)], wind=12, wgst=22)], EASA)
        self.assertEqual([out[k] for k in ("visibility_m", "ceiling_ft", "wind_kt", "gust_kt")], [5005, 1800, 12, 22])
        self.assertIsNone(rules.verdict([metar()], EASA)["ceiling_ft"])

    def test_obscured_sky(self):
        self.assertEqual(self.result(FAA, metar("6+", [("OVX", None)], vertVis=2)), "not_vfr")

    def test_personal_wind_limit(self):
        self.assertEqual(self.result({**EASA, "max_wind_kt": 15}, metar(wind=20)), "not_vfr")


class Taf(unittest.TestCase):
    def read(self, *groups):
        return rules.read_taf(taf(*groups), T0 + 9 * H, T0 + 12 * H, EASA)

    def test_good_then_tempo(self):
        self.assertEqual(self.read(group(0, 24))["call"], "likely")
        out = self.read(group(0, 24), group(10, 14, "TEMPO", "", [("BKN", 600)], prob=30))
        self.assertEqual((out["call"], out["temporary"][0]["type"]), ("likely", "PROB30 TEMPO"))
        self.assertLess(out["certainty"], self.read(group(0, 24))["certainty"])
        self.assertEqual((out["visibility_m"], out["ceiling_ft"]), (None, None))
        self.assertEqual(self.read(group(0, 24, vis=3.11, clouds=[("OVC", 400)]))["ceiling_ft"], 400)

    def test_tempo_outside_the_slot_is_ignored(self):
        self.assertEqual(self.read(group(0, 24), group(13, 16, "TEMPO", 1))["call"], "likely")

    def test_change_during_the_slot(self):
        self.assertEqual(self.read(group(0, 11), group(11, 24, "FM", 1))["call"], "unlikely")

    def test_old_weather_may_last_until_a_becoming_change_ends(self):
        self.assertEqual(self.read(group(0, 8, vis=1), group(8, 24, "BECMG", until=10))["call"], "unlikely")
        self.assertEqual(self.read(group(0, 8, vis=1), group(8, 24, "BECMG", until=9))["call"], "likely")

    def test_taf_must_cover_the_slot(self):
        self.assertIsNone(rules.read_taf(taf(group(0, 11), end=11), T0 + 9 * H, T0 + 12 * H, EASA))


class FakeSources:
    def __init__(self, tafs=None, reports=()):
        self.forecast, self.reports, self.asked = tafs or {}, list(reports), []

    def norway(self, airport):
        raise OSError("offline")

    def tafs(self, stations):
        return self.forecast

    def metars(self, stations, hours, until=None):
        self.asked.append((len(stations), hours))
        return self.reports


class Following(unittest.TestCase):
    """Helsinki on 1 January 2027: 09:00 there is 07:00 UTC."""

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.store = Store(Path(self.folder.name) / "t.db")
        self.morning = report.local_time("2027-01-01", "09:00", "Europe/Helsinki")

    def tearDown(self):
        self.folder.cleanup()

    def save(self, days_before, **weather):
        first = self.morning - days_before * 86400
        rows = [[first + i * H - H, weather.get("low", 10), weather.get("temp", 20), weather.get("dew", 8), 3, 0.0] for i in range(days_before * 24 + 24)]
        self.store.add_forecast("EFHK", "Norway", str(days_before), first, rows)

    def day(self, now, limits=EASA):
        found = report.airport_view(self.store, CONFIG, "EFHK", limits, now)
        return next(d for d in found if d["date"] == "2027-01-01")

    def reports(self, **changes):
        return [{**metar(**changes), "icaoId": "EFHK", "obsTime": self.morning + i * 1800 + 1200} for i in range(6)]

    def test_history_builds_up_and_taf_takes_over(self):
        self.save(5, low=90, temp=12, dew=10)
        self.save(3)
        t = taf(group(0, 24, vis=1))
        self.store.add_forecast("EFHK", "TAF", "a", self.morning - 5 * H, t)
        self.store.add_forecast("EFHK", "Norway", "late", self.morning - 4 * H, [[self.morning - 9 * H + i * H, 10, 20, 8, 3, 0] for i in range(30)])
        morning = self.day(self.morning - 3 * H)["parts"][0]
        self.assertEqual([(h["source"], h["call"]) for h in morning["history"]],
                         [("Norway", "unlikely"), ("Norway", "likely"), ("TAF", "unlikely")])
        json.dumps(morning, allow_nan=False)  # the page cannot read infinity

    def test_parts_only_where_the_forecast_has_them(self):
        self.save(1)  # hourly
        first = self.morning - 5 * 86400
        rows = [[first + i * 6 * H + 2 * H, 10, 20, 8, 3, 0.0] for i in range(24)]  # one value in the morning, one in the afternoon
        self.store.add_forecast("EFHK", "Norway", "far", first, rows)
        day = self.day(self.morning - H)
        parts = day["parts"]
        self.assertEqual(len(day["stages"][1]["parts"]), len(parts))
        far = day["stages"][5]
        self.assertEqual(([p["start"] for p in far["parts"]], len(far["forecasts"]), far["call"]),
                         ([parts[0]["start"], parts[2]["start"]], 1, "likely"))  # only the parts that were sent
        self.assertTrue(parts[1]["history"][0]["whole_day"])  # a part without a value can still be booked

    def test_vfr_hours_ignore_short_dips(self):
        def at(minutes, vis):
            return {**metar(vis), "icaoId": "EFHK", "obsTime": self.morning + minutes * 60}
        self.store.add_metars([at(0, "6+"), at(31, 1), at(47, "6+"), at(60, "6+"), at(120, 1), at(150, 1), at(180, "6+"), at(210, "6+")])
        weather = report.Weather(self.store, "EFHK", CONFIG)
        def hours(now, last=5):
            out = weather.vfr_hours(self.morning, self.morning + last * H, EASA, "Europe/Helsinki", self.morning + now * H)
            return [[(a - self.morning) / H, (b - self.morning) / H, good] for a, b, good in out["periods"]], out["hours"]
        self.assertEqual(hours(9), ([[0, 2, True], [2, 3, False], [3, 5, True]], 5))
        self.assertEqual(hours(1.6), ([[0, 1, True]], 1))  # only finished hours
        out = weather.vfr_hours(self.morning + 600, self.morning + 5 * H - 600, EASA, "Europe/Helsinki", self.morning + 9 * H)
        self.assertEqual(out["periods"], [[self.morning + H, self.morning + 2 * H, True], [self.morning + 2 * H, self.morning + 3 * H, False],
                                          [self.morning + 3 * H, self.morning + 4 * H, True]])

    def test_partial_taf_beats_a_same_day_norway_forecast(self):
        rows = [[self.morning - 9 * H + i * H, 10, 20, 8, 3, 0] for i in range(30)]
        self.store.add_forecast("EFHK", "Norway", "today", self.morning + H, rows)
        self.store.add_forecast("EFHK", "TAF", "a", self.morning + H, taf(group(0, 24, vis=1)))
        self.assertEqual(self.day(self.morning + 2 * H)["stages"][1]["source"], "TAF")

    def test_verdict_booking_and_analysis(self):
        self.save(5)
        self.store.add_metars(self.reports())
        now = self.morning + 4 * H
        self.assertEqual(self.day(now)["parts"][0]["verdict"]["result"], "vfr")
        self.assertIsNone(self.day(now)["parts"][1]["verdict"])
        self.assertEqual(self.day(now)["parts"][0]["actual"]["total"], 6)
        self.assertIsNone(self.day(now)["parts"][1]["actual"])
        self.assertEqual(self.day(now)["actual"]["wind_kt"], 5)
        self.assertEqual(report.current_weather(self.store, "EFHK", EASA, now)["result"], "vfr")
        self.assertIsNone(report.current_weather(self.store, "YSSY", EASA, now))
        slot = {"airport": "EFHK", "start": self.morning, "end": self.morning + 3 * H, "rules": EASA, "created": int(time.time())}
        booking = report.bookings_view(self.store, CONFIG, [dict(slot)], now)[0]
        self.assertEqual((booking["verdict"]["result"], booking["latest"]["call"]), ("vfr", "likely"))
        out = report.analysis(self.store, CONFIG, now, bookings=[slot])
        self.assertEqual((out["counts"]["vfr"], out["judged"]), (1, 1))
        self.assertEqual(out["stages"], [{"stage": 5, "calls": {"likely": {"total": 1, "windows": 1}}, "total": 1, "right": 1}])
        self.assertEqual(sum(x["total"] for x in out["sureness"]), 1)

    def test_columns_then_the_result(self):
        self.save(5, low=90, temp=12, dew=10)
        self.save(4)  # the 5-day column keeps its earliest day
        self.save(6)  # nearest column above: 7
        self.save(1)  # replaced by the TAF, which covers the whole day
        self.store.add_forecast("EFHK", "TAF", "a", self.morning - 5 * H, taf(group(0, 24, vis=1)))
        self.store.add_metars([{**metar(1 if i < 4 else "6+"), "icaoId": "EFHK", "obsTime": self.morning + i * 1800} for i in range(14)])
        now = self.morning + 10 * H
        day = self.day(now)
        self.assertEqual({k: v["call"] for k, v in day["stages"].items()}, {7: "likely", 5: "unlikely", 1: "unlikely"})
        self.assertEqual((day["stages"][7]["days"], day["stages"][1]["source"]), (6, "TAF"))
        self.assertEqual((day["verdict"]["result"], day["verdict"]["good"]), ("partly", 10))
        out = report.analysis(self.store, CONFIG, now, "EFHK")
        first = next(c for c in out["stages"] if c["stage"] == 7)
        self.assertEqual(out["counts"]["partly"], 1)
        self.assertEqual((first["calls"]["likely"], first["right"], out["with_window"]), ({"total": 1, "windows": 1}, 1, 1))

    def test_a_half_fetched_day_is_not_finished(self):
        self.save(1)
        self.store.add_metars([{**metar(), "icaoId": "EFHK", "obsTime": self.morning + i * 900} for i in range(14)])
        self.store.set_meta("metars_until", self.morning + int(3.5 * H))
        evening = self.day(self.morning + 10 * H)
        self.assertIsNone(evening["verdict"])
        self.assertLessEqual(evening["vfr"]["periods"][-1][1], self.morning + 4 * H)
        self.assertEqual(report.analysis(self.store, CONFIG, self.morning + 10 * H, "EFHK")["judged"], 0)
        self.store.set_meta("metars_until", self.morning + 10 * H)
        self.assertIsNotNone(self.day(self.morning + 10 * H)["verdict"])

    def test_scheduled_forecasts_leave_the_metars_alone(self):
        sources = FakeSources({}, self.reports())
        collect.collect(self.store, sources, CONFIG, metars=False)
        self.assertEqual(sources.asked, [])
        collect.collect(self.store, sources, CONFIG)
        self.assertEqual(len(sources.asked), 1)

    def test_changing_the_rules_judges_the_same_reports_again(self):
        self.save(1)
        self.store.add_metars(self.reports(clouds=[("BKN", 1200)]))
        now = self.morning + 4 * H
        self.assertEqual(self.day(now, EASA)["parts"][0]["verdict"]["result"], "not_vfr")
        self.assertEqual(self.day(now, FAA)["parts"][0]["verdict"]["result"], "vfr")

    def test_missing_metars_wait_a_day_before_giving_up(self):
        self.save(1)
        self.assertIsNone(self.day(self.morning + 5 * H)["parts"][0]["verdict"])
        self.assertEqual(self.day(self.morning + 30 * H)["parts"][0]["verdict"]["result"], "no_data")

    def test_unlikely_says_why(self):
        self.assertEqual(guess(low=60, temp=12, dew=9, limits=CASA)["reasons"], {"cloud_base": [1200, 2000]})
        self.assertEqual(guess(low=0)["reasons"], {})

    def test_temperature_and_dew_point_are_passed_on(self):
        out = guess(temp=12.34, dew=-1.5)
        self.assertEqual((out["temp"], out["dew"]), ([12.3, 12.3], [-1.5, -1.5]))
        out = rules.verdict([metar(temp=4, dewp=2), metar(temp=6, dewp=None)], EASA)
        self.assertEqual((out["temp"], out["dew"]), ([4, 6], [2, 2]))
        low, lower = guess(low=60, temp=12, dew=9), guess(low=60, temp=12, dew=10)
        self.assertEqual(rules.merge_reasons([low, lower, guess(low=0)]), {"cloud_base": [800, 2000]})

    def test_looking_at_an_airport_fetches_its_newest_metar_and_taf(self):
        class Source:
            hours, broken = None, False
            def metars(self, codes, hours, until=None, cache=None):
                self.hours = hours
                if self.broken:
                    raise OSError("no answer")
                return [{**metar(t=5 * H), "icaoId": codes[0]}]
            def tafs(self, codes, cache=None):
                return {codes[0]: {**taf(group(0, 24)), "rawTAF": "NEW", "issueTime": "2027-01-01T05:00:00Z"}}
        with tempfile.TemporaryDirectory() as folder:
            store, source = Store(Path(folder) / "t.db"), Source()
            store.set_meta("metars_until", T0 - 4 * H)
            self.assertTrue(collect.refresh_airport(store, source, "EFHK", T0 + 5 * H))
            self.assertEqual(source.hours, 11)  # back to the last round, and 2 hours more
            self.assertEqual(store.get_meta("metars_until"), T0 - 4 * H)  # the other airports still need theirs
            self.assertEqual(report.current_taf(store, "EFHK", T0 + 5 * H)["raw"], "NEW")
            self.assertEqual(len(store.metars("EFHK")), 1)
            self.assertFalse(collect.refresh_airport(store, source, "EFHK", T0 + 5 * H))  # nothing new
            source.broken = True
            self.assertTrue(collect.refresh_airport(store, source, "YSSY", T0 + 5 * H))  # the TAF still arrives

    def test_next_metar_follows_the_airports_rhythm(self):
        m = 60
        self.assertIsNone(report.metar_due(self.store, "EFHK", T0))
        def send(code, *minutes, kind="METAR"):
            self.store.add_metars([{**metar(), "icaoId": code, "obsTime": T0 + x * m, "metarType": kind} for x in minutes])
        send("EFHK", 20, 50, 80, 110)
        self.assertEqual(report.metar_due(self.store, "EFHK", T0 + 112 * m), T0 + 149 * m)
        self.assertEqual(report.metar_due(self.store, "EFHK", T0 + 165 * m), T0 + 149 * m)  # late
        self.assertEqual(report.metar_due(self.store, "EFHK", T0 + 170 * m), T0 + 179 * m)  # not coming
        send("KJFK", 51, 111, 171)
        self.assertEqual(report.metar_due(self.store, "KJFK", T0 + 172 * m), T0 + 240 * m)
        send("YSSY", 0, 30, 60, 90)
        send("YSSY", 92, 94, 97, 99, 101, kind="SPECI")  # extra reports don't change the rhythm
        self.assertEqual(report.metar_due(self.store, "YSSY", T0 + 102 * m), T0 + 129 * m)

    def test_latest_taf_is_shown_until_it_runs_out(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Store(Path(folder) / "t.db")
            self.assertIsNone(report.current_taf(store, "EFHK", T0))
            for name, taken in (("OLD", T0), ("NEW", T0 + 6 * H)):
                store.add_forecast("EFHK", "TAF", name, taken, {**taf(group(0, 24)), "rawTAF": name, "issueTime": "2027-01-01T00:00:00Z"})
            store.add_forecast("EFHK", "Norway", "x", T0 + 7 * H, [])
            self.assertEqual(report.current_taf(store, "EFHK", T0 + 8 * H), {"raw": "NEW", "issued": T0, "from": T0, "to": T0 + 24 * H})
            self.assertIsNone(report.current_taf(store, "EFHK", T0 + 24 * H))
            self.assertIsNone(report.current_taf(store, "YSSY", T0 + 8 * H))

    @staticmethod
    def hours(calls, own=True):
        return [{"start": T0 + i * H, "end": T0 + (i + 1) * H, "call": {"L": "likely", "C": "close", "U": "unlikely"}[c], "certainty": 0.8 if c == "L" else 0.6,
                 "near": 1400 if c == "C" else None, "scattered": None, "own": own} for i, c in enumerate(calls)]

    def test_good_hours_are_not_outvoted(self):
        for calls, expected in (("UUUUUUULL", "likely"), ("UUUUUUUUL", "unlikely"), ("LULULULUL", "unlikely"), ("UUUUUUUCL", "close"),
                                ("CCCCCCCCC", "close"), ("LLLLLLLLL", "likely"), ("UUUUUUUUU", "unlikely"), ("L", "likely")):
            self.assertEqual(rules.outlook(self.hours(calls), 1500)["call"], expected, calls)
        out = rules.outlook(self.hours("UCCLLL"), 1500)
        self.assertEqual(out["runs"], [[T0, T0 + H, "unlikely"], [T0 + H, T0 + 3 * H, "close"], [T0 + 3 * H, T0 + 6 * H, "likely"]])
        self.assertEqual((out["certainty"], out["near"], out["hourly"]), (0.8, [1400, 1400, 1500], True))
        self.assertIsNone(rules.outlook(self.hours("CCC"), 1500)["certainty"])
        self.assertFalse(rules.outlook(self.hours("LLL", own=False), 1500)["hourly"])

    def test_close_call_is_only_about_the_cloud_height(self):
        def near(ceiling, vis="6+"):
            return rules.read_taf(taf(group(0, 24, vis=vis, clouds=[("BKN", ceiling)])), T0 + 9 * H, T0 + 12 * H, EASA)["near"]
        self.assertEqual([near(c) for c in (1100, 1200, 1400, 1500, 1700, 1800)], [None, 1200, 1400, 1500, 1700, None])
        self.assertIsNone(near(1400, vis=1))  # the visibility breaks a limit as well
        self.assertEqual(guess(low=60, temp=12.2, dew=8)["near"], 1600)
        self.assertIsNone(guess(low=60, temp=12.2, dew=8, rain=1.0)["near"])
        self.assertIsNone(guess(low=10, temp=12.2, dew=8)["near"])  # too little cloud for its height to matter

    def test_some_low_cloud_below_the_minimum_is_a_close_call(self):
        """Helsinki on 4 January 2027: 96% low cloud in the morning, 36% at midday, both with a low estimated base."""
        start = CONFIG["guess"]["close_call_from_low_cloud_pct"]
        self.assertEqual(guess(low=36, temp=-1.3, dew=-3.8, limits=EASA)["scattered"], [36, 1000])
        self.assertIsNone(guess(low=start - 1, temp=-1.3, dew=-3.8, limits=EASA)["scattered"])
        self.assertIsNone(guess(low=36, temp=6, dew=0, limits=EASA)["scattered"])   # high enough
        self.assertIsNone(guess(low=96, temp=-1.3, dew=-3.8, limits=EASA)["scattered"])  # so much cloud is unlikely VFR
        first = self.morning - 5 * 86400
        rows = [[first + i * 6 * H + 2 * H, 96, -0.8, -2, 2.5, 0.0] for i in range(24)]
        rows[21][1:4] = [36, -1.3, -3.8]
        self.store.add_forecast("EFHK", "Norway", "far", first, rows)
        stage = self.day(self.morning - H)["stages"][5]
        self.assertEqual((stage["call"], stage["scattered"], stage["certainty"]), ("close", [36, 1000, 1500], None))

    def test_afternoon_window_shows_in_the_day_and_its_parts(self):
        """Helsinki on 30 December 2026: below the minimum at first, good from midday on."""
        first = (self.morning - T0) // H  # the day is 09:00-18:00
        self.store.add_forecast("EFHK", "TAF", "a", self.morning - H, taf(group(first - 2, first + 4, clouds=[("BKN", 800)]), group(first + 4, 30, "FM"), end=30))
        self.store.add_metars([{**metar(clouds=[("BKN", 800)] if i < 8 else []), "icaoId": "EFHK", "obsTime": self.morning + i * 1800} for i in range(20)])
        now = self.morning + 10 * H
        stage = self.day(now)["stages"][1]
        self.assertEqual(stage["call"], "likely")
        self.assertEqual([(b - a) // H for a, b, _ in stage["runs"]], [4, 5])
        self.assertEqual([p["call"] for p in stage["parts"]], ["unlikely", "likely", "likely"])  # midday: one bad hour, then two good ones
        self.assertEqual(self.day(now)["parts"][1]["latest"]["call"], "likely")  # a followed slot says the same
        out = report.analysis(self.store, CONFIG, now, "EFHK")
        self.assertEqual((out["with_window"], out["stages"][0]["right"]), (1, 1))

    def test_close_calls_are_neither_right_nor_wrong(self):
        self.store.add_forecast("EFHK", "TAF", "a", self.morning - H, taf(group(0, 24, clouds=[("BKN", 1400)])))
        self.store.add_metars([{**metar(), "icaoId": "EFHK", "obsTime": self.morning + i * 1800} for i in range(20)])
        out = report.analysis(self.store, CONFIG, self.morning + 10 * H, "EFHK")
        self.assertEqual(out["stages"], [{"stage": 1, "calls": {"close": {"total": 1, "windows": 1}}, "total": 0, "right": 0}])
        self.assertEqual(out["sureness"], [])

    def test_six_hourly_forecast_gives_no_times(self):
        first = self.morning - 7 * 86400
        self.store.add_forecast("EFHK", "Norway", "far", first, [[first + i * 6 * H + 2 * H, 10, 20, 8, 3, 0.0] for i in range(32)])
        stage = self.day(self.morning - H)["stages"][7]
        self.assertEqual((stage["call"], stage["hourly"]), ("likely", False))

    def test_trend_knows_close_calls(self):
        self.assertEqual([report.trend(x) for x in (["unlikely", "close"], ["likely", "close"], ["close", "likely"])], ["improving", "worsening", "improving"])

    def test_certainty_grows_with_clear_signals_and_shrinks_with_days_ahead(self):
        clear, cloudy = guess(low=0)["strength"], guess(low=60)["strength"]
        self.assertGreater(clear, cloudy)
        self.assertEqual(rules.certainty(clear, 24), 0.95)
        steps = [rules.certainty(clear, d * 24) for d in (1, 3, 5, 7, 9)]
        self.assertEqual(steps, sorted(steps, reverse=True))
        self.assertGreaterEqual(rules.certainty(0, 240), 0.5)

    def test_one_source_failing_does_not_stop_the_others(self):
        sources = FakeSources({"EFHK": taf(group(0, 24))}, self.reports())
        errors = collect.collect(self.store, sources, CONFIG)
        self.assertEqual(len(errors), 3)
        self.assertEqual(len(self.store.forecasts("EFHK")), 1)
        self.assertEqual(len(self.store.metars("EFHK")), 6)

    def test_long_gap_is_fetched_in_pieces(self):
        self.store.set_meta("metars_until", time.time() - 10 * 86400)
        sources = FakeSources()
        collect.save_metars(self.store, sources, ["EFHK", "YSSY"], time.time())
        self.assertEqual(sources.asked, [(1, 96)] * 6)


class Day(unittest.TestCase):
    def test_the_day_is_the_same_in_the_dark(self):
        for airport, zone in (("EFHK", "Europe/Helsinki"), ("YSSY", "Australia/Sydney")):
            for day in (date(2026, 12, 27), date(2027, 6, 21)):
                parts = report.day_parts(CONFIG["airports"][airport], day, CONFIG)
                self.assertEqual((parts[0]["start"], parts[-1]["end"]),
                                 (report.local_time(day, "09:00", zone), report.local_time(day, "18:00", zone)))


class AirportTest(unittest.TestCase):
    LISTED = {"ENGM": ("OSLO GARDERMOEN AIRPORT", "NO", "T"), "KJFK": ("NEW YORK/JOHN F KENNEDY INTL ", "US", "T"),
              "RJTT": ("TOKYO INTERNATIONAL", "JP", "T"), "EFSI": ("SEINAJOKI AIRPORT", "FI", None)}

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.store = Store(Path(self.folder.name) / "test.db")
        self.config = airports.with_added(self.store, CONFIG)
        airports.wrong.clear()
        airports.tries.clear()
        airports.questions.clear()

    def airport(self, code):
        if code in self.LISTED:
            name, country, tower = self.LISTED[code]
            return {"icaoId": code, "name": name, "country": country, "tower": tower, "lat": 60.0, "lon": 11.0, "elev": 204}

    def time_zone(self, airport):
        return "Europe/Oslo"

    def metars(self, codes, hours):
        return [{**metar(), "icaoId": codes[0]}]

    def norway(self, airport):
        return "2027-01-01T00:00:00Z", norway()

    def tafs(self, codes):
        return {}

    def add(self, code, wrong=0):
        key = airports.ask()["id"]
        return airports.add(self.store, self, self.config, {"code": code, "question": key, "answer": f"{airports.questions[key][0] + wrong} ft"})

    def test_add_and_remove(self):
        self.assertEqual(self.add(" engm "), "ENGM")
        saved = airports.with_added(self.store, CONFIG)["airports"]  # as after a restart
        self.assertEqual(saved, self.config["airports"])
        self.assertEqual((saved["ENGM"]["name"], saved["ENGM"]["rules"], saved["ENGM"]["tz"]), ("Oslo Gardermoen ENGM", "EASA", "Europe/Oslo"))
        self.add("KJFK")
        self.assertEqual((self.config["airports"]["KJFK"]["name"], self.config["airports"]["KJFK"]["rules"]), ("New York KJFK", "FAA"))
        for code in ("EFHK", "YSSY", "YSCB", "XXXX"):  # permanent, unknown
            with self.assertRaises(ValueError):
                airports.remove(self.store, self.config, code)
        airports.remove(self.store, self.config, "ENGM")
        self.assertEqual(set(self.config["airports"]), {*CONFIG["airports"], "KJFK"})

    def test_past_weather_loads_once_for_added_airports(self):
        now, asked, broken = time.time(), [], [True]

        def get(url, params):
            asked.append(params.get("ids") or "forecast")
            if broken[0]:
                raise OSError("offline")
            if url == history.RUNS:
                start = datetime.fromisoformat(params["run"]).replace(tzinfo=timezone.utc).timestamp()
                hours = [int(start) + i * H for i in range(264)]
                return {"hourly": {"time": hours, **{f: [5] * 264 for f in params["hourly"].split(",")}}}
            return [{**metar(), "icaoId": "ENGM"}] if url.endswith("metar") else []

        real, history.get = history.get, get
        self.addCleanup(setattr, history, "get", real)
        load = lambda when: history.load_waiting(self.store, self.config, set(CONFIG["airports"]), when)
        self.assertEqual(load(now), [])
        self.add("ENGM")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(load(now), ["ENGM"])
        self.assertEqual(load(now + 60), [])  # failed: not again straight away
        broken[0] = False
        self.assertEqual(load(now + 2 * H), ["ENGM"])
        self.assertEqual(set(asked), {"ENGM", "forecast"})  # the other airports are left alone
        found = self.store.rows("SELECT COUNT(*) AS n FROM forecasts WHERE airport='ENGM' AND source='History'")[0]["n"]
        self.assertGreaterEqual(found, 38)
        self.assertEqual(load(now + 99 * H), [])  # done
        airports.remove(self.store, self.config, "ENGM")
        self.add("ENGM")
        self.assertEqual(history.waiting(self.store, self.config, set(CONFIG["airports"]), now + 99 * H), ["ENGM"])

    def test_refused(self):
        for code in ("RJTT", "EFSI", "EFHK", "ZZZZ", "JFK", "", "A&B="):  # abroad, no tower, there already, unknown, not a code
            with self.assertRaises(ValueError):
                self.add(code)
        self.assertEqual(self.config["airports"], CONFIG["airports"])

    def test_question(self):
        with self.assertRaises(ValueError):
            self.add("ENGM", wrong=1)
        key = airports.ask()["id"]
        answer = airports.questions[key][0]
        airports.check_answer(key, answer)
        for again in ((key, answer), ("made up", ""), (None, None)):  # used once only
            with self.assertRaises(ValueError):
                airports.check_answer(*again)
        for _ in range(4):
            with self.assertRaises(ValueError):
                self.add("ENGM", wrong=1)
        with self.assertRaisesRegex(ValueError, "Too many"):
            self.add("ENGM")
        key = airports.ask()["id"]  # another visitor is not affected
        airports.check_answer(key, airports.questions[key][0], "someone else")

    def test_limits(self):
        full = {**self.config, "max_added_airports": 0}
        with self.assertRaisesRegex(ValueError, "full"):
            airports.add(self.store, self, full, {"code": "ENGM"})
        with self.assertRaisesRegex(ValueError, "Too many attempts"):
            for _ in range(20):
                try:
                    self.add("ZZZZ")
                except ValueError as error:
                    if "know" not in str(error):
                        raise
        for _ in range(airports.QUESTIONS_KEPT + 50):
            airports.ask()
        self.assertEqual(len(airports.questions), airports.QUESTIONS_KEPT)


if __name__ == "__main__":
    unittest.main()
