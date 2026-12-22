"""Team defense (DST/DEF) projection helpers.

Week 14 calibration (contest 137707, 149 lineups). These factors change the
projection inputs. They do not change FanDuel scoring weights in
``ceminidfs.models.scoring``. ``defense_multiplier`` in
``ceminidfs.models.defense`` is an offensive EPA factor. It is not this DST
fantasy projection.

Heavy chalk defenses scored under their rates: WSH 4.00 in 14 lineups, KC 3.00
in 14, LAR 1.00 in 13, CAR 3.00 in 13, NYG -2.00 in 10. IND, facing backup QB
Joe Milton III, scored 18.00 in 4 lineups. CHI@MIA had 20 mph wind and 31 mph
gusts. ATL@CLE had rain and gusts.

A backup quarterback shaves 3.0 from the opponent implied total and multiplies
event points by 1.18. Wind at or above 20 mph shaves 1.5. Gusts at or above
30 mph shave 0.5 more. Rain shaves 1.0. Weather multiplies event points by
1.06. Omitted flags keep the prior projection. Implied team total is already
an input.
"""

from __future__ import annotations

import math
from typing import Any, Mapping

import pandas as pd

from ceminidfs.models.scoring import fd_dst_points_allowed

LEAGUE_SACKS_PER_GAME = 2.4

# Vegas rows use the join token. A FanDuel salary row can say LAR, JAC, or WSH.
_VEGAS_TEAM_ALIASES = {
    "LAR": "LA",
    "JAC": "JAX",
    "WSH": "WAS",
}
LEAGUE_INTERCEPTIONS_PER_GAME = 0.85
LEAGUE_FUMBLE_RECOVERIES = 0.55
LEAGUE_DEF_TD = 0.12

# Spread of a team's actual points scored around its implied total. Measured
# from the repo's own PBP cache at 9.94 points across 544 team-games in the 2025
# season; rounded to 10.0 so the smoothed points-allowed term is stable while
# still reproducing the raw step rule as the deviation shrinks to zero.
DST_POINTS_ALLOWED_SD = 10.0

# Projection inputs only. FanDuel points-allowed tiers stay in scoring.py.
BACKUP_QB_TOTAL_SHAVE = 3.0
BACKUP_QB_EVENT_MULT = 1.18
# A big underdog defense faces a strong offense that scores more and risks
# less. Week 15 Miami (+13.5 at GB, GB implied 28.5) projected 5.53 and took
# 10% of the book, then scored 1.00. The penalty scales past both thresholds.
UNDERDOG_SPREAD_THRESHOLD = 7.0
UNDERDOG_SPREAD_SLOPE = 0.30
UNDERDOG_ITT_THRESHOLD = 26.0
UNDERDOG_ITT_SLOPE = 0.30
UNDERDOG_BASE_PENALTY = 0.75
UNDERDOG_EVENT_MULT = 0.90
WIND_START_MPH = 20.0
GUST_START_MPH = 30.0
WIND_TOTAL_SHAVE = 1.5
GUST_TOTAL_SHAVE = 0.5
RAIN_TOTAL_SHAVE = 1.0
WEATHER_EVENT_MULT = 1.06

# FanDuel points-allowed tiers as (upper bound of opponent points, DST points).
# The first tier covers every score at or below zero, matching the clamp inside
# ``fd_dst_points_allowed``.
_DST_POINTS_ALLOWED_TIERS: tuple[tuple[float, float], ...] = (
    (0.0, 10.0),
    (6.0, 7.0),
    (13.0, 4.0),
    (20.0, 1.0),
    (27.0, 0.0),
    (34.0, -1.0),
    (math.inf, -4.0),
)


def expected_dst_points_allowed(
    points_allowed: float,
    *,
    sd: float = DST_POINTS_ALLOWED_SD,
) -> float:
    """Return E[fd_dst_points_allowed(X)] for X ~ Normal(points_allowed, sd).

    The FanDuel points-allowed rule is a step function of the opponent's score,
    so evaluating it at the implied total alone collapses every defense onto a
    handful of tied values and washes out the cross-sectional signal. Taking the
    expectation over the opponent's scoring distribution restores a smooth term,
    stays monotone decreasing in the implied total, and reproduces the raw step
    rule as ``sd`` goes to zero.
    """

    mean = max(0.0, float(points_allowed))
    sigma = float(sd)
    if sigma <= 0.0:
        return fd_dst_points_allowed(mean)

    expectation = 0.0
    lower_cdf = 0.0
    for upper, value in _DST_POINTS_ALLOWED_TIERS:
        upper_cdf = 1.0 if math.isinf(upper) else _normal_cdf(upper, mean, sigma)
        expectation += value * max(0.0, upper_cdf - lower_cdf)
        lower_cdf = upper_cdf
    return expectation


def _normal_cdf(x: float, mean: float, sd: float) -> float:
    return 0.5 * (1.0 + math.erf((x - mean) / (sd * math.sqrt(2.0))))


def project_dst_fantasy_points(
    *,
    team: str,
    opponent: str,
    opponent_implied_total: float,
    opponent_pass_rate: float | None = None,
    defense_event_rates: Mapping[str, float] | None = None,
    opponent_backup_qb: bool = False,
    wind_mph: float | None = None,
    gust_mph: float | None = None,
    rain: bool = False,
    team_spread: float | None = None,
) -> tuple[float, float]:
    """Project FanDuel/DraftKings DST points from opponent scoring and event priors.

    ``defense_event_rates`` carries the defense's own trailing per-game event
    rates (sacks, interceptions, opponent fumbles recovered, defensive TDs). It
    gives the event term real team signal; when it is missing, the league
    constants stand in.

    ``opponent_backup_qb``, ``wind_mph``, ``gust_mph``, and ``rain`` adjust the
    implied total and the event term. They do not change FanDuel scoring
    weights. Omit them to keep the prior number.

    ``team_spread`` follows the betting convention: a positive number means the
    defense's team is the underdog. A spread at or above +7.0 or an opponent
    implied total at or above 26.0 applies a negative floor/median adjustment.
    """

    del team, opponent
    raw_implied = max(0.0, float(opponent_implied_total))
    implied = raw_implied
    event_mult = 1.0
    underdog_penalty = 0.0
    underdog = False
    if team_spread is not None:
        spread = float(team_spread)
        if spread >= UNDERDOG_SPREAD_THRESHOLD:
            underdog = True
            underdog_penalty += UNDERDOG_SPREAD_SLOPE * (spread - UNDERDOG_SPREAD_THRESHOLD)
    if raw_implied >= UNDERDOG_ITT_THRESHOLD:
        underdog = True
        underdog_penalty += UNDERDOG_ITT_SLOPE * (raw_implied - UNDERDOG_ITT_THRESHOLD)
    if underdog:
        underdog_penalty += UNDERDOG_BASE_PENALTY
        event_mult *= UNDERDOG_EVENT_MULT
    if opponent_backup_qb:
        implied = max(0.0, implied - BACKUP_QB_TOTAL_SHAVE)
        event_mult *= BACKUP_QB_EVENT_MULT
    weather = False
    if wind_mph is not None and float(wind_mph) >= WIND_START_MPH:
        implied = max(0.0, implied - WIND_TOTAL_SHAVE)
        weather = True
    if gust_mph is not None and float(gust_mph) >= GUST_START_MPH:
        implied = max(0.0, implied - GUST_TOTAL_SHAVE)
        weather = True
    if rain:
        implied = max(0.0, implied - RAIN_TOTAL_SHAVE)
        weather = True
    if weather:
        event_mult *= WEATHER_EVENT_MULT
    pass_rate = 0.565 if opponent_pass_rate is None else float(opponent_pass_rate)
    pass_rate = max(0.35, min(0.75, pass_rate))

    pa_points = expected_dst_points_allowed(implied)
    rates = defense_event_rates or {}
    sacks = float(rates.get("sacks", LEAGUE_SACKS_PER_GAME))
    interceptions = float(rates.get("interceptions", LEAGUE_INTERCEPTIONS_PER_GAME))
    recoveries = float(rates.get("fumbles_recovered", LEAGUE_FUMBLE_RECOVERIES))
    def_tds = float(rates.get("def_tds", LEAGUE_DEF_TD))
    event_points = sacks * 1.0 + interceptions * 2.0 + recoveries * 2.0 + def_tds * 6.0
    # Pass-heavy offenses create slightly more sack/INT opportunity.
    event_points *= 0.95 + (0.1 * pass_rate)
    event_points *= event_mult

    fd = pa_points + event_points - underdog_penalty
    dk = fd  # event + PA tiers align closely enough for v1
    return max(0.0, fd), max(0.0, dk)


def implied_total_for_team(vegas: pd.DataFrame, team: str) -> float | None:
    """Look up a team's implied total from enriched schedule/vegas rows."""

    if vegas.empty:
        return None
    team = str(team).strip().upper()
    for _, row in vegas.iterrows():
        home = str(row.get("home_team", "")).strip().upper()
        away = str(row.get("away_team", "")).strip().upper()
        if team == home:
            value = row.get("home_implied_total", row.get("home_total"))
            return _to_float(value)
        if team == away:
            value = row.get("away_implied_total", row.get("away_total"))
            return _to_float(value)
    return None


def team_spread_for(vegas: pd.DataFrame, team: str) -> float | None:
    """Return a team's spread from a vegas frame. Positive means underdog."""

    if vegas.empty:
        return None
    token = str(team or "").strip().upper()
    for _, row in vegas.iterrows():
        home = str(row.get("home_team", "") or "").strip().upper()
        away = str(row.get("away_team", "") or "").strip().upper()
        spread = row.get("spread")
        if spread is None or spread == "":
            spread = row.get("spread_line")
        try:
            value = float(spread)
        except (TypeError, ValueError):
            continue
        if token == home:
            return value
        if token == away:
            return -value
    return None


def opponent_for_team(vegas: pd.DataFrame, team: str) -> str:
    team = str(team).strip().upper()
    for _, row in vegas.iterrows():
        home = str(row.get("home_team", "")).strip().upper()
        away = str(row.get("away_team", "")).strip().upper()
        if team == home:
            return away
        if team == away:
            return home
    return ""


def _environment_for_dst_row(
    row: Mapping[str, Any],
    vegas: pd.DataFrame,
    team: str,
    opponent: str,
) -> tuple[bool, float | None, float | None, bool]:
    """Return backup-QB and weather flags for one defense.

    A value on the player row wins. A blank cell uses the vegas game row.
    """

    backup, wind, gust, rain = _row_environment(row)
    vegas_backup, vegas_wind, vegas_gust, vegas_rain = _vegas_environment(
        vegas, team, opponent
    )
    if "opponent_backup_qb" not in row:
        backup = vegas_backup
    if "wind_mph" not in row:
        wind = vegas_wind
    if "gust_mph" not in row:
        gust = vegas_gust
    if "rain" not in row:
        rain = vegas_rain
    return backup, wind, gust, rain


def apply_dst_projections(
    rows: list[dict[str, Any]],
    vegas: pd.DataFrame,
    *,
    config: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Fill DST/DEF rows with model projections when vegas context is available."""

    cfg = dict(config or {}).get("dst", {})
    if not isinstance(cfg, Mapping):
        cfg = {}

    output: list[dict[str, Any]] = []
    for row in rows:
        mapped = dict(row)
        if not _is_dst_row(mapped):
            output.append(mapped)
            continue

        team = _vegas_team(mapped.get("team") or "")
        raw_opponent = str(mapped.get("opp") or mapped.get("opponent") or "").strip()
        opponent = _vegas_team(raw_opponent) if raw_opponent else opponent_for_team(vegas, team)
        implied = implied_total_for_team(vegas, opponent) if opponent else None
        if implied is None:
            mapped["projection_source"] = mapped.get("projection_source") or "dst_fppg_fallback"
            output.append(mapped)
            continue

        environment = _environment_for_dst_row(mapped, vegas, team, opponent)
        fd, dk = project_dst_fantasy_points(
            team=team,
            opponent=opponent,
            opponent_implied_total=implied,
            opponent_backup_qb=environment[0],
            wind_mph=environment[1],
            gust_mph=environment[2],
            rain=environment[3],
            team_spread=team_spread_for(vegas, team),
        )
        mapped["fd_projection"] = fd
        mapped["dk_projection"] = dk
        mapped["projection_source"] = "dst_model"
        if opponent:
            mapped.setdefault("opp", opponent)
        output.append(mapped)

    return output


def _vegas_team(team: Any) -> str:
    """Return the vegas join token for one club.

    This map folds a FanDuel token into the vegas token. It does not fold
    the vegas token back into a FanDuel export token.
    """

    token = str(team or "").strip().upper()
    return _VEGAS_TEAM_ALIASES.get(token, token)


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().casefold() in {"1", "true", "yes", "y", "rain"}


def _optional_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _row_environment(row: Mapping[str, Any]) -> tuple[bool, float | None, float | None, bool]:
    """Return backup-QB, wind, gust, and rain flags stored on one DST row."""

    return (
        _truthy(row.get("opponent_backup_qb")),
        _optional_float(row.get("wind_mph")),
        _optional_float(row.get("gust_mph")),
        _truthy(row.get("rain")),
    )


def _vegas_environment(
    vegas: pd.DataFrame,
    team: str,
    opponent: str,
) -> tuple[bool, float | None, float | None, bool]:
    """Return game weather and whether the opponent quarterback is a backup.

    Missing columns keep the prior projection. ``backup_qb_team`` names the
    club whose quarterback is the backup. The defense that faces that club
    gets the backup boost.
    """

    if vegas.empty:
        return False, None, None, False
    team = str(team).strip().upper()
    opponent = str(opponent).strip().upper()
    for _, row in vegas.iterrows():
        home = str(row.get("home_team", "") or "").strip().upper()
        away = str(row.get("away_team", "") or "").strip().upper()
        if team not in {home, away}:
            continue
        backup = str(row.get("backup_qb_team", "") or "").strip().upper()
        return (
            bool(opponent) and backup == opponent,
            _optional_float(row.get("wind_mph")),
            _optional_float(row.get("gust_mph")),
            _truthy(row.get("rain")),
        )
    return False, None, None, False


def _is_dst_row(row: Mapping[str, Any]) -> bool:
    for key in ("fd_position", "dk_position", "position"):
        value = str(row.get(key, "")).strip().upper()
        if value in {"DEF", "DST", "D"}:
            return True
    return False


def _to_float(value: Any) -> float | None:
    coerced = pd.to_numeric(pd.Series([value]), errors="coerce").iloc[0]
    if pd.isna(coerced):
        return None
    return float(coerced)


def teams_on_slate(vegas: pd.DataFrame) -> list[str]:
    """Return sorted home/away teams present on a weekly vegas frame."""

    if vegas.empty:
        return []
    teams: set[str] = set()
    for _, row in vegas.iterrows():
        home = str(row.get("home_team", "") or "").strip().upper()
        away = str(row.get("away_team", "") or "").strip().upper()
        if home:
            teams.add(home)
        if away:
            teams.add(away)
    return sorted(teams)


def build_week_dst_projections(
    vegas: pd.DataFrame,
    volume_df: pd.DataFrame,
    *,
    season: int,
    week: int,
    config: Mapping[str, Any] | None = None,
    pbp: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """Return one DST projection row per team on the weekly slate.

    ``pbp`` is the walk-forward play-by-play history. When supplied, each defense
    is scored from its own trailing event rates; otherwise the league constants
    are used.
    """

    _ = config
    columns = [
        "season",
        "week",
        "team",
        "opponent",
        "player_id",
        "player_name",
        "position",
        "fd_projection",
        "dk_projection",
    ]
    if vegas.empty:
        return pd.DataFrame(columns=columns)

    pass_rate_by_team: dict[str, float] = {}
    if not volume_df.empty and {"team", "pass_attempts", "rush_attempts"}.issubset(
        volume_df.columns
    ):
        scoped = volume_df.loc[
            (pd.to_numeric(volume_df.get("season", season), errors="coerce") == season)
            & (pd.to_numeric(volume_df.get("week", week), errors="coerce") == week)
        ]
        for _, row in scoped.iterrows():
            team = str(row.get("team", "") or "").strip().upper()
            passes = float(row.get("pass_attempts", 0.0) or 0.0)
            rushes = float(row.get("rush_attempts", 0.0) or 0.0)
            plays = passes + rushes
            if team and plays > 0:
                pass_rate_by_team[team] = passes / plays

    slate_teams = teams_on_slate(vegas)
    defense_rates_by_team: dict[str, dict[str, float]] = {}
    if pbp is not None and not pbp.empty:
        for team in slate_teams:
            rates = _defense_trailing_event_rates(pbp, team, season=season, week=week)
            if rates is not None:
                defense_rates_by_team[team] = rates

    rows: list[dict[str, Any]] = []
    for team in slate_teams:
        opponent = opponent_for_team(vegas, team)
        implied = implied_total_for_team(vegas, opponent) if opponent else None
        if implied is None:
            continue
        backup_qb, wind_mph, gust_mph, rain = _vegas_environment(vegas, team, opponent)
        fd, dk = project_dst_fantasy_points(
            team=team,
            opponent=opponent,
            opponent_implied_total=implied,
            opponent_pass_rate=pass_rate_by_team.get(opponent),
            defense_event_rates=defense_rates_by_team.get(team),
            opponent_backup_qb=backup_qb,
            wind_mph=wind_mph,
            gust_mph=gust_mph,
            rain=rain,
        )
        rows.append(
            {
                "season": season,
                "week": week,
                "team": team,
                "opponent": opponent,
                "player_id": f"dst_{team.lower()}",
                "player_name": f"{team} DST",
                "position": "DST",
                "fd_projection": fd,
                "dk_projection": dk,
            }
        )
    return pd.DataFrame(rows, columns=columns)


def actual_dst_fantasy_points(
    pbp: pd.DataFrame,
    season: int,
    week: int,
    vegas: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """Aggregate realized FanDuel DST points for teams on the weekly slate."""

    columns = ["player_id", "player_name", "team", "position", "fd_actual", "dk_actual"]
    if pbp.empty or "week" not in pbp.columns:
        return pd.DataFrame(columns=columns)

    week_pbp = pbp.loc[pd.to_numeric(pbp["week"], errors="coerce") == week].copy()
    if "season" in week_pbp.columns:
        week_pbp = week_pbp.loc[
            pd.to_numeric(week_pbp["season"], errors="coerce").fillna(season) == season
        ]
    if week_pbp.empty:
        return pd.DataFrame(columns=columns)

    teams = (
        teams_on_slate(vegas)
        if vegas is not None and not vegas.empty
        else _teams_from_pbp(week_pbp)
    )
    if not teams:
        return pd.DataFrame(columns=columns)

    game_scores = _game_scores(week_pbp)
    rows: list[dict[str, Any]] = []
    for team in teams:
        opponent = opponent_for_team(vegas, team) if vegas is not None else ""
        points_allowed = _points_allowed_for_team(team, opponent, game_scores)
        events = _defensive_events(week_pbp, team)
        fd = fd_dst_points_allowed(points_allowed) + _dst_event_points(events)
        rows.append(
            {
                "player_id": f"dst_{team.lower()}",
                "player_name": f"{team} DST",
                "team": team,
                "position": "DST",
                "fd_actual": max(0.0, fd),
                "dk_actual": max(0.0, fd),
            }
        )
    return pd.DataFrame(rows, columns=columns)


def _teams_from_pbp(pbp: pd.DataFrame) -> list[str]:
    teams: set[str] = set()
    for column in ("home_team", "away_team", "posteam", "defteam"):
        if column in pbp.columns:
            teams.update(
                str(value).strip().upper() for value in pbp[column].dropna() if str(value).strip()
            )
    return sorted(team for team in teams if team and team != "NAN")


def _game_scores(pbp: pd.DataFrame) -> dict[str, dict[str, Any]]:
    if "game_id" not in pbp.columns:
        return {}
    scores: dict[str, dict[str, Any]] = {}
    grouped = pbp.groupby("game_id", dropna=False)
    for game_id, frame in grouped:
        home = str(frame.get("home_team", pd.Series([""])).iloc[0] or "").strip().upper()
        away = str(frame.get("away_team", pd.Series([""])).iloc[0] or "").strip().upper()
        home_score = _max_numeric(frame, ("total_home_score", "home_score", "score_home"))
        away_score = _max_numeric(frame, ("total_away_score", "away_score", "score_away"))
        scores[str(game_id)] = {
            "home_team": home,
            "away_team": away,
            "home_score": home_score,
            "away_score": away_score,
        }
    return scores


def _points_allowed_for_team(
    team: str,
    opponent: str,
    game_scores: Mapping[str, Mapping[str, Any]],
) -> float:
    team = team.strip().upper()
    opponent = opponent.strip().upper()
    for payload in game_scores.values():
        home = str(payload.get("home_team", "") or "").strip().upper()
        away = str(payload.get("away_team", "") or "").strip().upper()
        if team == home and (not opponent or opponent == away):
            return float(payload.get("away_score", 0.0) or 0.0)
        if team == away and (not opponent or opponent == home):
            return float(payload.get("home_score", 0.0) or 0.0)
    return 0.0


def _defense_trailing_event_rates(
    pbp: pd.DataFrame,
    team: str,
    *,
    season: int,
    week: int,
) -> dict[str, float] | None:
    """Return one defense's own per-game event rates from weeks before ``week``.

    Walk-forward only: current-season weeks at or after ``week`` are dropped, so
    the projection never sees the game it is predicting. A defense with no prior
    games returns ``None`` and the caller falls back to the league constants.
    """

    if pbp is None or pbp.empty:
        return None
    history = _pbp_before_week(pbp, season, week)
    if history.empty:
        return None
    defense = _defense_frame(history, team)
    if defense.empty:
        return None
    games = _defense_games(defense)
    if games <= 0:
        return None
    events = _defensive_events(history, team)
    return {key: value / games for key, value in events.items()}


def _pbp_before_week(pbp: pd.DataFrame, season: int, week: int) -> pd.DataFrame:
    """Keep prior games only, leaving prior-season history intact."""

    if "week" not in pbp.columns:
        return pbp
    week_num = pd.to_numeric(pbp["week"], errors="coerce")
    if "season" in pbp.columns:
        season_num = pd.to_numeric(pbp["season"], errors="coerce").fillna(season)
        current = season_num == season
        return pbp.loc[~current | (week_num < week)]
    return pbp.loc[week_num < week]


def _defense_frame(pbp: pd.DataFrame, team: str) -> pd.DataFrame:
    if pbp.empty or "defteam" not in pbp.columns:
        return pbp.iloc[0:0]
    return pbp.loc[pbp["defteam"].astype(str).str.upper().eq(str(team).strip().upper())]


def _defense_games(defense: pd.DataFrame) -> int:
    if "game_id" in defense.columns:
        ids = defense["game_id"].dropna().astype(str).str.strip()
        unique = ids.loc[ids.ne("") & ids.ne("nan")].nunique()
        if unique > 0:
            return int(unique)
    if "week" in defense.columns:
        weeks = pd.to_numeric(defense["week"], errors="coerce").dropna()
        if not weeks.empty:
            return int(weeks.nunique())
    return 1 if len(defense) > 0 else 0


def _defensive_events(pbp: pd.DataFrame, team: str) -> dict[str, float]:
    defense = _defense_frame(pbp, team)
    if defense.empty:
        return {
            "sacks": 0.0,
            "interceptions": 0.0,
            "fumbles_recovered": 0.0,
            "def_tds": 0.0,
            "safeties": 0.0,
        }
    return {
        "sacks": _sum_flag(defense, ("sack",)),
        "interceptions": _sum_flag(defense, ("interception",)),
        "fumbles_recovered": _sum_fumble_recoveries(defense, team),
        "def_tds": _sum_def_touchdowns(defense),
        "safeties": _sum_flag(defense, ("safety",)),
    }


def _dst_event_points(events: Mapping[str, float]) -> float:
    return (
        float(events.get("sacks", 0.0)) * 1.0
        + float(events.get("interceptions", 0.0)) * 2.0
        + float(events.get("fumbles_recovered", 0.0)) * 2.0
        + float(events.get("def_tds", 0.0)) * 6.0
        + float(events.get("safeties", 0.0)) * 2.0
    )


def _sum_flag(frame: pd.DataFrame, columns: tuple[str, ...]) -> float:
    total = 0.0
    for column in columns:
        if column not in frame.columns:
            continue
        total += float(pd.to_numeric(frame[column], errors="coerce").fillna(0).astype(bool).sum())
    return total


def _sum_fumble_recoveries(frame: pd.DataFrame, team: str) -> float:
    team = team.strip().upper()
    for column in ("fumble_recovery_1_team", "fumble_recovery_2_team"):
        if column in frame.columns:
            return float(frame[column].astype(str).str.upper().eq(team).sum())
    if "fumble_lost" in frame.columns:
        return float(pd.to_numeric(frame["fumble_lost"], errors="coerce").fillna(0).sum())
    return 0.0


def _sum_def_touchdowns(frame: pd.DataFrame) -> float:
    if "touchdown" not in frame.columns:
        return 0.0
    mask = pd.to_numeric(frame["touchdown"], errors="coerce").fillna(0).astype(bool)
    if "return_touchdown" in frame.columns:
        mask &= pd.to_numeric(frame["return_touchdown"], errors="coerce").fillna(0).astype(bool)
    return float(mask.sum())


def _max_numeric(frame: pd.DataFrame, columns: tuple[str, ...]) -> float:
    for column in columns:
        if column in frame.columns:
            value = pd.to_numeric(frame[column], errors="coerce").max()
            if pd.notna(value):
                return float(value)
    return 0.0
