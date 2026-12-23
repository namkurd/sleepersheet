#!/usr/bin/env python3
"""Rebuild data/standings.json for the DTF Club Lifetime Win/Loss page.

* Seasons up to `frozen_through` (data/history.json) come from the original Google Sheet and are never recomputed.
* Every later season is pulled live from the Sleeper API (regular season only, completed weeks only).
* Playoffs: 2013-2025 come from data/playoffs_history.json (the league's own head-to-heads; Sleeper's brackets never matched our
  custom playoffs). Later seasons are read from Sleeper's winners bracket as each round finishes (byes are noted as soon as the bracket is set).
* Rumbles: +1 for every team you outscore in a week, plus 9 more if you also beat your head-to-head opponent.

Usage:
    python scripts/update.py                       # normal run (used by the GitHub Action)
    python scripts/update.py --offline raw.json    # test against a saved copy of the Sleeper responses
"""
import argparse
import datetime as dt
import json
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
API = "https://api.sleeper.app/v1"
DEFAULT_REGULAR_WEEKS = 14


# --------------------------------------------------------------------------- Sleeper access
def get(path):
    last = None
    for _ in range(4):
        try:
            with urllib.request.urlopen(API + path, timeout=30) as r:
                return json.load(r)
        except Exception as e:  # noqa: BLE001 - retry any network hiccup
            last = e
    raise RuntimeError(f"Sleeper request failed for {path}: {last}")


def fetch_live(cfg, frozen_through):
    """Return {'state': ..., 'seasons': {year: {league, users, rosters, weeks}}} for all unfrozen seasons."""
    state = get("/state/nfl")
    season_now = int(state.get("league_season") or state["season"])

    # newest league: try discovery by name (so a new season is picked up automatically), fall back to config
    start_id = cfg["league_id"]
    try:
        found = get(f"/user/{cfg['discovery_user_id']}/leagues/nfl/{season_now}")
        named = [l for l in found if l.get("name") == cfg["league_name"]]
        if named:
            start_id = named[0]["league_id"]
    except Exception as e:  # noqa: BLE001
        print(f"  (league discovery skipped: {e})", file=sys.stderr)

    seasons, lid = {}, start_id
    while lid and lid != "0":
        league = get(f"/league/{lid}")
        year = int(league["season"])
        if year <= frozen_through:
            break
        users = get(f"/league/{lid}/users")
        rosters = get(f"/league/{lid}/rosters")
        with ThreadPoolExecutor(6) as ex:
            weeks = list(ex.map(lambda w, lid=lid: get(f"/league/{lid}/matchups/{w}"), range(1, 19)))
        seasons[str(year)] = dict(league=league, users=users, rosters=rosters, weeks=weeks)
        lid = league.get("previous_league_id")
    return {"state": state, "seasons": seasons}


# --------------------------------------------------------------------------- season maths
def points(m):
    """Commissioner overrides (custom_points) win over Sleeper's own score, exactly as shown in the Sleeper app."""
    p = m.get("custom_points")
    if p is None:
        p = m.get("points")
    return None if p is None else round(float(p), 2)


def regular_weeks(league):
    start = int(league["settings"].get("playoff_week_start") or 0)
    return start - 1 if start > 1 else DEFAULT_REGULAR_WEEKS


def completed_weeks(league, state, year):
    total = regular_weeks(league)
    last = league["settings"].get("last_scored_leg")
    done = total if last is None else min(int(last), total)
    if int(state.get("league_season") or state["season"]) == year and state.get("season_type", "regular") == "regular":
        done = min(done, max(int(state["week"]) - 1, 0))  # the week in progress never counts
    return total, max(done, 0)


def roster_names(raw, owners):
    """roster_id -> the name shown on the page (data/owners.json, else the Sleeper display name)."""
    users = {u["user_id"]: u for u in raw["users"]}
    names = {}
    for r in raw["rosters"]:
        uid = r.get("owner_id")
        if uid in owners:
            names[r["roster_id"]] = owners[uid]
        else:
            disp = users.get(uid, {}).get("display_name") or f"Team {r['roster_id']}"
            names[r["roster_id"]] = disp
            print(f"  WARNING: {disp!r} (user_id {uid}) is not in data/owners.json - showing the Sleeper name", file=sys.stderr)
    return names


def live_bracket(year, raw, owners, state=None):
    """(games, byes) from Sleeper's winners bracket.

    games: only the decided playoff games, i.e. matches with a winner and a loser, once their week is over (an earlier
    week than the NFL week in progress, or the whole season marked complete), so a round in progress is never shown as final.
    Bye slots, eliminated teams and the consolation bracket never appear: only winners-bracket matches are read.
    byes: [{season, name}], the teams that skipped the first round (listed by roster id in a later round). Known as soon
    as the bracket is set. Same game shape as the rows in data/playoffs_history.json."""
    league = raw["league"]
    bracket = get(f"/league/{league['league_id']}/winners_bracket") or []
    if not bracket:
        return [], []
    names = roster_names(raw, owners)
    pws = int(league["settings"].get("playoff_week_start") or 0)
    rounds = [int(m["r"]) for m in bracket if m.get("r")]
    first_round, last_round = (min(rounds), max(rounds)) if rounds else (0, 0)
    complete = league.get("status") == "complete"
    cur_week = None
    if state and int(state.get("league_season") or state.get("season") or 0) == year and state.get("season_type", "regular") != "off":
        cur_week = int(state.get("week") or 0)

    def round_label(m):
        r = int(m["r"]) if m.get("r") else 0
        if r and r == last_round:
            return "3rd-place game" if m.get("p") == 3 else "Championship"
        names_ = {1: "Semifinal", 2: "Quarterfinal"}  # counted back from the last round
        return names_.get(last_round - r, f"Round {r}") if r else "Playoffs"

    played_r1 = set()
    direct = []
    for m in bracket:
        r = int(m["r"]) if m.get("r") else 0
        for key in ("t1", "t2"):
            v = m.get(key)
            if isinstance(v, int):
                if r == first_round:
                    played_r1.add(v)
                else:
                    direct.append(v)
    byes = sorted({names[x] for x in direct if x not in played_r1 and x in names})

    games = []
    for m in bracket:
        wid, lid = m.get("w"), m.get("l")
        if wid is None or lid is None or wid not in names or lid not in names:
            continue  # round not decided (e.g. a bye slot)
        week = pws + int(m["r"]) - 1 if pws and m.get("r") else None
        if not complete and (week is None or cur_week is None or week >= cur_week):
            continue  # that week is still being played
        pts = {}
        if week and 1 <= week <= len(raw["weeks"]):
            pts = {x["roster_id"]: points(x) for x in raw["weeks"][week - 1] or []}
        games.append(dict(season=year, week=week, round=round_label(m), winner=names[wid], loser=names[lid],
                          winner_score=pts.get(wid), loser_score=pts.get(lid)))
    return games, [dict(season=year, name=n) for n in byes]


def build_live_season(raw, year, state, owners):
    league, rosters = raw["league"], raw["rosters"]
    total, done = completed_weeks(league, state, year)
    names = roster_names(raw, owners)
    n = len(rosters)
    acc = {rid: dict(name=names[rid], w=0, l=0, pf=0.0, pa=0.0, fw=0, fl=0) for rid in names}
    played = 0
    for w in range(1, done + 1):
        wk = raw["weeks"][w - 1]
        if not wk or len(wk) < n or any(points(m) is None for m in wk):
            break
        played += 1
        pts = {m["roster_id"]: points(m) for m in wk}
        by_matchup = {}
        for m in wk:
            by_matchup.setdefault(m.get("matchup_id"), []).append(m["roster_id"])
        for rid, p in pts.items():
            beaten = sum(1 for other, q in pts.items() if other != rid and q < p)
            acc[rid]["fw"] += beaten
            acc[rid]["fl"] += (n - 1) - beaten
            acc[rid]["pf"] += p
        for mid, pair in by_matchup.items():
            if mid is None or len(pair) != 2:
                continue
            a, b = pair
            acc[a]["pa"] += pts[b]
            acc[b]["pa"] += pts[a]
            if pts[a] > pts[b]:
                acc[a]["w"] += 1
                acc[b]["l"] += 1
            elif pts[b] > pts[a]:
                acc[b]["w"] += 1
                acc[a]["l"] += 1
    rows = list(acc.values())
    for r in rows:
        r["pf"], r["pa"] = round(r["pf"], 2), round(r["pa"], 2)
    return dict(teams=n, weeks=played, weeks_total=total, order="rumbles", rows=rows)


# --------------------------------------------------------------------------- derived stats
def rank_desc(values):
    """Higher is better. None (e.g. a percentage with zero games) always ranks last."""
    scored = [float("-inf") if v is None else v for v in values]
    return [1 + sum(1 for o in scored if o > s) for s in scored]


def rank_asc(values):
    return [1 + sum(1 for o in values if o < v) for v in values]


def derive(rows, max_rumbles_per_row):
    """rows: dicts with w,l,pf,pa,fw,fl + 'max_rumbles'. Adds rumbles, ranks and percentages in place."""
    for r, mx in zip(rows, max_rumbles_per_row):
        r["rumbles"] = r["fw"] + 9 * r["w"]
        r["rumble_pct"] = r["rumbles"] / mx if mx else None
        r["h2h_pct"] = r["w"] / (r["w"] + r["l"]) if (r["w"] + r["l"]) else None
        r["field_pct"] = r["fw"] / (r["fw"] + r["fl"]) if (r["fw"] + r["fl"]) else None
        r["luck"] = (r["h2h_pct"] - r["field_pct"]) if r["h2h_pct"] is not None and r["field_pct"] is not None else None
    for key, vals in (
        ("rumble_rank", rank_desc([r["rumbles"] for r in rows])),
        ("pf_rank", rank_desc([r["pf"] for r in rows])),
        ("pa_rank", rank_asc([r["pa"] for r in rows])),
        # Not shown as their own columns, but ranking H2H wins and the Vs. Field record lets the
        # page show a week-over-week arrow on those cells the same way it does for Rumble R / PF R.
        ("h2h_w_rank", rank_desc([r["w"] for r in rows])),
        ("field_rank", rank_desc([r["field_pct"] for r in rows])),   # same ranking as Field W%
        ("field_pct_rank", rank_desc([r["field_pct"] for r in rows])),
    ):
        for r, v in zip(rows, vals):
            r[key] = v
    return rows


# columns that get a week-over-week movement arrow: displayed column -> rank field it's based on
DELTA_RANKS = {
    "rumble_rank": "rumble_rank_delta",
    "pf_rank": "pf_rank_delta",
    "h2h_w_rank": "h2h_w_rank_delta",
    "field_rank": "field_rank_delta",
    "field_pct_rank": "field_pct_rank_delta",
}


def attach_deltas(rows, prev_by_name):
    """Compare each row's ranks to the same team's ranks from the standings.json this run is about to replace.
    Positive delta = moved up (rank number went down) since that file was written; negative = moved down.
    None means there is nothing to compare to yet (new team, or the previous file predates this field)."""
    for r in rows:
        prev = prev_by_name.get(r["name"]) if prev_by_name else None
        for rank_key, delta_key in DELTA_RANKS.items():
            prev_val = prev.get(rank_key) if prev else None
            r[delta_key] = (prev_val - r[rank_key]) if prev_val is not None and r.get(rank_key) is not None else None


def finish_season(year, s):
    n, weeks = s["teams"], s["weeks"]
    rows = [dict(r) for r in s["rows"]]
    # Max possible rumbles per week: (n-1) teams outscored + 9 bonus = n+8. A team's games = its completed weeks.
    mx = [round((r["fw"] + r["fl"]) / (n - 1)) * (n + 8) for r in rows]
    derive(rows, mx)
    if s["order"] == "rumbles":  # standings are decided by rumbles (PF breaks ties)
        rows.sort(key=lambda r: (-r["rumbles"], -r["pf"]))
    return dict(season=int(year), teams=n, weeks_played=weeks, weeks_total=s.get("weeks_total", weeks),
                order=s["order"], complete=weeks >= s.get("weeks_total", weeks), rows=rows), mx


# Owners need at least this many completed seasons before they are ranked on Field W% (the rank behind the
# Field W% arrow). With only a few weeks played, a percentage swings wildly and drags everyone else's rank with it.
MIN_FIELD_SEASONS = 1
FIELD_RANK_VERSION = 2  # bump when the Field W% / Vs. Field ranking changes, so old arrows are not carried over


def all_time(seasons, prev_by_name=None):
    agg = {}
    for s in seasons:
        n = s["teams"]
        for r in s["rows"]:
            a = agg.setdefault(r["name"], dict(name=r["name"], w=0, l=0, pf=0.0, pa=0.0, fw=0, fl=0, mx=0, seasons=0, done=0))
            for k in ("w", "l", "fw", "fl"):
                a[k] += r[k]
            a["pf"] += r["pf"]
            a["pa"] += r["pa"]
            a["mx"] += round((r["fw"] + r["fl"]) / (n - 1)) * (n + 8)
            a["seasons"] += 1
            a["done"] += 1 if s["complete"] else 0
    rows = list(agg.values())
    for r in rows:
        r["pf"], r["pa"] = round(r["pf"], 2), round(r["pa"], 2)
    derive(rows, [r["mx"] for r in rows])
    # Field W% rank: only owners with enough completed seasons are ranked (others get None -> no arrow).
    qualified = [r for r in rows if r["done"] >= MIN_FIELD_SEASONS and r["field_pct"] is not None]
    for r in rows:
        r["field_pct_rank"] = r["field_rank"] = None
    for r, rk in zip(qualified, rank_desc([r["field_pct"] for r in qualified])):
        r["field_pct_rank"] = r["field_rank"] = rk
    for r in rows:
        del r["mx"], r["done"]
    rows.sort(key=lambda r: (-r["rumbles"], -r["pf"]))
    # Baseline for the Field W% arrow: re-rank last run's numbers among the same qualified owners, so the
    # comparison is like-for-like even if the previous file ranked everybody.
    if prev_by_name:
        names = [r["name"] for r in rows if r["field_pct_rank"] is not None and prev_by_name.get(r["name"], {}).get("field_pct") is not None]
        base = {n: rk for n, rk in zip(names, rank_desc([prev_by_name[n]["field_pct"] for n in names]))}
        prev_by_name = {n: dict(p, field_pct_rank=base.get(n), field_rank=base.get(n)) for n, p in prev_by_name.items()}
    attach_deltas(rows, prev_by_name)
    return rows


def fingerprint(out):
    """Just the numbers that come from games played - not ranks, deltas or timestamps."""
    keys = ("w", "l", "pf", "pa", "fw", "fl")
    return [(s["season"], s["weeks_played"], sorted((r["name"],) + tuple(r[k] for k in keys) for r in s["rows"]))
            for s in out["seasons"]]


def carry_deltas(out, prev):
    """The arrows mean 'moved since the standings last changed'. If a re-run finds the same games (a second
    scheduled attempt, a manual re-run), keep last run's arrows instead of recomputing them as all zero."""
    if prev is None or fingerprint(prev) != fingerprint(out):
        return
    delta_keys = list(DELTA_RANKS.values())
    pairs = [(s["rows"], {r["name"]: r for r in ps["rows"]}) for s in out["seasons"] for ps in prev["seasons"] if ps["season"] == s["season"]]
    pairs.append((out["all_time"]["rows"], {r["name"]: r for r in prev["all_time"]["rows"]}))
    for i, (rows, prev_rows) in enumerate(pairs):
        is_all_time = i == len(pairs) - 1
        for r in rows:
            p = prev_rows.get(r["name"])
            if not p:
                continue
            for dk in delta_keys:
                if dk in p and not (is_all_time and dk in ("field_pct_rank_delta", "field_rank_delta") and prev["all_time"].get("field_rank_version") != FIELD_RANK_VERSION):
                    r[dk] = p[dk]


# --------------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--offline", help="JSON file with saved Sleeper data ({'state':..., 'seasons':...}) instead of calling the API")
    ap.add_argument("--frozen-through", type=int, help="testing only: override which seasons count as frozen")
    ap.add_argument("--out", default=str(ROOT / "data" / "standings.json"))
    args = ap.parse_args()

    cfg = json.loads((ROOT / "config.json").read_text())
    history = json.loads((ROOT / "data" / "history.json").read_text())
    owners = json.loads((ROOT / "data" / "owners.json").read_text())["owners"]
    frozen_through = args.frozen_through or history["frozen_through"]

    target = Path(args.out)
    # Whatever standings.json already says is "prev" - this run's deltas show movement since that file was written,
    # which in practice means since the last time the Action ran (normally last week).
    prev = json.loads(target.read_text()) if target.exists() else None
    prev_seasons_by_name = {s["season"]: {r["name"]: r for r in s["rows"]} for s in (prev["seasons"] if prev else [])}
    prev_all_time_by_name = {r["name"]: r for r in (prev["all_time"]["rows"] if prev else [])}

    if args.offline:
        live = json.loads(Path(args.offline).read_text())
    else:
        live = fetch_live(cfg, frozen_through)

    seasons = {}
    for year, s in history["seasons"].items():
        if int(year) <= frozen_through:
            seasons[year] = s
    for year, raw in live["seasons"].items():
        if int(year) > frozen_through:
            seasons[year] = build_live_season(raw, int(year), live["state"], owners)

    playoffs_path = ROOT / "data" / "playoffs_history.json"
    playoffs = json.loads(playoffs_path.read_text()) if playoffs_path.exists() else {"frozen_through": 0, "games": []}
    playoff_games = list(playoffs["games"])
    early_path = ROOT / "data" / "playoffs_early.json"   # 2010-2012: playoff results without scores, no regular season
    early = json.loads(early_path.read_text())["games"] if early_path.exists() else []
    playoff_games += early
    playoff_byes = list(playoffs.get("byes", []))   # none before 2026: the 4-team playoffs had no byes
    if not args.offline:
        for year, raw in live["seasons"].items():
            if int(year) > playoffs["frozen_through"]:
                g_, b_ = live_bracket(int(year), raw, owners, live["state"])
                playoff_games += g_
                playoff_byes += b_
    playoff_games.sort(key=lambda g: (g["season"], g["week"] or 0))

    finished = []
    for year in sorted(seasons, key=int):
        s = seasons[year]
        if s["weeks"] == 0:
            continue  # league exists but nothing has been played yet
        fs, _ = finish_season(year, s)
        attach_deltas(fs["rows"], prev_seasons_by_name.get(fs["season"]))
        finished.append(fs)

    # Years that have playoff results but no regular-season data (2010-2012) appear as playoffs-only seasons.
    have = {f["season"] for f in finished}
    stubs = [dict(season=y, teams=None, weeks_played=0, weeks_total=0, order="manual", complete=True, playoff_only=True, rows=[])
             for y in sorted({g["season"] for g in early} - have)]

    out = dict(
        generated_at=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        league_name=cfg["league_name"],
        seasons=sorted(finished + stubs, key=lambda s: -s["season"]),
        playoff_games=playoff_games,
        playoff_byes=playoff_byes,
        all_time=dict(first_season=finished[0]["season"], last_season=finished[-1]["season"],
                       field_min_seasons=MIN_FIELD_SEASONS, field_rank_version=FIELD_RANK_VERSION,
                       rows=all_time(finished, prev_all_time_by_name)),
    )
    carry_deltas(out, prev)
    if prev is not None:  # don't touch the file (and don't create a commit) if nothing but the timestamp changed
        if {k: v for k, v in prev.items() if k != "generated_at"} == {k: v for k, v in out.items() if k != "generated_at"}:
            print("no changes")
            return
    target.write_text(json.dumps(out, indent=1))
    print(f"wrote {args.out}: {len(finished)} seasons, {len(out['all_time']['rows'])} people all-time")


if __name__ == "__main__":
    main()
