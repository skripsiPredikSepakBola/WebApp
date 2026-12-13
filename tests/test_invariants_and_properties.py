"""Property-based & invariant fuzz test suite for PitchPulse AI (v5).

Covers:
  - Past-bug regressions (TreeSHAP sum identity, CSS var(--muted), modal DOM structure,
    marquee preset existence, health/status endpoints).
  - Implicit mathematical & domain invariants across 80+ randomized and adversarial matchups:
    probability simplex, zero NaN/Inf, 6x6 score grid bounds, exact neutral swap symmetry,
    identical-team home advantage & neutral coin-flip, knockout advance conservation,
    outfield-in-GK penalty, and extreme/degenerate XI inputs.
"""
import json
import math
import os
import random
import re
import sys

os.environ.setdefault("PITCHPULSE_USE_BUNDLE", "1")
os.environ["PITCHPULSE_DISABLE_SYNC_LOG"] = "1"

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import numpy as np  # noqa: E402
import app as m  # noqa: E402

DEFAULT_ROLES = ["GK", "LB", "CB", "CB", "RB", "CM", "CM", "CAM", "LW", "ST", "RW"]


def _assert_finite_tree(obj, path="root"):
    if isinstance(obj, float):
        assert not (math.isnan(obj) or math.isinf(obj)), f"Non-finite float at {path}: {obj}"
    elif isinstance(obj, dict):
        for k, v in obj.items():
            _assert_finite_tree(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            _assert_finite_tree(v, f"{path}[{i}]")


def _build_side(p_map, preset_name):
    pr = m.presets[preset_name]
    roles = pr.get("roles") or DEFAULT_ROLES
    starters = []
    for nm, r in zip(pr["starters"][:11], roles):
        p = p_map.get(nm)
        starters.append({"id": p["id"], "name": nm, "slot_pos": r} if p else {"name": nm, "slot_pos": r})
    subs = []
    for nm in (pr.get("subs") or [])[:7]:
        p = p_map.get(nm)
        if p:
            subs.append({"id": p["id"], "name": nm, "slot_pos": p.get("role") or "CM"})
    return starters, subs


def _predict(client, home_name, away_name, home_st, away_st, home_sb=None, away_sb=None, **extra):
    payload = {
        "home_name": home_name,
        "away_name": away_name,
        "home_starters": home_st,
        "away_starters": away_st,
        "home_subs": home_sb or [],
        "away_subs": away_sb or [],
        **extra,
    }
    resp = client.post("/api/predict", json=payload)
    assert resp.status_code == 200, (home_name, away_name, extra, resp.status_code, resp.get_data(as_text=True))
    data = resp.get_json()
    assert data.get("status") == "success", data
    _assert_finite_tree(data)
    return data


def _assert_valid_prediction_invariants(data):
    p = data["probabilities"]
    for k in ("home", "draw", "away"):
        assert 0.0 <= p[k] <= 100.0, p
    assert abs((p["home"] + p["draw"] + p["away"]) - 100.0) <= 0.25, p

    sp = data["score_prediction"]
    assert sp["projected_home_xg"] > 0.0 and sp["projected_away_xg"] > 0.0, sp
    assert 0.0 <= sp["over_2_5_prob"] <= 100.0, sp
    grid = sp["score_grid"]
    assert len(grid) == 6 and all(len(row) == 6 for row in grid), grid
    flat_grid = [cell for row in grid for cell in row]
    assert all(cell >= 0.0 for cell in flat_grid), flat_grid
    assert sum(flat_grid) <= 100.5, sum(flat_grid)
    assert len(data.get("xai_drivers", [])) > 0, data


def test_past_bug_regressions(client):
    # 1. PureLGBMClassifier TreeSHAP sum identity
    clf = m.MODEL_BUNDLE["clf"]
    rng = np.random.default_rng(7)
    X = rng.normal(size=(20, 55))
    X[0, [0, 12, 33]] = np.nan
    contrib_sum = clf.predict_contrib(X).sum(axis=2)
    raw = clf.raw_scores(X)
    max_shap_err = float(np.max(np.abs(contrib_sum - raw)))
    assert max_shap_err < 1e-12, f"TreeSHAP identity violated: {max_shap_err}"

    # 2. CSS var(--muted) regression & DOM/cache-buster checks
    with open(os.path.join(ROOT, "static", "css", "style.css"), "r", encoding="utf-8") as f:
        css = f.read()
    assert "var(--muted)" not in css, "Found invalid var(--muted) typo in style.css"

    with open(os.path.join(ROOT, "templates", "index.html"), "r", encoding="utf-8") as f:
        html = f.read()
    dlg_m = re.search(r'<dialog[^>]*id="sync-dlg"[\s\S]*?</dialog>', html)
    assert dlg_m and 'id="thesis-tabs"' in dlg_m.group(0), "#thesis-tabs must live inside #sync-dlg"
    assert 'id="thesis-sync-card"' not in html, "Legacy #thesis-sync-card must not exist"
    versions = re.findall(r'\?v=([A-Za-z0-9_]+)', html)
    assert len(versions) >= 3 and len(set(versions)) == 1, f"Inconsistent asset cache-busters: {versions}"

    # 3. Frontend marquee matchups must all exist in preset_lineups.json
    with open(os.path.join(ROOT, "static", "js", "app.js"), "r", encoding="utf-8") as f:
        js = f.read()
    arr_m = re.search(r"const INITIAL_MARQUEE_MATCHUPS\s*=\s*\[([\s\S]*?)\];", js)
    assert arr_m, "INITIAL_MARQUEE_MATCHUPS not found in app.js"
    pairs = re.findall(r"\[\s*'([^']+)'\s*,\s*'([^']+)'\s*\]", arr_m.group(1))
    assert len(pairs) >= 6
    for h, a in pairs:
        assert h in m.presets and a in m.presets, f"Missing marquee preset: {h} vs {a}"

    # 4. Health & API routes return 200
    for route in ("/", "/api/sync/status", "/api/thesis-metrics"):
        r = client.get(route)
        assert r.status_code == 200, (route, r.status_code)


def test_random_matchup_invariants(client, p_map):
    rng = random.Random(42)
    valid_presets = [k for k, v in m.presets.items() if len(v.get("starters") or []) >= 11]
    assert len(valid_presets) >= 40

    # 5. Simplex & finite invariant across 40 random matchups
    for _ in range(40):
        h, a = rng.sample(valid_presets, 2)
        h_st, h_sb = _build_side(p_map, h)
        a_st, a_sb = _build_side(p_map, a)
        d = _predict(client, h, a, h_st, a_st, h_sb, a_sb, neutral=rng.choice([False, True]))
        _assert_valid_prediction_invariants(d)

    # 6. Exact neutral swap symmetry across 20 random matchups
    for _ in range(20):
        h, a = rng.sample(valid_presets, 2)
        h_st, h_sb = _build_side(p_map, h)
        a_st, a_sb = _build_side(p_map, a)
        d1 = _predict(client, h, a, h_st, a_st, h_sb, a_sb, neutral=True)
        d2 = _predict(client, a, h, a_st, h_st, a_sb, h_sb, neutral=True)
        p1, p2 = d1["probabilities"], d2["probabilities"]
        assert abs(p1["home"] - p2["away"]) < 1e-9, (h, a, p1, p2)
        assert abs(p1["draw"] - p2["draw"]) < 1e-9, (h, a, p1, p2)
        assert abs(d1["score_prediction"]["projected_home_xg"] - d2["score_prediction"]["projected_away_xg"]) < 1e-9

    # 7. Identical-team A vs A: neutral coin-flip & non-negative home advantage
    for t in rng.sample(valid_presets, 10):
        st, sb = _build_side(p_map, t)
        dn = _predict(client, t, t, st, st, sb, sb, neutral=True)
        assert abs(dn["probabilities"]["home"] - dn["probabilities"]["away"]) < 1e-9, (t, dn["probabilities"])
        dh = _predict(client, t, t, st, st, sb, sb, neutral=False)
        assert dh["probabilities"]["home"] >= dh["probabilities"]["away"] - 0.1, (t, dh["probabilities"])

    # 8. Knockout advance conservation across 10 random matchups
    for _ in range(10):
        h, a = rng.sample(valid_presets, 2)
        h_st, _ = _build_side(p_map, h)
        a_st, _ = _build_side(p_map, a)
        d = _predict(client, h, a, h_st, a_st, knockout=True)
        ko = d.get("knockout")
        assert ko is not None, "knockout=True must return knockout dict"
        assert abs((ko["advance_home"] + ko["advance_away"]) - 100.0) <= 0.25, ko


def test_outfield_in_gk_and_adversarial_inputs(client, p_map):
    # 9. Outfield-in-GK penalty invariant
    sp_st, sp_sb = _build_side(p_map, "Spain (National Team)")
    en_st, en_sb = _build_side(p_map, "England (National Team)")
    base = _predict(client, "Spain (National Team)", "England (National Team)", sp_st, en_st, sp_sb, en_sb)
    strikers = [p for p in m.players_lite if p.get("pos") == "ATT" and p.get("rating", 0) > 85]
    assert strikers
    bad_sp = [{"id": strikers[0]["id"], "name": strikers[0]["name"], "slot_pos": "GK"}] + sp_st[1:]
    oop = _predict(client, "Spain (National Team)", "England (National Team)", bad_sp, en_st, sp_sb, en_sb)
    assert oop["home_stats"]["has_outfield_in_gk"] is True
    assert oop["home_stats"]["overall_mean_GK"] < base["home_stats"]["overall_mean_GK"]

    # 10. Adversarial edge-case counterexample hunt
    gks = [{"id": p["id"], "name": p["name"], "slot_pos": "GK"} for p in m.players_lite if p.get("pos") == "GK"][:11]
    atts = [{"id": p["id"], "name": p["name"], "slot_pos": "ST"} for p in m.players_lite if p.get("pos") == "ATT"][:11]

    edge_cases = [
        ("All-GK vs All-ST", "GKs XI", "STs XI", gks, atts, {}),
        ("Duplicate player in XI", "Dup FC", "England (National Team)", [sp_st[0]] * 11, en_st, {}),
        ("Partial 7-player XI", "Short FC", "England (National Team)", sp_st[:7], en_st, {}),
        ("Legend squads", "Real Madrid Legends", "FC Barcelona Legends", *_build_side_pair(p_map, "Real Madrid Legends", "FC Barcelona Legends"), {}),
        ("Historical date 2022-11", "Spain (National Team)", "England (National Team)", sp_st, en_st, {"report_date": "2022-11"}),
        ("Unknown club names", "Totally Fake FC", "Another Mythic United", sp_st, en_st, {}),
    ]
    for label, h_name, a_name, h_xi, a_xi, extra in edge_cases:
        d = _predict(client, h_name, a_name, h_xi, a_xi, **extra)
        _assert_valid_prediction_invariants(d)
        print(f"  Edge OK [{label}]: {d['probabilities']}")


    # 11. Multi-position alt_roles + new/unseen player fallback
    multi = [p for p in m.players_lite if p.get("alt_roles")]
    assert len(multi) > 10000, f"Expected >10k multi-position players, got {len(multi)}"
    sample_p = multi[0]
    for alt_r in sample_p["alt_roles"]:
        eff_r, pen = m.calculate_player_effective_rating(sample_p, alt_r)
        assert pen == 0 and eff_r == float(sample_p["rating"]), (sample_p["name"], alt_r, eff_r, pen)

    new_player = {"id": 999999999, "name": "Synthetic Rookie", "pos": "MID", "role": "CM", "rating": 80}
    eff_adj, pen_adj = m.calculate_player_effective_rating(new_player, "CDM")
    assert pen_adj == 2 and eff_adj == 78.0, (eff_adj, pen_adj)
    eff_gk, pen_gk = m.calculate_player_effective_rating({"pos": "ATT", "role": "ST", "rating": 80}, "GK")
    assert pen_gk >= 40 and eff_gk < 45.0, (eff_gk, pen_gk)

    # 12. Frontend FORMATION_LAYOUTS <-> Backend FORMATION_ROLES exact 1-to-1 parity
    with open(os.path.join(ROOT, "static", "js", "app.js"), "r", encoding="utf-8") as f:
        js_src = f.read()
    fl_m = re.search(r"const FORMATION_LAYOUTS\s*=\s*\{([\s\S]*?)\n\};", js_src)
    assert fl_m, "FORMATION_LAYOUTS not found in app.js"
    js_formations = {}
    for fm, body in re.findall(r"'([^']+)'\s*:\s*\[([\s\S]*?)\]", fl_m.group(1)):
        js_formations[fm] = re.findall(r"role:\s*'([^']+)'", body)
    assert set(js_formations.keys()) == set(m.FORMATION_ROLES.keys()), (
        set(js_formations.keys()) ^ set(m.FORMATION_ROLES.keys())
    )
    for fname, f_roles in m.FORMATION_ROLES.items():
        assert len(f_roles) == 11, (fname, f_roles)
        assert js_formations[fname] == f_roles, (fname, js_formations[fname], f_roles)
    assert m.FORMATION_ROLES["4-2-3-1"].count("CM") == 2, m.FORMATION_ROLES["4-2-3-1"]


def _build_side_pair(p_map, h, a):
    h_st, _ = _build_side(p_map, h)
    a_st, _ = _build_side(p_map, a)
    return h_st, a_st


def run_all():
    m._ensure_models()
    client = m.app.test_client()
    p_map = {p["name"]: p for p in m.players_lite}
    test_past_bug_regressions(client)
    test_random_matchup_invariants(client, p_map)
    test_outfield_in_gk_and_adversarial_inputs(client, p_map)
    print("ALL_PROPERTY_AND_INVARIANT_TESTS_PASSED")


if __name__ == "__main__":
    run_all()
