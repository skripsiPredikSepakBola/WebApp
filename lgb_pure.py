"""Pure-NumPy LightGBM multiclass evaluator (zero libgomp / lightgbm runtime dependency)."""
import numpy as np


class PureLGBMClassifier:
    """Bit-exact LightGBM multiclass tree-ensemble evaluator using NumPy only."""

    def __init__(self, trees, num_class, n_features):
        # trees: list of tuples (feat, thresh, left, right, val, is_leaf, default_left)
        self.trees = trees
        self.num_class = int(num_class)
        self.n_features = int(n_features)
        self._packed = None

    def _ensure_packed(self):
        packed = getattr(self, "_packed", None)
        if packed is not None:
            return packed
        n_trees = len(self.trees)
        max_nodes = max(len(t[0]) for t in self.trees)
        p_feat = np.full((n_trees, max_nodes), 0, dtype=np.int16)
        p_thresh = np.zeros((n_trees, max_nodes), dtype=np.float64)
        p_left = np.zeros((n_trees, max_nodes), dtype=np.int16)
        p_right = np.zeros((n_trees, max_nodes), dtype=np.int16)
        p_val = np.zeros((n_trees, max_nodes), dtype=np.float64)
        p_is_leaf = np.ones((n_trees, max_nodes), dtype=bool)
        p_def_left = np.ones((n_trees, max_nodes), dtype=bool)
        p_class = (np.arange(n_trees, dtype=np.int32) % self.num_class)

        max_depth = 0
        for ti, (feat, thresh, left, right, val, is_leaf, default_left) in enumerate(self.trees):
            m = len(feat)
            p_feat[ti, :m] = np.where(is_leaf, 0, feat)
            p_thresh[ti, :m] = thresh
            p_left[ti, :m] = np.where(is_leaf, 0, left)
            p_right[ti, :m] = np.where(is_leaf, 0, right)
            p_val[ti, :m] = val
            p_is_leaf[ti, :m] = is_leaf
            p_def_left[ti, :m] = default_left
            # Compute tree depth once
            stack = [(0, 0)]
            while stack:
                ni, d = stack.pop()
                if d > max_depth:
                    max_depth = d
                if not is_leaf[ni]:
                    stack.append((int(left[ni]), d + 1))
                    stack.append((int(right[ni]), d + 1))

        packed = (
            np.arange(n_trees, dtype=np.int32),
            p_feat,
            p_thresh,
            p_left,
            p_right,
            p_val,
            p_is_leaf,
            p_def_left,
            p_class,
            max_depth,
        )
        self._packed = packed
        return packed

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
        t_idx, p_feat, p_thresh, p_left, p_right, p_val, p_is_leaf, p_def_left, p_class, max_depth = self._ensure_packed()
        n_trees = len(t_idx)

        if n == 1:
            row = arr[0]
            nodes = np.zeros(n_trees, dtype=np.int32)
            for _ in range(max_depth):
                leaf = p_is_leaf[t_idx, nodes]
                if leaf.all():
                    break
                f = p_feat[t_idx, nodes]
                v = row[f]
                is_nan = np.isnan(v)
                go_left = np.where(is_nan, p_def_left[t_idx, nodes], v <= p_thresh[t_idx, nodes])
                nxt = np.where(go_left, p_left[t_idx, nodes], p_right[t_idx, nodes])
                nodes = np.where(leaf, nodes, nxt)
            leaf_vals = p_val[t_idx, nodes]
            return np.bincount(p_class, weights=leaf_vals, minlength=k).reshape(1, k)

        # Vectorized across all rows and all trees simultaneously
        nodes = np.zeros((n, n_trees), dtype=np.int32)
        t_grid = np.broadcast_to(t_idx, (n, n_trees))
        for _ in range(max_depth):
            leaf = p_is_leaf[t_grid, nodes]
            if leaf.all():
                break
            f = p_feat[t_grid, nodes]
            v = np.take_along_axis(arr, f, axis=1)
            is_nan = np.isnan(v)
            go_left = np.where(is_nan, p_def_left[t_grid, nodes], v <= p_thresh[t_grid, nodes])
            nxt = np.where(go_left, p_left[t_grid, nodes], p_right[t_grid, nodes])
            nodes = np.where(leaf, nodes, nxt)
        leaf_vals = p_val[t_grid, nodes]
        scores = np.zeros((n, k), dtype=np.float64)
        for c in range(k):
            scores[:, c] = leaf_vals[:, c::k].sum(axis=1)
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
        t_idx, p_feat, p_thresh, p_left, p_right, p_val, p_is_leaf, p_def_left, p_class, max_depth = self._ensure_packed()
        n_trees = len(t_idx)
        out = np.zeros((n, k, nf + 1), dtype=np.float64)
        root_vals = p_val[:, 0]
        for c in range(k):
            out[:, c, nf] = root_vals[c::k].sum()

        for r_i in range(n):
            row = arr[r_i]
            nodes = np.zeros(n_trees, dtype=np.int32)
            for _ in range(max_depth):
                active = ~p_is_leaf[t_idx, nodes]
                if not active.any():
                    break
                at = t_idx[active]
                an = nodes[active]
                f = p_feat[at, an]
                v = row[f]
                is_nan = np.isnan(v)
                go_left = np.where(is_nan, p_def_left[at, an], v <= p_thresh[at, an])
                nxt = np.where(go_left, p_left[at, an], p_right[at, an])
                delta = p_val[at, nxt] - p_val[at, an]
                np.add.at(out[r_i], (p_class[at], f), delta)
                nodes[active] = nxt
        return out
