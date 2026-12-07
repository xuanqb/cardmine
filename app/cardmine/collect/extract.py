"""AI 切题：从面经正文抽取问题提及。"""

import re

from ..ai import AIClient
from ..importer.textfmt import normalize_front
from .chunk import MAX_INPUT_CHARS, ExtractChunkSpec
from .clean import SECTION_RE

TOPICS = {"tech", "algo", "nontech"}
SUBTYPES = {"template", "personal"}

SYSTEM_PROMPT = """你是一名面经题库整理助手。用户会给出一篇面经正文（或切分片段）与已有模块列表，请抽取其中具备复习价值的面试问题。

规则：
1. 只抽取面试官考察的专业问题、算法题或有参考价值的非技术面问题；过滤以下无沉淀价值内容：
   - 抒情、致谢、自述、公司评价；
   - 琐碎寒暄与个人基本情况确认（如几年级、课程分数、团队有几人、一周实习几天、开始写题、会不会写代码、反问环节等）；
   - 脱离原文就无法理解的残缺指代追问（禁止产出「上述查询」「这个事情」「你的队列」等无主语问题；若能补全上下文前提则合并进所属主问题，否则忽略）。
2. 把口语化问题改写为规范、独立、自包含的问法，保留原意，不要编造原文没有的信息。
3. 以「一道可一口气完整回答的面试题」为一条记录，默认保持完整不拆碎，仅在以下情况拆分：
   - 合并保留为 1 条（不要拆碎）：
     * 同一主题的连续追问（如「是什么 + 为什么/原理 + 怎么解决/如何优化 + 举例」）：例如「Java 有 GC 为什么还会内存泄漏？能举例吗？」→ 1 条；「缓存穿透/击穿/雪崩是什么，怎么解决？」→ 1 条；「为什么要加线程池？加之前后有什么区别？」→ 1 条；
     * 算法题及其复杂度追问：例如「Jump Game II + 时间/空间复杂度」→ 1 条；
     * 背景场景 + 引发的问题 + 应对方案，或对比题（「A 和 B 有什么区别」）。
   - 仅当一行内并列多个互不相关的独立知识点时才拆成多条：
     * 例如「synchronized、volatile、ThreadLocal 分别是什么」→ 拆成 3 条；「MySQL 存储引擎、B+ 树性质、MVCC、索引失效场景」→ 拆成 4 条。
4. topic 取值：tech（技术知识点）、algo（算法题）、nontech（非技术题）。
5. nontech 必须给出 subtype：template（自我介绍、优缺点、职业规划、为什么选择我们等通用模板题）或 personal（介绍你的项目、项目难点等个性化经历题）；其它 topic 的 subtype 为 null。
6. section 为该问题所属环节（一面/二面/三面/终面/总监面/HR面/技术面/项目拷打/部门/岗位/时长/算法环节/笔试），无法判断时为空字符串。
7. context 仅在问题脱离原文会产生歧义（如依赖前文场景、代词或具体参数）时摘录精简语境（限 50 字以内）；独立概念题置为空字符串。
8. module 优先从给定模块列表中选择最合适的路径；确实没有合适模块时，只能在「目标组」内新建子路径，且必须以目标组路径开头，禁止创建新的顶层模块或跨组。路径最多 3 级，用 / 分隔，例如 <目标组路径>/AI应用/大模型应用。
9. 若输入包含 <context_readonly> 与 <target> 标签，只从 <target> 中抽取问题；<context_readonly> 仅用于补全代词指代或场景前提，严禁抽取其中的题目。
10. 当前片段内语义相同的问题只输出一次，不要把同一句话拆成两条近义问法。

只输出 JSON，格式：
{"mentions":[{"question":"...","topic":"tech","subtype":null,"section":"一面","context":"","module":"<目标组路径>/MySQL"}]}"""

EXTRACT_SCHEMA = {
    "type": "object",
    "properties": {
        "mentions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "question": {"type": "string"},
                    "topic": {"type": "string", "enum": ["tech", "algo", "nontech"]},
                    "subtype": {
                        "type": ["string", "null"],
                        "enum": ["template", "personal", None],
                    },
                    "section": {"type": ["string", "null"]},
                    "context": {"type": ["string", "null"]},
                    "module": {"type": "string"},
                },
                "required": [
                    "question",
                    "topic",
                    "subtype",
                    "section",
                    "context",
                    "module",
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


def _sanitize_section(value) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value:
        return None
    match = SECTION_RE.match(value)
    if match:
        return "HR面" if match.group(1).lower().startswith("hr") else match.group(1)
    return value[:20]


def normalize_mentions(payload: dict, unit_no: int = 0) -> list[dict]:
    raw = payload.get("mentions") if isinstance(payload, dict) else None
    if not isinstance(raw, list):
        return []

    seen: set[str] = set()
    mentions: list[dict] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        question = str(item.get("question") or "").strip()
        if len(question) < 2:
            continue
        key = normalize_front(question) or re.sub(r"\s+", "", question)
        if key in seen:
            continue
        seen.add(key)

        topic = str(item.get("topic") or "").strip().lower()
        if topic not in TOPICS:
            topic = "tech"
        subtype = str(item.get("subtype") or "").strip().lower() or None
        if topic == "nontech":
            if subtype not in SUBTYPES:
                subtype = "template"
        else:
            subtype = None

        mentions.append(
            {
                "question": question[:500],
                "topic": topic,
                "subtype": subtype,
                "section": _sanitize_section(item.get("section")),
                "context": str(item.get("context") or "").strip()[:300] or None,
                "module": _sanitize_module(item.get("module")),
                "unit_no": int(unit_no or 0),
            }
        )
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
        f"当前环节：{chunk.section or '未知'}\n"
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
