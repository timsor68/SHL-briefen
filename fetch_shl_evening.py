"""Publish only new, verified final scores close to scheduled games."""
import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
from zoneinfo import ZoneInfo

OUT = Path("shl-briefen-data.json")
SWEDEN = ZoneInfo("Europe/Stockholm")
LEAGUES = {"shl", "allsvenskan"}
START_CHECK = timedelta(hours=2)
STOP_CHECK = timedelta(hours=6)


def fixture_key(game):
    return (game["date"].split()[0], game["home"], game["away"])


def due_games(league, now):
    if not league.get("leagueId") or not league.get("seasonLabel"):
        return []
    out = []
    for game in league.get("upcoming", []):
        try:
            kickoff = datetime.strptime(game["date"], "%Y-%m-%d %H:%M").replace(tzinfo=SWEDEN)
        except (KeyError, ValueError, TypeError):
            continue
        elapsed = now - kickoff.astimezone(timezone.utc)
        if not game.get("played") and START_CHECK <= elapsed <= STOP_CHECK:
            out.append(game)
    return out


def refresh(snapshot, now, log=print):
    from fetch_shl import BASE, fetch, parse_schedule_results, parse_game_events, soupify
    count, attempted, failed = 0, 0, 0
    timestamp = now.isoformat(timespec="seconds")
    leagues = snapshot["leagues"]
    for key in ("shl", "allsvenskan"):
        league = leagues[key]
        targets = {fixture_key(g) for g in due_games(league, now)}
        if not targets:
            continue
        attempted += 1
        try:
            schedule = parse_schedule_results(soupify(fetch(f"{BASE}/ScheduleAndResults/Schedule/{int(league['leagueId'])}", retries=1)))
            if len(schedule) < 14:
                raise RuntimeError("Missing or incomplete schedule")
        except (OSError, RuntimeError, ValueError) as e:
            failed += 1
            log(f"::warning::{key}: {e}")
            continue

        existing = {str(g["gameId"]) for g in league.get("recentResults", []) if g.get("gameId")}
        seen = set()
        added, details = [], {}
        for match in schedule:
            ident = match.get("gameId")
            if (fixture_key(match) not in targets or not match.get("played") or not ident
                    or str(ident) in existing or str(ident) in seen):
                continue
            seen.add(str(ident))
            try:
                # The schedule may display a live score. The official event page
                # must explicitly have a Final Score, matching both numbers.
                report = parse_game_events(soupify(fetch(f"{BASE}/Game/Events/{int(ident)}", retries=1)),
                                           match["home"], match["away"])
            except (OSError, RuntimeError, ValueError) as e:
                log(f"::warning::{key}: match {ident}: {e}")
                continue
            if not report or (report["homeScore"], report["awayScore"]) != (match["homeScore"], match["awayScore"]):
                continue
            added.append(match)
            details[str(ident)] = report

        if not added:
            continue
        done = {fixture_key(match) for match in added}
        league["upcoming"] = [g for g in league["upcoming"] if fixture_key(g) not in done]
        recent = sorted([*league.get("recentResults", []), *added], key=lambda g: g["date"])[-30:]
        known = {**league.get("gameDetails", {}), **details}
        league["recentResults"] = recent
        league["gameDetails"] = {str(g["gameId"]): known[str(g["gameId"])]
                                 for g in recent if g.get("gameId") and str(g["gameId"]) in known}
        league["matchesUpdatedAt"] = timestamp
        count += len(added)
        log(f"{key}: {len(added)} verified finals")

    if count:
        snapshot["publishedAt"] = timestamp
    if attempted and failed == attempted:
        raise RuntimeError("All due schedules failed; existing data was not replaced")
    return count


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--due", action="store_true", help="Check locally if a game is due; no network")
    args = parser.parse_args()
    snapshot = json.loads(OUT.read_text(encoding="utf-8"))
    if not LEAGUES.issubset(snapshot.get("leagues", {})):
        raise SystemExit("Both leagues must be present in the existing snapshot")
    now = datetime.now(timezone.utc)
    if args.due:
        print("true" if any(due_games(snapshot["leagues"][k], now) for k in LEAGUES) else "false")
        return
    if not refresh(snapshot, now):
        print("No new verified finals; leaving data unchanged.")
        return
    path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=OUT.parent, delete=False) as f:
            path = Path(f.name)
            json.dump(snapshot, f, ensure_ascii=False, separators=(",", ":"))
        path.replace(OUT)
    finally:
        if path and path.exists():
            path.unlink()


if __name__ == "__main__":
    main()
