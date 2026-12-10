"""상단 탁도 전용 ML 판정 (자문 모드 전용).

인터넷·서버·API 키 없이 MIC 안에서 돌아갑니다. 표준 라이브러리만 씁니다.
학습은 tools/train_ml_judge.py 가 시뮬레이션 데이터로 하고, 이 모듈은 추론만 합니다.

설계
- 특징은 전부 무차원(스케일 무관)입니다. 시뮬레이션 단위(NTU)와 실제 전압(V)의
  절대값이 달라도 모양(올랐는지·평평한지)은 같기 때문입니다. 절대값(평균·최소·최대)은
  특징으로 쓰지 않습니다.
- 잡음은 윈도우 안의 이웃 값 차이로 추정합니다(추세를 빼고 잡음만 봅니다).
  처음 2초 5개 샘플의 표준편차만으로는 잡음을 믿을 수 없어서 쓰지 않습니다.
- 하드 가드: 값이 기준선에서 오른 적이 없으면 완료가 아닙니다. 처음 평평한 구간에서
  가짜 후보가 뜨는 것을 막습니다.
- 자문 모드만 지원합니다. 판정 결과를 기록만 하고, 규칙 판정·정지 경로를 건드리지
  않습니다.
"""
import json
import math
import os
from collections import deque
from typing import Any, Deque, Dict, List, Optional, Tuple

DEFAULT_MODEL_FILENAME = "ml_top_judge_v1.json"
FEATURE_NAMES = ("elapsed_s", "rise_snr", "flat_n", "slope_n")
# NOTE: rise_snr = 상승 / 잡음 (신호 대 잡음비). flat_n/slope_n 은 상승폭으로 나눈 값.
# elapsed_s 는 초 단위 그대로 들어갑니다 (트리는 스케일에 무관합니다).


def _mean(values: List[float]) -> float:
    return sum(values) / len(values)


def _std(values: List[float]) -> float:
    if len(values) < 2:
        return 0.0
    m = _mean(values)
    return math.sqrt(sum((v - m) ** 2 for v in values) / len(values))


def _slope(xs: List[float], ys: List[float]) -> float:
    """최소제곱 기울기(초당 변화)."""
    n = len(xs)
    if n < 2:
        return 0.0
    mx, my = _mean(xs), _mean(ys)
    den = sum((x - mx) ** 2 for x in xs)
    if den <= 0.0:
        return 0.0
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den


def _diff_noise(values: List[float]) -> float:
    """이웃 값 차이로 잡음 표준편차를 추정합니다 (추세 제거)."""
    if len(values) < 3:
        return 0.0
    diffs = [values[i + 1] - values[i] for i in range(len(values) - 1)]
    return _std(diffs) / math.sqrt(2.0)


def _sigmoid(z: float) -> float:
    if z >= 0.0:
        return 1.0 / (1.0 + math.exp(-z))
    e = math.exp(z)
    return e / (1.0 + e)


def load_model(path: Optional[str] = None) -> Dict[str, Any]:
    """모델 JSON을 읽습니다. path가 없으면 이 파일 옆의 기본 파일을 씁니다."""
    if path is None:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), DEFAULT_MODEL_FILENAME)
    elif not os.path.isabs(path):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), path)
    if not os.path.exists(path):
        raise ValueError("ML 모델 파일을 찾을 수 없습니다: {}".format(path))
    with open(path, "r", encoding="utf-8") as f:
        model = json.load(f)
    if list(model.get("features", [])) != list(FEATURE_NAMES):
        raise ValueError("ML 모델 특징이 다릅니다(기대: {}): {}".format(FEATURE_NAMES, path))
    fmt = model.get("format")
    if fmt == "logistic_regression":
        for key in ("scaler", "coefficients", "intercept", "threshold"):
            if key not in model:
                raise ValueError("ML 모델 파일에 '{}' 항목이 없습니다: {}".format(key, path))
    elif fmt == "decision_tree":
        if "tree" not in model or "threshold" not in model:
            raise ValueError("ML 모델 파일에 'tree'/'threshold' 항목이 없습니다: {}".format(path))
    else:
        raise ValueError("ML 모델 형식을 알 수 없습니다('{}'): {}".format(fmt, path))
    return model


def _tree_probability(tree: Dict[str, Any], raw: List[float]) -> float:
    node = tree
    while "feature" in node:
        if raw[int(node["feature"])] <= float(node["threshold"]):
            node = node["left"]
        else:
            node = node["right"]
    return float(node["value"])


def window_features(window: List[Tuple[float, float]], baseline_mean: float,
                    baseline_std: float, max_rise: float, elapsed_s: float,
                    window_s: float, rise_guard_sigma: float) -> Dict[str, float]:
    """5초 윈도우 + 기준선에서 무차원 특징을 계산합니다(학습·추론 공용)."""
    vals = [v for (_t, v) in window]
    times = [t for (t, _v) in window]
    mean = _mean(vals)
    std = _std(vals)
    slope = _slope(times, vals)
    vmin, vmax = min(vals), max(vals)
    rise = mean - baseline_mean
    noise = _diff_noise(vals)
    if noise <= 0.0:
        noise = max(baseline_std, 1e-9)
    noise_floor = max(rise_guard_sigma * noise, 1e-9)
    scale = max(max_rise, noise_floor)
    rise_snr = max(rise, 0.0) / noise_floor
    flat_n = (vmax - vmin) / scale
    slope_n = slope * window_s / scale
    return {
        "elapsed_s": float(elapsed_s),
        "rise_snr": rise_snr,
        "flat_n": flat_n,
        "slope_n": slope_n,
        "mean": mean,
        "std": std,
        "slope": slope,
        "vmin": vmin,
        "vmax": vmax,
        "rise": rise,
        "noise": noise,
        "baseline_mean": baseline_mean,
        "baseline_std": baseline_std,
        "scale": scale,
    }


class MlTopJudge:
    """상단 탁도 스트리밍 판정. 한 주기에 값 하나씩 넣습니다."""

    def __init__(self, model: Dict[str, Any], window_s: float = 5.0, interval_s: float = 0.5,
                 baseline_s: float = 2.0, min_elapsed_s: float = 10.0,
                 confirm_cycles: int = 2) -> None:
        self.model = model
        self.window_s = float(window_s)
        self.interval_s = float(interval_s)
        self.baseline_s = float(baseline_s)
        self.min_elapsed_s = float(min_elapsed_s)
        self.confirm_cycles = int(confirm_cycles)
        self.rise_guard_sigma = float(model.get("rise_guard_sigma", 5.0))
        self.threshold = float(model.get("threshold", 0.5))
        self._samples = deque()  # type: Deque[Tuple[float, float]]
        self._baseline = None  # type: Optional[Tuple[float, float]]
        self._max_rise = 0.0
        self._confirm = 0
        self.first_complete_elapsed = None  # type: Optional[float]

    # ------------------------------------------------------------------ #
    def observe(self, elapsed_s: float, value: Optional[float]) -> Optional[Dict[str, Any]]:
        """한 주기 값을 넣고 판정 dict를 돌려줍니다. 값 없으면 None. 절대 예외를 던지지 않습니다."""
        try:
            if value is None:
                return None
            v = float(value)
            if not math.isfinite(v):
                return None
            t = float(elapsed_s)
            if not math.isfinite(t):
                return None
        except (TypeError, ValueError):
            return None
        self._samples.append((t, v))
        while len(self._samples) > 400:  # 메모리 상한(약 200초분)
            self._samples.popleft()
        if self._baseline is None:
            early = [vv for (tt, vv) in self._samples if tt <= self.baseline_s + 1e-9]
            if len(early) < 3:
                return None
            self._baseline = (_mean(early), _std(early))
        win = [(tt, vv) for (tt, vv) in self._samples if tt > t - self.window_s - 1e-9]
        need = int(round(self.window_s / self.interval_s * 0.9))
        if len(win) < need:
            return None
        base_mean, base_std = self._baseline
        win_mean = _mean([vv for (_tt, vv) in win])
        rise = win_mean - base_mean
        if rise > self._max_rise:
            self._max_rise = rise
        feats = window_features(win, base_mean, base_std, self._max_rise, t,
                                self.window_s, self.rise_guard_sigma)
        return self._decide(feats, t)

    # ------------------------------------------------------------------ #
    def _model_probability(self, feats: Dict[str, float]) -> float:
        raw = [float(feats[name]) for name in FEATURE_NAMES]
        fmt = self.model.get("format")
        if fmt == "decision_tree":
            return _tree_probability(self.model["tree"], raw)
        scaler = self.model["scaler"]
        mean = scaler["mean"]
        std = scaler["std"]
        z = float(self.model["intercept"])
        for coef, f, m, s in zip(self.model["coefficients"], raw, mean, std):
            z += float(coef) * (float(f) - float(m)) / float(s)
        return _sigmoid(z)

    def _decide(self, feats: Dict[str, float], t: float) -> Dict[str, Any]:
        p = self._model_probability(feats)
        model_complete = p >= self.threshold
        guard_blocked = feats["rise"] <= self.rise_guard_sigma * max(feats["noise"], 1e-9)
        # 센서가 아예 멈춘 경우(5초 동안 값이 한 자리도 안 바뀜): 레지스터가 갱신이 안 되는
        # 상태라 완료로 보면 안 됩니다. (잡음이 있는 정상 센서는 범위가 0이 되지 않습니다.)
        frozen = (feats["vmax"] - feats["vmin"]) <= 1e-12
        too_early = t < self.min_elapsed_s
        if model_complete and not guard_blocked and not frozen and not too_early:
            self._confirm += 1
        else:
            self._confirm = 0
        complete = self._confirm >= self.confirm_cycles
        if complete and self.first_complete_elapsed is None:
            self.first_complete_elapsed = t
        if guard_blocked:
            reason = "값이 오른 적이 없음 (상승 {:.2f}, 잡음 {:.2f})".format(
                feats["rise"], feats["noise"])
            confidence = 0.95
        elif frozen:
            reason = "값이 전혀 안 바뀜 (센서 멈춤 의심)"
            confidence = 0.95
        elif too_early:
            reason = "최소 시간 전 (경과 {:.1f}초)".format(t)
            confidence = 0.90
        elif complete:
            reason = "완료: 상승 {:.1f}, 5초 흔들림 {:.3f}".format(feats["rise"], feats["flat_n"])
            confidence = p
        elif model_complete:
            reason = "완료 직전 (확인 중 {}/{})".format(self._confirm, self.confirm_cycles)
            confidence = p
        else:
            reason = "아직 섞이는 중: 상승 {:.1f}, 5초 흔들림 {:.3f}".format(
                feats["rise"], feats["flat_n"])
            confidence = 1.0 - p
        return {
            "complete": bool(complete),
            "model_complete": bool(model_complete),
            "confidence": round(float(confidence), 4),
            "probability": round(float(p), 4),
            "reason": reason,
            "features": {k: (round(v, 6) if isinstance(v, float) else v)
                         for k, v in feats.items()},
        }


def judge_top(samples: List[Tuple[float, float]], elapsed_s: float,
              model: Optional[Dict[str, Any]] = None,
              min_elapsed_s: float = 10.0) -> Optional[Dict[str, Any]]:
    """배치 전체 샘플을 한 번에 넣어 마지막 시점 판정을 돌려줍니다(분석·테스트용)."""
    if model is None:
        model = load_model()
    judge = MlTopJudge(model, min_elapsed_s=min_elapsed_s)
    last = None  # type: Optional[Dict[str, Any]]
    for (t, v) in samples:
        out = judge.observe(t, v)
        if out is not None:
            last = out
        if t >= elapsed_s:
            break
    return last
