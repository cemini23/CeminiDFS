"""Week 13 postmortem guards: exposure, thin WR, team aliases, and pre-lock flags."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pandas as pd

from ceminidfs.data.availability import (
    SlatePlayer,
    _exposure_text,
    build_prelock_gate,
    fold_person,
    high_total_dst_warnings,
    questionable_qb_dnp_warnings,
    thin_team_exposure_warnings,
)
from ceminidfs.export.lineup_report import format_lineup_report
from ceminidfs.export.optimize import (
    is_thin_role_wr,
    merged_exposure_overrides,
    select_with_exposure_caps,
)
from ceminidfs.pipeline.fade_coverage import (
    format_soft_fade_review,
    main as fade_main,
    normalize_actuals_teams,
    normalize_team_abbr,
    team_coverage,
)

SALARY_HEADER = (
    "Id,Position,First Name,Nickname,Last Name,FPPG,Played,Salary,Game,Team,"
    "Opponent,Injury Indicator,Injury Details,Tier,,,Roster Position"
)
LINEUP_HEADER = "QB,RB,RB,WR,WR,WR,TE,FLEX,DEF"


def _player(
    name: str,
    team: str,
    pos: str,
    projection: str,
    *,
    status: str = "",
    practice: str = "",
    opp_total: str = "",
    ceiling: str = "",
    role: str = "",
    salary: str = "5000",
) -> SlatePlayer:
    return SlatePlayer(
        player_id=name,
        name=name,
        team_raw=team,
        team=team,
        pos=pos,
        salary=salary,
        proj_fd_pts=projection,
        ownership_proj="",
        fd_status=status,
        effective_status=status,
        practice_status=practice,
        opp_implied_total=opp_total,
        ceiling=ceiling,
        role_flags=role,
    )


def _write_salary(path: Path, rows: list[tuple[str, str, str, int]]) -> Path:
    lines = [SALARY_HEADER]
    for index, (name, team, game, salary) in enumerate(rows, start=1):
        home, away = game.split("@")
        opp = away if home == team else home
        lines.append(
            f"{index},QB,{name},{name},{name},10.0,1,{salary},{game},{team},{opp},,,,"
            ",,QB/FLEX"
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _write_lineups(path: Path, names: list[str]) -> Path:
    seats = list(names) + [""] * (9 - len(names))
    path.write_text(LINEUP_HEADER + "\n" + ",".join(seats[:9]) + "\n", encoding="utf-8")
    return path


def _actuals(rows: list[tuple[str, str, float]]) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {"player_name": name, "team": team, "fd_actual": points, "position": "WR"}
            for name, team, points in rows
        ]
    )


def test_player_exposure_cap_stops_at_30_percent() -> None:
    star = SimpleNamespace(full_name="Star RB", team="KC", positions=["RB"])
    lineups = [SimpleNamespace(players=[star]) for _ in range(10)]

    selected = select_with_exposure_caps(lineups, 10, max_exposure=0.30)

    assert len(selected) == 3


def test_thin_role_wr_cap_defaults_to_15_percent_and_keeps_questionable() -> None:
    punt = SimpleNamespace(full_name="Punt WR", positions=["WR"], role_flags="thin-role", fppg=3.5)
    questionable = SimpleNamespace(
        full_name="Q WR",
        positions=["WR"],
        injury_status="Questionable",
        role_flags="",
    )

    assert is_thin_role_wr(punt, {"punt wr": "thin-role"}) is True
    assert is_thin_role_wr(questionable) is False
    caps, reasons = merged_exposure_overrides(
        [punt, questionable],
        None,
        0.30,
        role_flags={"punt wr": "non-starter"},
    )

    assert caps["punt wr"] == 0.15
    assert reasons["punt wr"] == "thin_role_wr"
    assert "q wr" not in caps
    assert questionable.injury_status == "Questionable"


def test_thin_role_markers_and_explicit_override() -> None:
    low_floor = SimpleNamespace(full_name="Value WR", positions=["WR"], starter="no")
    assert is_thin_role_wr(low_floor, {"value wr": "low-floor value play"}) is True

    capped, _reasons = merged_exposure_overrides(
        [low_floor],
        None,
        0.30,
        role_flags={"value wr": "low-floor value play"},
        thin_wr_cap=0.10,
    )
    assert capped["value wr"] == 0.10

    raised, reasons = merged_exposure_overrides(
        [low_floor],
        None,
        0.30,
        exposure_config={
            "enabled": False,
            "stud": {"cap": 0.35},
            "player_overrides": {"Value WR": 0.40},
        },
        role_flags={"value wr": "low-floor value play"},
    )
    assert raised["value wr"] == 0.40
    assert reasons["value wr"] == "override"


def test_thin_wr_cap_limits_a_150_lineup_book_to_22() -> None:
    punt = SimpleNamespace(full_name="Punt WR", team="HOU", positions=["WR"])
    lineups = [SimpleNamespace(players=[punt]) for _ in range(40)]

    selected = select_with_exposure_caps(
        lineups,
        150,
        max_exposure=0.30,
        exposure_overrides={"Punt WR": 0.15},
    )

    assert len(selected) == 22


def test_concentration_section_flags_a_low_ceiling_skill_player() -> None:
    punt = SimpleNamespace(
        full_name="Punt WR",
        team="HOU",
        positions=["WR"],
        fppg=4.2,
        ceiling=6.1,
        role_flags="thin-role",
    )
    star = SimpleNamespace(full_name="Star QB", team="KC", positions=["QB"], fppg=20.0)
    heavy = [SimpleNamespace(players=[punt, star]) for _ in range(4)]
    other = [SimpleNamespace(players=[star]) for _ in range(6)]

    text = format_lineup_report(heavy + other)

    assert "Concentration (players at or above 20%)" in text
    assert "Punt WR" in text
    assert "LOW-CEILING" in text
    assert "proj 4.20" in text
    assert "ceiling 6.10" in text
    assert "role thin-role" in text


def test_team_alias_pairs_join_actuals(tmp_path: Path, monkeypatch) -> None:
    pairs = (
        (("JAC", "JAX"), ("WAS", "WSH"), ("LA", "LAR")),
        (("JAX", "JAC"), ("WSH", "WAS"), ("LAR", "LA")),
    )
    for salary_codes, actual_codes in (
        (("JAC", "WAS", "LA"), ("JAX", "WSH", "LAR")),
        (("JAX", "WSH", "LAR"), ("JAC", "WAS", "LA")),
    ):
        assert pairs
        salary = _write_salary(
            tmp_path / f"salary-{salary_codes[0]}.csv",
            [
                ("Jag One", salary_codes[0], f"{salary_codes[0]}@{salary_codes[1]}", 5000),
                ("Comm One", salary_codes[1], f"{salary_codes[0]}@{salary_codes[1]}", 5000),
                ("Rams One", salary_codes[2], f"{salary_codes[2]}@ARI", 5000),
            ],
        )
        lineups = _write_lineups(tmp_path / f"lineups-{salary_codes[0]}.csv", [])
        frame = _actuals(
            [
                ("Jag One", actual_codes[0], 21.0),
                ("Comm One", actual_codes[1], 19.0),
                ("Rams One", actual_codes[2], 22.0),
            ]
        )

        def fake_points(pbp: pd.DataFrame, season: int, week: int, rows: pd.DataFrame = frame) -> pd.DataFrame:
            return rows

        monkeypatch.setattr(
            "ceminidfs.pipeline.fade_coverage.actual_week_fantasy_points",
            fake_points,
        )
        coverage = team_coverage(13, salary, lineups, season=2026, pbp=frame)
        by_team = coverage.set_index("team")
        assert set(by_team.index) == {"JAX", "LAR", "WSH"}
        assert by_team.loc["JAX", "top_scorer_name"] == "Jag One"
        assert by_team.loc["WSH", "top_scorer_name"] == "Comm One"
        assert by_team.loc["LAR", "top_scorer_name"] == "Rams One"
        assert "JAX, LAR, WSH" in format_soft_fade_review(coverage) or set(
            format_soft_fade_review(coverage).split(": ")[-1].split(", ")
        ) == {"JAX", "LAR", "WSH"}


def test_normalize_team_abbr_pairs_and_actuals_frame() -> None:
    assert normalize_team_abbr("JAC") == normalize_team_abbr("JAX") == "JAX"
    assert normalize_team_abbr("WAS") == normalize_team_abbr("WSH") == "WSH"
    assert normalize_team_abbr("LA") == normalize_team_abbr("LAR") == "LAR"
    frame = normalize_actuals_teams(
        pd.DataFrame({"team": ["JAC", "WAS", "LA", "JAX", "WSH", "LAR"], "fd_actual": [1, 2, 3, 4, 5, 6]})
    )
    assert list(frame["team"]) == ["JAX", "WSH", "LAR", "JAX", "WSH", "LAR"]


def test_fade_main_prints_zero_exposure_without_actuals(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    salary = _write_salary(
        tmp_path / "salary.csv",
        [("Only One", "KC", "KC@BUF", 5000)],
    )
    lineups = _write_lineups(tmp_path / "entries.csv", [])

    def boom(season: int) -> pd.DataFrame:
        raise FileNotFoundError("missing pbp cache")

    monkeypatch.setattr("ceminidfs.pipeline.fade_coverage.load_season_pbp", boom)
    code = fade_main(
        [
            "--season",
            "2026",
            "--week",
            "13",
            "--salary",
            str(salary),
            "--lineups",
            str(lineups),
            "--out-dir",
            str(tmp_path / "out"),
        ]
    )
    captured = capsys.readouterr()

    assert code == 0
    assert "soft-fade review: zero-exposure slate teams: KC" in captured.out
    report = (tmp_path / "out" / "fade-coverage-w13.md").read_text(encoding="utf-8")
    assert "## Soft-fade review" in report
    assert "zero-exposure slate teams: KC" in report


def test_questionable_qb_dnp_warns_and_does_not_drop() -> None:
    starter = _player(
        "Starter QB",
        "NE",
        "QB",
        "18",
        status="Questionable",
        practice="Did Not Participate",
    )
    backup = _player("Backup QB", "NE", "QB", "8")
    healthy = _player("Healthy QB", "KC", "QB", "20", status="Questionable", practice="Full")
    players = [starter, backup, healthy]
    lineups = [["Starter QB", "Backup QB"], ["Healthy QB"]]

    warnings = questionable_qb_dnp_warnings(players, _resolved(players, lineups), 2)
    text = "\n".join(warnings)

    assert "QUESTIONABLE_QB_DNP: Starter QB (NE)" in text
    assert "Did Not Participate" in text
    assert "Backup QB in 1/2" in text
    assert "Flag only." in text
    assert "Healthy QB" not in text
    assert starter.hard_excluded is False


def test_thin_team_and_high_total_dst_are_flag_only() -> None:
    hidden = _player("Hidden WR", "DAL", "WR", "16", salary="8000")
    cheap = _player("Cheap WR", "DAL", "WR", "4", salary="4000")
    used = _player("Used WR", "KC", "WR", "12")
    defense = _player("DAL DST", "DAL", "DST", "7", opp_total="24.0")
    safe = _player("KC DST", "KC", "DST", "8", opp_total="23.9")
    idle = _player("BUF DST", "BUF", "DST", "9", opp_total="30.0")
    players = [hidden, cheap, used, defense, safe, idle]
    # 1 of 11 lineups is under the 10% team share. DAL DST stays rostered.
    lineups = [["Used WR", "DAL DST"]] + [["Used WR", "KC DST"] for _ in range(10)]
    resolved = _resolved(players, lineups)

    thin = "\n".join(thin_team_exposure_warnings(players, resolved, len(lineups)))
    high = "\n".join(high_total_dst_warnings(players, resolved, len(lineups)))

    assert "THIN_TEAM_EXPOSURE: DAL is in 1/11" in thin
    assert "THIN_TEAM_EXPOSURE: BUF is in 0/11" in thin
    assert "Hidden WR" in thin
    assert "THIN_TEAM_EXPOSURE: KC" not in thin
    assert "HIGH_TOTAL_DST: DAL DST (DAL)" in high
    assert "24.0" in high
    assert "Flag only." in high
    assert "KC DST" not in high
    assert "BUF DST" not in high
    assert defense.hard_excluded is False


def test_concentration_and_qb_mean_land_in_the_exposure_report() -> None:
    quarterback = _player("Starter QB", "KC", "QB", "18", ceiling="24")
    punt = _player("Punt WR", "KC", "WR", "4.0", ceiling="6", role="thin-role")
    other = _player("Other WR", "BUF", "WR", "12")
    players = [quarterback, punt, other]
    lineups = [
        ["Starter QB", "Punt WR"],
        ["Starter QB", "Punt WR"],
        ["Other WR"],
    ]
    report = _exposure_text(
        "2026-12-06",
        3,
        [],
        [],
        title="exposure summary",
        pool_players=players,
        lineups=lineups,
    )

    assert "CONCENTRATION: Punt WR WR is in 2/3" in report
    assert "LOW-CEILING" in report
    assert "role thin-role" in report
    assert "mean_lineup_score" in report
    assert "| Starter QB | KC | 2 |" in report


def _resolved(players: list[SlatePlayer], lineups: list[list[str]]):
    from ceminidfs.data.availability import _resolve_lineups

    return _resolve_lineups(players, lineups)


_SALARY_HEADER = "Id,Nickname,Position,Team,Salary,FPPG,Injury Indicator"


def _write_text(path: Path, text: str) -> Path:
    path.write_text(text.strip() + "\n", encoding="utf-8")
    return path


def test_name_join_strips_suffix_punctuation_and_ogletree_alias(tmp_path: Path) -> None:
    assert fold_person("Kyle Pitts Sr.") == fold_person("Kyle Pitts")
    assert fold_person("Tre' Harris") == fold_person("Tre Harris")
    assert fold_person("Drew Ogletree") == fold_person("Andrew Ogletree")
    assert fold_person("Deebo Samuel Sr.") == fold_person("Deebo Samuel")

    salary = _write_text(
        tmp_path / "salary.csv",
        f"""
{_SALARY_HEADER}
1,Kyle Pitts Sr.,TE,ATL,6000,12,
2,Tre' Harris,WR,LAC,4500,8,
3,Drew Ogletree,TE,IND,4000,6,
4,Deebo Samuel Sr.,WR,WAS,7000,14,
5,Patrick Mahomes,QB,KC,8000,20,
""",
    )
    scratch = _write_text(
        tmp_path / "injuries.csv",
        """
name,team,status
Kyle Pitts,ATL,OUT
Tre Harris,LAC,OUT
Andrew Ogletree,IND,OUT
Deebo Samuel,WAS,OUT
""",
    )

    gate = build_prelock_gate(salary, scratch_csv=scratch)
    by_name = {player.name: player for player in gate.players}

    for name in ("Kyle Pitts Sr.", "Tre' Harris", "Drew Ogletree", "Deebo Samuel Sr."):
        player = by_name[name]
        assert player.hard_excluded is True
        assert player.exclude_reason == "scratch_status"
        assert player.name == name
    assert by_name["Patrick Mahomes"].hard_excluded is False


def test_untagged_players_missing_from_whitelist_are_excluded(
    tmp_path: Path, capsys
) -> None:
    salary = _write_text(
        tmp_path / "salary.csv",
        f"""
{_SALARY_HEADER}
1,Dameon Pierce,RB,CHI,4000,4,
2,Devin Singletary,RB,NYG,4500,5,
3,Cody Schrader,RB,DEN,4000,3,
4,Dare Ogunbowale,RB,HOU,4000,3,
5,Nate Carter,RB,KC,4000,3,
6,Kyle Pitts Sr.,TE,ATL,6000,12,
7,Patrick Mahomes,QB,KC,8000,20,
8,Tagged WR,WR,DAL,5000,9,Q
9,Chiefs,DST,KC,3500,7,
""",
    )
    whitelist = _write_text(
        tmp_path / "active_roster_whitelist_2026-12-14.csv",
        """
name,team
Kyle Pitts,ATL
Patrick Mahomes,KC
""",
    )

    gate = build_prelock_gate(salary, roster_whitelist_csv=whitelist)
    logged = capsys.readouterr().err
    by_name = {player.name: player for player in gate.players}

    for name in (
        "Dameon Pierce",
        "Devin Singletary",
        "Cody Schrader",
        "Dare Ogunbowale",
        "Nate Carter",
    ):
        player = by_name[name]
        assert player.hard_excluded is True
        assert player.exclude_reason == "not_on_active_roster"
        assert name in logged
    assert "active roster whitelist: excluded 5 untagged players" in logged
    assert by_name["Kyle Pitts Sr."].hard_excluded is False
    assert by_name["Patrick Mahomes"].hard_excluded is False
    assert by_name["Tagged WR"].hard_excluded is False
    assert by_name["Chiefs"].hard_excluded is False
