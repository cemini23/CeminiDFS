"""Human lineup cards: stack badges and exposure tables."""

from __future__ import annotations

from collections import Counter
from itertools import combinations
from typing import Any, Iterable

DST_POSITIONS = frozenset({"D", "DEF", "DST"})
QUESTIONABLE_TOKENS = frozenset({"Q", "QUESTIONABLE"})
DEFAULT_TEAM_EXPOSURE_WARN = 0.5
CONCENTRATION_SHARE = 0.20
LOW_CEILING_POINTS = 8.0
_LOW_CEILING_POSITIONS = frozenset({"RB", "WR", "TE"})

def lineup_players(lineup: Any) -> list[Any]:
    players = getattr(lineup, "players", None)
    if players is None:
        return []
    return list(players)


def player_positions(player: Any) -> set[str]:
    raw = getattr(player, "positions", None) or ()
    extra = getattr(player, "lineup_position", None)
    values = [str(item).upper() for item in raw]
    if extra:
        values.append(str(extra).upper())
    return {item for item in values if item}


def player_team(player: Any) -> str:
    return str(getattr(player, "team", "") or "").strip().upper()


def player_name(player: Any) -> str:
    return str(getattr(player, "full_name", "") or "").strip()


def player_kickoff(player: Any) -> str:
    """Return the player's start time when the site importer already set one."""

    game = getattr(player, "game_info", None)
    if game is None:
        return ""
    starts_at = getattr(game, "starts_at", None)
    if starts_at is None:
        return ""
    try:
        return starts_at.strftime("%H:%M")
    except (AttributeError, ValueError):
        return ""


def player_label(player: Any) -> str:
    """Render one player as ``Name (TEAM kickoff)``. Omit a missing part."""

    name = player_name(player)
    if not name:
        return ""
    parts = [part for part in (player_team(player), player_kickoff(player)) if part]
    if not parts:
        return name
    return f"{name} ({' '.join(parts)})"


def opponent_team(player: Any) -> str:
    game = getattr(player, "game_info", None)
    team = player_team(player)
    if game is None or not team:
        return ""
    home = str(getattr(game, "home_team", "") or "").strip().upper()
    away = str(getattr(game, "away_team", "") or "").strip().upper()
    if team == home:
        return away
    if team == away:
        return home
    return ""


def _pass_mates(qb: Any, players: list[Any]) -> list[Any]:
    qb_team = player_team(qb)
    return [
        player
        for player in players
        if player is not qb
        and player_team(player) == qb_team
        and player_positions(player).intersection({"WR", "TE", "RB"})
    ]


def _bring_backs(players: list[Any], opp: str) -> list[Any]:
    return [
        player
        for player in players
        if player_team(player) == opp and not player_positions(player).issubset(DST_POSITIONS)
    ]


def _same_team_wrs(qb: Any, players: list[Any]) -> list[Any]:
    qb_team = player_team(qb)
    return [
        player
        for player in players
        if player is not qb
        and player_team(player) == qb_team
        and "WR" in player_positions(player)
    ]


def _qb_badges(qb: Any, players: list[Any], team_counts: Counter[str]) -> list[str]:
    badges: list[str] = []
    qb_team = player_team(qb)
    mates = _pass_mates(qb, players)
    if mates:
        badges.append(f"QB+{len(mates)} {qb_team}")
    opp = opponent_team(qb)
    if opp:
        bring_backs = _bring_backs(players, opp)
        if bring_backs:
            badges.append(f"BRING-BACK {opp} x{len(bring_backs)}")
        if qb_team:
            badges.append(
                f"GAME {qb_team}-{opp} {team_counts.get(qb_team, 0)}-{team_counts.get(opp, 0)}"
            )
    if len(_same_team_wrs(qb, players)) >= 2:
        badges.append("CHALK-QB-WR-WR")
    return badges


def _add_team_badges(badges: list[str], team_counts: Counter[str]) -> None:
    for team, count in team_counts.most_common():
        if count >= 2 and all(team not in badge for badge in badges):
            badges.append(f"{team} x{count}")


def lineup_stack_badges(lineup: Any) -> list[str]:
    """Return short badges such as ``QB+2 CIN`` and ``BRING-BACK TB x1``."""

    players = lineup_players(lineup)
    if not players:
        return []

    team_counts = Counter(player_team(player) for player in players if player_team(player))
    qb = next((player for player in players if "QB" in player_positions(player)), None)
    badges = _qb_badges(qb, players, team_counts) if qb is not None else []
    _add_team_badges(badges, team_counts)
    return badges


def player_exposure_rows(lineups: Iterable[Any]) -> list[tuple[str, int, float]]:
    """Return (name, count, share) sorted by count then name."""

    pool = list(lineups)
    if not pool:
        return []
    counts: Counter[str] = Counter()
    for lineup in pool:
        names = {player_name(player) for player in lineup_players(lineup) if player_name(player)}
        counts.update(names)
    total = len(pool)
    rows = [(name, count, count / total) for name, count in counts.items()]
    rows.sort(key=lambda row: (-row[1], row[0]))
    return rows


def team_exposure_rows(lineups: Iterable[Any]) -> list[tuple[str, int, float]]:
    pool = list(lineups)
    if not pool:
        return []
    counts: Counter[str] = Counter()
    for lineup in pool:
        teams = {player_team(player) for player in lineup_players(lineup) if player_team(player)}
        counts.update(teams)
    total = len(pool)
    rows = [(team, count, count / total) for team, count in counts.items()]
    rows.sort(key=lambda row: (-row[1], row[0]))
    return rows


def player_is_questionable(player: Any) -> bool:
    """True when the player carries a Questionable tag (or pydfs is_injured)."""

    for attr in ("injury_indicator", "injury_status", "injury"):
        token = str(getattr(player, attr, "") or "").strip().upper()
        if token in QUESTIONABLE_TOKENS:
            return True
        if token:
            return False
    return bool(getattr(player, "is_injured", False))


def questionable_exposure_rows(lineups: Iterable[Any]) -> list[tuple[str, int]]:
    """Return (name, lineup_count) for rostered Questionable players."""

    pool = list(lineups)
    counts: Counter[str] = Counter()
    for lineup in pool:
        names = {
            player_name(player)
            for player in lineup_players(lineup)
            if player_name(player) and player_is_questionable(player)
        }
        counts.update(names)
    rows = [(name, count) for name, count in counts.items()]
    rows.sort(key=lambda row: (-row[1], row[0]))
    return rows


def _build_flags(
    *,
    no_offense_vs_dst: bool,
    one_rb_per_team: bool,
    projection_floor: float | None,
    uniques: int | None,
    max_team_exposure: float | None,
    keep_team_dart: float | None,
    soft_fade: dict[str, float] | None,
) -> list[str]:
    flags: list[str] = []
    if no_offense_vs_dst:
        flags.append("no-offense-vs-dst")
    if one_rb_per_team:
        flags.append("one-rb-per-team")
    if projection_floor is not None:
        flags.append(f"projection-floor={projection_floor}")
    if uniques is not None:
        flags.append(f"uniques={uniques}")
    if max_team_exposure is not None:
        flags.append(f"max-team-exposure={max_team_exposure}")
    if keep_team_dart:
        flags.append(f"keep-team-dart={keep_team_dart:g}")
    if soft_fade:
        applied = ", ".join(f"{team}={weight:g}" for team, weight in sorted(soft_fade.items()))
        flags.append(f"soft-fade={applied}")
    return flags


def _team_dart_section(
    keep_team_dart: float | None,
    team_dart_log: list[dict[str, Any]] | None,
) -> list[str]:
    if not keep_team_dart:
        return []
    lines = ["", "Team dart rule (candidate pool only; the optimizer still chooses)"]
    if team_dart_log:
        for record in team_dart_log:
            lines.append(
                f"  {record['team']}: kept {record['player']} (${record['salary']})"
                " — the normal path removed the whole team"
            )
    else:
        lines.append("  (no team needed the rule; the normal path kept every slate team)")
    return lines


def _format_lineup_entry(index: int, lineup: Any) -> list[str]:
    badges = lineup_stack_badges(lineup)
    names = ", ".join(
        player_label(player) for player in lineup_players(lineup) if player_name(player)
    )
    extra = []
    salary = getattr(lineup, "salary_costs", None)
    proj = getattr(lineup, "fantasy_points_projection", None)
    if salary is not None:
        extra.append(f"${int(salary)}")
    if proj is not None:
        extra.append(f"{float(proj):.1f} proj")
        if float(proj) >= 120.0:
            extra.append("Sunday Million min-cash was 113.78 in Week 2 and 130.3 in Week 3")
    meta = f" ({', '.join(extra)})" if extra else ""
    badge_text = " | ".join(badges) if badges else "no stack"
    return [f"{index}. {badge_text}{meta}", f"   {names}"]


def _team_exposure_section(pool: list[Any], max_team_exposure: float | None) -> list[str]:
    lines = ["", "Team exposure (lineups that used the team)"]
    threshold = DEFAULT_TEAM_EXPOSURE_WARN if max_team_exposure is None else max_team_exposure
    for team, count, share in team_exposure_rows(pool):
        lines.append(f"  {share:5.0%}  {count:3d}  {team}")
        if share > threshold:
            lines.append(
                f"WARNING: {team} in {share:.0%} of lineups (above {threshold:.0%})"
            )
    return lines


def _overlap_section(shown_lineups: list[Any]) -> list[str]:
    lines = ["", "Lineup overlap (shared players)"]
    shown_names = [
        [player_name(player) for player in lineup_players(lp) if player_name(player)]
        for lp in shown_lineups
    ]
    for i, j in combinations(range(len(shown_names)), 2):
        shared = set(shown_names[i]).intersection(shown_names[j])
        lines.append(f"  lineups {i+1} & {j+1}: {len(shared)} shared")
    return lines


def _player_number(player: Any, names: tuple[str, ...]) -> float | None:
    for name in names:
        raw = getattr(player, name, None)
        if raw in (None, ""):
            continue
        try:
            return float(raw)
        except (TypeError, ValueError):
            continue
    return None


def _concentration_context(player: Any) -> str:
    """Return position, projection, ceiling, and role text for one player."""

    positions = sorted(player_positions(player))
    pos = "/".join(positions) if positions else "pos n/a"
    projection = _player_number(player, ("fppg", "proj_fd_pts", "projection"))
    ceiling = _player_number(player, ("ceiling", "proj_ceiling", "fppg_ceiling"))
    role = ""
    for attr in ("role_flags", "role"):
        text = str(getattr(player, attr, "") or "").strip()
        if text:
            role = text
            break
    proj_text = "proj n/a" if projection is None else f"proj {projection:.2f}"
    ceil_text = "ceiling n/a" if ceiling is None else f"ceiling {ceiling:.2f}"
    role_text = f"role {role}" if role else "role n/a"
    low = ""
    if (
        projection is not None
        and projection < LOW_CEILING_POINTS
        and _LOW_CEILING_POSITIONS.intersection(positions)
    ):
        low = " LOW-CEILING"
    return f"pos {pos}  {proj_text}  {ceil_text}  {role_text}{low}"


def concentration_rows(lineups: Iterable[Any]) -> list[tuple[str, int, float, str]]:
    """Return players at or above 20% with role and ceiling context.

    Each row is ``(name, count, share, context)``. A low-ceiling RB, WR, or TE
    carries the ``LOW-CEILING`` mark in the context.
    """

    pool = list(lineups)
    if not pool:
        return []
    counts: Counter[str] = Counter()
    sample: dict[str, Any] = {}
    for lineup in pool:
        seen: set[str] = set()
        for player in lineup_players(lineup):
            name = player_name(player)
            if not name or name in seen:
                continue
            seen.add(name)
            counts[name] += 1
            sample.setdefault(name, player)
    total = len(pool)
    rows = [
        (name, count, count / total, _concentration_context(sample[name]))
        for name, count in counts.items()
        if count / total >= CONCENTRATION_SHARE
    ]
    rows.sort(key=lambda row: (-row[1], row[0]))
    return rows


def _player_exposure_section(pool: list[Any]) -> list[str]:
    lines = ["", "Player exposure"]
    for name, count, share in player_exposure_rows(pool)[:25]:
        lines.append(f"  {share:5.0%}  {count:3d}  {name}")
    return lines


def _concentration_section(pool: list[Any]) -> list[str]:
    lines = ["", f"Concentration (players at or above {CONCENTRATION_SHARE:.0%})"]
    rows = concentration_rows(pool)
    if not rows:
        lines.append("  none")
        return lines
    for name, count, share, context in rows:
        lines.append(f"  {share:5.0%}  {count:3d}  {name}  {context}")
    return lines


def _questionable_section(pool: list[Any]) -> list[str]:
    q_rows = questionable_exposure_rows(pool)
    if not q_rows:
        return ["", "Questionable in book: none", ""]
    lines = ["", "Questionable in book"]
    for name, count in q_rows:
        lines.append(f"  {count:3d}  {name}")
    lines.append("")
    return lines


def format_lineup_report(
    lineups: Iterable[Any],
    *,
    stacks: list[str] | None = None,
    locks: list[str] | None = None,
    excludes: list[str] | None = None,
    no_offense_vs_dst: bool = False,
    one_rb_per_team: bool = False,
    projection_floor: float | None = None,
    uniques: int | None = None,
    max_team_exposure: float | None = None,
    keep_team_dart: float | None = None,
    soft_fade: dict[str, float] | None = None,
    team_dart_log: list[dict[str, Any]] | None = None,
    preview: int = 8,
) -> str:
    """Plain-text report for the operator before FanDuel submit."""

    pool = list(lineups)
    lines = [
        f"Lineups: {len(pool)}",
        f"Stacks: {', '.join(stacks) if stacks else '(none)'}",
        f"Locks: {', '.join(locks) if locks else '(none)'}",
        f"Excludes: {', '.join(excludes) if excludes else '(none)'}",
    ]
    build_flags = _build_flags(
        no_offense_vs_dst=no_offense_vs_dst,
        one_rb_per_team=one_rb_per_team,
        projection_floor=projection_floor,
        uniques=uniques,
        max_team_exposure=max_team_exposure,
        keep_team_dart=keep_team_dart,
        soft_fade=soft_fade,
    )
    if build_flags:
        lines.append(f"Build: {', '.join(build_flags)}")
    lines.extend(_team_dart_section(keep_team_dart, team_dart_log))
    shown = len(pool) if len(pool) <= 20 else min(preview, len(pool))
    heading = f"All {shown} lineups" if len(pool) <= 20 else f"First {shown} lineups"
    lines.extend(
        [
            "",
            heading,
        ]
    )
    shown_lineups = pool[:shown]
    for index, lineup in enumerate(shown_lineups, start=1):
        lines.extend(_format_lineup_entry(index, lineup))

    lines.extend(_overlap_section(shown_lineups))
    lines.extend(_player_exposure_section(pool))
    lines.extend(_concentration_section(pool))

    lines.extend(_team_exposure_section(pool, max_team_exposure))

    lines.extend(_questionable_section(pool))
    return "\n".join(lines)


def write_lineup_report(text: str, path: Any) -> Any:
    from pathlib import Path

    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    return out
