# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""配置层。

安全基线（v2 设计 04-improvements D1/D2）：
- **不读 AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY**。boto3 一律走默认凭证链，
  在 ECS/EKS/EC2 上自动解析为 Task Role / IRSA / Instance Profile。
- 仅暴露资源标识（region / identity_store_id / sso_instance_arn）等非密配置。

凭证从环境变量注入是反模式：见设计文档「安全基线」。本模块刻意不提供任何
读取长期密钥的入口。
"""
from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    # ---- AWS（仅资源标识，无凭证）----
    aws_region: str = Field(default="us-east-1")
    identity_store_id: str = Field(default="")  # 空则运行时用 sso-admin:ListInstances 解析
    sso_instance_arn: str = Field(default="")
    kiro_sign_in_url: str = Field(default="")
    kiro_group_name: str = Field(default="Q")
    # 可申请的 IdC 组白名单（组显示名，逗号分隔，区分大小写）。留空 = 不限制，下拉列出全部 IdC 组。
    # 只约束员工申请（下拉、提交、审批执行）；管理员新建分组、手工绑定、存量导入不受影响。
    allowed_groups: str = Field(default="")

    # ---- Kiro 积分池（credit pool）----
    # 均可留空：运行时自动解析（account_id 用 STS，pool_arn 用 ListProfiles 的 creditPools）
    kiro_account_id: str = Field(default="")
    kiro_pool_arn: str = Field(default="")
    # Kiro 控制台 Credit sharing 页面地址（买席位 / 买 credits 只能在控制台完成，前端放跳转链接；空则只显示文字提示）
    kiro_console_url: str = Field(default="")

    # ---- DynamoDB 映射表 ----
    mapping_table_name: str = Field(default="kiro-account-mapping")
    mapping_gsi_name: str = Field(default="feishu_open_id-index")

    # ---- Kiro 用量分析（对接 Analytics Dashboard，Athena 只读）----
    # 留空则用量功能自动关闭（管理页用量列显示 —），不影响其它功能
    athena_database: str = Field(default="")
    athena_output_bucket: str = Field(default="")
    glue_table_name: str = Field(default="")  # 空则从 Glue 库自动发现首张表

    # ---- 飞书 ----
    feishu_app_id: str = Field(default="")
    feishu_app_secret: str = Field(default="")
    feishu_redirect_uri: str = Field(default="")
    admin_open_ids: str = Field(default="")  # 逗号分隔

    # 申请邮箱必须等于飞书登录邮箱（不区分大小写）。开启前要在飞书开放平台给应用开通
    # 「获取用户邮箱信息」contact:user.email:readonly（返回 email）或「获取用户受雇信息」
    # contact:user.employee:readonly（返回 enterprise_email），否则登录拿不到邮箱、无法申请
    require_feishu_email_match: bool = Field(default=False)

    # ---- 开通可靠性 ----
    # 服务启动时自动恢复「已通过但没执行完」的申请（执行中途进程重启留下的），
    # 只恢复最近 N 小时内通过的；0 = 不自动恢复（管理员仍可在后台点「重试」）
    recover_approved_within_hours: int = Field(default=24, ge=0)

    # ---- Web ----
    jwt_secret: str = Field(default="")
    frontend_url: str = Field(default="http://localhost:5173")

    def admin_id_set(self) -> set[str]:
        return {s.strip() for s in self.admin_open_ids.split(",") if s.strip()}

    def allowed_group_set(self) -> set[str]:
        return {s.strip() for s in self.allowed_groups.split(",") if s.strip()}

    def group_allowed(self, group: str) -> bool:
        """组是否可申请。白名单为空时不限制，一律 True。空组名按默认组 KIRO_GROUP_NAME 判断。"""
        allowed = self.allowed_group_set()
        return not allowed or (group or self.kiro_group_name) in allowed

    def group_allowlist_flag(self, group: str) -> bool | None:
        """给界面用：白名单为空返回 None（不判断），否则返回是否在白名单里。"""
        return self.group_allowed(group) if self.allowed_group_set() else None


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()