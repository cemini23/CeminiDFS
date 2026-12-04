from types import SimpleNamespace

import pytest

from ceminidfs.export.lineup_report import (
    format_lineup_report,
    lineup_stack_badges,
    player_exposure_rows,
)
from ceminidfs.export.optimize import (
    LINEUP_HEADERS,
    _te_def_pair_message,
    filter_te_def_pairs,
    te_def_pair,
)
from ceminidfs.export.stack_rules import (
    apply_locks_and_excludes,
    max_repeating_from_uniques,
    offense_vs_dst_pairs,
    parse_stack_rule,
    parse_stack_rules,
    players_below_floor,
    rbs_by_team,
    resolve_repeating_players,
)


def test_parse_qb_and_team_and_game_pair():
    qb = parse_stack_rule("qb:3")
    assert qb.kind == "qb_stack"
    assert qb.size == 3

    team = parse_stack_rule("jac:3")
    assert team.kind == "team"
    assert team.team == "JAX"
    assert team.size == 3

    pair = parse_stack_rule("CIN3-TB2")
    assert pair.kind == "game_pair"
    assert pair.teams == (("CIN", 3), ("TB", 2))

    colon_pair = parse_stack_rule("CIN:3-TB:2")
    assert colon_pair.teams == (("CIN", 3), ("TB", 2))


def test_parse_random_game_and_rb_dst():
    split = parse_stack_rule("3-2")
    assert split.kind == "game"
    assert split.size == 5
    assert split.min_from_team == 2

    game = parse_stack_rule("game:5")
    assert game.size == 5
    assert game.min_from_team == 1

    dst = parse_stack_rule("rb+dst")
    assert dst.kind == "rb_dst"

    wr = parse_stack_rule("wr:2")
    assert wr.kind == "position"
    assert wr.positions == ("WR",)


def test_parse_stack_rules_splits_pipe_tokens():
    specs = parse_stack_rules(["qb:3|CIN3-TB2"])
    assert [spec.kind for spec in specs] == ["qb_stack", "game_pair"]
    assert specs[0].size == 3
    assert specs[1].teams == (("CIN", 3), ("TB", 2))

    repeated = parse_stack_rules(["qb:3", "CIN3-TB2"])
    assert [(spec.kind, spec.raw) for spec in repeated] == [
        ("qb_stack", "qb:3"),
        ("game_pair", "CIN3-TB2"),
    ]


def test_parse_stack_rule_rejects_empty_and_junk():
    with pytest.raises(ValueError, match="empty"):
        parse_stack_rule("  ")
    with pytest.raises(ValueError, match="expected"):
        parse_stack_rule("stack-hard")


def _player(name: str, team: str, positions: list[str], opp: str | None = None) -> SimpleNamespace:
    game = None
    if opp:
        game = SimpleNamespace(home_team=team, away_team=opp)
    return SimpleNamespace(full_name=name, team=team, positions=positions, game_info=game)


def test_lineup_stack_badges_qb_and_bring_back():
    lineup = SimpleNamespace(
        players=[
            _player("Joe Burrow", "CIN", ["QB"], "TB"),
            _player("Ja'Marr Chase", "CIN", ["WR"], "TB"),
            _player("Tee Higgins", "CIN", ["WR"], "TB"),
            _player("Mike Evans", "TB", ["WR"], "CIN"),
            _player("Bucky Irving", "TB", ["RB"], "CIN"),
        ]
    )

    badges = lineup_stack_badges(lineup)

    assert "QB+2 CIN" in badges
    assert "BRING-BACK TB x2" in badges
    assert "GAME CIN-TB 3-2" in badges
    assert "CHALK-QB-WR-WR" in badges


def test_exposure_and_report_text():
    chase = _player("Ja'Marr Chase", "CIN", ["WR"], "TB")
    burrow = _player("Joe Burrow", "CIN", ["QB"], "TB")
    lineups = [
        SimpleNamespace(players=[burrow, chase], salary_costs=59500, fantasy_points_projection=120.4),
        SimpleNamespace(players=[chase], salary_costs=59000, fantasy_points_projection=110.0),
    ]

    rows = player_exposure_rows(lineups)
    assert rows[0][0] == "Ja'Marr Chase"
    assert rows[0][1] == 2
    assert rows[0][2] == 1.0

    text = format_lineup_report(lineups, stacks=["qb:3"], locks=["Ja'Marr Chase"], excludes=["Alvin Kamara"])
    assert "Stacks: qb:3" in text
    assert "Locks: Ja'Marr Chase" in text
    assert "100%" in text
    assert "Ja'Marr Chase" in text


def test_uniques_math_classic_and_showdown():
    assert max_repeating_from_uniques(len(LINEUP_HEADERS["fanduel"]), 3) == 6
    assert max_repeating_from_uniques(len(LINEUP_HEADERS["fanduel_showdown"]), 3) == 3
    assert resolve_repeating_players(slate_size=9, max_repeating_players=7, uniques=3) == 6
    assert resolve_repeating_players(slate_size=9, max_repeating_players=4, uniques=None) == 4
    with pytest.raises(ValueError, match="uniques"):
        max_repeating_from_uniques(9, -1)


def test_offense_vs_dst_pairs_skip_empty_opponent():
    dst = _player("Patriots", "NE", ["DST"])
    wr = _player("Jaxon Smith-Njigba", "SEA", ["WR"], "NE")
    assert offense_vs_dst_pairs([dst, wr]) == []


def test_offense_vs_dst_pairs_are_pairwise_not_giant_group():
    dst = _player("Seahawks", "SEA", ["DST"], "NE")
    wr = _player("A.J. Brown", "NE", ["WR"], "SEA")
    qb = _player("Drake Maye", "NE", ["QB"], "SEA")
    teammate = _player("Jaxon Smith-Njigba", "SEA", ["WR"], "NE")
    opp_dst = _player("Patriots", "NE", ["DST"], "SEA")

    pairs = offense_vs_dst_pairs([dst, wr, qb, teammate, opp_dst])
    names = {(left.full_name, right.full_name) for left, right in pairs}

    assert ("Seahawks", "A.J. Brown") in names
    assert ("Seahawks", "Drake Maye") in names
    assert ("Seahawks", "Jaxon Smith-Njigba") not in names
    assert ("Seahawks", "Patriots") not in names
    assert ("Patriots", "Jaxon Smith-Njigba") in names


def test_rbs_by_team_and_projection_floor_skip_locked():
    price = _player("Jadarian Price", "SEA", ["RB"], "NE")
    walker = _player("Kenneth Walker", "SEA", ["RB"], "NE")
    stevenson = _player("Rhamondre Stevenson", "NE", ["RB"], "SEA")
    price.fppg = 19.8
    walker.fppg = 5.0
    stevenson.fppg = 17.5

    grouped = rbs_by_team([price, walker, stevenson])
    assert {player.full_name for player in grouped["SEA"]} == {"Jadarian Price", "Kenneth Walker"}
    assert {player.full_name for player in grouped["NE"]} == {"Rhamondre Stevenson"}

    dropped = players_below_floor([price, walker, stevenson], floor=10.0, locked=[walker])
    assert dropped == []
    dropped = players_below_floor([price, walker, stevenson], floor=10.0, locked=[])
    assert dropped == [walker]


def test_one_rb_per_team_adds_a_group_with_max_one(monkeypatch: pytest.MonkeyPatch):
    from ceminidfs.export.stack_rules import apply_pool_constraints

    class _Group:
        def __init__(self, players: list[object], max_from_group: int | None = None) -> None:
            self.players = list(players)
            self.max_from_group = max_from_group

    monkeypatch.setattr("ceminidfs.export.stack_rules.PlayersGroup", _Group)
    allen = _player("Braelon Allen", "NYJ", ["RB"], "MIA")
    hall = _player("Breece Hall", "NYJ", ["RB"], "MIA")
    groups: list[_Group] = []
    pool = SimpleNamespace(
        locked_players=[],
        all_players=[allen, hall],
        filtered_players=[allen, hall],
    )
    optimizer = SimpleNamespace(player_pool=pool, add_players_group=groups.append)

    apply_pool_constraints(optimizer, one_rb_per_team=True)

    assert len(groups) == 1
    assert groups[0].max_from_group == 1
    assert {player.full_name for player in groups[0].players} == {"Braelon Allen", "Breece Hall"}


def test_report_lists_build_flags_when_set():
    chase = _player("Ja'Marr Chase", "CIN", ["WR"], "TB")
    text = format_lineup_report(
        [SimpleNamespace(players=[chase])],
        no_offense_vs_dst=True,
        one_rb_per_team=True,
        projection_floor=8.0,
        uniques=3,
    )
    assert "Build: no-offense-vs-dst, one-rb-per-team, projection-floor=8.0, uniques=3" in text


def test_exclude_not_in_pool_raises_by_default():
    removed: list[object] = []
    pool = SimpleNamespace(
        get_player_by_id=lambda _query: None,
        get_player_by_name=lambda _query: (_ for _ in ()).throw(KeyError("missing")),
        all_players=[],
        remove_player=removed.append,
        lock_player=lambda _player: None,
    )
    optimizer = SimpleNamespace(player_pool=pool)

    with pytest.raises(ValueError, match="exclude not found in pool"):
        apply_locks_and_excludes(optimizer, excludes=["A.J. Brown"])

    assert removed == []


def test_exclude_already_out_of_pool_skips_when_allowed(capsys):
    pool = SimpleNamespace(
        get_player_by_id=lambda _query: None,
        get_player_by_name=lambda _query: (_ for _ in ()).throw(KeyError("missing")),
        all_players=[],
        remove_player=lambda _player: None,
        lock_player=lambda _player: None,
    )
    optimizer = SimpleNamespace(player_pool=pool)

    locks, excludes = apply_locks_and_excludes(
        optimizer,
        excludes=["A.J. Brown"],
        allow_missing=True,
    )

    assert locks == []
    assert excludes == []
    captured = capsys.readouterr()
    assert "already out of the pool" in captured.err
    assert "A.J. Brown" in captured.err


def _skill_slot(name: str, position: str) -> SimpleNamespace:
    return SimpleNamespace(
        full_name=name,
        lineup_position=position,
        positions=[position],
        original_positions=[position],
    )


def _te_def_lineup(tight_end: str, defense: str) -> SimpleNamespace:
    return SimpleNamespace(
        players=[
            _skill_slot("Quarterback One", "QB"),
            _skill_slot(tight_end, "TE"),
            _skill_slot(defense, "DEF"),
        ]
    )


def test_te_def_pair_filter_keeps_the_first_unique_pair():
    same = _te_def_lineup("Travis Kelce", "KC Chiefs")
    repeated = _te_def_lineup("Travis Kelce", "KC Chiefs")
    new_defense = _te_def_lineup("Travis Kelce", "Buffalo Bills")
    new_tight_end = _te_def_lineup("Dalton Kincaid", "KC Chiefs")

    kept, repeated_pair = filter_te_def_pairs(
        [same, repeated, new_defense, new_tight_end],
        3,
        "fanduel",
    )

    assert kept == [same, new_defense, new_tight_end]
    assert repeated_pair == ("travis kelce", "kc chiefs")
    assert te_def_pair(same, "fanduel") == ("travis kelce", "kc chiefs")


def test_te_def_pair_filter_reports_the_repeated_pair_when_short():
    same = _te_def_lineup("Travis Kelce", "KC Chiefs")
    repeated = _te_def_lineup("Travis Kelce", "KC Chiefs")

    kept, repeated_pair = filter_te_def_pairs([same, repeated], 2, "fanduel")

    assert kept == [same]
    message = _te_def_pair_message(repeated_pair, len(kept), 2)
    assert "travis kelce" in message
    assert "kc chiefs" in message
