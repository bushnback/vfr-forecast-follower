# VFR Forecast Follower

Ever had to book a plane in advance and had to take a guess at the weather? This tool allows you to follow weather at an airport over different time horizons and see how your predictions go.

**Try it:** https://vfr.infusion-dev.party

Follow an airport and watch each day's VFR outlook firm up, from about 9 days out until METARs show what really happened. Each date is a row: what was forecast 10, 7, 5, 3, 2 and 1 day before, then the actual weather, each with a VFR verdict. Open a day to follow the morning, midday or afternoon as a slot.

## Run it on a computer

Python 3.10 or later on Linux, Mac or Windows. There is nothing to install on Linux and Mac.

    python3 app.py

On Windows use `python app.py`, after running `pip install -r requirements.txt` once. Then open http://localhost:8765. Add `--no-browser` to stop it opening a browser.

The app collects forecasts every 6 hours and METARs every 3 hours **while it is running**, and at start-up if it missed a round. *Update now* fetches both at once, at most every 20 minutes. Opening an airport also fetches its newest METAR and TAF, and an open page does so again when that airport's next METAR is due, at most every 5 minutes. Forecasts missed while it is off cannot be recovered. METARs can, for about 29 days.

To collect without leaving it open, schedule `python3 app.py collect`, for example with cron:

    15 */6 * * * cd /path/to/vfr-forecast-follower && python3 app.py collect

Everything is saved in `weather.db`. Copy the whole folder to move to another computer.

## Run it on a server, in a container

With Docker and its Compose plugin, in this folder:

    cp .env.example .env        # then add your contact details
    docker compose up -d --build

It restarts with the server and keeps its data in the volume `weather`. To install a newer version, see [Update the server](#update-the-server).

**The app has no login.** It treats two kinds of visitor differently:

- **You**, when you open it at `localhost:8765`: you can also remove added airports.
- **Everyone else**, at an address in `VFR_ADDRESS`: they can look, use *Update now*, follow slots and add airports after the pilot question. The slots someone follows, and their comments on them, are saved in their own browser, so nobody sees another person's. Comments are not sent to the server. Attempts to add airports are limited per visitor, and `max_added_airports` in `config.json` limits the total.

By default only the server itself can reach it. Ways to open it:

- **Just you**, from your own computer: `ssh -L 8765:localhost:8765 your-server`, then http://localhost:8765. Nothing to change.
- **Your home network**: in `.env` set `VFR_PUBLISH` to the server's address, such as `192.168.1.20`, and `VFR_ADDRESS` to `192.168.1.20:8765`. Docker opens the port past firewalls such as ufw.
- **The internet**: put a Cloudflare Tunnel or a reverse proxy with HTTPS (Caddy, nginx, Traefik) in front of `http://localhost:8765`, and set `VFR_ADDRESS` to the public name, such as `vfr.example.com`. The proxy must pass on that host name. Visitors are told apart by the `Cf-Connecting-Ip` header that Cloudflare sets; behind another proxy they share one limit unless it sets that header.

**Visits.** Behind Cloudflare, the app writes a line to `visits.log`, next to the database, each time someone opens the page: address, time, referring page, browser and country. Files are kept for 30 days. Nothing is logged for visits that did not come through Cloudflare. To read it: `docker compose exec app sh -c 'cat /data/visits.log*'`. If you make a private page from it, a small *Stats* link in the corner of the app can open it: `docker compose exec app python -c "from vfr.store import *; Store(DATABASE).set_meta('stats_page', 'http://your-server:port')"`. Everyone sees the link and can learn that address by clicking it, so the page itself must be private.

To bring data you already have, put your `weather.db` in this folder on the server and run:

    docker compose down
    docker compose run --rm -T app sh -c 'cat > /data/weather.db' < weather.db
    docker compose up -d

To load past data: `docker compose exec app python load_history.py`. Changes to `config.json` need `docker compose up -d --build`.

## Update the server

1. Push the change to `main` on GitHub.
2. From any computer that can sign in to the server with SSH, run:

       ssh you@your-server sudo vfr-forecast-follower-update

3. Wait for `UPDATED: ... is running.` It takes about a minute, because it waits for the checks on GitHub to pass first.

A push alone does not change the server. If the checks fail, nothing is installed. If the new version does not start, the previous one comes back.

To only restart the app, or to apply a changed `.env`, run the same command with nothing new on GitHub.

**Set it up once**, in the app's folder on the server: `sudo bash server/install.sh`. It lets you run this one command without a password. Run it again after a change to `compose.yaml` or `server/`: those are not updated by themselves, so that a change on GitHub cannot give itself more rights on the server.

**Without that setup**, run this in the app's folder on the server: `git pull && sudo docker compose up -d --build`.

## Sources

| When | Source |
|---|---|
| About 9 days to 24 hours before | MET Norway Locationforecast |
| Last 24 hours | TAF from aviationweather.gov (Norway is used where the TAF does not reach) |
| Afterwards | METAR from aviationweather.gov: the final verdict |

## Settings (`config.json`, restart to apply)

- `contact`: MET Norway asks apps to identify themselves. Put an email or website here, or in `VFR_CONTACT`; it is sent to the weather sources.
- `port`: the container setup expects 8765.
- `airports`: the permanent airports, which the app cannot remove. `elev_m` is the airport elevation in metres.
- `regions`: the countries whose airports can be added in the app, and the rule set each starts with.
- `rules`: the VFR limits. Copy an entry to make stricter personal ones, including `max_wind_kt` and `max_gust_kt`. The early guess uses wind but not gusts. A followed slot uses the rule set it was made with.
- `forecast_columns`: the days before that get a column. A forecast in between goes in the next column up, so 5 also covers 4.
- `day_parts`: the hours of morning, midday and afternoon, in airport time. They are the same all year, whether or not it is dark.
- `guess`: the thresholds behind the early guess. Forecasts are saved as they arrived, so a change here re-scores the past as well.

## Adding airports

**+ Add airport** takes an ICAO code and a question for a pilot, with new numbers each time. It keeps out simple bots, not a determined one. Only airports in Europe, the USA and Australia with a control tower are accepted. The tower, listed by aviationweather.gov, stands for controlled airspace; some UK airfields have a tower outside it. Added airports are kept in `weather.db` and can be removed again when the app is opened at `localhost:8765`. Their saved weather stays. A new airport starts with about 4 days of METARs. About 4 weeks of past forecasts, TAFs and METARs then load in the background, which takes a few minutes; if a source fails, the app tries again an hour later, up to 4 times in all.

## How it decides

Every hour of a forecast is judged on its own. Then a day, or a part of it, is summed up:

- *Likely*: at least two hours of VFR in a row. The page lists the hours if they differ, so a good afternoon is not outvoted by a bad morning.
- *Close call*: the same, but only if hours with the cloud close to the minimum turn out well. Close means within 20% of it, above or below, with nothing else breaking a limit. Change `close_call_within_pct` in `config.json` to move that. In the long-range forecast it is also a close call if low cloud covers less than 40% of the sky, but at least `close_call_from_low_cloud_pct`, with an estimated base below the minimum. A close call has no percentage.
- *Unlikely*: neither.

An hour that the forecast sends no value for takes the call of its part of the day, and then no times are shown. This is usual more than about 2.5 days ahead.

The rules for one hour, or for a part with a single value:

- **Long-range forecast**, from the worst value sent for the period. *Unlikely* if low cloud is 40% or more with an estimated base below the ceiling limit, or with steady rain; if the air is almost saturated with little wind (mist); or if the wind is above a personal limit. Otherwise *likely*. The forecast has no visibility or cloud base, so the base is estimated as (temperature − dew point) × 400 ft. With less than 40% low cloud there is little for that estimate to describe, so almost saturated air is shown as *Very damp air: fog or low cloud possible* instead. If there is too much wind for the mist rule, the call stays *likely* but with a confidence of about 55% at most. Heavy low cloud with a base above the limit is *likely*; to make it *unlikely* on amount alone, lower `low_cloud_unlikely_above_pct` in `config.json` from 100 (off), for example to 75. It is hourly for about 2.5 days and then has one value every 6 hours. Only values that were sent are used: one value is shown as one value, several as a range, and nothing is filled in between. A value on the boundary between two parts belongs to the part that ends there. A part of the day without a value of its own is left out. A followed slot on such a part follows the call for the whole day, labelled as such. Loaded history is cut back to the same steps.
- **Percentage**: how sure the app is, by its own estimate; 50% is a coin toss. For the long-range forecast it comes from how clear-cut the signals are, and shrinks with days ahead. For a TAF it depends on how far the main forecast is from the limits, and drops with TEMPO or PROB periods. The Analysis tab compares it with how often the calls were right.
- **TAF**. The main forecast decides. TEMPO and PROB periods below the limits are shown as a note.
- **Analysis**: a *likely* is right if there really were two hours of VFR in a row, and an *unlikely* if there were not. Close calls are counted on their own.
- **METAR**. *VFR* only if every report in the period meets the limits; *partly* if some do.

Cloud heights are above the airfield. Terrain and route are not considered. This is a planning aid, not a weather briefing.

## Past data

Airports added in the app get theirs by themselves. For those in `config.json`, `python3 load_history.py` fills in about 4 weeks of past forecasts, TAFs and METARs, once. Past forecasts come from Open-Meteo's archive of the same ECMWF model. For its regular updates the app doesn't use Open-Meteo. Run it on a new installation, after the app has collected at least once.

## Code

`vfr/rules.py` all VFR logic · `vfr/sources.py` downloads · `vfr/collect.py` update round · `vfr/airports.py` adding and removing airports · `vfr/report.py` days, followed slots and analysis · `vfr/store.py` database · `static/index.html` page · `Dockerfile`, `compose.yaml` container · `server/` updates · `.github/workflows/check.yml` tests and container check on GitHub

Tests: `python3 -m unittest discover tests`
