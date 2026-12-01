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
