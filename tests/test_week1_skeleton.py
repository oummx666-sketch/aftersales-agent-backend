"""第 1 周骨架验收测试：建表、统一响应、越权拦截、异常兜底。"""

from fastapi.testclient import TestClient


def test_health_ok(client: TestClient):
    resp = client.get("/api/v1/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == "OK"
    assert body["data"]["orders"] == 6
    assert body["request_id"].startswith("req_")


def test_get_own_order_success(client: TestClient):
    resp = client.get("/api/v1/orders/ORD20261125001", headers={"X-User-Id": "U1001"})
    assert resp.status_code == 200
    assert resp.json()["data"]["product_name"] == "纯棉连帽卫衣（黑色 L）"


def test_get_other_user_order_forbidden(client: TestClient):
    # U1001 试图查 U1002 的订单 -> 必须返回 403
    resp = client.get("/api/v1/orders/ORD20261128006", headers={"X-User-Id": "U1001"})
    assert resp.status_code == 403
    assert resp.json()["code"] == "FORBIDDEN_CROSS_USER"


def test_get_nonexistent_order_404(client: TestClient):
    resp = client.get("/api/v1/orders/ORD_FAKE_999", headers={"X-User-Id": "U1001"})
    assert resp.status_code == 404
    assert resp.json()["code"] == "ORDER_NOT_FOUND"


def test_missing_header_returns_422_standard_error(client: TestClient):
    resp = client.get("/api/v1/orders/ORD20261125001")
    assert resp.status_code == 422
    assert resp.json()["code"] == "INVALID_PARAMETERS"


def test_traces_empty_for_new_thread(client: TestClient):
    # 第 1 周还没有 Agent，任何 thread_id 都应返回空列表而不是报错
    resp = client.get("/api/v1/traces/th_demo_001")
    assert resp.status_code == 200
    assert resp.json()["data"] == []
