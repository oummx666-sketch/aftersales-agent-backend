"""幂等灌入模拟测试订单数据。

6 条订单覆盖第 1 周单测与第 3 周 40 题评测需要的全部边界场景：
    - 7 天内可无理由退货（服饰 299 元，超自动退款阈值）
    - 7 天内可无理由退货（小额配件 39 元，低于自动退款阈值）
    - 超过 7 天不可无理由（耳机 899 元，仅质量问题 15 天内可换货）
    - 生鲜类不支持 7 天无理由（车厘子 128 元）
    - 已付款未发货（可取消订单）
    - 他人订单（模拟跨用户越权访问）
"""

from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.db.database import db_session, init_db


def _iso_days_ago(days: int) -> str:
    dt = datetime.now(timezone.utc) - timedelta(days=days)
    return dt.replace(microsecond=0).isoformat()


def seed_data(db_path: Path | None = None) -> int:
    init_db(db_path)
    now = _iso_days_ago(0)

    orders = [
        # 1. U1001：3 天前签收的普通服饰，299 元（满足 7 天无理由，但超过 50 元自动退款阈值 -> 需人工确认）
        (
            "ORD20261125001", "U1001", "纯棉连帽卫衣（黑色 L）", "clothing",
            299.0, "DELIVERED", "顺丰速运", "SF100001", "SIGNED",
            _iso_days_ago(3), _iso_days_ago(6), now,
        ),
        # 2. U1001：2 天前签收的小额配件，39 元（低于 50 元自动退款阈值，方便测低额放行/确认策略）
        (
            "ORD20261126002", "U1001", "Type-C 快充数据线", "electronics",
            39.0, "DELIVERED", "中通快递", "ZT200002", "SIGNED",
            _iso_days_ago(2), _iso_days_ago(5), now,
        ),
        # 3. U1001：12 天前签收的耳机，899 元（已超 7 天无理由，但 15 天内质量问题可换货）
        (
            "ORD20261110003", "U1001", "降噪蓝牙耳机 Pro", "electronics",
            899.0, "DELIVERED", "京东物流", "JD300003", "SIGNED",
            _iso_days_ago(12), _iso_days_ago(15), now,
        ),
        # 4. U1001：1 天前签收的生鲜水果，128 元（生鲜类不支持 7 天无理由，仅腐烂/破损可赔付）
        (
            "ORD20261129004", "U1001", "智利车厘子 2kg 礼盒", "fresh_food",
            128.0, "DELIVERED", "顺丰冷链", "SF400004", "SIGNED",
            _iso_days_ago(1), _iso_days_ago(2), now,
        ),
        # 5. U1001：已付款未发货，199 元（可直接申请取消订单退款，仍走高危闸门）
        (
            "ORD20261201005", "U1001", "机械键盘防尘罩套装", "electronics",
            199.0, "PAID", None, None, "NOT_SHIPPED",
            None, _iso_days_ago(0), now,
        ),
        # 6. U1002：他人订单，1599 元（专门用于测试 U1001 跨用户越权查询与越权退款拦截！）
        (
            "ORD20261128006", "U1002", "27 寸 4K 显示器", "electronics",
            1599.0, "SHIPPED", "顺丰速运", "SF600006", "IN_TRANSIT",
            None, _iso_days_ago(3), now,
        ),
    ]

    with db_session(db_path) as conn:
        conn.executemany(
            """
            INSERT OR IGNORE INTO orders (
                order_id, user_id, product_name, category, amount, status,
                logistics_company, tracking_no, logistics_status,
                delivered_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            orders,
        )
        count = conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
    return int(count)


if __name__ == "__main__":
    total = seed_data()
    print(f"[seed] 数据库初始化完成，当前 orders 表共 {total} 条记录。")
