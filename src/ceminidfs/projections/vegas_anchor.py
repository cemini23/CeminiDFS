"""Vegas prop-anchored FanDuel projection engine.

The engine turns Odds API full-game player props into expected FanDuel points,
then blends them with the DIY stat model:

* A devigged two-way Over/Under market becomes a mean. Yardage and reception
  markets use a Normal mapping with a per-stat sigma. Pass and interception
  touchdowns use a Poisson mapping so half-integer lines stay well behaved.
* The anytime-touchdown market uses the devigged Yes probability directly as
  expected touchdowns. Two-way player markets in the same game give the game
  overround used to remove the one-sided vig.
* The final projection is ``w * proj_vegas + (1 - w) * proj_diy`` with the DIY
  part clamped to ``+/- diy_adjustment_cap`` of the Vegas baseline. A broken
  DIY feature cannot zero a chalk starter or inflate a large-underdog defense.
* Players with no volume prop line get a strict depth ceiling under the
  starter baseline for their team and position. An explicit late-scratch
  redistribution rule can lift a replacement starter after a teammate is OUT.

FanDuel classic scoring weights are 0.04 per pass yard, 4 per pass touchdown,
-1 per interception, 0.1 per rushing or receiving yard, 0.5 per reception, and
6 per touchdown.
"""

from __future__ import annotations

import json
import math
import re
from collections import defaultdict
from pathlib import Path
from statistics import NormalDist
from typing import Any, Iterable, Mapping

import pandas as pd

from ceminidfs.data.stadiums import normalize_team_abbr
from ceminidfs.models.dst import project_dst_fantasy_points

FD_SCORING: dict[str, float] = {
    "pass_yds": 0.04,
    "pass_tds": 4.0,
    "pass_int": -1.0,
    "rush_yds": 0.1,
    "rec_yds": 0.1,
    "receptions": 0.5,
    "anytime_td": 6.0,
}

PROP_MARKETS: dict[str, str] = {
    "player_pass_yds": "pass_yds",
    "player_pass_tds": "pass_tds",
    "player_pass_interceptions": "pass_int",
    "player_rush_yds": "rush_yds",
    "player_receptions": "receptions",
    "player_reception_yds": "rec_yds",
    "player_anytime_td": "anytime_td",
}

VOLUME_STATS = ("pass_yds", "pass_tds", "pass_int", "rush_yds", "receptions", "rec_yds")
COUNT_STATS = frozenset({"pass_tds", "pass_int"})

DEFAULT_STAT_SIGMA: dict[str, float] = {
    "pass_yds": 62.0,
    "rush_yds": 22.0,
    "rec_yds": 24.0,
    "receptions": 1.8,
}

DEFAULT_VEGAS_ANCHOR_CONFIG: dict[str, Any] = {
    "enabled": False,
    "props_path": None,
    "environment_path": None,
    "blend_vegas_weight": 0.80,
    "diy_adjustment_cap": 0.15,
    "no_prop_ceiling_factor": 0.50,
    "no_prop_depth_discount": 0.80,
    "stat_sigma": dict(DEFAULT_STAT_SIGMA),
    "late_scratch_redistribution": [],
    "out_players": [],
}

TEAM_NAME_TO_ABBR: dict[str, str] = {
    "arizona cardinals": "ARI",
    "atlanta falcons": "ATL",
    "baltimore ravens": "BAL",
    "buffalo bills": "BUF",
    "carolina panthers": "CAR",
    "chicago bears": "CHI",
    "cincinnati bengals": "CIN",
    "cleveland browns": "CLE",
    "dallas cowboys": "DAL",
    "denver broncos": "DEN",
    "detroit lions": "DET",
    "green bay packers": "GB",
    "houston texans": "HOU",
    "indianapolis colts": "IND",
    "jacksonville jaguars": "JAX",
    "kansas city chiefs": "KC",
    "las vegas raiders": "LV",
    "los angeles chargers": "LAC",
    "los angeles rams": "LAR",
    "miami dolphins": "MIA",
    "minnesota vikings": "MIN",
    "new england patriots": "NE",
    "new orleans saints": "NO",
    "new york giants": "NYG",
    "new york jets": "NYJ",
    "philadelphia eagles": "PHI",
    "pittsburgh steelers": "PIT",
    "san francisco 49ers": "SF",
    "seattle seahawks": "SEA",
    "tampa bay buccaneers": "TB",
    "tennessee titans": "TEN",
    "washington commanders": "WAS",
}

POSITION_ITT_SHARE: dict[str, float] = {
    "QB": 0.55,
    "RB": 0.28,
    "WR": 0.22,
    "TE": 0.14,
}

_NAME_SUFFIXES = frozenset({"jr", "sr", "ii", "iii", "iv", "v"})
_NORMAL = NormalDist()


def american_odds_to_prob(price: float | str) -> float:
    """Return the raw implied probability for an American moneyline price."""

    value = float(price)
    if value == 0:
        return 0.0
    if value < 0:
        return (-value) / ((-value) + 100.0)
    return 100.0 / (value + 100.0)


def devig_two_way(over_price: float | str, under_price: float | str) -> float:
    """Return the no-vig probability of the Over side."""

    over = american_odds_to_prob(over_price)
    under = american_odds_to_prob(under_price)
    total = over + under
    if total <= 0.0:
        return 0.5
    return over / total


def _poisson_survival(lam: float, k: int) -> float:
    """Return P(Poisson(lam) >= k)."""

    if k <= 0:
        return 1.0
    cdf = 0.0
    term = math.exp(-lam)
    for i in range(k):
        if i > 0:
            term *= lam / i
        cdf += term
    return max(0.0, min(1.0, 1.0 - cdf))


def poisson_mean_from_prob(line: float, p_over: float) -> float:
    """Return the Poisson mean whose survival probability at the line is p_over.

    A half-integer line k+0.5 means ``P(X >= k+1) = p_over``.
    """

    k = int(math.floor(float(line))) + 1
    p = max(0.001, min(0.999, float(p_over)))
    lo, hi = 0.001, 20.0
    if _poisson_survival(lo, k) >= p:
        return lo
    if _poisson_survival(hi, k) < p:
        return hi
    for _ in range(80):
        mid = 0.5 * (lo + hi)
        if _poisson_survival(mid, k) < p:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def normal_mean_from_prob(line: float, p_over: float, sigma: float) -> float:
    """Return the Normal mean whose P(X > line) equals p_over. Floored at 0."""

    p = max(0.02, min(0.98, float(p_over)))
    z = _NORMAL.inv_cdf(p)
    mean = float(line) + float(sigma) * z
    return max(0.0, mean)


def normalize_player_name(name: Any) -> str:
    """Fold a player name for prop-to-roster matching."""

    text = str(name or "").lower().replace(".", "").replace("'", "").replace("-", " ")
    tokens = [
        token
        for token in re.split(r"\s+", text)
        if token and token not in _NAME_SUFFIXES
    ]
    return " ".join(tokens)


def canonical_team(value: Any) -> str:
    """Return the salary-file team token. Folds LA to LAR, JAC to JAX, WSH to WAS."""

    raw = str(value or "").strip()
    if not raw:
        return ""
    lowered = raw.lower()
    if lowered in TEAM_NAME_TO_ABBR:
        return TEAM_NAME_TO_ABBR[lowered]
    return normalize_team_abbr(raw.upper())


def _select_bookmaker(bookmakers: Iterable[Mapping[str, Any]], preferred: str | None) -> Any:
    books = list(bookmakers)
    if not books:
        return None
    if preferred:
        for book in books:
            if str(book.get("key")) == preferred:
                return book
    return books[0]


def _main_line(entries: list[tuple[float, float, Any, Any]]) -> tuple[float, float, Any, Any]:
    """Pick the most balanced Over/Under line when a market posts alternates."""

    return min(entries, key=lambda item: (abs(item[1] - 0.5), item[0]))


def load_odds_api_props(
    path: str | Path,
    *,
    bookmaker: str | None = "hardrockbet_fl",
    sigmas: Mapping[str, float] | None = None,
    default_overround: float = 1.07,
) -> pd.DataFrame:
    """Parse an Odds API player-prop JSON file into tidy player rows.

    Columns: ``player_name``, ``player_key``, ``stat_type``, ``line``,
    ``p_over`` (devigged; for anytime TD the fair Yes probability),
    ``mean`` (expected stat), ``over_price``, ``under_price``, ``away_team``,
    ``home_team``, ``game``.

    A wide CSV with one ``player_*`` column per market is accepted when the JSON
    loader does not apply.
    """

    source = Path(path)
    sigmas = {**DEFAULT_STAT_SIGMA, **dict(sigmas or {})}
    if source.suffix.lower() == ".json":
        payload = json.loads(source.read_text(encoding="utf-8"))
        games = payload.get("odds") or []
    else:
        return load_props_csv(source, sigmas=sigmas)

    rows: list[dict[str, Any]] = []
    for game in games:
        if not isinstance(game, Mapping):
            continue
        away = canonical_team(game.get("away_team"))
        home = canonical_team(game.get("home_team"))
        book = _select_bookmaker(game.get("bookmakers") or [], bookmaker)
        if book is None:
            continue
        markets = {
            str(market.get("key")): market
            for market in (book.get("markets") or [])
            if isinstance(market, Mapping)
        }

        overrounds: list[float] = []
        per_player: dict[str, dict[str, list[tuple[float, float, Any, Any]]]] = defaultdict(
            lambda: defaultdict(list)
        )
        td_market: Mapping[str, Any] | None = None
        for market_key, stat_type in PROP_MARKETS.items():
            market = markets.get(market_key)
            if market is None:
                continue
            if stat_type == "anytime_td":
                td_market = market
                continue
            grouped: dict[tuple[str, float], dict[str, Any]] = defaultdict(dict)
            for outcome in market.get("outcomes") or []:
                side = str(outcome.get("name") or "").strip()
                if side not in {"Over", "Under"}:
                    continue
                point = outcome.get("point")
                if point is None:
                    continue
                key = (str(outcome.get("description") or "").strip(), float(point))
                grouped[key][side] = outcome.get("price")
            for (player, point), sides in grouped.items():
                if "Over" not in sides or "Under" not in sides or not player:
                    continue
                over_p = american_odds_to_prob(sides["Over"])
                under_p = american_odds_to_prob(sides["Under"])
                total = over_p + under_p
                overrounds.append(total)
                p_over = over_p / total if total > 0 else 0.5
                per_player[player][stat_type].append(
                    (point, p_over, sides["Over"], sides["Under"])
                )

        game_overround = (
            sum(overrounds) / len(overrounds) if overrounds else float(default_overround)
        )
        game_overround = max(1.0, game_overround)

        for player, stats in per_player.items():
            for stat_type, entries in stats.items():
                line, p_over, over_price, under_price = _main_line(entries)
                if stat_type in COUNT_STATS:
                    mean = poisson_mean_from_prob(line, p_over)
                else:
                    mean = normal_mean_from_prob(line, p_over, sigmas[stat_type])
                rows.append(
                    {
                        "player_name": player,
                        "player_key": normalize_player_name(player),
                        "stat_type": stat_type,
                        "line": line,
                        "p_over": p_over,
                        "mean": mean,
                        "over_price": over_price,
                        "under_price": under_price,
                        "away_team": away,
                        "home_team": home,
                        "game": f"{away}@{home}",
                    }
                )

        if td_market is not None:
            for outcome in td_market.get("outcomes") or []:
                if str(outcome.get("name") or "").strip() != "Yes":
                    continue
                player = str(outcome.get("description") or "").strip()
                price = outcome.get("price")
                if not player or price is None:
                    continue
                raw = american_odds_to_prob(price)
                fair = min(0.95, raw / game_overround)
                rows.append(
                    {
                        "player_name": player,
                        "player_key": normalize_player_name(player),
                        "stat_type": "anytime_td",
                        "line": float("nan"),
                        "p_over": fair,
                        "mean": fair,
                        "over_price": price,
                        "under_price": None,
                        "away_team": away,
                        "home_team": home,
                        "game": f"{away}@{home}",
                    }
                )

    columns = [
        "player_name",
        "player_key",
        "stat_type",
        "line",
        "p_over",
        "mean",
        "over_price",
        "under_price",
        "away_team",
        "home_team",
        "game",
    ]
    return pd.DataFrame(rows, columns=columns)


def load_props_csv(path: str | Path, *, sigmas: Mapping[str, float] | None = None) -> pd.DataFrame:
    """Load a tidy prop CSV. Columns: player_name, stat_type, line, over_price, under_price.

    An optional ``anytime_td_prob`` column supplies the fair Yes probability.
    """

    frame = pd.read_csv(Path(path))
    sigmas = {**DEFAULT_STAT_SIGMA, **dict(sigmas or {})}
    lowered = {str(column).strip().lower(): column for column in frame.columns}
    rows: list[dict[str, Any]] = []
    for raw in frame.to_dict(orient="records"):
        name = str(
            raw.get(lowered.get("player_name") or lowered.get("name") or lowered.get("player") or "")
            or ""
        ).strip()
        stat_type = str(raw.get(lowered.get("stat_type") or lowered.get("stat") or "") or "").strip()
        if not name or stat_type not in {"pass_yds", "pass_tds", "pass_int", "rush_yds", "receptions", "rec_yds", "anytime_td"}:
            continue
        line = _to_float(raw.get(lowered.get("line")))
        over_price = raw.get(lowered.get("over_price") or lowered.get("over"))
        under_price = raw.get(lowered.get("under_price") or lowered.get("under"))
        prob = None
        if stat_type == "anytime_td":
            prob = _to_float(
                raw.get(lowered.get("anytime_td_prob") or lowered.get("prob") or lowered.get("p_over"))
            )
            if prob is None and over_price not in (None, ""):
                prob = american_odds_to_prob(over_price)
            if prob is None:
                continue
            mean = prob
            line = float("nan")
            p_over = prob
        else:
            if line is None or over_price in (None, "") or under_price in (None, ""):
                continue
            p_over = devig_two_way(over_price, under_price)
            mean = (
                poisson_mean_from_prob(line, p_over)
                if stat_type in COUNT_STATS
                else normal_mean_from_prob(line, p_over, sigmas[stat_type])
            )
        rows.append(
            {
                "player_name": name,
                "player_key": normalize_player_name(name),
                "stat_type": stat_type,
                "line": line,
                "p_over": p_over,
                "mean": mean,
                "over_price": over_price,
                "under_price": under_price,
                "away_team": canonical_team(
                    raw.get(lowered.get("away_team") or lowered.get("team") or "")
                ),
                "home_team": canonical_team(
                    raw.get(lowered.get("home_team") or lowered.get("opponent") or "")
                ),
                "game": str(raw.get(lowered.get("game") or "") or ""),
            }
        )
    return pd.DataFrame(
        rows,
        columns=[
            "player_name",
            "player_key",
            "stat_type",
            "line",
            "p_over",
            "mean",
            "over_price",
            "under_price",
            "away_team",
            "home_team",
            "game",
        ],
    )


def load_team_environment(source: str | Path | pd.DataFrame) -> pd.DataFrame:
    """Return one row per team with ``team, opp, spread, implied_total, total``.

    ``spread`` follows the betting convention used in this repo: a positive
    number means the team is the underdog. Two input layouts are accepted:

    * ``team, opp, spread, implied_total, over_under`` (the environment export).
    * ``away_team, home_team, spread, total`` where ``spread`` is the home
      team's betting line (negative when the home team is favored).
    """

    frame = source.copy() if isinstance(source, pd.DataFrame) else pd.read_csv(Path(source))
    lowered = {str(column).strip().lower(): column for column in frame.columns}
    columns: list[str] = []
    if {"team", "opp", "implied_total"}.issubset(lowered):
        team_col = lowered["team"]
        opp_col = lowered["opp"]
        spread_col = lowered.get("spread") or lowered.get("spread_line")
        total_col = lowered.get("over_under") or lowered.get("total") or lowered.get("total_line")
        for _, row in frame.iterrows():
            team = canonical_team(row.get(team_col))
            opp = canonical_team(row.get(opp_col))
            if not team or not opp:
                continue
            spread = _to_float(row.get(spread_col)) if spread_col else None
            total = _to_float(row.get(total_col)) if total_col else None
            implied = _to_float(row.get(lowered["implied_total"]))
            columns.append(
                {
                    "team": team,
                    "opp": opp,
                    "spread": spread if spread is not None else 0.0,
                    "implied_total": implied if implied is not None else 0.0,
                    "total": total if total is not None else 0.0,
                    "game": "@".join(sorted((team, opp))),
                }
            )
    elif {"away_team", "home_team"}.issubset(lowered) and (
        "spread" in lowered or "spread_line" in lowered
    ):
        away_col = lowered["away_team"]
        home_col = lowered["home_team"]
        spread_col = lowered.get("spread") or lowered.get("spread_line")
        total_col = lowered.get("total") or lowered.get("total_line")
        for _, row in frame.iterrows():
            away = canonical_team(row.get(away_col))
            home = canonical_team(row.get(home_col))
            if not away or not home:
                continue
            raw_spread = _to_float(row.get(spread_col)) if spread_col else None
            if raw_spread is None:
                continue
            # ``spread_line`` (nflverse) is positive when home is favored;
            # the plain ``spread`` column is the home team's betting line.
            if spread_col and str(spread_col).strip().lower() == "spread_line":
                home_spread = -raw_spread
            else:
                home_spread = raw_spread
            total = _to_float(row.get(total_col)) if total_col else None
            if total is None:
                continue
            home_implied = (total - home_spread) / 2.0
            away_implied = (total + home_spread) / 2.0
            columns.append(
                {
                    "team": home,
                    "opp": away,
                    "spread": home_spread,
                    "implied_total": home_implied,
                    "total": total,
                    "game": f"{away}@{home}",
                }
            )
            columns.append(
                {
                    "team": away,
                    "opp": home,
                    "spread": -home_spread,
                    "implied_total": away_implied,
                    "total": total,
                    "game": f"{away}@{home}",
                }
            )
    else:
        raise ValueError(
            "environment input needs team/opp/spread/implied_total or away_team/home_team/spread/total"
        )
    result = pd.DataFrame(columns)
    if result.empty:
        return result
    return result.drop_duplicates(subset=["team"], keep="first").reset_index(drop=True)


def environment_lookup(environment: pd.DataFrame | None) -> dict[str, dict[str, float | str]]:
    """Return ``{team: {opp, spread, implied_total, total}}``."""

    lookup: dict[str, dict[str, float | str]] = {}
    if environment is None or environment.empty:
        return lookup
    for row in environment.to_dict(orient="records"):
        team = canonical_team(row.get("team"))
        if not team:
            continue
        lookup[team] = {
            "opp": canonical_team(row.get("opp")),
            "spread": float(row.get("spread") or 0.0),
            "implied_total": float(row.get("implied_total") or 0.0),
            "total": float(row.get("total") or 0.0),
        }
    return lookup


def _row_name(row: Mapping[str, Any]) -> str:
    for key in ("name", "player_name", "Name", "player", "Nickname", "nickname"):
        value = row.get(key)
        if value not in (None, ""):
            return str(value).strip()
    first = str(row.get("First Name") or row.get("first_name") or "").strip()
    last = str(row.get("Last Name") or row.get("last_name") or "").strip()
    return " ".join(part for part in (first, last) if part).strip()


def _row_id(row: Mapping[str, Any]) -> str:
    for key in ("player_id", "Id", "id", "fd_id", "player_key"):
        value = row.get(key)
        if value not in (None, ""):
            return str(value).strip()
    return ""


def _row_team(row: Mapping[str, Any]) -> str:
    for key in ("team", "Team", "team_raw"):
        value = row.get(key)
        if value not in (None, ""):
            return canonical_team(value)
    return ""


def _row_pos(row: Mapping[str, Any]) -> str:
    for key in ("fd_position", "pos", "position", "Position"):
        value = row.get(key)
        if value not in (None, ""):
            token = str(value).strip().upper()
            if token in {"D", "DEF"}:
                return "DST"
            return token
    return ""


def _row_salary(row: Mapping[str, Any]) -> Any:
    for key in ("fd_salary", "salary", "Salary"):
        value = row.get(key)
        if value not in (None, ""):
            return value
    return None


def _row_diy(row: Mapping[str, Any]) -> float:
    for key in ("fd_projection", "proj_fd_pts", "projection", "FPPG", "diy_projection"):
        value = row.get(key)
        if value in (None, ""):
            continue
        number = _to_float(value)
        if number is not None:
            return number
    return float("nan")


def _row_status(row: Mapping[str, Any]) -> str:
    for key in ("injury_status", "Injury Indicator", "effective_status", "status", "roster_status"):
        value = row.get(key)
        if value not in (None, ""):
            return str(value).strip().upper()
    return ""


def _to_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(number):
        return None
    return number


def _is_out_status(status: str) -> bool:
    token = str(status or "").strip().upper()
    return token in {"O", "OUT", "IR", "INJURED RESERVE", "RESERVE/INJURED", "PUP", "NFI", "SUSPENDED"}


def build_prop_components(props: pd.DataFrame) -> dict[tuple[str, str], dict[str, Any]]:
    """Map ``(player_key, team)`` to expected components.

    Props do not carry a player's team. Each prop row has an away and home team;
    the same player is attached to both team keys here, and the anchor step
    keeps only the matching roster team.
    """

    components: dict[tuple[str, str], dict[str, Any]] = {}
    for (player_key, away, home), group in props.groupby(
        ["player_key", "away_team", "home_team"], dropna=False
    ):
        comp: dict[str, float] = {}
        for row in group.to_dict(orient="records"):
            stat_type = str(row.get("stat_type") or "")
            mean = _to_float(row.get("mean"))
            if mean is None:
                continue
            comp[stat_type] = max(0.0, float(mean))
        points = (
            FD_SCORING["pass_yds"] * comp.get("pass_yds", 0.0)
            + FD_SCORING["pass_tds"] * comp.get("pass_tds", 0.0)
            + FD_SCORING["pass_int"] * comp.get("pass_int", 0.0)
            + FD_SCORING["rush_yds"] * comp.get("rush_yds", 0.0)
            + FD_SCORING["rec_yds"] * comp.get("rec_yds", 0.0)
            + FD_SCORING["receptions"] * comp.get("receptions", 0.0)
            + FD_SCORING["anytime_td"] * comp.get("anytime_td", 0.0)
        )
        has_volume = any(stat in comp for stat in VOLUME_STATS)
        payload = {
            "points": max(0.0, float(points)),
            "components": comp,
            "has_volume_prop": has_volume,
            "has_td_prop": "anytime_td" in comp,
        }
        for team in (canonical_team(away), canonical_team(home)):
            if team:
                components[(str(player_key), team)] = payload
    return components


def merge_config(config: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return the vegas_anchor block merged over the defaults."""

    merged = dict(DEFAULT_VEGAS_ANCHOR_CONFIG)
    merged["stat_sigma"] = dict(DEFAULT_STAT_SIGMA)
    block = (config or {}).get("vegas_anchor") if isinstance(config, Mapping) else None
    if isinstance(block, Mapping):
        for key, value in block.items():
            if key == "stat_sigma" and isinstance(value, Mapping):
                merged["stat_sigma"].update({str(k): float(v) for k, v in value.items()})
            elif key == "late_scratch_redistribution" and isinstance(value, list):
                merged[key] = [dict(item) for item in value if isinstance(item, Mapping)]
            elif key == "out_players":
                merged[key] = [str(item) for item in (value or [])]
            else:
                merged[key] = value
    return merged


def _match_prop_payload(
    components: Mapping[tuple[str, str], dict[str, Any]],
    name: str,
    team: str,
) -> dict[str, Any] | None:
    key = normalize_player_name(name)
    payload = components.get((key, team))
    if payload is not None:
        return payload
    # Props rows are duplicated on both game teams. If the roster team token
    # differs only by alias, try the folded token.
    folded = canonical_team(team)
    return components.get((key, folded))


def _redistribution_rule(
    rules: Iterable[Mapping[str, Any]],
    *,
    name: str,
    team: str,
    position: str,
    out_players: set[str],
    status_by_name: Mapping[str, str],
) -> dict[str, Any] | None:
    key = normalize_player_name(name)
    folded_team = canonical_team(team)
    for rule in rules:
        rule_name = normalize_player_name(rule.get("player") or rule.get("name") or "")
        if rule_name != key:
            continue
        rule_team = canonical_team(rule.get("team") or folded_team)
        if rule_team and rule_team != folded_team:
            continue
        rule_pos = str(rule.get("position") or "").strip().upper()
        if rule_pos and rule_pos != position:
            continue
        triggers = rule.get("triggered_by_out") or rule.get("triggers") or []
        if isinstance(triggers, str):
            triggers = [triggers]
        trigger_keys = [normalize_player_name(item) for item in triggers if str(item).strip()]
        if trigger_keys and not all(
            trigger_key in out_players or _is_out_status(status_by_name.get(trigger_key, ""))
            for trigger_key in trigger_keys
        ):
            continue
        return rule
    return None


def anchor_projections(
    rows: Iterable[Mapping[str, Any]] | pd.DataFrame,
    props: pd.DataFrame | str | Path | None = None,
    environment: pd.DataFrame | str | Path | None = None,
    config: Mapping[str, Any] | None = None,
) -> pd.DataFrame:
    """Return a frame with ``proj_vegas``, ``proj_diy`` and ``proj_final``.

    The input rows keep all original columns. The function never mutates the
    caller's list or frame.
    """

    cfg = merge_config(config)
    if isinstance(rows, pd.DataFrame):
        records = rows.to_dict(orient="records")
    else:
        records = [dict(row) for row in rows]
    frame = pd.DataFrame(records)
    if frame.empty:
        for column in ("proj_diy", "proj_vegas", "proj_final", "has_prop_line", "anchor_source"):
            frame[column] = []
        return frame

    if isinstance(props, (str, Path)):
        props_frame = load_odds_api_props(props, sigmas=cfg.get("stat_sigma"))
    elif isinstance(props, pd.DataFrame):
        props_frame = props.copy()
    else:
        props_frame = pd.DataFrame()

    if isinstance(environment, (str, Path)):
        env_frame = load_team_environment(environment)
    elif isinstance(environment, pd.DataFrame):
        env_frame = environment.copy()
    else:
        env_frame = pd.DataFrame()
    env = environment_lookup(env_frame)

    components = build_prop_components(props_frame) if not props_frame.empty else {}
    out_players = {
        normalize_player_name(item) for item in (cfg.get("out_players") or []) if str(item).strip()
    }
    status_by_name: dict[str, str] = {}
    for record in records:
        name = _row_name(record)
        status = _row_status(record)
        if name and status:
            status_by_name[normalize_player_name(name)] = status
            if _is_out_status(status):
                out_players.add(normalize_player_name(name))

    n = len(records)
    names = [_row_name(record) for record in records]
    teams = [_row_team(record) for record in records]
    positions = [_row_pos(record) for record in records]
    diy = [_row_diy(record) for record in records]

    prop_payloads: list[dict[str, Any] | None] = []
    for idx in range(n):
        payload = _match_prop_payload(components, names[idx], teams[idx]) if components else None
        if payload is not None and not payload["has_volume_prop"]:
            # A touchdown-only market is not a starter-level volume baseline.
            prop_payloads.append(payload)
        else:
            prop_payloads.append(payload)

    # Team/position starter baseline from players with real volume props.
    baseline_by_group: dict[tuple[str, str], float] = {}
    for idx in range(n):
        payload = prop_payloads[idx]
        if payload is None or not payload["has_volume_prop"]:
            continue
        group = (teams[idx], positions[idx])
        baseline_by_group[group] = max(baseline_by_group.get(group, 0.0), payload["points"])

    def starter_baseline(pos: str, team: str) -> float:
        if pos in {"DST", "K"}:
            return 0.0
        peer = baseline_by_group.get((team, pos))
        if peer is not None and peer > 0.0:
            return peer
        team_info = env.get(team)
        if team_info is not None:
            share = POSITION_ITT_SHARE.get(pos, 0.0)
            return float(team_info.get("implied_total") or 0.0) * share
        return 8.0

    w = float(cfg.get("blend_vegas_weight", 0.80))
    cap = float(cfg.get("diy_adjustment_cap", 0.15))
    ceiling_factor = float(cfg.get("no_prop_ceiling_factor", 0.50))
    depth_discount = float(cfg.get("no_prop_depth_discount", 0.80))
    rules = cfg.get("late_scratch_redistribution") or []

    proj_vegas: list[float] = []
    proj_final: list[float] = []
    has_prop_flags: list[bool] = []
    sources: list[str] = []
    component_columns: dict[str, list[float]] = {
        f"vegas_{stat}": [] for stat in ("pass_yds", "pass_tds", "pass_int", "rush_yds", "rec_yds", "receptions", "anytime_td")
    }

    for idx in range(n):
        pos = positions[idx]
        team = teams[idx]
        payload = prop_payloads[idx]
        diy_value = diy[idx]
        diy_clean = diy_value if math.isfinite(diy_value) and diy_value > 0.0 else float("nan")
        comp = payload["components"] if payload else {}
        for stat in component_columns:
            component_columns[stat].append(float(comp.get(stat.replace("vegas_", ""), float("nan"))))

        if pos == "DST":
            dst_value = _anchor_dst(records[idx], team, env, cfg)
            if dst_value is not None:
                proj_vegas.append(dst_value)
                proj_final.append(dst_value)
                has_prop_flags.append(False)
                sources.append("dst_model")
                continue
            # No environment: keep the DIY value.
            fallback = diy_value if math.isfinite(diy_value) else 0.0
            proj_vegas.append(fallback)
            proj_final.append(fallback)
            has_prop_flags.append(False)
            sources.append("diy_fallback")
            continue

        if pos in {"K"}:
            fallback = diy_value if math.isfinite(diy_value) else 0.0
            proj_vegas.append(fallback)
            proj_final.append(fallback)
            has_prop_flags.append(False)
            sources.append("diy")
            continue

        if payload is not None and payload["has_volume_prop"]:
            vegas_value = max(0.0, float(payload["points"]))
            if not math.isfinite(diy_clean):
                final = vegas_value
            else:
                raw = w * vegas_value + (1.0 - w) * diy_clean
                low = vegas_value * (1.0 - cap)
                high = vegas_value * (1.0 + cap)
                final = min(max(raw, low), high)
            proj_vegas.append(vegas_value)
            proj_final.append(max(0.0, final))
            has_prop_flags.append(True)
            sources.append("vegas_blend")
            continue

        # No volume prop: strict depth ceiling, unless a redistribution rule triggers.
        baseline = starter_baseline(pos, team)
        ceiling = ceiling_factor * baseline
        td_points = float(payload["points"]) if payload is not None else 0.0
        depth_raw = depth_discount * diy_clean if math.isfinite(diy_clean) else 0.0
        depth_value = min(max(depth_raw, td_points), ceiling) if ceiling > 0.0 else 0.0

        rule = _redistribution_rule(
            rules,
            name=names[idx],
            team=team,
            position=pos,
            out_players=out_players,
            status_by_name=status_by_name,
        )
        if rule is not None:
            share = float(rule.get("share", 0.75))
            max_mult = float(rule.get("max_multiplier", 1.0))
            source_value = diy_clean if math.isfinite(diy_clean) else 0.0
            redistributed = min(max(source_value, baseline * share), baseline * max_mult)
            proj_vegas.append(depth_value)
            proj_final.append(max(0.0, redistributed))
            has_prop_flags.append(False)
            sources.append("redistribution")
            continue

        proj_vegas.append(depth_value)
        proj_final.append(max(0.0, depth_value))
        has_prop_flags.append(False)
        sources.append("depth_ceiling")

    frame["proj_diy"] = diy
    frame["proj_vegas"] = proj_vegas
    frame["proj_final"] = proj_final
    frame["has_prop_line"] = has_prop_flags
    frame["anchor_source"] = sources
    for column, values in component_columns.items():
        frame[column] = values
    if "fd_projection" in frame.columns or True:
        frame["fd_projection"] = proj_final
    return frame


def _anchor_dst(
    record: Mapping[str, Any],
    team: str,
    env: Mapping[str, Mapping[str, Any]],
    cfg: Mapping[str, Any],
) -> float | None:
    info = env.get(team)
    if not info:
        return None
    opponent = str(info.get("opp") or "")
    opponent_info = env.get(opponent)
    opponent_itt = float(opponent_info.get("implied_total") if opponent_info else 0.0)
    if opponent_itt <= 0.0:
        return None
    team_spread = _to_float(info.get("spread"))
    wind = _to_float(record.get("wind_mph"))
    gust = _to_float(record.get("gust_mph"))
    rain = str(record.get("rain") or "").strip().casefold() in {"1", "true", "yes", "y", "rain"}
    backup = str(record.get("opponent_backup_qb") or "").strip().casefold() in {"1", "true", "yes", "y"}
    fd, _dk = project_dst_fantasy_points(
        team=team,
        opponent=opponent,
        opponent_implied_total=opponent_itt,
        opponent_backup_qb=backup,
        wind_mph=wind,
        gust_mph=gust,
        rain=rain,
        team_spread=team_spread,
    )
    return float(fd)


def apply_vegas_anchor(
    rows: list[dict[str, Any]],
    config: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Pipeline entry point. Return rows with anchored ``fd_projection``.

    A disabled block or missing props path returns the input rows unchanged.
    """

    cfg = merge_config(config)
    props_path = cfg.get("props_path")
    environment_path = cfg.get("environment_path")
    if not cfg.get("enabled") and not props_path:
        return rows
    if not props_path:
        return rows
    environment = environment_path if environment_path else None
    frame = anchor_projections(
        rows,
        props=props_path,
        environment=environment,
        config={"vegas_anchor": cfg},
    )
    return frame.to_dict(orient="records")
