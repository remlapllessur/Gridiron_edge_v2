#!/usr/bin/env python3
"""Rebuild public/data.json from ESPN's public (undocumented) JSON endpoints.

How it works
  1. Reads the regular-season scoreboard week by week to find which games are final.
  2. Reads the box score of every final game (cached after the first time).
  3. Sums each team's points, rushing yards, net passing yards and turnovers, for and against.
  4. Checks that the league totals add up, then writes public/data.json.

Usage
  python scripts/update_data.py            update public/data.json
  python scripts/update_data.py --dry-run  compute and validate, write nothing
  python scripts/update_data.py --probe    print what ESPN returns, to debug field names
  python scripts/update_data.py --season 2026

Needs only the Python standard library (3.9 or newer).
"""
import argparse
import datetime as dt
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from urllib import error, request
from zoneinfo import ZoneInfo

BASE = "https://site.api.espn.com/apis/site/v2/sports/football/nfl"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "public", "data.json")
CACHE = os.path.join(ROOT, "scripts", "cache", "games.json")
CENTRAL = ZoneInfo("America/Chicago")
MAX_WEEK = 18

# ESPN display name -> (abbreviation used on the site, conference, division)
TEAMS = {
    "Arizona Cardinals": ("ARI", "NFC", "NFC West"),
    "Atlanta Falcons": ("ATL", "NFC", "NFC South"),
    "Baltimore Ravens": ("BAL", "AFC", "AFC North"),
    "Buffalo Bills": ("BUF", "AFC", "AFC East"),
    "Carolina Panthers": ("CAR", "NFC", "NFC South"),
    "Chicago Bears": ("CHI", "NFC", "NFC North"),
    "Cincinnati Bengals": ("CIN", "AFC", "AFC North"),
    "Cleveland Browns": ("CLE", "AFC", "AFC North"),
    "Dallas Cowboys": ("DAL", "NFC", "NFC East"),
    "Denver Broncos": ("DEN", "AFC", "AFC West"),
    "Detroit Lions": ("DET", "NFC", "NFC North"),
    "Green Bay Packers": ("GB", "NFC", "NFC North"),
    "Houston Texans": ("HOU", "AFC", "AFC South"),
    "Indianapolis Colts": ("IND", "AFC", "AFC South"),
    "Jacksonville Jaguars": ("JAC", "AFC", "AFC South"),
    "Kansas City Chiefs": ("KC", "AFC", "AFC West"),
    "Las Vegas Raiders": ("LV", "AFC", "AFC West"),
    "Los Angeles Chargers": ("LAC", "AFC", "AFC West"),
    "Los Angeles Rams": ("LA", "NFC", "NFC West"),
    "Miami Dolphins": ("MIA", "AFC", "AFC East"),
    "Minnesota Vikings": ("MIN", "NFC", "NFC North"),
    "New England Patriots": ("NE", "AFC", "AFC East"),
    "New Orleans Saints": ("NO", "NFC", "NFC South"),
    "New York Giants": ("NYG", "NFC", "NFC East"),
    "New York Jets": ("NYJ", "AFC", "AFC East"),
    "Philadelphia Eagles": ("PHI", "NFC", "NFC East"),
    "Pittsburgh Steelers": ("PIT", "AFC", "AFC North"),
    "San Francisco 49ers": ("SF", "NFC", "NFC West"),
    "Seattle Seahawks": ("SEA", "NFC", "NFC West"),
    "Tampa Bay Buccaneers": ("TB", "NFC", "NFC South"),
    "Tennessee Titans": ("TEN", "AFC", "AFC South"),
    "Washington Commanders": ("WAS", "NFC", "NFC East"),
}
ABBR = {name: v[0] for name, v in TEAMS.items()}


class DataError(Exception):
    """Raised when ESPN's data is missing, changed shape, or fails a sanity check."""


# --------------------------------------------------------------------------- http
def fetch_json(url, tries=4):
    last = None
    for attempt in range(tries):
        try:
            req = request.Request(url, headers={
                "User-Agent": "Mozilla/5.0 (compatible; nfl-matchup-site/1.0)",
                "Accept": "application/json",
            })
            with request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode("utf-8"))
        except (error.URLError, error.HTTPError, TimeoutError, json.JSONDecodeError, ConnectionError) as e:
            last = e
            if isinstance(e, error.HTTPError) and e.code in (400, 404):
                break
            time.sleep(1.5 * (2 ** attempt))
    raise DataError(f"Could not fetch {url}: {last}")


# --------------------------------------------------------------------------- parsing
def to_int(v):
    if isinstance(v, dict):
        v = v.get("value", v.get("displayValue"))
    return int(float(v or 0))


def parse_event(ev, week, season):
    comp = ev["competitions"][0]
    status = (comp.get("status") or ev.get("status") or {}).get("type", {})
    got_season = (ev.get("season") or {}).get("year")
    if got_season is not None and int(got_season) != season:
        raise DataError(f"Scoreboard week {week} returned season {got_season}, expected {season}.")
    got_week = (ev.get("week") or {}).get("number")
    if got_week is not None and int(got_week) != week:
        raise DataError(f"Scoreboard returned week {got_week} when week {week} was requested.")
    teams = []
    for c in comp["competitors"]:
        teams.append({
            "name": c["team"]["displayName"],
            "home": c.get("homeAway") == "home",
            "score": to_int(c.get("score")),
        })
    if len(teams) != 2:
        raise DataError(f"Event {ev.get('id')} has {len(teams)} competitors.")
    return {
        "id": str(ev["id"]), "week": week, "date": ev.get("date", ""),
        "completed": bool(status.get("completed")), "teams": teams,
    }


def week_events(week, season):
    js = fetch_json(f"{BASE}/scoreboard?dates={season}&seasontype=2&week={week}&limit=100")
    return [parse_event(ev, week, season) for ev in js.get("events", [])]


def stat_number(stats, key, team, game):
    s = stats.get(key)
    if s is None:
        raise DataError(f"Box score for {team} in game {game} has no '{key}'. Available: {sorted(stats)}")
    v = s.get("value")
    if v is None or isinstance(v, str):
        v = str(s.get("displayValue", v)).split("/")[0]
    try:
        return int(float(v))
    except ValueError:
        raise DataError(f"Could not read '{key}'={v!r} for {team} in game {game}.")


def box_stats(summary, game_id):
    out = {}
    for tm in summary["boxscore"]["teams"]:
        name = tm["team"]["displayName"]
        stats = {s.get("name"): s for s in tm.get("statistics", []) if s.get("name")}
        rush = stat_number(stats, "rushingYards", name, game_id)
        pass_ = stat_number(stats, "netPassingYards", name, game_id)
        turnovers = stat_number(stats, "turnovers", name, game_id)
        if "totalYards" in stats:  # sanity check that the names mean what we think
            total = stat_number(stats, "totalYards", name, game_id)
            if abs(total - (rush + pass_)) > 3:
                raise DataError(f"Game {game_id} {name}: total yards {total} != rush {rush} + net pass {pass_}.")
        if not (-50 < rush < 700 and -50 < pass_ < 800 and 0 <= turnovers <= 12):
            raise DataError(f"Game {game_id} {name}: implausible box score {rush}/{pass_}/{turnovers}.")
        out[name] = {"rush": rush, "pass": pass_, "to": turnovers}
    if len(out) != 2:
        raise DataError(f"Game {game_id} box score lists {len(out)} teams.")
    return out


def load_cache():
    try:
        with open(CACHE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def save_cache(cache):
    os.makedirs(os.path.dirname(CACHE), exist_ok=True)
    with open(CACHE, "w", encoding="utf-8") as f:
        json.dump(cache, f, sort_keys=True, separators=(",", ":"))
        f.write("\n")


# --------------------------------------------------------------------------- build
def current_season():
    today = dt.datetime.now(CENTRAL)
    return today.year if today.month >= 3 else today.year - 1


def collect(season):
    """Return (through_week, final_games, next_week, next_events)."""
    through, finals, next_week, next_events = 0, [], None, []
    for week in range(1, MAX_WEEK + 1):
        events = week_events(week, season)
        if not events:
            break
        if all(e["completed"] for e in events):
            through = week
            finals.extend(events)
        else:
            next_week, next_events = week, events
            break
    if through == 0:
        raise DataError("No completed regular-season week found.")
    return through, finals, next_week, next_events


def attach_box_scores(finals):
    cache = load_cache()
    todo = [g for g in finals if g["id"] not in cache]
    errors = []

    def one(g):
        js = fetch_json(f"{BASE}/summary?event={g['id']}")
        return g["id"], box_stats(js, g["id"])

    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = [(g, pool.submit(one, g)) for g in todo]
        for g, fut in futures:
            try:
                gid, box = fut.result()
                cache[gid] = box
            except Exception as e:  # collect every failure, report them together
                errors.append(f"{g['id']} ({' vs '.join(t['name'] for t in g['teams'])}): {e}")
    if errors:
        raise DataError("Box score problems:\n  " + "\n  ".join(errors[:10]) +
                        (f"\n  ...and {len(errors) - 10} more" if len(errors) > 10 else ""))
    return cache, len(todo)


def aggregate(finals, cache):
    acc = {n: dict(g=0, w=0, l=0, t=0, pf=0, pa=0, rf=0, pf_pass=0, ra=0, pa_pass=0, to_for=0, to_against=0)
           for n in TEAMS}
    for g in finals:
        a, b = g["teams"]
        box = cache[g["id"]]
        for me, opp in ((a, b), (b, a)):
            if me["name"] not in acc:
                raise DataError(f"Unknown team name from ESPN: {me['name']!r}. Add it to TEAMS.")
            if me["name"] not in box or opp["name"] not in box:
                raise DataError(f"Game {g['id']}: box score teams do not match the scoreboard.")
            r = acc[me["name"]]
            mine, theirs = box[me["name"]], box[opp["name"]]
            r["g"] += 1
            r["pf"] += me["score"]
            r["pa"] += opp["score"]
            r["w"] += me["score"] > opp["score"]
            r["l"] += me["score"] < opp["score"]
            r["t"] += me["score"] == opp["score"]
            r["rf"] += mine["rush"]
            r["pf_pass"] += mine["pass"]
            r["ra"] += theirs["rush"]
            r["pa_pass"] += theirs["pass"]
            r["to_for"] += mine["to"]
            r["to_against"] += theirs["to"]
    return acc


def validate(acc, through):
    problems = []
    for name, r in acc.items():
        if r["g"] not in (through, through - 1):
            problems.append(f"{name} has {r['g']} games after Week {through}.")
    if sum(r["w"] for r in acc.values()) != sum(r["l"] for r in acc.values()):
        problems.append("League wins do not equal league losses.")
    if sum(r["pf"] for r in acc.values()) != sum(r["pa"] for r in acc.values()):
        problems.append("League points scored do not equal points allowed.")
    if sum(r["to_for"] for r in acc.values()) != sum(r["to_against"] for r in acc.values()):
        problems.append("League turnovers committed do not equal turnovers forced.")
    if problems:
        raise DataError("Sanity checks failed:\n  " + "\n  ".join(problems))


def nickname(name):
    return name.split()[-1]


def team_rows(acc):
    rows = []
    for name in sorted(acc):
        r, (abbr, conf, div) = acc[name], TEAMS[name]
        g = r["g"]
        rows.append({
            "name": name, "abbr": abbr, "conf": conf, "div": div,
            "w": r["w"], "l": r["l"], "t": r["t"], "g": g, "pf": r["pf"], "pa": r["pa"],
            "offRush": round(r["rf"] / g, 1), "offPass": round(r["pf_pass"] / g, 1),
            "defRush": round(r["ra"] / g, 1), "defPass": round(r["pa_pass"] / g, 1),
            "to": r["to_against"] - r["to_for"],
        })
    return rows


def schedule_block(next_week, events):
    games = []
    for e in sorted(events, key=lambda e: e["date"]):
        home = next((t for t in e["teams"] if t["home"]), e["teams"][1])
        away = next(t for t in e["teams"] if t is not home)
        if home["name"] not in ABBR or away["name"] not in ABBR:
            continue
        when = dt.datetime.fromisoformat(e["date"].replace("Z", "+00:00")).astimezone(CENTRAL)
        tag = ""
        if when.weekday() == 3 and when.hour >= 17:
            tag = "Thursday Night Football"
        elif when.weekday() == 6 and when.hour >= 18:
            tag = "Sunday Night Football"
        elif when.weekday() == 0:
            tag = "Monday Night Football"
        games.append({
            "day": f"{when:%a %b} {when.day}", "tag": tag,
            "time": f"{when:%I:%M %p}".lstrip("0") + " CT",
            "away": ABBR[away["name"]], "home": ABBR[home["name"]],
        })
    return {"week": next_week, "games": games}


def build(season):
    through, finals, next_week, next_events = collect(season)
    cache, fetched = attach_box_scores(finals)
    acc = aggregate(finals, cache)
    validate(acc, through)
    rows = team_rows(acc)

    ties = [nickname(r["name"]) for r in rows if r["t"]]
    counts = sorted({r["g"] for r in rows})
    notes = [
        f"Per-game figures are season totals through Week {through}" +
        (f"; every team has played {counts[0]} games." if len(counts) == 1
         else "; teams that had a bye have played one fewer game and are averaged over the games they played."),
    ]
    if ties:
        notes.append(f"The {', '.join(ties[:-1]) + (' and ' if len(ties) > 1 else '') + ties[-1]} "
                     f"{'each have' if len(ties) > 1 else 'has'} a tie. Records show it; win % ignores ties.")
    notes.append("Points and records come from final scores. Yardage and turnovers are summed from ESPN game box "
                 "scores (rushing yards plus net passing yards).")

    existing = {}
    try:
        with open(OUT, encoding="utf-8") as f:
            existing = json.load(f)
    except (OSError, json.JSONDecodeError):
        pass
    data = {
        "meta": {"season": season, "throughWeek": through, "asOf": "", "label": f"Week {through}", "notes": notes},
        "model": existing.get("model") or {"yardWeight": 0.05, "turnoverWeight": 2},
        "teams": rows,
    }
    if next_week:
        data["schedule"] = schedule_block(next_week, next_events)
    return data, cache, fetched


def same_content(a, b):
    def strip(d):
        d = json.loads(json.dumps(d))
        d.get("meta", {}).pop("asOf", None)
        return d
    return strip(a) == strip(b)


def probe(season):
    print(f"Season {season}. Fetching week 1 scoreboard...")
    evs = week_events(1, season)
    print(f"  {len(evs)} events; first: {json.dumps(evs[0], indent=1)[:600]}")
    final = next((e for e in evs if e["completed"]), None)
    if not final:
        print("  No completed game in week 1 to probe.")
        return
    js = fetch_json(f"{BASE}/summary?event={final['id']}")
    for tm in js["boxscore"]["teams"]:
        print(f"\n  {tm['team']['displayName']} box score stats:")
        for s in tm.get("statistics", []):
            print(f"    name={s.get('name')!r:28} label={s.get('label')!r:24} value={s.get('value')!r} display={s.get('displayValue')!r}")
    print("\nThe script needs these names: rushingYards, netPassingYards, turnovers (totalYards is used as a check).")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--season", type=int, default=int(os.environ.get("SEASON", 0)) or current_season())
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--probe", action="store_true")
    args = ap.parse_args()
    try:
        if args.probe:
            probe(args.season)
            return 0
        data, cache, fetched = build(args.season)
    except DataError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    through = data["meta"]["throughWeek"]
    try:
        with open(OUT, encoding="utf-8") as f:
            old = json.load(f)
    except (OSError, json.JSONDecodeError):
        old = None
    changed = old is None or not same_content(data, old)
    if old and not changed:
        data["meta"]["asOf"] = old["meta"].get("asOf", "")
    else:
        data["meta"]["asOf"] = dt.datetime.now(CENTRAL).date().isoformat()

    print(f"Season {args.season}, through Week {through}: {len(data['teams'])} teams, "
          f"{fetched} new box scores, data {'changed' if changed else 'unchanged'}.")
    if not args.dry_run:
        save_cache(cache)
        if changed:
            os.makedirs(os.path.dirname(OUT), exist_ok=True)
            with open(OUT, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=1)
                f.write("\n")
            print(f"Wrote {os.path.relpath(OUT, ROOT)}")
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write(f"week={through}\nchanged={'true' if changed else 'false'}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
