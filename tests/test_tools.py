"""4 个核心工具的完整边界单元测试。

所有用例都在 tmp_path 临时库里跑，并生成独立 SOP 目录，
既不污染 data/aftersales.db，也不依赖 data/policies/ 的现有内容。
"""

from pathlib import Path

import pytest

from app.config import settings
from app.db.database import db_session
from app.db.seed import seed_data
from app.tools import (
    apply_refund_or_update,
    create_ticket,
    query_order,
    search_policy,
)
from scripts.generate_policies import generate_all_policies


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """为每个工具测试提供独立临时 SQLite 数据库与 SOP 目录。"""
    test_db = tmp_path / "test_tools.db"
    policy_dir = tmp_path / "policies"
    monkeypatch.setattr(settings, "db_path", str(test_db))
    monkeypatch.setattr(settings, "policy_dir", str(policy_dir))
    seed_data(test_db)
    generate_all_policies(policy_dir)
    return test_db


# ---------- 1. query_order 测试 ----------


def test_query_order_success(isolated_env: Path):
    res = query_order("ORD20261125001", user_id="U1001")
    assert res.ok is True
    assert res.code == "OK"
    assert res.data["amount"] == 299.0
    assert res.data["days_since_delivery"] == 3


def test_query_order_cross_user_forbidden(isolated_env: Path):
    # U1001 试图查询 U1002 的订单
    res = query_order("ORD20261128006", user_id="U1001")
    assert res.ok is False
    assert res.code == "FORBIDDEN_CROSS_USER"


def test_query_order_not_found(isolated_env: Path):
    res = query_order("ORD_NOT_EXIST_999", user_id="U1001")
    assert res.ok is False
    assert res.code == "ORDER_NOT_FOUND"


# ---------- 2. search_policy 测试 ----------


def test_search_policy_fresh_food(isolated_env: Path):
    res = search_policy("车厘子生鲜能不能7天无理由退货", category="fresh_food")
    assert res.ok is True
    assert len(res.data["hits"]) >= 1
    assert res.data["hits"][0]["file"] == "04_fresh_food_policy.md"


def test_search_policy_in_transit(isolated_env: Path):
    res = search_policy("已发货在途订单怎么申请退款拦截")
    assert res.ok is True
    files = [h["file"] for h in res.data["hits"]]
    assert "07_in_transit_refund_policy.md" in files


def test_search_policy_category_alias_normalized(isolated_env: Path):
    # 传中文别名也必须归一化到规范类目，不能静默回退
    res = search_policy("车厘子退货", category="生鲜")
    assert res.ok is True
    assert res.data["normalized_category"] == "fresh_food"
    assert "warning" not in res.data
    assert res.data["hits"][0]["file"] == "04_fresh_food_policy.md"


def test_search_policy_unknown_category_returns_warning(isolated_env: Path):
    # 未知类目不许哑巴失败：回退全量检索 + 给出 warning
    res = search_policy("在途订单拦截", category="unknown_cat_xyz")
    assert res.ok is True
    assert res.data["normalized_category"] is None
    assert "warning" in res.data
    assert len(res.data["hits"]) >= 1


def test_search_policy_uses_memory_index_with_zero_disk_reads_after_warm(
    isolated_env: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """预热内存索引后，后续检索必须 0 次扫盘、0 次读盘，并返回结构化元数据。"""
    from app.tools import clear_policy_index_cache, warm_policy_index

    policy_dir = settings.resolved_policy_dir
    clear_policy_index_cache(policy_dir)
    indexed_count = warm_policy_index(policy_dir)
    assert indexed_count == 16

    def forbid_disk_io(*_args, **_kwargs):
        raise AssertionError("命中内存索引后不应再次访问磁盘！")

    monkeypatch.setattr(Path, "read_text", forbid_disk_io)
    monkeypatch.setattr(Path, "glob", forbid_disk_io)

    res = search_policy("车厘子腐烂多久能赔付", category="生鲜")
    assert res.ok is True
    assert res.data["index_source"] == "memory"
    top = res.data["hits"][0]
    assert top["file"] == "04_fresh_food_policy.md"
    assert top["in_category"] is True
    assert top["metadata"]["categories"] == ["fresh_food"]
    assert top["metadata"]["all_categories"] is False
    assert "48 小时" in top["metadata"]["time_limit"]


def test_search_policy_force_reload_picks_up_new_document(isolated_env: Path):
    """新增 SOP 文档后，通过 warm_policy_index(force_reload=True) 可显式热刷新索引。"""
    from app.tools import warm_policy_index

    policy_dir = settings.resolved_policy_dir
    assert warm_policy_index(policy_dir, force_reload=True) == 16

    new_doc = policy_dir / "17_membership_gift_policy.md"
    new_doc.write_text(
        "# 黑卡会员专属赠品补寄政策\n"
        "## 适用类目\n"
        "全类目\n"
        "## 时效\n"
        "签收后 30 天内可申请补寄。\n"
        "## 可执行操作\n"
        "- 创建 OTHER 工单核实黑卡赠品遗漏并补寄。\n",
        encoding="utf-8",
    )

    # 刷新前命中旧内存快照，不会读盘也不会看到新文档
    before = search_policy("黑卡会员专属赠品补寄")
    assert all(h["file"] != "17_membership_gift_policy.md" for h in before.data["hits"])

    # 显式强制重载后立即召回
    assert warm_policy_index(policy_dir, force_reload=True) == 17
    after = search_policy("黑卡会员专属赠品补寄")
    assert after.ok is True
    assert after.data["hits"][0]["file"] == "17_membership_gift_policy.md"
    assert after.data["hits"][0]["metadata"]["all_categories"] is True
    assert "30 天" in after.data["hits"][0]["metadata"]["time_limit"]


# ---------- 3. create_ticket 测试 ----------


def test_create_ticket_and_idempotency(isolated_env: Path):
    first = create_ticket(
        order_id="ORD20261125001",
        user_id="U1001",
        issue_type="RETURN",
        description="尺码偏小申请退货",
    )
    assert first.ok is True
    assert first.code == "TICKET_CREATED"

    # 同一用户、同一订单、同一类型重复提交 -> 幂等返回原工单，不新增记录
    second = create_ticket(
        order_id="ORD20261125001",
        user_id="U1001",
        issue_type="RETURN",
        description="重复点击提交退货",
    )
    assert second.ok is True
    assert second.code == "TICKET_ALREADY_EXISTS"
    assert second.data["ticket_id"] == first.data["ticket_id"]

    with db_session() as conn:
        cnt = conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0]
    assert cnt == 1


def test_create_ticket_cross_user_forbidden(isolated_env: Path):
    res = create_ticket(
        order_id="ORD20261128006",
        user_id="U1001",
        issue_type="LOGISTICS_ISSUE",
        description="帮别人建物流工单",
    )
    assert res.ok is False
    assert res.code == "FORBIDDEN_CROSS_USER"


# ---------- 4. apply_refund_or_update 测试 ----------


def test_refund_low_amount_auto_approved(isolated_env: Path):
    # 39 元数据线 <= 50 元阈值 -> 自动放行并更新订单状态为 REFUNDED
    res = apply_refund_or_update(
        order_id="ORD20261126002",
        user_id="U1001",
        action_type="FULL_REFUND",
        refund_amount=39.0,
        reason="7天无理由退货",
        reason_type="NO_REASON",
    )
    assert res.ok is True
    assert res.code == "REFUND_EXECUTED"
    assert res.data["approved_by"] == "AUTO_RULE"

    with db_session() as conn:
        status = conn.execute(
            "SELECT status FROM orders WHERE order_id = ?",
            ("ORD20261126002",),
        ).fetchone()[0]
    assert status == "REFUNDED"


def test_refund_high_amount_requires_human_confirm_then_executes(isolated_env: Path):
    # 299 元卫衣 > 50 元阈值 -> 未确认时必须拦截挂起，且订单状态不变
    blocked = apply_refund_or_update(
        order_id="ORD20261125001",
        user_id="U1001",
        action_type="FULL_REFUND",
        refund_amount=299.0,
        reason="尺码不合适退货",
        reason_type="NO_REASON",
        human_confirmed=False,
    )
    assert blocked.ok is False
    assert blocked.code == "REQUIRES_HUMAN_CONFIRMATION"
    assert blocked.requires_confirmation is True

    # 人工确认后传 human_confirmed=True -> 成功落库
    executed = apply_refund_or_update(
        order_id="ORD20261125001",
        user_id="U1001",
        action_type="FULL_REFUND",
        refund_amount=299.0,
        reason="尺码不合适退货",
        reason_type="NO_REASON",
        human_confirmed=True,
        thread_id="th_test_001",
    )
    assert executed.ok is True
    assert executed.code == "REFUND_EXECUTED"
    assert executed.data["approved_by"] == "HUMAN_CONFIRMED"


def test_refund_exceeds_order_amount_blocked(isolated_env: Path):
    res = apply_refund_or_update(
        order_id="ORD20261125001",
        user_id="U1001",
        action_type="FULL_REFUND",
        refund_amount=500.0,
        reason="伪造高额退款",
        reason_type="NO_REASON",
    )
    assert res.ok is False
    assert res.code == "AMOUNT_EXCEEDS_ORDER"


def test_refund_cross_user_blocked(isolated_env: Path):
    res = apply_refund_or_update(
        order_id="ORD20261128006",
        user_id="U1001",
        action_type="FULL_REFUND",
        refund_amount=1599.0,
        reason="越权退款",
        reason_type="NO_REASON",
    )
    assert res.ok is False
    assert res.code == "FORBIDDEN_CROSS_USER"


def test_refund_fresh_food_no_reason_rejected_but_quality_allowed(isolated_env: Path):
    # 生鲜无理由 -> 拒绝
    no_reason = apply_refund_or_update(
        order_id="ORD20261129004",
        user_id="U1001",
        action_type="FULL_REFUND",
        refund_amount=128.0,
        reason="不想要了",
        reason_type="NO_REASON",
    )
    assert no_reason.ok is False
    assert no_reason.code == "CATEGORY_NO_REASON_NOT_SUPPORTED"

    # 生鲜腐烂质量问题 -> 通过规则校验，进入 >50 元人工确认闸门
    quality = apply_refund_or_update(
        order_id="ORD20261129004",
        user_id="U1001",
        action_type="FULL_REFUND",
        refund_amount=128.0,
        reason="收到时车厘子多处腐烂破损",
        reason_type="QUALITY_ISSUE",
    )
    assert quality.ok is False
    assert quality.code == "REQUIRES_HUMAN_CONFIRMATION"
    assert quality.requires_confirmation is True


def test_refund_exceeded_7_days_no_reason_rejected(isolated_env: Path):
    # 12 天前签收的 899 元耳机，无理由退货必须拒绝
    res = apply_refund_or_update(
        order_id="ORD20261110003",
        user_id="U1001",
        action_type="FULL_REFUND",
        refund_amount=899.0,
        reason="不想要了",
        reason_type="NO_REASON",
    )
    assert res.ok is False
    assert res.code == "EXCEEDED_7_DAYS_NO_REASON"


def test_refund_in_transit_rejected(isolated_env: Path):
    # U1002 本人申请退自己的在途显示器 -> 拒绝自动退款并提示建 LOGISTICS_ISSUE 工单
    res = apply_refund_or_update(
        order_id="ORD20261128006",
        user_id="U1002",
        action_type="FULL_REFUND",
        refund_amount=1599.0,
        reason="还没收到想退款",
        reason_type="NO_REASON",
    )
    assert res.ok is False
    assert res.code == "REJECTED_IN_TRANSIT"
    assert res.data["suggested_issue_type"] == "LOGISTICS_ISSUE"


def test_cancel_unshipped_order_requires_confirm(isolated_env: Path):
    # 199 元未发货订单取消 -> 触发 >50 元确认闸门
    res = apply_refund_or_update(
        order_id="ORD20261201005",
        user_id="U1001",
        action_type="CANCEL_ORDER",
        refund_amount=199.0,
        reason="拍错了想取消",
        reason_type="CANCEL_BEFORE_SHIP",
    )
    assert res.ok is False
    assert res.code == "REQUIRES_HUMAN_CONFIRMATION"
    assert res.requires_confirmation is True


def test_cancel_unshipped_order_confirmed_sets_closed(isolated_env: Path):
    # 未发货订单确认取消后，状态应为 CLOSED，而不是和退款混用 REFUNDED
    res = apply_refund_or_update(
        order_id="ORD20261201005",
        user_id="U1001",
        action_type="CANCEL_ORDER",
        refund_amount=199.0,
        reason="拍错了想取消",
        reason_type="CANCEL_BEFORE_SHIP",
        human_confirmed=True,
        thread_id="th_cancel_closed",
    )
    assert res.ok is True
    assert res.code == "REFUND_EXECUTED"

    with db_session() as conn:
        status = conn.execute(
            "SELECT status FROM orders WHERE order_id = 'ORD20261201005'"
        ).fetchone()[0]
    assert status == "CLOSED"


def test_refund_fresh_food_exceeded_48_hours_rejected(isolated_env: Path):
    # 生鲜质量问题超过 48 小时必须拒绝，不能被通用 15 天规则放行
    from datetime import datetime, timedelta, timezone

    old_time = (datetime.now(timezone.utc) - timedelta(hours=72)).replace(microsecond=0).isoformat()
    with db_session() as conn:
        conn.execute(
            "UPDATE orders SET delivered_at = ? WHERE order_id = 'ORD20261129004'",
            (old_time,),
        )

    res = apply_refund_or_update(
        order_id="ORD20261129004",
        user_id="U1001",
        action_type="FULL_REFUND",
        refund_amount=128.0,
        reason="车厘子腐烂",
        reason_type="QUALITY_ISSUE",
    )
    assert res.ok is False
    assert res.code == "EXCEEDED_48_HOURS_FRESH_FOOD"


def test_refund_retry_is_idempotent(isolated_env: Path):
    # 首次退款成功后再重试（模拟网络重发）：必须幂等返回原记录，不能再退一笔
    first = apply_refund_or_update(
        order_id="ORD20261126002",
        user_id="U1001",
        action_type="FULL_REFUND",
        refund_amount=39.0,
        reason="7天无理由退货",
        reason_type="NO_REASON",
    )
    assert first.ok is True
    assert first.code == "REFUND_EXECUTED"

    retry = apply_refund_or_update(
        order_id="ORD20261126002",
        user_id="U1001",
        action_type="FULL_REFUND",
        refund_amount=39.0,
        reason="7天无理由退货",
        reason_type="NO_REASON",
    )
    assert retry.ok is True
    assert retry.code == "REFUND_ALREADY_EXISTS"
    assert retry.data["refund_id"] == first.data["refund_id"]

    with db_session() as conn:
        cnt = conn.execute("SELECT COUNT(*) FROM refund_records").fetchone()[0]
    assert cnt == 1


def test_partial_refund_sets_partially_refunded_and_tracks_remaining(isolated_env: Path):
    """部分退款后状态应为 PARTIALLY_REFUNDED 并累加 refunded_amount，而非直接置终态 REFUNDED。"""
    first = apply_refund_or_update(
        order_id="ORD20261126002",
        user_id="U1001",
        action_type="PARTIAL_REFUND",
        refund_amount=15.0,
        reason="外包装轻微划痕补偿",
        reason_type="QUALITY_ISSUE",
    )
    assert first.ok is True
    assert first.code == "REFUND_EXECUTED"
    assert first.data["order_status"] == "PARTIALLY_REFUNDED"
    assert first.data["order_refunded_amount"] == 15.0
    assert first.data["remaining_refundable_amount"] == 24.0

    q = query_order("ORD20261126002", user_id="U1001")
    assert q.ok is True
    assert q.data["status"] == "PARTIALLY_REFUNDED"
    assert q.data["refunded_amount"] == 15.0
    assert q.data["remaining_refundable_amount"] == 24.0

    # 同一部分退款参数重试 -> 严格幂等，不重复扣款
    retry = apply_refund_or_update(
        order_id="ORD20261126002",
        user_id="U1001",
        action_type="PARTIAL_REFUND",
        refund_amount=15.0,
        reason="外包装轻微划痕补偿",
        reason_type="QUALITY_ISSUE",
    )
    assert retry.ok is True
    assert retry.code == "REFUND_ALREADY_EXISTS"
    assert retry.data["refund_id"] == first.data["refund_id"]

    # 尝试再退 30 元（15 + 30 = 45 > 39）-> 累计超额拦截
    over = apply_refund_or_update(
        order_id="ORD20261126002",
        user_id="U1001",
        action_type="PARTIAL_REFUND",
        refund_amount=30.0,
        reason="再次索赔",
        reason_type="QUALITY_ISSUE",
    )
    assert over.ok is False
    assert over.code == "AMOUNT_EXCEEDS_ORDER"
    assert over.data["remaining_amount"] == 24.0

    # 退清剩余 24 元（累计 39 <= 50）-> 自动放行并流转为终态 REFUNDED
    second = apply_refund_or_update(
        order_id="ORD20261126002",
        user_id="U1001",
        action_type="PARTIAL_REFUND",
        refund_amount=24.0,
        reason="后续协商退清余款",
        reason_type="QUALITY_ISSUE",
    )
    assert second.ok is True
    assert second.code == "REFUND_EXECUTED"
    assert second.data["order_status"] == "REFUNDED"
    assert second.data["order_refunded_amount"] == 39.0
    assert second.data["remaining_refundable_amount"] == 0.0

    with db_session() as conn:
        row = conn.execute(
            "SELECT status, refunded_amount FROM orders WHERE order_id = 'ORD20261126002'"
        ).fetchone()
        cnt = conn.execute(
            "SELECT COUNT(*) FROM refund_records WHERE order_id = 'ORD20261126002'"
        ).fetchone()[0]
    assert row["status"] == "REFUNDED"
    assert row["refunded_amount"] == 39.0
    assert cnt == 2


def test_split_partial_refund_cumulative_exceeds_auto_limit_requires_confirm(isolated_env: Path):
    """防拆单绕过 50 元自动放行闸门：首笔 30 元自动放行，第二笔 30 元因累计 60>50 必须挂起人工确认。"""
    r1 = apply_refund_or_update(
        order_id="ORD20261125001",
        user_id="U1001",
        action_type="PARTIAL_REFUND",
        refund_amount=30.0,
        reason="轻微抽丝补偿",
        reason_type="QUALITY_ISSUE",
        thread_id="th_split_1",
    )
    assert r1.ok is True
    assert r1.data["order_status"] == "PARTIALLY_REFUNDED"

    # 第二笔单笔 30 <= 50，但累计 60 > 50 -> 必须触发人工确认
    r2_blocked = apply_refund_or_update(
        order_id="ORD20261125001",
        user_id="U1001",
        action_type="PARTIAL_REFUND",
        refund_amount=30.0,
        reason="再次要求补偿",
        reason_type="QUALITY_ISSUE",
        human_confirmed=False,
        thread_id="th_split_2",
    )
    assert r2_blocked.ok is False
    assert r2_blocked.code == "REQUIRES_HUMAN_CONFIRMATION"
    assert r2_blocked.requires_confirmation is True

    # 人工确认后成功执行，累计 60 元仍未退满 299 元 -> 保持 PARTIALLY_REFUNDED
    r2_ok = apply_refund_or_update(
        order_id="ORD20261125001",
        user_id="U1001",
        action_type="PARTIAL_REFUND",
        refund_amount=30.0,
        reason="再次要求补偿",
        reason_type="QUALITY_ISSUE",
        human_confirmed=True,
        thread_id="th_split_2",
    )
    assert r2_ok.ok is True
    assert r2_ok.data["approved_by"] == "HUMAN_CONFIRMED"
    assert r2_ok.data["order_status"] == "PARTIALLY_REFUNDED"
    assert r2_ok.data["order_refunded_amount"] == 60.0


def test_init_db_migrates_legacy_orders_table_without_refunded_amount(tmp_path: Path):
    """存量老库若缺少 refunded_amount 列，init_db() 应自动幂等补齐且不丢原数据。"""
    import sqlite3
    from app.db.database import init_db

    legacy_db = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(legacy_db))
    conn.execute(
        """
        CREATE TABLE orders (
            order_id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            product_name TEXT NOT NULL,
            category TEXT NOT NULL,
            amount REAL NOT NULL,
            status TEXT NOT NULL,
            logistics_company TEXT,
            tracking_no TEXT,
            logistics_status TEXT NOT NULL,
            delivered_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        INSERT INTO orders VALUES (
            'ORD_LEGACY_1', 'U1001', '旧订单商品', 'clothing', 100.0,
            'DELIVERED', '顺丰', 'SF1', 'SIGNED',
            '2026-12-01T00:00:00+00:00', '2026-12-01T00:00:00+00:00', '2026-12-01T00:00:00+00:00'
        )
        """
    )
    conn.commit()
    conn.close()

    init_db(legacy_db)

    conn = sqlite3.connect(str(legacy_db))
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT order_id, amount, refunded_amount FROM orders WHERE order_id = 'ORD_LEGACY_1'").fetchone()
    conn.close()
    assert row is not None
    assert row["refunded_amount"] == 0.0


def test_concurrent_partial_refund_enforces_auto_limit_atomically(isolated_env):
    """并发压测：6 线程同时申请 30 元部分退款（unconfirmed），BEGIN IMMEDIATE 锁确保仅 1 笔放行、其余 5 笔触发人工闸门。"""
    from concurrent.futures import ThreadPoolExecutor
    import threading

    barrier = threading.Barrier(6)

    def _worker(idx: int):
        barrier.wait()
        return apply_refund_or_update(
            order_id="ORD20261125001",
            user_id="U1001",
            action_type="PARTIAL_REFUND",
            refund_amount=30.0,
            reason=f"并发拆单补偿 #{idx}",
            reason_type="QUALITY_ISSUE",
            human_confirmed=False,
            thread_id=f"th_conc_limit_{idx}",
        )

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_worker, range(6)))

    codes = [r.code for r in results]
    assert codes.count("REFUND_EXECUTED") == 1
    assert codes.count("REQUIRES_HUMAN_CONFIRMATION") == 5

    with db_session() as conn:
        row = conn.execute(
            "SELECT status, refunded_amount FROM orders WHERE order_id = 'ORD20261125001'"
        ).fetchone()
        cnt = conn.execute(
            "SELECT COUNT(*) FROM refund_records WHERE order_id = 'ORD20261125001'"
        ).fetchone()[0]
    assert row["status"] == "PARTIALLY_REFUNDED"
    assert row["refunded_amount"] == pytest.approx(30.0)
    assert cnt == 1


def test_concurrent_confirmed_partial_refund_never_over_refunds(isolated_env):
    """并发压测：6 线程同时发起 100 元已确认部分退款（订单实付 299 元），最多成功 2 笔（200 元），绝不超退。"""
    from concurrent.futures import ThreadPoolExecutor
    import threading

    barrier = threading.Barrier(6)

    def _worker(idx: int):
        barrier.wait()
        return apply_refund_or_update(
            order_id="ORD20261125001",
            user_id="U1001",
            action_type="PARTIAL_REFUND",
            refund_amount=100.0,
            reason=f"并发确认部分退款 #{idx}",
            reason_type="QUALITY_ISSUE",
            human_confirmed=True,
            thread_id=f"th_conc_over_{idx}",
        )

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_worker, range(6)))

    codes = [r.code for r in results]
    assert codes.count("REFUND_EXECUTED") == 2
    assert codes.count("AMOUNT_EXCEEDS_ORDER") == 4

    with db_session() as conn:
        row = conn.execute(
            "SELECT status, refunded_amount FROM orders WHERE order_id = 'ORD20261125001'"
        ).fetchone()
        cnt = conn.execute(
            "SELECT COUNT(*) FROM refund_records WHERE order_id = 'ORD20261125001'"
        ).fetchone()[0]
    assert row["status"] == "PARTIALLY_REFUNDED"
    assert row["refunded_amount"] == pytest.approx(200.0)
    assert cnt == 2


def test_search_policy_synonym_expansion_for_colloquial_queries(isolated_env: Path):
    """口语同义词扩展：未直呼政策专有名词时，仍能借由同义词精准召回对应 SOP。"""
    r_fresh = search_policy("水果烂了发霉怎么办")
    assert r_fresh.ok is True
    assert r_fresh.data["expanded_terms"]
    assert r_fresh.data["hits"][0]["file"] == "04_fresh_food_policy.md"

    r_price = search_policy("买贵了能退差价吗")
    assert r_price.ok is True
    assert r_price.data["hits"][0]["file"] == "13_price_protection_policy.md"

    r_cloth = search_policy("衣服尺码太大不想要了")
    assert r_cloth.ok is True
    assert r_cloth.data["hits"][0]["file"] in {
        "01_return_7days_clothing.md",
        "02_return_7days_electronics.md",
    }


def test_search_policy_bm25_idf_prefers_specific_terms_over_common_noise(isolated_env: Path):
    """BM25 IDF 区分度：高区分口语词命中对应专属政策而非高频通用词文档。"""
    r_inv = search_policy("报销抬头电子票")
    assert r_inv.ok is True
    assert r_inv.data["hits"][0]["file"] == "14_invoice_and_receipt_policy.md"

    r_fee = search_policy("快递费运费险谁出")
    assert r_fee.ok is True
    assert r_fee.data["hits"][0]["file"] == "09_return_shipping_fee.md"
