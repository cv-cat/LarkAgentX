import { CheckCircle2, FlaskConical, Loader2, RefreshCw } from 'lucide-react'
import { useEffect, useState } from 'react'
import { type UserOpenApiProbeResult, type UserOpenApiStatus, api, enc } from '../api'
import { Button, Card, Field, Input, SwitchRow, Tag, attempt, toast } from '../ui'

export function UserOpenApiSection({ accountId }: { accountId: string }) {
  const base = `/accounts/${enc(accountId)}/user-open-api`
  const [status, setStatus] = useState<UserOpenApiStatus | null>(null)
  const [enabled, setEnabled] = useState(false)
  const [domain, setDomain] = useState('feishu')
  const [appId, setAppId] = useState('')
  const [appSecret, setAppSecret] = useState('')
  const [uat, setUat] = useState('')
  const [refreshToken, setRefreshToken] = useState('')
  const [callbackListener, setCallbackListener] = useState(false)
  const [oauthRedirectUri, setOauthRedirectUri] = useState('')
  const [saving, setSaving] = useState(false)
  const [probing, setProbing] = useState(false)
  const [probeCleanup, setProbeCleanup] = useState(true)
  const [probeResult, setProbeResult] = useState<UserOpenApiProbeResult | null>(null)

  const load = async () => {
    const v = await api<UserOpenApiStatus>('GET', `${base}/status`)
    setStatus(v)
    setEnabled(v.enabled)
    setDomain(v.domain || 'feishu')
    setCallbackListener(v.callback_listener.enabled)
    setOauthRedirectUri(v.oauth_redirect_uri || '')
  }

  useEffect(() => {
    setProbeResult(null)
    void attempt(load)
  }, [accountId])

  const save = (extra?: Record<string, unknown>) =>
    attempt(async () => {
      setSaving(true)
      try {
        // 严格只更新用户态 OpenAPI 自身配置，绝不联动修改替身卡片开关
        const body: Record<string, unknown> = {
          enabled,
          domain: domain.trim() || 'feishu',
          callback_listener_enabled: callbackListener,
          oauth_redirect_uri: oauthRedirectUri.trim(),
        }
        if (appId.trim()) body.app_id = appId.trim()
        if (appSecret.trim()) body.app_secret = appSecret.trim()
        if (uat.trim()) body.user_access_token = uat.trim()
        if (refreshToken.trim()) body.refresh_token = refreshToken.trim()
        if (extra) Object.assign(body, extra)
        const next = await api<UserOpenApiStatus>('PUT', `${base}/config`, body)
        setStatus(next)
        setEnabled(next.enabled)
        setDomain(next.domain)
        setCallbackListener(next.callback_listener.enabled)
        setOauthRedirectUri(next.oauth_redirect_uri || '')
        setAppId('')
        setAppSecret('')
        setUat('')
        setRefreshToken('')
        toast(next.enabled ? '用户态 OpenAPI 配置已保存' : '用户态 OpenAPI 已关闭')
      } finally {
        setSaving(false)
      }
    })

  const runSelfProbe = () =>
    attempt(async () => {
      setProbing(true)
      try {
        const res = await api<UserOpenApiProbeResult>('POST', `${base}/probe`, {
          probes: ['self_card'],
          cleanup: probeCleanup,
        })
        setProbeResult(res)
        toast(res.ok ? 'self_card 自检探针通过' : `探针状态：${res.status}`, !res.ok)
      } finally {
        setProbing(false)
      }
    })

  const creds = status?.credentials
  const badgeText = !status ? '加载中' : status.ready ? '已就绪' : status.enabled ? '已开启（缺少凭据）' : '默认关闭'

  return (
    <Card className="flex flex-col gap-4 p-5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <Tag>{badgeText}</Tag>
          {status?.source && status.source !== 'none' && <Tag>来源: {status.source}</Tag>}
          {status?.callback_listener.connected && <Tag>WS 回调已连接</Tag>}
        </div>
        <Button size="sm" variant="ghost" onClick={() => void attempt(load)}>
          <RefreshCw className="size-3.5" />刷新状态
        </Button>
      </div>

      <div className="divide-y divide-line-1">
        <SwitchRow
          title="开启用户态 OpenAPI（send_as_user）"
          hint="默认关闭（fail-closed）。开启此开关不会自动勾选「替身飞书卡片模式」，需按需单独开启。"
          checked={enabled}
          onChange={setEnabled}
        />
        <SwitchRow
          title="开启长连接回调监听（card.action.trigger）"
          hint="需配置自建应用 App ID 与 App Secret，并在开放平台启用长连接事件订阅。"
          checked={callbackListener}
          onChange={setCallbackListener}
        />
      </div>

      <div className="grid gap-4 sm:grid-cols-2">
        <Field label="开放平台域" hint="填 feishu、lark 或服务端白名单 HTTPS 源；切域会自动清空旧域已存凭据。">
          <Input value={domain} onChange={(e) => setDomain(e.target.value)} placeholder="feishu" />
        </Field>
        <Field label="OAuth Redirect URI（可选）" hint="用于生成 OAuth 授权链接。">
          <Input value={oauthRedirectUri} onChange={(e) => setOauthRedirectUri(e.target.value)} placeholder="https://example.com/callback" />
        </Field>
      </div>

      <div className="grid gap-4 sm:grid-cols-2">
        <Field
          label="自建应用 App ID（可选）"
          hint={creds?.app_id_configured ? `已配置（${creds.app_id_masked || '****'}），留空保持不变。` : '用于 OAuth 刷新、CardKit 流式、TAT 群消息回退与回调监听。'}
        >
          <div className="flex gap-2">
            <Input value={appId} onChange={(e) => setAppId(e.target.value)} placeholder="cli_..." className="font-mono text-small" />
            {creds?.app_id_configured && (
              <Button size="sm" variant="ghost" onClick={() => void save({ app_id: '' })}>清空</Button>
            )}
          </div>
        </Field>
        <Field
          label="自建应用 App Secret（可选）"
          hint={creds?.app_secret_configured ? '已安全保存（不回传明文），留空保持不变。' : '仅本地 0600 隔离保存，绝不回传前端。'}
        >
          <div className="flex gap-2">
            <Input type="password" value={appSecret} onChange={(e) => setAppSecret(e.target.value)} placeholder="留空不修改" className="font-mono text-small" />
            {creds?.app_secret_configured && (
              <Button size="sm" variant="ghost" onClick={() => void save({ app_secret: '' })}>清空</Button>
            )}
          </div>
        </Field>
      </div>

      <div className="grid gap-4 sm:grid-cols-2">
        <Field
          label="User Access Token（UAT）"
          hint={
            creds?.user_access_token_configured
              ? `已配置（${creds.user_access_token_masked || '****'}，来源 ${creds.user_access_token_source || 'stored'}），支持最长 16,384 字符 JWT。`
              : '具备 im:message.send_as_user 权限的用户令牌（支持最长 16,384 字符）。'
          }
        >
          <div className="flex gap-2">
            <Input type="password" value={uat} onChange={(e) => setUat(e.target.value)} placeholder="u-..." className="font-mono text-small" />
            {creds?.user_access_token_configured && (
              <Button size="sm" variant="ghost" onClick={() => void save({ user_access_token: '' })}>清空</Button>
            )}
          </div>
        </Field>
        <Field
          label="OAuth Refresh Token（可选）"
          hint={creds?.refresh_token_configured ? '已配置，过期时单飞锁自动刷新。' : '配合 App ID/Secret 在 UAT 过期时自动刷新。'}
        >
          <div className="flex gap-2">
            <Input type="password" value={refreshToken} onChange={(e) => setRefreshToken(e.target.value)} placeholder="ur-..." className="font-mono text-small" />
            {creds?.refresh_token_configured && (
              <Button size="sm" variant="ghost" onClick={() => void save({ refresh_token: '' })}>清空</Button>
            )}
          </div>
        </Field>
      </div>

      {creds?.token_file && (
        <div className="rounded-sm bg-fill-1 px-3 py-2 text-caption text-fg-2">
          服务端 Token 文件（只读，仅通过环境变量 <code className="font-mono">LARKX_USER_OPENAPI_TOKEN_FILE</code> 配置）：
          <span className="ml-1 font-mono">{creds.token_file}</span>
          <span className="ml-2 text-fg-3">{creds.token_file_readable ? '可读' : '不可读'}</span>
        </div>
      )}

      {status?.group_message_lookup && (
        <div className="rounded-sm bg-fill-1 px-3 py-2 text-caption text-fg-3">
          群消息 om_ 映射状态：
          {status.group_message_lookup.last_source ? ` 最近来源 ${status.group_message_lookup.last_source.toUpperCase()}` : ' 尚无查询'}
          {status.group_message_lookup.tat_fallback_available ? ' · TAT 回退可用' : ' · 未配 App 凭据（仅 UAT）'}
          {status.group_message_lookup.uat_missing_read_scope ? ' · UAT 缺读权限(230027)' : ''}
        </div>
      )}

      {status?.last_error && (
        <p className="rounded-sm bg-danger-soft px-3 py-2 text-caption text-danger">最近错误：{status.last_error}</p>
      )}

      <div className="flex flex-wrap items-center justify-between gap-3 border-t border-line-1 pt-3">
        <div className="flex flex-wrap items-center gap-3">
          <Button size="sm" variant="secondary" disabled={!status?.ready || probing} onClick={runSelfProbe}>
            {probing ? <Loader2 className="spin size-3.5" /> : <FlaskConical className="size-3.5" />}
            运行 self_card 探针
          </Button>
          <label className="flex cursor-pointer items-center gap-1.5 text-caption text-fg-3">
            <input type="checkbox" checked={probeCleanup} onChange={(e) => setProbeCleanup(e.target.checked)} />
            探针后自动撤回
          </label>
          {status && (
            <span className="text-caption text-fg-3">已记录回调：{status.callback_listener.event_count} 条</span>
          )}
        </div>
        <Button size="sm" variant="primary" disabled={saving} onClick={() => void save()}>
          {saving ? <Loader2 className="spin size-3.5" /> : <CheckCircle2 className="size-3.5" />}
          保存 OpenAPI 配置
        </Button>
      </div>

      {probeResult && (
        <pre className="max-h-48 overflow-auto rounded-sm bg-fill-1 p-3 font-mono text-micro text-fg-2">
          {JSON.stringify(probeResult, null, 2)}
        </pre>
      )}
    </Card>
  )
}
