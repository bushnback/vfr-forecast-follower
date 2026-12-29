"""Fill weather.db with about 4 weeks of past weather for every airport. Running it again adds only what is missing.

    python3 load_history.py

Airports added in the app get theirs by themselves. See vfr/history.py for the sources.
"""
import json
import time
from pathlib import Path

from vfr import history
from vfr.airports import with_added
from vfr.store import DATABASE, Store

if __name__ == "__main__":
    store = Store(DATABASE)
    config = json.loads((Path(__file__).resolve().parent / "config.json").read_text(encoding="utf-8"))
    print("Loading. This takes a few minutes.")
    print("\n".join(history.load(store, with_added(store, config), time.time())) or "No problems")
