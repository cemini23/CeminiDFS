"""Fantasy scoring helpers for NFL DFS projections."""

from __future__ import annotations

import re
from typing import Any, Iterator, Mapping, TypedDict

import pandas as pd


class CountingStats(TypedDict, total=False):
    """Supported counting stats for FD/DK scoring."""

    pass_yds: float
    pass_td: float
    int: float
    rush_yds: float
    rush_td: float
    rec: float
    rec_yds: float
    rec_td: float
    fumbles_lost: float
    dst_sacks: float
    dst_int: float
    dst_opp_fumbles_lost: float
    dst_td: float
    dst_safety: float
    dst_blocked_kick: float
    dst_defensive_pat: float
    dst_points_allowed: float


StatsMapping = Mapping[str, Any]

COUNTING_STAT_KEYS = (
    "pass_yds",
    "pass_td",
    "int",
    "rush_yds",
    "rush_td",
    "rec",
    "rec_yds",
    "rec_td",
    "fumbles_lost",
    "dst_sacks",
    "dst_int",
    "dst_opp_fumbles_lost",
    "dst_td",
    "dst_safety",
    "dst_blocked_kick",
    "dst_defensive_pat",
)

# Points allowed is not a counting stat. A missing value means "unknown", and
# a zero means "shutout", which pays 10. The key must be absent when the source
# row has no value. A fabricated zero would pay 10 points to every row.
OPTIONAL_STAT_KEYS = ("dst_points_allowed",)


def _stat(stats: StatsMapping, key: str) -> float:
    value = pd.to_numeric(pd.Series([stats.get(key, 0.0)]), errors="coerce").iloc[0]
    return 0.0 if pd.isna(value) else float(value)


def _yardage_bonuses(stats: StatsMapping) -> float:
    bonus = 0.0
    if _stat(stats, "pass_yds") >= 300:
        bonus += 3.0
    if _stat(stats, "rush_yds") >= 100:
        bonus += 3.0
    if _stat(stats, "rec_yds") >= 100:
        bonus += 3.0
    return bonus


def _dst_stub_points(stats: StatsMapping) -> float:
    """Basic DST event scoring stub; points-allowed tiers can be layered later.

    Defensive fumble recoveries are scored from opponent fumbles lost only.
    An own-team fumblesRecovered value does not add points.
    """

    points = (
        _stat(stats, "dst_sacks") * 1.0
        + _stat(stats, "dst_int") * 2.0
        + _stat(stats, "dst_opp_fumbles_lost") * 2.0
        + _stat(stats, "dst_td") * 6.0
        + _stat(stats, "dst_safety") * 2.0
        + _stat(stats, "dst_blocked_kick") * 2.0
        + _stat(stats, "dst_defensive_pat") * 2.0
    )
    if "dst_points_allowed" in stats:
        points += fd_dst_points_allowed(_stat(stats, "dst_points_allowed"))
    return points


def fd_dst_points_allowed(points_allowed: float) -> float:
    """FanDuel DST fantasy points from expected opponent points allowed."""

    points = max(0.0, float(points_allowed))
    if points == 0:
        return 10.0
    if points <= 6:
        return 7.0
    if points <= 13:
        return 4.0
    if points <= 20:
        return 1.0
    if points <= 27:
        return 0.0
    if points <= 34:
        return -1.0
    return -4.0


def score_half_ppr_season(stats: StatsMapping) -> float:
    """Return Underdog BBM half-PPR season fantasy points (no yardage bonuses)."""

    return (
        _stat(stats, "pass_yds") * 0.04
        + _stat(stats, "pass_td") * 4.0
        - _stat(stats, "int") * 1.0
        + _stat(stats, "rush_yds") * 0.1
        + _stat(stats, "rush_td") * 6.0
        + _stat(stats, "rec") * 0.5
        + _stat(stats, "rec_yds") * 0.1
        + _stat(stats, "rec_td") * 6.0
        - _stat(stats, "fumbles_lost") * 2.0
    )


def score_espn_ppr_season(stats: StatsMapping) -> float:
    """Return ESPN default full-PPR season fantasy points (no yardage bonuses).

    ESPN standard PPR: 1.0/rec, 4pt pass TD, −2 INT, −2 fumble lost.
    """

    return (
        _stat(stats, "pass_yds") * 0.04
        + _stat(stats, "pass_td") * 4.0
        - _stat(stats, "int") * 2.0
        + _stat(stats, "rush_yds") * 0.1
        + _stat(stats, "rush_td") * 6.0
        + _stat(stats, "rec") * 1.0
        + _stat(stats, "rec_yds") * 0.1
        + _stat(stats, "rec_td") * 6.0
        - _stat(stats, "fumbles_lost") * 2.0
    )


def fd_points(stats: StatsMapping) -> float:
    """Return FanDuel half-PPR fantasy points from counting stats."""

    return (
        _stat(stats, "pass_yds") * 0.04
        + _stat(stats, "pass_td") * 4.0
        - _stat(stats, "int") * 1.0
        + _stat(stats, "rush_yds") * 0.1
        + _stat(stats, "rush_td") * 6.0
        + _stat(stats, "rec") * 0.5
        + _stat(stats, "rec_yds") * 0.1
        + _stat(stats, "rec_td") * 6.0
        - _stat(stats, "fumbles_lost") * 2.0
        + _yardage_bonuses(stats)
        + _dst_stub_points(stats)
    )


def dk_points(stats: StatsMapping) -> float:
    """Return DraftKings full-PPR fantasy points from counting stats."""

    return (
        _stat(stats, "pass_yds") * 0.04
        + _stat(stats, "pass_td") * 4.0
        - _stat(stats, "int") * 1.0
        + _stat(stats, "rush_yds") * 0.1
        + _stat(stats, "rush_td") * 6.0
        + _stat(stats, "rec") * 1.0
        + _stat(stats, "rec_yds") * 0.1
        + _stat(stats, "rec_td") * 6.0
        - _stat(stats, "fumbles_lost") * 1.0
        + _yardage_bonuses(stats)
        + _dst_stub_points(stats)
    )


def stats_to_counting_stats(row: Mapping[str, Any]) -> dict[str, float]:
    """Map a PlayerStatProjection-like row into scoring counting stats.

    The defensive keys are included, so a D/ST row scores here and not zero.
    ``dst_points_allowed`` is copied only when the row carries a real number.
    An empty or NaN value leaves the key out, so no row is paid a shutout it
    did not earn.
    """

    stats = {key: _stat(row, key) for key in COUNTING_STAT_KEYS}
    for key in OPTIONAL_STAT_KEYS:
        value = _optional_stat(row.get(key))
        if value is not None:
            stats[key] = value
    return stats


def _optional_stat(value: Any) -> float | None:
    """Return a real number, or None for empty, unreadable, and NaN input."""

    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return None
    number = pd.to_numeric(pd.Series([value]), errors="coerce").iloc[0]
    return None if pd.isna(number) else float(number)


def fantasy_points_from_stats(row: Mapping[str, Any]) -> tuple[float, float]:
    """Return FanDuel and DraftKings fantasy points from a stat projection row."""

    stats = stats_to_counting_stats(row)
    return fd_points(stats), dk_points(stats)


def add_fantasy_points(stats_df: pd.DataFrame) -> pd.DataFrame:
    """Return stats with fd_projection and dk_projection columns."""

    scored = stats_df.copy()
    if scored.empty:
        scored["fd_projection"] = pd.Series(dtype=float)
        scored["dk_projection"] = pd.Series(dtype=float)
        return scored

    points = scored.apply(lambda row: fantasy_points_from_stats(row.to_dict()), axis=1)
    scored["fd_projection"] = [fd for fd, _ in points]
    scored["dk_projection"] = [dk for _, dk in points]
    return scored


# G1 stays +2. This weight matches ``_dst_stub_points`` for ``dst_blocked_kick``.
_DST_BLOCKED_KICK_POINTS = 2.0

_OWN_FUMBLE_TD = re.compile(r"fumble recovery \(own\)", re.IGNORECASE)
_OFFENSE_TD_TYPE = re.compile(
    r"passing touchdown|rushing touchdown|receiving touchdown",
    re.IGNORECASE,
)
# "Return" and "Interception" count. A bare "Fumble" or "Blocked" does not.
_DST_TYPE_TD = re.compile(
    r"\breturn\b|\binterception\b|fumble recovery \(opponent\)",
    re.IGNORECASE,
)
_GENERIC_PLAY_TYPE = re.compile(r"^(?:kickoff|punt|onside kick|kick)$", re.IGNORECASE)
_RETURN_TD_TEXT = re.compile(
    r"\b(?:fumble|kickoff|punt|interception)\s+return\b|"
    r"\bblocked\b.{0,40}\breturn\b|"
    r"\d+\s*yd\s+fumble\s+return\b",
    re.IGNORECASE,
)
_BLOCKED_KICK = re.compile(r"\bblocked\b", re.IGNORECASE)
_SAFETY_TYPE = re.compile(r"\bsafety\b", re.IGNORECASE)


def _type_text(play: Mapping[str, Any]) -> str:
    raw = play.get("type")
    if isinstance(raw, Mapping):
        return str(raw.get("text") or "")
    return str(raw or "")


def _body_text(play: Mapping[str, Any]) -> str:
    return str(play.get("text") or "")


def _leading_number(value: object) -> float:
    """Read the first number. ``1-6`` is one sack, not seven."""

    text = str(value if value is not None else "").strip().replace(",", "")
    if not text:
        return 0.0
    head = text.split("-", 1)[0].strip()
    try:
        return float(head)
    except ValueError:
        match = re.search(r"-?\d+(?:\.\d+)?", text)
        return float(match.group(0)) if match else 0.0


def _count_text(value: float) -> str:
    number = float(value)
    if number.is_integer():
        return str(int(number))
    return f"{number:g}"


def is_dst_touchdown(play: Mapping[str, Any]) -> bool:
    """Return True when the play is a defensive or special-teams touchdown.

    ``Fumble Recovery (Own)`` is an offensive score. A generic ``Kickoff`` or
    ``Punt`` type still counts when the play text is a return touchdown.
    """

    type_text = _type_text(play)
    if _OWN_FUMBLE_TD.search(type_text):
        return False
    if _OFFENSE_TD_TYPE.search(type_text):
        return False
    if _DST_TYPE_TD.search(type_text):
        return True
    if not _RETURN_TD_TEXT.search(_body_text(play)):
        return False
    label = type_text.strip()
    if not label or _GENERIC_PLAY_TYPE.fullmatch(label):
        return True
    return bool(re.search(r"\b(?:kickoff|punt|blocked)\b", label, re.IGNORECASE))


def is_g1_blocked_kick(play: Mapping[str, Any]) -> bool:
    """Return True for a blocked kick that is not also a return touchdown.

    The score is +2. A return touchdown stays +6 and is not counted here.
    """

    if is_dst_touchdown(play):
        return False
    blob = f"{_type_text(play)} {_body_text(play)}"
    if not _BLOCKED_KICK.search(blob):
        return False
    return not bool(_RETURN_TD_TEXT.search(blob))


def _is_desk_record(game: Mapping[str, Any]) -> bool:
    return "boxscore" not in game and "ts" in game and ("sp" in game or "pa" in game)


def _competitors(game: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    header = game.get("header") or {}
    if not isinstance(header, Mapping):
        return []
    competitions = header.get("competitions") or []
    if not competitions or not isinstance(competitions[0], Mapping):
        return []
    rows = competitions[0].get("competitors") or []
    return [row for row in rows if isinstance(row, Mapping)]


def _team_id_map(game: Mapping[str, Any]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for row in _competitors(game):
        team = row.get("team") or {}
        if not isinstance(team, Mapping):
            continue
        abbr = str(team.get("abbreviation") or "").strip().upper()
        team_id = str(team.get("id") or "").strip()
        if team_id and abbr:
            mapping[team_id] = abbr
    extra = game.get("team_ids") or {}
    if isinstance(extra, Mapping):
        for key, value in extra.items():
            token = str(value or "").strip().upper()
            if token:
                mapping[str(key)] = token
    return mapping


def _score_by_team(game: Mapping[str, Any]) -> dict[str, float]:
    scores: dict[str, float] = {}
    for row in _competitors(game):
        team = row.get("team") or {}
        if not isinstance(team, Mapping):
            continue
        abbr = str(team.get("abbreviation") or "").strip().upper()
        if abbr:
            scores[abbr] = _leading_number(row.get("score"))
    return scores


def _opponent_abbr(game: Mapping[str, Any], team: str) -> str:
    if _is_desk_record(game):
        return str(game.get("opp") or "").strip().upper()
    others = [abbr for abbr in _score_by_team(game) if abbr != team]
    return others[0] if others else ""


def _points_allowed(game: Mapping[str, Any], team: str, opponent: str) -> float:
    if _is_desk_record(game) and "pa" in game:
        return _leading_number(game.get("pa"))
    scores = _score_by_team(game)
    if opponent in scores:
        return scores[opponent]
    return _leading_number(game.get("pa"))


def _team_stat_map(game: Mapping[str, Any], abbr: str) -> dict[str, float]:
    if _is_desk_record(game):
        raw = (game.get("ts") or {}).get(abbr) or {}
        if not isinstance(raw, Mapping):
            return {}
        return {str(key): _leading_number(value) for key, value in raw.items()}
    box = game.get("boxscore") or {}
    if not isinstance(box, Mapping):
        return {}
    for side in box.get("teams") or []:
        if not isinstance(side, Mapping):
            continue
        team = side.get("team") or {}
        name = str(team.get("abbreviation") or "").strip().upper() if isinstance(team, Mapping) else ""
        if name != abbr:
            continue
        stats: dict[str, float] = {}
        for item in side.get("statistics") or []:
            if not isinstance(item, Mapping):
                continue
            key = str(item.get("name") or "")
            if not key:
                continue
            raw = item.get("displayValue")
            if raw is None:
                raw = item.get("value")
            stats[key] = _leading_number(raw)
        return stats
    return {}


def _sack_total(game: Mapping[str, Any], team: str) -> float:
    if _is_desk_record(game):
        side = (game.get("pl") or {}).get(team) or {}
        defensive = side.get("defensive") if isinstance(side, Mapping) else {}
        if isinstance(defensive, Mapping):
            return _leading_number(defensive.get("sacks"))
        return 0.0
    box = game.get("boxscore") or {}
    total = 0.0
    found = False
    if isinstance(box, Mapping):
        for group in box.get("players") or []:
            if not isinstance(group, Mapping):
                continue
            owner = group.get("team") or {}
            abbr = str(owner.get("abbreviation") or "").strip().upper() if isinstance(owner, Mapping) else ""
            if abbr != team:
                continue
            for stat in group.get("statistics") or []:
                if not isinstance(stat, Mapping) or str(stat.get("name") or "") != "defensive":
                    continue
                keys = [str(key) for key in (stat.get("keys") or [])]
                totals = list(stat.get("totals") or [])
                if "sacks" not in keys:
                    continue
                found = True
                index = keys.index("sacks")
                if index < len(totals):
                    total += _leading_number(totals[index])
    if found:
        return total
    return _team_stat_map(game, team).get("sacks", 0.0)


def _play_team(play: Mapping[str, Any]) -> str:
    team = play.get("team") or {}
    if isinstance(team, Mapping):
        return str(team.get("abbreviation") or "").strip().upper()
    return str(team or "").strip().upper()


def _scoring_plays(game: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    raw = game.get("sp") if _is_desk_record(game) else game.get("scoringPlays") or game.get("sp") or []
    return [play for play in raw if isinstance(play, Mapping)]


def _iter_plays(game: Mapping[str, Any]) -> Iterator[Mapping[str, Any]]:
    bag: list[Any] = []
    for key in ("plays", "scoringPlays", "sp"):
        bag.extend(game.get(key) or [])
    drives = game.get("drives") or {}
    if isinstance(drives, Mapping):
        for drive in drives.get("previous") or []:
            if isinstance(drive, Mapping):
                bag.extend(drive.get("plays") or [])
    seen: set[str] = set()
    for play in bag:
        if not isinstance(play, Mapping):
            continue
        play_id = str(play.get("id") or "")
        token = play_id or str(id(play))
        if token in seen:
            continue
        seen.add(token)
        yield play


def _defense_abbr(play: Mapping[str, Any], id_map: Mapping[str, str]) -> str:
    for part in play.get("teamParticipants") or []:
        if not isinstance(part, Mapping):
            continue
        if str(part.get("type") or "").strip().lower() != "defense":
            continue
        abbr = id_map.get(str(part.get("id") or "").strip(), "")
        if abbr:
            return abbr
    end = play.get("end") or {}
    if isinstance(end, Mapping):
        team = end.get("team") or {}
        if isinstance(team, Mapping):
            abbr = str(team.get("abbreviation") or "").strip().upper()
            if abbr:
                return abbr
            mapped = id_map.get(str(team.get("id") or "").strip(), "")
            if mapped:
                return mapped
    named = str(play.get("defense") or "").strip().upper()
    return named


def _event_counts(game: Mapping[str, Any], team: str) -> tuple[int, int, int]:
    touchdowns = 0
    safeties = 0
    for play in _scoring_plays(game):
        if _play_team(play) != team:
            continue
        if is_dst_touchdown(play):
            touchdowns += 1
        elif _SAFETY_TYPE.search(_type_text(play)):
            safeties += 1
    blocked = 0
    id_map = _team_id_map(game)
    for play in _iter_plays(game):
        if is_g1_blocked_kick(play) and _defense_abbr(play, id_map) == team:
            blocked += 1
    return touchdowns, safeties, blocked


def dst(game: Mapping[str, Any], team: str) -> tuple[float, str]:
    """Return FanDuel D/ST points and the arithmetic note for one team.

    ``game`` is an ESPN summary or a desk team record (``pa``, ``opp``, ``ts``,
    ``pl``, ``sp``, ``plays``). Touchdowns come from scoring plays only.
    A blocked kick that is not a return touchdown adds the G1 +2.
    """

    abbr = str(team or "").strip().upper()
    if not abbr:
        raise ValueError("dst team is required")
    opponent = _opponent_abbr(game, abbr)
    allowed = _points_allowed(game, abbr, opponent)
    opponent_stats = _team_stat_map(game, opponent)
    sacks = _sack_total(game, abbr)
    interceptions = opponent_stats.get("interceptions", 0.0)
    fumbles_lost = opponent_stats.get("fumblesLost", 0.0)
    touchdowns, safeties, blocked = _event_counts(game, abbr)
    allowed_points = fd_dst_points_allowed(allowed)
    points = (
        allowed_points
        + sacks * 1.0
        + interceptions * 2.0
        + fumbles_lost * 2.0
        + touchdowns * 6.0
        + safeties * 2.0
        + blocked * _DST_BLOCKED_KICK_POINTS
    )
    note = (
        f"PA{_count_text(allowed)}->{_count_text(allowed_points)}; "
        f"{_count_text(sacks)} sack; {_count_text(interceptions)} INT; "
        f"{_count_text(fumbles_lost)} oppFL; {_count_text(touchdowns)} DST TD; "
        f"{_count_text(safeties)} saf; {_count_text(blocked)} blkKick"
    )
    return points, note

