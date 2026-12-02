"""飞书卡片回调测试：回调路径不碰 AWS、立刻返回；后台线程负责抢占 / 执行 / 刷卡片。"""
import os
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app import feishu_ws as W  # noqa: E402
from app.config import settings  # noqa: E402

ADMIN = "ou_admin"


@pytest.fixture(autouse=True)
def _admin(monkeypatch):
    monkeypatch.setattr(settings, "admin_open_ids", ADMIN)


def _event(open_id, action="approve", request_id="r1"):
    return SimpleNamespace(event=SimpleNamespace(
        operator=SimpleNamespace(open_id=open_id),
        action=SimpleNamespace(value={"action": action, "request_id": request_id})))


def test_callback_returns_immediately_without_aws():
    started = []
    fake_thread = lambda target, args, daemon: SimpleNamespace(start=lambda: started.append((target, args)))
    with patch("app.feishu_ws.ApprovalService", side_effect=AssertionError("回调路径不应访问 AWS")), \
         patch("app.feishu_ws.threading.Thread", side_effect=fake_thread):
        resp = W.handle_card_action(_event(ADMIN))
    assert resp.toast.type == "info" and "已受理" in resp.toast.content
    assert len(started) == 1 and started[0][0] is W._process_card_action
    assert started[0][1][:5] == ("approve", "r1", ADMIN, "", "")


def test_callback_passes_card_token_and_message_id():
    started = []
    fake_thread = lambda target, args, daemon: SimpleNamespace(start=lambda: started.append(args))
    ev = _event(ADMIN)
    ev.event.token = "c-tok"
    ev.event.context = SimpleNamespace(open_message_id="m1")
    with patch("app.feishu_ws.threading.Thread", side_effect=fake_thread):
        W.handle_card_action(ev)
    assert started[0][:5] == ("approve", "r1", ADMIN, "c-tok", "m1")


def test_callback_rejects_non_admin_and_unknown_action():
    with patch("app.feishu_ws.threading.Thread") as th:
        assert W.handle_card_action(_event("ou_x")).toast.type == "error"
        assert W.handle_card_action(_event(ADMIN, action="drop")).toast.content == "未知操作"
    th.assert_not_called()


def _req(status="pending"):
    return SimpleNamespace(type="apply", user_name="张三", payload={"username": "zs"},
                           status=status, notify_message_ids=["m1", "m2"], user_open_id="ou_u")


def test_process_approve_claims_marks_processing_and_executes():
    svc = MagicMock()
    svc.requests.get.return_value = _req()
    svc.claim_approve.return_value = True
    with patch("app.feishu_ws.ApprovalService", return_value=svc), \
         patch("app.feishu.update_card") as upd, \
         patch("app.feishu_ws._run_execution") as run:
        W._process_card_action("approve", "r1", ADMIN)
    svc.claim_approve.assert_called_once_with("r1", ADMIN)
    assert upd.call_count == 2  # 两张审批卡片都刷成「处理中」
    run.assert_called_once_with("r1", ADMIN, card_token="", acted_mid="")


def test_process_already_handled_refreshes_cards_only():
    svc = MagicMock()
    svc.requests.get.return_value = _req(status="executed")
    with patch("app.feishu_ws.ApprovalService", return_value=svc), \
         patch("app.feishu.update_card") as upd, \
         patch("app.feishu_ws._run_execution") as run:
        W._process_card_action("approve", "r1", ADMIN)
    svc.claim_approve.assert_not_called()
    run.assert_not_called()
    assert upd.call_count == 2


def test_process_reject_claims_and_notifies():
    svc = MagicMock()
    svc.requests.get.return_value = _req()
    svc.claim_reject.return_value = True
    with patch("app.feishu_ws.ApprovalService", return_value=svc):
        W._process_card_action("reject", "r1", ADMIN)
    svc.claim_reject.assert_called_once_with("r1", ADMIN)
    svc.notify_after_execution.assert_called_once()


def test_process_lost_race_does_nothing():
    svc = MagicMock()
    svc.requests.get.return_value = _req()
    svc.claim_approve.return_value = False
    with patch("app.feishu_ws.ApprovalService", return_value=svc), \
         patch("app.feishu_ws._run_execution") as run:
        W._process_card_action("approve", "r1", ADMIN)
    run.assert_not_called()


def test_clicked_card_uses_delay_update_others_use_patch(monkeypatch):
    """管理员点过的卡片（m1）走延时更新，其他管理员的卡片（m2）走 PATCH；通过 = 处理中 + 终态两次。"""
    monkeypatch.setattr(W, "_DELAY_UPDATE_AFTER", 0)
    from app.approval import ApprovalService
    svc = MagicMock()
    svc.requests.get.return_value = _req()
    svc.claim_approve.return_value = True
    executed = _req(status="executed")
    executed.result = {"user_id": "u1", "warning": ""}
    executed.payload = {"username": "zs"}
    executed.request_id = "r1"
    svc.execute_approved.return_value = executed
    svc.notify_after_execution.side_effect = (
        lambda req, name, **kw: ApprovalService.notify_after_execution(svc, req, name, **kw))
    with patch("app.feishu_ws.ApprovalService", return_value=svc), \
         patch("app.feishu.delay_update_card", return_value=True) as delay, \
         patch("app.feishu.update_card") as upd, \
         patch("app.feishu.send_card") as send:
        W._process_card_action("approve", "r1", ADMIN, "c-tok", "m1", 0.0)
    assert delay.call_count == 2                       # 处理中 + 终态，token 正好用满 2 次
    assert all(c.args[0] == "c-tok" for c in delay.call_args_list)
    assert [c.args[0] for c in upd.call_args_list] == ["m2", "m2"]
    send.assert_called_once()                          # 通知申请人


def test_delay_update_failure_falls_back_to_patch(monkeypatch):
    monkeypatch.setattr(W, "_DELAY_UPDATE_AFTER", 0)
    svc = MagicMock()
    svc.requests.get.return_value = _req(status="executed")
    with patch("app.feishu_ws.ApprovalService", return_value=svc), \
         patch("app.feishu.delay_update_card", return_value=False) as delay, \
         patch("app.feishu.update_card") as upd:
        W._process_card_action("approve", "r1", ADMIN, "c-tok", "m1", 0.0)
    delay.assert_called_once()
    assert sorted(c.args[0] for c in upd.call_args_list) == ["m1", "m2"]


def test_waits_until_callback_response_sent_before_using_token(monkeypatch):
    slept = []
    monkeypatch.setattr(W.time, "sleep", lambda s: slept.append(s))
    monkeypatch.setattr(W.time, "time", lambda: 100.2)
    svc = MagicMock()
    svc.requests.get.return_value = _req(status="executed")
    with patch("app.feishu_ws.ApprovalService", return_value=svc), \
         patch("app.feishu.delay_update_card", return_value=True), \
         patch("app.feishu.update_card"):
        W._process_card_action("approve", "r1", ADMIN, "c-tok", "m1", 100.0)
    assert slept and abs(slept[0] - 0.8) < 1e-6


def test_all_cards_are_shared():
    from app import cards
    built = [
        cards.build_approval_card("r1", "apply", "张三", {}),
        cards.build_processing_card("apply", "张三", {}, "a"),
        cards.build_final_card("apply", "张三", {}, "a", approved=True),
        cards.build_user_result_card("apply", {}, success=True),
    ]
    assert all(c["config"].get("update_multi") is True for c in built)
