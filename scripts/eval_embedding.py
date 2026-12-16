"""对比不同 embedding 模型在本库真实标注上的区分度。

用法：
    python3 scripts/eval_embedding.py
    MODELS="BAAI/bge-m3,Qwen/Qwen3-Embedding-4B" python3 scripts/eval_embedding.py

只读数据库；向量缓存在 CARDMINE_EVAL_CACHE（默认 /tmp/cardmine_eval）。
"""

from __future__ import annotations

import os

from eval_common import (
    auc,
    build_pairs,
    cosine,
    describe,
    embed_texts,
    load_settings,
)

DEFAULT_MODELS = [
    ("BAAI/bge-m3", 1024),
    ("Qwen/Qwen3-Embedding-0.6B", 1024),
    ("Qwen/Qwen3-Embedding-4B", 2560),
]


def parse_models() -> list[tuple[str, int | None]]:
    raw = os.environ.get("MODELS", "").strip()
    if not raw:
        return DEFAULT_MODELS
    known = {name: dim for name, dim in DEFAULT_MODELS}
    return [(name.strip(), known.get(name.strip())) for name in raw.split(",") if name.strip()]


def sweep(pos, neg):
    """扫描所有可能阈值，返回 F1 最高的那个。"""
    gaps = sorted({round(v, 3) for v in pos + neg})
    best_th, best_f1 = 0.0, 0.0
    for t in gaps:
        tp = sum(1 for v in pos if v >= t)
        fp = sum(1 for v in neg if v >= t)
        if tp + fp == 0:
            continue
        prec, rec = tp / (tp + fp), tp / len(pos)
        if prec + rec == 0:
            continue
        f1 = 2 * prec * rec / (prec + rec)
        if f1 > best_f1:
            best_th, best_f1 = t, f1
    return best_th, best_f1


def main():
    settings = load_settings()
    low = float(settings.get("dup_low_threshold") or 0)
    high = float(settings.get("dup_high_threshold") or 0)

    data = build_pairs()
    print(
        f"样本：人工确认重复 {len(data['pos'])}/{data['total_pos']}，"
        f"人工确认不重复 {len(data['neg'])}/{data['total_neg']}"
    )
    print(f"当前线上阈值：low={low}  high={high}\n")

    texts = list(
        dict.fromkeys(
            [r[side] for group in ("pos", "neg") for r in data[group] for side in ("a", "b")]
        )
    )
    print(f"待编码文本 {len(texts)} 条\n")

    results = {}
    for model, expected_dim in parse_models():
        print(f"[{model}]")
        cache = embed_texts(model, texts, settings)
        dim = len(cache[texts[0]])
        if expected_dim and dim != expected_dim:
            print(f"  ! 实际维度 {dim}，预期 {expected_dim}")
        scores = {
            g: [cosine(cache[r["a"]], cache[r["b"]]) for r in data[g]]
            for g in ("pos", "neg")
        }
        results[model] = (dim, scores)
        print(f"  维度 {dim}\n")

    print("=" * 84)
    for model, (dim, s) in results.items():
        pos, neg = s["pos"], s["neg"]
        th, f1 = sweep(pos, neg)
        print(f"\n{model}   dim={dim}")
        print(describe("正例", pos))
        print(describe("负例", neg))
        print(f"  AUC = {auc(pos, neg):.4f}   最佳单阈值 {th:.3f}（F1={f1:.3f}）")
        miss = sum(1 for v in pos if v < low) / len(pos)
        auto = sum(1 for v in pos if v >= high) / len(pos)
        mid = sum(1 for v in neg if low <= v < high) / len(neg)
        over = sum(1 for v in neg if v >= high) / len(neg)
        print(f"  按线上 low={low}：正例漏召回 {miss*100:5.1f}%")
        print(f"  按线上 high={high}：正例自动挂靠 {auto*100:5.1f}%")
        print(f"  按线上区间：负例进人工队列 {mid*100:5.1f}%  /  负例误触 LLM {over*100:5.1f}%")

    if not results:
        return
    baseline = next(iter(results))
    bp, bn = results[baseline][1]["pos"], results[baseline][1]["neg"]
    bm, bnm, ba = sum(bp) / len(bp), sum(bn) / len(bn), auc(bp, bn)
    print("\n" + "=" * 84)
    print(f"相对 {baseline} 的变化：正例均分 / 负例均分 / AUC")
    for model, (_, s) in results.items():
        if model == baseline:
            continue
        p, n = s["pos"], s["neg"]
        print(
            f"  {model:<28} {sum(p)/len(p)-bm:+.3f} / {sum(n)/len(n)-bnm:+.3f} / {auc(p,n)-ba:+.4f}"
        )


if __name__ == "__main__":
    main()
