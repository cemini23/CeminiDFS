"""Calibrated ownership model driven by Vegas-anchored projections.

The old heuristic ranks projection-per-dollar inside a softmax with fixed
temperature. It predicted 0.8% for a 43.7%-owned chalk running back in Week 15
and 6.4% for a 35.5%-owned receiver. This model fits the softmax weights to
actual FanDuel ``%Drafted`` labels per position. Position shares sum to the
FanDuel roster slot mass (QB 100%, RB 200%, WR 300%, TE 100%, DST 100%).

Features include Vegas-anchored points per dollar, salary, position scarcity
(in-position ranks of value and projection), team projection share, and the
team implied total price. The fit uses a pure numpy Newton solver so the model
needs no new dependency.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Iterable, Mapping

import numpy as np
import pandas as pd

from ceminidfs.data.stadiums import normalize_team_abbr

MODEL_TYPE = "vegas_softmax_ownership"
MODEL_VERSION = 2

FEATURE_NAMES: list[str] = [
    "proj",
    "value",
    "log_value",
    "salary_k",
    "itt",
    "value_pos_rank",
    "proj_pos_rank",
    "team_pos_share",
    "is_QB",
    "is_RB",
    "is_WR",
    "is_TE",
    "is_DST",
    "itt_x_proj_rank",
]

# FanDuel classic: 1 QB, 2 RB, 3 WR, 1 TE, 1 FLEX, 1 DST. The FLEX slot splits
# across RB/WR/TE. Measured W14/W15 actual %Drafted sums: QB 99.7, RB 275.8,
# WR 317.1, TE 104.4, DST 99.7 (the 9-slot total is about 900).
POSITION_SLOT_MASS: dict[str, float] = {
    "QB": 100.0,
    "RB": 275.0,
    "WR": 317.0,
    "TE": 108.0,
    "DST": 100.0,
}

DEFAULT_L2 = 0.5


def _canonical_pos(value: Any) -> str:
    token = str(value or "").strip().upper()
    if token in {"D", "DEF", "DST"}:
        return "DST"
    return token


def _field(row: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        value = row.get(key)
        if value not in (None, ""):
            return value
    return None


def _to_float(value: Any, default: float = 0.0) -> float:
    if value is None or value == "":
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(parsed):
        return default
    return parsed


def _coalesce_numeric(frame: pd.DataFrame, keys: Iterable[str], default: float) -> pd.Series:
    result = pd.Series([np.nan] * len(frame), index=frame.index, dtype=float)
    for key in keys:
        if key not in frame.columns:
            continue
        parsed = pd.to_numeric(frame[key], errors="coerce")
        result = result.where(result.notna(), parsed)
    return result.fillna(default)


def _coalesce_text(frame: pd.DataFrame, keys: Iterable[str]) -> pd.Series:
    result = pd.Series([""] * len(frame), index=frame.index, dtype=object)
    for key in keys:
        if key not in frame.columns:
            continue
        values = frame[key].astype(str).replace({"None": "", "nan": "", "NaN": ""})
        result = result.where(result.astype(str).str.len() > 0, values)
    return result


def _itt_map(environment: Any) -> dict[str, float]:
    lookup: dict[str, float] = {}
    if environment is None:
        return lookup
    if isinstance(environment, pd.DataFrame):
        records = environment.to_dict(orient="records")
    elif isinstance(environment, Mapping):
        for key, value in environment.items():
            if isinstance(value, Mapping):
                itt = value.get("implied_total")
                if itt is None:
                    itt = value.get("itt")
                if itt is not None:
                    lookup[normalize_team_abbr(str(key).upper())] = float(itt)
            elif isinstance(value, (int, float)):
                lookup[normalize_team_abbr(str(key).upper())] = float(value)
        return lookup
    else:
        records = list(environment)
    for row in records:
        if not isinstance(row, Mapping):
            continue
        team = _field(row, "team", "Team")
        itt = _field(row, "implied_total", "itt", "team_itt")
        if team in (None, "") or itt in (None, ""):
            continue
        lookup[normalize_team_abbr(str(team).strip().upper())] = _to_float(itt, 22.0)
    return lookup


def build_ownership_features(
    rows: Iterable[Mapping[str, Any]] | pd.DataFrame,
    environment: Any = None,
) -> pd.DataFrame:
    """Return a frame of ownership features for rows from one or more slates.

    When the rows carry ``week`` or ``slate_id``, in-position ranks and team
    projection shares stay inside that slate.
    """

    if isinstance(rows, pd.DataFrame):
        raw = rows.reset_index(drop=True).copy()
    else:
        raw = pd.DataFrame([dict(row) for row in rows])
    if raw.empty:
        return pd.DataFrame(columns=["pos", *FEATURE_NAMES])

    team_raw = _coalesce_text(raw, ["team", "Team", "team_raw"])
    raw["_team"] = team_raw.map(
        lambda value: normalize_team_abbr(str(value).strip().upper()) if str(value).strip() else ""
    )
    pos_raw = _coalesce_text(raw, ["fd_position", "pos", "position", "Position"])
    raw["_pos"] = pos_raw.map(_canonical_pos)
    salary_k = _coalesce_numeric(raw, ["fd_salary", "salary", "Salary"], 4000.0) / 1000.0
    projection = _coalesce_numeric(
        raw, ["fd_projection", "proj_final", "proj_fd_pts", "projection", "proj"], 0.0
    ).clip(lower=0.0)
    itt_lookup = _itt_map(environment)
    itt_series = _coalesce_numeric(raw, ["team_itt", "itt", "implied_total"], np.nan)
    itt_series = itt_series.where(
        itt_series.notna(),
        raw["_team"].map(lambda team: itt_lookup.get(team, np.nan)),
    )
    itt = itt_series.fillna(22.0).astype(float)

    frame = pd.DataFrame(index=raw.index)
    frame["pos"] = raw["_pos"]
    frame["team"] = raw["_team"]
    frame["salary_k"] = salary_k.clip(lower=0.1)
    frame["proj"] = projection
    frame["value"] = projection / frame["salary_k"]
    frame["log_value"] = np.log1p(frame["value"].clip(lower=0.0))
    frame["itt"] = itt

    if "week" in raw.columns:
        slate = raw["week"].astype(str)
    elif "slate_id" in raw.columns:
        slate = raw["slate_id"].astype(str)
    else:
        slate = pd.Series(["slate"] * len(raw), index=raw.index)
    frame["_slate"] = slate.values

    frame["value_pos_rank"] = frame.groupby([frame["_slate"], frame["pos"]])["value"].rank(pct=True)
    frame["proj_pos_rank"] = frame.groupby([frame["_slate"], frame["pos"]])["proj"].rank(pct=True)
    group_sum = frame.groupby([frame["_slate"], frame["team"], frame["pos"]])["proj"].transform("sum")
    frame["team_pos_share"] = frame["proj"] / group_sum.clip(lower=0.1)

    for token in ("QB", "RB", "WR", "TE", "DST"):
        frame[f"is_{token}"] = (frame["pos"] == token).astype(float)
    frame["itt_x_proj_rank"] = frame["itt"] * frame["proj_pos_rank"]

    for column in ("value_pos_rank", "proj_pos_rank", "team_pos_share"):
        frame[column] = frame[column].fillna(0.0)
    return frame[["pos", "team", *FEATURE_NAMES, "_slate"]]


def _softmax(z: np.ndarray) -> np.ndarray:
    shifted = z - np.max(z)
    exp = np.exp(shifted)
    total = float(exp.sum())
    return exp / total if total > 0 else np.full_like(exp, 1.0 / max(len(exp), 1))


def _softmax_loss_and_grad(
    beta: np.ndarray,
    x: np.ndarray,
    target: np.ndarray,
    l2: float,
) -> tuple[float, np.ndarray]:
    logits = np.clip((x * beta).sum(axis=1), -30.0, 30.0)
    log_norm = math.log(float(np.exp(logits - logits.max()).sum())) + float(logits.max())
    log_p = logits - log_norm
    prob = np.exp(log_p)
    loss = -float(target @ log_p) + l2 * float(beta @ beta)
    grad = -(x.T @ (target - prob)) + 2.0 * l2 * beta
    return loss, grad


def _fit_softmax(x: np.ndarray, target: np.ndarray, l2: float) -> np.ndarray:
    """Fit a single-position share softmax with L2 regularization.

    Uses SciPy L-BFGS-B when SciPy is installed (it is in the repo's data
    dependency group) and a damped gradient descent otherwise.
    """

    def objective(beta: np.ndarray) -> tuple[float, np.ndarray]:
        return _softmax_loss_and_grad(beta, x, target, l2)

    initial = np.zeros(x.shape[1], dtype=float)
    try:
        from scipy.optimize import minimize  # type: ignore
    except ImportError:
        minimize = None
    if minimize is not None:
        with np.errstate(all="ignore"):
            result = minimize(
                objective,
                initial,
                jac=True,
                method="L-BFGS-B",
                bounds=[(-20.0, 20.0)] * len(initial),
                options={"maxiter": 500, "ftol": 1e-12},
            )
        if np.all(np.isfinite(result.x)):
            return np.asarray(result.x, dtype=float)
    beta = initial.copy()
    loss, grad = objective(beta)
    rate = 1.0
    for _ in range(2000):
        if float(np.linalg.norm(grad)) < 1e-8:
            break
        direction = -grad
        scale = rate
        for _ in range(30):
            candidate = beta + scale * direction
            trial_loss, trial_grad = objective(candidate)
            if np.isfinite(trial_loss) and trial_loss <= loss:
                beta, loss, grad = candidate, trial_loss, trial_grad
                rate = min(scale * 1.5, 2.0)
                break
            scale *= 0.5
        else:
            break
    return beta


def fit_calibrated_ownership(
    rows: Iterable[Mapping[str, Any]] | pd.DataFrame,
    *,
    environment: Any = None,
    ownership_column: str = "ownership",
    l2: float = DEFAULT_L2,
) -> dict[str, Any]:
    """Fit the per-position softmax ownership model on labeled rows."""

    if isinstance(rows, pd.DataFrame):
        raw = rows.reset_index(drop=True).copy()
    else:
        raw = pd.DataFrame([dict(row) for row in rows])
    if raw.empty or ownership_column not in raw.columns:
        raise ValueError(f"training rows need a {ownership_column!r} column")
    labels = pd.to_numeric(raw[ownership_column], errors="coerce")
    keep = labels.notna() & (labels >= 0.0)
    raw = raw.loc[keep].reset_index(drop=True)
    labels = labels.loc[keep].reset_index(drop=True)
    if raw.empty:
        raise ValueError("no rows with an ownership label")

    features = build_ownership_features(raw, environment=environment)
    feature_values = features[FEATURE_NAMES].astype(float).to_numpy()
    positions: dict[str, dict[str, Any]] = {}
    for pos in features["pos"].unique():
        if not pos:
            continue
        mask = (features["pos"] == pos).to_numpy()
        x_raw = feature_values[mask]
        y = labels.to_numpy(dtype=float)[mask]
        y = np.maximum(y, 0.0)
        total = float(y.sum())
        if total <= 0.0 or len(y) < 2:
            continue
        mean = x_raw.mean(axis=0)
        scale = x_raw.std(axis=0)
        scale[scale == 0.0] = 1.0
        x_std = (x_raw - mean) / scale
        target = y / total
        # Add a zero-sum centering of the softmax logits? Softmax is
        # shift-invariant, so the coefficients are identified up to a constant.
        beta = _fit_softmax(x_std, target, float(l2))
        positions[str(pos)] = {
            "mean": [float(value) for value in mean],
            "scale": [float(value) for value in scale],
            "coef": [float(value) for value in beta],
        }

    model: dict[str, Any] = {
        "model_type": MODEL_TYPE,
        "version": MODEL_VERSION,
        "feature_names": list(FEATURE_NAMES),
        "positions": positions,
        "slot_mass": dict(POSITION_SLOT_MASS),
        "l2": float(l2),
        "sample_size": int(len(raw)),
        "weeks": sorted(
            {
                int(value)
                for value in raw.get("week", pd.Series(dtype=float)).dropna().tolist()
            }
        ),
    }
    predicted = _predict_from_features(features, model)
    metrics = ownership_metrics(predicted, labels.to_numpy(dtype=float))
    model["fit_correlation"] = metrics["pearson"]
    model["fit_mae"] = metrics["mae"]
    return model


def _predict_from_features(features: pd.DataFrame, model: Mapping[str, Any]) -> np.ndarray:
    names = list(model.get("feature_names") or FEATURE_NAMES)
    output = np.zeros(len(features), dtype=float)
    positions = model.get("positions") or {}
    slot_mass = model.get("slot_mass") or POSITION_SLOT_MASS
    feature_values = features.reindex(columns=names).fillna(0.0).astype(float).to_numpy()
    pos_values = features["pos"].astype(str).to_numpy()
    for pos, params in positions.items():
        mask = pos_values == pos
        if not mask.any():
            continue
        mean = np.asarray(params["mean"], dtype=float)
        scale = np.asarray(params["scale"], dtype=float)
        scale[scale == 0.0] = 1.0
        beta = np.asarray(params["coef"], dtype=float)
        x_std = (feature_values[mask] - mean) / scale
        logits = np.clip((x_std * beta).sum(axis=1), -30.0, 30.0)
        prob = _softmax(logits)
        output[mask] = float(slot_mass.get(pos, 100.0)) * prob
    return np.clip(output, 0.0, 100.0)


def predict_calibrated_ownership(
    model: Mapping[str, Any],
    rows: Iterable[Mapping[str, Any]] | pd.DataFrame,
    *,
    environment: Any = None,
) -> np.ndarray:
    """Return predicted ownership percentage for each row of one slate."""

    features = build_ownership_features(rows, environment=environment)
    return _predict_from_features(features, model)


def apply_calibrated_ownership(
    rows: list[dict[str, Any]],
    model: Mapping[str, Any],
    *,
    environment: Any = None,
) -> list[dict[str, Any]]:
    """Set ``Projected Ownership`` on canonical rows and return the same list."""

    predicted = predict_calibrated_ownership(model, rows, environment=environment)
    for row, value in zip(rows, predicted, strict=True):
        row["Projected Ownership"] = f"{float(value):.1f}"
    return rows


def ownership_metrics(predicted: Iterable[float], actual: Iterable[float]) -> dict[str, float]:
    """Return Pearson r, Spearman rho, MAE, bias, and sample size."""

    pred = np.asarray(list(predicted), dtype=float)
    act = np.asarray(list(actual), dtype=float)
    if len(pred) == 0 or len(pred) != len(act):
        return {"n": float(len(pred)), "pearson": 0.0, "spearman": 0.0, "mae": 0.0, "bias": 0.0}
    if pred.std() == 0.0 or act.std() == 0.0:
        pearson = 0.0
        spearman = 0.0
    else:
        pearson = float(np.corrcoef(pred, act)[0, 1])
        pred_rank = pd.Series(pred).rank().to_numpy()
        act_rank = pd.Series(act).rank().to_numpy()
        spearman = float(np.corrcoef(pred_rank, act_rank)[0, 1])
    return {
        "n": float(len(pred)),
        "pearson": pearson,
        "spearman": spearman,
        "mae": float(np.mean(np.abs(pred - act))),
        "bias": float(np.mean(pred - act)),
    }


def assert_ownership_correlation(
    predicted: Iterable[float],
    actual: Iterable[float],
    *,
    minimum: float = 0.70,
) -> dict[str, float]:
    """Raise ``ValueError`` when ownership correlation is below ``minimum``."""

    metrics = ownership_metrics(predicted, actual)
    if metrics["pearson"] < float(minimum):
        raise ValueError(
            f"ownership correlation r={metrics['pearson']:.3f} is below the {minimum:.2f} floor"
        )
    return metrics


def save_calibrated_ownership(model: Mapping[str, Any], path: str | Path) -> Path:
    output = Path(path)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(model, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return output


def load_calibrated_ownership(path: str | Path) -> dict[str, Any]:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if payload.get("model_type") != MODEL_TYPE:
        raise ValueError(f"not a {MODEL_TYPE} calibration file: {path}")
    return payload
