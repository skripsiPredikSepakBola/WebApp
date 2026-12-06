"""Pure-NumPy LightGBM multiclass evaluator (zero libgomp / lightgbm runtime dependency)."""
import numpy as np


class PureLGBMClassifier:
    """Bit-exact LightGBM multiclass tree-ensemble evaluator using NumPy only."""

    def __init__(self, trees, num_class, n_features):
        # trees: list of tuples (feat, thresh, left, right, val, is_leaf, default_left)
        self.trees = trees
        self.num_class = int(num_class)
        self.n_features = int(n_features)

    @classmethod
    def from_lgbm(cls, clf):
        dump = clf.booster_.dump_model()
        num_class = int(dump["num_class"])
        n_features = int(dump["max_feature_idx"]) + 1
        trees = []
        for t_info in dump["tree_info"]:
            nodes = []

            def _visit(node):
                idx = len(nodes)
                nodes.append(None)
                if "leaf_value" in node:
                    nodes[idx] = (
                        -1,
                        0.0,
                        -1,
                        -1,
                        float(node["leaf_value"]),
                        True,
                        True,
                    )
                else:
                    l_idx = _visit(node["left_child"])
                    r_idx = _visit(node["right_child"])
                    nodes[idx] = (
                        int(node["split_feature"]),
                        float(node["threshold"]),
                        l_idx,
                        r_idx,
                        float(node.get("internal_value", 0.0)),
                        False,
                        bool(node.get("default_left", True)),
                    )
                return idx

            _visit(t_info["tree_structure"])
            feat = np.array([n[0] for n in nodes], dtype=np.int16)
            thresh = np.array([n[1] for n in nodes], dtype=np.float64)
            left = np.array([n[2] for n in nodes], dtype=np.int16)
            right = np.array([n[3] for n in nodes], dtype=np.int16)
            val = np.array([n[4] for n in nodes], dtype=np.float64)
            is_leaf = np.array([n[5] for n in nodes], dtype=bool)
            default_left = np.array([n[6] for n in nodes], dtype=bool)
            trees.append((feat, thresh, left, right, val, is_leaf, default_left))
        return cls(trees, num_class, n_features)

    def raw_scores(self, X):
        arr = np.asarray(X, dtype=np.float64)
        if arr.ndim == 1:
            arr = arr.reshape(1, -1)
        n = arr.shape[0]
        k = self.num_class
        scores = np.zeros((n, k), dtype=np.float64)
        for t_idx, (feat, thresh, left, right, val, is_leaf, default_left) in enumerate(self.trees):
            c = t_idx % k
            if n == 1:
                idx = 0
                row = arr[0]
                while not is_leaf[idx]:
                    v = row[feat[idx]]
                    if np.isnan(v):
                        idx = left[idx] if default_left[idx] else right[idx]
                    elif v <= thresh[idx]:
                        idx = left[idx]
                    else:
                        idx = right[idx]
                scores[0, c] += val[idx]
            else:
                idx = np.zeros(n, dtype=np.int32)
                active = ~is_leaf[idx]
                while active.any():
                    cur = idx[active]
                    f = feat[cur]
                    v = arr[active, f]
                    is_nan = np.isnan(v)
                    go_left = np.where(is_nan, default_left[cur], v <= thresh[cur])
                    idx[active] = np.where(go_left, left[cur], right[cur])
                    active = ~is_leaf[idx]
                scores[:, c] += val[idx]
        return scores

    def predict_proba(self, X):
        s = self.raw_scores(X)
        s = s - np.max(s, axis=1, keepdims=True)
        e = np.exp(s)
        return e / np.sum(e, axis=1, keepdims=True)

    def predict_contrib(self, X):
        """Exact path-value log-odds feature contributions summing to raw_scores(X)."""
        arr = np.asarray(X, dtype=np.float64)
        if arr.ndim == 1:
            arr = arr.reshape(1, -1)
        n = arr.shape[0]
        k = self.num_class
        nf = self.n_features
        out = np.zeros((n, k, nf + 1), dtype=np.float64)
        for r_i in range(n):
            row = arr[r_i]
            for t_idx, (feat, thresh, left, right, val, is_leaf, default_left) in enumerate(self.trees):
                c = t_idx % k
                idx = 0
                out[r_i, c, nf] += val[0]
                while not is_leaf[idx]:
                    f = feat[idx]
                    v = row[f]
                    if np.isnan(v):
                        nxt = left[idx] if default_left[idx] else right[idx]
                    elif v <= thresh[idx]:
                        nxt = left[idx]
                    else:
                        nxt = right[idx]
                    out[r_i, c, f] += val[nxt] - val[idx]
                    idx = nxt
        return out
