"""The short-slate profile and its pre-upload validation."""

from __future__ import annotations

import csv
from argparse import Namespace
from pathlib import Path

import pytest

from ceminidfs.cli import _apply_short_slate, main
from ceminidfs.config import load_config
from ceminidfs.export.exposure_tiers import exposure_tier_config

pytest.importorskip("pydfs_lineup_optimizer")

TEAMS = ("CHI", "DET", "PHI", "DAL", "KC", "BUF")
ROSTER = (
    ("QB", 8000, 20),
    ("RB", 7000, 15),
    ("RB", 6500, 12),
    ("WR", 7500, 16),
    ("WR", 7000, 14),
    ("WR", 6500, 12),
    ("TE", 6500, 12),
    ("D", 4500, 8),
    ("WR", 6000, 11),
)
HEADER = [
    "Id",
    "First Name",
    "Last Name",
    "Position",
    "Team",
    "Salary",
    "FPPG",
    "Game",
    "Injury Indicator",
]


def test_short_slate_merge_replaces_the_ten_game_caps() -> None:
    config = load_config(profile="gpp")

    _apply_short_slate(config, Namespace(short_slate=True))

    assert config["max_exposure"] == pytest.approx(0.65)
    assert config["min_salary"] == 57500
    assert config["uniques"] == 2
    # Legacy flat salary tiers are off. The simulation portfolio selector owns
    # lineup construction with max_exposure as a light sanity bound.
    assert exposure_tier_config(config) is None
    assert config["sim_rerank"]["enabled"] is True
    assert config["sim_rerank"]["mode"] == "portfolio"
    assert config["sim_rerank"]["candidates"] >= 2500
    assert config["sim_rerank"]["field_size"] >= 2500
    assert config["sim_rerank"]["n_iterations"] >= 10000
    assert config["gates"]["core"]["enabled"] is False
    assert config["gates"]["low_ceiling"]["enabled"] is True
    assert config["gates"]["exposure_hatch"]["enabled"] is False


def test_eight_game_short_slate_routes_through_new_pipeline_and_clean_defaults() -> None:
    from ceminidfs.export.exposure_tiers import fragility_settings
    from ceminidfs.orchestrator.run import _portfolio_selection_enabled

    short = load_config(profile="gpp")
    _apply_short_slate(short, Namespace(short_slate=True))

    assert short["vegas_anchor"]["enabled"] is True
    assert short["ownership"]["enabled"] is True
    assert short["ownership"]["calibration_path"]
    assert _portfolio_selection_enabled(short) is True
    assert exposure_tier_config(short) is None

    for config in (load_config(), load_config(profile="gpp"), short):
        fragility = fragility_settings(config)
        assert fragility["unproven_qb_teams"] == []
        assert fragility["severe_weather_teams"] == []


def test_eight_game_slate_keeps_primary_starter_exemption_and_stack_filter() -> None:
    from ceminidfs.config import load_config as load_profile
    from ceminidfs.export.exposure_tiers import exposure_cap_map
    from ceminidfs.export.stack_quality import (
        derive_primary_pass_catchers,
        lineup_stack_violation,
    )

    teams = [f"T{i:02d}" for i in range(16)]
    players = []
    for team in teams:
        players.extend(
            [
                {"name": f"{team} QB", "team": team, "position": "QB", "salary": "7000", "Projected Ownership": "8.0"},
                {"name": f"{team} WR1", "team": team, "position": "WR", "salary": "5200", "Projected Ownership": "9.0"},
                {"name": f"{team} WR2", "team": team, "position": "WR", "salary": "5100", "Projected Ownership": "7.0"},
                {"name": f"{team} WR3", "team": team, "position": "WR", "salary": "4000", "Projected Ownership": "1.0"},
                {"name": f"{team} TE1", "team": team, "position": "TE", "salary": "5000", "Projected Ownership": "8.0"},
                {"name": f"{team} TE2", "team": team, "position": "TE", "salary": "4000", "Projected Ownership": "0.4"},
                {"name": f"{team} RB1", "team": team, "position": "RB", "salary": "5400", "Projected Ownership": "10.0"},
                {"name": f"{team} RB2", "team": team, "position": "RB", "salary": "4000", "Projected Ownership": "1.0"},
                {"name": f"{team} DEF", "team": team, "position": "DST", "salary": "4000", "Projected Ownership": "2.0"},
            ]
        )
    # Use the short-slate tier block with tiers enabled to check the exemption.
    tiers = dict(load_profile(profile="gpp")["short_slate"]["exposure_tiers"])
    tiers["enabled"] = True
    caps, _reasons = exposure_cap_map(players, config={"exposure_tiers": tiers})
    for team in teams:
        assert f"{team.lower()} rb1" not in caps
        assert f"{team.lower()} wr1" not in caps
        assert f"{team.lower()} te1" not in caps
        assert caps[f"{team.lower()} wr2"] == pytest.approx(0.20)
        assert caps[f"{team.lower()} rb2"] == pytest.approx(0.20)

    allowed, banned, _details = derive_primary_pass_catchers(players)
    assert {"t00 wr1", "t00 wr2", "t00 te1", "t00 rb1"} <= allowed["T00"]
    assert "t00 te2" in banned
    assert "t00 wr3" not in allowed["T00"]
    good = [
        {"name": "T00 QB", "team": "T00", "pos": "QB"},
        {"name": "T00 WR1", "team": "T00", "pos": "WR"},
    ]
    bad = [
        {"name": "T00 QB", "team": "T00", "pos": "QB"},
        {"name": "T00 TE2", "team": "T00", "pos": "TE"},
    ]
    assert lineup_stack_violation(good, allowed, required=1) is None
    assert lineup_stack_violation(bad, allowed, required=1) is not None


def test_plain_gpp_profile_is_unchanged() -> None:
    config = load_config(profile="gpp")

    assert config["max_exposure"] == pytest.approx(0.20)
    tiers = exposure_tier_config(config)
    assert tiers is not None
    assert tiers.stud_cap == pytest.approx(0.35)
    assert tiers.mid_cap == pytest.approx(0.20)
    assert tiers.value_cap == pytest.approx(0.12)
    assert config.get("uniques") is None
    assert config.get("min_salary") != 57500
    assert config["gates"]["core"]["enabled"] is True


def _write_slate(path: Path) -> Path:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(HEADER)
        for team_index, team in enumerate(TEAMS):
            opponent = TEAMS[(team_index + 1) % len(TEAMS)]
            game = f"{team}@{opponent} 12:30PM ET"
            for slot, (position, salary, fppg) in enumerate(ROSTER):
                player_id = f"134251-{team_index * 100 + slot + 1}"
                first = team
                last = f"{position}{slot}"
                writer.writerow(
                    [
                        player_id,
                        first,
                        last,
                        position,
                        team,
                        salary + team_index * 150,
                        fppg + team_index * 0.7,
                        game,
                        "",
                    ]
                )
    return path


def _fake_stage(bundle: Path, cells: str):
    def _run(csv_path, out_path, count, config):
        (bundle / "_src_lineups.csv").write_text(
            "QB,RB,RB,WR,WR,WR,TE,FLEX,DEF\n" + cells + "\n", encoding="utf-8"
        )
        Path(out_path).write_text("QB,RB,RB,WR,WR,WR,TE,FLEX,DEF\n", encoding="utf-8")
        return Path(out_path)

    return _run


def test_short_slate_cli_applies_config_and_validates(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    players = _write_slate(tmp_path / "players.csv")
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    seen: dict = {}

    def _run(csv_path, out_path, count, config):
        seen.update(config)
        return _fake_stage(bundle, "134251-1,134251-2,134251-3,134251-4,134251-5,134251-6,134251-7,134251-8,134251-9")(
            csv_path, out_path, count, config
        )

    monkeypatch.setattr("ceminidfs.cli._run_optimize", _run)

    code = main(
        [
            "optimize",
            "--csv",
            str(players),
            "--out",
            str(tmp_path / "lineups.csv"),
            "--profile",
            "gpp",
            "--short-slate",
            "--count",
            "1",
            "--final-count",
            "1",
            "--recap-bundle-dir",
            str(bundle),
            "--expected-count",
            "1",
        ]
    )

    captured = capsys.readouterr()
    assert code == 0, captured.err
    assert seen["max_exposure"] == pytest.approx(0.65)
    assert seen["min_salary"] == 57500
    assert seen["uniques"] == 2
    assert seen["gates"]["core"]["enabled"] is False
    assert seen["exposure_tiers"]["enabled"] is False
    assert seen["sim_rerank"]["mode"] == "portfolio"
    assert seen["sim_rerank"]["candidates"] >= 2500


def test_short_slate_cli_refuses_a_bad_upload_book(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    players = _write_slate(tmp_path / "players.csv")
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    monkeypatch.setattr(
        "ceminidfs.cli._run_optimize",
        _fake_stage(
            bundle,
            "999-1,134251-2,134251-3,134251-4,134251-5,134251-6,134251-7,134251-8,134251-9",
        ),
    )

    code = main(
        [
            "optimize",
            "--csv",
            str(players),
            "--out",
            str(tmp_path / "lineups.csv"),
            "--profile",
            "gpp",
            "--short-slate",
            "--count",
            "1",
            "--final-count",
            "1",
            "--recap-bundle-dir",
            str(bundle),
            "--expected-count",
            "1",
        ]
    )

    captured = capsys.readouterr()
    assert code == 1
    assert "upload not ready" in captured.err
