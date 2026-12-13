"""The model of M7 as one estimator, so that everything fitted sits inside a scikit-learn Pipeline and is fitted on training rows only.

BaselineAdjusted predicts the target as the BASELINE (the point's training mean) plus an adjustment: a ridge fitted on the anomaly
(target minus that mean) with three kinds of features: the anomaly of the previous block, the wave of the previous block, the block
of the day. Its "zero" is the baseline, and every coefficient is an adjustment you can read.
Everything it learns (the point means, the wave range for the guard, the scaler, the ridge) is learned inside fit().
"""
import numpy as np
import pandas as pd
from sklearn.base import BaseEstimator, RegressorMixin
from sklearn.linear_model import Ridge
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

FEATURES = ["prev_anom", "prev_wave_mean", "blk_1", "blk_2", "blk_3"]    # block 0 is the reference
RAW_COLUMNS = ["point_key", "prev_share", "prev_wave_mean", "target_block"]


class BaselineAdjusted(BaseEstimator, RegressorMixin):
    def __init__(self, alpha=1.0):
        self.alpha = alpha

    def _design(self, X):
        level = X["point_key"].map(self.level_).fillna(self.overall_)       # a point never seen in training gets the overall mean
        D = pd.DataFrame({"prev_anom": X["prev_share"] - level, "prev_wave_mean": X["prev_wave_mean"]}, index=X.index)
        for b in (1, 2, 3):
            D["blk_%d" % b] = (X["target_block"] == b).astype(float)
        return level.to_numpy(), D[FEATURES]

    def fit(self, X, y):
        y = pd.Series(np.asarray(y, dtype=float), index=X.index)
        self.level_ = y.groupby(X["point_key"]).mean().to_dict()             # the baseline: fitted on the training rows
        self.overall_ = float(y.mean())
        self.wave_range_ = (float(X["prev_wave_mean"].min()), float(X["prev_wave_mean"].max()))
        level, D = self._design(X)
        self.inner_ = Pipeline([("scale", StandardScaler()), ("ridge", Ridge(alpha=self.alpha))]).fit(D, y.to_numpy() - level)
        return self

    def predict(self, X):
        """The guard: a row whose wave lies outside the training range, or whose point was never seen, gets the baseline."""
        level, D = self._design(X)
        lo, hi = self.wave_range_
        self.fell_back_ = ((X["prev_wave_mean"] < lo) | (X["prev_wave_mean"] > hi) | ~X["point_key"].isin(list(self.level_))).to_numpy()
        pred = np.where(self.fell_back_, level, level + self.inner_.predict(D))
        return np.clip(pred, 0.0, 1.0)                                       # a share is between 0 and 1 (a fixed rule, not fitted)

    @property
    def coef_(self):
        return dict(zip(FEATURES, (float(c) for c in self.inner_.named_steps["ridge"].coef_)))
