"""别名质量判定、主卡锚定阈值与向量读取工具。"""

from __future__ import annotations

import json
import math
import re
import sqlite3
import struct

try:
    import sqlite_vec
except ImportError:  # pragma: no cover - 依赖缺失时降级
    sqlite_vec = None

ALIAS_MATCH_MODES = ("full", "exact_only", "audit_only")
ACTIVE_EXACT_MODES = ("full", "exact_only")

# 基于线上/快照分布实测拍定的基准阈值
ALIAS_PRIMARY_MIN_SIM = 0.82
ANCHOR_PRIMARY_HARD_FLOOR = 0.80
ANCHOR_PRIMARY_DELTA_CEIL = 0.86
ANCHOR_MAX_DELTA = 0.08
LOW_SIM_MANUAL_CUTOFF = 0.75

DIM_GROUPS: dict[str, tuple[str, ...]] = {
    "用途/场景": (
        "用途",
        "作用",
        "干什么",
        "用来做",
        "适用场景",
        "使用场景",
        "什么场景",
        "什么时候用",
    ),
    "原理/实现": (
        "原理",
        "实现",
        "底层",
        "源码",
        "内部结构",
        "工作流程",
        "执行流程",
        "如何工作",
        "怎么工作",
        "线程模型",
        "机制",
        "数据结构",
    ),
    "对比/选型": (
        "区别",
        "对比",
        "异同",
        "不同点",
        "相比",
        "优缺点",
        "优势",
        "劣势",
        "哪个好",
        "选型",
    ),
    "异常/边界": (
        "失效",
        "死锁",
        "oom",
        "内存泄漏",
        "溢出",
        "异常",
        "并发安全",
        "线程安全",
        "穿透",
        "击穿",
        "雪崩",
        "不丢",
        "丢失",
        "重复消费",
        "积压",
    ),
    "排查/优化": (
        "排查",
        "定位",
        "调优",
        "优化",
        "解决",
        "应对",
        "避免",
        "预防",
        "方案",
        "怎么处理",
        "如何处理",
        "如何保证",
        "怎么保证",
    ),
    "举例/实践": (
        "举例",
        "例子",
        "实践",
        "项目中",
        "实际开发",
        "生产环境",
        "踩坑",
        "注意什么",
    ),
    "演进/废弃": (
        "废弃",
        "淘汰",
        "移除",
        "升级过程",
        "锁升级",
        "演进",
        "新特性",
    ),
    "幂等/顺序": ("幂等", "顺序性", "有序", "保证顺序"),
    "术语/概念": (
        "术语",
        "概念",
        "定义",
        "分类",
        "哪些类型",
        "核心参数",
        "拒绝策略",
    ),
}

_VERSION_TOKENS = (
    "http/1.0",
    "http1.0",
    "http/1.1",
    "http1.1",
    "http/2",
    "http2",
    "http/3",
    "http3",
)
_JAVA_VER_RE = re.compile(r"(?:jdk|java)\s*(\d+)")
MULTI_KW_RE = re.compile(r"(及|以及|分别|并且|同时|还有|另外|顺便|并说明|并举例|并介绍)")
QMARK_RE = re.compile(r"[?？]")
_NORM_STRIP_RE = re.compile(
    r"[\s`*_~'\"“”‘’()（）\[\]【】{}<>《》、，。！？!?：:;；,.\-—_/\\|]+"
)


def parse_json_list(raw) -> list:
    if not raw:
        return []
    try:
        value = json.loads(raw)
        return value if isinstance(value, list) else []
    except (TypeError, json.JSONDecodeError):
        return []


def blob(vector: list[float] | tuple[float, ...]) -> bytes:
    return struct.pack(f"{len(vector)}f", *vector)


def unblob(raw: bytes, dim: int) -> tuple[float, ...]:
    return struct.unpack(f"{dim}f", raw)


def _sumprod(left, right) -> float:
    return sum(a * b for a, b in zip(left, right))


_SUMPROD = getattr(math, "sumprod", _sumprod)


def cosine(left, right) -> float:
    norm = math.sqrt(_SUMPROD(left, left) * _SUMPROD(right, right))
    if norm == 0.0:
        return 0.0
    return _SUMPROD(left, right) / norm


def _norm_len(text: str) -> int:
    return max(1, len(_NORM_STRIP_RE.sub("", (text or "").lower())))


def extract_dims(text: str) -> set[str]:
    low = (text or "").lower()
    return {
        name
        for name, keywords in DIM_GROUPS.items()
        if any(keyword in low for keyword in keywords)
    }


def extract_versions(text: str) -> set[str]:
    low = (text or "").lower().replace(" ", "")
    versions = {
        token.replace("/", "") for token in _VERSION_TOKENS if token in low
    }
    for match in _JAVA_VER_RE.findall(low):
        versions.add(f"jdk{match}")
    return versions


def structural_signals(alias_md: str, primary_md: str) -> dict:
    """比较别名相对主卡的形态变化，识别复合扩张与子集吸收。"""
    alias_text = alias_md or ""
    primary_text = primary_md or ""
    len_ratio = _norm_len(alias_text) / _norm_len(primary_text)
    q_alias = len(QMARK_RE.findall(alias_text))
    q_primary = len(QMARK_RE.findall(primary_text))
    has_multi_kw = bool(MULTI_KW_RE.search(alias_text))
    extra_dims = sorted(extract_dims(alias_text) - extract_dims(primary_text))
    missing_dims = sorted(extract_dims(primary_text) - extract_dims(alias_text))
    extra_vers = sorted(extract_versions(alias_text) - extract_versions(primary_text))
    missing_vers = sorted(
        extract_versions(primary_text) - extract_versions(alias_text)
    )
    extra_all = extra_dims + [f"+{ver}" for ver in extra_vers]
    missing_all = missing_dims + [f"-{ver}" for ver in missing_vers]
    q_added = q_alias > q_primary
    is_compound_expansion = bool(extra_all) and (q_added or len_ratio >= 1.4)
    return {
        "len_ratio": len_ratio,
        "q_alias": q_alias,
        "q_primary": q_primary,
        "q_added": q_added,
        "has_multi_kw": has_multi_kw,
        "extra_dims": extra_all,
        "missing_dims": missing_all,
        "is_compound_expansion": is_compound_expansion,
    }


def is_alias_suspect(
    sim_primary: float | None, sim_alias: float | None
) -> bool:
    """两段式主卡锚定判定：主卡自身已 >=0.86 时不再因 delta 误杀真同义词。"""
    if sim_primary is None or sim_alias is None:
        return False
    if sim_primary < ANCHOR_PRIMARY_HARD_FLOOR:
        return True
    return (
        sim_primary < ANCHOR_PRIMARY_DELTA_CEIL
        and (sim_alias - sim_primary) >= ANCHOR_MAX_DELTA
    )


def format_suspect_reason(
    alias_front: str, sim_alias: float, sim_primary: float
) -> str:
    delta = sim_alias - sim_primary
    return (
        f"疑似别名污染（命中别名「{alias_front[:60]}」"
        f"sim={sim_alias:.2f}，主卡 sim={sim_primary:.2f}，Δ={delta:.2f}）"
    )


def classify_alias_mode(
    alias_md: str,
    primary_md: str,
    sim_primary: float | None,
) -> str:
    """判定别名准入/降级后的 match_mode：full / exact_only / audit_only。"""
    signals = structural_signals(alias_md, primary_md)
    if signals["is_compound_expansion"]:
        return "audit_only"
    if sim_primary is None:
        return "exact_only"
    if sim_primary < ALIAS_PRIMARY_MIN_SIM:
        if (
            signals["extra_dims"]
            or signals["q_added"]
            or signals["len_ratio"] >= 1.6
        ):
            return "audit_only"
        return "exact_only"
    return "full"


def detect_vec_dim(conn: sqlite3.Connection) -> int | None:
    """从现有向量表推断维度，避免在无 settings 路径下硬编码。"""
    vec_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'vec_kp'"
    ).fetchone()
    if vec_row is not None:
        match = re.search(r"float\[(\d+)\]", vec_row[0] or "")
        if match:
            return int(match.group(1))
    emb_row = conn.execute("SELECT dim FROM kp_embedding LIMIT 1").fetchone()
    if emb_row is not None and emb_row[0]:
        return int(emb_row[0])
    alias_row = conn.execute(
        "SELECT embed_dim FROM kp_alias WHERE embed_dim IS NOT NULL LIMIT 1"
    ).fetchone()
    if alias_row is not None and alias_row[0]:
        return int(alias_row[0])
    return None


def _load_vec(conn: sqlite3.Connection) -> None:
    toggle = getattr(conn, "enable_load_extension", None)
    if toggle is not None:
        toggle(True)
    try:
        sqlite_vec.load(conn)
    finally:
        if toggle is not None:
            toggle(False)


def read_card_vector(
    conn: sqlite3.Connection, kp_id: int, dim: int | None
) -> tuple[float, ...] | None:
    """按 kp_id 读取新鲜的主卡向量；若 meta 不匹配或缺失则返回 None。"""
    if not dim or dim <= 0:
        return None
    kp = conn.execute(
        "SELECT front_norm FROM knowledge_point WHERE id = ?", (kp_id,)
    ).fetchone()
    if kp is None:
        return None
    meta = conn.execute(
        "SELECT front_norm FROM kp_embedding_meta WHERE kp_id = ?", (kp_id,)
    ).fetchone()
    if meta is not None and meta[0] and meta[0] != kp[0]:
        return None

    blob_bytes = dim * 4
    emb_row = conn.execute(
        "SELECT vector FROM kp_embedding WHERE kp_id = ? AND dim = ?",
        (kp_id, dim),
    ).fetchone()
    if emb_row is not None and emb_row[0] and len(emb_row[0]) == blob_bytes:
        return unblob(emb_row[0], dim)

    vec_exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'vec_kp'"
    ).fetchone()
    if vec_exists is None or sqlite_vec is None:
        return None
    try:
        _load_vec(conn)
        row = conn.execute(
            "SELECT embedding FROM vec_kp WHERE kp_id = ?", (kp_id,)
        ).fetchone()
    except (sqlite3.Error, AttributeError, OSError):
        return None
    if row is None or not row[0] or len(row[0]) != blob_bytes:
        return None
    return unblob(row[0], dim)


def load_all_card_vectors(
    conn: sqlite3.Connection, *, allow_shadow: bool = False
) -> tuple[dict[int, tuple[float, ...]], int, set[int]]:
    """批量加载卡片向量与过期集合；审计脚本在 macOS 下可只读解析影子表。"""
    dim = detect_vec_dim(conn) or 0
    vectors: dict[int, tuple[float, ...]] = {}
    stale_ids: set[int] = set()
    if dim <= 0:
        return vectors, 0, stale_ids

    stride = dim * 4
    vec_row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'vec_kp'"
    ).fetchone()
    if vec_row is not None and sqlite_vec is not None:
        try:
            _load_vec(conn)
            for row in conn.execute("SELECT kp_id, embedding FROM vec_kp"):
                if row[1] is not None and len(row[1]) == stride:
                    vectors[int(row[0])] = unblob(row[1], dim)
        except (sqlite3.Error, AttributeError, OSError):
            vectors.clear()

    if not vectors and allow_shadow and vec_row is not None:
        has_shadow = conn.execute(
            "SELECT 1 FROM sqlite_master "
            "WHERE type = 'table' AND name = 'vec_kp_vector_chunks00'"
        ).fetchone()
        if has_shadow is not None:
            chunks = {
                int(row[0]): bytes(row[1])
                for row in conn.execute(
                    "SELECT rowid, vectors FROM vec_kp_vector_chunks00"
                )
                if row[1] is not None
            }
            for row in conn.execute(
                "SELECT COALESCE(id, rowid), chunk_id, chunk_offset "
                "FROM vec_kp_rowids "
                "WHERE chunk_id IS NOT NULL AND chunk_offset IS NOT NULL"
            ):
                chunk_blob = chunks.get(int(row[1]))
                if chunk_blob is None:
                    continue
                offset = int(row[2]) * stride
                if offset + stride <= len(chunk_blob):
                    vectors[int(row[0])] = unblob(
                        chunk_blob[offset : offset + stride], dim
                    )

    if not vectors:
        for row in conn.execute(
            "SELECT kp_id, vector FROM kp_embedding WHERE dim = ?", (dim,)
        ):
            if row[1] is not None and len(row[1]) == stride:
                vectors[int(row[0])] = unblob(row[1], dim)

    meta_exists = conn.execute(
        "SELECT 1 FROM sqlite_master "
        "WHERE type = 'table' AND name = 'kp_embedding_meta'"
    ).fetchone()
    if meta_exists is not None:
        for row in conn.execute(
            "SELECT kp.id, kp.front_norm, m.front_norm AS meta_norm "
            "FROM knowledge_point kp "
            "LEFT JOIN kp_embedding_meta m ON m.kp_id = kp.id"
        ):
            kp_id = int(row[0])
            if kp_id in vectors and (row[2] is None or row[2] != row[1]):
                stale_ids.add(kp_id)

    return vectors, dim, stale_ids
