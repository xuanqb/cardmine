"""实测 _verify_same 在指定相似度区间内的精准率/召回率。

背景：增量导入路径（Merger.resolve）只有 score >= dup_high_threshold 才会调用
_verify_same；[low, high) 区间是直接落 dup_candidate 的。所以把 low 下调会直接
把更多对推进人工队列。本脚本就是量一下：如果让这个区间先过一道 LLM 复核，
判不同的丢弃、判相同的才进队列，效果如何。

用法：
    python3 scripts/eval_verify_window.py --low 0.82 --high 0.90
    python3 scripts/eval_verify_window.py --low 0.80 --high 0.92 --pos 80 --neg 80

只读数据库；不修改任何阈值或向量。
"""

from __future__ import annotations

import argparse
import csv
import random
import threading
from concurrent.futures import ThreadPoolExecutor

from eval_common import (
    CACHE_DIR,
    SEED,
    build_pairs,
    cosine,
    embed_texts,
    load_settings,
    make_chat_client,
)

SCORE_MODEL = "BAAI/bge-m3"


def sample_window(data: dict, cache: dict, low: float, high: float, n_pos: int, n_neg: int):
    def within(pair):
        score = cosine(cache[pair["a"]], cache[pair["b"]])
        return low <= score < high, score

    pos, neg = [], []
    for pair in data["pos"]:
        ok, score = within(pair)
        if ok:
            pos.append((score, pair, 1))
    for pair in data["neg"]:
        ok, score = within(pair)
        if ok:
            neg.append((score, pair, 0))

    rng = random.Random(SEED)
    rng.shuffle(pos)
    rng.shuffle(neg)
    chosen = pos[:n_pos] + neg[:n_neg]
    rng.shuffle(chosen)
    return chosen, len(pos), len(neg)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--low", type=float, default=0.82)
    ap.add_argument("--high", type=float, default=0.90)
    ap.add_argument("--pos", type=int, default=50)
    ap.add_argument("--neg", type=int, default=50)
    ap.add_argument("--workers", type=int, default=6)
    args = ap.parse_args()

    settings = load_settings()
    print(
        f"评测区间 [{args.low}, {args.high})    "
        f"Chat 模型 = {settings.get('ai_chat_model')}    "
        f"打分模型 = {SCORE_MODEL}\n"
    )

    data = build_pairs()
    texts = list(
        dict.fromkeys(
            [r[side] for group in ("pos", "neg") for r in data[group] for side in ("a", "b")]
        )
    )
    cache = embed_texts(SCORE_MODEL, texts, settings)

    chosen, n_pos_pool, n_neg_pool = sample_window(
        data, cache, args.low, args.high, args.pos, args.neg
    )
    print(
        f"区间内可选：正例 {n_pos_pool} 对 / 负例 {n_neg_pool} 对；"
        f"实抽 {sum(1 for c in chosen if c[2] == 1)} 正 + "
        f"{sum(1 for c in chosen if c[2] == 0)} 负\n"
    )

    from cardmine.ai import AIError
    from cardmine.collect.merge import _verify_same

    local = threading.local()

    def client():
        if getattr(local, "value", None) is None:
            local.value = make_chat_client(settings)
        return local.value

    done = [0]
    lock = threading.Lock()

    def work(item):
        score, pair, label = item
        try:
            same, reason = _verify_same(client(), pair["a"], pair["b"])
        except AIError as exc:
            same, reason = None, f"调用失败: {exc}"
        with lock:
            done[0] += 1
            print(f"  {done[0]}/{len(chosen)}", end="\r", flush=True)
        return {
            "score": score,
            "label": label,
            "same": same,
            "reason": reason,
            "a": pair["a"],
            "b": pair["b"],
        }

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        records = list(pool.map(work, chosen))
    print(" " * 30, end="\r")

    failed = [r for r in records if r["same"] is None]
    records = [r for r in records if r["same"] is not None]
    if failed:
        print(f"! {len(failed)} 次调用失败，已从统计中剔除（可重跑）")
    if not records:
        raise SystemExit("没有有效结果")

    tp = sum(1 for r in records if r["label"] == 1 and r["same"])
    fn = sum(1 for r in records if r["label"] == 1 and not r["same"])
    fp = sum(1 for r in records if r["label"] == 0 and r["same"])
    tn = sum(1 for r in records if r["label"] == 0 and not r["same"])
    n_pos = tp + fn
    n_neg = fp + tn

    print("\n" + "=" * 72)
    print(f"混淆矩阵（人工标签 vs _verify_same）  n={len(records)}")
    print("                     AI 判相同    AI 判不同")
    print(f"  人工确认重复          {tp:>4}        {fn:>4}")
    print(f"  人工确认不重复        {fp:>4}        {tn:>4}")

    print("\n" + "=" * 72)
    print("方案 A：维持现状（该区间直接进人工队列，不过 LLM）")
    print(f"  进队列 {n_pos + n_neg} 对，其中真重复 {n_pos} 对")
    print(f"  队列精准率 = {n_pos/(n_pos+n_neg)*100:.1f}%   人工工作量 = 100%")
    print("  不会漏掉任何真重复（代价全部由人工承担）")

    print("\n方案 B：该区间先过 LLM，判不同的直接丢弃、判相同的才进队列")
    kept = tp + fp
    prec = tp / kept if kept else 0.0
    rec = tp / n_pos if n_pos else 0.0
    print(f"  进队列 {kept} 对，其中真重复 {tp} 对")
    print(f"  队列精准率 = {prec*100:.1f}%   人工工作量 = {kept/(n_pos+n_neg)*100:.1f}%")
    print(f"  召回率 = {rec*100:.1f}%（被 LLM 误杀的真重复 {fn} 对）")

    print("\n参考：方案 C：该区间 LLM 判相同就直接自动挂靠，不进人工")
    if kept:
        print(f"  自动挂靠 {kept} 对，其中真重复 {tp} 对")
        print(f"  误合并率 = {fp/kept*100:.1f}%")
    print(f"  被丢弃 {tn + fn} 对，其中真重复被误杀 {fn} 对")

    if n_neg and n_pos:
        llm_auc = (tp / n_pos + tn / n_neg) / 2
        print(f"\n  （LLM 在该区间的均衡准确率 = {llm_auc*100:.1f}%；"
              f"而纯向量在这个区间的区分度接近随机 50%）")

    out = CACHE_DIR / f"verify_window_{args.low}_{args.high}.csv"
    with out.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["score", "label", "ai_same", "ai_reason", "front_a", "front_b"])
        for r in sorted(records, key=lambda x: x["score"]):
            writer.writerow(
                [
                    f"{r['score']:.4f}",
                    "重复" if r["label"] == 1 else "不重复",
                    "相同" if r["same"] else "不同",
                    (r["reason"] or "").replace("\n", " "),
                    r["a"],
                    r["b"],
                ]
            )
    print(f"\n逐对明细已写入 {out}")


if __name__ == "__main__":
    main()
