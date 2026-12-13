"""Build the active-roster whitelist and the QB starter file from ESPN.

The two CSVs match the pre-lock gate. The whitelist uses a ``name`` column.
The starter file uses ``Team,Starter,backups_hard_exclude,status``.

Sources, all public:

- ``.../football/nfl/scoreboard?dates=YYYYMMDD``
- ``.../football/nfl/teams/{id}/roster``
- ``.../football/nfl/teams/{id}/injuries``
- ``.../football/nfl/teams/{id}/depthcharts``
"""

from __future__ import annotations

import csv
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from ceminidfs.data.availability import fold_person

ESPN_SITE = "https://site.api.espn.com/apis/site/v2/sports/football/nfl"
EASTERN = ZoneInfo("America/New_York")
DAYTIME_CUTOFF_HOUR = 20
USER_AGENT = "Mozilla/5.0 (compatible; CeminiDFS/roster-gates)"

# FanDuel prints WAS, JAX, and LAR. ESPN prints WSH for Washington.
FANDUEL_TEAM = {
    "WSH": "WAS",
    "WAS": "WAS",
    "JAC": "JAX",
    "JAX": "JAX",
    "LA": "LAR",
    "LAR": "LAR",
}

WHITELIST_FIELDS = ("name", "team", "position")
QB_FIELDS = ("Team", "Starter", "backups_hard_exclude", "status")

# Roster status types that are not the active 53.
_HARD_ROSTER = frozenset(
    {
        "practice squad",
        "injured reserve",
        "physically unable to perform",
        "non football injury",
        "suspended",
        "waived",
        "retired",
        "exempt",
    }
)
# Injury labels that remove a player from the active whitelist.
_HARD_INJURY = frozenset(
    {
        "out",
        "o",
        "doubtful",
        "d",
        "ir",
        "pup",
        "nfi",
        "suspended",
        "waived",
        "injured reserve",
        "physically unable to perform",
        "non football injury",
        "practice squad",
    }
)


@dataclass(frozen=True)
class GatePlayer:
    """One ESPN roster player after the team code is in FanDuel form."""

    name: str
    team: str
    position: str
    roster_status: str
    injury_status: str
    injury_date: str = ""


def fanduel_team(value: object) -> str:
    """Return the FanDuel team code for an ESPN abbreviation."""

    token = str(value or "").strip().upper()
    return FANDUEL_TEAM.get(token, token)


def parse_confirm_qb(values: Sequence[str] | None) -> dict[str, str]:
    """Parse ``TEAM=Player Name`` overrides into FanDuel team codes."""

    parsed: dict[str, str] = {}
    for raw in values or []:
        team, sep, name = str(raw).partition("=")
        team = fanduel_team(team.strip().strip('"'))
        name = name.strip().strip('"')
        if not sep or not team or not name:
            raise ValueError(f"confirm-qb needs TEAM=Name: {raw!r}")
        parsed[team] = name
    return parsed


def _fold_status(value: object) -> str:
    text = str(value or "").casefold().replace("-", " ").replace("/", " ")
    return " ".join(text.split())


def _has_hard_token(text: str, tokens: frozenset[str]) -> bool:
    """True when a folded status is, or contains, a hard token.

    A one-word token must be a whole word. ``d`` does not match ``day``.
    A multi-word token may sit inside a longer label.
    """

    if not text:
        return False
    if text in tokens:
        return True
    words = set(text.split())
    for token in tokens:
        if " " in token and token in text:
            return True
        if " " not in token and token in words:
            return True
    return False


def is_hard_inactive(roster_status: object, injury_status: object) -> bool:
    """True for Practice Squad, IR, PUP, NFI, Suspended, Out, Doubtful, or waived.

    Questionable is not a hard status. The player stays on the active list.
    """

    if _has_hard_token(_fold_status(roster_status), _HARD_ROSTER):
        return True
    return _has_hard_token(_fold_status(injury_status), _HARD_INJURY)


def is_daytime_kickoff(stamp: object, slate_date: str) -> bool:
    """True when the kickoff is on ``slate_date`` in New York and before 8:00 p.m."""

    text = str(stamp or "").strip()
    if not text:
        return False
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    moment = datetime.fromisoformat(text).astimezone(EASTERN)
    if moment.date().isoformat() != slate_date:
        return False
    return moment.hour < DAYTIME_CUTOFF_HOUR


def slate_teams_from_scoreboard(
    payload: Mapping[str, Any],
    slate_date: str,
) -> list[tuple[str, str]]:
    """Return ``(fanduel_team, espn_id)`` for the Sunday daytime slate."""

    found: dict[str, str] = {}
    for event in payload.get("events") or []:
        if not isinstance(event, Mapping):
            continue
        if not is_daytime_kickoff(event.get("date"), slate_date):
            continue
        competitions = event.get("competitions") or []
        for competition in competitions:
            if not isinstance(competition, Mapping):
                continue
            for side in competition.get("competitors") or []:
                if not isinstance(side, Mapping):
                    continue
                team = side.get("team") or {}
                if not isinstance(team, Mapping):
                    continue
                abbr = fanduel_team(team.get("abbreviation"))
                team_id = str(team.get("id") or "").strip()
                if abbr and team_id:
                    found[abbr] = team_id
    return sorted(found.items())


def _latest_injury(items: object) -> tuple[str, str]:
    if not isinstance(items, list) or not items:
        return "", ""

    def injury_date(item: object) -> str:
        if not isinstance(item, Mapping):
            return ""
        return str(item.get("date") or "")

    chosen = max(items, key=injury_date)
    if not isinstance(chosen, Mapping):
        return "", ""
    status = chosen.get("status") or ""
    if isinstance(status, Mapping):
        status = status.get("name") or status.get("description") or status.get("type") or ""
    return str(status or "").strip(), str(chosen.get("date") or "")


def players_from_roster(payload: Mapping[str, Any], team: str) -> list[GatePlayer]:
    """Read one team roster. Grouped and flat athlete lists both work."""

    athletes = payload.get("athletes") or []
    raw_rows: list[Mapping[str, Any]] = []
    for group in athletes:
        if not isinstance(group, Mapping):
            continue
        items = group.get("items")
        if isinstance(items, list):
            raw_rows.extend(item for item in items if isinstance(item, Mapping))
        elif group.get("displayName") or group.get("fullName"):
            raw_rows.append(group)
    players: list[GatePlayer] = []
    for item in raw_rows:
        name = str(item.get("displayName") or item.get("fullName") or "").strip()
        if not name:
            continue
        position = item.get("position") or {}
        abbr = ""
        if isinstance(position, Mapping):
            abbr = str(position.get("abbreviation") or "").strip().upper()
        status = item.get("status") or {}
        roster_status = ""
        if isinstance(status, Mapping):
            roster_status = str(status.get("type") or status.get("name") or "")
        injury_status, injury_date = _latest_injury(item.get("injuries"))
        players.append(
            GatePlayer(
                name=name,
                team=team,
                position=abbr,
                roster_status=roster_status,
                injury_status=injury_status,
                injury_date=injury_date,
            )
        )
    return players


def injury_index(payload: Any) -> dict[str, tuple[str, str]]:
    """Return ``fold_person(name) -> (status, date)`` from an injuries payload."""

    rows: list[tuple[str, str, str]] = []

    def take(item: Mapping[str, Any]) -> None:
        athlete = item.get("athlete") if isinstance(item.get("athlete"), Mapping) else item
        if not isinstance(athlete, Mapping):
            return
        name = str(athlete.get("displayName") or athlete.get("fullName") or "").strip()
        status = item.get("status") or ""
        if isinstance(status, Mapping):
            status = status.get("name") or status.get("description") or status.get("type") or ""
        if name and str(status or "").strip():
            rows.append((name, str(status).strip(), str(item.get("date") or "")))

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
            return
        if not isinstance(node, Mapping):
            return
        nested = node.get("injuries")
        if isinstance(nested, list) and node.get("athlete") is None and "status" not in node:
            walk(nested)
            return
        if node.get("athlete") or node.get("displayName"):
            take(node)
        for key in ("items", "athletes", "teams"):
            if key in node:
                walk(node.get(key))

    walk(payload)
    index: dict[str, tuple[str, str]] = {}
    for name, status, date in rows:
        key = fold_person(name)
        current = index.get(key)
        if current is None or date >= current[1]:
            index[key] = (status, date)
    return index


def apply_injury_feed(
    players: Sequence[GatePlayer],
    feed: Mapping[str, tuple[str, str]],
) -> list[GatePlayer]:
    """Overlay the injuries endpoint when its date is newer than the roster row."""

    merged: list[GatePlayer] = []
    for player in players:
        update = feed.get(fold_person(player.name))
        if update is None or update[1] < player.injury_date:
            merged.append(player)
            continue
        merged.append(
            GatePlayer(
                name=player.name,
                team=player.team,
                position=player.position,
                roster_status=player.roster_status,
                injury_status=update[0],
                injury_date=update[1],
            )
        )
    return merged


def active_whitelist_rows(players: Sequence[GatePlayer]) -> list[dict[str, str]]:
    """Return active 53-man rows. Hard statuses and practice-squad rows stay out."""

    rows: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for player in players:
        if is_hard_inactive(player.roster_status, player.injury_status):
            continue
        key = (player.team, fold_person(player.name))
        if not key[1] or key in seen:
            continue
        seen.add(key)
        rows.append({"name": player.name, "team": player.team, "position": player.position})
    rows.sort(key=lambda row: (row["team"], row["name"].casefold()))
    return rows


def depth_chart_qbs(payload: Mapping[str, Any]) -> list[str]:
    """Return QB names in depth-chart order from the first chart that lists them."""

    charts = payload.get("depthchart") or payload.get("depthcharts") or []
    if isinstance(charts, Mapping):
        charts = [charts]
    for chart in charts:
        if not isinstance(chart, Mapping):
            continue
        positions = chart.get("positions") or {}
        if not isinstance(positions, Mapping):
            continue
        block = positions.get("qb") or positions.get("QB") or {}
        if not isinstance(block, Mapping):
            continue
        names: list[str] = []
        for athlete in block.get("athletes") or []:
            if not isinstance(athlete, Mapping):
                continue
            nested = athlete.get("athlete") if isinstance(athlete.get("athlete"), Mapping) else {}
            name = str(athlete.get("displayName") or nested.get("displayName") or "").strip()
            if name and name not in names:
                names.append(name)
        if names:
            return names
    return []


def qb_starter_rows(
    players: Sequence[GatePlayer],
    depth_names: Mapping[str, Sequence[str]],
    confirm_qb: Mapping[str, str] | None = None,
) -> list[dict[str, str]]:
    """Pick the healthy QB1 and list every other rostered QB as a backup.

    ``confirm_qb`` forces one starter and marks that row ``confirmed``.
    A practice-squad quarterback is not rostered for this file.
    """

    forced = {team: name for team, name in (confirm_qb or {}).items()}
    by_team: dict[str, list[GatePlayer]] = {}
    for player in players:
        if player.position != "QB":
            continue
        if _fold_status(player.roster_status) == "practice squad":
            continue
        by_team.setdefault(player.team, []).append(player)

    rows: list[dict[str, str]] = []
    for team in sorted(set(by_team) | set(forced)):
        rostered = by_team.get(team, [])
        by_key = {fold_person(player.name): player for player in rostered}
        healthy = [
            player
            for player in rostered
            if not is_hard_inactive(player.roster_status, player.injury_status)
        ]
        healthy_keys = {fold_person(player.name) for player in healthy}
        ordered: list[GatePlayer] = []
        for name in depth_names.get(team, ()):
            player = by_key.get(fold_person(name))
            if player is not None and fold_person(player.name) in healthy_keys:
                ordered.append(player)
        for player in healthy:
            if fold_person(player.name) not in {fold_person(item.name) for item in ordered}:
                ordered.append(player)

        override = forced.get(team, "")
        if override:
            starter_name = override
            status = "confirmed"
        elif ordered:
            starter_name = ordered[0].name
            injury = _fold_status(ordered[0].injury_status)
            status = "Q" if injury == "questionable" else "depth_chart"
        else:
            continue

        starter_key = fold_person(starter_name)
        backups = [
            player.name
            for player in sorted(rostered, key=lambda item: item.name.casefold())
            if fold_person(player.name) != starter_key
        ]
        rows.append(
            {
                "Team": team,
                "Starter": starter_name,
                "backups_hard_exclude": "|".join(backups),
                "status": status,
            }
        )
    return rows


def write_whitelist_csv(path: str | Path, rows: Sequence[Mapping[str, str]]) -> Path:
    return _write_csv(path, WHITELIST_FIELDS, rows)


def write_qb_starters_csv(path: str | Path, rows: Sequence[Mapping[str, str]]) -> Path:
    return _write_csv(path, QB_FIELDS, rows)


def _write_csv(path: str | Path, fields: Sequence[str], rows: Sequence[Mapping[str, str]]) -> Path:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(fields), extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({field: row.get(field, "") for field in fields})
    return destination


def fetch_json(url: str, timeout: float = 30.0) -> Any:
    """GET one ESPN JSON document."""

    request = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def fetch_and_write_gates(
    slate_date: str,
    out_dir: str | Path = "dfs-slate",
    *,
    confirm_qb: Mapping[str, str] | None = None,
) -> tuple[Path, Path]:
    """Download the daytime slate and write both gate CSVs."""

    try:
        datetime.strptime(slate_date, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError(f"date must be YYYY-MM-DD: {slate_date}") from exc

    stamp = slate_date.replace("-", "")
    scoreboard = fetch_json(f"{ESPN_SITE}/scoreboard?dates={stamp}")
    teams = slate_teams_from_scoreboard(scoreboard, slate_date)
    if not teams:
        raise RuntimeError(f"ESPN scoreboard has no daytime games on {slate_date}")

    def load_team(item: tuple[str, str]) -> tuple[str, list[GatePlayer], list[str]]:
        abbr, team_id = item
        roster = fetch_json(f"{ESPN_SITE}/teams/{team_id}/roster")
        injuries = fetch_json(f"{ESPN_SITE}/teams/{team_id}/injuries")
        depth = fetch_json(f"{ESPN_SITE}/teams/{team_id}/depthcharts")
        players = apply_injury_feed(players_from_roster(roster, abbr), injury_index(injuries))
        return abbr, players, depth_chart_qbs(depth)

    players: list[GatePlayer] = []
    depth_names: dict[str, list[str]] = {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        for abbr, team_players, qbs in pool.map(load_team, teams):
            players.extend(team_players)
            depth_names[abbr] = qbs

    directory = Path(out_dir)
    whitelist_path = directory / f"active_roster_whitelist_{slate_date}.csv"
    starter_path = directory / f"qb_starters_{slate_date}.csv"
    write_whitelist_csv(whitelist_path, active_whitelist_rows(players))
    write_qb_starters_csv(starter_path, qb_starter_rows(players, depth_names, confirm_qb))
    return whitelist_path, starter_path
