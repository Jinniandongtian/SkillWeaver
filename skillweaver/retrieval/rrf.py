"""手写 Reciprocal Rank Fusion (RRF) 倒数排名融合算法。

公式（Cormack et al., SIGIR 2009）：
    RRF(d) = sum_{r in rankings} weight_r / (k + rank_r(d))

为什么融合 BM25 与 Dense 向量要用 RRF 而不是直接分数加权求和？
- BM25 分数是无上界的正实数（可能 0~30），Dense 余弦相似度在 [-1, 1]（常见 0.3~0.85），
  两者量纲和分布形态完全不同，直接线性加权对超参极度敏感；
- RRF 只依赖各路排序的名次（rank 从 1 开始），天然尺度无关、无需调分布归一化，
  且常数 k（默认 60）能平滑头部名次的极端抖动，同时奖励“双路同时排在前列”的文档。
"""

from __future__ import annotations

from typing import Sequence


def reciprocal_rank_fusion(
    ranked_lists: Sequence[Sequence[str]],
    weights: Sequence[float] | None = None,
    k: int = 60,
) -> dict[str, float]:
    """对多路排序列表执行加权 RRF 融合，返回 {doc_id: rrf_score}。"""
    if k <= 0:
        raise ValueError("RRF smoothing constant k must be positive.")
    if weights is None:
        weights = [1.0] * len(ranked_lists)
    if len(weights) != len(ranked_lists):
        raise ValueError("weights length must match ranked_lists length.")

    fused: dict[str, float] = {}
    for ranking, w in zip(ranked_lists, weights):
        if w <= 0:
            continue
        for rank_idx, doc_id in enumerate(ranking, start=1):
            fused[doc_id] = fused.get(doc_id, 0.0) + (w / (k + rank_idx))
    return fused
