import csv
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

pytest.importorskip("pydfs_lineup_optimizer")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ceminidfs.export.normalize import normalize_csv
from ceminidfs.export.optimize import (
    _is_tiny_slate,
    _relax_tiny_slate_limits,
    generate_lineups,
    optimize_lineups,
)
from ceminidfs.export.stack_rules import nfl_positions


def test_is_tiny_slate_false_for_six_team_pool():
    optimizer = SimpleNamespace(
        player_pool=SimpleNamespace(available_teams=["KC", "BUF", "PHI", "DAL", "DET", "GB"])
    )

    assert _is_tiny_slate(optimizer) is False


def test_relax_tiny_slate_limits_skips_main_slate():
    class Settings:
        max_from_one_team = 4
        min_teams = 3

    optimizer = SimpleNamespace(
        player_pool=SimpleNamespace(available_teams=["KC", "BUF", "PHI", "DAL", "DET", "GB"]),
        settings=Settings(),
    )

    _relax_tiny_slate_limits(optimizer, "fanduel")

    assert optimizer.settings.max_from_one_team == 4
    assert optimizer.settings.min_teams == 3


def test_classic_qb3_stack_composition(tmp_path: Path):
    salary_path = Path(__file__).resolve().parent / "fixtures" / "synthetic_fd_slate.csv"
    players_path = tmp_path / "players.csv"
    normalize_csv(salary_path, players_path, site="fanduel")

    lineups = generate_lineups(
        players_path,
        site="fanduel",
        count=1,
        stacks=["qb:3"],
        max_exposure=1.0,
        min_salary=0,
    )

    assert lineups
    for lineup in lineups:
        qbs = [player for player in lineup.players if "QB" in nfl_positions(player)]
        assert len(qbs) == 1
        qb = qbs[0]
        wr_te = [
            player
            for player in lineup.players
            if player.team == qb.team and nfl_positions(player) & {"WR", "TE"}
        ]
        assert len(wr_te) >= 2


def test_questionable_player_stays_eligible_and_can_lock(tmp_path: Path):
    salary_path = Path(__file__).resolve().parent / "fixtures" / "synthetic_fd_slate.csv"
    marked = tmp_path / "salary_q.csv"
    with salary_path.open(encoding="utf-8-sig") as src, marked.open("w", newline="", encoding="utf-8") as dest:
        reader = csv.DictReader(src)
        writer = csv.DictWriter(dest, fieldnames=list(reader.fieldnames or []))
        writer.writeheader()
        for row in reader:
            if row.get("Nickname") == "Isiah Pacheco":
                row["Injury Indicator"] = "Q"
            writer.writerow(row)

    players_path = tmp_path / "players.csv"
    normalize_csv(marked, players_path, site="fanduel")
    rows = list(csv.DictReader(players_path.open(encoding="utf-8-sig")))
    pacheco = next(row for row in rows if row.get("Last Name") == "Pacheco")
    assert pacheco.get("Injury Indicator") == "Q"

    lineups = generate_lineups(
        players_path,
        site="fanduel",
        count=1,
        locks=["Isiah Pacheco"],
        max_exposure=1.0,
        min_salary=0,
    )

    assert lineups
    for lineup in lineups:
        names = {player.full_name for player in lineup.players}
        assert "Isiah Pacheco" in names


def test_player_exposure_cap_refuses_a_short_book(tmp_path: Path):
    """A book that cannot meet the requested count raises and writes nothing."""
    salary_path = Path(__file__).resolve().parent / "fixtures" / "synthetic_fd_slate.csv"
    players_path = tmp_path / "players.csv"
    normalize_csv(salary_path, players_path, site="fanduel")

    real_lineups = generate_lineups(
        players_path,
        site="fanduel",
        count=1,
        max_exposure=1.0,
        min_salary=0,
    )
    assert len(real_lineups) == 1
    template = real_lineups[0]

    import ceminidfs.export.optimize as opt_module

    out_csv = tmp_path / "lineups.csv"
    with (
        patch.object(opt_module, "_optimize_or_raise", return_value=[template] * 10),
        pytest.raises(ValueError, match=r"wrote 3 lineups; requested 10"),
    ):
        optimize_lineups(
            players_path,
            out_csv,
            site="fanduel",
            count=10,
            max_exposure=0.3,
            max_team_exposure=0.4,
            min_salary=0,
        )

    assert not out_csv.exists()
    assert not out_csv.with_name("lineups_fanduel_upload.csv").exists()


def test_top_up_names_stop_at_the_player_cap():
    from ceminidfs.export.sim_rerank import _names_at_cap, _without_saturated_cores

    blocked = _names_at_cap(
        [["A", "B"], ["A", "C"]],
        10,
        0.5,
        {"A": 0.2},
    )
    assert blocked == ["A"]

    kept = _without_saturated_cores(
        [["A", "B", "C", "D", "E"]],
        [["A", "B", "C", "D", "E", "F"], ["G", "H", "I", "J", "K", "L"]],
        1,
    )
    assert kept == [["G", "H", "I", "J", "K", "L"]]


def test_exposure_fill_keeps_two_lineups_the_greedy_pass_blocks():
    from ceminidfs.export.optimize import select_with_exposure_caps

    lineups = [["A", "B"], ["A"], ["B"]]

    selected = select_with_exposure_caps(lineups, 2, max_exposure=0.5)

    assert selected == [["A"], ["B"]]


def test_search_exposure_stays_on_the_written_book():
    """A 500-lineup search for a 150-lineup book stops a 0.10 player at 15 uses."""

    from ceminidfs.export.optimize import (
        _apply_solver_exposure_hatch,
        _scale_min_exposure_to_book,
    )

    class Player:
        def __init__(self, name: str, min_exposure: float | None = None):
            self.full_name = name
            self.min_exposure = min_exposure
            self.max_exposure = None

    class Optimizer:
        def __init__(self, players: list[Player]):
            self.player_pool = type("Pool", (), {"all_players": players})()

    capped = Player("Dak Prescott")
    forced = Player("Joe Burrow", min_exposure=0.10)
    optimizer = Optimizer([capped, forced])

    _apply_solver_exposure_hatch(
        optimizer,
        {"dak prescott": 0.10},
        book_count=150,
        request_n=500,
    )
    _scale_min_exposure_to_book(optimizer, 150, 500)

    assert capped.max_exposure == 15 / 500
    assert forced.min_exposure == 15 / 500
    # Same book and search size does not change the floor.
    forced.min_exposure = 0.10
    _scale_min_exposure_to_book(optimizer, 150, 150)
    assert forced.min_exposure == 0.10


def test_pydfs_exposure_stops_at_the_book_cap():
    """0.35 of 25 is 8 uses. pydfs must block the 9th use."""

    from ceminidfs.export.optimize import _pydfs_exposure_for_book

    exposure = _pydfs_exposure_for_book(0.35, 25, 25)
    assert exposure == 8 / 25
    assert _pydfs_exposure_for_book(0.35, 25, 75) == 8 / 75
    # pydfs blocks when exposure <= used / n.
    assert not (exposure <= 7 / 25)
    assert exposure <= 8 / 25
    assert _pydfs_exposure_for_book(1.0, 25, 75) == 1.0
    assert _pydfs_exposure_for_book(None, 25, 75) is None


def test_short_candidate_pool_keeps_lineups_built_before_the_stop():
    """A candidate search may stop before the request. Keep the lineups."""

    from ceminidfs.export.optimize import _optimize_or_raise

    class GenerateLineupException(Exception):
        pass

    class Optimizer:
        def optimize(self, **kwargs):
            del kwargs
            yield "one"
            yield "two"
            raise GenerateLineupException("max_repeating_lineup")

    assert _optimize_or_raise(Optimizer(), n=10, allow_short=True) == ["one", "two"]
    with pytest.raises(ValueError, match="could not build lineups"):
        _optimize_or_raise(Optimizer(), n=10, allow_short=False)


def test_generate_lineups_default_max_exposure_is_030():
    import inspect
    from ceminidfs.export.optimize import DEFAULT_MAX_EXPOSURE, generate_lineups

    sig = inspect.signature(generate_lineups)
    default = sig.parameters["max_exposure"].default
    assert default == DEFAULT_MAX_EXPOSURE
    assert default == 0.30
