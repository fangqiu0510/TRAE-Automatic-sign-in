# Trae 多账号自动签到 —— 设计与实施规范（autosign.md）

> 目标：在 Windows 电脑上完成「凭证获取 → Secrets 同步 → 每日自动签到」，
> 日常运行无需人工输入。多账号统一用 `_2/_3/_4` 后缀扩展。
>
> 本规范以**本机实测通过**的流程为准；未验证或已过时的方式会明确标注，避免重复踩坑。

---

## 0. 一句话原理

```
X-Cloudide-Session（约 14 天，长期凭证）
        │  POST /cloudide/api/v3/common/GetUserToken
        ▼
Cloud-IDE-JWT（约 8 小时，可随换随用）
        │  POST /trae/api/v2/ug/checkin_credits/status
        │  POST /trae/api/v2/ug/checkin_credits/claim
        ▼
每日积分到账
```

签到请求头：

```http
Authorization: Cloud-IDE-JWT <token>
X-User-Region: cn
x-device-id: <16 位纯数字设备号>
Content-Type: application/json
```

必须知道的三个接口特性（均已在真实环境验证）：

1. **失效凭证不一定返回 401**：常见为 `HTTP 200 + {"code":1001}`，必须按业务码判断。
2. **风控返回 `9074`**（提示“参与用户太多”），脚本会换设备号重试，最多 5 次，每次冷却 **45–75 秒**（早期版本只有约 1 秒，等同无效重试）。
3. **签到状态有延迟**：`claim` 成功后等待 10–15 秒再查 `status` 复核。

## 0.1 实测复盘：关键问题与走过的弯路（重点）

> 以下都是真实发生、且**当时没有第一时间定位**的问题。排障时先对照此表，不要重走弯路。

| # | 问题 | 走过的弯路 | 正确做法 / 修复 |
|---|---|---|---|
| 1 | **GitHub schedule 一次都没触发**（`event=schedule` 运行数为 0） | 只确认了「工作流 active、cron 正确、默认分支 main」，就假设会按时运行 | **配置正确 ≠ 平台会执行**。每天核对 `actions/runs?event=schedule`；并加本机兜底任务 `TraeCheckinDispatch` |
| 2 | **9074 风控 5 次重试全失败** | 重试间隔 0.8–1.5 秒，5 次在约 4 秒内打完 | 冷却改为 **45–75 秒**；实测等待 120 秒后第 2 次即成功 |
| 3 | **签到成功却显示 0 积分** | 误以为是账号权益/额度问题 | `claim` 成功只返回 `code/message`，**没有 credits 字段**；已改为用复核 `status.credits` 作为「本次获得」 |
| 4 | **失败被误报为「TRAE_JWT 已失效」** | 只看汇总，以为要重新登录 | JWT 失效后已自动回退 Session，真正失败是 9074；已修复汇总逻辑，优先显示业务失败原因 |
| 5 | **uid 对不上，误判拿错账号** | 用 JWT `data.id` 对比公开 uid | 核对账号必须用 `GetUserInfo.Result.UserID`；`data.id` 是内部 id，两者可以不同 |
| 6 | **GitHub 密码推送被拒** | 一度得出「只能 PAT、无法全自动」的结论 | 密码不能用于 git/API，但 **OAuth 授权（含邮箱验证码）后 GCM 凭据可全自动**；PAT 只是备选 |
| 7 | **直连 github.com 反复 Connection reset** | 在同一通道反复重试 | 统一用 `scripts/git_sync.py pull/push`（直连→镜像/API 自动切换），见**附录 D** |
| 8 | **跨机拷贝 Cookies 文件无法解密** | 想直接复制 `Cookies` 数据库到本机 | DPAPI 绑定原 Windows 用户，只能传 Session 字符串 |
| 9 | **多处会话同时修改仓库** | 定时从 07:23±15 被改成 00:13；`checkin.py` 文档字符串被误加一行邮箱 | 以远程 main 为准，改动后核对 cron；重要配置变更必须回写本文档 |

---

## 1. 实际架构（当前仓库）

```
Chrome 已登录 trae.cn
        │  Cookies 库 + Local State（DPAPI）
        ▼
① 提取 X-Cloudide-Session（附录 A，已验证）
        │  GetUserToken 验证 + GetUserInfo 核对 uid
        ▼
② 写入 GitHub Actions Secrets（附录 B，已验证）
        │
        ▼
③ GitHub Actions：.github/workflows/checkin.yml
   当前 cron：UTC 16:13 = 北京时间 00:13（JITTER_MINUTES=0）
        │
        ▼
   checkin.py：状态查询 → 领取 → 等待 10–15 秒复核 → 汇总
   账号 2/3 开始前各随机等待 6–12 分钟（TRAE_CHECKIN_DELAY_MIN/MAX=360/720）
```

| 组件 | 实际位置 | 职责 |
|---|---|---|
| 签到脚本 | 仓库 `checkin.py` | 多账号签到、JWT/Session 回退、复核、汇总 |
| 定时任务 | 仓库 `.github/workflows/checkin.yml` | 每日触发、手动 verify、并发控制 |
| 凭证自动同步 | 仓库 `Services/Checkin/CloudSecretSync.cs` | 桌面端检测到新 Session 后自动更新 Secret |
| 本地凭据文件 | 仓库根目录 `trae_session.txt` | 仅本机保存，已被 `.gitignore` 忽略 |
| GitHub 凭据 | 本机 Git Credential Manager | 供 push 和 API 写 Secret 使用 |

> 本机 `%APPDATA%\TraeTools\` 下实际存在并已验证可用：
> `read_session.py`（离线读 Session）、`sync_secrets.py`（PyNaCl 写 Secret）、
> `sync_all.ps1`（每 6 小时同步，计划任务 `TraeSecretSync`）、
> `dispatch_checkin.ps1`（每日兜底触发，计划任务 `TraeCheckinDispatch`）、
> `login-host\`（WebView2 登录窗口）、`pat.dpapi`（DPAPI 加密的 GitHub 凭据）。
> 注意：两个计划任务均为「仅用户登录时运行」，注销或重启未登录时不会执行。

---

## 2. 账号与变量命名

| 账号序号 | 环境变量 / Secret | 说明 |
|---|---|---|
| 账号 1 | `TRAE_SESSION`、`TRAE_JWT`、`TRAE_DEVICE_ID` | 主凭证 |
| 账号 2 | `TRAE_SESSION_2`、`TRAE_JWT_2`、`TRAE_DEVICE_ID_2` | 主凭证 |
| 账号 N | `TRAE_SESSION_N` … | N ≥ 2，最多支持 4 |

规则：

- `TRAE_SESSION_N` 与 `TRAE_JWT_N` **都为空**时停止扫描。
- **长期运行必须有 Session**。JWT 只有约 8 小时，只能作为临时补充；JWT 失效时脚本会自动回退到 Session 换新。
- `TRAE_DEVICE_ID_N` 建议固定为 Trae 客户端当前的 16 位设备号，减少风控波动；未配置则随机生成。
- 账号 2 起的签到前随机等待由 `TRAE_CHECKIN_DELAY_MIN/MAX`（秒）控制，默认 60/120；当前 workflow 设为 **360/720（6–12 分钟）**。
- 当前 Secrets 已配置 **3 个账号**：账号 1（SESSION+DEVICE_ID）、账号 2/3（SESSION+JWT+DEVICE_ID）。
- 云端 secret 是**只写**的，设置后无法再读回明文；需要备份请保存在本机忽略文件中。

---

## 3. 获取 Session（实测成功方法）

### 3.1 方法 A：从 Chrome Cookie 提取（推荐，已验证）

适用条件：

- 同一个 Windows 用户下，Chrome 已登录 `https://www.trae.cn`
- Chrome 使用常规 `v10/v11` Cookie 加密（非 `v20` app-bound）
- 不需要关闭 Chrome，复制数据库到临时文件即可

完整步骤：

1. **定位 Cookie 数据库**（Chrome 可能有多份配置，逐个尝试）：

   ```text
   %LOCALAPPDATA%\Google\Chrome\User Data\Default\Network\Cookies
   %LOCALAPPDATA%\Google\Chrome\User Data\Profile 1\Network\Cookies
   ```

2. **取出 Chrome 的 AES 密钥**：

   - 读取 `%LOCALAPPDATA%\Google\Chrome\User Data\Local State`
   - 取 `os_crypt.encrypted_key`（Base64）
   - 去掉开头的 `DPAPI` 5 字节前缀
   - 用 `CryptUnprotectData(..., CurrentUser)` 解密，得到 32 字节 AES 密钥

3. **查询 Cookie**：

   ```sql
   SELECT encrypted_value, value FROM cookies WHERE name = 'X-Cloudide-Session';
   ```

4. **解密 Cookie 值**：

   - `v10` / `v11`：AES-256-GCM
   - nonce = 密文第 `3..15` 字节
   - ciphertext + tag = 第 `15` 字节之后
   - AAD 为空

5. **处理新版 Chrome 的 32 字节后缀**：

   解密结果先按原样使用；如果验证失败，再去掉**末尾 32 字节**重试。
   （旧文档写成“明文前 32 字节”，这是错误的。）

6. **验证 Session**：

   ```http
   POST https://api.trae.cn/cloudide/api/v3/common/GetUserToken
   Cookie: X-Cloudide-Session=<session>
   Referer: https://www.trae.cn/
   Origin: https://www.trae.cn
   ```

   成功标志：响应 `Result.Token` 非空。

7. **核对账号 uid**（可选但建议）：

   ```http
   POST https://api.trae.cn/cloudide/api/v3/trae/GetUserInfo
   Authorization: Cloud-IDE-JWT <token>
   Cookie: X-Cloudide-Session=<session>
   ```

   `Result.UserID` 即为公开账号 uid，可用于确认拿到的 Session 属于目标账号。

可直接运行的完整实现见 **附录 A**。

实测易错点：

- Trae 客户端 `storage.json` 里**没有可直接使用的 Session**，不要在那里找。
- Trae 的日志、缓存、旧 LevelDB 中可能残留过期 Session，**必须验证**后再使用。
- 解密失败但存在 `v20` 前缀：属于 app-bound 加密，离线无法解密，改用 3.3 的 DevTools 方式。
- 数据库被占用时先复制到临时目录，必要时连同 `Cookies-wal`、`Cookies-shm` 一起复制。

### 3.2 为什么不用 storage.json 取 Session

本机 `%APPDATA%\Trae CN\User\globalStorage\storage.json` 实测包含：

| 键 | 含义 | 能否当 Session |
|---|---|---|
| `iCubeAuthInfo://icube-dc:<16位数字>` | 设备号（Aha device id） | 否，只能作为 `x-device-id` |
| `iCubeAuthInfo://icube.cloudide` | 加密的授权信息 | 历史上可解出 JWT，仅约 8 小时 |
| `iCubeAuthInfo://usertag` | 用户标签 | 否 |
| `iCubeServerData://icube.cloudide` | 服务端配置 | 否 |

结论：**Session 只能从浏览器 Cookie 或登录态中取得**；storage.json 只能提供设备号，不能替代 Session。

### 3.3 方法 B：浏览器 DevTools 手动复制（备用）

1. 用 Chrome 登录 `https://www.trae.cn`
2. `F12` → **Application** → **Storage → Cookies** → `https://www.trae.cn`
3. 找到 `X-Cloudide-Session`，复制 **Value**
4. 用 3.1 第 6 步验证，再写入 Secret

这是最直观的兜底方式，适合自动化脚本解密失败时使用。

### 3.4 方法 C：从另一台电脑导出

- **不要直接拷贝 `Cookies` 文件**：Chrome 的密钥由 DPAPI 绑定当前 Windows 用户，换机无法解密。
- 在原电脑上执行 3.1 或 3.3，只传递 Session 字符串。
- 如果只能提供 JWT，则只能临时使用约 8 小时，无法支撑每日签到。

### 3.5 验证结果如何判断

| 返回 | 含义 | 处理 |
|---|---|---|
| `HTTP 200` 且 `Result.Token` 非空 | Session 有效 | 可以写入 Secret |
| `HTTP 401` | Session 失效 | 重新登录 |
| `HTTP 200` 且 `code=1001` | **鉴权失败**（不是成功） | 视为失效，重新获取 |
| 超时 / 连接失败 | 网络问题 | 重试或检查代理 |

### 3.6 三个容易混淆的 ID

| 标识 | 来源 | 含义 | 是否与 Session 对应 |
|---|---|---|---|
| 公开账号 uid | `GetUserInfo.Result.UserID` | 你在 Trae 看到的账号 uid | **是**，用于确认账号 |
| JWT 内部 id | JWT payload `data.id` | Token 内部账号 id，与公开 uid 可能不同 | 是（同一登录） |
| 设备号 | `storage.json` 的 `iCubeAuthInfo://icube-dc:` | 16 位 Aha 设备号，用于 `x-device-id` | 否，是客户端标识 |

补充：JWT payload 中的 `data.source_id` 与 `X-Cloudide-Session` 的值完全一致，可作为“Token 与 Session 配对”的直接证据。

---

## 4. 自动续期与 Secret 同步

| 凭证 | 有效期 | 到期后的处理 |
|---|---|---|
| `X-Cloudide-Session` | 约 14 天 | 重新登录 Trae；桌面端会自动同步新 Session |
| JWT | 约 8 小时 | 每次运行时用 Session 现换，无需保存 |
| GitHub 凭据 | 长期（OAuth） | 撤销授权即失效 |

自动化策略：

1. **云端签到不保存 JWT**。每次 Actions 运行都用 Session 换新 JWT，避免 JWT 过期导致失败。
2. **桌面端自动同步**：`CloudSecretSync` 在以下时机检测 `Session + DeviceId` 的哈希签名，变化时自动写入 GitHub Secret：
   - 程序启动
   - 重新登录 / 导入本机登录态
   - 首次部署或重新部署成功
3. 只有在「已授权 GitHub 且 fork 仓库存在」时才执行同步；签名未变化不产生网络请求。
4. Session 剩余有效期无法从 Cookie 精确读取时，以“登录时间 + 14 天”估算；脚本失败时 Actions 和飞书会给出明确原因。

> Session 过期仍需要一次人工登录，这是平台限制；但登录后不需要再手动更新 Secret 或重新部署。

---

## 5. GitHub 侧自动化

### 5.1 获取 API 凭据（已验证）

GitHub 不允许用账号密码直接调用 API。本机完成一次 OAuth 授权后，凭据保存在 Git Credential Manager，
可以直接取出用于 API（不会打印到终端）：

```powershell
$lines = @("protocol=https", "host=github.com", "") | git credential fill
$cred = @{}
foreach ($line in $lines) { if ($line -match '^([^=]+)=(.*)$') { $cred[$matches[1]] = $matches[2] } }
$headers = @{ "Authorization" = "Bearer $($cred['password'])"; "Accept" = "application/vnd.github+json" }
```

备选：创建 Fine-grained PAT，仅授权目标仓库。

### 5.2 权限（最小化）

Fine-grained token（仅本仓库）：

| 权限 | 级别 |
|---|---|
| Secrets | Read and write |
| Actions | Read |

Classic token 备选：`repo` + `workflow`。

### 5.3 安全存放

- 不要把 token、Session、JWT 写进仓库或脚本明文。
- OAuth 凭据由 Git Credential Manager 管理；PAT 建议 DPAPI 加密：

  ```powershell
  $pat = Read-Host -AsSecureString "PAT"
  ConvertFrom-SecureString $pat | Set-Content "$env:USERPROFILE\.trae-checkin-pat.dpapi"
  ```

- Secret 设置后不可回读；如需备份，保存在本机忽略文件。

### 5.4 写入 Secrets（已验证）

流程：取仓库公钥 → `PyNaCl.SealedBox` 加密 → `PUT`。

```powershell
# 1) 取公钥
$pk = Invoke-RestMethod -Uri "https://api.github.com/repos/<owner>/<repo>/actions/secrets/public-key" -Headers $headers

# 2) 用 Python 加密（PyNaCl），输出 Base64
#    SealedBox(PublicKey(base64.b64decode(pk.key))).encrypt(value.encode())

# 3) 写入
$body = @{ encrypted_value = $encrypted; key_id = $pk.key_id } | ConvertTo-Json -Compress
Invoke-RestMethod -Method Put `
  -Uri "https://api.github.com/repos/<owner>/<repo>/actions/secrets/TRAE_SESSION" `
  -Headers $headers -Body $body -ContentType "application/json"
```

需要写入的 Secret：

- `TRAE_SESSION`（必需）
- `TRAE_DEVICE_ID`（建议）
- 多账号：`TRAE_SESSION_2..4`、`TRAE_DEVICE_ID_2..4`
- `FEISHU_WEBHOOK`（可选）

---

## 6. 定时与运行

### 6.1 运行时间

```yaml
on:
  schedule:
    # UTC 16:13 = 北京时间 00:13
    - cron: "13 16 * * *"
```

```yaml
JITTER_MINUTES: ${{ inputs.jitter_minutes || '0' }}
TRAE_CHECKIN_DELAY_MIN: "360"   # 账号 2、3 开始前各随机等待 6–12 分钟
TRAE_CHECKIN_DELAY_MAX: "720"
```

- 当前执行窗口约 **00:13–00:40**（3 个账号串行 + 两次 6–12 分钟间隔）。
- 历史上曾配置为 07:08 + 0–30 分钟随机（07:23±15）；如需恢复，把 cron 改为 `8 23 * * *`、JITTER 默认改回 `'30'`。
- 手动运行默认 0 延迟；`mode=verify` 只校验凭证，不领取积分。
- `concurrency: trae-checkin` 防止重复领取。
- `timeout-minutes: 60` 覆盖多账号等待与重试。
- **GitHub 定时可能延迟甚至不触发**，必须配合 6.3 的兜底与运行记录核查。

### 6.2 本机定时同步

当前仓库**没有**单独的 `sync_all.ps1`。新的 Session 由桌面端 `CloudSecretSync` 自动同步：

- 启动程序时检查一次
- 登录或导入凭证后立即检查
- 部署成功后记录签名，避免重复写入

如果桌面端没有运行，云端仍会按旧 Secret 运行；Session 过期后需要打开桌面端重新登录一次。

### 6.3 定时触发兜底（建议）

GitHub 的 `schedule` 偶发延迟或漏触发（实测出现过 0 次 schedule 运行）。可在本机加兜底：

- 计划任务 `TraeCheckinDispatch`：每天 07:08 启动，随机等待 0–30 分钟后调用 GitHub API `workflow_dispatch`（mode=run）
- 与仓库 cron（当前 00:13）并存：00:13 已签到时，07:08 这次只会复核并跳过；00:13 未触发时，由它在当天早上补跑
- 若把 cron 改回 07:08 档，兜底时间与之一致，逻辑不变

脚本位置：`%APPDATA%\TraeTools\dispatch_checkin.ps1`

---

## 7. 部署清单

前置：

- Windows 10/11
- Chrome 能登录 `https://www.trae.cn`
- Python 3.9+（仅本机提取/写 Secret 时需要）
- 能访问 GitHub；受限网络需配置代理或可用 CA

| 步骤 | 操作 | 是否需要人工 |
|---|---|---|
| 1 | Chrome 登录 Trae 账号 | 是（含短信验证码，平台强制） |
| 2 | 运行附录 A，提取并验证 Session，确认 `GetUserInfo.UserID` 正确 | 否 |
| 3 | 用 `git credential fill` 取得 GitHub 凭据 | 否（首次 OAuth 需一次授权） |
| 4 | 写入 `TRAE_SESSION`、`TRAE_DEVICE_ID`（附录 B） | 否 |
| 5 | 推送 workflow 到默认分支 | 否 |
| 6 | 手动触发 `workflow_dispatch`，`mode=verify` | 否 |
| 7 | 确认 Actions 汇总为成功 | 否 |
| 8 | 次日按 cron 自动执行（当前 00:13–00:40；兜底 07:08–07:38） | 否 |

---

## 8. 目录结构

仓库侧：

```
.github/workflows/checkin.yml   # 每日签到（多账号）
checkin.py                      # 签到主程序
autosign.md                     # 本规范
trae_session.txt                # 本机凭据（已忽略，勿提交）
Services/Checkin/CloudSecretSync.cs  # 桌面端自动同步 Secret
```

本机临时文件（用完即删）：

```
%TEMP%\trae_session_valid.txt   # 提取脚本的临时输出
%TEMP%\trae_ca_bundle.crt       # 受限网络下推送用的临时 CA 包
```

---

## 9. 安全要求

1. 任何 Session / JWT / PAT / GitHub Token **不得**提交到仓库、不得写入日志、不得出现在命令行历史。
2. 日志只打印长度、uid、过期时间；不打印完整凭证。
3. 本地凭据文件必须被 `.gitignore` 或 `.git/info/exclude` 忽略（当前 `trae_session.txt` 已被两层忽略）。
4. PAT 最小权限、定期轮换；不用时删除 Secret 或撤销 token。
5. 多账号串行 + 随机等待（`TRAE_CHECKIN_DELAY_MIN/MAX`，当前 6–12 分钟）+ 9074 冷却 45–75 秒，降低风控概率。
6. 截图、聊天、工单中不要粘贴 Session；如已泄露，立即在 Trae 退出登录使旧 Session 失效。

---

## 10. 失败处理与排障

| 现象 | 原因 | 处理 |
|---|---|---|
| `HTTP 200 + code 1001` | Session/JWT 失效（不是网络错误） | 重新登录并更新 `TRAE_SESSION` |
| `HTTP 401` | Session 过期（约 14 天） | 重新登录并更新 Secret |
| `9074` | 风控 / 参与人数过多 | 已自动换设备号重试 5 次；仍失败则减少账号或错峰 |
| verify 成功但 claim 失败 | 领取阶段触发风控或凭证在运行中失效 | 查看 Step Summary 的业务码；必要时重新 verify |
| 状态查询成功但 `checked_in=false` | 领取未生效或状态延迟 | 脚本已等待 10–15 秒复核；仍失败会明确报错 |
| 从日志/缓存复制的 Session 无效 | 旧会话已过期 | 只使用当场从 Cookie 提取并验证通过的值 |
| Cookie 解密失败 | Chrome 使用 `v20` app-bound，或 DPAPI 用户不匹配 | 改用 DevTools 手动复制 |
| 换机后无法解密 Cookie | DPAPI 绑定原 Windows 用户 | 在原机提取 Session 字符串，或在新机重新登录 |
| `git push` 报 `CRYPT_E_NO_REVOCATION_CHECK` | 代理/加速工具导致吊销检查失败 | 使用 OpenSSL + 受信任 CA 包推送（不要全局关闭 SSL 验证） |
| Actions 未按时运行 | GitHub 定时延迟/未触发；公开仓库 60 天无提交会停用 schedule | 查 `actions/runs?event=schedule` 实际运行数；手动触发补跑；依靠 `TraeCheckinDispatch` 兜底 |
| 定时配置正确但 `schedule` 运行数为 0 | 平台侧未调度（配置本身无问题） | 不要反复改 cron 试错；用兜底触发并观察次日记录 |
| 日志显示「获得 0 积分」 | `claim` 响应不含 credits 字段 | 以复核 `status.credits` 为准（脚本已修复） |
| 汇总只报「TRAE_JWT 已失效」 | 旧版本汇总覆盖了真实失败原因 | 看完整日志；新版本会同时显示业务失败原因（如 9074） |
| `git fetch/push` 反复 Connection reset | 直连 git 协议被干扰 | 直接用 `scripts/git_sync.py pull/push`（自动切换镜像/API），见附录 D |

---

## 11. 验收标准

- [ ] `GetUserToken` 返回非空 `Result.Token`
- [ ] `GetUserInfo.Result.UserID` 等于目标账号 uid
- [ ] GitHub Secrets 中存在 `TRAE_SESSION`、`TRAE_DEVICE_ID`
- [ ] 手动 `workflow_dispatch(mode=verify)` 运行成功
- [ ] 次日按 cron（当前 00:13–00:40）自动运行并签到成功；若未触发，兜底任务在 07:08–07:38 补跑
- [ ] `event=schedule` 或兜底 dispatch 至少有一条当日运行记录
- [ ] 桌面端重新登录后，Secret 能自动更新（`CloudSecretSync` 日志可见）

---

## 12. 已知限制

1. **Trae 首次登录 / SSO 过期需要短信验证码**，这是平台强制验证，脚本无法合法绕过。
2. **Session 约 14 天**，到期必须重新登录一次；登录后桌面端会自动同步，无需手动部署。
3. **公开账号 uid 与 JWT `data.id` 不是同一个值**。前者用于确认账号，后者是 Token 内部标识；两者不同不代表登录错误。
4. **设备号不是 uid**，也不能反过来当账号标识使用。
5. GitHub Actions 的 `schedule` 只对**默认分支**生效，且长时间无提交可能被自动停用。
6. Chrome `v20` app-bound Cookie 无法离线解密；此时只能用 DevTools 手动复制。

---

## 附录 A：实测可用的 Session 提取脚本

> 环境：Windows + Chrome 已登录 trae.cn。依赖：`cryptography`。
> 两步执行：先由 PowerShell 解出 Chrome 密钥，再由 Python 读取 Cookie 并验证。
> 脚本只输出“是否有效”，不会打印 Session 明文。

### A.1 第一步：解出 Chrome AES 密钥

```powershell
Add-Type -AssemblyName System.Security
$state = Get-Content "$env:LOCALAPPDATA\Google\Chrome\User Data\Local State" -Raw | ConvertFrom-Json
$enc = [Convert]::FromBase64String($state.os_crypt.encrypted_key)
$key = [System.Security.Cryptography.ProtectedData]::Unprotect(
    $enc[5..($enc.Length - 1)], $null,
    [System.Security.Cryptography.DataProtectionScope]::CurrentUser)
$env:CHROME_KEY = [Convert]::ToBase64String($key)
```

### A.2 第二步：读取、解密、验证

```python
import base64, glob, json, os, shutil, sqlite3, tempfile, urllib.request
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

KEY = os.environ["CHROME_KEY"]

def validate(session):
    headers = {
        "Cookie": "X-Cloudide-Session=" + session,
        "Referer": "https://www.trae.cn/",
        "Origin": "https://www.trae.cn",
        "User-Agent": "TraeCheckin/1.0",
    }
    req = urllib.request.Request(
        "https://api.trae.cn/cloudide/api/v3/common/GetUserToken",
        data=b"{}", headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = json.loads(resp.read().decode("utf-8", errors="replace"))
            return bool((body.get("Result") or {}).get("Token"))
    except Exception:
        return False

def decrypt(blob):
    raw = AESGCM(base64.b64decode(KEY)).decrypt(blob[3:15], blob[15:], None)
    yield raw.decode("utf-8", errors="ignore")          # 无后缀
    if len(raw) > 32:
        yield raw[:-32].decode("utf-8", errors="ignore")  # 去掉末尾 32 字节

def main():
    pattern = os.path.join(
        os.environ["LOCALAPPDATA"], "Google", "Chrome", "User Data",
        "*", "Network", "Cookies")
    for db in glob.glob(pattern):
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".db")
        tmp.close()
        try:
            shutil.copy2(db, tmp.name)
            conn = sqlite3.connect(tmp.name)
            rows = conn.execute(
                "SELECT encrypted_value FROM cookies WHERE name=?",
                ("X-Cloudide-Session",)).fetchall()
            conn.close()
        except Exception:
            continue
        finally:
            os.unlink(tmp.name)
        for (blob,) in rows:
            if not blob or blob[:3] not in (b"v10", b"v11"):
                continue
            for value in decrypt(blob):
                if validate(value):
                    print("VALID len=%d db=%s" % (len(value), db))
                    with open("trae_session.txt", "w", encoding="utf-8") as fh:
                        fh.write("TRAE_SESSION=%s\n" % value)
                    return 0
    print("NO_VALID_SESSION")
    return 1

raise SystemExit(main())
```

### A.3 与设备号合并保存

```text
TRAE_SESSION=<验证通过的 Session>
TRAE_DEVICE_ID=<storage.json 中 iCubeAuthInfo://icube-dc: 后面的 16 位数字>
```

`trae_session.txt` 必须保持在忽略列表中，不要提交。

---

## 附录 B：写入 GitHub Secret 的加密方式

```python
# 依赖 PyNaCl
import base64
from nacl.public import PublicKey, SealedBox

public_key = PublicKey(base64.b64decode(pk_key_from_github))
encrypted = base64.b64encode(
    SealedBox(public_key).encrypt(value.encode("utf-8"))).decode("ascii")
```

随后 `PUT /repos/{owner}/{repo}/actions/secrets/{name}`，请求体：

```json
{"encrypted_value": "<上面的 encrypted>", "key_id": "<github 返回的 key_id>"}
```

---

## 附录 C：GitHub Actions 关键片段

```yaml
on:
  schedule:
    - cron: "13 16 * * *"       # 北京时间 00:13
  workflow_dispatch:
    inputs:
      mode:
        type: choice
        options: [run, verify]
        default: run
      jitter_minutes:
        default: "0"

concurrency:
  group: trae-checkin
  cancel-in-progress: false

jobs:
  checkin:
    runs-on: ubuntu-latest
    timeout-minutes: 60
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with: { python-version: "3.12" }
      - name: Run checkin
        env:
          MODE: ${{ inputs.mode }}
          JITTER_MINUTES: ${{ inputs.jitter_minutes || '0' }}
          TRAE_CHECKIN_DELAY_MIN: "360"
          TRAE_CHECKIN_DELAY_MAX: "720"
          TRAE_SESSION: ${{ secrets.TRAE_SESSION }}
          TRAE_JWT: ${{ secrets.TRAE_JWT }}
          TRAE_DEVICE_ID: ${{ secrets.TRAE_DEVICE_ID }}
          # 账号 2–4 同理追加 _2/_3/_4
        run: |
          set -e
          if [ "$MODE" = "verify" ]; then
            export TRAE_VERIFY_ONLY=1
            JITTER_MINUTES=0
          fi
          case "$JITTER_MINUTES" in ''|*[!0-9]*) JITTER_MINUTES=0 ;; esac
          export TRAE_START_JITTER_MAX=$(( JITTER_MINUTES * 60 ))
          python checkin.py
```

---

## 附录 D：GitHub 同步通道与故障切换（避免每次同步踩坑）

本机实测网络特征：

- `github.com:443` 的 git 智能协议经常被重置，严重时 TCP 直接无法连接；
- `api.github.com` 的 REST API 稳定可用；
- `gh-proxy.com` 镜像、`codeload.github.com` 归档下载可用。

因此**不要每次手工重试直连**，统一使用脚本：

```powershell
python .trae/skills/trae-auto-checkin/scripts/git_sync.py status   # 本地/远程 HEAD 是否一致
python .trae/skills/trae-auto-checkin/scripts/git_sync.py pull     # 拉取
python .trae/skills/trae-auto-checkin/scripts/git_sync.py push     # 推送
```

| 操作 | 通道顺序 |
|---|---|
| 拉取 | 直连 `git fetch origin`（最多 2 次）→ `gh-proxy.com` 镜像 fetch → `merge --ff-only` |
| 推送 | 直连 `git push origin main`（最多 2 次）→ GitHub API 推送 |

API 推送的原理与安全保证：

1. 对 `origin/main..HEAD` 的每个提交，逐个上传变更文件的 blob（取 git 对象库原始字节，避免 CRLF/LF 差异）；
2. 基于父提交 tree 创建新 tree，**校验 SHA 与本地一致**；
3. 用原始 message、author/committer 时间戳创建 commit，**校验 SHA 与本地一致**；
4. 全部提交校验通过后，才 `PATCH refs/heads/main` 更新远程引用。

任何一步不一致都会中止，远程引用不会被修改，因此**不会产生分叉、不会重写历史**。
推送成功后本地与远程的提交 SHA 完全相同。

限制：API 推送暂不支持合并提交；遇到时请恢复直连或更换网络。
凭据自动读取 `GITHUB_TOKEN` 或 Git Credential Manager，不要打印到日志。
