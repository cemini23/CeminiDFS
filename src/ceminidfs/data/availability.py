"""Player availability from salary exports and cached nflverse injury reports."""

from __future__ import annotations

import csv
import itertools
import math
import re
import shutil
import sys
import tempfile
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Sequence

import pandas as pd

from ceminidfs.data.fetch import week_cache_dir

UNAVAILABLE_STATUSES = frozenset(
    {
        "O",
        "OUT",
        "IR",
        "PUP",
        "NFI",
        "NA",
        "EXEMPT",
        "COMMISSIONER EXEMPT",
        "SUSPENDED",
        "DOUBTFUL",
        "D",
        "DOUBTFUL TO PLAY",
        "INACTIVE",
    }
)

PLAYER_ID_COLUMNS = ("gsis_id", "player_id", "gsis_it_id")
STATUS_COLUMNS = (
    "report_status",
    "game_status",
    "injury_status",
    "status",
    "practice_status",
)
WEEK_COLUMNS = ("week", "week_num")


def normalize_injury_status(value: Any) -> str:
    """Return uppercase injury token from FanDuel or nflverse labels."""

    token = str(value or "").strip().upper()
    if not token:
        return ""
    if token in UNAVAILABLE_STATUSES:
        return token
    if token.startswith("PRACTICE"):
        return "PS"
    for prefix in ("OUT", "DOUBTFUL", "IR", "PUP", "EXEMPT", "SUSPENDED"):
        if token.startswith(prefix):
            return prefix
    if "EXEMPT" in token:
        return "EXEMPT"
    if "SUSPENDED" in token:
        return "SUSPENDED"
    return token


def is_unavailable_status(status: Any) -> bool:
    """True when a player should be excluded from the usage projection pool."""

    token = normalize_injury_status(status)
    if not token:
        return False
    if token in {"O", "OUT", "IR", "PUP", "NFI", "NA", "D", "EXEMPT", "SUSPENDED"}:
        return True
    if token in UNAVAILABLE_STATUSES:
        return True
    return (
        token.startswith("DOUBTFUL")
        or token.startswith("EXEMPT")
        or token.startswith("SUSPENDED")
        or "EXEMPT" in token
    )


def unavailable_player_ids_from_salary_rows(rows: list[Mapping[str, Any]]) -> set[str]:
    """Collect player ids flagged Out/Doubtful on a salary export."""

    excluded: set[str] = set()
    for row in rows:
        status = row.get("injury_status") or row.get("Injury Indicator") or row.get("injury")
        if not is_unavailable_status(status):
            continue
        player_id = str(
            row.get("fd_id")
            or row.get("dk_id")
            or row.get("player_key")
            or row.get("player_id")
            or row.get("Id")
            or ""
        ).strip()
        if player_id:
            excluded.add(player_id)
    return excluded


def unavailable_player_ids_from_week_cache(season: int, week: int) -> set[str]:
    """Collect unavailable player ids from cached injuries.parquet when present."""

    path = week_cache_dir(season, week) / "injuries.parquet"
    if not path.is_file():
        return set()

    try:
        frame = pd.read_parquet(path)
    except (OSError, ValueError):
        return set()

    if frame.empty:
        return set()

    week_col = _first_col(frame, WEEK_COLUMNS)
    if week_col:
        frame = frame.loc[pd.to_numeric(frame[week_col], errors="coerce") == week]

    id_col = _first_col(frame, PLAYER_ID_COLUMNS)
    status_col = _first_col(frame, STATUS_COLUMNS)
    if id_col is None or status_col is None:
        return set()

    excluded: set[str] = set()
    for _, row in frame.iterrows():
        if not is_unavailable_status(row.get(status_col)):
            continue
        player_id = str(row.get(id_col, "") or "").strip()
        if player_id:
            excluded.add(player_id)
    return excluded


def resolve_unavailable_player_ids(
    season: int,
    week: int,
    *,
    roster: pd.DataFrame | None = None,
    salary_rows: list[Mapping[str, Any]] | None = None,
    config: Mapping[str, Any] | None = None,
) -> set[str]:
    """Merge salary and cached injury exclusions for one week."""

    cfg = dict(config or {})
    if cfg.get("ignore_injuries"):
        return set()

    excluded = unavailable_player_ids_from_week_cache(season, week)
    if salary_rows:
        excluded.update(unavailable_player_ids_from_salary_rows(salary_rows))

    if roster is not None and not roster.empty and "injury_status" in roster.columns:
        for _, row in roster.iterrows():
            if is_unavailable_status(row.get("injury_status")):
                player_id = str(row.get("player_id", "") or "").strip()
                if player_id:
                    excluded.add(player_id)
    return excluded


def filter_available_roster(roster: pd.DataFrame, excluded_ids: set[str]) -> pd.DataFrame:
    """Drop unavailable players from a roster frame."""

    if roster.empty or not excluded_ids or "player_id" not in roster.columns:
        return roster
    return roster.loc[~roster["player_id"].astype(str).isin(excluded_ids)].copy()


def _first_col(df: pd.DataFrame, names: tuple[str, ...]) -> str | None:
    for name in names:
        if name in df.columns:
            return name
    return None


# Desk hard-exclude tokens. Q / QUESTIONABLE is not in this set.
PRELOCK_HARD_STATUSES = frozenset(
    {
        "OUT",
        "O",
        "IR",
        "INACTIVE",
        "DOUBTFUL",
        "D",
        "NFI",
        "PUP",
        "SUSPENDED",
        "PS",
        "PRACTICE SQUAD",
    }
)

# Internal join keys. FanDuel export Id and Name stay unchanged.
# JAC and JAX join. WSH and WAS join. LAR and LA join as LA.
JOIN_TEAM_ALIASES = {
    "JAC": "JAX",
    "WSH": "WAS",
    "LAR": "LA",
}

# FanDuel ships JAC and WAS. ESPN ships JAX and WSH. These aliases fold a
# FanDuel team token into the ESPN form so every ESPN/NFL join matches.
# The FanDuel export Id and Name stay exact; only the join key changes.
FANDUEL_TEAM_ALIASES = {
    "JAC": "JAX",
    "WAS": "WSH",
    "ARZ": "ARI",
    "LA": "LAR",
}

QUESTIONABLE_POLICIES = frozenset({"keep", "exclude"})
TEAM_EXPOSURE_CAP = 0.45
PROJECTION_COLUMNS = (
    "player_id",
    "name",
    "team",
    "pos",
    "salary",
    "proj_fd_pts",
    "ownership_proj",
    "injury_status",
    "exposure_cap_applied",
    "role_flags",
    "projection_source",
)
_LINEUP_POSITIONS = frozenset(
    {
        "QB",
        "RB",
        "WR",
        "TE",
        "FLEX",
        "DEF",
        "DST",
        "D",
        "MVP",
        "CPT",
        "UTIL",
        "SUPERFLEX",
    }
)
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_TRUTHY = frozenset({"1", "true", "yes", "y", "t", "x", "exclude"})
_ID_KEYS = ("id", "player_id", "fd_id", "playerid")
_NAME_KEYS = ("name", "player", "player_name", "full name")
_TEAM_KEYS = ("team", "team abbrev", "teamabbrev", "club", "tm")
_OPPONENT_KEYS = ("opponent", "opp", "opponent team")
_GAME_KEYS = ("game", "game info")
_POS_KEYS = ("position", "pos", "fd_position", "roster position")
_SALARY_KEYS = ("salary", "fd_salary", "salaryflex")
# DIY optimizer points win over FanDuel season FPPG. Check b rejects a file
# whose only points are the FanDuel FPPG column.
_DIY_PROJ_KEYS = (
    "proj_fd_pts",
    "fd_projection",
    "projection",
    "proj",
    "points",
)
_FPPG_KEYS = (
    "fppg",
    "avgpointspergame",
)
_PROJ_KEYS = _DIY_PROJ_KEYS + _FPPG_KEYS
_ROSTER_STATUS_KEYS = (
    "roster_status",
    "roster status",
    "roster designation",
)
_CONFIRMED_KEYS = (
    "confirmed_active",
    "confirmed active",
)
_OWN_KEYS = (
    "ownership_proj",
    "ownership",
    "projected ownership",
    "own%",
    "own %",
    "proj_own",
)
_INJURY_KEYS = (
    "injury indicator",
    "injury_status",
    "injury",
    "inj",
    "report_status",
    "status",
)


class PrelockExcludeError(RuntimeError):
    """A generated lineup contains a hard-excluded player."""


@dataclass
class SlatePlayer:
    """One salary-file player. ``player_id`` and ``name`` stay exact."""

    player_id: str
    name: str
    team_raw: str
    team: str
    pos: str
    salary: str
    proj_fd_pts: str
    ownership_proj: str
    fd_status: str
    opponent: str = ""
    scratch_status: str = ""
    effective_status: str = ""
    hard_excluded: bool = False
    exclude_reason: str = ""
    practice_status: str = ""
    opp_implied_total: str = ""
    ceiling: str = ""
    role_flags: str = ""
    roster_status: str = ""
    projection_source: str = ""
    confirmed_active: bool = False


@dataclass
class PrelockGate:
    """Hard-exclude set for one slate, plus the players used to build it."""

    players: list[SlatePlayer]
    banned_ids: frozenset[str]
    banned_names: frozenset[str]
    slate_date: str
    questionable_policy: str
    reserve_conflicts: tuple[Mapping[str, str], ...] = ()
    t90_alerts: tuple[Mapping[str, str], ...] = ()
    unproven_qb_teams: frozenset[str] = frozenset()
    severe_weather_teams: frozenset[str] = frozenset()
    thin_team_share: float = 0.10
    questionable_dnp_cap: float = 0.08

    @property
    def hard_excluded(self) -> list[SlatePlayer]:
        return [player for player in self.players if player.hard_excluded]

    @property
    def questionable_remaining(self) -> list[SlatePlayer]:
        """Q players who stay in the pool."""

        rows = [
            player
            for player in self.players
            if not player.hard_excluded and is_questionable_status(player.effective_status)
        ]
        return sorted(
            rows,
            key=lambda player: (player.team, player.name.casefold(), player.player_id),
        )


@dataclass(frozen=True)
class _ScratchRow:
    player_id: str
    name: str
    team: str
    status: str
    explicit: bool


@dataclass(frozen=True)
class _BackupQb:
    team: str
    name: str


def is_prelock_hard_status(status: Any) -> bool:
    """True when the desk gate must remove this status."""

    token = normalize_injury_status(status)
    return bool(token) and token in PRELOCK_HARD_STATUSES


def is_questionable_status(status: Any) -> bool:
    """True for a Q tag. Q stays in the pool unless a later rule removes it."""

    token = normalize_injury_status(status)
    return token in {"Q", "QUESTIONABLE"} or token.startswith("QUESTIONABLE")


def normalize_join_team(team: Any) -> str:
    """Return the join key for a FanDuel, ESPN, or NFL team abbreviation.

    ``JAC`` becomes ``JAX``. ``WSH`` becomes ``WAS``. ``LAR`` becomes ``LA``.
    The FanDuel ``Id`` and ``Name`` are not part of this map.
    """

    token = str(team or "").strip().upper()
    return JOIN_TEAM_ALIASES.get(token, token)


def normalize_fanduel_team(team: Any) -> str:
    """Return the ESPN join key for a FanDuel team abbreviation.

    FanDuel ``JAC`` becomes ``JAX`` and FanDuel ``WAS`` becomes ``WSH``. The
    FanDuel ``Id`` and ``Name`` are not part of this map.
    """

    token = str(team or "").strip().upper()
    return FANDUEL_TEAM_ALIASES.get(token, token)


# A trailing generation marker is not part of the join. V is omitted on purpose.
_GENERATION_SUFFIXES = frozenset({"jr", "sr", "ii", "iii", "iv"})
# FanDuel prints Drew Ogletree. Injury desks print Andrew Ogletree.
_FIRST_NAME_ALIASES = {
    ("andrew", "ogletree"): "drew",
}


def fold_person(value: Any) -> str:
    """Return the join key for a FanDuel, whitelist, or injury name.

    The key drops Jr, Sr, II, III, and IV. It drops apostrophes and periods.
    Andrew Ogletree and Drew Ogletree share one key. The stored display name
    stays exact.
    """

    text = str(value or "")
    for src in ("\u2019", "\u2018", "`"):
        text = text.replace(src, "'")
    text = text.replace("'", "").replace(".", "")
    parts = [part for part in text.casefold().split() if part]
    while parts and parts[-1] in _GENERATION_SUFFIXES:
        parts.pop()
    if len(parts) >= 2:
        alias = _FIRST_NAME_ALIASES.get((parts[0], parts[-1]))
        if alias:
            parts[0] = alias
    return " ".join(parts)


def fanduel_export_token(player: SlatePlayer) -> str:
    """Return the FanDuel upload cell. Id and Name stay exact."""

    if player.player_id and player.name:
        return f"{player.player_id}:{player.name}"
    return player.player_id or player.name


def build_prelock_gate(
    salary_csv: str | Path,
    *,
    scratch_csv: str | Path | None = None,
    qb_starters_csv: str | Path | None = None,
    exclude_players: Sequence[str] | None = None,
    questionable_policy: str = "keep",
    slate_date: str | None = None,
    lineup_path: str | Path | None = None,
    roster_whitelist_csv: str | Path | None = None,
    roster_status_csv: str | Path | None = None,
    unproven_qb_teams: Iterable[str] | None = None,
    severe_weather_teams: Iterable[str] | None = None,
    thin_team_share: float = 0.10,
    questionable_dnp_cap: float = 0.08,
) -> PrelockGate:
    """Build the hard-exclude set from the salary file and the desk files."""

    policy = str(questionable_policy or "keep").strip().lower()
    if policy not in QUESTIONABLE_POLICIES:
        raise ValueError("include-questionable-policy must be keep or exclude")

    salary_path = Path(salary_csv)
    if not salary_path.is_file():
        raise FileNotFoundError(f"Salary CSV not found: {salary_path}")

    players = _load_salary_players(salary_path)
    scratch_rows = _load_scratch_rows(scratch_csv) if scratch_csv else []
    starters, backups, file_unproven = (
        _read_qb_starters(qb_starters_csv) if qb_starters_csv else ({}, [], set())
    )
    extra_names = [str(name).strip() for name in (exclude_players or []) if str(name).strip()]

    _apply_scratch_rows(players, scratch_rows)
    _apply_backup_qbs(players, starters, backups)
    _apply_named_excludes(players, extra_names)
    if policy == "exclude":
        _apply_questionable_policy(players)
    if roster_status_csv:
        _apply_roster_status_file(players, roster_status_csv)
    conflicts = _apply_reserve_list(players)
    if roster_whitelist_csv:
        allowed = load_roster_whitelist_keys(roster_whitelist_csv)
        notes = _apply_roster_whitelist(players, allowed)
        _log_roster_whitelist(notes)
    alerts = _collect_t90_alerts(players, cap=questionable_dnp_cap)
    unproven = set(file_unproven)
    unproven.update(_team_tokens(unproven_qb_teams))
    weather = _team_tokens(severe_weather_teams)

    banned_ids, banned_names = _ban_sets(players, scratch_rows, backups, starters, extra_names)
    date = infer_slate_date(
        slate_date,
        salary_path,
        scratch_csv,
        qb_starters_csv,
        lineup_path,
    )
    return PrelockGate(
        players=players,
        banned_ids=banned_ids,
        banned_names=banned_names,
        slate_date=date,
        questionable_policy=policy,
        reserve_conflicts=tuple(conflicts),
        t90_alerts=tuple(alerts),
        unproven_qb_teams=frozenset(unproven),
        severe_weather_teams=frozenset(weather),
        thin_team_share=float(thin_team_share),
        questionable_dnp_cap=float(questionable_dnp_cap),
    )


def infer_slate_date(*values: Any) -> str:
    """Return the first YYYY-MM-DD token, or ``undated``."""

    for value in values:
        if not value:
            continue
        match = _DATE_RE.search(str(value))
        if match:
            return match.group(0)
    return "undated"


def format_questionable_warning(gate: PrelockGate) -> str:
    """Return the Q-player table printed before the solve."""

    rows = gate.questionable_remaining
    lines = [f"questionable players still in the pool: {len(rows)}"]
    if not rows:
        lines.append("No Q player remains in the pool.")
        return "\n".join(lines)
    lines.append("| name | team | pos | salary | injury_status |")
    lines.append("| --- | --- | --- | --- | --- |")
    for player in rows:
        lines.append(
            "| "
            + " | ".join(
                (
                    _md(player.name),
                    _md(player.team),
                    _md(player.pos),
                    _md(player.salary),
                    _md(player.effective_status),
                )
            )
            + " |"
        )
    return "\n".join(lines)


def filter_solver_csv(source: str | Path, dest: str | Path, gate: PrelockGate) -> tuple[Path, int]:
    """Copy the solver CSV without hard-excluded rows.

    Kept rows keep every FanDuel field, including ``Id`` and ``Name``.
    When no row is dropped, return ``source`` and do not leave ``dest``.
    """

    src = Path(source)
    target = Path(dest)
    if not gate.banned_ids and not gate.banned_names:
        return src, 0

    dropped = 0
    kept: list[dict[str, str]] = []
    with src.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        fieldnames = list(reader.fieldnames or [])
        lowered = _header_map(fieldnames)
        for row in reader:
            if _row_is_banned(row, lowered, gate):
                dropped += 1
                continue
            kept.append({key: row.get(key, "") for key in fieldnames})

    if dropped == 0:
        return src, 0

    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, lineterminator="\n")
        writer.writeheader()
        writer.writerows(kept)
    return target, dropped


@contextmanager
def using_solver_csv(source: str | Path, gate: PrelockGate) -> Iterator[Path]:
    """Yield a solver CSV that omits hard-excluded players."""

    src = Path(source)
    if not gate.banned_ids and not gate.banned_names:
        yield src
        return
    temporary = tempfile.TemporaryDirectory(prefix="ceminidfs-prelock-")
    try:
        dest = Path(temporary.name) / src.name
        path, dropped = filter_solver_csv(src, dest, gate)
        if dropped:
            print(
                f"prelock gate: removed {dropped} hard-excluded players from the pool",
                file=sys.stderr,
            )
        yield path
    finally:
        temporary.cleanup()


def write_projections_csv(
    gate: PrelockGate,
    output_dir: str | Path,
    *,
    exposure_caps: Mapping[str, str] | None = None,
    role_flags: Mapping[str, str] | None = None,
) -> Path:
    """Write ``projections_<slate_date>.csv`` for the salary pool.

    ``exposure_caps`` and ``role_flags`` are keyed by player id. A missing key
    writes an empty cell.
    """

    destination = Path(output_dir) / f"projections_{gate.slate_date}.csv"
    destination.parent.mkdir(parents=True, exist_ok=True)
    caps = exposure_caps or {}
    flags = role_flags or {}
    rows = sorted(
        gate.players,
        key=lambda player: (player.team, player.name.casefold(), player.player_id),
    )
    with destination.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(PROJECTION_COLUMNS), lineterminator="\n")
        writer.writeheader()
        for player in rows:
            writer.writerow(
                {
                    "player_id": player.player_id,
                    "name": player.name,
                    "team": player.team,
                    "pos": player.pos,
                    "salary": player.salary,
                    "proj_fd_pts": player.proj_fd_pts,
                    "ownership_proj": player.ownership_proj,
                    "injury_status": player.effective_status,
                    "exposure_cap_applied": caps.get(player.player_id, ""),
                    "role_flags": flags.get(player.player_id, ""),
                    "projection_source": player.projection_source,
                }
            )
    return destination


def read_lineup_tokens(lineup_csv: str | Path) -> list[list[str]]:
    """Return one list of seat cells for each lineup row."""

    path = Path(lineup_csv)
    if not path.is_file():
        return []
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.reader(handle)
        header = next(reader, None)
        if not header:
            return []
        indexes = [
            index
            for index, name in enumerate(header)
            if str(name or "").strip().upper() in _LINEUP_POSITIONS
        ]
        if not indexes:
            indexes = list(range(len(header)))
        lineups: list[list[str]] = []
        for row in reader:
            if not any(str(cell or "").strip() for cell in row):
                continue
            tokens = [
                str(row[index]).strip()
                for index in indexes
                if index < len(row) and str(row[index] or "").strip()
            ]
            if tokens:
                lineups.append(tokens)
        return lineups


def lineup_exclude_hits(lineup_csv: str | Path, gate: PrelockGate) -> list[str]:
    """Return one message per lineup that contains a hard-excluded player."""

    hits: list[str] = []
    for index, tokens in enumerate(read_lineup_tokens(lineup_csv), start=1):
        found: list[str] = []
        for token in tokens:
            name, ident = split_lineup_token(token)
            if ident and ident in gate.banned_ids:
                found.append(name or ident)
                continue
            folded = fold_person(name)
            if folded and folded in gate.banned_names:
                found.append(name or ident)
        if found:
            hits.append(f"lineup {index}: {', '.join(found)}")
    return hits


def split_lineup_token(cell: str) -> tuple[str, str]:
    """Return ``(name, id)`` from a lineup cell."""

    text = str(cell or "").strip()
    if ":" in text:
        left, right = text.split(":", 1)
        if any(char.isdigit() for char in left):
            return right.strip(), left.strip()
    if text.endswith(")") and "(" in text:
        name, _, rest = text.rpartition("(")
        ident = rest[:-1].strip()
        if ident:
            return name.strip(), ident
    if text and any(char.isdigit() for char in text) and " " not in text:
        return "", text
    return text, ""


def exposure_tables(
    gate: PrelockGate,
    lineup_csv: str | Path,
) -> tuple[list[dict[str, str]], list[dict[str, str]], int]:
    """Return team rows, top-25 player rows, and the lineup count."""

    lineups = read_lineup_tokens(lineup_csv)
    count = len(lineups)
    by_id = {player.player_id: player for player in gate.players if player.player_id}
    by_name: dict[str, SlatePlayer] = {}
    name_counts: dict[str, int] = defaultdict(int)
    for player in gate.players:
        folded = fold_person(player.name)
        if folded:
            name_counts[folded] += 1
    for player in gate.players:
        folded = fold_person(player.name)
        if folded and name_counts[folded] == 1:
            by_name[folded] = player

    teams = sorted({player.team for player in gate.players if player.team})
    team_counts = {team: 0 for team in teams}
    player_counts: dict[str, int] = defaultdict(int)
    player_labels: dict[str, SlatePlayer | None] = {}
    player_display: dict[str, str] = {}

    for tokens in lineups:
        seen_teams: set[str] = set()
        seen_players: set[str] = set()
        for token in tokens:
            name, ident = split_lineup_token(token)
            player = by_id.get(ident) if ident else None
            if player is None:
                player = by_name.get(fold_person(name))
            if player is not None and player.team:
                seen_teams.add(player.team)
            if player is not None and player.player_id:
                key = player.player_id
            else:
                key = fold_person(name) or ident
            if not key:
                continue
            seen_players.add(key)
            player_labels.setdefault(key, player)
            player_display.setdefault(key, player.name if player is not None else (name or ident))
        for team in seen_teams:
            team_counts[team] = team_counts.get(team, 0) + 1
        for key in seen_players:
            player_counts[key] += 1

    team_rows: list[dict[str, str]] = []
    for team in sorted(team_counts, key=lambda item: (-team_counts[item], item)):
        hits = team_counts[team]
        pct = _pct(hits, count)
        flag = _team_flag(hits, count)
        team_rows.append(
            {
                "team": team,
                "lineups": str(hits),
                "pct": pct,
                "flag": flag,
            }
        )

    ranked = sorted(
        player_counts,
        key=lambda key: (
            -player_counts[key],
            player_display.get(key, "").casefold(),
            key,
        ),
    )
    player_rows: list[dict[str, str]] = []
    for key in ranked[:25]:
        player = player_labels.get(key)
        hits = player_counts[key]
        player_rows.append(
            {
                "name": player_display.get(key, key),
                "lineups": str(hits),
                "pct": _pct(hits, count),
                "salary": player.salary if player is not None else "",
                "proj_fd_pts": player.proj_fd_pts if player is not None else "",
                "injury_status": player.effective_status if player is not None else "",
            }
        )
    return team_rows, player_rows, count


def format_exposure_summary(gate: PrelockGate, lineup_csv: str | Path) -> str:
    """Return the stdout exposure summary."""

    team_rows, player_rows, count = exposure_tables(gate, lineup_csv)
    lineups = read_lineup_tokens(lineup_csv)
    text = _exposure_text(
        gate.slate_date,
        count,
        team_rows,
        player_rows,
        title=f"exposure summary {gate.slate_date}",
        pool_players=gate.players,
        lineups=lineups,
        unproven_teams=gate.unproven_qb_teams,
        weather_teams=gate.severe_weather_teams,
        thin_team_share=gate.thin_team_share,
        reserve_conflicts=gate.reserve_conflicts,
        t90_alerts=gate.t90_alerts,
    )
    resolved = _resolve_lineups(gate.players, lineups)
    return text + "\n\n" + _top_skill_text(gate.players, resolved, count)


def write_exposure_report(
    gate: PrelockGate,
    lineup_csv: str | Path,
    output_dir: str | Path,
    *,
    tier_rows: Sequence[Mapping[str, str]] | None = None,
    role_cliff_rows: Sequence[Mapping[str, str]] | None = None,
) -> Path:
    """Write ``exposure_report_<slate_date>.md``.

    ``tier_rows`` is the tiered-cap audit. ``role_cliff_rows`` names every
    doubtful player and every player with a role-cliff flag.
    """

    destination = Path(output_dir) / f"exposure_report_{gate.slate_date}.md"
    destination.parent.mkdir(parents=True, exist_ok=True)
    team_rows, player_rows, count = exposure_tables(gate, lineup_csv)
    body = _exposure_text(
        gate.slate_date,
        count,
        team_rows,
        player_rows,
        title=f"# Exposure report {gate.slate_date}",
        tier_rows=tier_rows or (),
        role_cliff_rows=role_cliff_rows or (),
        pool_players=gate.players,
        lineups=read_lineup_tokens(lineup_csv),
        unproven_teams=gate.unproven_qb_teams,
        weather_teams=gate.severe_weather_teams,
        thin_team_share=gate.thin_team_share,
        reserve_conflicts=gate.reserve_conflicts,
        t90_alerts=gate.t90_alerts,
    )
    destination.write_text(body + "\n", encoding="utf-8")
    return destination


def archive_slate_files(
    archive_dir: str | Path,
    *,
    salary_csv: str | Path,
    projections_csv: str | Path,
    lineups_csv: str | Path,
) -> list[Path]:
    """Copy the salary file, the projections file, and the lineups into one directory."""

    destination = Path(archive_dir)
    destination.mkdir(parents=True, exist_ok=True)
    projections = Path(projections_csv)
    written = [
        _copy_file(Path(salary_csv), destination / "_src_fd_sun.csv"),
        _copy_file(projections, destination / projections.name),
        _copy_file(Path(lineups_csv), destination / "_src_lineups.csv"),
    ]
    return written


def finish_lineup_outputs(
    gate: PrelockGate,
    *,
    salary_csv: str | Path,
    lineups_csv: str | Path,
    output_dir: str | Path | None = None,
    archive_dir: str | Path | None = None,
    archive_lineups_csv: str | Path | None = None,
    exposure_caps: Mapping[str, str] | None = None,
    role_flags: Mapping[str, str] | None = None,
    tier_rows: Sequence[Mapping[str, str]] | None = None,
    role_cliff_rows: Sequence[Mapping[str, str]] | None = None,
) -> tuple[Path, Path, str]:
    """Write the projection file and the exposure report. Archive when asked.

    ``archive_lineups_csv`` is the upload-ready file for the bundle. It
    defaults to ``lineups_csv``.
    """

    out_dir = Path(output_dir) if output_dir is not None else Path(lineups_csv).parent
    projections = write_projections_csv(
        gate,
        out_dir,
        exposure_caps=exposure_caps,
        role_flags=role_flags,
    )
    report = write_exposure_report(
        gate,
        lineups_csv,
        out_dir,
        tier_rows=tier_rows,
        role_cliff_rows=role_cliff_rows,
    )
    snapshot = write_prelock_roster_snapshot(gate, lineups_csv, out_dir)
    if archive_dir:
        archive_slate_files(
            archive_dir,
            salary_csv=salary_csv,
            projections_csv=projections,
            lineups_csv=archive_lineups_csv or lineups_csv,
        )
        _copy_file(report, Path(archive_dir) / report.name)
        _copy_file(snapshot, Path(archive_dir) / snapshot.name)
    summary = format_exposure_summary(gate, lineups_csv)
    return projections, report, summary


def assert_lineups_clean(lineup_csv: str | Path, gate: PrelockGate) -> None:
    """Raise when a lineup contains a hard-excluded player or the file is missing."""

    path = Path(lineup_csv)
    if not path.is_file():
        raise PrelockExcludeError(f"lineup file missing; fail closed: {path}")
    hits = lineup_exclude_hits(path, gate)
    if hits:
        raise PrelockExcludeError("hard-excluded player in " + "; ".join(hits))


def upload_id_prefix(gate: PrelockGate) -> str:
    """Return the most common ``Id`` prefix before the first dash."""

    counts: dict[str, int] = defaultdict(int)
    for player in gate.players:
        ident = str(player.player_id or "").strip()
        if "-" not in ident:
            continue
        prefix = ident.split("-", 1)[0].strip()
        if prefix:
            counts[prefix] += 1
    if not counts:
        return ""
    return sorted(counts, key=lambda prefix: (-counts[prefix], prefix))[0]


def upload_validation_issues(
    lineup_csv: str | Path,
    gate: PrelockGate,
    *,
    slate_prefix: str | None = None,
    expected_count: int = 0,
    salary_cap: int = 60000,
    min_uniques: int = 0,
) -> list[str]:
    """Return one message per upload-book violation. An empty list is clean."""

    path = Path(lineup_csv)
    if not path.is_file():
        return [f"lineup file missing; fail closed: {path}"]

    lineups = read_lineup_tokens(path)
    issues: list[str] = []
    if expected_count > 0 and len(lineups) != expected_count:
        issues.append(
            f"lineup count {len(lineups)} does not match expected {expected_count}"
        )

    by_id = {player.player_id: player for player in gate.players if player.player_id}
    name_counts: dict[str, int] = defaultdict(int)
    for player in gate.players:
        folded = fold_person(player.name)
        if folded:
            name_counts[folded] += 1
    name_to_id = {
        fold_person(player.name): player.player_id
        for player in gate.players
        if player.player_id and name_counts.get(fold_person(player.name)) == 1
    }

    prefix = str(slate_prefix or "").strip()
    seen_sets: dict[frozenset[str], int] = {}
    lineup_sets: list[frozenset[str]] = []
    for index, tokens in enumerate(lineups, start=1):
        ids: list[str] = []
        salary = 0.0
        for token in tokens:
            name, ident = split_lineup_token(token)
            if not ident:
                ident = name_to_id.get(fold_person(name), "")
            if not ident:
                issues.append(f"lineup {index}: player token has no id: {token}")
                ids.append(fold_person(name) or token)
                continue
            if prefix and not ident.startswith(f"{prefix}-"):
                issues.append(
                    f"lineup {index}: id {ident} does not start with {prefix}-"
                )
            player = by_id.get(ident)
            if player is None:
                issues.append(f"lineup {index}: id {ident} is not a gate player")
                ids.append(ident)
                continue
            ids.append(ident)
            amount = _salary_amount(player.salary)
            if amount is not None:
                salary += amount

        signature = frozenset(ids)
        if signature in seen_sets:
            issues.append(
                f"lineup {index} duplicates lineup {seen_sets[signature]}"
            )
        else:
            seen_sets[signature] = index
        lineup_sets.append(signature)
        if salary > float(salary_cap):
            issues.append(
                f"lineup {index}: salary {salary:.0f} is above the {salary_cap} cap"
            )

    for hit in lineup_exclude_hits(path, gate):
        issues.append(f"hard-excluded player in {hit}")

    if min_uniques > 0:
        for left in range(len(lineup_sets)):
            for right in range(left + 1, len(lineup_sets)):
                different = len(lineup_sets[left] - lineup_sets[right])
                if different < min_uniques:
                    issues.append(
                        f"lineups {left + 1} and {right + 1} have {different} "
                        f"different players; need at least {min_uniques}"
                    )
    return issues


def assert_upload_ready(
    lineup_csv: str | Path,
    gate: PrelockGate,
    *,
    slate_prefix: str | None = None,
    expected_count: int = 0,
    salary_cap: int = 60000,
    min_uniques: int = 0,
) -> None:
    """Raise when the upload book breaks a hard gate."""

    issues = upload_validation_issues(
        lineup_csv,
        gate,
        slate_prefix=slate_prefix,
        expected_count=expected_count,
        salary_cap=salary_cap,
        min_uniques=min_uniques,
    )
    if issues:
        raise PrelockExcludeError("upload not ready: " + "; ".join(issues))


def _load_salary_players(path: Path) -> list[SlatePlayer]:
    players: list[SlatePlayer] = []
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            raise ValueError(f"Salary CSV has no header: {path}")
        lowered = _header_map(reader.fieldnames)
        for row in reader:
            name = _player_name(row, lowered)
            player_id = _pick(row, lowered, *_ID_KEYS)
            if not name and not player_id:
                continue
            team_raw = _pick(row, lowered, *_TEAM_KEYS)
            team = normalize_join_team(team_raw)
            opponent = _row_opponent(row, lowered, team)
            status = normalize_injury_status(_pick(row, lowered, *_INJURY_KEYS))
            proj_fd_pts, projection_source = _projection_cell(row, lowered)
            player = SlatePlayer(
                player_id=player_id,
                name=name,
                team_raw=team_raw,
                team=team,
                pos=_pos_token(_pick(row, lowered, *_POS_KEYS)),
                salary=_number_text(_pick(row, lowered, *_SALARY_KEYS)),
                proj_fd_pts=proj_fd_pts,
                ownership_proj=_number_text(_pick(row, lowered, *_OWN_KEYS)),
                fd_status=status,
                opponent=opponent,
                effective_status=status,
                practice_status=_pick(
                    row, lowered, "practice_status", "practice status", "practice"
                ),
                roster_status=_pick(row, lowered, *_ROSTER_STATUS_KEYS),
                projection_source=projection_source,
                confirmed_active=_is_confirmed_active(
                    _pick(row, lowered, *_CONFIRMED_KEYS)
                ),
                opp_implied_total=_number_text(
                    _pick(
                        row,
                        lowered,
                        "opp_implied_total",
                        "opponent_implied_total",
                        "opp implied total",
                        "implied_opp_total",
                    )
                ),
                ceiling=_number_text(
                    _pick(row, lowered, "ceiling", "proj_ceiling", "fppg_ceiling")
                ),
                role_flags=_pick(row, lowered, "role_flags", "role flags"),
            )
            if is_prelock_hard_status(status):
                player.hard_excluded = True
                player.exclude_reason = "salary_status"
            players.append(player)
    return players


def _load_scratch_rows(path: str | Path) -> list[_ScratchRow]:
    scratch_path = Path(path)
    if not scratch_path.is_file():
        raise FileNotFoundError(f"Scratch CSV not found: {scratch_path}")
    rows: list[_ScratchRow] = []
    with scratch_path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        fieldnames = list(reader.fieldnames or [])
        if not fieldnames:
            raise ValueError(f"Scratch CSV has no header: {scratch_path}")
        lowered = _header_map(fieldnames)
        has_status = any(key in lowered for key in _INJURY_KEYS)
        has_exclude = any(key in lowered for key in ("exclude", "excluded", "hard_exclude"))
        name_list = not has_status and not has_exclude
        for row in reader:
            name = _player_name(row, lowered)
            player_id = _pick(row, lowered, *_ID_KEYS)
            if not name and not player_id:
                continue
            status = normalize_injury_status(_pick(row, lowered, *_INJURY_KEYS))
            flag = _pick(row, lowered, "exclude", "excluded", "hard_exclude").casefold()
            explicit = name_list or flag in _TRUTHY
            rows.append(
                _ScratchRow(
                    player_id=player_id,
                    name=name,
                    team=normalize_join_team(_pick(row, lowered, *_TEAM_KEYS)),
                    status=status,
                    explicit=explicit or is_prelock_hard_status(status),
                )
            )
    return rows


def _load_qb_starter_file(path: str | Path) -> tuple[dict[str, str], list[_BackupQb]]:
    starters, backups, _unproven = _read_qb_starters(path)
    return starters, backups


def _read_qb_starters(
    path: str | Path,
) -> tuple[dict[str, str], list[_BackupQb], set[str]]:
    """Return starters, backup names, and teams whose starter status is unproven.

    ``depth_chart`` and ``confirmed`` are not unproven. ``backup``,
    ``unproven``, and ``started_low_attempts`` are unproven. This flag does
    not change the backup-QB hard exclude.
    """

    starter_path = Path(path)
    if not starter_path.is_file():
        raise FileNotFoundError(f"QB starter CSV not found: {starter_path}")
    starters: dict[str, str] = {}
    backups: list[_BackupQb] = []
    unproven: set[str] = set()
    with starter_path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        fieldnames = list(reader.fieldnames or [])
        if not fieldnames:
            raise ValueError(f"QB starter CSV has no header: {starter_path}")
        lowered = _header_map(fieldnames)
        for row in reader:
            team = normalize_join_team(_pick(row, lowered, *_TEAM_KEYS))
            starter = _pick(row, lowered, "starter", "qb", "starter_name")
            if starter:
                starters[team] = fold_person(starter)
            if _is_unproven_qb_status(_pick(row, lowered, "status")):
                unproven.add(team)
            cell = _pick(row, lowered, "backups_hard_exclude", "backups hard exclude")
            for name in _split_backup_cell(cell):
                if name == "__FLAG__":
                    flagged = _player_name(row, lowered)
                    if flagged:
                        backups.append(_BackupQb(team=team, name=flagged))
                    continue
                backups.append(_BackupQb(team=team, name=name))
    return starters, backups, unproven


def _apply_scratch_rows(players: list[SlatePlayer], rows: Sequence[_ScratchRow]) -> None:
    by_id, by_key, by_name = _player_indexes(players)
    for row in rows:
        if not row.explicit and not is_prelock_hard_status(row.status):
            continue
        player = _match_player(row.player_id, row.name, row.team, by_id, by_key, by_name)
        if player is None:
            continue
        if row.status:
            player.scratch_status = row.status
        if is_prelock_hard_status(row.status):
            player.effective_status = row.status
            player.hard_excluded = True
            player.exclude_reason = "scratch_status"
        elif row.explicit:
            player.hard_excluded = True
            if not player.exclude_reason:
                player.exclude_reason = "scratch_exclude"


def _apply_backup_qbs(
    players: list[SlatePlayer],
    starters: Mapping[str, str],
    backups: Sequence[_BackupQb],
) -> None:
    by_id, by_key, by_name = _player_indexes(players)
    for backup in backups:
        if _is_listed_starter(backup.name, backup.team, starters):
            continue
        player = _match_player("", backup.name, backup.team, by_id, by_key, by_name)
        if player is None:
            continue
        if player.pos not in {"", "QB"}:
            continue
        if _is_listed_starter(player.name, player.team, starters):
            continue
        if player.hard_excluded:
            continue
        player.hard_excluded = True
        player.exclude_reason = "backup_qb"


def load_roster_whitelist_keys(path: str | Path) -> set[str]:
    """Return join keys from an ``active_roster_whitelist_YYYY-MM-DD.csv`` file."""

    whitelist_path = Path(path)
    if not whitelist_path.is_file():
        raise FileNotFoundError(f"Roster whitelist CSV not found: {whitelist_path}")
    keys: set[str] = set()
    with whitelist_path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        fieldnames = list(reader.fieldnames or [])
        if not fieldnames:
            raise ValueError(f"Roster whitelist CSV has no header: {whitelist_path}")
        lowered = _header_map(fieldnames)
        for row in reader:
            key = fold_person(_player_name(row, lowered))
            if key:
                keys.add(key)
    return keys


def _is_untagged_salary_player(player: SlatePlayer) -> bool:
    """True when the salary row has no injury or scratch tag."""

    status = player.effective_status or player.fd_status or player.scratch_status
    return not str(status or "").strip()


def _apply_roster_whitelist(players: list[SlatePlayer], allowed: set[str]) -> list[str]:
    """Hard-exclude untagged salary rows that are absent from the whitelist.

    A team defense is not a player roster row. A Questionable tag stays
    flag-only. The display name on the salary row stays exact.
    """

    lines: list[str] = []
    for player in players:
        if player.hard_excluded:
            continue
        if _pos_token(player.pos) == "DST":
            continue
        if not _is_untagged_salary_player(player):
            continue
        key = fold_person(player.name)
        if not key or key in allowed:
            continue
        player.hard_excluded = True
        player.exclude_reason = "not_on_active_roster"
        lines.append(
            f"roster whitelist exclude: {player.name} ({player.team}) "
            "is not on the active roster whitelist"
        )
    return lines


_RESERVE_PHRASES = (
    "reserve/injured",
    "reserve / injured",
    "designated for return",
    "designated to return",
    "reserve/designated",
    "reserve / designated",
)


def is_reserve_list_status(status: Any) -> bool:
    """True when a club roster tags Reserve/Injured or Designated for Return."""

    text = " ".join(str(status or "").casefold().split())
    if not text:
        return False
    return any(phrase in text for phrase in _RESERVE_PHRASES)


def _apply_roster_status_file(players: list[SlatePlayer], path: str | Path) -> None:
    """Fill roster, practice, and confirmed-active cells from a desk CSV.

    Columns: name, team, roster_status, report_status, practice, confirmed_active.
    A present cell replaces the salary cell. FanDuel Id and Name stay exact.
    """

    status_path = Path(path)
    if not status_path.is_file():
        raise FileNotFoundError(f"Roster status CSV not found: {status_path}")
    by_id, by_key, by_name = _player_indexes(players)
    with status_path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        fieldnames = list(reader.fieldnames or [])
        if not fieldnames:
            raise ValueError(f"Roster status CSV has no header: {status_path}")
        lowered = _header_map(fieldnames)
        for row in reader:
            name = _player_name(row, lowered)
            player_id = _pick(row, lowered, *_ID_KEYS)
            team = normalize_join_team(_pick(row, lowered, *_TEAM_KEYS))
            player = _match_player(player_id, name, team, by_id, by_key, by_name)
            if player is None:
                continue
            roster = _pick(row, lowered, *_ROSTER_STATUS_KEYS)
            if roster:
                player.roster_status = roster
            report = normalize_injury_status(_pick(row, lowered, *_INJURY_KEYS))
            if report and not player.effective_status:
                player.effective_status = report
                player.fd_status = player.fd_status or report
            practice = _pick(row, lowered, "practice_status", "practice status", "practice")
            if practice:
                player.practice_status = practice
            confirmed = _pick(row, lowered, *_CONFIRMED_KEYS)
            if confirmed:
                player.confirmed_active = _is_confirmed_active(confirmed)


def _apply_reserve_list(players: list[SlatePlayer]) -> list[dict[str, str]]:
    """Hard-exclude a Reserve/Injured or Designated-for-Return tag.

    A Questionable hub row does not keep the player in the pool. The conflict
    table lists that clash. A player who is already Out stays out and is not
    listed as a conflict.
    """

    conflicts: list[dict[str, str]] = []
    for player in players:
        if not is_reserve_list_status(player.roster_status):
            continue
        report = player.effective_status or player.fd_status
        already_hard = is_prelock_hard_status(report)
        player.hard_excluded = True
        if not already_hard:
            player.exclude_reason = "reserve_list"
            conflicts.append(
                {
                    "name": player.name,
                    "team": player.team,
                    "roster_status": player.roster_status,
                    "report_status": report or "Questionable",
                }
            )
    return conflicts


def _collect_t90_alerts(
    players: Sequence[SlatePlayer],
    *,
    cap: float,
) -> list[dict[str, str]]:
    """Return Questionable players who did not practice and stay in the pool.

    The alert does not remove the player. ``confirmed_active`` skips the alert.
    """

    alerts: list[dict[str, str]] = []
    for player in players:
        if player.hard_excluded or player.confirmed_active:
            continue
        status = player.effective_status or player.fd_status
        if not is_questionable_status(status):
            continue
        if not _is_did_not_participate(player.practice_status):
            continue
        alerts.append(
            {
                "name": player.name,
                "team": player.team,
                "pos": player.pos,
                "practice": player.practice_status,
                "cap": f"{float(cap):.2f}",
            }
        )
    return alerts


def _team_tokens(values: Iterable[str] | None) -> set[str]:
    tokens: set[str] = set()
    if values is None:
        return tokens
    if isinstance(values, str):
        values = [part for part in values.split(",")]
    elif isinstance(values, Mapping):
        values = list(values.keys())
    for value in values:
        token = normalize_join_team(value)
        if token:
            tokens.add(token)
    return tokens


def _is_unproven_qb_status(status: Any) -> bool:
    token = str(status or "").strip().casefold().replace(" ", "_").replace("-", "_")
    if not token or token in {"depth_chart", "confirmed", "starter"}:
        return False
    return any(part in token for part in ("backup", "unproven", "low_attempt", "started_low"))


def _is_confirmed_active(value: Any) -> bool:
    return str(value or "").strip().casefold() in {"1", "true", "yes", "y"}


def _projection_cell(row: Mapping[str, Any], lowered: Mapping[str, str]) -> tuple[str, str]:
    """Return ``(points, source)``. DIY wins. FPPG is the fallback."""

    diy = _number_text(_pick(row, lowered, *_DIY_PROJ_KEYS))
    if diy:
        return diy, "diy"
    fppg = _number_text(_pick(row, lowered, *_FPPG_KEYS))
    if fppg:
        return fppg, "fanduel_fppg"
    return "", ""


def overlay_diy_projections(gate: PrelockGate, optimizer_csv: str | Path) -> int:
    """Replace salary points with the optimizer CSV when the FanDuel id matches.

    The overlay reads DIY columns only. It never copies FanDuel season FPPG.
    The FanDuel id stays exact.
    """

    path = Path(optimizer_csv)
    if not path.is_file():
        return 0
    by_id = {player.player_id: player for player in gate.players if player.player_id}
    updated = 0
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            return 0
        lowered = _header_map(reader.fieldnames)
        if not any(key in lowered for key in _DIY_PROJ_KEYS):
            return 0
        for row in reader:
            player_id = _pick(row, lowered, *_ID_KEYS)
            diy = _number_text(_pick(row, lowered, *_DIY_PROJ_KEYS))
            player = by_id.get(player_id)
            if player is None or not diy:
                continue
            player.proj_fd_pts = diy
            player.projection_source = "diy"
            updated += 1
    # A salary FPPG cell is not a DIY projection. Clear it so the recap file
    # cannot publish FanDuel season FPPG under a scored row.
    for player in gate.players:
        if player.projection_source != "diy":
            player.proj_fd_pts = ""
            player.projection_source = ""
    return updated


def write_prelock_roster_snapshot(
    gate: PrelockGate,
    lineup_csv: str | Path,
    output_dir: str | Path,
) -> Path:
    """Write one row per lineup slot. The FanDuel id is the exact cell id."""

    destination = Path(output_dir) / f"prelock_roster_snapshot_{gate.slate_date}.csv"
    destination.parent.mkdir(parents=True, exist_ok=True)
    by_id = {player.player_id: player for player in gate.players if player.player_id}
    with destination.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=["lineup", "slot", "fd_id", "name", "team", "pos"],
            lineterminator="\n",
        )
        writer.writeheader()
        for lineup_no, seats in enumerate(_lineup_slots(lineup_csv), start=1):
            for slot, cell in seats:
                name, ident = split_lineup_token(cell)
                player = by_id.get(ident)
                writer.writerow(
                    {
                        "lineup": str(lineup_no),
                        "slot": slot,
                        "fd_id": ident,
                        "name": player.name if player is not None else name,
                        "team": player.team if player is not None else "",
                        "pos": player.pos if player is not None else slot,
                    }
                )
    return destination


def _lineup_slots(lineup_csv: str | Path) -> list[list[tuple[str, str]]]:
    """Return ``(slot, cell)`` pairs for each lineup row."""

    path = Path(lineup_csv)
    if not path.is_file():
        return []
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.reader(handle)
        header = next(reader, None)
        if not header:
            return []
        indexes = [
            index
            for index, name in enumerate(header)
            if str(name or "").strip().upper() in _LINEUP_POSITIONS
        ]
        if not indexes:
            indexes = list(range(len(header)))
        lineups: list[list[tuple[str, str]]] = []
        for row in reader:
            if not any(str(cell or "").strip() for cell in row):
                continue
            seats = []
            for index in indexes:
                if index >= len(row):
                    continue
                cell = str(row[index] or "").strip()
                if not cell:
                    continue
                slot = str(header[index] or "").strip() or str(index)
                seats.append((slot, cell))
            if seats:
                lineups.append(seats)
        return lineups


def _log_roster_whitelist(notes: Sequence[str]) -> None:
    """Print the whitelist result. An empty list still prints a clear line."""

    if not notes:
        print(
            "active roster whitelist: no untagged player was missing",
            file=sys.stderr,
        )
        return
    print(
        f"active roster whitelist: excluded {len(notes)} untagged players",
        file=sys.stderr,
    )
    print("\n".join(notes), file=sys.stderr)


def _apply_named_excludes(players: list[SlatePlayer], names: Sequence[str]) -> None:
    by_id, _by_key, by_name = _player_indexes(players)
    for name in names:
        matches: list[SlatePlayer] = []
        if name in by_id:
            matches.append(by_id[name])
        folded = fold_person(name)
        matches.extend(by_name.get(folded, []))
        seen: set[int] = set()
        for player in matches:
            if id(player) in seen:
                continue
            seen.add(id(player))
            if player.hard_excluded:
                continue
            player.hard_excluded = True
            player.exclude_reason = "exclude_players"


def _apply_questionable_policy(players: list[SlatePlayer]) -> None:
    for player in players:
        if player.hard_excluded:
            continue
        if not is_questionable_status(player.effective_status):
            continue
        player.hard_excluded = True
        player.exclude_reason = "questionable_policy"


def _ban_sets(
    players: Sequence[SlatePlayer],
    scratch_rows: Sequence[_ScratchRow],
    backups: Sequence[_BackupQb],
    starters: Mapping[str, str],
    extra_names: Sequence[str],
) -> tuple[frozenset[str], frozenset[str]]:
    ident: set[str] = set()
    names: set[str] = set()
    for player in players:
        if not player.hard_excluded:
            continue
        if player.player_id:
            ident.add(player.player_id)
        folded = fold_person(player.name)
        if folded:
            names.add(folded)
    by_id, by_key, by_name = _player_indexes(list(players))
    for row in scratch_rows:
        if not row.explicit and not is_prelock_hard_status(row.status):
            continue
        if _match_player(row.player_id, row.name, row.team, by_id, by_key, by_name) is not None:
            continue
        if row.player_id:
            ident.add(row.player_id)
        folded = fold_person(row.name)
        if folded:
            names.add(folded)
    for backup in backups:
        if _is_listed_starter(backup.name, backup.team, starters):
            continue
        matched = _match_player("", backup.name, backup.team, by_id, by_key, by_name)
        if matched is not None and matched.pos not in {"", "QB"}:
            continue
        folded = fold_person(backup.name)
        if folded:
            names.add(folded)
    for name in extra_names:
        if name in by_id or by_name.get(fold_person(name)):
            continue
        if any(char.isdigit() for char in name) and " " not in name:
            ident.add(name)
        else:
            folded = fold_person(name)
            if folded:
                names.add(folded)
    return frozenset(ident), frozenset(names)


def _player_indexes(
    players: Sequence[SlatePlayer],
) -> tuple[dict[str, SlatePlayer], dict[tuple[str, str], SlatePlayer], dict[str, list[SlatePlayer]]]:
    by_id: dict[str, SlatePlayer] = {}
    by_key: dict[tuple[str, str], SlatePlayer] = {}
    by_name: dict[str, list[SlatePlayer]] = defaultdict(list)
    for player in players:
        if player.player_id:
            by_id[player.player_id] = player
        folded = fold_person(player.name)
        if not folded:
            continue
        by_name[folded].append(player)
        if player.team:
            by_key[(folded, player.team)] = player
    return by_id, by_key, by_name


def _match_player(
    player_id: str,
    name: str,
    team: str,
    by_id: Mapping[str, SlatePlayer],
    by_key: Mapping[tuple[str, str], SlatePlayer],
    by_name: Mapping[str, Sequence[SlatePlayer]],
) -> SlatePlayer | None:
    if player_id and player_id in by_id:
        return by_id[player_id]
    folded = fold_person(name)
    if not folded:
        return None
    if team and (folded, team) in by_key:
        return by_key[(folded, team)]
    if team:
        return None
    hits = list(by_name.get(folded, ()))
    if len(hits) == 1:
        return hits[0]
    return None


def _is_listed_starter(name: str, team: str, starters: Mapping[str, str]) -> bool:
    folded = fold_person(name)
    if not folded:
        return False
    if team:
        return starters.get(team) == folded
    return folded in set(starters.values())


def _row_is_banned(row: Mapping[str, str], lowered: Mapping[str, str], gate: PrelockGate) -> bool:
    player_id = _pick(row, lowered, *_ID_KEYS)
    if player_id and player_id in gate.banned_ids:
        return True
    name = _player_name(row, lowered)
    folded = fold_person(name)
    return bool(folded) and folded in gate.banned_names


def _player_key(player: SlatePlayer) -> str:
    return player.player_id or fold_person(player.name)


def _player_lookup(
    players: Sequence[SlatePlayer],
) -> tuple[dict[str, SlatePlayer], dict[str, SlatePlayer]]:
    by_id: dict[str, SlatePlayer] = {}
    name_counts: dict[str, int] = defaultdict(int)
    for player in players:
        if player.player_id:
            by_id[player.player_id] = player
        folded = fold_person(player.name)
        if folded:
            name_counts[folded] += 1
    by_name = {
        fold_person(player.name): player
        for player in players
        if fold_person(player.name) and name_counts.get(fold_person(player.name)) == 1
    }
    return by_id, by_name


def _resolve_lineups(
    players: Sequence[SlatePlayer],
    lineups: Sequence[Sequence[str]],
) -> list[list[SlatePlayer | None]]:
    by_id, by_name = _player_lookup(players)
    resolved: list[list[SlatePlayer | None]] = []
    for tokens in lineups:
        row: list[SlatePlayer | None] = []
        for token in tokens:
            name, ident = split_lineup_token(token)
            player = by_id.get(ident) if ident else None
            if player is None:
                player = by_name.get(fold_person(name))
            row.append(player)
        resolved.append(row)
    return resolved


def _resolved_counts(resolved: Sequence[Sequence[SlatePlayer | None]]) -> dict[str, int]:
    counts: dict[str, int] = defaultdict(int)
    for lineup in resolved:
        seen: set[str] = set()
        for player in lineup:
            if player is None:
                continue
            key = _player_key(player)
            if key in seen:
                continue
            seen.add(key)
            counts[key] += 1
    return counts


def _lineup_projection(lineup: Sequence[SlatePlayer | None]) -> float | None:
    """Return the sum of known projections. A blank cell skips that lineup."""

    values: list[float] = []
    for player in lineup:
        if player is None:
            continue
        value = _projection_value(player.proj_fd_pts)
        if value is None:
            return None
        values.append(value)
    if not values:
        return None
    return sum(values)


def _qb_mean_lineup_score(
    player: SlatePlayer,
    resolved: Sequence[Sequence[SlatePlayer | None]],
) -> str:
    """Return the mean projected score of lineups that roster this quarterback."""

    key = _player_key(player)
    scores: list[float] = []
    for lineup in resolved:
        if not any(item is not None and _player_key(item) == key for item in lineup):
            continue
        score = _lineup_projection(lineup)
        if score is not None:
            scores.append(score)
    if not scores:
        return "n/a"
    return f"{sum(scores) / len(scores):.2f}"


def _position_section(
    title: str,
    position: str,
    players: Sequence[SlatePlayer],
    resolved: Sequence[Sequence[SlatePlayer | None]],
    count: int,
    *,
    include_mean: bool = False,
) -> list[str]:
    if include_mean:
        header = "| name | team | lineups | mean_lineup_score | pct | salary |"
        rule = "| --- | --- | ---: | ---: | ---: | ---: |"
    else:
        header = "| name | team | lineups | pct | salary |"
        rule = "| --- | --- | ---: | ---: | ---: |"
    lines = ["", f"## {title}", header, rule]
    counts = _resolved_counts(resolved)
    rows = [
        player
        for player in players
        if not player.hard_excluded and _pos_token(player.pos) == position
    ]
    rows.sort(
        key=lambda player: (
            -counts.get(_player_key(player), 0),
            player.team,
            player.name.casefold(),
            _player_key(player),
        )
    )
    for player in rows:
        hits = counts.get(_player_key(player), 0)
        cells = [
            _md(player.name),
            _md(player.team),
            str(hits),
        ]
        if include_mean:
            cells.append(_qb_mean_lineup_score(player, resolved))
        cells.extend([_pct(hits, count), _md(player.salary)])
        lines.append("| " + " | ".join(cells) + " |")
    if not rows:
        if include_mean:
            lines.append("|  |  | 0 | n/a | 0.0% |  |")
        else:
            lines.append("|  |  | 0 | 0.0% |  |")
    return lines


def _stacks_section(
    players: Sequence[SlatePlayer],
    resolved: Sequence[Sequence[SlatePlayer | None]],
    count: int,
) -> list[str]:
    lines = [
        "",
        "## Stacks",
        "| qb_team | stack | lineups | pct | bring_back_pct |",
        "| --- | --- | ---: | ---: | ---: |",
    ]
    team_opponent: dict[str, str] = {}
    for player in players:
        if player.team and player.opponent:
            team_opponent.setdefault(player.team, player.opponent)

    stats: dict[tuple[str, str], list[int]] = {}
    for lineup in resolved:
        quarterback = next(
            (
                player
                for player in lineup
                if player is not None and _pos_token(player.pos) == "QB"
            ),
            None,
        )
        if quarterback is None:
            continue
        catchers = [
            player
            for player in lineup
            if player is not None
            and player is not quarterback
            and player.team == quarterback.team
            and _pos_token(player.pos) in {"WR", "TE"}
        ]
        size = len(catchers)
        if size < 1:
            continue
        band = "QB+1" if size == 1 else "QB+2" if size == 2 else "QB+3"
        entry = stats.setdefault((quarterback.team, band), [0, 0])
        entry[0] += 1
        opponent = quarterback.opponent or team_opponent.get(quarterback.team, "")
        if opponent and any(
            player is not None and player.team == opponent for player in lineup
        ):
            entry[1] += 1

    order = {"QB+1": 1, "QB+2": 2, "QB+3": 3}
    ranked = sorted(
        stats.items(),
        key=lambda item: (-item[1][0], item[0][0], order.get(item[0][1], 9)),
    )[:5]
    for (team, band), (hits, bring_back) in ranked:
        lines.append(
            "| "
            + " | ".join(
                (
                    _md(team),
                    _md(band),
                    str(hits),
                    _pct(hits, count),
                    _pct(bring_back, hits),
                )
            )
            + " |"
        )
    if not ranked:
        lines.append("|  |  | 0 | 0.0% | 0.0% |")
    return lines


def _salary_left_section(
    resolved: Sequence[Sequence[SlatePlayer | None]],
    count: int,
) -> list[str]:
    lines = [
        "",
        "## Salary left",
        "| bucket | lineups | pct |",
        "| --- | ---: | ---: |",
    ]
    lefts: list[float] = []
    for lineup in resolved:
        if not lineup or any(player is None for player in lineup):
            continue
        amounts = [_salary_amount(player.salary) for player in lineup if player is not None]
        if not amounts or any(amount is None for amount in amounts):
            continue
        lefts.append(60000.0 - sum(amount for amount in amounts if amount is not None))

    buckets = (
        ("<500", lambda value: value < 500),
        ("500-1500", lambda value: 500 <= value < 1500),
        ("1500-2500", lambda value: 1500 <= value < 2500),
        (">2500", lambda value: value >= 2500),
    )
    for label, matches in buckets:
        hits = sum(1 for value in lefts if matches(value))
        lines.append(f"| {label} | {hits} | {_pct(hits, count)} |")

    if lefts:
        ordered = sorted(lefts)
        middle = len(ordered) // 2
        if len(ordered) % 2:
            median = ordered[middle]
        else:
            median = (ordered[middle - 1] + ordered[middle]) / 2.0
        lines.append("")
        lines.append(f"Median salary left: ${median:.0f}")
    else:
        lines.append("")
        lines.append("Median salary left: n/a")
    return lines


def _top_skill_text(
    players: Sequence[SlatePlayer],
    resolved: Sequence[Sequence[SlatePlayer | None]],
    count: int,
) -> str:
    lines = [
        "## Top 20 skill players",
        "| name | team | pos | lineups | pct | salary |",
        "| --- | --- | --- | ---: | ---: | ---: |",
    ]
    counts = _resolved_counts(resolved)
    rows = [
        player
        for player in players
        if not player.hard_excluded and _pos_token(player.pos) in {"QB", "RB", "WR", "TE"}
    ]
    rows.sort(
        key=lambda player: (
            -counts.get(_player_key(player), 0),
            player.name.casefold(),
            _player_key(player),
        )
    )
    for player in rows[:20]:
        hits = counts.get(_player_key(player), 0)
        lines.append(
            "| "
            + " | ".join(
                (
                    _md(player.name),
                    _md(player.team),
                    _md(player.pos),
                    str(hits),
                    _pct(hits, count),
                    _md(player.salary),
                )
            )
            + " |"
        )
    if not rows:
        lines.append("|  |  |  | 0 | 0.0% |  |")
    return "\n".join(lines)


TOP_STUD_ZERO_SHARE = 0.05
TOP_STUD_FLOOR_SHARE = 0.08
CO_OCCURRENCE_SHARE = 0.10
CO_OCCURRENCE_LIMIT = 25
LOW_FLOOR_FPPG = 8.0
LOW_FLOOR_EXPOSURE = 0.05
CONCENTRATION_SHARE = 0.20
CORE_RISK_SHARE = 0.15
THIN_TEAM_SHARE = 0.10
HIGH_TOTAL_DST = 24.0
_DNP_TOKENS = frozenset({"dnp", "did not participate"})
_SKILL_POSITIONS = frozenset({"QB", "RB", "WR", "TE"})
_LOW_CEILING_POSITIONS = frozenset({"RB", "WR", "TE"})


def top_stud_warnings(
    players: Sequence[SlatePlayer],
    resolved: Sequence[Sequence[SlatePlayer | None]],
    count: int,
    *,
    zero_share: float = TOP_STUD_ZERO_SHARE,
    floor_share: float = TOP_STUD_FLOOR_SHARE,
) -> list[str]:
    """Return warnings for the highest-salary healthy RB and WR.

    A top-3 salary RB or WR below ``zero_share`` raises ``TOP_STUD_ZERO_EXPOSURE``.
    The highest-salary healthy RB and WR must clear ``floor_share`` unless the
    operator explicitly fades them.
    """

    counts = _resolved_counts(resolved)
    if count <= 0:
        return []
    warnings: list[str] = []
    skill = [
        player
        for player in players
        if not player.hard_excluded and _pos_token(player.pos) in {"RB", "WR"}
    ]
    for pos in ("RB", "WR"):
        ranked = [player for player in skill if _pos_token(player.pos) == pos]
        ranked.sort(key=lambda player: (-(_salary_amount(player.salary) or 0.0), player.name))
        for rank, player in enumerate(ranked[:3], start=1):
            hits = counts.get(_player_key(player), 0)
            share = hits / count
            if rank == 1 and share < floor_share:
                warnings.append(
                    f"TOP_STUD_ZERO_EXPOSURE: {pos}1 {player.name} "
                    f"({_md(player.salary)}) at {_pct(hits, count)} is under the "
                    f"{floor_share:.0%} floor"
                )
            elif share < zero_share:
                warnings.append(
                    f"TOP_STUD_ZERO_EXPOSURE: {pos}{rank} {player.name} "
                    f"({_md(player.salary)}) at {_pct(hits, count)} is under "
                    f"{zero_share:.0%}"
                )
    return warnings


def _top_stud_section(warnings: Sequence[str]) -> list[str]:
    lines = ["", "## Top-stud zero-exposure check"]
    if warnings:
        lines.extend(f"- {warning}" for warning in warnings)
    else:
        lines.append("- OK: no top-3 salary RB or WR below the exposure floor.")
    return lines


def _projection_value(value: object) -> float | None:
    """Return a projection. Blank or unreadable input is unknown, not zero."""

    text = str(value if value is not None else "").strip().replace("%", "")
    text = text.replace("$", "").replace(",", "")
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def co_occurrence_warnings(
    resolved: Sequence[Sequence[SlatePlayer | None]],
    count: int,
    *,
    share: float = CO_OCCURRENCE_SHARE,
    limit: int = CO_OCCURRENCE_LIMIT,
) -> list[str]:
    """Flag skill players from different teams who share more than ``share`` of the book.

    A same-team pair is a stack. It is not listed here.
    """

    if count <= 0:
        return []
    pair_hits: dict[tuple[str, str], int] = defaultdict(int)
    labels: dict[str, str] = {}
    for lineup in resolved:
        skills: list[SlatePlayer] = []
        seen: set[str] = set()
        for player in lineup:
            if player is None:
                continue
            if _pos_token(player.pos) not in _SKILL_POSITIONS:
                continue
            key = _player_key(player)
            if key in seen:
                continue
            seen.add(key)
            skills.append(player)
            labels[key] = player.name
        ordered = sorted(skills, key=lambda player: _player_key(player))
        for left, right in itertools.combinations(ordered, 2):
            if left.team and right.team and left.team == right.team:
                continue
            pair = (_player_key(left), _player_key(right))
            pair_hits[pair] += 1
    ranked = [
        (hits, labels[left], labels[right])
        for (left, right), hits in pair_hits.items()
        if hits / count > share
    ]
    ranked.sort(key=lambda row: (-row[0], row[1].casefold(), row[2].casefold()))
    lines: list[str] = []
    for hits, left_name, right_name in ranked[:limit]:
        pct = hits / count
        lines.append(
            f"CO_OCCURRENCE: {left_name} + {right_name} in {hits}/{count} ({pct:.1%})"
        )
    return lines


def low_floor_exposure_warnings(
    players: Sequence[SlatePlayer],
    resolved: Sequence[Sequence[SlatePlayer | None]],
    count: int,
    *,
    floor: float = LOW_FLOOR_FPPG,
    exposure: float = LOW_FLOOR_EXPOSURE,
) -> list[str]:
    """Warn when a player above ``exposure`` projects under ``floor``.

    A blank projection is unknown. A real 0.0 is under the floor.
    """

    if count <= 0:
        return []
    counts = _resolved_counts(resolved)
    warnings: list[str] = []
    ranked = sorted(players, key=lambda player: player.name.casefold())
    for player in ranked:
        hits = counts.get(_player_key(player), 0)
        if hits / count <= exposure:
            continue
        projection = _projection_value(player.proj_fd_pts)
        if projection is None or projection >= floor:
            continue
        warnings.append(
            f"LOW_FLOOR_EXPOSURE: {player.name} projects {projection:.2f} "
            f"under {floor:g} and is in {hits}/{count} lineups"
        )
    return warnings


def _is_did_not_participate(status: str) -> bool:
    """True when a practice cell contains DNP or Did Not Participate.

    ``DNP/DNP/DNP`` and ``DNP/LP/FP`` match. A full-practice cell does not.
    """

    text = " ".join(str(status or "").casefold().split())
    if not text:
        return False
    if "did not participate" in text or text in _DNP_TOKENS:
        return True
    parts = re.split(r"[\s/,;|]+", text)
    return "dnp" in parts


def _number_label(value: float | None) -> str:
    if value is None:
        return "n/a"
    return f"{value:.2f}"


def concentration_exposure_warnings(
    players: Sequence[SlatePlayer],
    resolved: Sequence[Sequence[SlatePlayer | None]],
    count: int,
    *,
    share: float = CONCENTRATION_SHARE,
    floor: float = LOW_FLOOR_FPPG,
) -> list[str]:
    """Flag each player at or above ``share`` and show role and ceiling.

    A RB, WR, or TE under ``floor`` is marked ``LOW-CEILING``. The line is a
    review. It does not change the book.
    """

    if count <= 0:
        return []
    counts = _resolved_counts(resolved)
    warnings: list[str] = []
    ranked = sorted(players, key=lambda player: (-counts.get(_player_key(player), 0), player.name.casefold()))
    for player in ranked:
        hits = counts.get(_player_key(player), 0)
        if hits / count < share:
            continue
        projection = _projection_value(player.proj_fd_pts)
        ceiling = _projection_value(player.ceiling)
        role = player.role_flags.strip() or "n/a"
        low = ""
        if (
            projection is not None
            and projection < floor
            and _pos_token(player.pos) in _LOW_CEILING_POSITIONS
        ):
            low = " LOW-CEILING"
        warnings.append(
            f"CONCENTRATION: {player.name} {_pos_token(player.pos)} is in "
            f"{hits}/{count} ({hits / count:.1%}). "
            f"proj {_number_label(projection)}. ceiling {_number_label(ceiling)}. "
            f"role {role}.{low}"
        )
    return warnings


def core_concentration_warnings(
    players: Sequence[SlatePlayer],
    resolved: Sequence[Sequence[SlatePlayer | None]],
    count: int,
    *,
    share: float = CORE_RISK_SHARE,
    floor: float = LOW_FLOOR_FPPG,
    unproven_teams: Iterable[str] = (),
    weather_teams: Iterable[str] = (),
) -> list[str]:
    """Flag a player above ``share`` who carries a core risk.

    The risks are a backup or unproven starting quarterback, severe weather,
    a Questionable tag, or a skill projection under ``floor``. The line does
    not change the book. The existing 20% concentration section stays.
    """

    if count <= 0:
        return []
    unproven = {str(team).strip().upper() for team in unproven_teams}
    weather = {str(team).strip().upper() for team in weather_teams}
    counts = _resolved_counts(resolved)
    warnings: list[str] = []
    ranked = sorted(
        players,
        key=lambda player: (-counts.get(_player_key(player), 0), player.name.casefold()),
    )
    for player in ranked:
        hits = counts.get(_player_key(player), 0)
        if hits / count <= share:
            continue
        pos = _pos_token(player.pos)
        reasons: list[str] = []
        if player.team in unproven and pos in _SKILL_POSITIONS:
            reasons.append("backup-qb")
        if player.team in weather and pos in _SKILL_POSITIONS:
            reasons.append("severe-weather")
        if is_questionable_status(player.effective_status or player.fd_status):
            reasons.append("questionable")
        projection = _projection_value(player.proj_fd_pts)
        if (
            projection is not None
            and projection < floor
            and pos in _LOW_CEILING_POSITIONS
        ):
            reasons.append("low-ceiling")
        if not reasons:
            continue
        warnings.append(
            f"CORE_CONCENTRATION: {player.name} {pos} is in {hits}/{count} "
            f"({hits / count:.1%}). proj {_number_label(projection)}. "
            f"flags {', '.join(reasons)}."
        )
    return warnings


def questionable_qb_dnp_warnings(
    players: Sequence[SlatePlayer],
    resolved: Sequence[Sequence[SlatePlayer | None]],
    count: int,
) -> list[str]:
    """Warn when a rostered Questionable QB did not practice.

    The warning names backup QB exposure. It does not drop the quarterback.
    """

    if count <= 0:
        return []
    counts = _resolved_counts(resolved)
    warnings: list[str] = []
    quarterbacks = [player for player in players if _pos_token(player.pos) == "QB"]
    for player in quarterbacks:
        hits = counts.get(_player_key(player), 0)
        if hits <= 0:
            continue
        status = player.effective_status or player.fd_status
        if not is_questionable_status(status):
            continue
        if not _is_did_not_participate(player.practice_status):
            continue
        backups = [
            other
            for other in quarterbacks
            if other.team == player.team and _player_key(other) != _player_key(player)
        ]
        backups.sort(key=lambda other: other.name.casefold())
        if not backups:
            backup_text = "no backup QB is on the slate"
        else:
            parts = [
                f"{other.name} in {counts.get(_player_key(other), 0)}/{count}"
                for other in backups
            ]
            backup_text = "backup QB exposure: " + "; ".join(parts)
        warnings.append(
            f"QUESTIONABLE_QB_DNP: {player.name} ({player.team}) is Questionable "
            f"and Did Not Participate. {backup_text}. Flag only."
        )
    return warnings


def thin_team_exposure_warnings(
    players: Sequence[SlatePlayer],
    resolved: Sequence[Sequence[SlatePlayer | None]],
    count: int,
    *,
    share: float = THIN_TEAM_SHARE,
    limit: int = 3,
) -> list[str]:
    """Warn when a slate team is in fewer than ``share`` of the lineups.

    The line lists the club's top projected players who are not in the book.
    """

    if count <= 0:
        return []
    counts = _resolved_counts(resolved)
    team_hits: dict[str, int] = defaultdict(int)
    for lineup in resolved:
        clubs = {player.team for player in lineup if player is not None and player.team}
        for club in clubs:
            team_hits[club] += 1
    warnings: list[str] = []
    teams = sorted({player.team for player in players if player.team})
    for team in teams:
        hits = team_hits.get(team, 0)
        if hits / count >= share:
            continue
        missing = [
            player
            for player in players
            if player.team == team
            and not player.hard_excluded
            and counts.get(_player_key(player), 0) == 0
        ]
        missing.sort(
            key=lambda player: (
                -(_projection_value(player.proj_fd_pts) or -1.0),
                -(_salary_amount(player.salary) or 0.0),
                player.name.casefold(),
            )
        )
        shown = []
        for player in missing[:limit]:
            projection = _projection_value(player.proj_fd_pts)
            proj_text = "n/a" if projection is None else f"{projection:.2f}"
            shown.append(f"{player.name} {player.pos} proj {proj_text} salary {player.salary}")
        listed = ", ".join(shown) if shown else "none"
        warnings.append(
            f"THIN_TEAM_EXPOSURE: {team} is in {hits}/{count} ({hits / count:.1%}) "
            f"lineups. Not in the book: {listed}. Review only. No auto-add."
        )
    return warnings


def high_total_dst_warnings(
    players: Sequence[SlatePlayer],
    resolved: Sequence[Sequence[SlatePlayer | None]],
    count: int,
    *,
    threshold: float = HIGH_TOTAL_DST,
) -> list[str]:
    """Warn when a rostered defense faces a high opponent implied total.

    The warning does not change a score. A blank total is skipped.
    """

    if count <= 0:
        return []
    counts = _resolved_counts(resolved)
    warnings: list[str] = []
    for player in players:
        if _pos_token(player.pos) != "DST":
            continue
        if counts.get(_player_key(player), 0) <= 0:
            continue
        total = _projection_value(player.opp_implied_total)
        if total is None or total < float(threshold):
            continue
        warnings.append(
            f"HIGH_TOTAL_DST: {player.name} ({player.team}) faces an opponent "
            f"implied total {total:.1f} at or above {float(threshold):.1f}. Flag only."
        )
    return warnings


def _reserve_conflict_section(rows: Sequence[Mapping[str, str]]) -> list[str]:
    """Return the reserve-list versus report-status table."""

    lines = [
        "",
        "## Reserve vs report conflict",
        "A Reserve/Injured or Designated for Return tag is a hard exclude.",
        "The row stays here when the injury report still says Questionable.",
        "| name | team | roster_status | report_status |",
        "| --- | --- | --- | --- |",
    ]
    if not rows:
        lines.append("|  |  |  | none |")
        return lines
    for row in rows:
        lines.append(
            "| "
            + " | ".join(
                (
                    _md(row.get("name", "")),
                    _md(row.get("team", "")),
                    _md(row.get("roster_status", "")),
                    _md(row.get("report_status", "")),
                )
            )
            + " |"
        )
    return lines


def _t90_section(rows: Sequence[Mapping[str, str]]) -> list[str]:
    """Return the Questionable plus DNP recheck lines."""

    lines = ["", "## T-90 recheck"]
    if not rows:
        lines.append("- none")
        return lines
    for row in rows:
        lines.append(
            f"- T90_RECHECK: {row.get('name', '')} ({row.get('team', '')}) "
            f"{row.get('pos', '')} is Questionable and DNP ({row.get('practice', '')}). "
            f"High-priority recheck. Cap {row.get('cap', '')} until confirmed active."
        )
    return lines


def _warning_section(title: str, warnings: Sequence[str], empty: str) -> list[str]:
    lines = ["", f"## {title}"]
    if warnings:
        lines.extend(f"- {warning}" for warning in warnings)
    else:
        lines.append(f"- {empty}")
    return lines


def _exposure_text(
    slate_date: str,
    count: int,
    team_rows: Sequence[Mapping[str, str]],
    player_rows: Sequence[Mapping[str, str]],
    *,
    title: str,
    tier_rows: Sequence[Mapping[str, str]] = (),
    role_cliff_rows: Sequence[Mapping[str, str]] = (),
    pool_players: Sequence[SlatePlayer] = (),
    lineups: Sequence[Sequence[str]] = (),
    unproven_teams: Iterable[str] = (),
    weather_teams: Iterable[str] = (),
    thin_team_share: float = THIN_TEAM_SHARE,
    reserve_conflicts: Sequence[Mapping[str, str]] = (),
    t90_alerts: Sequence[Mapping[str, str]] = (),
) -> str:
    del slate_date
    resolved = _resolve_lineups(pool_players, lineups)
    stud_warnings = top_stud_warnings(pool_players, resolved, count)
    flags = [
        f"{row['team']} {row['flag']}"
        for row in team_rows
        if row.get("flag")
    ]
    flag_line = "Flags: " + ("; ".join(flags) if flags else "none") + "."
    lines = [
        title,
        f"Lineups: {count}",
        flag_line,
        *_top_stud_section(stud_warnings),
        "",
        "## Teams",
        "| team | lineups | pct | flag |",
        "| --- | ---: | ---: | --- |",
    ]
    for row in team_rows:
        lines.append(
            "| "
            + " | ".join(
                (_md(row["team"]), _md(row["lineups"]), _md(row["pct"]), _md(row["flag"]))
            )
            + " |"
        )
    lines.extend(
        [
            "",
            "## Top 25 players",
            "| name | lineups | pct | salary | proj_fd_pts | injury_status |",
            "| --- | ---: | ---: | ---: | ---: | --- |",
        ]
    )
    for row in player_rows:
        lines.append(
            "| "
            + " | ".join(
                (
                    _md(row["name"]),
                    _md(row["lineups"]),
                    _md(row["pct"]),
                    _md(row["salary"]),
                    _md(row["proj_fd_pts"]),
                    _md(row["injury_status"]),
                )
            )
            + " |"
        )
    if not player_rows:
        lines.append("|  | 0 | 0.0% |  |  |  |")
    lines.extend(
        [
            "",
            "## Tiered-cap audit",
            "| name | team | pos | salary | cap | reason |",
            "| --- | --- | --- | ---: | ---: | --- |",
        ]
    )
    for row in tier_rows:
        lines.append(
            "| "
            + " | ".join(
                (
                    _md(row.get("name", "")),
                    _md(row.get("team", "")),
                    _md(row.get("pos", "")),
                    _md(row.get("salary", "")),
                    _md(row.get("cap", "")),
                    _md(row.get("reason", "")),
                )
            )
            + " |"
        )
    if not tier_rows:
        lines.append("|  |  |  |  |  | none |")
    lines.extend(
        [
            "",
            "## Questionable / role-cliff players",
            "| name | team | pos | salary | injury_status | role_flags |",
            "| --- | --- | --- | ---: | --- | --- |",
        ]
    )
    for row in role_cliff_rows:
        lines.append(
            "| "
            + " | ".join(
                (
                    _md(row.get("name", "")),
                    _md(row.get("team", "")),
                    _md(row.get("pos", "")),
                    _md(row.get("salary", "")),
                    _md(row.get("injury_status", "")),
                    _md(row.get("role_flags", "")),
                )
            )
            + " |"
        )
    if not role_cliff_rows:
        lines.append("|  |  |  |  |  | none |")
    lines.extend(
        _position_section(
            "Quarterbacks",
            "QB",
            pool_players,
            resolved,
            count,
            include_mean=True,
        )
    )
    lines.extend(_position_section("Defenses", "DST", pool_players, resolved, count))
    lines.extend(_stacks_section(pool_players, resolved, count))
    lines.extend(_salary_left_section(resolved, count))
    lines.extend(
        _warning_section(
            "Co-occurrence",
            co_occurrence_warnings(resolved, count),
            "none",
        )
    )
    lines.extend(
        _warning_section(
            "Low-floor exposure",
            low_floor_exposure_warnings(pool_players, resolved, count),
            "none",
        )
    )
    lines.extend(
        _warning_section(
            "Concentration",
            concentration_exposure_warnings(pool_players, resolved, count),
            "none",
        )
    )
    lines.extend(
        _warning_section(
            "Core and low-ceiling concentration",
            core_concentration_warnings(
                pool_players,
                resolved,
                count,
                unproven_teams=unproven_teams,
                weather_teams=weather_teams,
            ),
            "none",
        )
    )
    lines.extend(_reserve_conflict_section(reserve_conflicts))
    lines.extend(_t90_section(t90_alerts))
    lines.extend(
        _warning_section(
            "Questionable QB DNP",
            questionable_qb_dnp_warnings(pool_players, resolved, count),
            "none",
        )
    )
    lines.extend(
        _warning_section(
            "Thin team exposure",
            thin_team_exposure_warnings(
                pool_players,
                resolved,
                count,
                share=thin_team_share,
            ),
            "none. A team under the floor is a review warning. The report does not add a player.",
        )
    )
    lines.extend(
        _warning_section(
            "High-total defense",
            high_total_dst_warnings(pool_players, resolved, count),
            "none",
        )
    )
    return "\n".join(lines)


def _team_flag(hits: int, count: int) -> str:
    if hits <= 0 or count <= 0:
        return "zero"
    share = hits / count
    if share > TEAM_EXPOSURE_CAP:
        return "over 45%"
    return ""


def _pct(hits: int, count: int) -> str:
    if count <= 0:
        return "0.0%"
    return f"{(100.0 * hits / count):.1f}%"


def _copy_file(source: Path, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if source.resolve() == dest.resolve():
        return dest
    shutil.copyfile(source, dest)
    return dest


def _header_map(fieldnames: Sequence[str] | None) -> dict[str, str]:
    return {str(name or "").strip().lower(): str(name) for name in fieldnames or [] if str(name or "").strip()}


def _pick(row: Mapping[str, Any], lowered: Mapping[str, str], *keys: str) -> str:
    for key in keys:
        source = lowered.get(key)
        if source is None:
            continue
        value = str(row.get(source, "") or "").strip()
        if value:
            return value
    return ""


def _player_name(row: Mapping[str, Any], lowered: Mapping[str, str]) -> str:
    nickname = _pick(row, lowered, "nickname")
    if nickname:
        return nickname
    named = _pick(row, lowered, *_NAME_KEYS)
    if named:
        return named
    first = _pick(row, lowered, "first name", "firstname")
    last = _pick(row, lowered, "last name", "lastname")
    return " ".join(part for part in (first, last) if part).strip()


def _row_opponent(row: Mapping[str, Any], lowered: Mapping[str, str], team: str) -> str:
    """Return the opponent team token from an Opponent or Game column."""

    opponent = _pick(row, lowered, *_OPPONENT_KEYS)
    if opponent:
        return normalize_join_team(opponent)
    game = _pick(row, lowered, *_GAME_KEYS)
    return _opponent_from_game(game, team)


def _opponent_from_game(game: str, team: str) -> str:
    """Return the other team from a FanDuel ``Game`` cell such as ``KC@BUF``."""

    text = str(game or "").strip().upper()
    if not text:
        return ""
    matchup = text.split(" ", 1)[0]
    for separator in ("@", "VS"):
        if separator not in matchup:
            continue
        left, _, right = matchup.partition(separator)
        left = normalize_join_team(left)
        right = normalize_join_team(right)
        if team and team == left:
            return right
        if team and team == right:
            return left
    return ""


def _pos_token(value: str) -> str:
    token = str(value or "").split("/")[0].strip().upper()
    if token in {"D", "DEF", "DST"}:
        return "DST"
    return token


def _salary_amount(value: Any) -> float | None:
    """Return a salary as a float. Return ``None`` for an empty or bad cell."""

    text = str(value or "").strip().replace("$", "").replace(",", "")
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _number_text(value: str) -> str:
    text = str(value or "").strip().replace("%", "").replace("$", "").replace(",", "")
    if not text:
        return ""
    try:
        number = float(text)
    except ValueError:
        return ""
    if math.isnan(number):
        return ""
    if number.is_integer():
        return str(int(number))
    return f"{number:.4f}".rstrip("0").rstrip(".")


def _split_backup_cell(value: str) -> list[str]:
    text = str(value or "").strip()
    if not text or text.casefold() in {"0", "false", "no", "n"}:
        return []
    if text.casefold() in _TRUTHY:
        return ["__FLAG__"]
    parts = re.split(r"[|;]", text)
    return [part.strip() for part in parts if part.strip()]


def _md(value: object) -> str:
    return str(value or "").replace("|", "/").replace("\n", " ")
