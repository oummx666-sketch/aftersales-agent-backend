"""工具 2：本地 Markdown 售后 SOP 轻量检索（纯 Python，零向量库依赖）。"""

from pathlib import Path
import re

from app.config import settings
from app.tools.base import ToolResult
from app.tools.rules import normalize_category

# 中英文数字切词：英文/数字按连续词切，中文按单字 + 双字 bigram 切分
_WORD_RE = re.compile(r"[a-z0-9_]+|[\u4e00-\u9fff]+")


def _tokenize(text: str) -> set[str]:
    """提取中英文关键词及中文 2-gram，兼顾召回与精确匹配。"""
    tokens: set[str] = set()
    for seg in _WORD_RE.findall(text.lower()):
        if seg.isascii():
            tokens.add(seg)
        else:
            if len(seg) <= 2:
                tokens.add(seg)
            else:
                for i in range(len(seg) - 1):
                    tokens.add(seg[i : i + 2])
                for ch in seg:
                    tokens.add(ch)
    return tokens


def _extract_title(content: str, fallback: str) -> str:
    """提取 Markdown 一级标题作为文档名称。"""
    for line in content.splitlines():
        stripped = line.strip()
        if stripped.startswith("# "):
            return stripped[2:].strip()
    return fallback


def search_policy(
    query: str,
    category: str | None = None,
    top_k: int = 3,
    policy_dir: Path | None = None,
) -> ToolResult:
    """检索本地 data/policies/ 下的售后 SOP Markdown 文档。"""
    clean_query = query.strip()
    if not clean_query:
        return ToolResult(
            ok=False,
            code="EMPTY_QUERY",
            message="检索关键词不能为空。",
        )

    target_dir = policy_dir or settings.resolved_policy_dir
    if not target_dir.exists():
        return ToolResult(
            ok=False,
            code="POLICY_DIR_MISSING",
            message="本地售后政策目录不存在，无法检索 SOP。",
        )

    md_files = sorted(target_dir.glob("*.md"))
    if not md_files:
        return ToolResult(
            ok=False,
            code="NO_POLICY_FILES",
            message="售后政策目录为空，未找到任何 SOP 文档。",
        )

    # 宽进严出：把 "生鲜" / "Fresh-Food" 这类自由输入归一化为 SOP 里的规范类目，
    # 识别不了不报错，但要在返回里给 warning，避免「静默回退成全量检索」这种哑巴失败。
    canonical_category, category_warning = normalize_category(category)

    query_tokens = _tokenize(clean_query)
    if canonical_category:
        query_tokens |= _tokenize(canonical_category)

    scored: list[dict] = []
    for path in md_files:
        content = path.read_text(encoding="utf-8")
        title = _extract_title(content, path.stem)
        title_tokens = _tokenize(title)
        body_tokens = _tokenize(content)

        # 标题命中权重 3.0，正文命中权重 1.0，指定类目命中额外 +4.0
        title_hits = len(query_tokens & title_tokens)
        body_hits = len(query_tokens & body_tokens)
        cat_match = bool(canonical_category and canonical_category in content.lower())
        cat_bonus = 4.0 if cat_match else 0.0
        score = title_hits * 3.0 + body_hits * 1.0 + cat_bonus

        if score > 0:
            scored.append(
                {
                    "file": path.name,
                    "title": title,
                    "score": round(score, 2),
                    "in_category": cat_match,
                    "content": content.strip(),
                }
            )

    # 排序规则：显式指定类目时，该类目的政策一律优先；
    # 同档内按相关性分数降序，最后以文件名保证结果稳定可复现。
    # 原因：中文单字也会命中 token，通用词（如「天/无/理/退/货」）容易压过
    # 真正特异的业务词（如「生鲜/车厘子」），仅靠 +4 分不足以纠正。
    scored.sort(key=lambda x: (not x["in_category"], -x["score"], x["file"]))
    hits = scored[: max(1, min(top_k, 5))]

    resp_data: dict = {
        "query": clean_query,
        "normalized_category": canonical_category,
        "hits": hits,
    }
    if category_warning:
        resp_data["warning"] = category_warning

    if not hits:
        return ToolResult(
            ok=True,
            code="POLICY_NOT_FOUND",
            message=f"未检索到与“{clean_query}”直接匹配的售后政策，建议转人工客服确认。",
            data=resp_data,
        )

    return ToolResult(
        ok=True,
        code="OK",
        message=f"已检索到 {len(hits)} 条相关售后政策（最相关：{hits[0]['title']}）。",
        data=resp_data,
    )
