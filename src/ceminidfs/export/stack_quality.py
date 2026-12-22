"""Primary pass-catcher stack quality rules.

A mandatory QB stack partner must be one of the team's primary pass catchers:
the top two wide receivers, TE1, or the team's lead running back by Vegas prop
volume. A sub-1% projected ownership player, or a backup tight end under 1.5
projected receptions, cannot fill the stack slot.

The module works with plain row mappings and with pydfs optimizers.
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping

import pandas as pd

from .exposure_tiers import ownership_percent_share

SKILL_ROLES_BY_POSITION = ("WR", "TE", "RB")
STARTER_SLOTS = {"WR": 2, "TE": 1, "RB": 1}


def fold_name(name: Any) -> str:
    return " ".join(str(name or "").strip().lower().split())


def _row_value(row: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        value = row.get(key)
        if value not in (None, ""):
            return value
    return None


def _row_name(row: Mapping[str, Any]) -> str:
    name = _row_value(row, "name", "player_name", "Name", "Nickname", "nickname", "full_name")
    if name:
        return str(name).strip()
    first = str(_row_value(row, "First Name", "first_name") or "").strip()
    last = str(_row_value(row, "Last Name", "last_name") or "").strip()
    return " ".join(part for part in (first, last) if part).strip()


def _row_pos(row: Mapping[str, Any]) -> str:
    value = _row_value(row, "fd_position", "pos", "position", "Position")
    token = str(value or "").strip().upper()
    if token in {"D", "DEF"}:
        return "DST"
    return token


def _row_team(row: Mapping[str, Any]) -> str:
    return str(_row_value(row, "team", "Team", "team_raw") or "").strip().upper()


def _row_float(row: Mapping[str, Any], *keys: str, default: float = 0.0) -> float:
    value = _row_value(row, *keys)
    if value is None:
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed == parsed else default


def _row_ownership(row: Mapping[str, Any]) -> float | None:
    value = _row_value(
        row,
        "Projected Ownership",
        "ownership_proj",
        "projected_ownership",
        "ownership",
        "own%",
    )
    if value is None:
        return None
    return ownership_percent_share(value)


def derive_primary_pass_catchers(
    rows: Iterable[Mapping[str, Any]],
    *,
    min_ownership_pct: float = 1.0,
    min_te_receptions: float = 1.5,
) -> tuple[dict[str, set[str]], set[str], list[dict[str, Any]]]:
    """Return ``(allowed_by_team, banned_names, details)``.

    ``allowed_by_team`` maps an uppercase team token to folded player names.
    ``banned_names`` lists players filtered by the ownership or TE volume rule.
    """

    records = [dict(row) for row in rows]
    by_team_pos: dict[tuple[str, str], list[dict[str, Any]]] = {}
    parsed: list[dict[str, Any]] = []
    for row in records:
        name = _row_name(row)
        team = _row_team(row)
        pos = _row_pos(row)
        if not name or not team or pos not in SKILL_ROLES_BY_POSITION:
            continue
        salary = _row_float(row, "fd_salary", "salary", "Salary")
        projection = _row_float(
            row, "fd_projection", "proj_final", "proj_fd_pts", "projection", "proj"
        )
        receptions = _row_float(row, "vegas_receptions")
        rec_yds = _row_float(row, "vegas_rec_yds")
        rush_yds = _row_float(row, "vegas_rush_yds")
        has_vegas = _row_value(row, "vegas_receptions", "vegas_rec_yds", "vegas_rush_yds") is not None
        if pos == "RB":
            volume = 0.1 * rush_yds + receptions + 0.1 * rec_yds
        else:
            volume = receptions + 0.1 * rec_yds
        entry = {
            "name": name,
            "key": fold_name(name),
            "team": team,
            "pos": pos,
            "salary": salary,
            "projection": projection,
            "volume": volume if has_vegas else projection,
            "receptions": receptions,
            "has_vegas": has_vegas,
            "ownership": _row_ownership(row),
        }
        parsed.append(entry)
        by_team_pos.setdefault((team, pos), []).append(entry)

    primary_keys: set[str] = set()
    role_by_key: dict[str, str] = {}
    for (team, pos), entries in by_team_pos.items():
        ranked = sorted(
            entries,
            key=lambda item: (item["volume"], item["salary"], item["projection"]),
            reverse=True,
        )
        slots = STARTER_SLOTS.get(pos, 1)
        for index, entry in enumerate(ranked[:slots], start=1):
            primary_keys.add(entry["key"])
            role_by_key[entry["key"]] = f"{pos}{index}" if pos != "TE" else "TE1"

    allowed_by_team: dict[str, set[str]] = {}
    banned: set[str] = set()
    details: list[dict[str, Any]] = []
    for entry in parsed:
        key = entry["key"]
        is_primary = key in primary_keys
        reason = ""
        allowed = is_primary
        own = entry["ownership"]
        if is_primary and own is not None and own * 100.0 < float(min_ownership_pct):
            allowed = False
            reason = "low_ownership"
        if (
            is_primary
            and entry["pos"] == "TE"
            and entry["has_vegas"]
            and entry["receptions"] < float(min_te_receptions)
        ):
            allowed = False
            reason = "te_receptions"
        if allowed:
            allowed_by_team.setdefault(entry["team"], set()).add(key)
        elif entry["pos"] == "TE" and reason:
            banned.add(key)
        elif not is_primary and entry["pos"] == "TE":
            # Backup tight ends never fill a QB stack slot.
            if own is not None and own * 100.0 < float(min_ownership_pct):
                banned.add(key)
            elif entry["has_vegas"] and entry["receptions"] < float(min_te_receptions):
                banned.add(key)
        details.append(
            {
                "name": entry["name"],
                "team": entry["team"],
                "pos": entry["pos"],
                "role": role_by_key.get(key, "backup"),
                "allowed": allowed,
                "reason": reason,
                "ownership": own,
                "receptions": entry["receptions"],
            }
        )
    return allowed_by_team, banned, details


def install_primary_stack_rule(
    optimizer: Any,
    allowed_by_team: Mapping[str, Iterable[str]],
    *,
    required: int = 1,
) -> None:
    """Install a pydfs rule that only primary pass catchers fill QB stack slots.

    For each team the constraint is ``sum(allowed_partners) - required * sum(QB)
    >= 0``. A team with fewer allowed partners than ``required`` uses its
    available count so the solver stays feasible.
    """

    from pydfs_lineup_optimizer.rules import OptimizerRule
    from pydfs_lineup_optimizer.solvers import SolverSign

    allowed_sets = {
        str(team).strip().upper(): {fold_name(name) for name in names if str(name).strip()}
        for team, names in allowed_by_team.items()
    }

    class PrimaryPassCatcherStackRule(OptimizerRule):
        def __init__(self, optimizer, players_dict, context):
            super().__init__(optimizer, players_dict, context)

        def apply_for_iteration(self, solver, result):
            del result
            qb_vars: dict[str, list[Any]] = {}
            partner_vars: dict[str, list[Any]] = {}
            for player, variable in self.players_dict.items():
                team = str(getattr(player, "team", "") or "").strip().upper()
                if not team:
                    continue
                positions = {str(pos).upper() for pos in (getattr(player, "positions", None) or ())}
                if "QB" in positions:
                    qb_vars.setdefault(team, []).append(variable)
                if (
                    positions & {"WR", "TE"}
                    and fold_name(getattr(player, "full_name", "")) in allowed_sets.get(team, set())
                ):
                    partner_vars.setdefault(team, []).append(variable)
            for team, qb_list in qb_vars.items():
                partners = partner_vars.get(team, [])
                if not partners:
                    continue
                need = min(int(required), len(partners))
                if need <= 0:
                    continue
                solver.add_constraint(
                    partners + qb_list,
                    [1.0] * len(partners) + [-float(need)] * len(qb_list),
                    SolverSign.GTE,
                    0,
                    name=f"primary_stack_{team}",
                )

    optimizer.add_new_rule(PrimaryPassCatcherStackRule)


def lineup_stack_violation(
    players: Iterable[Mapping[str, Any]],
    allowed_by_team: Mapping[str, Iterable[str]],
    *,
    required: int = 1,
) -> str | None:
    """Return a message when a lineup breaks the primary stack rule."""

    entries = [dict(player) for player in players]
    allowed = {
        str(team).upper(): {fold_name(name) for name in names}
        for team, names in allowed_by_team.items()
    }
    for entry in entries:
        if _row_pos(entry) != "QB":
            continue
        team = _row_team(entry)
        allowed_names = allowed.get(team, set())
        if not allowed_names:
            continue
        partners = [
            fold_name(_row_name(other))
            for other in entries
            if other is not entry
            and _row_team(other) == team
            and _row_pos(other) in {"WR", "TE"}
            and fold_name(_row_name(other)) in allowed_names
        ]
        if len(partners) < min(int(required), len(allowed_names)):
            return (
                f"QB {_row_name(entry)} ({team}) lacks a primary pass-catcher partner"
            )
    return None


def filter_lineups_primary_stack(
    lineups: list[Any],
    allowed_by_team: Mapping[str, Iterable[str]],
    *,
    required: int = 1,
) -> list[Any]:
    """Drop lineups whose QB stack has no primary pass catcher."""

    kept: list[Any] = []
    for lineup in lineups:
        players = getattr(lineup, "players", None)
        if players is None:
            players = lineup
        rows = [
            {
                "name": getattr(player, "full_name", ""),
                "team": getattr(player, "team", ""),
                "pos": _first_position(player),
            }
            for player in players
        ]
        if lineup_stack_violation(rows, allowed_by_team, required=required) is None:
            kept.append(lineup)
    return kept


def _first_position(player: Any) -> str:
    positions = getattr(player, "positions", None)
    if positions:
        for token in positions:
            text = str(token).upper()
            if text in {"QB", "RB", "WR", "TE", "DST", "D", "DEF", "K"}:
                return "DST" if text in {"D", "DEF"} else text
    position = getattr(player, "position", "")
    text = str(position or "").upper()
    return "DST" if text in {"D", "DEF"} else text


def load_stack_rows(path: str) -> list[dict[str, Any]]:
    frame = pd.read_csv(path, dtype=str, keep_default_na=False)
    return frame.to_dict(orient="records")
