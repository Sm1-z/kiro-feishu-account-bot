# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""申请/审批记录存储（DynamoDB）。

与映射表分离的第二张表 kiro-account-requests。requests 表天然是审计日志
（谁申请、谁审批、何时、结果），见设计 04 A4。

状态机（设计 02 安全基线「审批防重」）：
    pending → approved → executed / failed
    pending → rejected
状态先于 AWS 执行落库（防多管理员重复点击触发重复开通）。

字段：
    request_id    (PK)   uuid
    user_open_id         申请人飞书 open_id
    user_name            申请人飞书姓名（快照）
    type                 apply / limit_change / limit_set / deactivate / recycle / reactivate / seat_retry / retry / link / unlink
    status               pending / approved / executed / failed / rejected
    payload              申请详情（dict）
    result               执行结果（dict：user_id+steps 或 error）
    kiro_user_id         提额类申请 / 管理员动作关联的账号锚点
    reviewer_open_id     审批人
    review_comment
    notify_message_ids   飞书审批卡片 message_id 列表（审批后更新卡片用）
    created_at / reviewed_at
    exec_started_at      最近一次开始执行的时间（通过 / 重试 / 中断恢复时写入）；
                         approved 状态下据此判断执行是否卡住（旧记录没有这个字段，回退用 reviewed_at）
"""
from __future__ import annotations

import time
import uuid
from dataclasses import asdict, dataclass, field

from boto3.dynamodb.conditions import Key

from app.aws import get_session
from app.config import settings

# 状态常量
PENDING = "pending"
APPROVED = "approved"
EXECUTED = "executed"
FAILED = "failed"
REJECTED = "rejected"

# 类型常量
APPLY = "apply"                  # 员工申请开通（加入积分池）
LIMIT_CHANGE = "limit_change"    # 员工申请调整个人用量上限（审批后 SetUsageLimit）
LIMIT_SET = "limit_set"          # 管理员直接设置 / 删除上限（用户 / profile 默认；即时执行，纯审计记录）
DEACTIVATE = "deactivate"        # 管理员停用 = 移出积分池（保留 IDC 用户 / 映射；即时执行，纯审计记录）
RECYCLE = "recycle"              # 管理员回收（移出池 + 删 IDC 用户 + 删映射；即时执行，纯审计记录）
REACTIVATE = "reactivate"        # 管理员恢复 = 重新加入积分池（即时执行，纯审计记录）
SEAT_RETRY = "seat_retry"        # 管理员对「等待席位」账号重新分配席位（预付池；纯审计记录）
RETRY = "retry"                  # 重新执行失败 / 卡住的申请（管理员点重试或启动时自动恢复；纯审计记录）
LINK = "link"                    # 管理员把 IDC 账号绑定给飞书用户（存量导入 / 手工绑定；只写映射，纯审计记录）
UNLINK = "unlink"                # 管理员解除绑定（只删映射，不动 IDC 用户和积分池；纯审计记录）


def _now() -> int:
    return int(time.time())


def _new_id() -> str:
    return uuid.uuid4().hex


@dataclass
class Request:
    user_open_id: str
    type: str
    payload: dict = field(default_factory=dict)
    request_id: str = field(default_factory=_new_id)
    user_name: str = ""
    status: str = PENDING
    result: dict = field(default_factory=dict)
    kiro_user_id: str = ""
    reviewer_open_id: str = ""
    review_comment: str = ""
    notify_message_ids: list = field(default_factory=list)
    created_at: int = field(default_factory=_now)
    reviewed_at: int = 0
    exec_started_at: int = 0

    def to_item(self) -> dict:
        return {k: v for k, v in asdict(self).items() if v not in (None, "")}

    @classmethod
    def from_item(cls, item: dict) -> "Request":
        known = set(cls.__dataclass_fields__)
        data = {k: v for k, v in item.items() if k in known}
        for tk in ("created_at", "reviewed_at", "exec_started_at"):
            if tk in data and data[tk] is not None:
                data[tk] = int(data[tk])
        return cls(**data)


class RequestStore:
    def __init__(self, table_name: str | None = None):
        self.table_name = table_name or f"{settings.mapping_table_name}-requests"
        self._table = get_session().resource(
            "dynamodb", region_name=settings.aws_region
        ).Table(self.table_name)

    def create(self, req: Request) -> Request:
        self._table.put_item(Item=req.to_item())
        return req

    def get(self, request_id: str) -> Request | None:
        item = self._table.get_item(Key={"request_id": request_id}).get("Item")
        return Request.from_item(item) if item else None

    def update_fields(self, request_id: str, **fields) -> None:
        if not fields:
            return
        names = {f"#{k}": k for k in fields}
        values = {f":{k}": v for k, v in fields.items()}
        self._table.update_item(
            Key={"request_id": request_id},
            UpdateExpression="SET " + ", ".join(f"#{k} = :{k}" for k in fields),
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
        )

    def transition(self, request_id: str, from_status: str, to_status: str,
                   **extra) -> bool:
        """条件更新状态：仅当当前状态 == from_status 才置为 to_status。

        这是审批防重的关键：多管理员/飞书重试同时点"通过"，只有第一个
        （pending→approved）成功，其余因条件不满足返回 False，不会重复执行。
        """
        names = {"#status": "status"}
        values = {":to": to_status, ":from": from_status}
        set_parts = ["#status = :to"]
        for k, v in extra.items():
            names[f"#{k}"] = k
            values[f":{k}"] = v
            set_parts.append(f"#{k} = :{k}")
        try:
            self._table.update_item(
                Key={"request_id": request_id},
                UpdateExpression="SET " + ", ".join(set_parts),
                ConditionExpression="#status = :from",
                ExpressionAttributeNames=names,
                ExpressionAttributeValues=values,
            )
            return True
        except self._table.meta.client.exceptions.ConditionalCheckFailedException:
            return False

    def claim_stale_approved(self, request_id: str, older_than: int) -> bool:
        """抢占一条卡在 approved 的申请重新执行：仅当最近一次开始执行已超过 older_than 秒。

        条件更新（与 transition 同理防重）：多个实例同时恢复 / 管理员连点「重试」，只有一个成功，
        成功后 exec_started_at 刷成现在，其余的因条件不满足返回 False。
        旧记录没有 exec_started_at，回退用 reviewed_at 判断。
        """
        now = _now()
        try:
            self._table.update_item(
                Key={"request_id": request_id},
                UpdateExpression="SET #es = :now",
                ConditionExpression=(
                    "#status = :ap AND ((#es > :zero AND #es < :cut) OR "
                    "((attribute_not_exists(#es) OR #es = :zero) AND #ra < :cut))"),
                ExpressionAttributeNames={"#status": "status", "#es": "exec_started_at",
                                          "#ra": "reviewed_at"},
                ExpressionAttributeValues={":ap": APPROVED, ":now": now, ":zero": 0,
                                           ":cut": now - older_than},
            )
            return True
        except self._table.meta.client.exceptions.ConditionalCheckFailedException:
            return False

    def list_by_user(self, user_open_id: str) -> list[Request]:
        """某人的申请记录（需 GSI user_open_id-index；无则降级 scan）。"""
        try:
            resp = self._table.query(
                IndexName="user_open_id-index",
                KeyConditionExpression=Key("user_open_id").eq(user_open_id),
            )
            items = resp.get("Items", [])
        except Exception:
            items = [i for i in self._scan_all() if i.get("user_open_id") == user_open_id]
        reqs = [Request.from_item(i) for i in items]
        return sorted(reqs, key=lambda r: r.created_at, reverse=True)

    def list_by_status(self, status: str | None = None) -> list[Request]:
        """全部申请，可按状态过滤（管理员审批列表）。"""
        reqs = [Request.from_item(i) for i in self._scan_all()]
        if status:
            reqs = [r for r in reqs if r.status == status]
        return sorted(reqs, key=lambda r: r.created_at, reverse=True)

    def _scan_all(self) -> list[dict]:
        items, kwargs = [], {}
        while True:
            resp = self._table.scan(**kwargs)
            items.extend(resp.get("Items", []))
            if "LastEvaluatedKey" not in resp:
                break
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
        return items