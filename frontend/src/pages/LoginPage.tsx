// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0

import { Alert, Button, Card, Typography } from 'antd'

const { Title, Paragraph } = Typography

// 飞书回调失败时后端 302 回到 /login?error=…
const LOGIN_ERRORS: Record<string, string> = {
  state_expired: '登录已超时或已失效（超过 10 分钟），请重新点击飞书登录',
  oauth_failed: '飞书登录失败，没有拿到用户信息，请重新点击飞书登录；多次失败请联系管理员',
}

export default function LoginPage() {
  const err = new URLSearchParams(window.location.search).get('error') || ''
  return (
    <div style={{ display: 'flex', justifyContent: 'center', alignItems: 'center', minHeight: '100vh', background: '#f0f2f5' }}>
      <Card style={{ width: 420, textAlign: 'center' }}>
        <Title level={3}>Kiro 账号管理平台</Title>
        <Paragraph type="secondary">使用飞书账号登录，自助申请与管理 Kiro 账号</Paragraph>
        {err && (
          <Alert type="warning" showIcon style={{ marginBottom: 16, textAlign: 'left' }} data-testid="login-error"
            message={LOGIN_ERRORS[err] || '登录失败，请重新点击飞书登录'} />
        )}
        <Button type="primary" size="large" block href="/api/auth/feishu/login">
          飞书登录
        </Button>
      </Card>
    </div>
  )
}
