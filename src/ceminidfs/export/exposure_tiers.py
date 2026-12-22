"""Tiered player exposure caps for a GPP book.

The flat ``max_exposure`` value cannot tell a $9,000 WR from a $4,800 WR. The
Week 11 recap showed 23%-35% exposure on cheap and mid-tier RBs and WRs. A
tier cap gives each salary band its own ceiling.

Cap precedence for one player:

1. An explicit per-player override. It may raise or lower the cap.
2. ``ROLE_CLIFF_WARNING`` in ``role_flags`` gets ``role_cliff_cap``.
3. An RB on a negative game script gets ``bad_game_script_rb.cap``.
4. The salary tier cap.
5. ``None``. The caller keeps the global ``max_exposure``.

The solver then takes the minimum of that cap, a position cap, a
fragility cap, and the low-ownership cap. An explicit per-player override
still wins. A fragility cap applies only when its signal is present.
``max_exposure_low_own_cap`` applies only when projected ownership is
present and under 5%. A missing ownership value keeps the salary tier.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from .build_gates import name_key

ROLE_CLIFF_WARNING = "ROLE_CLIFF_WARNING"

REASON_OVERRIDE = "override"
REASON_ROLE_CLIFF = "role_cliff"
REASON_RB_BAD_GAME_SCRIPT = "rb_bad_game_script"
REASON_TIER_STUD = "tier:stud"
REASON_TIER_MID = "tier:mid"
REASON_TIER_VALUE = "tier:value"

DEFAULT_SKILL_POSITIONS = ("QB", "RB", "WR", "TE")
DEFAULT_STUD_MIN_SALARY = 7000.0
DEFAULT_STUD_CAP = 0.35
DEFAULT_MID_MIN_SALARY = 5500.0
DEFAULT_MID_MAX_SALARY = 7000.0
DEFAULT_MID_CAP = 0.20
DEFAULT_VALUE_MAX_SALARY = 5500.0
DEFAULT_VALUE_CAP = 0.12
DEFAULT_SPREAD_THRESHOLD = 10.0
DEFAULT_BAD_GAME_SCRIPT_CAP = 0.10
DEFAULT_ROLE_CLIFF_CAP = 0.10
# Projected ownership under this share cannot use a core slot.
DEFAULT_LOW_OWN_THRESHOLD = 0.05
REASON_LOW_OWN = "low_own"


@dataclass(frozen=True)
class ExposureTierConfig:
    """One parsed ``exposure_tiers`` block."""

    enabled: bool
    stud_min_salary: float
    stud_cap: float
    mid_min_salary: float
    mid_max_salary: float
    mid_cap: float
    value_max_salary: float
    value_cap: float
    skill_positions: frozenset[str]
    spread_threshold: float
    bad_game_script_cap: float
    role_cliff_cap: float
    player_overrides: Mapping[str, float] = field(default_factory=dict)
    value_tier_exempt_starters: bool = True


def exposure_tier_config(config: Mapping[str, Any] | None) -> ExposureTierConfig | None:
    """Return the parsed tier settings. Return ``None`` when the tier is off."""

    block = _exposure_block(config)
    if not block:
        return None
    if not bool(block.get("enabled", False)):
        return None

    stud = _section(block, "stud")
    mid = _section(block, "mid")
    value = _section(block, "value")
    script = _section(block, "bad_game_script_rb")
    skill = block.get("skill_positions")
    skill_positions = (
        frozenset(str(item).strip().upper() for item in skill if str(item).strip())
        if isinstance(skill, (list, tuple, set, frozenset))
        else frozenset(DEFAULT_SKILL_POSITIONS)
    )
    return ExposureTierConfig(
        enabled=True,
        stud_min_salary=float(stud.get("min_salary", DEFAULT_STUD_MIN_SALARY)),
        stud_cap=float(stud.get("cap", DEFAULT_STUD_CAP)),
        mid_min_salary=float(mid.get("min_salary", DEFAULT_MID_MIN_SALARY)),
        mid_max_salary=float(mid.get("max_salary", DEFAULT_MID_MAX_SALARY)),
        mid_cap=float(mid.get("cap", DEFAULT_MID_CAP)),
        value_max_salary=float(value.get("max_salary", DEFAULT_VALUE_MAX_SALARY)),
        value_cap=float(value.get("cap", DEFAULT_VALUE_CAP)),
        skill_positions=skill_positions or frozenset(DEFAULT_SKILL_POSITIONS),
        spread_threshold=float(script.get("spread_threshold", DEFAULT_SPREAD_THRESHOLD)),
        bad_game_script_cap=float(script.get("cap", DEFAULT_BAD_GAME_SCRIPT_CAP)),
        role_cliff_cap=float(block.get("role_cliff_cap", DEFAULT_ROLE_CLIFF_CAP)),
        player_overrides=_player_overrides(block.get("player_overrides")),
        value_tier_exempt_starters=bool(block.get("value_tier_exempt_starters", True)),
    )


def tier_cap(position: Any, salary: Any, cfg: ExposureTierConfig | None) -> float | None:
    """Return the salary tier cap. Return ``None`` for a position outside the tiers."""

    if cfg is None:
        return None
    pos = _position_token(position)
    if pos not in cfg.skill_positions:
        return None
    money = _salary_value(salary)
    if money is None:
        return None
    if pos == "QB" or money >= cfg.stud_min_salary:
        return cfg.stud_cap
    if money >= cfg.mid_min_salary:
        return cfg.mid_cap
    return cfg.value_cap


def tier_reason(position: Any, salary: Any, cfg: ExposureTierConfig | None) -> str:
    """Return the tier label that matches :func:`tier_cap`."""

    if cfg is None:
        return ""
    pos = _position_token(position)
    if pos not in cfg.skill_positions:
        return ""
    money = _salary_value(salary)
    if money is None:
        return ""
    if pos == "QB" or money >= cfg.stud_min_salary:
        return REASON_TIER_STUD
    if money >= cfg.mid_min_salary:
        return REASON_TIER_MID
    return REASON_TIER_VALUE


def bad_game_script_cap(
    position: Any,
    team: Any,
    spreads: Mapping[str, Any] | None,
    cfg: ExposureTierConfig | None,
) -> float | None:
    """Return the RB cap on a blowout underdog. Return ``None`` for another case.

    ``spreads`` uses the betting convention from
    :func:`ceminidfs.data.vegas.extract_spread_total`: a positive number means
    the team is the underdog.
    """

    if cfg is None or not spreads:
        return None
    if _position_token(position) != "RB":
        return None
    spread = _spread_value(spreads.get(_team_token(team)))
    if spread is None:
        return None
    if spread >= cfg.spread_threshold:
        return cfg.bad_game_script_cap
    return None


def exposure_cap_for_player(
    position: Any,
    salary: Any,
    team: Any = "",
    *,
    cfg: ExposureTierConfig | None,
    spreads: Mapping[str, Any] | None = None,
    role_flags: Any = "",
    explicit: Mapping[str, Any] | float | None = None,
    name: Any = "",
    primary_starter: bool = False,
) -> float | None:
    """Return the lowest applicable cap for one player.

    ``explicit`` is a per-player override. Pass a mapping keyed by player name,
    or pass the resolved cap number. ``name`` selects the entry in the mapping.
    ``explicit`` wins over every other cap, and it may raise the cap.

    ``primary_starter`` marks a confirmed RB1/WR1/TE1. The blind value-tier cap
    does not throttle that player; other guards still apply.
    """

    override = _explicit_cap(explicit, name)
    if override is not None:
        return override
    if cfg is None:
        return None
    if _has_role_cliff(role_flags):
        return cfg.role_cliff_cap
    script = bad_game_script_cap(position, team, spreads, cfg)
    tier = tier_cap(position, salary, cfg)
    if (
        primary_starter
        and cfg.value_tier_exempt_starters
        and tier is not None
        and tier == cfg.value_cap
        and _position_token(position) in {"RB", "WR", "TE"}
    ):
        tier = None
    candidates = [cap for cap in (script, tier) if cap is not None]
    if not candidates:
        return None
    return min(candidates)


def primary_starter_keys(players: Iterable[Any]) -> set[str]:
    """Return folded names for each team's RB1, WR1, and TE1.

    A row that already carries ``is_primary_starter`` uses that flag. Otherwise
    the highest-paid active player at each team and position is the starter.
    The optimizer pool has already removed OUT players, so a replacement runner
    such as Sean Tucker after Bucky Irving is OUT becomes the team's RB1.
    """

    pool = list(players)
    explicit: set[str] = set()
    has_explicit = False
    for player in pool:
        if isinstance(player, Mapping):
            value = player.get("is_primary_starter")
        else:
            value = getattr(player, "is_primary_starter", None)
        if value is not None:
            has_explicit = True
            if str(value).strip().casefold() in {"1", "true", "yes", "y"} or value is True:
                name = _player_name(player)
                if name:
                    explicit.add(name_key(name))
    if has_explicit:
        return explicit

    best: dict[tuple[str, str], tuple[float, str]] = {}
    for player in pool:
        position = _position_token(_player_position(player))
        if position not in {"RB", "WR", "TE"}:
            continue
        if _is_hard_excluded(player):
            continue
        name = _player_name(player)
        key = name_key(name)
        if not key:
            continue
        salary = _salary_value(_player_salary(player)) or 0.0
        team = _team_token(_player_team(player))
        group = (team, position)
        current = best.get(group)
        if current is None or salary > current[0]:
            best[group] = (salary, key)
    return {key for _, key in best.values()}


def exposure_cap_map(
    players: Iterable[Any],
    *,
    config: Mapping[str, Any] | None,
    spreads: Mapping[str, Any] | None = None,
    role_flags: Mapping[str, str] | None = None,
    primary_starters: Iterable[str] | None = None,
) -> tuple[dict[str, float], dict[str, str]]:
    """Return ``({name: cap}, {name: reason})`` for the tier and guard caps.

    The cap map holds one entry per affected player. A player who keeps the
    global cap has no entry. The key is the folded player name.
    """

    cfg = exposure_tier_config(config)
    if cfg is None:
        return {}, {}
    pool = list(players)
    if primary_starters is not None:
        starter_keys = {name_key(name) for name in primary_starters if str(name).strip()}
    elif cfg.value_tier_exempt_starters:
        starter_keys = primary_starter_keys(pool)
    else:
        starter_keys = set()
    flags = role_flags or {}
    caps: dict[str, float] = {}
    reasons: dict[str, str] = {}
    for player in pool:
        name = _player_name(player)
        if not name:
            continue
        key = name_key(name)
        position = _player_position(player)
        salary = _player_salary(player)
        team = _player_team(player)
        starter = key in starter_keys
        cap = exposure_cap_for_player(
            position,
            salary,
            team,
            cfg=cfg,
            spreads=spreads,
            role_flags=flags.get(key, ""),
            explicit=cfg.player_overrides,
            name=name,
            primary_starter=starter,
        )
        if cap is None:
            continue
        caps[key] = cap
        reasons[key] = _cap_reason(
            cfg,
            position=position,
            salary=salary,
            team=team,
            spreads=spreads,
            role_flags=flags.get(key, ""),
            explicit=cfg.player_overrides,
            name=name,
            primary_starter=starter,
        )
    return caps, reasons


def override_caps(config: Mapping[str, Any] | None) -> dict[str, float]:
    """Return the folded ``{name: cap}`` explicit override map from the config."""

    block = _exposure_block(config)
    if not block:
        return {}
    return {name_key(name): cap for name, cap in _player_overrides(block.get("player_overrides")).items()}


# Position and fragility caps. They do not change the salary-tier numbers above.
# DST is not a skill tier. 0.12 is 17 lineups in a 149-lineup book.
DEFAULT_DST_POSITION_CAP = 0.12
DEFAULT_BACKUP_QB_CAP = 0.10
DEFAULT_UNPROVEN_QB_CAP = 0.03
DEFAULT_QUESTIONABLE_CAP = 0.12
DEFAULT_QUESTIONABLE_DNP_CAP = 0.08
DEFAULT_SEVERE_WEATHER_CAP = 0.12
_SKILL_POSITIONS = frozenset({"QB", "RB", "WR", "TE"})
_DST_POSITIONS = frozenset({"D", "DEF", "DST"})


def position_caps_from_config(config: Mapping[str, Any] | None) -> dict[str, float]:
    """Return ``{position: cap}`` from ``exposure_tiers.position_caps``.

    The block is read even when salary tiers are off. ``D`` and ``DEF`` use
    the ``DST`` cap.
    """

    block = _exposure_block(config)
    raw = block.get("position_caps")
    if not isinstance(raw, Mapping):
        return {}
    caps: dict[str, float] = {}
    for position, cap in raw.items():
        token = _position_cap_key(position)
        if not token:
            continue
        try:
            caps[token] = float(cap)
        except (TypeError, ValueError):
            continue
    return caps


def fragility_settings(config: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return the fragility block. Missing keys keep the documented defaults."""

    block = _exposure_block(config)
    raw = block.get("fragility")
    if not isinstance(raw, Mapping):
        raw = config.get("fragility") if isinstance(config, Mapping) else None
    raw = raw if isinstance(raw, Mapping) else {}
    return {
        "backup_qb_cap": _float_or(raw.get("backup_qb_cap"), DEFAULT_BACKUP_QB_CAP),
        "questionable_cap": _float_or(raw.get("questionable_cap"), DEFAULT_QUESTIONABLE_CAP),
        "questionable_dnp_cap": _float_or(
            raw.get("questionable_dnp_cap"),
            DEFAULT_QUESTIONABLE_DNP_CAP,
        ),
        "severe_weather_cap": _float_or(raw.get("severe_weather_cap"), DEFAULT_SEVERE_WEATHER_CAP),
        "unproven_qb_cap": _float_or(raw.get("unproven_qb_cap"), DEFAULT_UNPROVEN_QB_CAP),
        "unproven_qb_teams": raw.get("unproven_qb_teams") or [],
        "severe_weather_teams": raw.get("severe_weather_teams") or [],
    }


def fragility_caps_for_players(
    players: Iterable[Any],
    config: Mapping[str, Any] | None,
    *,
    unproven_teams: Iterable[str] = (),
    weather_teams: Iterable[str] = (),
) -> dict[str, float]:
    """Return ``{folded name: cap}`` for players who carry a fragility signal.

    A player with no signal is omitted. ``confirmed_active`` skips the
    Questionable and DNP caps. It does not skip a backup-QB or weather cap.
    """

    settings = fragility_settings(config)
    resolved_unproven = list(unproven_teams) if unproven_teams else list(settings["unproven_qb_teams"])
    resolved_weather = list(weather_teams) if weather_teams else list(settings["severe_weather_teams"])
    unproven = {_team_token(team) for team in resolved_unproven if _team_token(team)}
    weather = {_team_token(team) for team in resolved_weather if _team_token(team)}
    caps: dict[str, float] = {}
    for player in players:
        name = _player_name(player)
        key = name_key(name)
        if not key:
            continue
        if _is_hard_excluded(player):
            continue
        position = _position_token(_player_position(player))
        team = _team_token(_player_team(player))
        candidates: list[float] = []
        if position == "QB" and team in unproven:
            candidates.append(float(settings["unproven_qb_cap"]))
        elif position in _SKILL_POSITIONS and team in unproven:
            candidates.append(float(settings["backup_qb_cap"]))
        if position in _SKILL_POSITIONS and team in weather:
            candidates.append(float(settings["severe_weather_cap"]))
        if not _is_confirmed_active(player):
            status = _player_status(player)
            practice = _player_practice(player)
            if _is_questionable(status) and _practice_is_dnp(practice):
                candidates.append(float(settings["questionable_dnp_cap"]))
            elif _is_questionable(status):
                candidates.append(float(settings["questionable_cap"]))
        if candidates:
            caps[key] = min(candidates)
    return caps


def ownership_share(value: Any) -> float | None:
    """Return projected ownership as a 0–1 share.

    A number above 1 is a percent (``4.2`` is 4.2%). A number at or below 1
    is already a share (``0.042`` is 4.2%). An empty value returns ``None``.
    """

    text = str(value if value is not None else "").strip().replace("%", "").replace(",", "")
    if not text:
        return None
    try:
        number = float(text)
    except (TypeError, ValueError):
        return None
    if number != number or number < 0:
        return None
    if number > 1:
        return number / 100.0
    return number


def ownership_percent_share(value: Any) -> float | None:
    """Parse a projected-ownership column in percentage points (0-100) as a share.

    Projection CSVs store ``Projected Ownership`` like ``"3.6"`` or ``"0.8"``
    meaning 3.6% and 0.8%. ``ownership_share`` treats a bare ``0.8`` as an
    80% share, so the ownership columns need this explicit percent parser.
    """

    text = str(value if value is not None else "").strip().replace("%", "").replace(",", "")
    if not text:
        return None
    try:
        number = float(text)
    except (TypeError, ValueError):
        return None
    if number != number or number < 0:
        return None
    if number > 100.0:
        number = 100.0
    return number / 100.0


def player_ownership_share(player: Any) -> float | None:
    """Return one player's projected ownership share. Return ``None`` when it is absent."""

    if isinstance(player, Mapping):
        lowered = {str(key).strip().lower(): item for key, item in player.items()}
        for key in (
            "projected ownership",
            "projected_ownership",
            "ownership_proj",
            "ownership",
            "own%",
            "own %",
            "proj_own",
            "jev_proj_own",
        ):
            if key in lowered and lowered[key] not in (None, ""):
                return ownership_percent_share(lowered[key])
    for attribute in (
        "projected_ownership",
        "ownership_proj",
        "ownership",
        "proj_own",
        "jev_proj_own",
    ):
        value = getattr(player, attribute, None)
        if value not in (None, ""):
            parsed = ownership_share(value)
            if parsed is not None:
                return parsed
    return None


def low_own_cap_settings(config: Mapping[str, Any] | None) -> tuple[float | None, float]:
    """Return ``(cap, threshold share)``.

    ``cap`` is ``None`` when ``max_exposure_low_own_cap`` is absent. The
    threshold stays 5% unless ``low_own_threshold`` is set.
    """

    block = _exposure_block(config)
    raw = block.get("max_exposure_low_own_cap")
    if raw in (None, "", False):
        return None, DEFAULT_LOW_OWN_THRESHOLD
    try:
        cap = float(raw)
    except (TypeError, ValueError):
        return None, DEFAULT_LOW_OWN_THRESHOLD
    if cap <= 0:
        return None, DEFAULT_LOW_OWN_THRESHOLD
    threshold = ownership_share(block.get("low_own_threshold"))
    if threshold is None:
        threshold = DEFAULT_LOW_OWN_THRESHOLD
    return cap, threshold


def apply_low_ownership_caps(
    merged: dict[str, float],
    reasons: dict[str, str],
    players: Iterable[Any],
    config: Mapping[str, Any] | None,
) -> None:
    """Lower the cap for a player whose projected ownership is under 5%.

    A player with no ownership value is unchanged. This function does not
    raise a cap. The caller applies ``player_overrides`` after this step.
    """

    cap, threshold = low_own_cap_settings(config)
    if cap is None:
        return
    for player in players:
        share = player_ownership_share(player)
        if share is None or share >= threshold:
            continue
        key = name_key(_player_name(player))
        if not key:
            continue
        _tighten(merged, reasons, key, cap, REASON_LOW_OWN)


def tighten_exposure_map(
    merged: dict[str, float],
    reasons: dict[str, str],
    players: Iterable[Any],
    *,
    position_caps: Mapping[str, float] | None = None,
    fragility_caps: Mapping[str, float] | None = None,
) -> None:
    """Lower a cap in place. Do not raise a cap that is already lower."""

    for player in players:
        name = _player_name(player)
        key = name_key(name)
        if not key or not position_caps:
            continue
        token = _position_cap_key(_player_position(player))
        cap = position_caps.get(token)
        if cap is None:
            continue
        _tighten(merged, reasons, key, float(cap), f"position:{token}")
    for key, cap in (fragility_caps or {}).items():
        folded = name_key(key)
        if not folded:
            continue
        _tighten(merged, reasons, folded, float(cap), "fragility")


def _tighten(
    merged: dict[str, float],
    reasons: dict[str, str],
    key: str,
    cap: float,
    reason: str,
) -> None:
    current = merged.get(key)
    if current is not None and float(current) <= cap:
        return
    merged[key] = cap
    reasons[key] = reason


def _position_cap_key(value: Any) -> str:
    token = _position_token(value)
    if token in _DST_POSITIONS:
        return "DST"
    return token


def _float_or(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _is_hard_excluded(player: Any) -> bool:
    return bool(getattr(player, "hard_excluded", False))


def _is_confirmed_active(player: Any) -> bool:
    value = getattr(player, "confirmed_active", False)
    if isinstance(value, str):
        return value.strip().casefold() in {"1", "true", "yes", "y"}
    return bool(value)


def _player_status(player: Any) -> str:
    for attribute in ("effective_status", "fd_status", "injury_status"):
        value = getattr(player, attribute, None)
        if value not in (None, ""):
            return str(value)
    if isinstance(player, Mapping):
        for key in ("effective_status", "injury_status", "Injury Indicator"):
            value = player.get(key)
            if value not in (None, ""):
                return str(value)
    return ""


def _player_practice(player: Any) -> str:
    value = getattr(player, "practice_status", None)
    if value not in (None, ""):
        return str(value)
    if isinstance(player, Mapping):
        return str(player.get("practice_status") or player.get("practice") or "")
    return ""


def _is_questionable(status: Any) -> bool:
    token = str(status or "").strip().upper()
    return token in {"Q", "QUESTIONABLE"} or token.startswith("QUESTIONABLE")


def _practice_is_dnp(status: Any) -> bool:
    text = str(status or "").casefold()
    if "did not participate" in text:
        return True
    parts = re.split(r"[\s/,;|]+", text)
    return "dnp" in parts


def _cap_reason(
    cfg: ExposureTierConfig,
    *,
    position: Any,
    salary: Any,
    team: Any,
    spreads: Mapping[str, Any] | None,
    role_flags: Any,
    explicit: Mapping[str, Any] | float | None,
    name: Any,
    primary_starter: bool = False,
) -> str:
    if _explicit_cap(explicit, name) is not None:
        return REASON_OVERRIDE
    if _has_role_cliff(role_flags):
        return REASON_ROLE_CLIFF
    script = bad_game_script_cap(position, team, spreads, cfg)
    tier = tier_cap(position, salary, cfg)
    if (
        primary_starter
        and cfg.value_tier_exempt_starters
        and tier is not None
        and tier == cfg.value_cap
        and _position_token(position) in {"RB", "WR", "TE"}
    ):
        tier = None
    if script is not None and (tier is None or script <= tier):
        return REASON_RB_BAD_GAME_SCRIPT
    if tier is None:
        return ""
    return tier_reason(position, salary, cfg)


def _exposure_block(config: Mapping[str, Any] | None) -> dict[str, Any]:
    if not config:
        return {}
    block = config.get("exposure_tiers")
    if isinstance(block, Mapping):
        return dict(block)
    if any(
        key in config
        for key in (
            "stud",
            "value",
            "player_overrides",
            "position_caps",
            "fragility",
            "enabled",
            "max_exposure_low_own_cap",
        )
    ):
        return dict(config)
    return {}


def _section(block: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    value = block.get(key)
    return value if isinstance(value, Mapping) else {}


def _player_overrides(value: Any) -> dict[str, float]:
    if not isinstance(value, Mapping):
        return {}
    caps: dict[str, float] = {}
    for name, cap in value.items():
        token = str(name or "").strip()
        if not token:
            continue
        try:
            caps[token] = float(cap)
        except (TypeError, ValueError):
            continue
    return caps


def _explicit_cap(explicit: Mapping[str, Any] | float | None, name: Any) -> float | None:
    if explicit is None:
        return None
    if isinstance(explicit, Mapping):
        key = name_key(name)
        if not key:
            return None
        for candidate, cap in explicit.items():
            if name_key(candidate) == key:
                try:
                    return float(cap)
                except (TypeError, ValueError):
                    return None
        return None
    try:
        return float(explicit)
    except (TypeError, ValueError):
        return None


def _has_role_cliff(role_flags: Any) -> bool:
    if not role_flags:
        return False
    if isinstance(role_flags, str):
        return ROLE_CLIFF_WARNING in role_flags
    return ROLE_CLIFF_WARNING in {str(item).strip() for item in role_flags}


def _position_token(value: Any) -> str:
    return str(value or "").strip().upper()


def _team_token(value: Any) -> str:
    return str(value or "").strip().upper()


def _salary_value(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(str(value).replace("$", "").replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def _spread_value(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _player_name(player: Any) -> str:
    if isinstance(player, Mapping):
        for key in ("full_name", "name", "player_name", "Nickname"):
            value = player.get(key)
            if value not in (None, ""):
                return str(value).strip()
        first = str(player.get("First Name") or player.get("first_name") or "").strip()
        last = str(player.get("Last Name") or player.get("last_name") or "").strip()
        return " ".join(part for part in (first, last) if part).strip()
    for attribute in ("full_name", "name", "player_name"):
        value = getattr(player, attribute, None)
        if value not in (None, ""):
            return str(value).strip()
    return ""


def _player_position(player: Any) -> str:
    if isinstance(player, Mapping):
        for key in ("position", "pos", "fd_position", "Position"):
            value = player.get(key)
            if value not in (None, ""):
                return str(value).strip().upper()
        return ""
    position = getattr(player, "position", None)
    if isinstance(position, (list, tuple)):
        position = position[0] if position else None
    if position not in (None, ""):
        return str(position).strip().upper()
    for attribute in ("pos", "fd_position"):
        value = getattr(player, attribute, None)
        if value not in (None, ""):
            return str(value).strip().upper()
    positions = getattr(player, "positions", None)
    if positions:
        return str(list(positions)[0]).strip().upper()
    return ""


def _player_salary(player: Any) -> Any:
    if isinstance(player, Mapping):
        for key in ("salary", "fd_salary", "Salary"):
            value = player.get(key)
            if value not in (None, ""):
                return value
        return None
    return getattr(player, "salary", None)


def _player_team(player: Any) -> str:
    if isinstance(player, Mapping):
        for key in ("team", "Team", "team_raw"):
            value = player.get(key)
            if value not in (None, ""):
                return str(value).strip().upper()
        return ""
    return str(getattr(player, "team", "") or "").strip().upper()
