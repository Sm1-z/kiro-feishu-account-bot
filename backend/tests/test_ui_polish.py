"""页面体验修复的后端部分：#8 拒绝理由、#9 绑定 / 解绑审计、#10 停用期间保留个人上限、
#11 limit_set 审计格式、#12 登录回调提示与 JSON 字符集。"""
import os
import sys
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from test_api_e2e import ADMIN, USER, _auth, _seed_mapping, client  # noqa: E402,F401  client 是 fixture


def _audits(client, rtype):
    return [q for q in client.get("/api/admin/requests", headers=_auth(ADMIN, "Admin")).json()
            if q["type"] == rtype]


def _apply(client):
    r = client.post("/api/requests/apply", headers=_auth(USER, "张三"), json={
        "username": "zhangsan", "email": "z@x.com", "group": "team-a"})
    assert r.status_code == 200, r.text
    return r.json()["request_id"]


# ---- #8 拒绝理由 ----

def test_reject_reason_saved_and_shown_to_applicant(client):
    rid = _apply(client)
    with patch("app.approval.feishu.send_card") as send, patch("app.approval.feishu.update_card") as upd:
        r = client.post(f"/api/admin/requests/{rid}/reject", headers=_auth(ADMIN, "Admin"),
                        json={"comment": "请先找主管确认"})
    assert r.status_code == 200
    req = client.get("/api/admin/requests", headers=_auth(ADMIN, "Admin")).json()[0]
    assert req["status"] == "rejected" and req["review_comment"] == "请先找主管确认"
    user_card = send.call_args.args[1]
    assert send.call_args.args[0] == USER
    assert "**原因**：请先找主管确认" in str(user_card) and "执行失败" not in str(user_card)
    assert "拒绝理由：请先找主管确认" in str(upd.call_args.args[1])  # 管理员卡片终态也带理由


def test_reject_without_reason_not_shown_as_failure(client):
    rid = _apply(client)
    with patch("app.approval.feishu.send_card") as send, patch("app.approval.feishu.update_card"):
        assert client.post(f"/api/admin/requests/{rid}/reject", headers=_auth(ADMIN, "Admin"),
                           json={}).status_code == 200
    card = str(send.call_args.args[1])
    assert "未通过" in card and "原因" not in card and "执行失败" not in card


def test_reject_reason_too_long_rejected(client):
    rid = _apply(client)
    r = client.post(f"/api/admin/requests/{rid}/reject", headers=_auth(ADMIN, "Admin"),
                    json={"comment": "x" * 501})
    assert r.status_code == 422


# ---- #9 绑定 / 解绑审计 ----

def test_import_link_and_unlink_audited(client):
    from app.mapping_store import AccountMapping, MappingStore

    def fake_link(self, kiro_user_id, feishu_open_id, feishu_name):
        m = AccountMapping(kiro_user_id=kiro_user_id, feishu_open_id=feishu_open_id, feishu_name=feishu_name,
                           kiro_username="avamd@amazon.com", kiro_email="avamd@amazon.com")
        MappingStore().put(m)
        return m

    with patch("app.resolver.ImportService.link", fake_link):
        r = client.post("/api/admin/unlinked/link", headers=_auth(ADMIN, "Admin"),
                        json={"kiro_user_id": "u9", "feishu_open_id": "ou_ming", "feishu_name": "Ming"})
    assert r.status_code == 200
    link = _audits(client, "link")
    assert len(link) == 1 and link[0]["status"] == "executed" and link[0]["kiro_user_id"] == "u9"
    assert link[0]["payload"] == {"username": "avamd@amazon.com", "feishu_open_id": "ou_ming",
                                  "feishu_name": "Ming", "source": "import"}
    assert link[0]["user_name"] == "Admin"

    with patch("app.pool.remove_member") as rm, patch("app.pool.set_limit") as sl:
        d = client.delete("/api/admin/mappings/u9", headers=_auth(ADMIN, "Admin"))
    assert d.status_code == 200
    rm.assert_not_called()  # 只删映射，不动积分池和上限
    sl.assert_not_called()
    assert MappingStore().get("u9") is None
    unlink = _audits(client, "unlink")
    assert len(unlink) == 1 and unlink[0]["payload"]["username"] == "avamd@amazon.com"
    assert unlink[0]["payload"]["feishu_name"] == "Ming" and unlink[0]["payload"]["source"] == "admin"
    # 再解绑一次：404，不写审计
    assert client.delete("/api/admin/mappings/u9", headers=_auth(ADMIN, "Admin")).status_code == 404
    assert len(_audits(client, "unlink")) == 1


def test_manual_link_audited_and_unlink_requires_admin(client):
    r = client.post("/api/admin/link", headers=_auth(ADMIN, "Admin"), json={
        "kiro_user_id": "u5", "feishu_open_id": "ou_x", "feishu_name": "小王", "kiro_username": "xw"})
    assert r.status_code == 200
    assert _audits(client, "link")[0]["payload"]["source"] == "manual"
    assert client.delete("/api/admin/mappings/u5", headers=_auth(USER, "张三")).status_code == 403


# ---- #10 停用期间保留个人上限 ----

def test_accounts_show_kept_user_limit_when_out_of_pool(client):
    _seed_mapping("u1", "zhangsan", role="primary", usage_limit=100)
    _seed_mapping("u2", "lisi")
    with patch("app.provisioner.live_status_map", return_value={"u2": {"status": "SEATED", "direct": True}}), \
         patch("app.pool.effective_limits", return_value={"u1": None, "u2": None}), \
         patch("app.pool.user_limit_map", return_value={"u1": 100.0}) as ulm, \
         patch("app.usage.get_usage_by_user", return_value={}), \
         patch("app.usage.get_current_month_usage_by_user", return_value={}):
        rows = {x["kiro_user_id"]: x for x in
                client.get("/api/admin/accounts", headers=_auth(ADMIN, "Admin")).json()}
    ulm.assert_called_once()
    assert rows["u1"]["pool_status"] is None
    assert rows["u1"]["limit"] == 100.0 and rows["u1"]["limit_scope"] == "USER" and rows["u1"]["limit_suspended"]
    assert rows["u2"]["limit_scope"] == "NONE" and rows["u2"]["limit_suspended"] is False  # 在池里的照旧


def test_accounts_no_extra_call_when_all_in_pool(client):
    _seed_mapping("u2", "lisi")
    with patch("app.provisioner.live_status_map", return_value={"u2": {"status": "SEATED", "direct": True}}), \
         patch("app.pool.effective_limits", return_value={"u2": None}), \
         patch("app.pool.user_limit_map") as ulm, \
         patch("app.usage.get_usage_by_user", return_value={}), \
         patch("app.usage.get_current_month_usage_by_user", return_value={}):
        client.get("/api/admin/accounts", headers=_auth(ADMIN, "Admin"))
    ulm.assert_not_called()


def test_me_shows_kept_user_limit_when_out_of_pool(client):
    _seed_mapping("u1", "zhangsan", role="primary", owner=USER, usage_limit=100)
    with patch("app.provisioner.live_status_map", return_value={}), \
         patch("app.pool.effective_limits", return_value={"u1": None}), \
         patch("app.pool.user_limit_map", return_value={"u1": 100.0}), \
         patch("app.usage.get_current_month_usage_by_user", return_value={}):
        acct = client.get("/api/auth/me", headers=_auth(USER, "张三")).json()["accounts"][0]
    assert acct["limit"] == 100.0 and acct["limit_suspended"] is True


def test_user_limit_map_only_user_scope():
    from app import pool
    with patch.object(pool, "list_limits", return_value=[
            {"scope": "POOL", "scope_id": "acct", "limit": 150.0},
            {"scope": "GROUP", "scope_id": "g1", "limit": 80.0},
            {"scope": "USER", "scope_id": "u1", "limit": 100.0}]):
        assert pool.user_limit_map() == {"u1": 100.0}


# ---- #11 limit_set 审计格式 ----

def _set_limit(client, body, before=None, before_exc=None, scope="USER"):
    target = "app.pool.effective_limit" if scope == "USER" else "app.pool.profile_limit"
    kw = {"side_effect": before_exc} if before_exc else {"return_value": before}
    seen = {a["request_id"] for a in _audits(client, "limit_set")}
    with patch(target, **kw), patch("app.pool.set_limit"):
        r = client.post("/api/admin/limits", headers=_auth(ADMIN, "Admin"), json=body)
    assert r.status_code == 200, r.text
    new = [a for a in _audits(client, "limit_set") if a["request_id"] not in seen]  # created_at 只到秒，不能靠排序
    assert len(new) == 1
    return new[0]["payload"]


def test_limit_set_audit_numbers_or_none(client):
    _seed_mapping("u1", "zhangsan", role="primary")
    p = _set_limit(client, {"scope": "USER", "scope_id": "u1", "usage_limit": 101},
                   before={"limit": 100.0, "scope": "USER", "scope_id": "u1"})
    assert p["from"] == 100 and p["to"] == 101  # 不再写 dict 字面量
    p = _set_limit(client, {"scope": "USER", "scope_id": "u1", "usage_limit": None},
                   before={"limit": 101.0, "scope": "USER", "scope_id": "u1"})
    assert p["from"] == 101 and p["to"] == "无"


def test_limit_set_audit_pool_and_unknown(client):
    from app.routers.admin_router import _limit_value
    p = _set_limit(client, {"scope": "POOL", "usage_limit": 600}, before=150.0, scope="POOL")
    assert p["from"] == 150 and p["to"] == 600
    _seed_mapping("u1", "zhangsan", role="primary")
    p = _set_limit(client, {"scope": "USER", "scope_id": "u1", "usage_limit": 0}, before_exc=RuntimeError("x"))
    assert p["from"] == "?" and p["to"] == 0  # 0 = 禁止使用，不是「无」
    assert float(_limit_value(12.5)) == 12.5


# ---- #12 登录回调提示 + JSON 字符集 ----

def test_oauth_callback_exchange_failure_redirects(client):
    client.cookies.set("kiro_oauth_state", "s1", path="/api/auth/feishu")
    with patch("app.routers.auth_router.feishu.oauth_exchange_user", side_effect=RuntimeError("bad code")):
        r = client.get("/api/auth/feishu/callback?code=c1&state=s1", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"].endswith("/login?error=oauth_failed")
    client.cookies.set("kiro_oauth_state", "s1", path="/api/auth/feishu")
    with patch("app.routers.auth_router.feishu.oauth_exchange_user", return_value={"open_id": ""}):
        r = client.get("/api/auth/feishu/callback?code=c1&state=s1", follow_redirects=False)
    assert "error=oauth_failed" in r.headers["location"]


def test_json_responses_declare_utf8(client):
    ok = client.get("/api/health")
    assert ok.headers["content-type"] == "application/json; charset=utf-8"
    unauth = client.get("/api/auth/me")                                  # 401（依赖里抛的 HTTPException）
    assert unauth.status_code == 401 and unauth.headers["content-type"] == "application/json; charset=utf-8"
    bad = client.post("/api/requests/apply", headers=_auth(USER, "张三"), json={"username": ""})  # 422
    assert bad.status_code == 422 and bad.headers["content-type"] == "application/json; charset=utf-8"
    _seed_mapping("u1", "zhangsan", role="primary", owner=USER)
    dup = client.post("/api/requests/apply", headers=_auth(USER, "张三"), json={
        "username": "zhangsan2", "email": "z2@x.com"})
    assert dup.status_code == 400 and "每人只能有一个账号" in dup.json()["detail"]
    assert dup.headers["content-type"] == "application/json; charset=utf-8"
