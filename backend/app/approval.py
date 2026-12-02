# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""审批执行引擎。

把「审批通过后做什么」从 WS/HTTP 入口中剥离出来，便于测试与复用。

关键设计（设计 02 安全基线）：
- 防重：先用 RequestStore.transition(pending→approved) 条件更新抢占，失败说明
  已被处理，直接返回，不重复执行。
- 异步：execute_approved() 跑 AWS 开通 / 调上限（耗时），由调用方放到后台线程，
  使飞书卡片回调能在 ~3s 内先返回。
- 锚点：开通成功后用 provision 返回的 UserId 写 DynamoDB 映射（resolver）。
- 重试 / 中断恢复：failed 或卡在 approved 的开通、调上限申请可以重新执行（claim_retry /
  recover_stuck），同样先用条件更新抢占；开通重试时同名 IDC 用户只有邮箱一致才接着做。
"""
from __future__ import annotations

import logging
import time

from app import cards, feishu, provisioner
from app.config import settings
from app.mapping_store import MappingStore
from app.request_store import (
    APPLY, APPROVED, EXECUTED, FAILED, LIMIT_CHANGE, PENDING, REJECTED, RETRY,
    Request, RequestStore,
)
from app.resolver import Resolver

logger = logging.getLogger(__name__)

# approved 状态下执行开始超过这么多秒还没结束，视为卡住（进程在执行中途退出）。
# 正常开通十几秒内完成；留足余量，避免把另一个实例正在执行的申请抢过来重复执行。
STALE_APPROVED_SECONDS = 120

RETRYABLE_TYPES = (APPLY, LIMIT_CHANGE)


class RetryRefused(Exception):
    """申请不能重试。status_code 供 HTTP 层直接用。"""

    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


class ApprovalService:
    def __init__(self, requests: RequestStore | None = None,
                 mapping: MappingStore | None = None):
        self.requests = requests or RequestStore()
        self.mapping = mapping or MappingStore()
        self.resolver = Resolver(self.mapping)

    # ---- 审批入口（防重抢占）----

    def claim_approve(self, request_id: str, reviewer_open_id: str) -> bool:
        """抢占审批权：pending→approved。返回 True=本次抢到（应继续执行）。"""
        now = int(time.time())
        return self.requests.transition(
            request_id, PENDING, APPROVED,
            reviewer_open_id=reviewer_open_id, reviewed_at=now, exec_started_at=now,
        )

    def claim_reject(self, request_id: str, reviewer_open_id: str, comment: str = "") -> bool:
        return self.requests.transition(
            request_id, PENDING, REJECTED,
            reviewer_open_id=reviewer_open_id, reviewed_at=int(time.time()),
            review_comment=comment or "",
        )

    # ---- 异步执行（已 approved 后调用，跑 AWS）----

    # ---- 重试 / 中断恢复 ----

    def claim_retry(self, request_id: str, actor_open_id: str, actor_name: str) -> Request:
        """抢占一次重试：failed→approved，或卡在 approved 超过 STALE_APPROVED_SECONDS。

        条件更新防重复点击；抢到后写一条 retry 审计记录。不能重试时抛 RetryRefused。
        抢到后调用方再用 execute_approved(request_id, resume=True) 执行。
        """
        req = self.requests.get(request_id)
        if not req:
            raise RetryRefused(404, "申请不存在")
        if req.type not in RETRYABLE_TYPES:
            raise RetryRefused(400, "只有开通申请和调整上限申请可以重试")
        if req.status == FAILED:
            ok = self.requests.transition(request_id, FAILED, APPROVED, exec_started_at=int(time.time()))
        elif req.status == APPROVED:
            ok = self.requests.claim_stale_approved(request_id, STALE_APPROVED_SECONDS)
            if not ok:
                raise RetryRefused(409, f"该申请正在执行中，{STALE_APPROVED_SECONDS // 60} 分钟内没有结果再点重试")
        else:
            raise RetryRefused(409, f"该申请状态为 {req.status}，只有失败或卡住的申请可以重试")
        if not ok:
            raise RetryRefused(409, "该申请已被重试或已处理，请刷新")
        self._audit_retry(req, actor_open_id, actor_name)
        return req

    def recover_stuck(self) -> list[str]:
        """启动时恢复卡在 approved 的申请（执行中途进程重启留下的）。返回本次恢复的 request_id。

        只看最近 RECOVER_APPROVED_WITHIN_HOURS 小时内通过的；执行开始不到 STALE_APPROVED_SECONDS 的不碰
        （可能正由另一个实例执行）。抢占与重试按钮同一个条件更新，多实例同时启动也只执行一次。
        """
        hours = settings.recover_approved_within_hours
        if hours <= 0:
            return []
        since = int(time.time()) - hours * 3600
        recovered = []
        for req in self.requests.list_by_status(APPROVED):
            if req.type not in RETRYABLE_TYPES:
                continue
            if (req.reviewed_at or req.created_at) < since:
                logger.warning("recover: 申请 %s 通过于 %s 小时之前，超出自动恢复窗口，需管理员手动重试",
                               req.request_id, hours)
                continue
            if not self.requests.claim_stale_approved(req.request_id, STALE_APPROVED_SECONDS):
                continue
            self._audit_retry(req, "system", "系统自动恢复")
            logger.info("recover: 重新执行卡住的申请 %s（%s %s）", req.request_id, req.type,
                        req.payload.get("username", ""))
            try:
                done = self.execute_approved(req.request_id, resume=True)
                if done:
                    self.notify_after_execution(done, "系统自动恢复")
            except Exception:  # noqa: BLE001 - 一条失败不影响其余
                logger.exception("recover: 申请 %s 恢复执行异常", req.request_id)
            recovered.append(req.request_id)
        return recovered

    def _audit_retry(self, req: Request, actor_open_id: str, actor_name: str) -> None:
        try:
            self.requests.create(Request(
                user_open_id=actor_open_id, user_name=actor_name, type=RETRY, status=EXECUTED,
                reviewer_open_id=actor_open_id, kiro_user_id=req.kiro_user_id,
                payload={"target_request_id": req.request_id, "target_type": req.type,
                         "from_status": req.status, "username": req.payload.get("username", ""),
                         "applicant": req.user_name},
                result={"ok": True},
            ))
        except Exception:  # noqa: BLE001 - 审计失败不阻断重试
            logger.exception("retry 审计记录写入失败: %s", req.request_id)

    # ---- 异步执行（已 approved 后调用，跑 AWS）----

    def execute_approved(self, request_id: str, resume: bool = False) -> Request | None:
        """执行已通过的申请。耗时，调用方应放后台线程。

        resume=True：重试或中断恢复。开通时允许接着上一次建到一半的 IDC 用户往下做（邮箱必须一致）。
        """
        req = self.requests.get(request_id)
        if not req or req.status != APPROVED:
            logger.warning("execute_approved: 申请 %s 不存在或非 approved", request_id)
            return req

        if req.type == APPLY:
            self._exec_apply(req, resume)
        elif req.type == LIMIT_CHANGE:
            self._exec_limit_change(req)

        return self.requests.get(request_id)

    def _fail(self, req: Request, error: str, step: str) -> None:
        self.requests.update_fields(req.request_id, status=FAILED,
                                    result={"error": error, "error_step": step})

    def _exec_apply(self, req: Request, resume: bool = False) -> None:
        p = req.payload
        existing = self.mapping.list_by_feishu(req.user_open_id)
        if existing:
            acct = existing[0]
            if resume and acct.kiro_username == p["username"] \
                    and (acct.kiro_email or "").lower() == p["email"].lower():
                # 上一次执行已开通并写了映射，只是没来得及把申请标成 executed
                self.requests.update_fields(req.request_id, status=EXECUTED, result={
                    "user_id": acct.kiro_user_id, "steps": ["mapping_exists"], "warning": ""})
                return
            # 每人一个账号：两条申请同时被通过时，第二条在开通前拦下，不留孤儿 IDC 用户
            self._fail(req, f"该飞书用户已有 Kiro 账号（{acct.kiro_username}），每人只能有一个账号，本次未开通",
                       "validate")
            return
        group = p.get("group") or settings.kiro_group_name
        # 组不存在时 create_user 之后的加组才会失败，留下没加组的孤儿用户，所以先校验
        try:
            group_ok = provisioner.group_exists(group)
        except Exception as exc:  # noqa: BLE001
            self._fail(req, f"校验分组 '{group}' 失败（{exc}），没有创建用户，可稍后点重试", "validate_group")
            return
        if not group_ok:
            self._fail(req, f"分组 '{group}' 在 IAM Identity Center 中不存在，没有创建用户。"
                            "可以先在「分组管理」建这个组再点重试，或让申请人选择现有分组重新提交申请",
                       "validate_group")
            return
        group = p.get("group") or settings.kiro_group_name
        if not settings.group_allowed(group):  # 白名单在提交后被收紧，或申请绕过了提交校验
            self.requests.update_fields(req.request_id, status=FAILED, result={
                "error": f"分组 '{group}' 不在白名单 ALLOWED_GROUPS 里，本次未开通（没有创建用户）。"
                         "确实需要这个组的话，先把它加进 ALLOWED_GROUPS 并重启服务，再让申请人重新申请",
                "error_step": "validate_allowlist"})
            return
        result = provisioner.provision(
            username=p["username"], email=p["email"],
            given_name=p.get("given_name", ""), family_name=p.get("family_name", ""),
            group_name=group,
            usage_limit=p.get("usage_limit"),
            adopt_existing=resume,
        )
        if result.success:
            # 写映射：UserId 锚点 + 主/副自动判定
            self.resolver.record_new_account(
                kiro_user_id=result.user_id,
                feishu_open_id=req.user_open_id,
                feishu_name=req.user_name,
                kiro_username=p["username"],
                kiro_email=p["email"],
                usage_limit=p.get("usage_limit"),
                team=p.get("group", ""),
                approved_by=req.reviewer_open_id,
            )
            self.requests.update_fields(
                req.request_id, status=EXECUTED,
                result={"user_id": result.user_id, "steps": result.steps_succeeded,
                        "warning": result.warning},
            )
        else:
            self.requests.update_fields(
                req.request_id, status=FAILED,
                result={"error": result.error, "error_step": result.error_step},
            )

    def _exec_limit_change(self, req: Request) -> None:
        p = req.payload
        limit = p["requested_limit"]
        result = provisioner.set_user_limit(req.kiro_user_id, limit)
        if result.success:
            try:
                self.mapping.update_fields(req.kiro_user_id, usage_limit=limit)
            except Exception:  # noqa: BLE001 - 快照失败不影响已生效的上限
                logger.warning("limit_change: mapping snapshot update failed")
            self.requests.update_fields(
                req.request_id, status=EXECUTED, result={"new_limit": limit})
        else:
            self.requests.update_fields(
                req.request_id, status=FAILED, result={"error": result.error})

    # ---- 通知（卡片更新 + 通知申请人）----

    def notify_after_execution(self, req: Request, reviewer_name: str,
                               card_token: str = "", acted_mid: str = "") -> None:
        """执行后更新审批卡片 + 通知申请人。失败不影响主流程。

        card_token / acted_mid：来自飞书卡片回调，管理员点过的那张卡片要用延时更新才能刷新。
        """
        ok = req.status == EXECUTED
        res = req.result or {}
        if ok:
            detail = res.get("warning", "")
            reason = ""
        elif req.status == REJECTED:  # 拒绝：原因是审批人填的理由（选填），不是执行错误
            reason = req.review_comment or ""
            detail = f"拒绝理由：{reason}" if reason else ""
        else:
            detail = reason = res.get("error", "执行失败")
        try:
            final = cards.build_final_card(req.type, req.user_name, req.payload,
                                           reviewer_name, approved=ok, detail=detail)
            feishu.refresh_cards(req.notify_message_ids, final,
                                 card_token=card_token, acted_mid=acted_mid)
        except Exception:
            logger.exception("更新审批卡片失败: %s", req.request_id)
        try:
            user_card = cards.build_user_result_card(
                req.type, req.payload, success=ok,
                sign_in_url=settings.kiro_sign_in_url, reason=reason,
                warning=(req.result or {}).get("warning", "") if ok else "")
            feishu.send_card(req.user_open_id, user_card)
        except Exception:
            logger.exception("通知申请人失败: %s", req.request_id)