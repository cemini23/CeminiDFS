"""Week 14 gate fixes: reserve list, T-90, caps, check b, and core risk."""

from __future__ import annotations

import csv
from pathlib import Path

from ceminidfs.data.availability import (
    SlatePlayer,
    build_prelock_gate,
    core_concentration_warnings,
    is_reserve_list_status,
)
from ceminidfs.export.exposure_tiers import fragility_caps_for_players
from ceminidfs.export.optimize import merged_exposure_overrides
from ceminidfs.export.prelock_bundle import bundle_issues, bundle_ok


def _write(path: Path, text: str) -> Path:
    path.write_text(text.strip() + "\n", encoding="utf-8")
    return path


def _player(
    name: str,
    team: str,
    pos: str,
    *,
    status: str = "",
    practice: str = "",
    proj: str = "12.0",
    confirmed: bool = False,
) -> SlatePlayer:
    return SlatePlayer(
        player_id=f"id-{name}",
        name=name,
        team_raw=team,
        team=team,
        pos=pos,
        salary="6000",
        proj_fd_pts=proj,
        ownership_proj="",
        fd_status=status,
        effective_status=status,
        practice_status=practice,
        confirmed_active=confirmed,
    )


def test_reserve_injured_questionable_is_excluded_and_listed(tmp_path: Path) -> None:
    salary = _write(
        tmp_path / "2026-12-13_fd_sun.csv",
        """
Id,Nickname,Position,Team,Salary,FPPG,Injury Indicator,Roster Status
137707-1,Samson Ebukam,LB,IND,4000,2.0,Q,Reserve/Injured
137707-2,Darren Waller,TE,CAR,4500,8.0,Q,
137707-3,Justin Herbert,QB,LAC,8000,20.0,,
""",
    )

    gate = build_prelock_gate(salary)
    by_name = {player.name: player for player in gate.players}

    assert is_reserve_list_status("Designated for Return")
    assert is_reserve_list_status("Designated to Return")
    assert by_name["Samson Ebukam"].hard_excluded is True
    assert by_name["Samson Ebukam"].exclude_reason == "reserve_list"
    assert by_name["Samson Ebukam"].player_id in gate.banned_ids
    assert by_name["Darren Waller"].hard_excluded is False
    assert by_name["Justin Herbert"].hard_excluded is False
    assert gate.reserve_conflicts[0]["name"] == "Samson Ebukam"
    assert gate.reserve_conflicts[0]["report_status"] == "Q"


def test_questionable_dnp_is_a_t90_alert_and_a_lower_cap(tmp_path: Path) -> None:
    salary = _write(
        tmp_path / "2026-12-13_fd_sun.csv",
        """
Id,Nickname,Position,Team,Salary,FPPG,Injury Indicator,Practice
137707-9,Darren Waller,TE,CAR,4500,8.0,Q,DNP/DNP/DNP
137707-8,Active Guy,WR,CAR,5000,9.0,Q,DNP,1
137707-7,Limited Guy,WR,CAR,5100,9.0,Q,LP
""",
    )
    # The third data row needs a confirmed_active column. Rewrite with it.
    salary = _write(
        tmp_path / "2026-12-13_fd_sun.csv",
        """
Id,Nickname,Position,Team,Salary,FPPG,Injury Indicator,Practice,Confirmed Active
137707-9,Darren Waller,TE,CAR,4500,8.0,Q,DNP/DNP/DNP,
137707-8,Active Guy,WR,CAR,5000,9.0,Q,DNP/LP/FP,yes
137707-7,Limited Guy,WR,CAR,5100,9.0,Q,LP,
""",
    )

    gate = build_prelock_gate(salary, questionable_dnp_cap=0.08)
    names = {row["name"] for row in gate.t90_alerts}
    assert names == {"Darren Waller"}
    assert all(player.hard_excluded is False for player in gate.players)

    caps = fragility_caps_for_players(gate.players, {"exposure_tiers": {"enabled": False}})
    assert caps["darren waller"] == 0.08
    assert "active guy" not in caps
    assert caps["limited guy"] == 0.12


def test_explicit_override_beats_a_fragility_cap() -> None:
    overrides, reasons = merged_exposure_overrides(
        [{"name": "DeVonta Smith", "position": "WR", "salary": "7700", "team": "PHI"}],
        gates=None,
        max_exposure=0.20,
        exposure_config={
            "enabled": False,
            "player_overrides": {"DeVonta Smith": 0.35},
        },
        fragility_caps={"devonta smith": 0.10},
    )

    assert overrides["devonta smith"] == 0.35
    assert reasons["devonta smith"] == "override"


def test_core_report_flags_a_backup_qb_skill_player_above_15_percent() -> None:
    player = _player("DeVonta Smith", "PHI", "WR", proj="14.0")
    other = _player("Other Back", "PHI", "RB", proj="10.0")
    resolved = [[player]] * 4 + [[other]] + [[None]] * 5

    warnings = core_concentration_warnings(
        [player, other],
        resolved,
        10,
        unproven_teams={"PHI"},
    )

    assert any("CORE_CONCENTRATION: DeVonta Smith" in line and "backup-qb" in line for line in warnings)
    assert not any("Other Back" in line for line in warnings)


def test_check_b_rejects_fanduel_fppg_and_accepts_diy(tmp_path: Path) -> None:
    bundle = tmp_path / "recap_bundle_2026-12-13"
    bundle.mkdir()
    (bundle / "_src_fd_sun.csv").write_text(
        "Id,Nickname,FPPG\n137707-1,Andy Dalton,5.71\n",
        encoding="utf-8",
    )
    (bundle / "_src_lineups.csv").write_text("QB\n137707-1:Andy Dalton\n", encoding="utf-8")
    (bundle / "exposure_report_2026-12-13.md").write_text("# report\n", encoding="utf-8")
    (bundle / "prelock_roster_snapshot_2026-12-13.csv").write_text(
        "lineup,slot,fd_id,name,team,pos\n1,QB,137707-1,Andy Dalton,ATL,QB\n",
        encoding="utf-8",
    )
    (bundle / "projections_2026-12-13.csv").write_text(
        "player_id,proj_fd_pts,projection_source\n137707-1,5.71,fanduel_fppg\n",
        encoding="utf-8",
    )

    failed = bundle_issues(bundle, "2026-12-13")
    assert failed["b"]
    assert bundle_ok(failed) is False

    (bundle / "projections_2026-12-13.csv").write_text(
        "player_id,proj_fd_pts,projection_source\n137707-1,11.40,diy\n",
        encoding="utf-8",
    )
    passed = bundle_issues(bundle, "2026-12-13")
    assert passed["a"] == ""
    assert passed["b"] == ""
    assert bundle_ok(passed) is True


def test_expected_entries_fails_when_the_book_is_short(tmp_path: Path) -> None:
    bundle = tmp_path / "recap_bundle_2026-12-13"
    bundle.mkdir()
    (bundle / "_src_fd_sun.csv").write_text(
        "Id,Nickname,FPPG\n137707-1,Andy Dalton,5.71\n",
        encoding="utf-8",
    )
    (bundle / "projections_2026-12-13.csv").write_text(
        "player_id,proj_fd_pts,projection_source\n137707-1,11.40,diy\n",
        encoding="utf-8",
    )
    (bundle / "exposure_report_2026-12-13.md").write_text("# report\n", encoding="utf-8")
    (bundle / "prelock_roster_snapshot_2026-12-13.csv").write_text(
        "lineup,slot,fd_id,name,team,pos\n1,QB,137707-1,Andy Dalton,ATL,QB\n",
        encoding="utf-8",
    )
    lineups = bundle / "_src_lineups.csv"
    lineups.write_text(
        "QB\n" + "\n".join(f"137707-1:Andy Dalton" for _ in range(149)) + "\n",
        encoding="utf-8",
    )

    short = bundle_issues(bundle, "2026-12-13", expected_entries=150)
    assert "149" in short["f"]
    assert "150" in short["f"]
    assert "LINEUP SHORT" in short["f"]
    assert bundle_ok(short) is False

    lineups.write_text(
        "QB\n" + "\n".join("137707-1:Andy Dalton" for _ in range(150)) + "\n",
        encoding="utf-8",
    )
    full = bundle_issues(bundle, "2026-12-13", expected_entries=150)
    assert full["f"] == ""
    assert bundle_ok(full) is True
    assert "f" not in bundle_issues(bundle, "2026-12-13")


def test_snapshot_keeps_the_exact_fanduel_id(tmp_path: Path) -> None:
    from ceminidfs.data.availability import PrelockGate, write_prelock_roster_snapshot

    player = _player("Justin Herbert", "LAC", "QB")
    player.player_id = "137707-50"
    gate = PrelockGate(
        players=[player],
        banned_ids=frozenset(),
        banned_names=frozenset(),
        slate_date="2026-12-13",
        questionable_policy="keep",
    )
    lineups = tmp_path / "lineups.csv"
    lineups.write_text(
        "QB,RB,RB,WR,WR,WR,TE,FLEX,DEF\n137707-50:Justin Herbert,,,,,,,,\n",
        encoding="utf-8",
    )

    path = write_prelock_roster_snapshot(gate, lineups, tmp_path)
    rows = list(csv.DictReader(path.open(encoding="utf-8")))

    assert rows[0]["fd_id"] == "137707-50"
    assert rows[0]["name"] == "Justin Herbert"
    assert rows[0]["slot"] == "QB"
    assert rows[0]["team"] == "LAC"
