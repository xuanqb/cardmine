"""AI 切题：从面经正文抽取问题提及。"""

import re

from ..ai import AIClient
from ..importer.textfmt import normalize_front
from .chunk import MAX_INPUT_CHARS, ExtractChunkSpec

MAX_ATOMIC_PER_MENTION = 6
SKIP_REASONS = ("personal", "project", "scenario", "other")

SYSTEM_PROMPT = """你是一名面经题库整理助手。用户会给出一篇面经正文（或切分片段）与已有模块列表，请抽取其中的面试问题并判断是否可复用，同时做「原话 → 原子考点」两层输出。

规则：
1. 只抽取面试官考察的专业问题、算法题或有参考价值的非技术面问题；以下无沉淀价值内容直接过滤、不输出：
   - 抒情、致谢、自述、公司评价；
   - 琐碎寒暄与个人基本情况确认（如几年级、课程分数、团队有几人、一周实习几天、开始写题、会不会写代码、反问环节等）；
   - 脱离原文就无法理解的残缺指代追问（禁止产出「上述查询」「这个事情」「你的队列」等无主语问题；若能补全上下文前提则合并进所属主问题，否则忽略）。
2. 可复用判定（对每个 mention 项）：
   - 不可复用提问指脱离具体候选人、具体项目或具体面试场景就没有标准答案的问题，包括个人经历类问题（自我介绍、实习/项目经历、求职动机、职业规划、期望薪资、学校课程等）、简历项目细节追问（某个具体项目的业务、架构、实现细节）与强场景数字绑定追问（依赖原文特定数字或场景前提的追问）。
   - 不可复用提问仍要输出，但 reusable=false，skip_reason 从 personal / project / scenario / other 中选一个，skip_detail 用一句话说明原因；此时 atomic_questions 只输出 1 条规范化问题、不再拆分。
   - 其余问题 reusable=true，skip_reason 与 skip_detail 输出空字符串。
   - 同一条原话里既有可复用考点又有不可复用追问时，拆成两条 mention 分别输出。
   - 不确定时一律 reusable=true（宁可漏拦，不可误杀）。
3. 两层输出（先留原话，再拆原子题）：
   - raw_question：保留该处提问的完整原话或连贯追问（改写为通顺句式，保留完整语境，不要编造原文没有的信息）。
   - atomic_questions：基于 raw_question 做指代消解与主语补全后，拆出 1–6 条**自包含、可独立作为一张闪卡**的原子问句。禁止出现「它 / 上述 / 这种情况」等未补全代词。
4. 拆分边界（用以下两条客观测试，严禁凭「能否一口气背完」打包）：
   - 测试 A（考点维度正交）：按 5 个正交考察维度划分——
     (1) 概念与用途（是什么 / 解决什么问题 / 适用场景）
     (2) 原理与实现（底层数据结构 / 执行流程 / 源码机制）
     (3) 对比与选型（A 与 B 的区别 / 优缺点）
     (4) 异常与边界（失效场景 / 死锁条件 / OOM 区域 / 常见坑）
     (5) 排查与优化（如何定位 / 怎么调优 / 怎么解决）
     * 跨越 2 个及以上维度必须拆：例如「JVM 内存区域划分、哪些区域会 OOM、如何排查」→ 拆 3 条；「Zookeeper 的用途和选举原理」→ 拆 2 条；「synchronized 与 ReentrantLock 区别、锁升级过程、偏向锁废弃原因」→ 拆 3 条；「MySQL 死锁举例与解决方案」→ 拆 2 条。
     * 并列多个独立知识点/机制必须拆：例如「synchronized、volatile、ThreadLocal 分别是什么」→ 拆 3 条；「消息的顺序性和幂等性如何保证」→ 拆 2 条。
     * 同一实体在同一维度下的铺垫句或无独立复习价值的是非引导句应合并：如「数据库会发生死锁吗？什么情况下发生死锁？」→ 合并为 1 条「MySQL 中在什么情况下会发生死锁？」。
   - 测试 B（独立抽考测试）：若只问子问题 B、完全不提 A，补全主语后是否仍是一道有明确标准答案的完整面试题？
     * 是 → 拆：如「finally 中修改数据会影响返回值吗？」「为什么 JDK 15 废弃了偏向锁？」。
     * 否 → 并入原题：如「那具体是怎么做的？」「能简单说一下吗？」。
   - 特殊情况：
     * 对比题（「A 和 B 有什么区别」）保持 1 条；多版本演进对比（如 HTTP/1.0、1.1、2）优先按相邻演进增量拆（HTTP/1.1 相比 1.0、HTTP/2 相比 1.1），仅问两版本对比时保持 1 条。
     * 算法题及其复杂度要求保持 1 条。
5. context 仅在问题脱离原文会产生歧义（如依赖前文场景、代词或具体参数）时摘录精简语境（限 50 字以内）；独立概念题置为空字符串。
6. module 优先从给定模块列表中选择最合适的路径；确实没有合适模块时，只能在「目标组」内新建子路径，且必须以目标组路径开头，禁止创建新的顶层模块或跨组。路径最多 3 级，用 / 分隔，例如 <目标组路径>/AI应用/大模型应用。
7. 若输入包含 <context_readonly> 与 <target> 标签，只从 <target> 中抽取问题；<context_readonly> 仅用于补全代词指代或场景前提，严禁抽取其中的题目。
8. 当前片段内语义相同的原子问题只输出一次，不要把同一句话改写成两条近义问法。

只输出 JSON，格式：
{"mentions":[{"raw_question":"...","atomic_questions":["..."],"context":"","module":"<目标组路径>/MySQL","reusable":true,"skip_reason":"","skip_detail":""}]}"""

EXTRACT_SCHEMA = {
    "type": "object",
    "properties": {
        "mentions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "raw_question": {"type": "string"},
                    "atomic_questions": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "context": {"type": ["string", "null"]},
                    "module": {"type": "string"},
                    "reusable": {"type": "boolean"},
                    "skip_reason": {
                        "type": "string",
                        "enum": ["", *SKIP_REASONS],
                    },
                    "skip_detail": {"type": "string"},
                },
                "required": [
                    "raw_question",
                    "atomic_questions",
                    "context",
                    "module",
                    "reusable",
                    "skip_reason",
                    "skip_detail",
                ],
                "additionalProperties": False,
            },
        }
    },
    "required": ["mentions"],
    "additionalProperties": False,
}


def _sanitize_module(value) -> str:
    if not isinstance(value, str):
        return ""
    parts = [part.strip() for part in value.strip().strip("/").split("/") if part.strip()]
    return "/".join(parts[:3])


def _norm_key(text: str) -> str:
    return normalize_front(text) or re.sub(r"\s+", "", text)


def _extract_atomics(item: dict, fallback: str) -> list[str]:
    raw_atomics = item.get("atomic_questions")
    cleaned: list[str] = []
    local_seen: set[str] = set()
    if isinstance(raw_atomics, list):
        for entry in raw_atomics:
            text = str(entry or "").strip()
            if len(text) < 2:
                continue
            key = _norm_key(text)
            if key in local_seen:
                continue
            local_seen.add(key)
            cleaned.append(text[:500])
            if len(cleaned) >= MAX_ATOMIC_PER_MENTION:
                break
    # 防御：atomic_questions 缺失或全被过滤时回退为 [raw_question]
    if not cleaned and len(fallback) >= 2:
        cleaned.append(fallback[:500])
    return cleaned


def normalize_mentions(payload: dict, unit_no: int = 0) -> list[dict]:
    """规整两层切题结果（同时兼容旧缓存的扁平 question 结构）。"""
    raw = payload.get("mentions") if isinstance(payload, dict) else None
    if not isinstance(raw, list):
        return []

    seen: set[str] = set()
    mentions: list[dict] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        raw_question = str(
            item.get("raw_question") or item.get("question") or ""
        ).strip()[:500]
        context = str(item.get("context") or "").strip()[:300] or None
        module = _sanitize_module(item.get("module"))
        reusable = item.get("reusable") is not False
        skip_reason = None
        skip_detail = None
        if not reusable:
            raw_reason = str(item.get("skip_reason") or "").strip().lower()
            skip_reason = raw_reason if raw_reason in SKIP_REASONS else "other"
            skip_detail = str(item.get("skip_detail") or "").strip()[:200] or None
        atomics = _extract_atomics(item, raw_question)
        if not reusable:
            atomics = atomics[:1]
        if not atomics:
            continue
        # 若 raw_question 为空（异常输出），用首条原子问句兜底
        raw_text = raw_question or atomics[0]
        for atomic in atomics:
            key = _norm_key(atomic)
            if key in seen:
                continue
            seen.add(key)
            entry = {
                "question": atomic,
                "raw_question": raw_text,
                "context": context,
                "module": module,
                "unit_no": int(unit_no or 0),
                "reusable": reusable,
            }
            if not reusable:
                entry["skip_reason"] = skip_reason
                entry["skip_detail"] = skip_detail
            mentions.append(entry)
    return mentions


def _build_extract_user_prompt(
    post: dict,
    module_paths: list[str],
    group_path: str | None,
    chunk: ExtractChunkSpec | None,
) -> str:
    modules_text = "\n".join(f"- {path}" for path in module_paths[:80])
    if chunk is None:
        text = (post.get("clean_md") or "")[:MAX_INPUT_CHARS]
        return (
            f"标题：{post.get('title') or ''}\n"
            f"作者：{post.get('author') or ''}\n"
            f"目标组：{group_path or '未分组'}\n"
            f"已有模块：\n{modules_text}\n\n"
            f"面经正文：\n{text}"
        )

    return (
        "<meta>\n"
        f"标题：{post.get('title') or ''}\n"
        f"作者：{post.get('author') or ''}\n"
        f"目标组：{group_path or '未分组'}\n"
        f"子篇：{chunk.unit_title or '单篇'}\n"
        f"已有模块：\n{modules_text}\n"
        "</meta>\n\n"
        "<context_readonly>\n"
        "（以下上文仅用于补全当前片段中的代词指代或场景前提，严禁从中抽取题目）\n"
        f"{chunk.overlap_prefix or '（无）'}\n"
        "</context_readonly>\n\n"
        "<target>\n"
        f"{chunk.body}\n"
        "</target>"
    )


def extract_mentions(
    client: AIClient,
    post: dict,
    module_paths: list[str],
    group_path: str | None = None,
    chunk: ExtractChunkSpec | None = None,
) -> list[dict]:
    if chunk is None:
        text = (post.get("clean_md") or "")[:MAX_INPUT_CHARS]
        if not text.strip():
            return []
    elif not chunk.body.strip():
        return []

    user = _build_extract_user_prompt(post, module_paths, group_path, chunk)
    payload = client.chat_json(
        SYSTEM_PROMPT,
        user,
        schema=EXTRACT_SCHEMA,
        schema_name="mentions",
        timeout=300,
        max_tokens=8192,
    )
    return normalize_mentions(payload, unit_no=chunk.unit_no if chunk else 0)
