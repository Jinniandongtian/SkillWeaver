"""手写代码感知 Okapi BM25 词法检索器（零外部依赖，透明可控）。

为什么对 Skill / Tool 检索要专门做 Code-Aware 分词？
- 普通英文分词会把 `update_order_status` 或 `discountPct` 当作单个生僻词，导致查
  "update order" 或 "discount" 时完全匹配不上；
- 同时，业务 Query 里经常包含精确字段/参数名（如 `tracking_no`, `sku`, `refund_order`），
  这类词在纯 Dense 向量里容易语义稀释，但用 Code-Aware BM25 可以精准命中。
"""

from __future__ import annotations

import math
import re
from collections import Counter
from typing import Sequence

_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "the",
        "and",
        "or",
        "to",
        "of",
        "in",
        "on",
        "for",
        "by",
        "with",
        "as",
        "at",
        "from",
        "is",
        "are",
        "be",
        "its",
        "it",
        "this",
        "that",
        "page",
        "async",
        "def",
        "str",
        "int",
        "float",
        "bool",
        "none",
        "optional",
    }
)

_CAMEL_SPLIT_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_TOKEN_RE = re.compile(r"[a-zA-Z0-9_]+")


def tokenize_code_and_text(text: str) -> list[str]:
    """拆分 snake_case / camelCase 标识符与自然语言词元，兼顾精确符号与词根匹配。"""
    if not text:
        return []
    tokens: list[str] = []
    for raw in _TOKEN_RE.findall(text):
        lower_raw = raw.lower()
        # 如果包含下划线或驼峰，先保留完整标识符（便于精确匹配如 discount_pct）
        has_snake = "_" in raw
        camel_split = _CAMEL_SPLIT_RE.sub(" ", raw)
        has_camel = camel_split != raw
        if has_snake or has_camel:
            if lower_raw not in _STOPWORDS and len(lower_raw) > 1:
                tokens.append(lower_raw)
            for part in re.split(r"[_\s]+", camel_split):
                p = part.lower()
                if p and p not in _STOPWORDS and len(p) > 1:
                    tokens.append(p)
        else:
            if lower_raw not in _STOPWORDS and len(lower_raw) > 1:
                tokens.append(lower_raw)
    return tokens


class CodeAwareBM25:
    """标准 Okapi BM25 实现：
    IDF(t) = ln((N - df(t) + 0.5) / (df(t) + 0.5) + 1)
    score(q, d) = sum_{t in q} IDF(t) * (tf * (k1 + 1)) / (tf + k1 * (1 - b + b * |d| / avgdl))
    """

    def __init__(self, k1: float = 1.5, b: float = 0.75) -> None:
        self.k1 = k1
        self.b = b
        self.doc_freqs: dict[str, int] = {}
        self.doc_term_counts: list[Counter[str]] = []
        self.doc_lengths: list[int] = []
        self.avgdl: float = 0.0
        self.num_docs: int = 0

    def fit(self, documents: Sequence[str]) -> "CodeAwareBM25":
        self.doc_freqs = {}
        self.doc_term_counts = []
        self.doc_lengths = []
        self.num_docs = len(documents)

        total_len = 0
        for doc in documents:
            toks = tokenize_code_and_text(doc)
            tf = Counter(toks)
            self.doc_term_counts.append(tf)
            self.doc_lengths.append(len(toks))
            total_len += len(toks)
            for term in tf.keys():
                self.doc_freqs[term] = self.doc_freqs.get(term, 0) + 1

        self.avgdl = (total_len / self.num_docs) if self.num_docs > 0 else 0.0
        return self

    def idf(self, term: str) -> float:
        df = self.doc_freqs.get(term, 0)
        return math.log((self.num_docs - df + 0.5) / (df + 0.5) + 1.0)

    def score_all(self, query: str) -> list[float]:
        if self.num_docs == 0:
            return []
        q_tokens = tokenize_code_and_text(query)
        if not q_tokens:
            return [0.0] * self.num_docs

        # 去重统计查询词权重，避免超长重复 query 歪曲分布
        q_counts = Counter(q_tokens)
        avgdl = self.avgdl if self.avgdl > 0 else 1.0
        scores = [0.0] * self.num_docs

        for term, q_tf in q_counts.items():
            if term not in self.doc_freqs:
                continue
            term_idf = self.idf(term)
            for idx, tf_map in enumerate(self.doc_term_counts):
                tf = tf_map.get(term, 0)
                if tf == 0:
                    continue
                dl = self.doc_lengths[idx]
                denom = tf + self.k1 * (1.0 - self.b + self.b * (dl / avgdl))
                scores[idx] += term_idf * (tf * (self.k1 + 1.0) / denom) * (1.0 + math.log(q_tf))
        return scores
