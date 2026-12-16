"""评测脚本共用逻辑：标注对装载、向量缓存、指标计算。

这些脚本是手动执行的分析工具，命名刻意不用 ``test_*``，因此不会被 pytest 默认收集。
直接运行，例如：

    python3 scripts/eval_embedding.py
    python3 scripts/eval_verify_window.py --low 0.82 --high 0.90
"""

from __future__ import annotations

import json
import math
import os
import pickle
import random
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "app") not in sys.path:
    sys.path.insert(0, str(ROOT / "app"))

DB_PATH = ROOT / "data" / "cardmine.db"
CACHE_DIR = Path(os.environ.get("CARDMINE_EVAL_CACHE", "/tmp/cardmine_eval"))
BATCH = 32
SEED = 20261208


def connect_ro() -> sqlite3.Connection:
    """只读打开生产库，评测脚本绝不写库。"""
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def load_settings() -> dict:
    with connect_ro() as conn:
        rows = conn.execute(
            "SELECT key, value FROM setting "
            "WHERE key LIKE 'ai_%' OR key LIKE 'dup%'"
        ).fetchall()
    out = {}
    for row in rows:
        try:
            out[row["key"]] = json.loads(row["value"])
        except json.JSONDecodeError:
            out[row["key"]] = row["value"]
    return out


def build_pairs(limit: int | None = 600) -> dict:
    """正例取人工点过「合并」的候选对，负例取人工点过「保留」的候选对。

    两条记录都来自真实审核动作，是当前库里最干净的标注。
    """
    pos, neg = [], []
    with connect_ro() as conn:
        actions = conn.execute(
            "SELECT action, payload FROM review_action "
            "WHERE action IN ('merge','keep') AND undone_at IS NULL ORDER BY id"
        ).fetchall()
        for row in actions:
            try:
                payload = json.loads(row["payload"])
            except json.JSONDecodeError:
                continue
            cand = payload.get("candidate") or {}
            kps = payload.get("kps") or []
            texts = [(k.get("front_md") or "").strip() for k in kps[:2]]
            norms = [
                (kps[0].get("front_norm") or "") if len(kps) > 0 else "",
                (kps[1].get("front_norm") or "") if len(kps) > 1 else "",
            ]

            if len(texts) < 2 or not all(texts):
                # keep 动作不带 kps，按候选里的 id 回查仍存活的卡片
                ids = [cand.get("left_kp_id"), cand.get("right_kp_id")]
                if any(i is None for i in ids):
                    continue
                found = [
                    conn.execute(
                        "SELECT front_md, front_norm FROM knowledge_point WHERE id = ?",
                        (kp_id,),
                    ).fetchone()
                    for kp_id in ids
                ]
                if any(g is None for g in found):
                    continue
                texts = [g["front_md"].strip() for g in found]
                norms = [g["front_norm"] for g in found]

            if any(len(t) < 2 for t in texts):
                continue
            if not all(norms):
                continue
            if norms[0] == norms[1]:
                continue

            pair = {"a": texts[0], "b": texts[1], "k": tuple(sorted(norms))}
            (pos if row["action"] == "merge" else neg).append(pair)

    def dedup(rows):
        seen, out = set(), []
        for r in rows:
            if r["k"] in seen:
                continue
            seen.add(r["k"])
            out.append(r)
        return out

    pos, neg = dedup(pos), dedup(neg)
    neg_keys = {r["k"] for r in neg}
    pos = [r for r in pos if r["k"] not in neg_keys]

    rng = random.Random(SEED)
    rng.shuffle(pos)
    rng.shuffle(neg)
    total_pos, total_neg = len(pos), len(neg)
    if limit is not None:
        pos, neg = pos[:limit], neg[:limit]
    return {"pos": pos, "neg": neg, "total_pos": total_pos, "total_neg": total_neg}


def embed_texts(model: str, texts: list[str], settings: dict) -> dict:
    """按文本缓存向量，重复跑评测不会重复调用接口。"""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    path = CACHE_DIR / (model.replace("/", "_") + ".pkl")
    cache = pickle.load(path.open("rb")) if path.exists() else {}

    base = (settings.get("ai_embedding_base_url") or settings.get("ai_base_url") or "").rstrip("/")
    api_key = settings.get("ai_embedding_api_key") or settings.get("ai_api_key") or ""
    if not base or not api_key:
        raise SystemExit("数据库里没有可用的 embedding 配置")

    todo = [t for t in texts if t not in cache]
    url = base + "/embeddings"
    if todo:
        print(f"  需要新编码 {len(todo)} 条（其余命中缓存）", flush=True)
    for start in range(0, len(todo), BATCH):
        chunk = todo[start : start + BATCH]
        print(f"  {model}: {min(start + BATCH, len(todo))}/{len(todo)}", flush=True)
        payload = json.dumps({"model": model, "input": chunk}).encode()
        body = None
        for attempt in range(5):
            req = urllib.request.Request(
                url,
                data=payload,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=180) as resp:
                    body = json.loads(resp.read())
                break
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", "replace")[:300]
                if exc.code in (429, 500, 502, 503, 504) and attempt < 4:
                    time.sleep(2 * (attempt + 1))
                    continue
                raise SystemExit(f"{model} HTTP {exc.code}: {detail}")
            except (urllib.error.URLError, TimeoutError) as exc:
                if attempt < 4:
                    time.sleep(2 * (attempt + 1))
                    continue
                raise SystemExit(f"{model} 网络错误: {exc}")
        items = sorted(body.get("data") or [], key=lambda x: x.get("index", 0))
        vectors = [it["embedding"] for it in items]
        if len(vectors) != len(chunk):
            raise SystemExit(f"{model} 返回数量不符：{len(vectors)} != {len(chunk)}")
        for text, vector in zip(chunk, vectors):
            cache[text] = vector
        time.sleep(0.05)

    with path.open("wb") as fh:
        pickle.dump(cache, fh)
    return cache


def cosine(u, v) -> float:
    su = math.sqrt(sum(x * x for x in u))
    sv = math.sqrt(sum(x * x for x in v))
    if su == 0 or sv == 0:
        return 0.0
    return sum(x * y for x, y in zip(u, v)) / (su * sv)


def pct(values, p: float) -> float:
    s = sorted(values)
    k = (len(s) - 1) * p
    lo, hi = int(math.floor(k)), int(math.ceil(k))
    if lo == hi:
        return s[lo]
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def auc(pos, neg) -> float:
    merged = sorted([(v, 1) for v in pos] + [(v, 0) for v in neg])
    rank_sum, i = 0.0, 0
    while i < len(merged):
        j = i
        while j + 1 < len(merged) and merged[j + 1][0] == merged[i][0]:
            j += 1
        avg = (i + j) / 2 + 1
        for k in range(i, j + 1):
            if merged[k][1] == 1:
                rank_sum += avg
        i = j + 1
    n1, n0 = len(pos), len(neg)
    return (rank_sum - n1 * (n1 + 1) / 2) / (n1 * n0)


def describe(name: str, values: list[float]) -> str:
    return (
        f"  {name:<6} n={len(values):>4}  mean={sum(values)/len(values):.3f}  "
        f"p05={pct(values,0.05):.3f}  p25={pct(values,0.25):.3f}  p50={pct(values,0.5):.3f}  "
        f"p75={pct(values,0.75):.3f}  p95={pct(values,0.95):.3f}"
    )


def make_chat_client(settings: dict):
    """与 collect/service.py 的 _build_chat_client 保持一致的构造方式。"""
    from cardmine.ai import AIClient

    return AIClient(
        settings.get("ai_base_url", ""),
        settings.get("ai_api_key", ""),
        settings.get("ai_chat_model", ""),
        settings.get("ai_embedding_model", ""),
        settings.get("ai_embedding_base_url", ""),
        settings.get("ai_embedding_api_key", ""),
        disable_thinking=bool(settings.get("ai_disable_thinking", True)),
        thinking_param_mode=str(
            settings.get("ai_thinking_param_mode") or "chat_template_kwargs"
        ),
    )
