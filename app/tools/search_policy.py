"""工具 2：本地 Markdown 售后 SOP 内存倒排索引 + 纯 Python BM25 与同义词检索（零每次扫盘）。"""

from collections import Counter
from dataclasses import dataclass
import math
from pathlib import Path
import re
import threading

from app.config import settings
from app.tools.base import ToolResult
from app.tools.rules import CATEGORY_ALIASES, normalize_category

# 中英文数字切词：英文/数字按连续词切，中文按单字 + 双字 bigram 切分
_WORD_RE = re.compile(r"[a-z0-9_]+|[\u4e00-\u9fff]+")
# 规范商品类目集合（用于从「## 适用类目」段落提取结构化类目元数据）
_CANONICAL_CATEGORIES: frozenset[str] = frozenset(CATEGORY_ALIASES.values())

# 售后高频口语 -> 规范 SOP 术语同义扩展表（纯内存词典，零外部模型依赖）
_SYNONYM_GROUPS: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (("不想要", "不喜欢", "买错了", "尺码不合适", "太大", "太小", "拍错了"), ("7天无理由", "退货")),
    (("烂了", "坏果", "变质", "发霉", "不新鲜", "化冻", "压坏"), ("生鲜", "腐烂", "破损", "赔付", "48小时")),
    (("降价", "买贵了", "退差价", "保价"), ("价保", "差价")),
    (("开发票", "电子发票", "电子票", "收据", "报销", "抬头"), ("发票", "凭证")),
    (("少发", "漏发", "发错货", "错发", "缺件", "少件"), ("错发", "漏发", "补发")),
    (("快递丢了", "丢件", "物流停滞", "卡住了", "没更新", "物流延迟"), ("物流", "延迟", "丢件", "异常")),
    (("还没发货", "未发货", "取消订单", "不想买了"), ("未发货", "取消订单")),
    (("在途", "运输中", "已经发货", "快递路上", "拒收"), ("在途", "物流工单", "拦截")),
    (("坏了", "故障", "开不了机", "断连", "杂音", "质量问题"), ("质量问题", "15天", "换货")),
    (("邮费", "快递费", "运费险", "谁出运费"), ("运费", "退货运费")),
    (("刻字", "定制", "专属", "定做"), ("定制", "非质量问题")),
    (("部分退款", "补偿", "赔付", "差价补偿"), ("部分退款", "补偿")),
    (("人工", "投诉", "升级", "专员"), ("人工", "工单", "升级")),
)


@dataclass(frozen=True)
class PolicyDocument:
    """已索引的单篇售后 SOP 文档及其结构化元数据与 BM25 词频统计。"""

    file: str
    title: str
    content: str
    categories: frozenset[str]
    all_categories: bool
    time_limit: str
    has_category_section: bool
    title_tokens: frozenset[str]
    body_tokens: frozenset[str]
    title_tf: dict[str, int]
    title_len: int
    body_tf: dict[str, int]
    body_len: int


def _bm25_term_score(
    tf: int,
    doc_len: int,
    avg_len: float,
    df: int,
    doc_count: int,
    *,
    k1: float = 1.5,
    b: float = 0.75,
) -> float:
    """计算单个词项的 Okapi BM25+ 相关性得分（IDF 恒正，零除零风险）。"""
    if tf <= 0 or doc_count <= 0:
        return 0.0
    idf = math.log(1.0 + (doc_count - df + 0.5) / (df + 0.5))
    norm = 1.0 - b + b * (doc_len / max(avg_len, 1.0))
    return idf * (tf * (k1 + 1.0)) / (tf + k1 * norm)


class PolicyIndex:
    """不可变内存 BM25 倒排索引：一次建索引，后续检索纯内存计算、零磁盘 I/O。"""

    def __init__(self, policy_dir: Path, documents: list[PolicyDocument]) -> None:
        self.policy_dir = policy_dir
        self.documents: tuple[PolicyDocument, ...] = tuple(documents)
        self.doc_count: int = len(self.documents)
        self.avg_title_len: float = (
            sum(d.title_len for d in self.documents) / self.doc_count if self.doc_count else 1.0
        )
        self.avg_body_len: float = (
            sum(d.body_len for d in self.documents) / self.doc_count if self.doc_count else 1.0
        )

        inverted: dict[str, set[int]] = {}
        df_title: Counter[str] = Counter()
        df_body: Counter[str] = Counter()
        for idx, doc in enumerate(self.documents):
            for tok in doc.title_tokens:
                df_title[tok] += 1
            for tok in doc.body_tokens:
                df_body[tok] += 1
            for tok in doc.title_tokens | doc.body_tokens:
                inverted.setdefault(tok, set()).add(idx)

        self.df_title: dict[str, int] = dict(df_title)
        self.df_body: dict[str, int] = dict(df_body)
        self.inverted_index: dict[str, frozenset[int]] = {
            tok: frozenset(doc_ids) for tok, doc_ids in inverted.items()
        }

    def query(
        self,
        clean_query: str,
        canonical_category: str | None = None,
        top_k: int = 3,
    ) -> list[dict]:
        """利用内存倒排表召回候选文档，再按同义词加权 BM25 与类目元数据排序。"""
        orig_tokens = set(_tokenize(clean_query))
        if canonical_category:
            orig_tokens |= _tokenize(canonical_category)

        _, expanded_tokens_list = _expand_query_terms(clean_query)
        expanded_token_set = set(expanded_tokens_list) - orig_tokens
        all_query_tokens = orig_tokens | expanded_token_set

        candidate_ids: set[int] = set()
        for tok in all_query_tokens:
            matched = self.inverted_index.get(tok)
            if matched:
                candidate_ids.update(matched)

        # 若显式指定类目，该类目专属文档也纳入候选，确保类目精确命中不漏召回
        if canonical_category:
            for idx, doc in enumerate(self.documents):
                if canonical_category in doc.categories:
                    candidate_ids.add(idx)

        scored: list[dict] = []
        for idx in candidate_ids:
            doc = self.documents[idx]

            bm25_orig = 0.0
            for tok in orig_tokens:
                t_score = _bm25_term_score(
                    doc.title_tf.get(tok, 0),
                    doc.title_len,
                    self.avg_title_len,
                    self.df_title.get(tok, 0),
                    self.doc_count,
                )
                b_score = _bm25_term_score(
                    doc.body_tf.get(tok, 0),
                    doc.body_len,
                    self.avg_body_len,
                    self.df_body.get(tok, 0),
                    self.doc_count,
                )
                bm25_orig += t_score * 2.5 + b_score

            bm25_exp = 0.0
            for tok in expanded_token_set:
                t_score = _bm25_term_score(
                    doc.title_tf.get(tok, 0),
                    doc.title_len,
                    self.avg_title_len,
                    self.df_title.get(tok, 0),
                    self.doc_count,
                )
                b_score = _bm25_term_score(
                    doc.body_tf.get(tok, 0),
                    doc.body_len,
                    self.avg_body_len,
                    self.df_body.get(tok, 0),
                    self.doc_count,
                )
                bm25_exp += t_score * 2.5 + b_score

            if canonical_category:
                if doc.has_category_section:
                    cat_match = canonical_category in doc.categories
                else:
                    cat_match = canonical_category in doc.content.lower()
            else:
                cat_match = False

            cat_bonus = 4.0 if cat_match else 0.0
            score = bm25_orig + 0.65 * bm25_exp + cat_bonus

            if score > 0:
                scored.append(
                    {
                        "file": doc.file,
                        "title": doc.title,
                        "score": round(score, 2),
                        "in_category": cat_match,
                        "metadata": {
                            "categories": sorted(doc.categories),
                            "all_categories": doc.all_categories,
                            "time_limit": doc.time_limit,
                        },
                        "content": doc.content,
                    }
                )

        # 排序规则：显式指定类目时，该类目的专属政策一律优先；
        # 同档内按 BM25 相关性分数降序，最后以文件名保证结果稳定可复现。
        scored.sort(key=lambda x: (not x["in_category"], -x["score"], x["file"]))
        return scored[: max(1, min(top_k, 5))]


# 线程安全的目录级内存索引缓存（按 resolved Path 隔离，测试 tmp_path 互不污染）
_INDEX_LOCK = threading.RLock()
_INDEX_CACHE: dict[Path, PolicyIndex] = {}


def _tokenize_list(text: str) -> list[str]:
    """保留词频的中英文及中文 2-gram 切词列表，供 BM25 TF 与文档长度计算。"""
    tokens: list[str] = []
    for seg in _WORD_RE.findall(text.lower()):
        if seg.isascii():
            tokens.append(seg)
        else:
            if len(seg) <= 2:
                tokens.append(seg)
            else:
                for i in range(len(seg) - 1):
                    tokens.append(seg[i : i + 2])
                for ch in seg:
                    tokens.append(ch)
    return tokens


def _tokenize(text: str) -> frozenset[str]:
    """提取中英文关键词及中文 2-gram 去重集合，兼顾召回与精确匹配。"""
    return frozenset(_tokenize_list(text))


def _expand_query_terms(clean_query: str) -> tuple[list[str], list[str]]:
    """根据售后口语同义词词典扩展查询词，返回 (扩展规范词列表, 扩展切词列表)。"""
    lowered = clean_query.lower()
    expanded_terms: list[str] = []
    seen: set[str] = set()
    for triggers, expansions in _SYNONYM_GROUPS:
        if any(t in lowered for t in triggers):
            for term in expansions:
                if term.lower() not in lowered and term not in seen:
                    seen.add(term)
                    expanded_terms.append(term)

    expanded_tokens: list[str] = []
    for term in expanded_terms:
        expanded_tokens.extend(_tokenize_list(term))
    return expanded_terms, expanded_tokens


def _extract_title(content: str, fallback: str) -> str:
    """提取 Markdown 一级标题作为文档名称。"""
    for line in content.splitlines():
        stripped = line.strip()
        if stripped.startswith("# "):
            return stripped[2:].strip()
    return fallback


def _parse_sections(content: str) -> dict[str, str]:
    """按 Markdown 二级标题（##）拆分 SOP 四段结构，供元数据提取使用。"""
    sections: dict[str, list[str]] = {}
    current_heading: str | None = None
    for line in content.splitlines():
        stripped = line.strip()
        if stripped.startswith("## "):
            current_heading = stripped[3:].strip()
            sections.setdefault(current_heading, [])
        elif current_heading is not None and stripped:
            sections[current_heading].append(stripped)
    return {k: " ".join(v).strip() for k, v in sections.items()}


def _extract_categories(category_section: str) -> tuple[frozenset[str], bool]:
    """从「## 适用类目」段落精准抽取规范类目集合与全类目标记。"""
    if not category_section:
        return frozenset(), False
    lowered = category_section.lower()
    is_all = "全类目" in category_section
    found = {cat for cat in _CANONICAL_CATEGORIES if cat in lowered}
    return frozenset(found), is_all


def _build_policy_index(target_dir: Path) -> PolicyIndex:
    """一次性扫描并解析目录下的 Markdown SOP 文档，构建内存倒排索引。"""
    md_files = sorted(target_dir.glob("*.md"))
    docs: list[PolicyDocument] = []
    for path in md_files:
        content = path.read_text(encoding="utf-8").strip()
        title = _extract_title(content, path.stem)
        sections = _parse_sections(content)
        category_section = sections.get("适用类目", "")
        categories, all_categories = _extract_categories(category_section)
        time_limit = sections.get("时效", "")
        title_list = _tokenize_list(title)
        body_list = _tokenize_list(content)
        docs.append(
            PolicyDocument(
                file=path.name,
                title=title,
                content=content,
                categories=categories,
                all_categories=all_categories,
                time_limit=time_limit,
                has_category_section=bool(category_section),
                title_tokens=frozenset(title_list),
                body_tokens=frozenset(body_list),
                title_tf=dict(Counter(title_list)),
                title_len=len(title_list),
                body_tf=dict(Counter(body_list)),
                body_len=len(body_list),
            )
        )
    return PolicyIndex(policy_dir=target_dir, documents=docs)


def warm_policy_index(
    policy_dir: Path | None = None,
    *,
    force_reload: bool = False,
) -> int:
    """在应用启动或 SOP 更新时预热/重建内存索引，返回已索引文档数。"""
    target_dir = (policy_dir or settings.resolved_policy_dir).resolve()
    if not target_dir.exists():
        return 0
    with _INDEX_LOCK:
        if not force_reload and target_dir in _INDEX_CACHE:
            return len(_INDEX_CACHE[target_dir].documents)
        index = _build_policy_index(target_dir)
        _INDEX_CACHE[target_dir] = index
        return len(index.documents)


def clear_policy_index_cache(policy_dir: Path | None = None) -> None:
    """清空内存索引缓存（指定目录仅清该目录，不指定则清空全部缓存）。"""
    with _INDEX_LOCK:
        if policy_dir is None:
            _INDEX_CACHE.clear()
        else:
            _INDEX_CACHE.pop(policy_dir.resolve(), None)


def _get_or_build_index(target_dir: Path) -> PolicyIndex | None:
    """读取已预热的内存索引；若未预热则首次懒加载并缓存。"""
    resolved = target_dir.resolve()
    with _INDEX_LOCK:
        cached = _INDEX_CACHE.get(resolved)
        if cached is not None:
            return cached
        if not resolved.exists():
            return None
        index = _build_policy_index(resolved)
        _INDEX_CACHE[resolved] = index
        return index


def search_policy(
    query: str,
    category: str | None = None,
    top_k: int = 3,
    policy_dir: Path | None = None,
) -> ToolResult:
    """基于内存倒排索引与结构化元数据检索本地售后 SOP 文档（检索期零磁盘 I/O）。"""
    clean_query = query.strip()
    if not clean_query:
        return ToolResult(
            ok=False,
            code="EMPTY_QUERY",
            message="检索关键词不能为空。",
        )

    target_dir = policy_dir or settings.resolved_policy_dir
    index = _get_or_build_index(target_dir)
    if index is None:
        return ToolResult(
            ok=False,
            code="POLICY_DIR_MISSING",
            message="本地售后政策目录不存在，无法检索 SOP。",
        )

    if not index.documents:
        return ToolResult(
            ok=False,
            code="NO_POLICY_FILES",
            message="售后政策目录为空，未找到任何 SOP 文档。",
        )

    # 宽进严出：把 "生鲜" / "Fresh-Food" 这类自由输入归一化为 SOP 里的规范类目，
    # 识别不了不报错，但要在返回里给 warning，避免「静默回退成全量检索」这种哑巴失败。
    canonical_category, category_warning = normalize_category(category)
    expanded_terms, _ = _expand_query_terms(clean_query)
    hits = index.query(clean_query, canonical_category=canonical_category, top_k=top_k)

    resp_data: dict = {
        "query": clean_query,
        "normalized_category": canonical_category,
        "index_source": "memory",
        "expanded_terms": expanded_terms,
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
