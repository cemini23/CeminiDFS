"""Simulation-driven GPP portfolio selection.

The old solver optimized 150 lineups directly under rigid flat caps. This module
generates a larger candidate pool with the Vegas-anchored projections, simulates
correlated slate outcomes, builds a synthetic field from calibrated ownership,
and selects the best 150-lineup portfolio with light exposure sanity bounds.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import numpy as np
import pandas as pd

from ceminidfs.models.simulate import simulate_fd_points_copula

from ._sim_kernel import lineup_totals as _kernel_lineup_totals
from ._sim_kernel import use_sim_kernel
from .optimize import generate_lineups, write_lineup_rows

ENTRY_COST = 0.05

# Rank bands from the top of the field and the average payout in the $30K
# FanDuel Pooch Punt structure (entry $0.05). Both Week 14 and Week 15 share
# this payout shape. The top band stops at 0.04% (1 of 2,500 field lineups),
# the finest tail the synthetic field can resolve.
DEFAULT_PAYOUT_BANDS: list[tuple[float, float]] = [
    (0.0004, 20.0),
    (0.001, 1.2),
    (0.01, 0.41),
    (0.05, 0.19),
    (0.10, 0.12),
    (0.26, 0.10),
    (0.46, 0.09),
]

DEFAULT_MAX_EXPOSURE = 0.55


def _frame_from_rows(rows: Iterable[Mapping[str, Any]] | pd.DataFrame) -> pd.DataFrame:
    if isinstance(rows, pd.DataFrame):
        frame = rows.reset_index(drop=True).copy()
    else:
        frame = pd.DataFrame([dict(row) for row in rows])
    if frame.empty:
        return frame
    if "player_id" not in frame.columns:
        for key in ("Id", "id", "fd_id"):
            if key in frame.columns:
                frame["player_id"] = frame[key].astype(str)
                break
    if "fd_projection" not in frame.columns:
        for key in ("proj_final", "proj_fd_pts", "projection", "FPPG"):
            if key in frame.columns:
                frame["fd_projection"] = pd.to_numeric(frame[key], errors="coerce").fillna(0.0)
                break
    if "position" not in frame.columns:
        for key in ("Position", "pos", "fd_position"):
            if key in frame.columns:
                frame["position"] = frame[key]
                break
    if "team" not in frame.columns and "Team" in frame.columns:
        frame["team"] = frame["Team"]
    if "opp" not in frame.columns:
        for key in ("opponent", "Opponent", "opp"):
            if key in frame.columns:
                frame["opp"] = frame[key]
                break
    frame["position"] = frame["position"].astype(str).str.upper().replace(
        {"D": "DEF", "DEF": "DEF", "DST": "DEF"}
    )
    frame["player_id"] = frame["player_id"].astype(str)
    frame["fd_projection"] = pd.to_numeric(frame["fd_projection"], errors="coerce").fillna(0.0)
    return frame


def simulate_outcomes(
    rows: Iterable[Mapping[str, Any]] | pd.DataFrame,
    *,
    n_sims: int = 10000,
    seed: int = 20261220,
) -> tuple[pd.DataFrame, np.ndarray]:
    """Return the player frame and simulated FanDuel points (players x sims)."""

    frame = _frame_from_rows(rows)
    if frame.empty:
        return frame, np.empty((0, n_sims), dtype=float)
    if "game" not in frame.columns:
        game = []
        for row in frame.to_dict(orient="records"):
            team = str(row.get("team") or "")
            opp = str(row.get("opp") or "")
            game.append(f"{min(team, opp)}@{max(team, opp)}" if team and opp else team)
        frame["game"] = game
    sim_frame = pd.DataFrame(
        {
            "player_id": frame["player_id"].astype(str),
            "fd_projection": frame["fd_projection"].astype(float),
            "team": frame["team"].fillna("").astype(str),
            "position": frame["position"].astype(str),
            "opp": frame.get("opp", pd.Series("", index=frame.index)).fillna("").astype(str),
            "game": frame["game"].fillna("").astype(str),
        }
    )
    matrix = simulate_fd_points_copula(
        sim_frame,
        n_iterations=int(n_sims),
        seed=int(seed),
        site="fanduel",
    )
    return frame, matrix


def sample_synthetic_field(
    frame: pd.DataFrame,
    ownership: Sequence[float],
    *,
    n_lineups: int = 2500,
    seed: int = 20261220,
    salary_cap: int = 60000,
    max_per_team: int = 4,
    max_attempts: int = 200000,
) -> np.ndarray:
    """Sample field lineups from calibrated position ownership marginals.

    Returns an integer matrix ``(n_lineups, 9)`` of row indexes. Each lineup
    holds 1 QB, 1 DST, 1 TE base slot, plus RB/WR slots and one FLEX slot.
    The FLEX split matches the observed ownership mass (RB/WR/TE).
    """

    rng = np.random.default_rng(int(seed))
    own = np.asarray(list(ownership), dtype=float)
    positions = frame["position"].astype(str).str.upper().to_numpy()
    salaries = pd.to_numeric(frame.get("salary", frame.get("Salary", 0)), errors="coerce").fillna(0.0).to_numpy()
    teams = frame.get("team", pd.Series("", index=frame.index)).astype(str).to_numpy()

    position_rows: dict[str, np.ndarray] = {}
    position_weights: dict[str, np.ndarray] = {}
    for pos in ("QB", "RB", "WR", "TE", "DEF"):
        rows = np.flatnonzero((positions == pos) & (own > 0.0))
        if pos == "DEF":
            rows = np.flatnonzero(
                np.isin(positions, ["DEF", "DST", "D"]) & (own >= 0.0)
            )
        if len(rows) == 0:
            raise ValueError(f"synthetic field has no {pos} players with ownership")
        weights = own[rows].astype(float)
        weights = np.where(weights > 0, weights, 1e-6)
        position_rows[pos] = rows
        position_weights[pos] = weights / weights.sum()

    base_counts = {"QB": 1, "RB": 2, "WR": 3, "TE": 1, "DEF": 1}
    extra_mass = {
        pos: max(0.0, float(own[position_rows[pos]].sum()) - 100.0 * base_counts[pos])
        for pos in ("RB", "WR", "TE")
    }
    extra_total = sum(extra_mass.values())
    if extra_total <= 0.0:
        flex_probs = {"RB": 0.55, "WR": 0.40, "TE": 0.05}
    else:
        flex_probs = {pos: extra_mass[pos] / extra_total for pos in extra_mass}
    flex_positions = ["RB", "WR", "TE"]
    flex_weights = np.asarray([flex_probs[pos] for pos in flex_positions], dtype=float)

    def draw(position: str, count: int, used: set[int]) -> list[int]:
        pool = position_rows[position]
        weights = position_weights[position].copy()
        available = np.asarray([row for row in pool if int(row) not in used])
        if len(available) < count:
            return []
        available_weights = weights[np.isin(pool, available)]
        chosen: list[int] = []
        remaining = list(available)
        remaining_weights = available_weights.copy()
        for _ in range(count):
            total = float(remaining_weights.sum())
            if total <= 0.0 or not remaining:
                return []
            pick = int(rng.choice(len(remaining), p=remaining_weights / total))
            chosen.append(int(remaining[pick]))
            remaining.pop(pick)
            remaining_weights = np.delete(remaining_weights, pick)
        return chosen

    lineups: list[list[int]] = []
    attempts = 0
    while len(lineups) < int(n_lineups) and attempts < int(max_attempts):
        attempts += 1
        used: set[int] = set()
        picks: list[int] = []
        for pos in ("QB", "RB", "WR", "TE", "DEF"):
            chosen = draw(pos, base_counts[pos], used)
            if not chosen:
                picks = []
                break
            picks.extend(chosen)
            used.update(chosen)
        if not picks:
            continue
        flex_pos = str(rng.choice(flex_positions, p=flex_weights / flex_weights.sum()))
        flex = draw(flex_pos, 1, used)
        if not flex:
            continue
        picks.extend(flex)
        if float(salaries[picks].sum()) > float(salary_cap):
            continue
        if max_per_team and teams[picks].astype(str).tolist():
            counts: dict[str, int] = {}
            ok = True
            for row in picks:
                team = str(teams[row])
                counts[team] = counts.get(team, 0) + 1
                if counts[team] > int(max_per_team):
                    ok = False
                    break
            if not ok:
                continue
        lineups.append(picks)
    if len(lineups) < int(n_lineups):
        # Fall back to whatever legal lineups we collected; repeating the last
        # lineup is safer than failing a replay on a tight salary cap.
        while lineups and len(lineups) < int(n_lineups):
            lineups.append(list(lineups[len(lineups) % len(lineups)]))
    if not lineups:
        raise RuntimeError("could not sample any synthetic field lineups")
    return np.asarray(lineups, dtype=np.int32)


def lineup_total_matrix(
    sim_matrix: np.ndarray,
    index_matrix: np.ndarray,
    *,
    chunk: int = 64,
) -> np.ndarray:
    """Sum simulated player rows for each lineup. Returns ``(M, n_sims)`` float32.

    Uses the Rust scoring kernel (``lineup_totals``) in chunks when it is
    available and falls back to NumPy when the kill switch is set.
    """

    indices = np.asarray(index_matrix, dtype=np.int64)
    if indices.ndim != 2:
        raise ValueError("index_matrix must be 2D")
    n_lineups, _ = indices.shape
    n_sims = sim_matrix.shape[1]
    output = np.empty((n_lineups, n_sims), dtype=np.float32)
    matrix = np.ascontiguousarray(sim_matrix, dtype=np.float64)
    use_kernel = use_sim_kernel()
    for start in range(0, n_lineups, max(1, int(chunk))):
        stop = min(start + max(1, int(chunk)), n_lineups)
        sub_indices = indices[start:stop]
        if use_kernel:
            try:
                groups = [[int(index) for index in row] for row in sub_indices]
                flat, _lengths = _kernel_lineup_totals(matrix, groups)
                block = np.asarray(flat, dtype=np.float32).reshape(stop - start, n_sims)
                output[start:stop] = block
                continue
            except Exception:
                use_kernel = False
        block = matrix[sub_indices, :].sum(axis=1)
        output[start:stop] = block.astype(np.float32)
    return output


def field_thresholds(
    field_totals: np.ndarray,
    payout_bands: Sequence[tuple[float, float]] = DEFAULT_PAYOUT_BANDS,
) -> np.ndarray:
    """Return a ``(n_bands, n_sims)`` score threshold matrix."""

    fractions = np.asarray([1.0 - float(band[0]) for band in payout_bands], dtype=float)
    thresholds = np.quantile(field_totals.astype(np.float64), fractions, axis=0)
    return thresholds.astype(np.float32)


def candidate_metrics(
    candidate_totals: np.ndarray,
    thresholds: np.ndarray,
    payout_bands: Sequence[tuple[float, float]] = DEFAULT_PAYOUT_BANDS,
    *,
    entry_cost: float = ENTRY_COST,
    top1_fraction: float = 0.01,
    chunk: int = 100,
) -> pd.DataFrame:
    """Return simulated ROI, payout, and tail hit probabilities per candidate."""

    payouts = np.asarray([float(band[1]) for band in payout_bands], dtype=float)
    fractions = [float(band[0]) for band in payout_bands]
    if top1_fraction not in fractions:
        top1_index = len(fractions) - 1
    else:
        top1_index = fractions.index(top1_fraction)
    n_candidates = candidate_totals.shape[0]
    expected_payout = np.zeros(n_candidates, dtype=float)
    top1 = np.zeros(n_candidates, dtype=float)
    cash = np.zeros(n_candidates, dtype=float)
    for start in range(0, n_candidates, max(1, int(chunk))):
        stop = min(start + max(1, int(chunk)), n_candidates)
        block = candidate_totals[start:stop]
        probabilities = [
            (block >= thresholds[k][None, :]).mean(axis=1) for k in range(len(payouts))
        ]
        payout_vector = payouts[-1] * probabilities[-1]
        for k in range(len(payouts) - 1):
            payout_vector = payout_vector + (payouts[k] - payouts[k + 1]) * probabilities[k]
        expected_payout[start:stop] = payout_vector
        top1[start:stop] = probabilities[top1_index]
        # Cash threshold is the loosest band (top 46%).
        cash[start:stop] = probabilities[-1]
    roi = expected_payout / float(entry_cost) - 1.0
    return pd.DataFrame(
        {
            "expected_payout": expected_payout,
            "sim_roi": roi,
            "top1_prob": top1,
            "cash_prob": cash,
        }
    )


def select_portfolio(
    lineup_signatures: Sequence[tuple[str, ...]],
    lineup_player_ids: Sequence[Sequence[str]],
    metrics: Mapping[str, np.ndarray] | pd.DataFrame,
    *,
    final_count: int = 150,
    max_exposure: float = DEFAULT_MAX_EXPOSURE,
    max_repeating_players: int | None = None,
) -> list[int]:
    """Greedy select the best unique lineups under a light player exposure cap."""

    if isinstance(metrics, pd.DataFrame):
        score = metrics["expected_payout"].to_numpy(dtype=float)
    else:
        score = np.asarray(metrics["expected_payout"], dtype=float)
    cap = max(1, int(math.floor(float(max_exposure) * int(final_count) + 1e-9)))
    order = np.argsort(-score)
    selected: list[int] = []
    counts: dict[str, int] = {}
    seen: set[tuple[str, ...]] = set()
    selected_sets: list[set[str]] = []
    for index in order:
        if len(selected) >= int(final_count):
            break
        signature = lineup_signatures[int(index)]
        if signature in seen:
            continue
        players = [str(player_id) for player_id in lineup_player_ids[int(index)]]
        if any(counts.get(player, 0) + 1 > cap for player in players):
            continue
        player_set = set(players)
        if max_repeating_players is not None and any(
            len(player_set & prior) > int(max_repeating_players) for prior in selected_sets
        ):
            continue
        selected.append(int(index))
        seen.add(signature)
        selected_sets.append(player_set)
        for player in players:
            counts[player] = counts.get(player, 0) + 1
    if len(selected) < int(final_count):
        for index in order:
            if len(selected) >= int(final_count):
                break
            if int(index) in selected:
                continue
            signature = lineup_signatures[int(index)]
            if signature in seen:
                continue
            players = [str(player_id) for player_id in lineup_player_ids[int(index)]]
            player_set = set(players)
            if max_repeating_players is not None and any(
                len(player_set & prior) > int(max_repeating_players) for prior in selected_sets
            ):
                continue
            selected.append(int(index))
            seen.add(signature)
            selected_sets.append(player_set)
    return selected


def build_candidate_lineups(
    csv_path: str,
    count: int,
    *,
    stacks: Sequence[str] = ("qb:2",),
    qb_starters: Mapping[str, str] | str | None = None,
    excludes: Iterable[str] | None = None,
    min_salary: int = 59400,
) -> list[Any]:
    """Generate a large candidate pool with anchored projections and safety rules."""

    return generate_lineups(
        csv_path,
        site="fanduel",
        count=int(count),
        min_salary=min_salary,
        max_exposure=1.0,
        stacks=list(stacks),
        excludes=list(excludes or []),
        max_repeating_players=None,
        one_rb_per_team=True,
        qb_starters=qb_starters,
        require_count=False,
        thin_wr_cap=1.0,
    )


def lineup_signature(lineup: Any) -> tuple[str, ...]:
    players = getattr(lineup, "players", lineup)
    names = []
    for player in players:
        if isinstance(player, Mapping):
            names.append(str(player.get("name") or player.get("player_id") or "").lower())
        elif isinstance(player, str):
            names.append(str(player).lower())
        else:
            names.append(str(getattr(player, "full_name", "") or "").lower())
    return tuple(sorted(names))


def lineup_ids(lineup: Any) -> list[str]:
    players = getattr(lineup, "players", lineup)
    ids: list[str] = []
    for player in players:
        if isinstance(player, Mapping):
            ids.append(str(player.get("player_id") or player.get("Id") or ""))
        elif isinstance(player, str):
            ids.append(str(player))
        else:
            ident = getattr(player, "id", None)
            if ident in (None, ""):
                ident = getattr(player, "player_id", "")
            ids.append(str(ident))
    return ids


def generate_candidate_pool(
    frame: pd.DataFrame,
    *,
    n_lineups: int,
    primary_allowed_by_team: Mapping[str, Iterable[str]],
    sim_matrix: np.ndarray | None = None,
    seed: int = 20261220,
    salary_cap: int = 60000,
    min_salary: int = 0,
    max_per_team: int = 4,
    one_rb_per_team: bool = True,
    min_stack_partners: int = 1,
) -> list[list[dict[str, str]]]:
    """Build a large candidate pool fast with randomized greedy construction.

    Each candidate uses a simulated slate outcome (blended with the anchored
    projection) as player values, then fills FanDuel slots greedily under the
    salary cap, max-per-team rule, one RB per team, and the primary QB stack.
    Returned lineups are lists of ``{"player_id", "name", "position", "team"}``.
    """

    rng = np.random.default_rng(int(seed))
    n_players = len(frame)
    if n_players == 0:
        return []
    positions = frame["position"].astype(str).str.upper().replace({"D": "DEF", "DST": "DEF"}).to_numpy()
    teams = frame["team"].astype(str).to_numpy()
    names = (
        frame["name"].astype(str).to_numpy()
        if "name" in frame.columns
        else frame["player_id"].astype(str).to_numpy()
    )
    salaries = pd.to_numeric(frame.get("salary", frame.get("Salary", 0)), errors="coerce").fillna(0.0).to_numpy(dtype=float)
    projections = pd.to_numeric(frame.get("fd_projection", 0.0), errors="coerce").fillna(0.0).to_numpy(dtype=float)
    player_ids = frame["player_id"].astype(str).to_numpy()
    primary_ids: dict[str, set[str]] = {}
    folded_names = [" ".join(str(name).strip().lower().split()) for name in names]
    for team, allowed in primary_allowed_by_team.items():
        allowed_set = {" ".join(str(name).strip().lower().split()) for name in allowed}
        primary_ids[str(team).strip().upper()] = {
            player_ids[i] for i in range(n_players) if folded_names[i] in allowed_set
        }

    pools = {
        pos: np.flatnonzero(positions == pos)
        for pos in ("QB", "RB", "WR", "TE", "DEF")
    }
    for pos, rows in pools.items():
        if len(rows) == 0:
            raise ValueError(f"candidate pool has no eligible {pos}")

    min_salary_by_pos = {
        pos: float(salaries[rows].min()) if len(rows) else 4000.0 for pos, rows in pools.items()
    }
    min_flex = min(min_salary_by_pos[p] for p in ("RB", "WR", "TE"))

    def min_reserve(slots: Sequence[str]) -> float:
        total = 0.0
        for slot in slots:
            total += min_flex if slot == "FLEX" else min_salary_by_pos[slot]
        return total

    def allowed_for_slot(slot: str) -> np.ndarray:
        if slot == "FLEX":
            return np.concatenate([pools["RB"], pools["WR"], pools["TE"]])
        return pools[slot]

    accepted: list[list[dict[str, str]]] = []
    seen: set[tuple[str, ...]] = set()
    attempts = 0
    max_attempts = max(50, int(n_lineups) * 30)
    while len(accepted) < int(n_lineups) and attempts < max_attempts:
        attempts += 1
        if sim_matrix is not None and sim_matrix.shape[1] > 0 and attempts % 4 != 0:
            column = int(rng.integers(0, sim_matrix.shape[1]))
            values = 0.65 * sim_matrix[:, column] + 0.35 * projections
        else:
            noise = rng.normal(0.0, 0.35, n_players)
            values = projections * np.exp(noise)
        noise_scale = max(0.35, 0.12 * float(np.std(values)))
        values = values + rng.normal(0.0, noise_scale, n_players)
        lam = float(rng.uniform(0.0007, 0.0020))
        adjusted = values - lam * salaries

        used: set[int] = set()
        team_counts: dict[str, int] = {}
        rb_teams: set[str] = set()
        picks: list[int] = []
        salary_used = 0.0

        def take(slot: str, candidates: np.ndarray, *, reserve_slots: Sequence[str], rb: bool = False, team_filter: str | None = None) -> bool:
            nonlocal salary_used
            reserve = min_reserve(reserve_slots)
            best_index = -1
            best_value = -np.inf
            for index in candidates:
                idx = int(index)
                if idx in used:
                    continue
                team = teams[idx]
                if team_filter is not None and team != team_filter:
                    continue
                if max_per_team and team_counts.get(team, 0) >= int(max_per_team):
                    continue
                if one_rb_per_team and positions[idx] == "RB" and team in rb_teams:
                    continue
                if salaries[idx] <= 0:
                    continue
                if salary_used + salaries[idx] + reserve > float(salary_cap):
                    continue
                if adjusted[idx] > best_value:
                    best_value = float(adjusted[idx])
                    best_index = idx
            if best_index < 0:
                return False
            used.add(best_index)
            picks.append(best_index)
            team = teams[best_index]
            team_counts[team] = team_counts.get(team, 0) + 1
            if positions[best_index] == "RB":
                rb_teams.add(team)
            salary_used += float(salaries[best_index])
            return True

        # QB then the required primary pass catchers from the same team.
        slots = ["RB", "RB", "WR", "WR", "WR", "TE", "FLEX", "DEF"]
        if not take("QB", pools["QB"], reserve_slots=slots):
            continue
        qb_index = picks[0]
        qb_team = teams[qb_index]
        allowed_partner_ids = primary_ids.get(str(qb_team).strip().upper(), set())
        partner_rows = np.asarray(
            [
                int(row)
                for row in np.concatenate([pools["WR"], pools["TE"]])
                if player_ids[int(row)] in allowed_partner_ids
            ],
            dtype=np.int64,
        )
        partners_needed = max(1, int(min_stack_partners))
        if len(partner_rows) == 0:
            continue
        partner_picks: list[int] = []
        for _ in range(partners_needed):
            eligible_slots = [slot for slot in slots if slot in {"WR", "TE"}]
            if not eligible_slots:
                break
            if not take(
                "WR/TE",
                partner_rows,
                reserve_slots=slots,
                team_filter=qb_team,
            ):
                break
            partner_index = picks[-1]
            partner_pos = positions[partner_index]
            if partner_pos not in {"WR", "TE"} or partner_pos not in slots:
                break
            slots.remove(partner_pos)
            partner_picks.append(partner_index)
        if len(partner_picks) < partners_needed:
            continue
        ok = True
        for slot_index, slot in enumerate(slots):
            remaining_slots = slots[slot_index + 1 :]
            if not take(
                slot,
                allowed_for_slot(slot),
                reserve_slots=remaining_slots,
                rb=(slot == "RB"),
            ):
                ok = False
                break
        if not ok or len(picks) != 9 or salary_used < float(min_salary) or salary_used > float(salary_cap):
            continue
        if not all(
            player_ids[index] in allowed_partner_ids and teams[index] == qb_team
            for index in partner_picks
        ):
            continue
        signature = tuple(sorted(player_ids[i] for i in picks))
        if signature in seen:
            continue
        seen.add(signature)
        accepted.append(
            [
                {
                    "player_id": player_ids[i],
                    "name": names[i],
                    "position": positions[i],
                    "team": teams[i],
                }
                for i in picks
            ]
        )
    return accepted


def run_sim_portfolio(
    candidate_lineups: list[Any],
    frame: pd.DataFrame,
    sim_matrix: np.ndarray,
    ownership: Sequence[float],
    *,
    n_sims: int = 10000,
    field_size: int = 2500,
    final_count: int = 150,
    max_exposure: float = DEFAULT_MAX_EXPOSURE,
    seed: int = 20261220,
    payout_bands: Sequence[tuple[float, float]] = DEFAULT_PAYOUT_BANDS,
    synthetic_field: list[list[int]] | np.ndarray | None = None,
    max_repeating_players: int | None = None,
) -> dict[str, Any]:
    """Score candidates against a synthetic field and select the final book."""

    row_by_id = {str(player_id): index for index, player_id in enumerate(frame["player_id"])}
    eligible_candidates: list[Any] = []
    index_rows: list[list[int]] = []
    player_ids_per_lineup: list[list[str]] = []
    signatures: list[tuple[str, ...]] = []
    for lineup in candidate_lineups:
        ids = lineup_ids(lineup)
        if any(player_id not in row_by_id for player_id in ids):
            continue
        indices = [row_by_id[player_id] for player_id in ids]
        signature = lineup_signature(lineup)
        eligible_candidates.append(lineup)
        index_rows.append(indices)
        player_ids_per_lineup.append(ids)
        signatures.append(signature)
    if not eligible_candidates:
        raise ValueError("no candidate lineup matched the simulation frame")

    if synthetic_field is not None:
        field = np.asarray(synthetic_field, dtype=np.int32)
    else:
        field = sample_synthetic_field(
            frame,
            ownership,
            n_lineups=field_size,
            seed=seed,
        )
    field_totals = lineup_total_matrix(sim_matrix, field)
    thresholds = field_thresholds(field_totals, payout_bands)
    candidate_totals = lineup_total_matrix(sim_matrix, np.asarray(index_rows, dtype=np.int64))
    metrics = candidate_metrics(candidate_totals, thresholds, payout_bands)
    selected_indices = select_portfolio(
        signatures,
        player_ids_per_lineup,
        metrics,
        final_count=final_count,
        max_exposure=max_exposure,
        max_repeating_players=max_repeating_players,
    )
    return {
        "lineups": [eligible_candidates[index] for index in selected_indices],
        "selected_indices": selected_indices,
        "metrics": metrics,
        "thresholds": thresholds,
        "field_totals": field_totals,
        "field_indices": field,
        "candidate_count": len(eligible_candidates),
    }


def _column(frame: pd.DataFrame, *names: str) -> str | None:
    lowered = {str(column).strip().lower(): column for column in frame.columns}
    for name in names:
        column = lowered.get(name.lower())
        if column is not None:
            return column
    return None


def _portfolio_input_frame(csv_path: str | Path, config: Mapping[str, Any]) -> pd.DataFrame:
    from ceminidfs.data.availability import is_unavailable_status
    from ceminidfs.data.stadiums import normalize_team_abbr

    raw = pd.read_csv(Path(csv_path), dtype=str, keep_default_na=False)
    if raw.empty:
        raise ValueError(f"portfolio optimizer got an empty player CSV: {csv_path}")
    name_col = _column(raw, "Nickname", "full name", "name", "player_name")
    first_col = _column(raw, "First Name", "first_name")
    last_col = _column(raw, "Last Name", "last_name")
    id_col = _column(raw, "Id", "id", "player_id", "fd_id")
    team_col = _column(raw, "Team", "team")
    pos_col = _column(raw, "Position", "position", "pos", "fd_position")
    salary_col = _column(raw, "Salary", "salary", "fd_salary")
    proj_col = _column(raw, "fd_projection", "proj_final", "proj_fd_pts", "FPPG", "projection")
    own_col = _column(raw, "Projected Ownership", "ownership_proj", "projected_ownership", "ownership")
    opp_col = _column(raw, "Opponent", "opp", "opponent")
    game_col = _column(raw, "Game", "game", "Game Info")
    injury_col = _column(raw, "Injury Indicator", "injury_status", "status")

    if first_col and last_col:
        full_names = (
            raw[first_col].fillna("").astype(str).str.strip() + " "
            + raw[last_col].fillna("").astype(str).str.strip()
        ).str.strip()
    else:
        full_names = pd.Series("", index=raw.index)
    if name_col is not None:
        names = raw[name_col].fillna("").astype(str).str.strip()
        names = names.where(names.str.len() > 0, full_names)
    else:
        names = full_names
    player_ids = raw[id_col].astype(str).str.strip() if id_col else pd.Series(
        [str(index) for index in raw.index], index=raw.index
    )
    teams = raw[team_col].fillna("").astype(str).str.strip().map(
        lambda value: normalize_team_abbr(value.upper()) if value else ""
    )
    positions_raw = raw[pos_col].fillna("").astype(str).str.strip().str.upper()
    positions = positions_raw.replace({"D": "DEF", "DST": "DEF"})
    def numeric(column: str | None, default: float = 0.0) -> pd.Series:
        source = raw[column] if column else pd.Series(default, index=raw.index)
        return pd.to_numeric(source, errors="coerce").fillna(default)
    salaries = numeric(salary_col, 0.0)
    projections = numeric(proj_col, 0.0)
    ownership = numeric(own_col, float("nan")) if own_col else pd.Series(float("nan"), index=raw.index)

    frame = pd.DataFrame(
        {
            "player_id": player_ids,
            "name": names,
            "team": teams,
            "position": positions,
            "position_raw": positions_raw,
            "salary": salaries,
            "fd_projection": projections,
            "ownership": ownership,
            "opp": raw[opp_col].fillna("").astype(str).str.strip().map(
                lambda value: normalize_team_abbr(value.upper()) if value else ""
            ) if opp_col else "",
            "game": raw[game_col].fillna("").astype(str).str.strip() if game_col else "",
            "injury_status": raw[injury_col].fillna("").astype(str).str.strip() if injury_col else "",
        }
    )
    for column in (
        "vegas_pass_yds",
        "vegas_pass_tds",
        "vegas_pass_int",
        "vegas_rush_yds",
        "vegas_rec_yds",
        "vegas_receptions",
        "vegas_anytime_td",
    ):
        if column in raw.columns:
            frame[column] = pd.to_numeric(raw[column], errors="coerce")
    # Keep the pre-lock unavailable filter unless the caller already filtered.
    if injury_col is not None:
        frame = frame.loc[
            ~frame["injury_status"].map(
                lambda value: bool(str(value).strip()) and is_unavailable_status(str(value))
            )
        ].reset_index(drop=True)

    # Drop backup quarterbacks when a starter map is available.
    starters_path = config.get("qb_starters_csv")
    if starters_path and Path(str(starters_path)).is_file():
        from ceminidfs.export.pool_guards import qb_starters_for_csv

        starters = qb_starters_for_csv(csv_path, str(starters_path))
        if starters:
            folded = {team: " ".join(str(name).lower().split()) for team, name in starters.items()}
            keep = []
            for row in frame.to_dict(orient="records"):
                if row["position"] != "QB":
                    keep.append(True)
                    continue
                starter = folded.get(row["team"])
                keep.append(
                    True
                    if starter is None
                    else " ".join(str(row["name"]).lower().split()) == starter
                )
            frame = frame.loc[keep].reset_index(drop=True)

    if frame.empty:
        raise ValueError(f"portfolio optimizer has no eligible players: {csv_path}")
    excludes = {
        " ".join(str(name).lower().split())
        for name in (config.get("excludes") or [])
        if str(name).strip()
    }
    if excludes and "name" in frame.columns:
        frame = frame.loc[
            ~frame["name"].astype(str).map(lambda value: " ".join(value.lower().split())).isin(excludes)
        ].reset_index(drop=True)
    if frame["ownership"].notna().sum() == 0 or float(frame["ownership"].fillna(0).sum()) <= 0:
        frame = _fill_calibrated_ownership(frame, config)
    return frame


def _fill_calibrated_ownership(
    frame: pd.DataFrame,
    config: Mapping[str, Any],
) -> pd.DataFrame:
    ownership_cfg = config.get("ownership")
    calibration_path = ownership_cfg.get("calibration_path") if isinstance(ownership_cfg, Mapping) else None
    values = None
    if calibration_path and Path(str(calibration_path)).is_file():
        from ceminidfs.models.ownership_calibrated import (
            load_calibrated_ownership,
            predict_calibrated_ownership,
        )
        from ceminidfs.projections.vegas_anchor import load_team_environment

        model = load_calibrated_ownership(str(calibration_path))
        environment = None
        if isinstance(ownership_cfg, Mapping):
            environment = ownership_cfg.get("environment_path")
        if environment is None:
            anchor_cfg = config.get("vegas_anchor")
            if isinstance(anchor_cfg, Mapping):
                environment = anchor_cfg.get("environment_path")
        env_frame = None
        if environment and Path(str(environment)).is_file():
            env_frame = load_team_environment(str(environment))
        rows = []
        for row in frame.to_dict(orient="records"):
            rows.append(
                {
                    "player_id": row["player_id"],
                    "name": row["name"],
                    "team": row["team"],
                    "fd_position": "DST" if row["position"] == "DEF" else row["position"],
                    "fd_salary": row["salary"],
                    "fd_projection": row["fd_projection"],
                }
            )
        values = predict_calibrated_ownership(model, rows, environment=env_frame)
    if values is None:
        values = np.full(len(frame), 1.0, dtype=float)
    result = frame.copy()
    result["ownership"] = np.asarray(values, dtype=float)
    return result


def _stack_partner_count(stacks: Sequence[str] | None) -> int:
    from .stack_rules import parse_stack_rules

    required = 1
    for spec in parse_stack_rules(list(stacks or [])):
        if spec.kind == "qb_stack":
            required = max(required, max(1, (spec.size or 2) - 1))
    return required


def run_portfolio_from_csv(
    csv_path: str | Path,
    out_path: str | Path,
    *,
    count: int = 150,
    config: Mapping[str, Any] | None = None,
    stacks: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Run the simulation portfolio selection from a normalized player CSV."""

    from ceminidfs.export.stack_quality import derive_primary_pass_catchers

    cfg = dict(config or {})
    if cfg.get("locks"):
        raise ValueError("portfolio selection does not support lock overrides")
    rerank_cfg = cfg.get("sim_rerank") if isinstance(cfg.get("sim_rerank"), Mapping) else {}
    simulate_cfg = cfg.get("simulate") if isinstance(cfg.get("simulate"), Mapping) else {}
    frame = _portfolio_input_frame(csv_path, cfg)
    allowed_by_team, _banned, _details = derive_primary_pass_catchers(
        frame.to_dict(orient="records")
    )
    sim_frame = pd.DataFrame(
        {
            "player_id": frame["player_id"].astype(str),
            "name": frame["name"].astype(str),
            "fd_projection": frame["fd_projection"].astype(float),
            "team": frame["team"].astype(str),
            "position": frame["position"].astype(str),
            "opp": frame["opp"].astype(str),
            "game": frame["game"].astype(str),
            "salary": frame["salary"].astype(float),
        }
    )
    ownership = frame["ownership"].fillna(0.0).to_numpy(dtype=float)
    n_sims = int(
        rerank_cfg.get(
            "n_iterations",
            simulate_cfg.get("n_iterations", cfg.get("simulation_iterations", 10000)),
        )
    )
    candidates_count = int(
        rerank_cfg.get("candidates", cfg.get("candidates", 3000))
    )
    field_size = int(rerank_cfg.get("field_size", cfg.get("field_size", 2500)))
    max_exposure = cfg.get("max_exposure")
    max_exposure = float(max_exposure) if max_exposure is not None else DEFAULT_MAX_EXPOSURE
    min_salary = int(cfg.get("min_salary") or 0)
    seed = rerank_cfg.get(
        "seed",
        simulate_cfg.get("seed", cfg.get("simulation_seed", 20261220)),
    )
    seed = int(seed) if seed is not None else 20261220
    required_partners = _stack_partner_count(stacks)
    uniques = cfg.get("uniques")
    max_repeating = None
    if uniques is not None and int(uniques) > 0:
        max_repeating = 9 - int(uniques)

    _sim_frame, sim_matrix = simulate_outcomes(sim_frame, n_sims=n_sims, seed=seed)
    _cand_frame, candidate_sim = simulate_outcomes(
        sim_frame,
        n_sims=min(3000, max(1000, n_sims // 3)),
        seed=seed + 500000,
    )
    _field_frame, field_sim = simulate_outcomes(
        sim_frame,
        n_sims=min(3000, max(1000, n_sims // 3)),
        seed=seed + 900000,
    )
    candidates = generate_candidate_pool(
        sim_frame,
        n_lineups=candidates_count,
        primary_allowed_by_team=allowed_by_team,
        sim_matrix=candidate_sim,
        seed=seed,
        min_salary=min_salary,
        min_stack_partners=required_partners,
    )
    if not candidates:
        raise ValueError("portfolio candidate generator returned no lineups")
    field_lineups = generate_candidate_pool(
        sim_frame,
        n_lineups=field_size,
        primary_allowed_by_team=allowed_by_team,
        sim_matrix=field_sim,
        seed=seed + 777,
        min_stack_partners=required_partners,
    )
    row_by_id = {str(pid): index for index, pid in enumerate(sim_frame["player_id"])}
    field_indices = np.asarray(
        [
            [row_by_id[player["player_id"]] for player in lineup]
            for lineup in field_lineups
            if all(player["player_id"] in row_by_id for player in lineup)
        ],
        dtype=np.int32,
    )
    if len(field_indices) < field_size:
        extra = sample_synthetic_field(
            sim_frame,
            ownership,
            n_lineups=field_size - len(field_indices),
            seed=seed + 778,
        )
        field_indices = np.vstack([field_indices, extra]) if len(field_indices) else extra
    result = run_sim_portfolio(
        candidates,
        sim_frame,
        sim_matrix,
        ownership,
        n_sims=n_sims,
        field_size=field_size,
        final_count=int(count),
        max_exposure=max_exposure,
        seed=seed,
        synthetic_field=field_indices,
        max_repeating_players=max_repeating,
    )
    selected = result["lineups"]
    write_portfolio_lineups(selected, str(out_path))
    if len(selected) < int(count):
        raise ValueError(
            f"portfolio selected {len(selected)} lineups; requested {int(count)}"
        )
    return {
        "selected_count": len(selected),
        "candidate_count": result["candidate_count"],
        "selected_sim_roi_mean": float(
            result["metrics"].iloc[result["selected_indices"]]["sim_roi"].mean()
        ),
    }


def write_portfolio_lineups(lineups: list[Any], out_path: str, site: str = "fanduel") -> int:
    """Write selected lineups to FanDuel CSVs with ``ID:Name`` cells."""

    from .optimize import fanduel_artifact_paths

    header = ["QB", "RB", "RB", "WR", "WR", "WR", "TE", "FLEX", "DEF"]
    upload_rows: list[list[str]] = []
    id_rows: list[list[str]] = []
    for lineup in lineups:
        players = getattr(lineup, "players", lineup)
        by_pos: dict[str, list[Any]] = {}
        for player in players:
            if isinstance(player, Mapping):
                pos = str(player.get("position") or "").upper()
                name = str(player.get("name") or "")
                ident = str(player.get("player_id") or player.get("Id") or "")
            else:
                positions = getattr(player, "positions", None) or ()
                pos = ""
                for token in positions:
                    token = str(token).upper()
                    if token in {"QB", "RB", "WR", "TE", "D", "DEF", "DST"}:
                        pos = "DEF" if token in {"D", "DEF", "DST"} else token
                        break
                name = str(getattr(player, "full_name", "") or "")
                ident = str(getattr(player, "id", "") or getattr(player, "player_id", "") or "")
            by_pos.setdefault(pos, []).append((ident, name))
        upload_row: list[str] = []
        id_row: list[str] = []
        for slot in header:
            bucket_name = "DEF" if slot == "DEF" else slot
            bucket = by_pos.get(bucket_name, [])
            if slot == "FLEX":
                flex_bucket = []
                for key in ("RB", "WR", "TE"):
                    flex_bucket.extend(by_pos.get(key, []))
                bucket = flex_bucket
            if not bucket:
                upload_row.append("")
                id_row.append("")
                continue
            ident, name = bucket.pop(0)
            upload_row.append(f"{ident}:{name}")
            id_row.append(ident)
        upload_rows.append(upload_row)
        id_rows.append(id_row)
    write_lineup_rows(upload_rows, out_path, site=site)
    if site == "fanduel":
        upload_path, ids_path = fanduel_artifact_paths(out_path)
        write_lineup_rows(upload_rows, upload_path, site=site)
        write_lineup_rows(id_rows, ids_path, site=site)
    return len(upload_rows)
