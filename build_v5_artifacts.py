"""Build production v5 LightGBM bundle + compact v5_combo_state.zlib.

Archives frozen v3 model_bundle.joblib & model_meta.json to models/archive/v3_frozen/
before writing the v5 artifacts.
"""
from collections import defaultdict, deque
import json
import os
import pickle
import platform
import shutil
import time
import zlib

import joblib
import lightgbm as lgb
import numpy as np
import pandas as pd
import sklearn
from sklearn.ensemble import HistGradientBoostingRegressor

from features import V5_FEATURE_COLS
from retrain_gate import REG_PARAMS, _split_pairs, match_split
from scoreline import fit_rho

WEB_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.abspath(os.path.join(WEB_DIR, ".."))
TM_DIR = os.path.join(ROOT_DIR, "Football Data from Transfermarkt")
MODEL_DIR = os.path.join(WEB_DIR, "models")
V5_PARQUET = os.path.join(ROOT_DIR, "experiments", "v5_features.parquet")
V5_RESULTS = os.path.join(ROOT_DIR, "experiments", "v5_results.json")

V5_LGB_PARAMS = dict(
    objective="multiclass",
    num_class=3,
    n_estimators=300,
    learning_rate=0.03,
    num_leaves=15,
    max_depth=4,
    min_child_samples=200,
    subsample=0.8,
    subsample_freq=1,
    colsample_bytree=0.8,
    reg_lambda=8.0,
    random_state=42,
    n_jobs=-1,
    verbose=-1,
)

POSITION_LINE = {
    "Goalkeeper": "GK",
    "Centre-Back": "DEF",
    "Left-Back": "DEF",
    "Right-Back": "DEF",
    "Defender": "DEF",
    "Defensive Midfield": "MID",
    "Central Midfield": "MID",
    "Attacking Midfield": "MID",
    "Left Midfield": "MID",
    "Right Midfield": "MID",
    "Midfield": "MID",
    "Centre-Forward": "ATT",
    "Left Winger": "ATT",
    "Right Winger": "ATT",
    "Second Striker": "ATT",
    "Attack": "ATT",
}
POS_BROAD = {"Goalkeeper": "GK", "Defender": "DEF", "Midfield": "MID", "Attack": "ATT"}
LINE_CODE = {"GK": 1, "DEF": 2, "MID": 3, "ATT": 4}


def _pair_key(a, b):
    return (a << 32) | b if a < b else (b << 32) | a


def archive_v3_if_needed():
    arch = os.path.join(MODEL_DIR, "archive", "v3_frozen")
    os.makedirs(arch, exist_ok=True)
    for fn in ("model_bundle.joblib", "model_meta.json"):
        src = os.path.join(MODEL_DIR, fn)
        dst = os.path.join(arch, fn)
        if os.path.exists(src) and not os.path.exists(dst):
            shutil.copy2(src, dst)
            print(f"[v5_build] Archived v3 {fn} -> {dst}", flush=True)


def build_combo_state():
    print("[v5_build] Building compact end-of-history v5_combo_state.zlib...", flush=True)
    players = pd.read_csv(
        os.path.join(TM_DIR, "players.csv"),
        usecols=["player_id", "position", "sub_position", "foot"],
    ).drop_duplicates(subset=["player_id"], keep="last")
    players["player_id"] = pd.to_numeric(players["player_id"], errors="coerce")
    players = players.dropna(subset=["player_id"]).copy()
    players["player_id"] = players["player_id"].astype("int64")

    nat_code = {}
    is_left = {}
    for row in players.itertuples(index=False):
        pid = int(row.player_id)
        ln = POSITION_LINE.get(str(row.sub_position or "").strip()) or POS_BROAD.get(str(row.position or "").strip())
        nat_code[pid] = LINE_CODE.get(ln, 0)
        is_left[pid] = 1 if str(row.foot or "").strip().lower() == "left" else 0

    games = pd.read_csv(
        os.path.join(TM_DIR, "games.csv"),
        usecols=["game_id", "date", "home_club_id", "away_club_id", "home_club_goals", "away_club_goals"],
    ).dropna(subset=["date", "home_club_id", "away_club_id", "home_club_goals", "away_club_goals"]).copy()
    games["game_id"] = games["game_id"].astype("int64")
    games["home_club_id"] = games["home_club_id"].astype("int64")
    games["away_club_id"] = games["away_club_id"].astype("int64")
    games["home_club_goals"] = games["home_club_goals"].astype("float64")
    games["away_club_goals"] = games["away_club_goals"].astype("float64")
    games["date_dt"] = pd.to_datetime(games["date"])
    games = games.sort_values(["date_dt", "game_id"], kind="mergesort").reset_index(drop=True)
    ref_date = games["date_dt"].max()
    cutoff_14d = ref_date - pd.Timedelta(days=14)

    lu = pd.read_csv(
        os.path.join(TM_DIR, "game_lineups.csv"),
        usecols=["game_id", "club_id", "player_id", "type", "position"],
    )
    lu = lu[lu["type"] == "starting_lineup"].dropna(subset=["game_id", "club_id", "player_id"]).copy()
    lu["game_id"] = lu["game_id"].astype("int64")
    lu["club_id"] = lu["club_id"].astype("int64")
    lu["player_id"] = lu["player_id"].astype("int64")
    lu["line"] = lu["position"].map(POSITION_LINE)

    order_lu = np.lexsort((lu["player_id"].to_numpy(), lu["club_id"].to_numpy(), lu["game_id"].to_numpy()))
    gids_lu = lu["game_id"].to_numpy()[order_lu]
    cids_lu = lu["club_id"].to_numpy()[order_lu]
    pids_lu = lu["player_id"].to_numpy()[order_lu]
    lines_lu = lu["line"].to_numpy()[order_lu]

    lineup_map = {}
    n_lu = len(gids_lu)
    i = 0
    while i < n_lu:
        g, c = int(gids_lu[i]), int(cids_lu[i])
        j = i + 1
        while j < n_lu and gids_lu[j] == g and cids_lu[j] == c:
            j += 1
        lineup_map[(g, c)] = (
            tuple(int(x) for x in pids_lu[i:j]),
            tuple(None if (x is None or (isinstance(x, float) and np.isnan(x))) else str(x) for x in lines_lu[i:j]),
        )
        i = j
    del lu, gids_lu, cids_lu, pids_lu, lines_lu, order_lu

    app = pd.read_csv(
        os.path.join(TM_DIR, "appearances.csv"),
        usecols=["game_id", "player_id", "goals", "assists", "minutes_played"],
    ).dropna(subset=["game_id", "player_id"]).copy()
    app["game_id"] = app["game_id"].astype("int64")
    app["player_id"] = app["player_id"].astype("int64")
    app["ga"] = pd.to_numeric(app["goals"], errors="coerce").fillna(0.0) + pd.to_numeric(app["assists"], errors="coerce").fillna(0.0)
    app["mins"] = pd.to_numeric(app["minutes_played"], errors="coerce").fillna(0.0).clip(lower=0.0)
    app_map = defaultdict(list)
    for row in app[["game_id", "player_id", "ga", "mins"]].itertuples(index=False):
        app_map[int(row.game_id)].append((int(row.player_id), float(row.ga), float(row.mins)))
    del app

    ge = pd.read_csv(
        os.path.join(TM_DIR, "game_events.csv"),
        usecols=["game_id", "type", "player_id", "player_assist_id"],
    )
    ge = ge[(ge["type"] == "Goals") & ge["player_id"].notna() & ge["player_assist_id"].notna()].copy()
    ge["game_id"] = ge["game_id"].astype("int64")
    ge["player_id"] = ge["player_id"].astype("int64")
    ge["player_assist_id"] = ge["player_assist_id"].astype("int64")
    assist_links = defaultdict(int)
    for row in ge[["player_id", "player_assist_id"]].itertuples(index=False):
        assist_links[_pair_key(int(row.player_id), int(row.player_assist_id))] += 1
    del ge

    pair_n = defaultdict(int)
    pair_pts = defaultdict(float)
    pair_gd = defaultdict(float)
    def_pair_n = defaultdict(int)
    def_pair_ga = defaultdict(float)
    player_starts = defaultdict(int)
    player_gd = defaultdict(float)
    player_club_starts = defaultdict(int)
    player_app_hist = defaultdict(lambda: deque(maxlen=10))
    player_recent_mins = defaultdict(float)

    for row in games.itertuples(index=False):
        gid = int(row.game_id)
        hid, aid = int(row.home_club_id), int(row.away_club_id)
        hg, ag = float(row.home_club_goals), float(row.away_club_goals)
        dt = row.date_dt
        in_14d = dt > cutoff_14d

        h_pts = 3.0 if hg > ag else (1.0 if hg == ag else 0.0)
        a_pts = 3.0 if ag > hg else (1.0 if hg == ag else 0.0)

        seen_pids = set()
        for cid, pts, gd, ga in ((hid, h_pts, hg - ag, ag), (aid, a_pts, ag - hg, hg)):
            entry = lineup_map.get((gid, cid))
            if entry is None:
                continue
            pids, lines = entry
            m = len(pids)
            for a in range(m):
                pa, la = pids[a], lines[a]
                player_starts[pa] += 1
                player_gd[pa] += gd
                player_club_starts[(pa, cid)] += 1
                if in_14d:
                    seen_pids.add(pa)
                for b in range(a + 1, m):
                    pb, lb = pids[b], lines[b]
                    k = _pair_key(pa, pb)
                    pair_n[k] += 1
                    pair_pts[k] += pts
                    pair_gd[k] += gd
                    if la == "DEF" and lb == "DEF":
                        def_pair_n[k] += 1
                        def_pair_ga[k] += ga

        seen_app = set()
        for pid, ga_v, mins_v in app_map.get(gid, ()):
            seen_app.add(pid)
            player_app_hist[pid].append((ga_v, mins_v))
            if in_14d and mins_v > 0.0:
                player_recent_mins[pid] += mins_v
        if in_14d:
            for pid in seen_pids:
                if pid not in seen_app:
                    player_recent_mins[pid] += 90.0

    # Compact dictionaries (filter single-occurrence pairs to keep Vercel artifact compact)
    pair_stats = {
        k: (int(n), round(pair_pts[k], 1), round(pair_gd[k], 1))
        for k, n in pair_n.items()
        if n >= 2
    }
    def_pair_stats = {
        k: (int(n), round(def_pair_ga[k], 1))
        for k, n in def_pair_n.items()
        if n >= 2
    }
    max_club_starts = defaultdict(int)
    for (pid, _cid), cnt in player_club_starts.items():
        if cnt > max_club_starts[pid]:
            max_club_starts[pid] = cnt

    all_pids = set(player_starts.keys()) | set(player_app_hist.keys()) | set(nat_code.keys())
    player_stats = {}
    for pid in all_pids:
        ah = player_app_hist.get(pid)
        if ah:
            ga90 = (sum(x[0] for x in ah) + 2.0 * 0.12) / (sum(x[1] for x in ah) / 90.0 + 2.0)
        else:
            ga90 = 0.12
        player_stats[int(pid)] = (
            int(player_starts.get(pid, 0)),
            round(float(player_gd.get(pid, 0.0)), 1),
            round(float(ga90), 4),
            round(float(min(player_recent_mins.get(pid, 0.0), 450.0)), 1),
            int(nat_code.get(pid, 0)),
            int(is_left.get(pid, 0)),
            int(max_club_starts.get(pid, 0)),
        )

    payload = {
        "as_of": ref_date.strftime("%Y-%m-%d"),
        "pair_stats": pair_stats,
        "def_pair_stats": def_pair_stats,
        "assist_links": dict(assist_links),
        "player_stats": player_stats,
    }
    raw = pickle.dumps(payload, protocol=pickle.HIGHEST_PROTOCOL)
    comp = zlib.compress(raw, level=6)
    out_path = os.path.join(MODEL_DIR, "v5_combo_state.zlib")
    with open(out_path, "wb") as fh:
        fh.write(comp)
    print(
        f"[v5_build] Saved v5_combo_state.zlib ({len(comp)/(1024*1024):.2f} MB compressed, "
        f"{len(raw)/(1024*1024):.2f} MB raw; pairs={len(pair_stats)}, players={len(player_stats)})",
        flush=True,
    )
    return payload


def train_v5_bundle():
    print("[v5_build] Training production v5 LightGBM + Poisson xG bundle...", flush=True)
    df = pd.read_parquet(V5_PARQUET)
    feats = list(V5_FEATURE_COLS)
    assert all(c in df.columns for c in feats), "Missing v5 features in v5_features.parquet"

    # Fit rho on chronological last-10% tune slice (trained on first 90% so rho is out-of-sample)
    train_s, tune_s, val_s = match_split(df, tune_frac=0.10, val_frac=0.05)
    reg_tune = HistGradientBoostingRegressor(**REG_PARAMS).fit(train_s[feats], train_s["goals_a"])
    tf, tm = _split_pairs(tune_s)
    rho = fit_rho(reg_tune.predict(tf[feats]), reg_tune.predict(tm[feats]), tf["goals_a"], tf["goals_b"])

    # Refit final production classifier + regressor on all 74,483 matches (148,966 rows)
    from lgb_pure import PureLGBMClassifier
    lgb_clf = lgb.LGBMClassifier(**V5_LGB_PARAMS).fit(df[feats], df["y3"])
    clf = PureLGBMClassifier.from_lgbm(lgb_clf)
    sample = df[feats].iloc[:100]
    max_diff = float(np.max(np.abs(clf.predict_proba(sample) - lgb_clf.predict_proba(sample))))
    assert max_diff < 1e-11, f"PureLGBMClassifier parity failed: {max_diff}"
    print(f"[v5_build] PureLGBMClassifier parity verified (max_diff={max_diff:.2e})", flush=True)
    reg = HistGradientBoostingRegressor(**REG_PARAMS).fit(df[feats], df["goals_a"])

    bundle = {
        "clf": clf,
        "reg": reg,
        "rho": float(rho),
        "blend_w": 0.0,
        "feats": feats,
        "version": "v5_player_combo",
    }
    bundle_path = os.path.join(MODEL_DIR, "model_bundle.joblib")
    joblib.dump(bundle, bundle_path, compress=3)
    sz_mb = os.path.getsize(bundle_path) / (1024 * 1024)
    print(f"[v5_build] Saved {bundle_path} ({sz_mb:.2f} MB, rho={rho:.2f})", flush=True)

    res = json.load(open(V5_RESULTS, encoding="utf-8"))
    wf_lgb = res["stage_b_walkforward"]["summary"]["LightGBM"]
    ho_lgb = res["stage_b_holdout"]["summary"]["LightGBM"]
    meta = {
        "version": "v5_player_combo",
        "promoted_date": time.strftime("%Y-%m-%d"),
        "feature_set": "V5_ALL",
        "n_features": len(feats),
        "features": feats,
        "clf_type": "LGBMClassifier",
        "clf_params": V5_LGB_PARAMS,
        "reg_params": REG_PARAMS,
        "rho": float(rho),
        "blend_w": 0.0,
        "lightgbm_version": lgb.__version__,
        "sklearn_version": sklearn.__version__,
        "numpy_version": np.__version__,
        "python_version": platform.python_version(),
        "history_matches": int(df["match_id"].nunique()),
        "walkforward_2022_2026": {
            "n_matches": wf_lgb["n_matches"],
            "logloss": round(wf_lgb["logloss"], 5),
            "rps": round(wf_lgb["rps"], 5),
            "accuracy": round(wf_lgb["accuracy"], 4),
            "binary_roc_auc": round(wf_lgb["binary_roc_auc"], 4),
            "vs_v3_ll_gain": round(wf_lgb["vs_v3"]["ll_gain"], 5),
            "vs_v3_p_better": wf_lgb["vs_v3"]["p_better_ll"],
        },
        "holdout_2023_2026": {
            "n_matches": ho_lgb["n_matches"],
            "logloss": round(ho_lgb["logloss"], 5),
            "rps": round(ho_lgb["rps"], 5),
            "accuracy": round(ho_lgb["accuracy"], 4),
            "binary_roc_auc": round(ho_lgb["binary_roc_auc"], 4),
            "home_gap": round(ho_lgb["home_gap"], 4),
            "draw_gap": round(ho_lgb["draw_gap"], 4),
            "vs_v3_ll_gain": round(ho_lgb["vs_v3"]["ll_gain"], 5),
            "vs_v3_p_better": ho_lgb["vs_v3"]["p_better_ll"],
        },
        "trained_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    with open(os.path.join(MODEL_DIR, "model_meta.json"), "w", encoding="utf-8") as fh:
        json.dump(meta, fh, indent=2)
    print("[v5_build] Updated models/model_meta.json", flush=True)


if __name__ == "__main__":
    archive_v3_if_needed()
    build_combo_state()
    train_v5_bundle()
