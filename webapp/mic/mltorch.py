"""AI 모드 PyTorch 학습 (MIC 안에서). torch 가 없으면 import 할 때 ImportError → mlstop 이 로지스틱으로 대신합니다.

모델 = 작은 신경망(MLP): 특징 3개 → 은닉 8개(tanh) → 합격 확률 1개(sigmoid).
    표준화 + 양/음 균형 가중치(BCE pos_weight) + Adam + weight decay, 전체 배치, 시드 고정(같은 데이터 → 같은 모델).
학습이 끝나면 가중치를 숫자 목록으로 꺼내 JSON 에 함께 저장합니다.
    → 교반 중 1초마다 하는 예측은 mlstop.predict 가 같은 계산(행렬곱 + tanh + sigmoid)을 표준 라이브러리로 합니다.
      (제어 루프가 torch 에 묶이지 않게: torch 가 깨져도 교반은 계속)
    .pt 파일(torch.save)도 같이 남겨서 PyTorch 로 다시 열어 볼 수 있습니다.
"""
from __future__ import annotations

import math
from typing import Any, Dict, List

import torch  # noqa: F401  (없으면 ImportError 그대로 올라감)
from torch import nn

HIDDEN = 8
SEED = 7


def _standardize(X: List[List[float]]):
    n, d = len(X), len(X[0])
    mean = [sum(r[j] for r in X) / n for j in range(d)]
    std = [math.sqrt(sum((r[j] - mean[j]) ** 2 for r in X) / n) or 1.0 for j in range(d)]
    return mean, std


def _net(d: int, hidden: int) -> nn.Module:
    return nn.Sequential(nn.Linear(d, hidden), nn.Tanh(), nn.Linear(hidden, 1))


def fit(X: List[List[float]], y: List[int], epochs: int = 400, hidden: int = HIDDEN, lr: float = 0.05,
        weight_decay: float = 1e-3, sample_weight: Any = None, progress: Any = None) -> Dict[str, Any]:
    """X, y → {kind: mlp, mean, std, w1, b1, w2, b2, engine: pytorch, torch_version, state_dict}.
    sample_weight: 샘플마다 가중치(증강 샘플은 실측보다 작게)."""
    torch.manual_seed(SEED)
    torch.set_num_threads(max(1, min(2, torch.get_num_threads())))   # MIC 의 다른 일(수집·화면) 방해 안 하게
    mean, std = _standardize(X)
    Z = torch.tensor([[(r[j] - mean[j]) / std[j] for j in range(len(mean))] for r in X], dtype=torch.float32)
    Y = torch.tensor([[float(v)] for v in y], dtype=torch.float32)
    n, pos = len(y), sum(y)
    neg = n - pos
    w_pos = n / (2.0 * pos) if pos else 1.0
    w_neg = n / (2.0 * neg) if neg else 1.0
    W = torch.tensor([[w_pos if v else w_neg] for v in y], dtype=torch.float32)
    if sample_weight is not None:
        W = W * torch.tensor([[float(v)] for v in sample_weight], dtype=torch.float32)
    W = W * (n / float(W.sum()))
    net = _net(Z.shape[1], hidden)
    opt = torch.optim.Adam(net.parameters(), lr=lr, weight_decay=weight_decay)
    loss_fn = nn.BCEWithLogitsLoss(weight=W)
    loss = None
    for ep in range(int(epochs)):
        opt.zero_grad()
        loss = loss_fn(net(Z), Y)
        loss.backward()
        opt.step()
        if progress is not None and (ep % 10 == 0 or ep == int(epochs) - 1):
            progress(ep + 1, int(epochs), float(loss.item()))   # 화면에 학습 과정(손실 곡선) 보여주기
    l1, l2 = net[0], net[2]
    return {"kind": "mlp", "mean": mean, "std": std,
            "w1": [[float(v) for v in row] for row in l1.weight.detach().tolist()],
            "b1": [float(v) for v in l1.bias.detach().tolist()],
            "w2": [float(v) for v in l2.weight.detach().tolist()[0]],
            "b2": float(l2.bias.detach().item()),
            "hidden": hidden, "final_loss": None if loss is None else round(float(loss.item()), 4),
            "engine": "pytorch", "torch_version": str(torch.__version__),
            "state_dict": net.state_dict()}


def predict_torch(model: Dict[str, Any], f: List[float]) -> float:
    """같은 가중치를 PyTorch 로 계산(테스트·확인용)."""
    net = _net(len(model["mean"]), int(model.get("hidden") or HIDDEN))
    with torch.no_grad():
        net[0].weight.copy_(torch.tensor(model["w1"], dtype=torch.float32))
        net[0].bias.copy_(torch.tensor(model["b1"], dtype=torch.float32))
        net[2].weight.copy_(torch.tensor([model["w2"]], dtype=torch.float32))
        net[2].bias.copy_(torch.tensor([model["b2"]], dtype=torch.float32))
        z = torch.tensor([[(x - m) / (s or 1.0) for x, m, s in zip(f, model["mean"], model["std"])]],
                         dtype=torch.float32)
        return float(torch.sigmoid(net(z)).item())


def save_pt(model: Dict[str, Any], path: str, info: Dict[str, Any]) -> None:
    torch.save({"state_dict": model.get("state_dict"), "mean": model["mean"], "std": model["std"],
                "hidden": model.get("hidden"), "features": info.get("features"), "samples": info.get("samples"),
                "real_samples": info.get("real_samples"), "aug_samples": info.get("aug_samples")}, path)
