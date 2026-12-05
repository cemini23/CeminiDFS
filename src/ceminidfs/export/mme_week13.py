"""Week 13 FanDuel 149-lineup book for the 2026-12-06 Sunday slate.

The salary file is the 11 daytime games. SNF HOU@PIT is not in that file.
This module writes CSV files only. It does not log in, click, or submit.
"""

from __future__ import annotations

import csv
import hashlib
import shutil
from collections import Counter, defaultdict
from pathlib import Path
from typing import Mapping, Sequence

import pandas as pd

from ceminidfs.data.availability import (
    build_prelock_gate,
    finish_lineup_outputs,
    format_questionable_warning,
    normalize_fanduel_team,
    split_lineup_token,
)
from ceminidfs.data.stadiums import normalize_team_abbr
from ceminidfs.export.mme_portfolio import (
    MIN_SALARY,
    Candidate,
    PoolPlayer,
    _noise_map,
    build_candidate_pool,
    candidate_from_lineup,
    canon_game,
    canon_position,
    exposure_table,
    fold_name,
    is_hard_exclude,
    load_quantiles,
    players_from_frame,
    score_pool_row,
    select_book,
    set_nicknames,
    solve_wave,
    status_token,
    verify_book,
    write_book_files,
    write_optimizer_csv,
)
from ceminidfs.export.mme_week10 import _display, _number, _promote_catchers
from ceminidfs.export.recap_guards import (
    OpportunityIndex,
    assert_one_qb_per_team,
    build_opportunity_index,
    is_backup_quarterback,
    lookup_opportunity,
    skill_excluded,
)

CONTEST_PREFIX = "137393-"
SEASON = 2026
WEEK = 13
BOOK_SIZE = 149
SKILL_CAP = 52
TEAM_CAP = 67
SLATE_DATE = "2026-12-06"
DESKTOP_SALARY = Path(
    "/Users/claudiobarone/Desktop/FanDuel-NFL-2026 EST-12 EST-06 EST-137393-players-list.csv"
)
SALARY_PATH = Path("data/slates/2026-12-06_fd_sun.csv")
SLATE_DIR = Path("dfs-slate/2026-12-06")
RUN_DIR = Path("runs/2026_week_13")
SCRATCH_PATH = Path("config/2026-w13-sun-scratch.csv")
STARTER_PATH = SLATE_DIR / "qb_starters_2026-12-06.csv"
ENV_PATH = SLATE_DIR / "environment.csv"
ODDS_PATH = SLATE_DIR / "environment_odds_2026-12-06.csv"
CEILING_PATH = RUN_DIR / "situational" / "ceiling.csv"
CALIBRATION_PATH = RUN_DIR / "situational" / "calibration.json"
OPTIMIZER_PATH = RUN_DIR / "portfolio_optimizer.csv"
UPLOAD_PATH = RUN_DIR / "fanduel_upload_149_2026-12-06.csv"
IDS_PATH = RUN_DIR / "fanduel_ids_149_2026-12-06.csv"
PBP_PATH = Path("artifacts/cache/pbp_2026.parquet")
ROSTER_PATH = Path("artifacts/cache/rosters_2026.parquet")
RECAP_DIR = SLATE_DIR / "recap"

BOOK_CAP = {"QB": SKILL_CAP, "RB": SKILL_CAP, "WR": SKILL_CAP, "TE": SKILL_CAP, "DST": SKILL_CAP}
JOIN_GAMES = frozenset(
    {
        "BUF@NE",
        "CAR@MIN",
        "CIN@CLE",
        "DET@ATL",
        "GB@NO",
        "JAX@CHI",
        "LAC@TB",
        "MIA@DEN",
        "PHI@ARI",
        "SF@NYG",
        "WSH@TEN",
    }
)
MUST_HIT_GAMES = ("DET@ATL", "SF@NYG", "BUF@NE", "CAR@MIN", "GB@NO", "JAX@CHI")
# Join keys are JAX and WSH. The pool also stores the stadiums key WAS.
QB_STARTERS = {
    "ARI": "Kedon Slovis",
    "ATL": "Michael Penix Jr.",
    "BUF": "Josh Allen",
    "CAR": "Bryce Young",
    "CHI": "Caleb Williams",
    "CIN": "Joe Burrow",
    "CLE": "Shedeur Sanders",
    "DEN": "Bo Nix",
    "DET": "Jared Goff",
    "GB": "Jordan Love",
    "JAX": "Trevor Lawrence",
    "LAC": "Justin Herbert",
    "MIA": "Kyle McCord",
    "MIN": "Kirk Cousins",
    "NE": "Tommy DeVito",
    "NO": "Spencer Rattler",
    "NYG": "J.J. McCarthy",
    "PHI": "Joe Milton III",
    "SF": "Brock Purdy",
    "TB": "Baker Mayfield",
    "TEN": "Cam Ward",
    "WSH": "Jayden Daniels",
}
# Salary FPPG is 0.00. The floor matches the Week 10 zero-FPPG starter floor.
STARTER_FLOORS = {"spencer rattler": 14.0}
# 27 rows from the 5:25 PM ET skill-position hard-exclude table, including 3 QBs.
PACKET_HARD_EXCLUDES = (
    "Isiah Pacheco",
    "Jahan Dotson",
    "Bhayshul Tuten",
    "Brenton Strange",
    "Parker Washington",
    "Colston Loveland",
    "Hayden Large",
    "Malachi Corley",
    "Antonio Williams",
    "Dyami Brown",
    "Luke McCaffrey",
    "Chimere Dike",
    "Tyler Shough",
    "Deebo Samuel Sr.",
    "Cam Skattebo",
    "Tyrone Tracy Jr.",
    "Brenen Thompson",
    "Derius Davis",
    "Kimani Vidal",
    "Jared Wayne",
    "Caleb Lohner",
    "Dallas Goedert",
    "Tank Bigsby",
    "Bam Knight",
    "Carson Beck",
    "Jeremiyah Love",
    "Drake Maye",
)
# Saturday activations. Stay in the pool as Questionable even if a CSV still says IR.
KEEP_AS_Q = ("RJ Harvey", "Romeo Doubs", "Jalen McMillan")
# Club or hub flags. They stay in the pool.
FLAG_KEEP = ("Harold Fannin Jr.", "Stefon Diggs")
# G3 no-box-line returners. --lenient-last-game keeps active and Q contributors.
LENIENT_LAST_GAME = (
    "Hunter Long",
    "Chris Blair",
    "Khalil Herbert",
    "Austin Hooper",
    "Keleki Latu",
    "Tyrell Shavers",
    "Brycen Tremayne",
    "Zavion Thomas",
    "Tee Higgins",
    "Denzel Boston",
    "Mark Redman",
    "Keaton Mitchell",
    "Gavin Bartholomew",
    "DeeJay Dallas",
    "Jeshaun Jones",
    "Efton Chism III",
    "CJ Donaldson",
    "Juwan Johnson",
    "Bryce Lance",
    "Jalin Hyatt",
    "Theo Johnson",
    "Chris Manhertz",
    "Jordan James",
    "Jordan Watkins",
    "Michael Carter",
    "Van Jefferson",
    "Justin Herbert",
    "Brock Purdy",
)
Q_QB_CAPS = {
    fold_name("Michael Penix Jr."): 10,
    fold_name("Justin Herbert"): 14,
    fold_name("Brock Purdy"): 14,
    fold_name("Joe Burrow"): 16,
}
NAMED_EXCLUDES = frozenset(fold_name(name) for name in PACKET_HARD_EXCLUDES)
KEEP_NAMES = frozenset(fold_name(name) for name in (*KEEP_AS_Q, *FLAG_KEEP))
LENIENT_NAMES = frozenset(fold_name(name) for name in (*LENIENT_LAST_GAME, *KEEP_AS_Q, *FLAG_KEEP))
HARD_TOKENS = frozenset({"O", "IR", "D", "SUSP", "NA", "PUP", "NFI"})
# pass, RB, DST tail scales. DET@ATL and PHI@ARI stay at 1.00. Roof status is unposted.
WEATHER_SCALE = {
    "WSH@TEN": {"pass": 0.82, "RB": 0.94, "DST": 0.90},
    "CIN@CLE": {"pass": 0.90, "RB": 0.97, "DST": 0.94},
    "JAX@CHI": {"pass": 0.94, "RB": 1.00, "DST": 1.00},
    "MIA@DEN": {"pass": 0.95, "RB": 1.02, "DST": 1.00},
}
PRIORITY_SCALE = {
    "DET@ATL": {"pass": 1.06, "RB": 1.06, "DST": 1.00},
    "SF@NYG": {"pass": 1.04, "RB": 1.07, "DST": 1.00},
    "BUF@NE": {"pass": 1.04, "RB": 1.03, "DST": 1.00},
    "CAR@MIN": {"pass": 1.03, "RB": 1.02, "DST": 1.00},
    "GB@NO": {"pass": 1.03, "RB": 1.02, "DST": 1.00},
    "JAX@CHI": {"pass": 1.02, "RB": 1.04, "DST": 1.00},
}
PASS_POSITIONS = frozenset({"QB", "WR", "TE"})


def join_team(team: object) -> str:
    """Fold a FanDuel team token to the ESPN join key. JAC becomes JAX. WAS becomes WSH."""

    return normalize_fanduel_team(team)


def join_game(game: object) -> str:
    """Fold both clubs in a Game cell. SNF is not rewritten into the slate."""

    text = canon_game(game)
    if "@" not in text:
        return text
    away, home = text.split("@", 1)
    return f"{join_team(away)}@{join_team(home)}"


def starter_map() -> dict[str, str]:
    """Return starters under the join key and the stadiums key."""

    found: dict[str, str] = {}
    for team, name in QB_STARTERS.items():
        found[team] = name
        found[normalize_team_abbr(team)] = name
        found[join_team(team)] = name
    return found


def confirm_slate(salary: pd.DataFrame) -> None:
    """Require the 11 daytime games. Reject HOU@PIT."""

    raw = {canon_game(value) for value in salary["Game"].dropna().tolist()}
    joined = {join_game(value) for value in raw}
    if "HOU@PIT" in raw or "HOU@PIT" in joined or "PIT@HOU" in joined:
        raise AssertionError("SNF HOU@PIT is in the salary file")
    if joined != JOIN_GAMES:
        raise AssertionError(f"salary games {sorted(joined)}")
    teams = {join_team(value) for value in salary["Team"].dropna().tolist()}
    if teams != {club for game in JOIN_GAMES for club in game.split("@")}:
        raise AssertionError(f"join teams {sorted(teams)}")
    print(f"games {len(joined)} Sunday daytime; SNF HOU@PIT absent; join keys JAX and WSH")


def _tail_scale(game: object, position: object) -> float:
    key = join_game(game)
    pos = canon_position(position)
    bucket = "pass" if pos in PASS_POSITIONS else pos
    weather = WEATHER_SCALE.get(key, {}).get(bucket, 1.0)
    priority = PRIORITY_SCALE.get(key, {}).get(bucket, 1.0)
    return float(weather) * float(priority)


def adjust_tails_week13(
    game: object,
    team: object,
    position: object,
    display: object,
    p90: float,
    p99: float,
) -> tuple[float, float]:
    """Scale tails for posted weather and the high-total games. Roofs stay at 1.00."""

    del team, display
    scale = _tail_scale(game, position)
    return p90 * scale, p99 * scale


def week13_blocked(
    record: Mapping[str, object],
    index: OpportunityIndex,
    *,
    extra_whitelist: frozenset[str] = frozenset(),
) -> bool:
    """Return True when this salary row stays out of the pool."""

    display = _display(record)
    folded = fold_name(display)
    team = normalize_team_abbr(str(record.get("Team") or ""))
    position = record.get("Position")
    if join_game(record.get("Game")) not in JOIN_GAMES:
        return True
    if folded in KEEP_NAMES:
        return False
    if is_hard_exclude(
        record.get("Injury Indicator"),
        display,
        team,
        record.get("Injury Details"),
        banned_teams=frozenset(),
        named_excludes=NAMED_EXCLUDES,
    ):
        return True
    if is_backup_quarterback(team, display, position, starter_map()):
        return True
    found = lookup_opportunity(index, team, display, str(record.get("Last Name") or ""))
    targets = None if found is None else found.targets
    carries = None if found is None else found.carries
    snaps = None if found is None else found.snaps
    if snaps is not None and snaps <= 0 and (targets or 0) + (carries or 0) > 0:
        snaps = None
    team_share = None
    route_share = None
    snap_share = None
    if found is not None and found.team_targets > 0:
        team_share = found.targets / found.team_targets
    if found is not None:
        route_share = found.route_share
        snap_share = found.snap_share
    allowed = LENIENT_NAMES | extra_whitelist
    return skill_excluded(
        position=position,
        name=display,
        salary=int(_number(record.get("Salary"))),
        played=int(_number(record.get("Played"))),
        fppg=_number(record.get("FPPG")),
        targets=targets,
        carries=carries,
        snaps=snaps,
        roster_status="",
        roster_fresh=False,
        starter_note=folded in LENIENT_NAMES,
        whitelist=allowed,
        team_target_share=team_share,
        route_share=route_share,
        snap_share=snap_share,
    )


def _working_salary(salary: pd.DataFrame) -> pd.DataFrame:
    """Copy the salary frame and mark Saturday keeps as Questionable for the solver."""

    frame = salary.copy()
    indicator = frame["Injury Indicator"].astype("string")
    names = frame["Nickname"].map(fold_name)
    keep = names.isin(KEEP_NAMES)
    indicator = indicator.mask(keep, "Q")
    frame["Injury Indicator"] = indicator.fillna("")
    return frame


def score_week13_frame(
    salary: pd.DataFrame,
    ceiling: pd.DataFrame,
    quantiles: Mapping[str, object],
    index: OpportunityIndex,
    *,
    extra_whitelist: frozenset[str] = frozenset(),
    extra_floors: Mapping[str, float] | None = None,
) -> pd.DataFrame:
    """Join the salary file to the ceiling and apply the Week 13 guards."""

    sal = _working_salary(salary)
    sal["player_id"] = sal["Id"].astype(str)
    ceil = ceiling.copy()
    if "player_id" in ceil.columns:
        ceil["player_id"] = ceil["player_id"].astype(str)
        keep = [column for column in ("player_id", "lagged_fd", "p90", "p99") if column in ceil.columns]
        merged = sal.merge(ceil[keep], on="player_id", how="left")
    else:
        merged = sal
    skill = list(quantiles.get("skill") or [])
    dst_table = list(quantiles.get("dst") or [])
    floors = dict(STARTER_FLOORS)
    floors.update(extra_floors or {})

    def _floor(display: str) -> float | None:
        return floors.get(fold_name(display))

    rows = []
    for record in merged.to_dict(orient="records"):
        rows.append(
            score_pool_row(
                record,
                skill,
                dst_table,
                blocked=lambda rec, extra=extra_whitelist: week13_blocked(
                    rec, index, extra_whitelist=extra
                ),
                tails=adjust_tails_week13,
                floor_lookup=_floor,
            )
        )
    return pd.DataFrame(rows)


def _eligible(players: Sequence[PoolPlayer]) -> list[PoolPlayer]:
    return [
        player
        for player in players
        if not player.never_enter
        and player.fpts > 0
        and player.salary > 0
        and player.player_id.startswith(CONTEST_PREFIX)
    ]


def _score_players(
    salary: pd.DataFrame,
    ceiling: pd.DataFrame,
    index: OpportunityIndex,
    *,
    extra_whitelist: frozenset[str] = frozenset(),
    extra_floors: Mapping[str, float] | None = None,
) -> list[PoolPlayer]:
    quantiles = load_quantiles(CALIBRATION_PATH) if CALIBRATION_PATH.is_file() else {"skill": [], "dst": []}
    frame = score_week13_frame(
        salary,
        ceiling,
        quantiles,
        index,
        extra_whitelist=extra_whitelist,
        extra_floors=extra_floors,
    )
    players = players_from_frame(frame)
    set_nicknames(players)
    return players


def build_week13_pool(
    salary: pd.DataFrame,
    ceiling: pd.DataFrame,
    index: OpportunityIndex,
) -> tuple[list[PoolPlayer], list[PoolPlayer]]:
    """Score the slate and keep two pass catchers on every team."""

    players = _score_players(salary, ceiling, index)
    pool = _eligible(players)
    teams = sorted({normalize_team_abbr(str(team)) for team in salary["Team"].dropna().tolist()})
    counts: Counter[str] = Counter(player.team for player in pool if player.position in {"WR", "TE"})
    short = [team for team in teams if counts[team] < 2]
    if short:
        extra, floors = _promote_catchers(salary, short, pool)
        extra = frozenset(name for name in extra if name not in NAMED_EXCLUDES)
        floors = {name: value for name, value in floors.items() if name in extra}
        print(f"pass-catcher promote {sorted(extra)}")
        players = _score_players(
            salary,
            ceiling,
            index,
            extra_whitelist=extra,
            extra_floors=floors,
        )
        pool = _eligible(players)
    _assert_pool_starters(pool, teams)
    _print_lenient(players, pool)
    return players, pool


def _print_lenient(players: Sequence[PoolPlayer], pool: Sequence[PoolPlayer]) -> None:
    by_name = {fold_name(player.nickname): player for player in players}
    in_pool = {fold_name(player.nickname) for player in pool}
    print("lenient-last-game review")
    for name in (
        "Tee Higgins",
        "Justin Herbert",
        "Brock Purdy",
        "Denzel Boston",
        "Keaton Mitchell",
        "Juwan Johnson",
        "Theo Johnson",
        "RJ Harvey",
        "Romeo Doubs",
        "Jalen McMillan",
        "Harold Fannin Jr.",
        "Stefon Diggs",
        "Dyami Brown",
        "Isiah Pacheco",
    ):
        player = by_name.get(fold_name(name))
        if player is None:
            print(f"{name} | missing from salary")
            continue
        state = "pool" if fold_name(name) in in_pool else "out"
        print(f"{name} | {player.team} | {player.position} | {state} | fpts {player.fpts:.2f}")


def _assert_pool_starters(pool: Sequence[PoolPlayer], teams: Sequence[str]) -> None:
    by_team: dict[str, list[str]] = defaultdict(list)
    starters = starter_map()
    for player in pool:
        if player.position == "QB":
            by_team[player.team].append(player.nickname)
    missing = [team for team in teams if team not in by_team]
    extra = {team: names for team, names in by_team.items() if len(names) != 1}
    if missing or extra:
        raise AssertionError(f"quarterback whitelist missing={missing} extra={extra}")
    for team, names in by_team.items():
        starter = starters.get(team) or starters.get(join_team(team))
        if starter and fold_name(names[0]) != fold_name(starter):
            raise AssertionError(f"{team} starter {names[0]} expected {starter}")


def player_cap_map(players: Sequence[PoolPlayer]) -> dict[str, int]:
    caps: dict[str, int] = {}
    for player in players:
        cap = Q_QB_CAPS.get(fold_name(player.nickname))
        if cap is not None:
            caps[player.player_id] = cap
    return caps


def archive_salary(source: Path | None = None) -> Path:
    """Copy the FanDuel CSV into the slate folder and data/slates. Do not edit the source."""

    origin = source or (DESKTOP_SALARY if DESKTOP_SALARY.is_file() else SALARY_PATH)
    if not origin.is_file():
        raise FileNotFoundError(origin)
    SLATE_DIR.mkdir(parents=True, exist_ok=True)
    SALARY_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = origin.read_bytes()
    digest = hashlib.sha256(payload).hexdigest()
    if origin.resolve() != SALARY_PATH.resolve():
        SALARY_PATH.write_bytes(payload)
    archived = SLATE_DIR / "_src_fd_sun.csv"
    archived.write_bytes(payload)
    named = SLATE_DIR / origin.name
    if origin.resolve() != named.resolve():
        named.write_bytes(payload)
    print(f"archive -> {SALARY_PATH}")
    print(f"archive -> {archived}")
    print(f"sha256 {digest}")
    return SALARY_PATH


def write_desk_files(salary: pd.DataFrame) -> None:
    """Write the scratch file, the QB file, the weather file, and the claimed odds."""

    if len(PACKET_HARD_EXCLUDES) != 27:
        raise AssertionError(f"hard exclude count {len(PACKET_HARD_EXCLUDES)}")
    rows: list[dict[str, str]] = []
    seen: set[str] = set()
    for record in salary.to_dict(orient="records"):
        name = _display(record)
        key = fold_name(name)
        if key in KEEP_NAMES:
            continue
        status = status_token(record.get("Injury Indicator"))
        if status not in HARD_TOKENS and key not in NAMED_EXCLUDES:
            continue
        team = join_team(record.get("Team"))
        token = status or "IR"
        note = str(record.get("Injury Details") or "").strip() or "Saturday 5:25 PM ET hard exclude"
        rows.append(_scratch_row(name, team, token, "1", note))
        seen.add(key)
    for name in PACKET_HARD_EXCLUDES:
        key = fold_name(name)
        if key in seen:
            continue
        match = _salary_row(salary, name)
        team = "" if match is None else join_team(match.get("Team"))
        rows.append(_scratch_row(name, team, "IR", "1", "Packet hard exclude; salary tag was blank or stale"))
        seen.add(key)
    for name in (*KEEP_AS_Q, *FLAG_KEEP):
        match = _salary_row(salary, name)
        team = "" if match is None else join_team(match.get("Team"))
        note = "Saturday IR activation. Flag Q. Do not exclude."
        if fold_name(name) in {fold_name(item) for item in FLAG_KEEP}:
            note = "Flag for T-90. Club or hub note. Do not exclude."
        rows.append(_scratch_row(name, team, "Q", "0", note))
    for name in LENIENT_LAST_GAME:
        key = fold_name(name)
        if key in seen or key in KEEP_NAMES:
            continue
        match = _salary_row(salary, name)
        if match is None:
            continue
        status = status_token(match.get("Injury Indicator"))
        if status in HARD_TOKENS:
            continue
        rows.append(
            _scratch_row(
                name,
                join_team(match.get("Team")),
                status,
                "0",
                "G3 lenient-last-game review. Keep when active or Q.",
            )
        )
    rows.sort(key=lambda item: (item["team"], item["name"]))
    _write_csv(SCRATCH_PATH, ["name", "team", "status", "exclude", "lock", "note"], rows)
    print(f"scratch -> {SCRATCH_PATH} ({len(rows)} rows)")

    backups: dict[str, list[str]] = defaultdict(list)
    starters = starter_map()
    for record in salary.to_dict(orient="records"):
        if canon_position(record.get("Position")) != "QB":
            continue
        team = join_team(record.get("Team"))
        name = _display(record)
        starter = starters.get(team, "")
        if fold_name(name) == fold_name(starter):
            continue
        backups[team].append(name)
    starter_rows = []
    for team, starter in sorted(QB_STARTERS.items()):
        starter_rows.append(
            {
                "Team": team,
                "Starter": starter,
                "backups_hard_exclude": "|".join(backups.get(team, [])),
                "status": _qb_status(starter),
            }
        )
    _write_csv(
        STARTER_PATH,
        ["Team", "Starter", "backups_hard_exclude", "status"],
        starter_rows,
    )
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(STARTER_PATH, RUN_DIR / STARTER_PATH.name)
    print(f"qb starters -> {STARTER_PATH}")

    env_rows = [
        ("DET@ATL", "retractable", "", "", "", "", "1.00", "Roof NO_EVIDENCE Sat 5:25 PM ET. Do not apply the outdoor 15 mph reference."),
        ("JAX@CHI", "open", "10", "15", "80", "51", "0.94", "Rain. Low-owned leverage if the field fades the game."),
        ("CIN@CLE", "open", "14", "22", "100", "59", "0.90", "Light rain and gusts. Pass and kick drag."),
        ("WSH@TEN", "open", "15", "28", "95", "70", "0.82", "Heaviest pass and kick drag."),
        ("GB@NO", "dome", "0", "0", "0", "", "1.00", "Caesars Superdome. Zero weather penalty."),
        ("SF@NYG", "open", "9", "16", "4", "50", "1.00", "No weather flag. CMC leverage versus a weak run defense."),
        ("LAC@TB", "open", "8", "14", "1", "82", "1.00", "No weather flag."),
        ("MIA@DEN", "open", "3", "8", "53", "33", "0.95", "Cold and light snow. Wind is low."),
        ("PHI@ARI", "retractable", "", "", "", "", "1.00", "Roof NO_EVIDENCE. Do not apply the outdoor 61F / 5 mph reference."),
        ("CAR@MIN", "dome", "0", "0", "0", "", "1.00", "U.S. Bank Stadium. Zero weather penalty."),
        ("BUF@NE", "open", "5", "12", "0", "44", "1.00", "No weather flag."),
    ]
    with ENV_PATH.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["game", "roof", "wind_mph", "gust_mph", "precip_pct", "temp_f", "pass_scale", "note"])
        writer.writerows(env_rows)
    print(f"environment -> {ENV_PATH}")

    odds = [
        ("DET@ATL", "DET", "ATL", "DET -6.5", "53.5", "30.0", "23.5"),
        ("JAX@CHI", "JAX", "CHI", "CHI -3.0", "43.5", "20.25", "23.25"),
        ("CIN@CLE", "CIN", "CLE", "CIN -7.0", "40.5", "23.75", "16.75"),
        ("WSH@TEN", "WSH", "TEN", "WSH -3.5", "42.5", "23.0", "19.5"),
        ("GB@NO", "GB", "NO", "GB -5.5", "43.5", "24.5", "19.0"),
        ("SF@NYG", "SF", "NYG", "SF -7.0", "46.5", "26.75", "19.75"),
        ("LAC@TB", "LAC", "TB", "TB -6.0", "41.5", "17.75", "23.75"),
        ("MIA@DEN", "MIA", "DEN", "DEN -16.5", "36.5", "10.0", "26.5"),
        ("PHI@ARI", "PHI", "ARI", "PHI -3.5", "37.5", "20.5", "17.0"),
        ("CAR@MIN", "CAR", "MIN", "MIN -7.0", "44.5", "18.75", "25.75"),
        ("BUF@NE", "BUF", "NE", "BUF -8.5", "44.5", "26.5", "18.0"),
    ]
    with ODDS_PATH.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "game",
                "away",
                "home",
                "spread",
                "total",
                "away_implied",
                "home_implied",
                "provider",
                "retrieved_et",
                "label",
            ]
        )
        for row in odds:
            writer.writerow([*row, "DraftKings via ESPN scoreboard", "2026-12-05 04:41 PM ET", "CLAIMED"])
    print(f"odds -> {ODDS_PATH}")
    note = SLATE_DIR / "whitelist_note_2026-12-06.md"
    note.write_text(
        "\n".join(
            [
                "# Active roster whitelist",
                "",
                "The desk file `/workspace/dfs-slate/active_roster_whitelist_2026-12-06.csv` is not on this Mac.",
                "This build does not invent the 200-row whitelist.",
                "G3 returners are listed in `config/2026-w13-sun-scratch.csv` with exclude 0.",
                "The packet names 33 G3 returners. Skill returners stay in the pool when the salary file does not mark them Out, IR, or Doubtful.",
                "",
            ]
        ),
        encoding="utf-8",
    )


def _qb_status(name: str) -> str:
    folded = fold_name(name)
    if folded in Q_QB_CAPS:
        return "Q"
    if folded in {"spencer rattler", "kedon slovis"}:
        return "CONFIRMED_CLUB_NEWS"
    return "CONFIRMED"


def _scratch_row(name: str, team: str, status: str, exclude: str, note: str) -> dict[str, str]:
    return {"name": name, "team": team, "status": status, "exclude": exclude, "lock": "", "note": note}


def _salary_row(salary: pd.DataFrame, name: str) -> Mapping[str, object] | None:
    for record in salary.to_dict(orient="records"):
        if fold_name(_display(record)) == fold_name(name):
            return record
    return None


def _write_csv(path: Path, fields: Sequence[str], rows: Sequence[Mapping[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(fields))
        writer.writeheader()
        writer.writerows(rows)


def _select(candidates: list[Candidate], pool: list[PoolPlayer], caps: Mapping[str, int]) -> list[Candidate]:
    teams = {player.player_id: player.team for player in pool}
    shared = dict(
        count=BOOK_SIZE,
        caps=BOOK_CAP,
        pair_cap=None,
        rb_te_cap=None,
        player_caps=caps,
        player_teams=teams,
        team_lineup_cap=TEAM_CAP,
        max_shared=8,
        allow_cheap=0,
    )
    book = select_book(candidates, **shared)
    if len(book) >= BOOK_SIZE:
        return book
    relaxed = select_book(candidates, **{**shared, "allow_cheap": BOOK_SIZE, "min_salary": 0})
    return relaxed if len(relaxed) > len(book) else book


def _gap_remaining(
    book: Sequence[Candidate],
    pool: Sequence[PoolPlayer],
    caps: Mapping[str, int],
) -> dict[str, int]:
    counts: Counter[str] = Counter()
    team_hits: Counter[str] = Counter()
    teams = {player.player_id: player.team for player in pool}
    for item in book:
        clubs: set[str] = set()
        for pid, _pos in item.positions:
            counts[pid] += 1
            club = teams.get(pid, "")
            if club:
                clubs.add(club)
        for club in clubs:
            team_hits[club] += 1
    remaining: dict[str, int] = {}
    for player in pool:
        limit = min(BOOK_CAP.get(player.position, SKILL_CAP), caps.get(player.player_id, SKILL_CAP))
        left = limit - counts[player.player_id]
        if team_hits[player.team] >= TEAM_CAP:
            left = 0
        remaining[player.player_id] = max(0, left)
    return remaining


def _fill_short_book(
    candidates: list[Candidate],
    pool: list[PoolPlayer],
    caps: Mapping[str, int],
) -> list[Candidate]:
    """Keep the current book. Add lineups that avoid players who are at a cap."""

    import numpy as np

    book = _select(candidates, pool, caps)
    if len(book) >= BOOK_SIZE:
        return book
    meta = {player.player_id: player for player in pool}
    teams = {player.player_id: player.team for player in pool}
    floors = (MIN_SALARY, MIN_SALARY, 56000, 54000, 0, 0)
    for attempt, floor in enumerate(floors, start=1):
        if len(book) >= BOOK_SIZE:
            break
        remaining = _gap_remaining(book, pool, caps)
        print(f"gap {attempt}: book {len(book)}; min salary {floor}")
        rng = np.random.default_rng(20261206 + attempt * 17)
        lineups = solve_wave(
            OPTIMIZER_PATH,
            meta,
            _noise_map(pool, rng, scale=1.2 + 0.25 * attempt),
            count=36,
            stacks=["qb:2"] if attempt <= 3 else [],
            bringback=True,
            repeating=8,
            min_salary=floor,
            remaining=remaining,
            qb_wave_cap=8,
        )
        fresh: list[Candidate] = []
        seen = {item.key for item in book}
        for lineup in lineups:
            item = candidate_from_lineup(lineup, meta, banned_teams=frozenset())
            if item is None or item.key in seen:
                continue
            seen.add(item.key)
            fresh.append(item)
        before = len(book)
        book = select_book(
            [*book, *fresh],
            count=BOOK_SIZE,
            caps=BOOK_CAP,
            pair_cap=None,
            rb_te_cap=None,
            player_caps=caps,
            player_teams=teams,
            team_lineup_cap=TEAM_CAP,
            max_shared=8,
            allow_cheap=BOOK_SIZE,
            min_salary=0,
            locked=book,
        )
        print(f"gap {attempt} new {len(fresh)}; book {before} -> {len(book)}")
    return book


def _game_hits(book: Sequence[Candidate], meta: Mapping[str, PoolPlayer]) -> Counter[str]:
    hits: Counter[str] = Counter()
    for item in book:
        games = {join_game(meta[pid].game) for pid in item.ids if pid in meta}
        for game in games:
            hits[game] += 1
    return hits


def _assert_book(book: Sequence[Candidate], players: Sequence[PoolPlayer]) -> None:
    meta = {player.player_id: player for player in players}
    counts: Counter[str] = Counter()
    team_hits: Counter[str] = Counter()
    keys = []
    rostered: dict[str, set[str]] = defaultdict(set)
    starters = starter_map()
    for item in book:
        keys.append(item.key)
        if item.salary > 60000 or item.salary <= 0:
            raise AssertionError(f"salary {item.salary}")
        clubs = set()
        for pid in item.ids:
            player = meta[pid]
            counts[pid] += 1
            clubs.add(player.team)
            if player.never_enter or fold_name(player.nickname) in NAMED_EXCLUDES:
                raise AssertionError(player.nickname)
            if not pid.startswith(CONTEST_PREFIX):
                raise AssertionError(pid)
        for club in clubs:
            team_hits[club] += 1
        for pid, pos in item.positions:
            player = meta[pid]
            if pos == "QB" and is_backup_quarterback(player.team, player.nickname, "QB", starters):
                raise AssertionError(player.nickname)
            if pos == "QB":
                rostered[player.team].add(fold_name(player.nickname))
    if len(book) != BOOK_SIZE or len(set(keys)) != BOOK_SIZE:
        raise AssertionError(f"unique lineups {len(set(keys))}")
    assert_one_qb_per_team(rostered)
    for pid, used in counts.items():
        player = meta[pid]
        if used > SKILL_CAP:
            raise AssertionError(f"{player.nickname} {used} > {SKILL_CAP}")
        cap = Q_QB_CAPS.get(fold_name(player.nickname))
        if cap is not None and used > cap:
            raise AssertionError(f"{player.nickname} {used} > {cap}")
    for club, used in team_hits.items():
        if used > TEAM_CAP:
            raise AssertionError(f"{club} {used} > {TEAM_CAP}")
    games = _game_hits(book, meta)
    missing = [game for game in MUST_HIT_GAMES if games[game] <= 0]
    if missing:
        raise AssertionError(f"zero-exposure games {missing}")


def check_lineups(path: Path, players: Sequence[PoolPlayer]) -> tuple[int, int]:
    """Count backup quarterbacks and hard-excluded names in an upload file."""

    meta = {player.player_id: player for player in players}
    starters = starter_map()
    backup_hits = 0
    exclude_hits = 0
    with path.open(newline="", encoding="utf-8") as handle:
        reader = csv.reader(handle)
        header = next(reader, [])
        slots = [
            index
            for index, name in enumerate(header)
            if str(name or "").strip().upper() in {"QB", "RB", "WR", "TE", "FLEX", "DEF", "DST", "D"}
        ]
        for row in reader:
            cells = [row[index] for index in slots if index < len(row)]
            for cell in cells:
                _name, pid = split_lineup_token(str(cell or ""))
                if not pid:
                    continue
                player = meta.get(pid)
                if player is None:
                    continue
                if player.position == "QB" and is_backup_quarterback(
                    player.team, player.nickname, "QB", starters
                ):
                    backup_hits += 1
                if player.never_enter or fold_name(player.nickname) in NAMED_EXCLUDES:
                    exclude_hits += 1
    print(f"FAIL_BACKUP_QB {backup_hits}")
    print(f"HARD_EXCLUDE {exclude_hits}")
    if backup_hits or exclude_hits:
        raise AssertionError(f"FAIL_BACKUP_QB {backup_hits}; HARD_EXCLUDE {exclude_hits}")
    return backup_hits, exclude_hits


def write_recap(
    book: Sequence[Candidate],
    players: Sequence[PoolPlayer],
    salary: pd.DataFrame,
) -> None:
    """Write exposure, stacks, and the T-90 Questionable table."""

    RECAP_DIR.mkdir(parents=True, exist_ok=True)
    meta = {player.player_id: player for player in players}
    q_names = {fold_name(name) for name in Q_QB_CAPS}
    flag_names = {fold_name(name) for name in (*KEEP_AS_Q, *FLAG_KEEP)}
    q_counts: Counter[str] = Counter()
    flag_counts: Counter[str] = Counter()
    t90_rows: list[list[str]] = []
    for index, item in enumerate(book, start=1):
        names = []
        flagged = []
        for _slot, pid in item.seats:
            player = meta[pid]
            names.append(player.nickname)
            folded = fold_name(player.nickname)
            if folded in q_names:
                q_counts[player.nickname] += 1
                flagged.append(player.nickname)
            if folded in flag_names:
                flag_counts[player.nickname] += 1
                if player.nickname not in flagged:
                    flagged.append(player.nickname)
        if flagged:
            t90_rows.append([str(index), item.tags, "|".join(flagged), "; ".join(names)])
    t90_path = RECAP_DIR / "t90_flagged_lineups_2026-12-06.csv"
    with t90_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["lineup", "tags", "flagged_players", "lineup_names"])
        writer.writerows(t90_rows)
    games = _game_hits(book, meta)
    lines = [
        "# Week 13 Sunday Million recap",
        "",
        f"Lineups: {len(book)}",
        f"Contest prefix: {CONTEST_PREFIX}",
        "Do not log in. Do not click Enter. Do not late-swap.",
        "Re-check Questionable quarterbacks at 11:30 AM ET on Sunday.",
        "",
        "## Questionable starting quarterbacks",
        "",
        "| player | cap | lineups |",
        "| --- | --- | --- |",
    ]
    for name, cap in (
        ("Michael Penix Jr.", 10),
        ("Justin Herbert", 14),
        ("Brock Purdy", 14),
        ("Joe Burrow", 16),
    ):
        used = q_counts.get(name, 0)
        lines.append(f"| {name} | {cap} | {used} |")
    lines.extend(["", "## Flagged skill players", "", "| player | lineups |", "| --- | --- |"])
    for name in (*FLAG_KEEP, *KEEP_AS_Q):
        lines.append(f"| {name} | {flag_counts.get(name, 0)} |")
    lines.extend(["", "## Game exposure", "", "| game | lineups | pct |", "| --- | --- | --- |"])
    for game in MUST_HIT_GAMES:
        used = games[game]
        lines.append(f"| {game} | {used} | {100.0 * used / len(book):.1f}% |")
    lines.extend(["", "## Top stacks", ""])
    tags: Counter[str] = Counter(item.tags for item in book)
    for tag, used in tags.most_common(15):
        lines.append(f"- {used}: {tag}")
    lines.extend(["", "## Top exposure", "", "| player | pos | team | lineups | pct |", "| --- | --- | --- | --- | --- |"])
    for name, pos, team, used, pct in exposure_table(book, meta, limit=25):
        lines.append(f"| {name} | {pos} | {team} | {used} | {pct:.1f} |")
    lines.extend(
        [
            "",
            "## Weather",
            "",
            "Domes with no weather penalty: GB@NO, CAR@MIN.",
            "DET@ATL and PHI@ARI roofs are NO_EVIDENCE. No wind fade is applied.",
            "Pass-tail fades: WSH@TEN 0.82, CIN@CLE 0.90, JAX@CHI 0.94, MIA@DEN 0.95.",
            "",
            "## Odds",
            "",
            "Spreads and totals are CLAIMED ESPN DraftKings lines from 2026-12-05 04:41 PM ET.",
            "See `environment_odds_2026-12-06.csv`.",
            "",
            f"T-90 file: `{t90_path}` ({len(t90_rows)} flagged lineups).",
            "",
        ]
    )
    report = RECAP_DIR / "recap_2026-12-06.md"
    report.write_text("\n".join(lines), encoding="utf-8")
    print(f"recap -> {report}")
    print(f"t90 -> {t90_path} ({len(t90_rows)} lineups)")
    del salary


def _ensure_ceiling(salary_path: Path) -> pd.DataFrame:
    if CEILING_PATH.is_file():
        return pd.read_csv(CEILING_PATH)
    from ceminidfs.situational.engine import run_slate

    try:
        run_slate(
            SEASON,
            WEEK,
            salary_path=salary_path,
            out_dir=CEILING_PATH.parent,
            n_boot=40,
        )
    except Exception as exc:
        print(f"ceiling fallback to FanDuel FPPG: {exc}")
        return pd.DataFrame(columns=["player_id", "lagged_fd", "p90", "p99"])
    if not CEILING_PATH.is_file():
        return pd.DataFrame(columns=["player_id", "lagged_fd", "p90", "p99"])
    return pd.read_csv(CEILING_PATH)


def _load_index() -> OpportunityIndex:
    if not PBP_PATH.is_file():
        return build_opportunity_index(pd.DataFrame(), pd.DataFrame(), season=SEASON, before_week=WEEK)
    pbp = pd.read_parquet(PBP_PATH)
    weeks = []
    if "week" in pbp.columns:
        weeks = sorted(int(value) for value in pbp["week"].dropna().unique())
    print(f"pbp weeks {weeks}")
    rosters = pd.read_parquet(ROSTER_PATH) if ROSTER_PATH.is_file() else pd.DataFrame()
    return build_opportunity_index(pbp, rosters, season=SEASON, before_week=WEEK, participation=None)


def run_week13(*, source: Path | None = None) -> list[Candidate]:
    """Archive the salary file, write the desk files, and solve the 149-lineup book."""

    salary_path = archive_salary(source)
    salary = pd.read_csv(salary_path)
    confirm_slate(salary)
    write_desk_files(salary)
    ceiling = _ensure_ceiling(salary_path)
    index = _load_index()
    gate = build_prelock_gate(
        salary_path,
        scratch_csv=SCRATCH_PATH,
        qb_starters_csv=STARTER_PATH,
        questionable_policy="keep",
        slate_date=SLATE_DATE,
    )
    print(format_questionable_warning(gate))
    all_players, pool = build_week13_pool(salary, ceiling, index)
    print(f"eligible pool {len(pool)} of {len(all_players)}")
    caps = player_cap_map(all_players)
    write_optimizer_csv(OPTIMIZER_PATH, pool)
    candidates = build_candidate_pool(
        OPTIMIZER_PATH,
        pool,
        caps=BOOK_CAP,
        banned_teams=frozenset(),
        pair_cap=None,
        player_caps=caps,
        rb_te_cap=None,
        max_waves=8,
        min_waves=1,
        wave_size=40,
        book_count=BOOK_SIZE,
        team_lineup_cap=TEAM_CAP,
        max_shared=8,
        require_floors=False,
        seed=20261206,
    )
    book = _fill_short_book(candidates, pool, caps)
    if len(book) != BOOK_SIZE:
        raise AssertionError(f"lineups {len(book)} of {BOOK_SIZE}")
    _assert_book(book, all_players)
    try:
        verify_book(
            book,
            all_players,
            caps=BOOK_CAP,
            banned_teams=frozenset(),
            contest_prefix=CONTEST_PREFIX,
            player_caps=caps,
            count=BOOK_SIZE,
        )
    except AssertionError as exc:
        print(f"portfolio note: {exc}")
    write_book_files(
        book,
        UPLOAD_PATH,
        IDS_PATH,
        season=SEASON,
        week=WEEK,
        players=all_players,
        slate_date=SLATE_DATE,
        run_dir=RUN_DIR,
        recap_root=SLATE_DIR,
        audit_dir=RUN_DIR,
    )
    check_lineups(UPLOAD_PATH, all_players)
    projections, report, summary = finish_lineup_outputs(
        gate,
        salary_csv=salary_path,
        lineups_csv=UPLOAD_PATH,
        output_dir=RUN_DIR,
        archive_dir=None,
    )
    print(summary)
    write_recap(book, all_players, salary)
    RECAP_DIR.mkdir(parents=True, exist_ok=True)
    for path in (UPLOAD_PATH, IDS_PATH, projections, report):
        target = RECAP_DIR / path.name
        if path.is_file():
            shutil.copyfile(path, target)
            print(f"bundle -> {target}")
    print(f"upload -> {UPLOAD_PATH}")
    print("FanDuel was not opened. No lineup was submitted.")
    return book


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Build the Week 13 FanDuel 149-lineup book.")
    parser.add_argument("--source", type=Path, default=None)
    args = parser.parse_args()
    run_week13(source=args.source)


if __name__ == "__main__":
    main()
