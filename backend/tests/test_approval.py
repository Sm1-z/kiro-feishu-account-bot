"""审批执行引擎测试。

moto mock 两张表 + mock provisioner/feishu。验证端到端：
申请 → 抢占审批(防重) → 执行开通 → 写映射(UserId锚点) → 状态 executed。
"""
import os
import sys
from unittest.mock import MagicMock, patch

import boto3
import pytest
from moto import mock_aws

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.config import settings  # noqa: E402
from app.mapping_store import MappingStore, PRIMARY  # noqa: E402
from app.request_store import (  # noqa: E402
    APPLY, APPROVED, EXECUTED, FAILED, LIMIT_CHANGE, PENDING, Request, RequestStore,
)

REGION = settings.aws_region
MAP_TABLE = "kiro-account-mapping"
REQ_TABLE = "kiro-account-mapping-requests"
GSI = "feishu_open_id-index"


@pytest.fixture
def stores():
    with mock_aws():
        ddb = boto3.client("dynamodb", region_name=REGION)
        ddb.create_table(
            TableName=MAP_TABLE, BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[
                {"AttributeName": "kiro_user_id", "AttributeType": "S"},
                {"AttributeName": "feishu_open_id", "AttributeType": "S"}],
            KeySchema=[{"AttributeName": "kiro_user_id", "KeyType": "HASH"}],
            GlobalSecondaryIndexes=[{
                "IndexName": GSI,
                "KeySchema": [{"AttributeName": "feishu_open_id", "KeyType": "HASH"}],
                "Projection": {"ProjectionType": "ALL"}}],
        )
        ddb.create_table(
            TableName=REQ_TABLE, BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[{"AttributeName": "request_id", "AttributeType": "S"}],
            KeySchema=[{"AttributeName": "request_id", "KeyType": "HASH"}],
        )
        from app.approval import ApprovalService
        svc = ApprovalService(
            requests=RequestStore(table_name=REQ_TABLE),
            mapping=MappingStore(table_name=MAP_TABLE, gsi_name=GSI),
        )
        # 执行前的分组校验默认「组存在」，个别用例再覆盖
        with patch("app.approval.provisioner.group_exists", return_value=True):
            yield svc


def _apply_req(svc, **payload):
    p = {"username": "zhangsan", "email": "l@x.com", "given_name": "De",
         "family_name": "Li", "usage_limit": 800, "group": "team-a"}
    p.update(payload)
    return svc.requests.create(Request(user_open_id="ou_li", user_name="张三",
                                       type=APPLY, payload=p))


def test_claim_approve_dedup(stores):
    """两个管理员同时点通过，只有一个抢到。"""
    svc = stores
    req = _apply_req(svc)
    assert svc.claim_approve(req.request_id, "ou_admin1") is True
    assert svc.claim_approve(req.request_id, "ou_admin2") is False


def test_execute_apply_success_writes_mapping(stores):
    """开通成功 → 写映射(UserId锚点, 首个=primary) → executed。"""
    svc = stores
    req = _apply_req(svc)
    svc.claim_approve(req.request_id, "ou_admin")

    fake = MagicMock(success=True, user_id="test-uid-aaaa", warning="",
                     steps_succeeded=["user_created", "pool_joined", "seat_auto", "limit_set"])
    with patch("app.approval.provisioner.provision", return_value=fake) as prov:
        done = svc.execute_approved(req.request_id)

    assert done.status == EXECUTED
    assert done.result["user_id"] == "test-uid-aaaa"
    # 申请里的上限透传给开通流程；没有 tier 参数
    kwargs = prov.call_args.kwargs
    assert kwargs["usage_limit"] == 800 and "tier" not in kwargs
    assert kwargs["group_name"] == "team-a"
    # 映射已写入，UserId 为锚点，首账号为 primary
    m = svc.mapping.get("test-uid-aaaa")
    assert m is not None
    assert m.feishu_open_id == "ou_li"
    assert m.account_role == PRIMARY
    assert m.kiro_username == "zhangsan"
    assert m.usage_limit == 800


def test_second_apply_blocked_before_provisioning(stores):
    """每人一个账号：已有账号的人再有申请被通过，开通前就失败，不调 provision。"""
    svc = stores
    r1 = _apply_req(svc, username="zhangsan")
    svc.claim_approve(r1.request_id, "ou_admin")
    with patch("app.approval.provisioner.provision",
               return_value=MagicMock(success=True, user_id="u1", warning="", steps_succeeded=[])):
        svc.execute_approved(r1.request_id)
    r2 = _apply_req(svc, username="zhangsan-new1", email="l2@x.com")
    svc.claim_approve(r2.request_id, "ou_admin")
    with patch("app.approval.provisioner.provision") as prov:
        done = svc.execute_approved(r2.request_id)
    prov.assert_not_called()
    assert done.status == FAILED and "每人只能有一个账号" in done.result["error"]
    assert svc.mapping.get("u1").account_role == PRIMARY


def test_execute_apply_failure_no_mapping(stores):
    """开通失败 → status=failed，不写映射。"""
    svc = stores
    req = _apply_req(svc)
    svc.claim_approve(req.request_id, "ou_admin")
    fake = MagicMock(success=False, user_id="", error="组不存在", error_step="add_to_group")
    with patch("app.approval.provisioner.provision", return_value=fake):
        done = svc.execute_approved(req.request_id)
    assert done.status == FAILED
    assert "组不存在" in done.result["error"]
    # 无任何映射写入
    assert svc.mapping.all_usernames() == set()


def test_execute_apply_awaiting_seat_keeps_warning(stores):
    """预付池没有空余席位：开通成功但带 warning，结果里保留给通知卡片用。"""
    svc = stores
    req = _apply_req(svc)
    svc.claim_approve(req.request_id, "ou_admin")
    fake = MagicMock(success=True, user_id="u9", warning="没有空余席位",
                     steps_succeeded=["pool_joined", "awaiting_seat"])
    with patch("app.approval.provisioner.provision", return_value=fake):
        done = svc.execute_approved(req.request_id)
    assert done.status == EXECUTED
    assert done.result["warning"] == "没有空余席位"


def test_apply_without_limit_passes_none(stores):
    svc = stores
    req = _apply_req(svc, usage_limit=None)
    svc.claim_approve(req.request_id, "ou_admin")
    fake = MagicMock(success=True, user_id="u3", warning="", steps_succeeded=[])
    with patch("app.approval.provisioner.provision", return_value=fake) as prov:
        svc.execute_approved(req.request_id)
    assert prov.call_args.kwargs["usage_limit"] is None
    assert svc.mapping.get("u3").usage_limit is None


def test_execute_limit_change_sets_limit_and_snapshot(stores):
    """调整上限通过 → SetUsageLimit(USER) → 映射快照同步。"""
    svc = stores
    from app.mapping_store import AccountMapping
    svc.mapping.put(AccountMapping(kiro_user_id="u1", feishu_open_id="ou_li",
                                   kiro_username="zhangsan", usage_limit=500, account_role=PRIMARY))
    req = svc.requests.create(Request(
        user_open_id="ou_li", user_name="张三", type=LIMIT_CHANGE,
        kiro_user_id="u1", payload={"username": "zhangsan", "requested_limit": 2000,
                                    "current_limit": 500}))
    svc.claim_approve(req.request_id, "ou_admin")
    with patch("app.approval.provisioner.set_user_limit",
               return_value=MagicMock(success=True)) as setl:
        done = svc.execute_approved(req.request_id)
    assert done.status == EXECUTED
    setl.assert_called_once_with("u1", 2000)
    assert svc.mapping.get("u1").usage_limit == 2000


def test_execute_limit_change_failure_marks_failed(stores):
    svc = stores
    req = svc.requests.create(Request(
        user_open_id="ou_li", user_name="张三", type=LIMIT_CHANGE,
        kiro_user_id="u1", payload={"username": "zhangsan", "requested_limit": 99999}))
    svc.claim_approve(req.request_id, "ou_admin")
    with patch("app.approval.provisioner.set_user_limit",
               return_value=MagicMock(success=False, error="超过了积分池当前的 credits 总量")):
        done = svc.execute_approved(req.request_id)
    assert done.status == FAILED
    assert "credits 总量" in done.result["error"]


# ---- #1 分组校验：执行前再校验一次，组不存在不建用户 ----

def test_exec_apply_missing_group_fails_without_creating_user(stores):
    svc = stores
    req = _apply_req(svc, group="no-such-group")
    svc.claim_approve(req.request_id, "ou_admin")
    with patch("app.approval.provisioner.group_exists", return_value=False), \
         patch("app.approval.provisioner.provision") as prov:
        done = svc.execute_approved(req.request_id)
    prov.assert_not_called()
    assert done.status == FAILED and done.result["error_step"] == "validate_group"
    assert "no-such-group" in done.result["error"] and "没有创建用户" in done.result["error"]


def test_exec_apply_group_check_error_fails_closed(stores):
    svc = stores
    req = _apply_req(svc)
    svc.claim_approve(req.request_id, "ou_admin")
    with patch("app.approval.provisioner.group_exists", side_effect=RuntimeError("throttled")), \
         patch("app.approval.provisioner.provision") as prov:
        done = svc.execute_approved(req.request_id)
    prov.assert_not_called()
    assert done.status == FAILED and "throttled" in done.result["error"]


# ---- #2 失败重试 ----

def _failed_apply(svc, **payload):
    req = _apply_req(svc, **payload)
    svc.claim_approve(req.request_id, "ou_admin")
    svc.requests.update_fields(req.request_id, status=FAILED,
                               result={"error": "x", "error_step": "add_to_group"})
    return req


def test_claim_retry_failed_apply_resumes_with_adopt_and_audits(stores):
    svc = stores
    req = _failed_apply(svc)
    svc.claim_retry(req.request_id, "ou_admin", "Admin")
    assert svc.requests.get(req.request_id).status == APPROVED
    audit = [r for r in svc.requests.list_by_status() if r.type == "retry"]
    assert len(audit) == 1
    assert audit[0].payload["target_request_id"] == req.request_id
    assert audit[0].payload["from_status"] == FAILED and audit[0].user_open_id == "ou_admin"

    fake = MagicMock(success=True, user_id="u-r", warning="", steps_succeeded=["user_exists"])
    with patch("app.approval.provisioner.provision", return_value=fake) as prov:
        done = svc.execute_approved(req.request_id, resume=True)
    assert done.status == EXECUTED
    assert prov.call_args.kwargs["adopt_existing"] is True
    assert svc.mapping.get("u-r").feishu_open_id == "ou_li"


def test_first_execution_does_not_adopt(stores):
    svc = stores
    req = _apply_req(svc)
    svc.claim_approve(req.request_id, "ou_admin")
    fake = MagicMock(success=True, user_id="u1", warning="", steps_succeeded=[])
    with patch("app.approval.provisioner.provision", return_value=fake) as prov:
        svc.execute_approved(req.request_id)
    assert prov.call_args.kwargs["adopt_existing"] is False


def test_claim_retry_double_click_only_one_wins(stores):
    from app.approval import RetryRefused
    svc = stores
    req = _failed_apply(svc)
    svc.claim_retry(req.request_id, "ou_admin", "Admin")
    with pytest.raises(RetryRefused) as e:
        svc.claim_retry(req.request_id, "ou_admin2", "Admin2")
    assert e.value.status_code == 409
    assert len([r for r in svc.requests.list_by_status() if r.type == "retry"]) == 1


def test_claim_retry_refuses_other_states_and_types(stores):
    from app.approval import RetryRefused
    svc = stores
    pending = _apply_req(svc)
    with pytest.raises(RetryRefused) as e:
        svc.claim_retry(pending.request_id, "ou_admin", "A")
    assert e.value.status_code == 409
    audit = svc.requests.create(Request(user_open_id="ou_admin", type="recycle", status=FAILED))
    with pytest.raises(RetryRefused) as e:
        svc.claim_retry(audit.request_id, "ou_admin", "A")
    assert e.value.status_code == 400
    with pytest.raises(RetryRefused) as e:
        svc.claim_retry("nope", "ou_admin", "A")
    assert e.value.status_code == 404


def test_claim_retry_stuck_approved_only_after_stale(stores):
    """卡在 approved：刚通过的不能重试（可能还在执行），超过 STALE 秒才能抢。"""
    import time as _t
    from app.approval import STALE_APPROVED_SECONDS, RetryRefused
    svc = stores
    req = _apply_req(svc)
    svc.claim_approve(req.request_id, "ou_admin")
    with pytest.raises(RetryRefused) as e:
        svc.claim_retry(req.request_id, "ou_admin", "A")
    assert e.value.status_code == 409 and "正在执行" in e.value.message
    svc.requests.update_fields(req.request_id,
                               exec_started_at=int(_t.time()) - STALE_APPROVED_SECONDS - 1)
    svc.claim_retry(req.request_id, "ou_admin", "A")
    # 抢到后 exec_started_at 刷新，马上再点又是 409
    with pytest.raises(RetryRefused):
        svc.claim_retry(req.request_id, "ou_admin", "A")


def test_resume_with_mapping_already_written_marks_executed(stores):
    """上一次执行已写映射、没来得及标 executed：重试直接标 executed，不再开通。"""
    from app.mapping_store import AccountMapping
    svc = stores
    req = _failed_apply(svc, email="L@X.com")
    svc.mapping.put(AccountMapping(kiro_user_id="u-old", feishu_open_id="ou_li",
                                   kiro_username="zhangsan", kiro_email="l@x.com"))
    svc.claim_retry(req.request_id, "ou_admin", "A")
    with patch("app.approval.provisioner.provision") as prov:
        done = svc.execute_approved(req.request_id, resume=True)
    prov.assert_not_called()
    assert done.status == EXECUTED and done.result["user_id"] == "u-old"


def test_retry_failed_limit_change(stores):
    svc = stores
    req = svc.requests.create(Request(
        user_open_id="ou_li", user_name="张三", type=LIMIT_CHANGE, status=FAILED,
        kiro_user_id="u1", payload={"username": "zhangsan", "requested_limit": 300}))
    svc.claim_retry(req.request_id, "ou_admin", "A")
    with patch("app.approval.provisioner.set_user_limit",
               return_value=MagicMock(success=True)) as setl:
        done = svc.execute_approved(req.request_id, resume=True)
    assert done.status == EXECUTED
    setl.assert_called_once_with("u1", 300)


# ---- #3 启动时恢复卡住的申请 ----

def _approved_at(svc, ts, username, legacy=False):
    req = svc.requests.create(Request(  # 每条用不同申请人：每人一个账号
        user_open_id=f"ou_{username}", user_name=username, type=APPLY,
        payload={"username": username, "email": f"{username}@x.com", "group": "team-a"}))
    fields = {"status": APPROVED, "reviewed_at": ts, "reviewer_open_id": "ou_admin"}
    if not legacy:
        fields["exec_started_at"] = ts
    svc.requests.update_fields(req.request_id, **fields)
    if legacy:  # 旧代码通过的记录没有 exec_started_at 字段
        svc.requests._table.update_item(Key={"request_id": req.request_id},
                                        UpdateExpression="REMOVE exec_started_at")
    return req


def test_recover_stuck_respects_window_and_staleness(stores, monkeypatch):
    import time as _t
    monkeypatch.setattr(settings, "recover_approved_within_hours", 24)
    svc = stores
    now = int(_t.time())
    old = _approved_at(svc, now - 30 * 3600, "old-one")          # 超出 24 小时窗口
    stuck = _approved_at(svc, now - 600, "stuck-one")             # 卡住 10 分钟
    legacy = _approved_at(svc, now - 3600, "legacy-one", legacy=True)  # 旧记录，没有 exec_started_at
    fresh = _approved_at(svc, now - 5, "fresh-one")               # 刚通过，可能还在执行
    fake = MagicMock(success=True, user_id="", warning="", steps_succeeded=[])

    def prov(**kw):
        fake.user_id = f"uid-{kw['username']}"
        return fake

    with patch("app.approval.provisioner.provision", side_effect=prov) as p, \
         patch("app.approval.feishu.update_card"), patch("app.approval.feishu.send_card"):
        ids = svc.recover_stuck()
    assert set(ids) == {stuck.request_id, legacy.request_id}
    assert all(c.kwargs["adopt_existing"] is True for c in p.call_args_list)
    assert svc.requests.get(stuck.request_id).status == EXECUTED
    assert svc.requests.get(legacy.request_id).status == EXECUTED
    assert svc.requests.get(old.request_id).status == APPROVED
    assert svc.requests.get(fresh.request_id).status == APPROVED
    audit = [r for r in svc.requests.list_by_status() if r.type == "retry"]
    assert {a.payload["target_request_id"] for a in audit} == set(ids)
    assert all(a.user_open_id == "system" for a in audit)

    # 幂等：再扫一次不会重复执行
    with patch("app.approval.provisioner.provision") as p2:
        assert svc.recover_stuck() == []
    p2.assert_not_called()


def test_recover_stuck_disabled_when_hours_zero(stores, monkeypatch):
    import time as _t
    monkeypatch.setattr(settings, "recover_approved_within_hours", 0)
    svc = stores
    req = _approved_at(svc, int(_t.time()) - 600, "stuck-one")
    with patch("app.approval.provisioner.provision") as p:
        assert svc.recover_stuck() == []
    p.assert_not_called()
    assert svc.requests.get(req.request_id).status == APPROVED
