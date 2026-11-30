#!/usr/bin/env python3
"""Garmin Personal API recon: check every fetcher we route there against the LIVE API.

The routing in ``app.garmin.client`` (``_personal_or``) and its adapters were written from
Garmin's published OpenAPI spec, not from real responses. This runs each routed fetcher
with the Personal API bound and the gconn provider replaced by one that REFUSES every call
— so a fetch that silently fell back would fail here instead of passing — and prints what
came back next to the fields ``service.daily_summary`` reads.

Real requests to Garmin's official API only: 0 Anthropic calls, 0 unofficial-channel
calls, nothing written to the DB.

    # key from the DB (the one saved in /settings):
    ./venv/bin/python -m scripts.personal_api_recon --email me@example.com
    # or a key you haven't saved yet:
    GARMIN_PERSONAL_KEY=... ./venv/bin/python -m scripts.personal_api_recon

Options:
    --date YYYY-MM-DD   day to query (default: yesterday — today may be unsynced)
"""
import argparse
import asyncio
import datetime as dt
import os
import sys

RESULTS = []


def record(name, ok, note=""):
    RESULTS.append((name, ok))
    print(f"  [{'PASS' if ok else 'FAIL':>4}] {name}{'  — ' + note if note else ''}")


async def _key_from_db(email: str):
    from app.db import users as users_db
    from app.db.base import async_session_maker
    from app.garmin.credentials import load_credentials

    async with async_session_maker() as session:
        user = await users_db.get_by_email(session, email)
        if user is None:
            sys.exit(f"no user {email}")
        return load_credentials(user).garmin_personal_key


def run(key: str, day: dt.date) -> int:
    from app.garmin import client, personal_api, providers, service

    pc = personal_api.PersonalApiClient(key, user_id=None)
    print("== token ==")
    try:
        pc._token()
        record("mint access token", True)
    except Exception as e:
        record("mint access token", False, f"{type(e).__name__}: {e}")
        return 1

    class _RefusingProvider:
        """Refuses every request (so a silent gconn fallback shows up as a FAIL) but
        answers the id lookups, which some uncovered fetchers make before their request."""
        new_token = None
        username = display_name = "recon"

        def login(self):
            pass

        def connectapi(self, path, **kw):
            raise providers.GarminUnavailable(f"recon: gconn not used ({path})")

    p_tok = providers.set_current_provider(_RefusingProvider())
    a_tok = personal_api.set_current(pc)
    try:
        print(f"== fetchers ({day}) ==")

        def check(name, fn, *fields):
            try:
                r = fn()
            except Exception as e:
                record(name, False, f"{type(e).__name__}: {e}")
                return None
            if isinstance(r, dict) and "_error" in r:
                record(name, False, f"fell back to gconn: {r['_error']}")
                return None
            got = {f: service._g(r, *f.split(".")) for f in fields} if isinstance(r, dict) else {}
            shape = f"list[{len(r)}]" if isinstance(r, list) else f"keys={len(r or {})}"
            record(name, True, f"{shape} {got}" if got else shape)
            return r

        check("sleep", lambda: client.fetch_sleep(day),
              "dailySleepDTO.sleepScores.overall.value", "dailySleepDTO.deepSleepSeconds",
              "dailySleepDTO.avgHeartRate", "dailySleepDTO.sleepNeed.actual")
        check("hrv", lambda: client.fetch_hrv(day),
              "hrvSummary.lastNightAvg", "hrvSummary.status", "hrvSummary.baseline.balancedLow")
        check("stress (via user summary)", lambda: client.fetch_stress(day),
              "avgStressLevel", "maxStressLevel")
        check("body battery", lambda: client.fetch_body_battery(day), "charged", "drained")
        check("user summary", lambda: client.fetch_user_summary(day),
              "totalSteps", "restingHeartRate", "bodyBatteryHighestValue")
        check("vo2max", lambda: client.fetch_vo2max(day), "vo2MaxPreciseValue")
        check("weight (day)", lambda: client.fetch_weight(day), "totalAverage.weight")
        check("weight (range)", lambda: client.fetch_weight_range(day - dt.timedelta(days=30), day))
        acts = check("activities", lambda: client.fetch_activities(5))
        if acts:
            aid = acts[0].get("activityId")
            check(f"activity {aid}", lambda: client.fetch_activity(aid),
                  "summaryDTO.duration", "activityTypeDTO.typeKey")
        client.cache_del("hr_zones:v1")
        check("hr zones v2", client.fetch_hr_zones)

        print("== daily_summary (uncovered fields come back empty here) ==")
        print(f"  {service.daily_summary(day)}")
    finally:
        personal_api.reset_current(a_tok)
        providers.reset_current_provider(p_tok)

    bad = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(bad)}/{len(RESULTS)} PASS" + (f"; FAIL: {bad}" if bad else ""))
    return 1 if bad else 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--email")
    p.add_argument("--date", type=dt.date.fromisoformat,
                   default=dt.date.today() - dt.timedelta(days=1))
    args = p.parse_args(argv)
    key = os.environ.get("GARMIN_PERSONAL_KEY")
    if not key and args.email:
        key = asyncio.run(_key_from_db(args.email))
    if not key:
        sys.exit("no key: pass --email (key saved in /settings) or set GARMIN_PERSONAL_KEY")
    return run(key, args.date)


if __name__ == "__main__":
    sys.exit(main())
