"""Usable daylight: from the start of morning to the end of evening civil twilight (sun 6° below the horizon)."""
import math
from datetime import date, datetime, timezone

NOON_2000 = datetime(2000, 1, 1, 12, tzinfo=timezone.utc).timestamp()


def daylight(lat, lon, day):
    """(start, end) in Unix seconds for a local date, rounded inwards to 5 minutes. None if it never gets light."""
    n = (day - date(2000, 1, 1)).days - lon / 360
    anomaly = math.radians((357.5291 + 0.98560028 * n) % 360)
    centre = 1.9148 * math.sin(anomaly) + 0.02 * math.sin(2 * anomaly) + 0.0003 * math.sin(3 * anomaly)
    longitude = math.radians((math.degrees(anomaly) + centre + 282.9372) % 360)
    noon = n + 0.0053 * math.sin(anomaly) - 0.0069 * math.sin(2 * longitude)
    tilt = math.asin(math.sin(longitude) * math.sin(math.radians(23.44)))
    phi = math.radians(lat)
    x = (math.sin(math.radians(-6)) - math.sin(phi) * math.sin(tilt)) / (math.cos(phi) * math.cos(tilt))
    if x >= 1:
        return None
    half = 0.5 if x <= -1 else math.degrees(math.acos(x)) / 360
    start, end = (NOON_2000 + (noon + k * half) * 86400 for k in (-1, 1))
    return math.ceil(start / 300) * 300, math.floor(end / 300) * 300
