#!/usr/bin/env python3
"""
Scrapes stats.swehockey.se (Svenska Ishockeyförbundets officiella statistik) server-side
for SHL and HockeyAllsvenskan: standings, schedule/results, scoring leaders and leading
goalies. Runs in GitHub Actions (no browser CORS restrictions apply here) and writes a
small JSON file that SHL-briefen's frontend reads same-origin — same pattern as TEFA's
FPL sync and Fotbollsbriefen's matches.py.

Why scraping and not a clean API: SHL's real "Open API" requires a clientId/clientSecret
issued by emailing support@shl.se, so it isn't usable for an unattended public sync.
stats.swehockey.se (the Swedish Ice Hockey Association's own stats site, which also
covers HockeyAllsvenskan) is public and has no login wall, but only serves HTML pages —
so this parses the existing tables directly. Parsing looks for header text ("RK"/"Team"
for standings, "Date"/"Game" for schedule) rather than CSS classes, since the visible
labels are less likely to change than internal markup.

Season fallback: early in the season (or in the off-season) the "current" season's
standings table exists but every team shows 0 games played. In that case we walk back
through the season <select> on the page and re-scrape the most recent season that has
at least one played game, so the site never shows an all-zero table when a real, recently
finished season's data is available. This mirrors TEFA's ESPN previous-season fallback.
"""
import json
import re
import sys
import time
from pathlib import Path
from tempfile import NamedTemporaryFile
from datetime import datetime, timezone
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError

from bs4 import BeautifulSoup

BASE = "https://stats.swehockey.se"
UA = "SHL-briefen-sync/1.0 (+https://github.com/timsor68/SHL-briefen)"
OUT_FILE = "shl-briefen-data.json"

LEAGUES = {
    "shl": {"label": "SHL", "id": 20961},
    "allsvenskan": {"label": "HockeyAllsvenskan", "id": 20962},
}


def fetch(url, retries=3):
    last_err = None
    for attempt in range(retries):
        try:
            req = Request(url, headers={"User-Agent": UA})
            with urlopen(req, timeout=30) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except (URLError, HTTPError, TimeoutError) as e:
            last_err = e
            time.sleep(2)
    raise RuntimeError(f"Failed to fetch {url}: {last_err}")


def soupify(html):
    return BeautifulSoup(html, "html.parser")


def header_text_of(table):
    header_cells = table.find_all("th")
    if not header_cells:
        first_row = table.find("tr")
        header_cells = first_row.find_all(["td", "th"]) if first_row else []
    return " | ".join(c.get_text(strip=True) for c in header_cells).lower()


def find_table_by_headers(soup, required_words):
    """Find the <table> whose header row contains all of required_words
    (case-insensitive substring match). Returns the table tag or None."""
    for table in soup.find_all("table"):
        ht = header_text_of(table)
        if all(w.lower() in ht for w in required_words):
            return table
    return None


def find_all_tables_by_headers(soup, required_words):
    out = []
    for table in soup.find_all("table"):
        ht = header_text_of(table)
        if all(w.lower() in ht for w in required_words):
            out.append(table)
    return out


def cell_texts(tr):
    return [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]


def parse_standings(soup):
    table = find_table_by_headers(soup, ["rk", "team", "gp"])
    if not table:
        return []
    rows = []
    for tr in table.find_all("tr"):
        cells = cell_texts(tr)
        if not cells or cells[0].lower() == "rk":
            continue
        if all(c in ("", "-", "—") for c in cells):
            continue
        if len(cells) < 9:
            continue
        rank_digits = re.sub(r"\D", "", cells[0])
        if not rank_digits:
            continue
        team = cells[1].strip()
        if not team or team.lower() == "team":
            continue
        try:
            gp, w, t, l = int(cells[2]), int(cells[3]), int(cells[4]), int(cells[5])
        except ValueError:
            continue
        gf, ga = 0, 0
        m = re.match(r"(\d+):(\d+)", cells[6])
        if m:
            gf, ga = int(m.group(1)), int(m.group(2))
        try:
            pts = int(cells[8])
        except (ValueError, IndexError):
            pts = 0
        # Overtime/shootout win-loss and game-winning-shot columns (present on the real
        # site as extra columns after points: OTW, OTL, GWSW, GWSL) — read defensively
        # since older cached pages or narrower layouts may not have them.
        def _int_cell(idx):
            try:
                return int(re.sub(r"\D", "", cells[idx]) or 0)
            except (ValueError, IndexError):
                return 0
        otw = _int_cell(9)
        otl = _int_cell(10)
        gwsw = _int_cell(11)
        gwsl = _int_cell(12)
        rows.append({
            "rank": int(rank_digits), "team": team, "gp": gp, "w": w, "t": t, "l": l,
            "gf": gf, "ga": ga, "pts": pts,
            "otw": otw, "otl": otl, "gwsw": gwsw, "gwsl": gwsl,
        })
    return rows


# Matches a cell whose *entire* text is "Home Team - Away Team". Anchored (^...$) and
# requires at least one letter on each side so it can't accidentally match a bare score
# cell like "10 - 12" (some periods/overtime scores are 2+ digits too, so digit-count
# alone isn't a safe discriminator — letters are, since every team name has some).
#
# IMPORTANT: the real stats.swehockey.se markup does NOT render exactly one space on
# each side of the dash — BeautifulSoup's get_text(" ", strip=True) ends up producing
# "Frölunda HC  -   Växjö Lakers HC" (two spaces before the dash, three after), most
# likely from extra/empty inline nodes around the separator in the source HTML. An
# earlier version of this regex required exactly one space (\s) and silently failed to
# match on the live site, causing the fallback path below to grab the wrong cell (the
# date/time column) instead — the "kommande matcher visar datum men inte lag" bug.
# \s+ (one or more) is required here, not \s, to match the real page.
TEAM_VS_RE = re.compile(r"^(.{2,45}?)\s+-\s+(.{2,45})$")


def _has_letter(s):
    return any(ch.isalpha() for ch in s)


# The final-score cell on Schedule/Results pages links to the game's own report page
# via a "javascript:openonlinewindow('/Game/Events/1088966','')" href — not a normal
# href a browser would navigate, but the numeric game id inside it is exactly the id
# needed to fetch that game's own goal-by-goal event log separately.
GAME_EVENTS_ID_RE = re.compile(r"Game/Events/(\d+)")


def extract_game_id(td_tag):
    if td_tag is None:
        return None
    a = td_tag.find("a")
    if not a:
        return None
    href = a.get("href", "") or a.get("onclick", "") or ""
    m = GAME_EVENTS_ID_RE.search(href)
    return int(m.group(1)) if m else None


# ---------------------------------------------------------------------------
# Per-game details (/Game/Events/{id}): period-by-period score, a short box score
# (shots/saves/PIM/attendance), and the full goal-by-goal log with scorer + assists.
# Powers the "match facts" pop-up on played games in the frontend.
# ---------------------------------------------------------------------------
PERIOD_LABEL_RE = re.compile(r"^(1st|2nd|3rd|4th|5th)\s+period$", re.I)
GOAL_SCORE_RE = re.compile(r"^(\d+)\s*-\s*(\d+)\s*\(([^)]+)\)\s*([A-Za-z]*)$")
PLAYER_CHUNK_RE = re.compile(r"^(\d+)\.\s*(.+?),\s*(.+?)(?:\s*\((\d+)\))?$")


def parse_player_chunk(chunk):
    m = PLAYER_CHUNK_RE.match(chunk.strip())
    if not m:
        return None
    no, last, first, goals = m.groups()
    return {
        "no": no.strip(),
        "name": f"{first.strip()} {last.strip()}",
        "seasonGoals": int(goals) if goals else None,
    }


def parse_goal_players(cell):
    # The scorer and assists are separated by jersey numbers, not stable
    # whitespace. Ignore invalid nested <td> markup containing on-ice players.
    text = " ".join(
        str(part) for part in cell.find_all(string=True)
        if part.find_parent("td") is cell
    )
    text = " ".join(text.split())
    parts = re.split(r"(?<!\S)(?=\d+\.\s+)", text)
    return [p for part in parts if (p := parse_player_chunk(part))]


def parse_game_events(soup, home_team, away_team):
    """Parses a /Game/Events/{id} page: period scores, a short box score, and the
    goal-by-goal log (time, scorer, assists). Returns None if the page doesn't look
    like a real, finished game report."""
    result = {
        "periodScores": [], "homeScore": None, "awayScore": None, "spectators": None,
        "shots": [None, None], "saves": [None, None], "pim": [None, None],
        "goals": [],
    }
    final_score_text = None
    for tr in soup.find_all("tr"):
        cells = [c.get_text(" ", strip=True) for c in tr.find_all("td", recursive=False)]
        if len(cells) < 4:
            continue
        label = cells[0].lower()
        if label not in ("shots", "saves", "pim"):
            continue
        away_label = next((i for i in range(2, len(cells)-1) if cells[i].lower() == label), None)
        if away_label is None:
            continue
        home_val, away_val = (int(value) if value.isdecimal() else None
                              for value in (cells[1], cells[away_label + 1]))
        result[label] = [home_val, away_val]
        if label == "shots":
            final_score_text = next((cell for cell in cells[2:away_label] if "final score" in cell.lower()), None)

    if final_score_text:
        m = re.search(r"(\d+)\s*-\s*(\d+)\s*\(([^)]+)\)", final_score_text)
        if m:
            result["homeScore"] = int(m.group(1))
            result["awayScore"] = int(m.group(2))
            for part in m.group(3).split(","):
                pm = re.match(r"\s*(\d+)\s*-\s*(\d+)\s*$", part)
                if pm:
                    result["periodScores"].append([int(pm.group(1)), int(pm.group(2))])
        sm = re.search(r"Spectators:\s*([\d\s]+)", final_score_text)
        if sm:
            digits = re.sub(r"\D", "", sm.group(1))
            if digits:
                result["spectators"] = int(digits)

    if result["homeScore"] is None:
        return None  # doesn't look like a real finished-game report page

    heading = next((th for th in soup.find_all("th")
                    if th.get_text(" ", strip=True) == "Goalkeeper Summary"), None)
    events_table = heading.find_parent("table") if heading else None
    if events_table is None:
        return result

    current_period = None
    raw_goals = []
    for tr in events_table.find_all("tr"):
        if tr.find_parent("table") is not events_table:
            continue
        tags = tr.find_all(["td", "th"], recursive=False)
        cells = [c.get_text(" ", strip=True) for c in tags]
        if not cells:
            continue
        first = cells[0]
        if not any(cells[1:]):
            if PERIOD_LABEL_RE.match(first):
                current_period = first.lower()
            elif first.lower() == "overtime":
                current_period = "Overtime"
            elif first.lower() in ("shootout", "game winning shot"):
                current_period = "Shootout"
            continue
        if len(cells) < 4:
            continue
        gm = GOAL_SCORE_RE.match(cells[1])
        if not gm:
            continue
        winning_shot = gm.group(3).strip() == "GWS"
        if winning_shot:
            if current_period != "Shootout" or tuple(map(int, gm.groups()[:2])) != (result["homeScore"], result["awayScore"]):
                continue
        elif not re.fullmatch(r"\d{1,3}:\d{2}", first):
            continue
        players = parse_goal_players(tags[3])
        if not players:
            continue
        raw_goals.append({
            "period": current_period,
            "time": "–" if winning_shot else first,
            "homeScore": int(gm.group(1)),
            "awayScore": int(gm.group(2)),
            "situation": gm.group(3).strip(),
            "scorer": players[0],
            "assists": players[1:],
        })

    # The page lists events newest-first; flip to natural chronological order. Who
    # actually scored is derived from the running score delta rather than the page's
    # short team-code abbreviation (e.g. "FRÖ"/"VÄX"), which doesn't reliably map back
    # onto our own team-name keys.
    raw_goals.reverse()
    prev_h, prev_a = 0, 0
    for g in raw_goals:
        if g["homeScore"] > prev_h:
            g["scoringTeam"] = home_team
        elif g["awayScore"] > prev_a:
            g["scoringTeam"] = away_team
        else:
            g["scoringTeam"] = None
        prev_h, prev_a = g["homeScore"], g["awayScore"]
        result["goals"].append(g)

    return result


def parse_games_table(table):
    """Parses one Schedule or Results table.

    stats.swehockey.se's schedule/results tables sometimes carry extra hidden/empty
    columns (varies by league and by season), so the "Team - Team" cell doesn't always
    sit at a fixed column index. Instead of assuming a column position, we scan every
    cell in the row and pick the one that actually matches the "Lag - Lag" pattern
    (with a letter on both sides, to rule out score cells like "3 - 2"). The result
    score and venue are then read relative to *that* cell's position, not a hardcoded
    index, so the parser keeps working even if swehockey adds/removes columns.
    """
    ht = header_text_of(table)
    if "date" not in ht or "game" not in ht:
        return []
    has_result_col = "result" in ht
    games = []
    # stats.swehockey.se only prints a Date cell on the *first* row of each day's game
    # group (a rowspan in the real markup) — continuation rows for the same day have
    # something else entirely in cell[0] (often a leaked time value). Without tracking
    # the last real date seen, every game except the day's first silently disappears,
    # which is exactly the "only one match per date shown" symptom that was reported.
    last_date = None
    for tr in table.find_all("tr"):
        if tr.find_parent("table") is not table:
            continue
        cell_tags = tr.find_all(["td", "th"], recursive=False)
        texts = [c.get_text(" ", strip=True) for c in cell_tags]
        if not texts or texts[0].lower() == "date":
            continue
        if all(not c for c in texts):
            continue

        date_match = re.match(r"^\d{4}-\d{2}-\d{2}(?=\s|$)", texts[0])

        game_idx = None
        home, away = "", ""
        for i, t in enumerate(texts[1:], start=1):
            m = TEAM_VS_RE.match(t)
            if m and _has_letter(m.group(1)) and _has_letter(m.group(2)):
                home, away = m.group(1).strip(), m.group(2).strip()
                game_idx = i
                break

        if date_match:
            date_raw = date_match.group()
            last_date = date_raw
        elif last_date is not None and game_idx is not None:
            # No date in this row, but we've seen one earlier in the table and this
            # row does contain a genuine "Lag - Lag" match — safe to attribute it to
            # the day's most recently seen date.
            date_raw = last_date
        else:
            # No date of its own, no established date yet, or no recognizable game
            # pattern at all (e.g. an ad/separator row) — can't safely place this row.
            continue

        if game_idx is None:
            # Row has its own date but nothing matched the "Lag - Lag" pattern
            # (unexpected row shape) — fall back to the old column-1 assumption
            # rather than dropping the row.
            game_text = texts[1] if len(texts) > 1 else ""
            parts = re.split(r"\s+-\s+", game_text)
            home = parts[0].strip() if len(parts) > 0 else ""
            away = parts[1].strip() if len(parts) > 1 else game_text
            game_idx = 1

        times = set()
        for cell in texts[:game_idx]:
            match = re.fullmatch(r"(?:\d{4}-\d{2}-\d{2}\s+)?((?:[01]\d|2[0-3]):[0-5]\d)", cell)
            if match:
                times.add(match.group(1))
        if len(times) == 1:
            date_raw = f"{date_raw} {times.pop()}"
        entry = {"date": date_raw, "home": home, "away": away, "played": False, "gameId": None}

        # Result: scan cells after the game cell for a "N - N" score (not anchored to
        # a fixed offset, since the number of columns between game and result varies).
        result_idx = None
        if has_result_col:
            for i in range(game_idx + 1, len(texts)):
                sm = re.match(r"^(\d+)\s*-\s*(\d+)$", texts[i])
                if sm:
                    entry["homeScore"] = int(sm.group(1))
                    entry["awayScore"] = int(sm.group(2))
                    entry["played"] = True
                    result_idx = i
                    if i < len(cell_tags):
                        entry["gameId"] = extract_game_id(cell_tags[i])
                    break

        # Venue/periods: whatever non-empty text remains after the game (and result,
        # if any) cell. The periods cell (e.g. "(20-15-10)") is distinguished from the
        # venue by containing a digit; venue text normally doesn't.
        start = (result_idx if result_idx is not None else game_idx) + 1
        remaining = [c for c in texts[start:] if c and c not in ("-", "—")]
        if remaining:
            if entry["played"] and re.search(r"\d", remaining[0]) and len(remaining) > 1:
                entry["periods"] = remaining[0].strip("() ")
                entry["venue"] = remaining[-1]
            else:
                entry["venue"] = remaining[-1]
        else:
            entry["venue"] = ""

        games.append(entry)
    return games


def merge_games(games):
    # A match may occur in multiple tables with different detail. Keep a final
    # score rather than a fixture, and carry over a known time for that match.
    unique = {}
    for g in games:
        day = g["date"].split()[0]
        key = (day, g["home"], g["away"])
        previous = unique.get(key)
        if previous is None:
            unique[key] = g.copy()
            continue
        preferred = g if (g["played"], bool(g.get("gameId"))) > (previous["played"], bool(previous.get("gameId"))) else previous
        merged = preferred.copy()
        timed = next((entry["date"] for entry in (preferred, g, previous) if " " in entry["date"]), None)
        if timed:
            merged["date"] = timed
        unique[key] = merged
    return list(unique.values())


def parse_schedule_results(soup):
    return merge_games(
        game for table in find_all_tables_by_headers(soup, ["date", "game"])
        for game in parse_games_table(table)
    )


def find_stat_header(table):
    """Match the actual column row, not a title or a nested layout table."""
    for tr in table.find_all("tr"):
        if tr.find_parent("table") is not table:
            continue
        cells = tr.find_all("th", recursive=False)
        headers = [c.get_text(" ", strip=True) for c in cells]
        if headers and headers[0].lower() in ("rk", "#"):
            if not any(c.get("colspan", "1") != "1" or c.get("rowspan", "1") != "1" for c in cells):
                return tr, ["Name" if h.casefold() == "player" else h for h in headers]
    return None, []


def parse_player_stat_table(soup, required_words, limit=60):
    for table in soup.find_all("table"):
        header, headers = find_stat_header(table)
        normalized = {h.casefold().rstrip(".") for h in headers}
        if not header or not set(required_words).issubset(normalized):
            continue
        rows = []
        for tr in table.find_all("tr"):
            if tr.find_parent("table") is not table:
                continue
            cells = [c.get_text(" ", strip=True) for c in tr.find_all("td", recursive=False)]
            if len(cells) != len(headers) or not re.fullmatch(r"[0-9]+\.?", cells[0]):
                continue
            rows.append({h or f"col{i}": cells[i] for i, h in enumerate(headers)})
            if len(rows) >= limit:
                break
        if rows:
            return rows
    return []


# The extra leaderboard pages use the same ranked-player column layout.
EXTRA_SKATER_STAT_PAGES = {
    "goals": "GoalScoringLeaders",
    "assists": "AssistLeaders",
    "plusMinus": "PlusMinusLeaders",
    "faceoffs": "FaceOffLeaders",
    "powerplay": "PowerplayLeaders",
    "shorthanded": "ShorthandedLeaders",
    "defensemen": "DefensemenLeaders",
    "penalties": "MostPenPlayers",
}

# Team-level stat pages with a single, flat (non-nested) header row that the generic
# parser can handle correctly. Attendance and (team) Faceoffs pages use two-row nested
# headers (Home/Away/Total groups) that parse_player_stat_table can't align correctly,
# so they're intentionally left out for now rather than shipping garbled columns.
TEAM_FAIR_PLAY_URL = "FairPlay"
TEAM_PP_PK_URL = "PowerplayAndPenaltyKilling"


def resolve_season(league_id):
    """Fetch the Overview page for league_id. If the standings show 0 GP everywhere
    (pre-season / off-season), walk back through the season <select> options and
    re-fetch until a season with at least one played game is found. Returns
    (season_id, season_label, overview_soup)."""
    url = f"{BASE}/ScheduleAndResults/Overview/{league_id}"
    html = fetch(url)
    soup = soupify(html)
    standings = parse_standings(soup)
    any_played = any(r["gp"] > 0 for r in standings)

    season_label = None
    select = soup.find("select", id=re.compile("season", re.I))
    if not select:
        # fall back to any <select> whose options look like "20XX-YY"
        for s in soup.find_all("select"):
            opts = s.find_all("option")
            if opts and re.match(r"^\d{4}-\d{2}$", opts[0].get_text(strip=True)):
                select = s
                break

    if any_played or not select:
        if select:
            cur_opt = select.find("option", selected=True) or select.find("option")
            season_label = cur_opt.get_text(strip=True) if cur_opt else None
        return league_id, season_label, soup

    options = select.find_all("option")
    for opt in options:
        val = opt.get("value")
        if not val or not val.isdigit():
            continue
        candidate_id = int(val)
        if candidate_id == league_id:
            continue
        try:
            cand_html = fetch(f"{BASE}/ScheduleAndResults/Overview/{candidate_id}")
        except RuntimeError:
            continue
        cand_soup = soupify(cand_html)
        cand_standings = parse_standings(cand_soup)
        if any(r["gp"] > 0 for r in cand_standings):
            return candidate_id, opt.get_text(strip=True), cand_soup
    # nothing with games found — return the original (all-zero) season
    cur_opt = select.find("option", selected=True) or select.find("option")
    season_label = cur_opt.get_text(strip=True) if cur_opt else None
    return league_id, season_label, soup


def scrape_statistics(league_id):
    scoring, goalies = [], []
    try:
        scoring_html = fetch(f"{BASE}/Players/Statistics/ScoringLeaders/{league_id}")
        scoring = parse_player_stat_table(soupify(scoring_html), ["name", "team", "tp"], limit=60)
    except RuntimeError:
        pass
    try:
        goalies_html = fetch(f"{BASE}/Players/Statistics/LeadingGoaliesSVS/{league_id}")
        goalies = parse_player_stat_table(soupify(goalies_html), ["name", "team", "svs%"], limit=40)
    except RuntimeError:
        pass

    # Extra skater leaderboards (goals, assists, +/-, faceoffs, powerplay, shorthanded,
    # defensemen, penalty minutes). Each page is fetched independently and wrapped in its
    # own try/except so one broken/renamed URL doesn't take down the whole sync.
    player_stats = {}
    for key, slug in EXTRA_SKATER_STAT_PAGES.items():
        try:
            html = fetch(f"{BASE}/Players/Statistics/{slug}/{league_id}")
            player_stats[key] = parse_player_stat_table(soupify(html), ["name", "team", "gp"], limit=60)
        except RuntimeError:
            player_stats[key] = []

    goalie_gaa = []
    try:
        gaa_html = fetch(f"{BASE}/Players/Statistics/LeadingGoaliesGAA/{league_id}")
        goalie_gaa = parse_player_stat_table(soupify(gaa_html), ["team", "gaa"], limit=40)
    except RuntimeError:
        pass

    # Team stats: Powerplay-efficiency + Penalty-killing live on the same page as two
    # separate tables; match the percentage column rather than their position.
    team_powerplay, team_penalty_kill, team_fair_play = [], [], []
    try:
        pppk_html = fetch(f"{BASE}/Teams/Statistics/{TEAM_PP_PK_URL}/{league_id}")
        pppk_soup = soupify(pppk_html)
        team_powerplay = parse_player_stat_table(pppk_soup, ["team", "pp%"], limit=20)
        team_penalty_kill = parse_player_stat_table(pppk_soup, ["team", "pk%"], limit=20)
    except RuntimeError:
        pass
    try:
        fp_html = fetch(f"{BASE}/Teams/Statistics/{TEAM_FAIR_PLAY_URL}/{league_id}")
        team_fair_play = parse_player_stat_table(soupify(fp_html), ["team", "pavg"], limit=20)
    except RuntimeError:
        pass

    return {
        "scoringLeaders": scoring,
        "goalieLeaders": goalies,
        "goalieGAA": goalie_gaa,
        "playerStats": player_stats,
        "teamStats": {
            "powerplay": team_powerplay,
            "penaltyKilling": team_penalty_kill,
            "fairPlay": team_fair_play,
        },
    }


def scrape_league(key, cfg):
    league_id, season_label, overview_soup = resolve_season(cfg["id"])

    standings = parse_standings(overview_soup)
    games = parse_schedule_results(overview_soup)

    # Do not let a short Overview replace the full schedule on a source error.
    schedule_html = fetch(f"{BASE}/ScheduleAndResults/Schedule/{league_id}")
    schedule = parse_schedule_results(soupify(schedule_html))
    if len(schedule) < 14:
        raise RuntimeError("The scheduled games table was missing or incomplete")
    games = merge_games([*schedule, *games])

    stats = scrape_statistics(league_id)

    games.sort(key=lambda g: g["date"])
    played = [g for g in games if g.get("played")]
    upcoming = [g for g in games if not g.get("played")]
    recent = played[-30:]

    # Goal-by-goal + short box score for every game shown in the "Resultat" list, to
    # power the match-facts pop-up. One request per game, so this is intentionally
    # capped to what's actually displayed (last 30) rather than the whole season.
    # Best-effort per game: a single broken/renamed game page must not take down the
    # whole sync, it just means that one game won't have a pop-up on the frontend.
    game_details = {}
    for g in recent:
        gid = g.get("gameId")
        if not gid:
            continue
        try:
            ev_html = fetch(f"{BASE}/Game/Events/{gid}")
            details = parse_game_events(soupify(ev_html), g["home"], g["away"])
            if details and (details["homeScore"], details["awayScore"]) == (g["homeScore"], g["awayScore"]):
                game_details[str(gid)] = details
        except RuntimeError:
            pass

    return {
        "label": cfg["label"],
        "leagueId": league_id,
        "seasonLabel": season_label,
        "standings": standings,
        "recentResults": recent,
        "upcoming": upcoming[:30],
        **stats,
        "gameDetails": game_details,
    }


def score_matches(detail, game):
    return isinstance(detail, dict) and (detail.get("homeScore"), detail.get("awayScore")) == (
        game.get("homeScore"), game.get("awayScore")
    )


def reconcile_league(fresh, prior, prior_timestamp, now):
    standings = fresh["standings"]
    if (len(standings) != 14 or {r["rank"] for r in standings} != set(range(1, 15))
            or len({r["team"] for r in standings}) != 14 or not fresh.get("seasonLabel")):
        raise ValueError("Incomplete standings or unverified season")
    if prior and prior.get("seasonLabel") and fresh["seasonLabel"] < prior["seasonLabel"]:
        raise ValueError("Source fell back to an older season")
    if not prior or any(fresh.get(k) != prior.get(k) for k in ("leagueId", "seasonLabel")):
        prior = {}   # Do not merge unrelated seasons.
    if prior.get("recentResults") and len(fresh["recentResults"]) < len(prior["recentResults"]):
        raise ValueError("Published results have unexpectedly disappeared")
    if not fresh["recentResults"] and any(r["gp"] > 0 for r in standings):
        raise ValueError("Games were played, but no results were found")

    old_sync = prior.get("sync", {})
    old_default = old_sync.get("updated_at") or prior_timestamp
    old_retained = old_sync.get("retained", {})
    kept, missing = {}, []

    def preserve(new, old, key, path, required=False):
        if new.get(key):
            return
        if old.get(key):
            new[key] = old[key]
            kept[path] = old_retained.get(path) or old_default
        elif required:
            missing.append(path)

    played = bool(fresh["recentResults"])
    for key in ("scoringLeaders", "goalieLeaders", "goalieGAA"):
        preserve(fresh, prior, key, key, required=played)
    for group in ("playerStats", "teamStats"):
        for key in fresh[group]:
            if group == "teamStats" and len({row.get("Team") for row in fresh[group][key] if row.get("Team")}) != 14:
                fresh[group][key] = []
            preserve(fresh[group], prior.get(group, {}), key, f"{group}.{key}", required=played)

    details = fresh["gameDetails"]
    prior_details = prior.get("gameDetails", {})
    for game in fresh["recentResults"]:
        if not game.get("gameId"):
            continue
        gid = str(game["gameId"])
        path = f"gameDetails.{gid}"
        current = details.get(gid)
        old = prior_details.get(gid)
        expected = game["homeScore"] + game["awayScore"]
        if score_matches(current, game) and len(current.get("goals", [])) == expected:
            continue
        if (score_matches(old, game) and len(old.get("goals", [])) >
                (len(current.get("goals", [])) if score_matches(current, game) else -1)):
            details[gid] = old
            kept[path] = old_retained.get(path) or old_default
        if len(details.get(gid, {}).get("goals", [])) != expected:
            missing.append(path)

    fresh["sync"] = {"status": "partial" if kept or missing else "fresh",
                     "updated_at": now, "retained": kept, "missing": missing}
    return fresh


def main():
    path = Path(OUT_FILE)
    previous = {}
    if path.exists():
        previous = json.loads(path.read_text(encoding="utf-8"))
    previous_leagues = previous.get("leagues", {})
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    out = {"fetched_at": now, "leagues": {}}
    fresh_count = 0
    for key, cfg in LEAGUES.items():
        prior = previous_leagues.get(key)
        try:
            league = reconcile_league(scrape_league(key, cfg), prior, previous.get("fetched_at"), now)
            out["leagues"][key] = league
            fresh_count += 1
            if league["sync"]["status"] == "partial":
                print(f"::warning::{cfg['label']}: retained {len(league['sync']['retained'])} and missing "
                      f"{len(league['sync']['missing'])} sources", file=sys.stderr)
        except (ValueError, KeyError, TypeError, RuntimeError) as e:
            print(f"::warning::{cfg['label']}: update unavailable: {e}", file=sys.stderr)
            if prior:
                out["leagues"][key] = {
                    **prior,
                    "sync": {**prior.get("sync", {}),
                             "updated_at": prior.get("sync", {}).get("updated_at") or previous.get("fetched_at"),
                             "status": "carried"},
                }

    if not fresh_count:
        raise SystemExit("No usable league update; published data left unchanged.")
    if set(out["leagues"]) != set(LEAGUES):
        raise SystemExit("A league has no usable data or backup; published data left unchanged.")

    temp_path = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as temp:
            temp_path = Path(temp.name)
            json.dump(out, temp, ensure_ascii=False, separators=(",", ":"))
        temp_path.replace(path)
    finally:
        if temp_path and temp_path.exists():
            temp_path.unlink()
    print(f"Wrote {OUT_FILE}")


if __name__ == "__main__":
    main()
