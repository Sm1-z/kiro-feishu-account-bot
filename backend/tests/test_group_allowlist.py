"""组白名单 ALLOWED_GROUPS（#5）与组名醒目显示（#6）。

白名单为空 = 不限制（与原行为一致）；非空时下拉、提交、审批执行都只认白名单里的组。
"""
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from app import cards  # noqa: E402
from app.config import settings  # noqa: E402
from test_api_e2e import ADMIN, USER, _auth, client  # noqa: E402,F401  client 是 fixture
from test_approval import _apply_req, stores  # noqa: E402,F401  stores 是 fixture

IDC_GROUPS = ["Admins-test", "kiro-pool-test", "kiro-pool-users"]


@pytest.fixture
def allow(monkeypatch):
    """设置白名单；默认组设成 Q（不在白名单里），用来测空组的判断。"""
    monkeypatch.setattr(settings, "kiro_group_name", "Q")

    def _set(value: str):
        monkeypatch.setattr(settings, "allowed_groups", value)
    _set("")
    return _set


# ---- 配置解析 ----

def test_group_allowed_empty_means_unrestricted(allow):
    assert settings.allowed_group_set() == set()
    assert settings.group_allowed("Admins-test") and settings.group_allowed("")
    assert settings.group_allowlist_flag("Admins-test") is None


def test_group_allowed_nonempty(allow):
    allow(" kiro-pool-test , Team-B ,")
    assert settings.allowed_group_set() == {"kiro-pool-test", "Team-B"}
    assert settings.group_allowed("kiro-pool-test")
    assert not settings.group_allowed("Admins-test")
    assert not settings.group_allowed("team-b")       # 区分大小写
    assert not settings.group_allowed("")             # 空组按默认组 Q 判断
    assert settings.group_allowlist_flag("Admins-test") is False
    assert settings.group_allowlist_flag("kiro-pool-test") is True
    allow("kiro-pool-test,Q")
    assert settings.group_allowed("")


# ---- GET /api/requests/groups ----

def test_groups_endpoint_lists_all_when_empty(client, allow):
    with patch("app.routers.request_router.list_idc_groups", return_value=IDC_GROUPS):
        r = client.get("/api/requests/groups", headers=_auth(USER, "张三"))
    assert r.json() == IDC_GROUPS


def test_groups_endpoint_filters_by_allowlist(client, allow):
    allow("kiro-pool-test,not-in-idc")
    with patch("app.routers.request_router.list_idc_groups", return_value=IDC_GROUPS):
        r = client.get("/api/requests/groups", headers=_auth(USER, "张三"))
    assert r.json() == ["kiro-pool-test"]  # IDC 里不存在的白名单项不列出


def test_groups_endpoint_fallback_uses_allowlist(client, allow):
    allow("kiro-pool-test")
    with patch("app.routers.request_router.list_idc_groups", side_effect=RuntimeError("boom")):
        r = client.get("/api/requests/groups", headers=_auth(USER, "张三"))
    assert r.json() == ["kiro-pool-test"]
    allow("")
    with patch("app.routers.request_router.list_idc_groups", side_effect=RuntimeError("boom")):
        r = client.get("/api/requests/groups", headers=_auth(USER, "张三"))
    assert r.json() == ["Q"]


# ---- POST /api/requests/apply ----

def _apply(client, group):
    return client.post("/api/requests/apply", headers=_auth(USER, "张三"), json={
        "username": "zhangsan", "email": "z@x.com", "group": group})


def test_apply_outside_allowlist_rejected(client, allow):
    allow("kiro-pool-test")
    r = _apply(client, "Admins-test")
    assert r.status_code == 400
    assert "Admins-test" in r.json()["detail"] and "ALLOWED_GROUPS" in r.json()["detail"]
    assert client.get("/api/admin/requests", headers=_auth(ADMIN, "Admin")).json() == []
    r2 = _apply(client, "")  # 空组 = 默认组 Q，不在白名单
    assert r2.status_code == 400 and "'Q'" in r2.json()["detail"]


def test_apply_inside_allowlist_ok(client, allow):
    allow("kiro-pool-test")
    assert _apply(client, "kiro-pool-test").status_code == 200


def test_apply_any_group_when_allowlist_empty(client, allow):
    assert _apply(client, "Admins-test").status_code == 200


# ---- 审批执行 ----

def test_execute_blocks_group_outside_allowlist(stores, allow):
    allow("kiro-pool-test")
    req = _apply_req(stores, group="Admins-test")
    stores.claim_approve(req.request_id, "ou_admin")
    with patch("app.approval.provisioner.provision") as prov:
        out = stores.execute_approved(req.request_id)
    prov.assert_not_called()
    assert out.status == "failed"
    assert out.result["error_step"] == "validate_allowlist"
    assert "Admins-test" in out.result["error"] and "没有创建用户" in out.result["error"]


def test_execute_allows_group_when_allowlist_empty(stores, allow):
    req = _apply_req(stores, group="Admins-test")
    stores.claim_approve(req.request_id, "ou_admin")
    fake = MagicMock(success=True, user_id="uid-1", warning="", steps_succeeded=["user_created"])
    with patch("app.approval.provisioner.provision", return_value=fake) as prov:
        out = stores.execute_approved(req.request_id)
    prov.assert_called_once()
    assert out.status == "executed"


# ---- 卡片（#6）----

def _md_blocks(card):
    return [e["text"]["content"] for e in card["elements"] if e.get("tag") == "div"]


def test_card_group_bold_own_block(allow):
    card = cards.build_approval_card("r1", "apply", "张三", {"username": "zs", "group": "kiro-pool-test"})
    blocks = _md_blocks(card)
    assert "**分组：kiro-pool-test**" in blocks           # 单独一个块，组名加粗
    assert not any("分组" in b for b in blocks if b != "**分组：kiro-pool-test**")
    assert "不在白名单" not in str(card)                   # 白名单为空不判断


def test_card_marks_group_outside_allowlist(allow):
    allow("kiro-pool-test")
    for build in (lambda p: cards.build_approval_card("r1", "apply", "张三", p),
                  lambda p: cards.build_processing_card("apply", "张三", p, "Admin"),
                  lambda p: cards.build_final_card("apply", "张三", p, "Admin", approved=False)):
        blocks = _md_blocks(build({"username": "zs", "group": "Admins-test"}))
        assert "**分组：Admins-test** <font color='red'>⚠ 不在白名单 ALLOWED_GROUPS</font>" in blocks
        ok = _md_blocks(build({"username": "zs", "group": "kiro-pool-test"}))
        assert "**分组：kiro-pool-test**" in ok
    default = _md_blocks(cards.build_approval_card("r1", "apply", "张三", {"username": "zs", "group": ""}))
    assert any(b.startswith("**分组：Q（默认组）**") and "不在白名单" in b for b in default)


def test_limit_change_card_has_no_group_line(allow):
    allow("kiro-pool-test")
    card = cards.build_approval_card("r1", "limit_change", "张三", {"username": "zs", "requested_limit": 10})
    assert "分组" not in str(card)


# ---- 管理端 ----

def test_admin_requests_flag_group_allowed(client, allow):
    assert _apply(client, "Admins-test").status_code == 200
    rows = client.get("/api/admin/requests", headers=_auth(ADMIN, "Admin")).json()
    assert rows[0]["group_allowed"] is None               # 白名单为空：不判断
    allow("kiro-pool-test")                               # 提交后收紧白名单
    rows = client.get("/api/admin/requests", headers=_auth(ADMIN, "Admin")).json()
    assert rows[0]["group_allowed"] is False


def test_admin_groups_lists_all_with_flags(client, allow):
    allow("kiro-pool-test")
    with patch("app.routers.request_router.list_idc_groups", return_value=IDC_GROUPS):
        body = client.get("/api/admin/groups", headers=_auth(ADMIN, "Admin")).json()
        assert client.get("/api/admin/groups", headers=_auth(USER, "张三")).status_code == 403
    assert body["allowed_groups"] == ["kiro-pool-test"]
    assert body["groups"] == [{"name": "Admins-test", "allowed": False},
                              {"name": "kiro-pool-test", "allowed": True},
                              {"name": "kiro-pool-users", "allowed": False}]


def test_admin_create_group_not_limited_by_allowlist(client, allow):
    allow("kiro-pool-test")
    idc = MagicMock()
    idc.create_group.return_value = {"GroupId": "g-new"}
    sess = MagicMock()
    sess.client.return_value = idc
    with patch("app.aws.get_session", return_value=sess), \
         patch("app.aws.get_identity_store_id", return_value="d-1"):
        r = client.post("/api/admin/groups", headers=_auth(ADMIN, "Admin"), json={"group_name": "Team-New"})
    assert r.status_code == 200
    assert r.json() == {"group_id": "g-new", "group_name": "Team-New", "allowed": False}
