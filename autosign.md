# Trae 多账号自动签到 —— 设计与实施规范（autosign.md）

> 目标：在任意一台 Windows 电脑上，按本规范完成「凭证获取 → Secrets 同步 → 每日自动签到」，
> 日常运行**无需任何人工输入**。多账号统一用 `_2/_3/_4` 后缀扩展。

---

## 0. 一句话原理

```
X-Cloudide-Session（约14天）
        │  POST /cloudide/api/v3/common/GetUserToken
        ▼
Cloud-IDE-JWT（约8小时，可随时重换）
        │  POST /trae/api/v2/ug/checkin_credits/status
        │  POST /trae/api/v2/ug/checkin_credits/claim
        ▼
每日积分到账
```

请求头（签到接口）：

```http
Authorization: Cloud-IDE-JWT <token>
X-User-Region: cn
x-device-id: <16位纯数字>
Content-Type: application/json
```

- `x-device-id`：每个账号一个，取 `TRAE_DEVICE_ID[_N]`；未配置则随机生成 `10^15 ~ 10^16-1`。
- 命中风控 `9074` 时自动换新设备号重试，最多 5 次。
- 多账号**串行**执行；账号 2 起随机等待 60–120 秒。

---

## 1. 总体架构

```
┌──────────────────────────── 本机（任意 Windows 电脑） ────────────────────────────┐
│                                                                                  │
│  ① 凭证来源                                                                       │
│     A. 本机 Trae 客户端 storage.json（DPAPI+AES 解密）→ JWT                       │
│     B. 持久 WebView2 登录配置（%APPDATA%\TraeTools\login-profile）→ Session        │
│     C. 其他机器导出的 Cookies 库 → Session                                          │
│                          │                                                       │
│                          ▼                                                       │
│  ② read_session.py  离线读取 Session（不开窗口、不联网输入）                         │
│                          │                                                       │
│                          ▼                                                       │
│  ③ sync_secrets.py  用 PAT 调 GitHub API，写入 Actions Secrets                     │
│                          │                                                       │
└──────────────────────────┼───────────────────────────────────────────────────────┘
                           ▼
┌──────────────────────── GitHub 仓库 ────────────────────────┐
│  ④ Actions: Trae Daily Checkin                              │
│     每日 07:08 触发 + 0~30 分钟随机延迟（≈07:23±15）          │
│     读取 TRAE_SESSION / TRAE_SESSION_2 … → python checkin.py │
│     结果写入 Step Summary；可选飞书通知                        │
└─────────────────────────────────────────────────────────────┘
```

组件职责：

| 组件 | 文件/位置 | 职责 |
|---|---|---|
| 登录宿主 | `%APPDATA%\TraeTools\login-host\` | 内嵌 WebView2 登录，取出 token + session |
| 凭证读取 | `%APPDATA%\TraeTools\read_session.py` | 离线解密 Cookie 库，输出 session |
| Secrets 同步 | `%APPDATA%\TraeTools\sync_secrets.py` | 用 PAT 写入/更新 Actions Secrets |
| 定时同步 | Windows 计划任务 | 每 6 小时检查并更新一次 |
| 签到执行 | 仓库 `.github/workflows/checkin.yml` + `checkin.py` | 多账号签到 |

---

## 2. 账号与变量命名

| 账号序号 | 环境变量/Secret | 说明 |
|---|---|---|
| 账号 1 | `TRAE_SESSION`、`TRAE_JWT`、`TRAE_DEVICE_ID` | 主凭证 |
| 账号 2 | `TRAE_SESSION_2`、`TRAE_JWT_2`、`TRAE_DEVICE_ID_2` | 主凭证 |
| 账号 N | `TRAE_SESSION_N` … | N ≥ 2，最多支持 4 |

规则：
- `TRAE_SESSION_N` 与 `TRAE_JWT_N` **都为空**时停止扫描（不会跳过空账号继续找后面的）。
- JWT 可留空，程序会用 session 现换；session 必须有。
- `TRAE_DEVICE_ID_N` 建议固定，减少风控波动。

---

## 3. 凭证获取（三种来源）

### 3.1 来源 B（推荐）：持久 WebView2 登录配置

登录一次后，登录态保存在固定目录，之后可**离线读取**（不需要再开窗口）：

```
%APPDATA%\TraeTools\login-profile\EBWebView\Default\Network\Cookies
%APPDATA%\TraeTools\login-profile\EBWebView\Local State
```

读取原理：`Local State` 中 `os_crypt.encrypted_key`（DPAPI 保护）→ 解出 AES 密钥 →
解密 Cookie 值（`v10/v11` = AES-256-GCM，明文前 32 字节为 `SHA256(host)` 校验前缀）。

### 3.2 来源 A：本机 Trae 客户端已登录

```
%APPDATA%\Trae CN\User\globalStorage\storage.json
  key: iCubeAuthInfo://icube.cloudide
```

格式：base64(6 字节头 + 32 字节密钥 + AES-CBC 密文)，密钥派生：
`SHA512(key)` → 拼接掩码 → `SHA512` → 取前 16 字节为 AES Key、次 16 字节为 IV；
校验 `SHA512(plain[64:]) == plain[:64]`。明文 JSON 中取 `token`、`userId`。

> 该方式只能拿到 **JWT**，不能替代 session 做长期续期。

### 3.3 来源 C：其他电脑/浏览器导入

- Chrome/Edge 的 `Default\Network\Cookies` 同样可用 3.1 的算法解密；
  注意新版 Chrome 可能使用 `v20`（app-bound），离线无法解密，需改用来源 B。
- 若无法解密，可让对方导出 session 值（一次性），由本机 `sync_secrets.py` 直接写入。

### 3.4 在另一台电脑上提取（账号 1 场景）

优先用浏览器 DevTools（无需安装任何东西）：

1. 在该电脑用浏览器登录 `https://www.trae.cn`
2. `F12` → **Application** → **Storage → Cookies** → `https://www.trae.cn`
3. 找到 `X-Cloudide-Session`，复制它的 **Value**

或用本脚本（需 Python + `cryptography`）：

```powershell
python read_session.py "%APPDATA%\Trae CN" --verify          # Trae 客户端
python read_session.py "%APPDATA%\TraeTools\login-profile" --verify  # 本仓库登录宿主
```

> 注意：直接拷贝 `Cookies` 文件到另一台电脑**无法解密**（DPAPI 绑定该电脑的用户），
> 必须在原电脑上取出值，只传递 session 字符串。

### 3.5 读取脚本

见附录 A：`read_session.py`。用法：

```powershell
python read_session.py                                  # 读取账号2（默认配置目录）
python read_session.py --verify                         # 附带 uid 校验
python read_session.py "C:\path\to\other-profile" --json # 指定配置目录
```

---

## 4. 自动续期策略（关键）

| 凭证 | 有效期 | 到期后 |
|---|---|---|
| `X-Cloudide-Session` | **14 天** | 需重新登录（SSO 有效时可静默续期） |
| SSO `sessionid` | **约 60 天** | 需短信验证码重新登录 |
| JWT | 约 8 小时（个别长效） | 用 session 现换，无需人工 |

自动化策略：
1. 每天/每 6 小时读取一次 session，记录 `created + 14d` 到期时间。
2. **剩余 ≤ 2 天**时，自动打开登录宿主（持久配置）尝试静默续期；
   成功则更新 Secrets；失败才通知人工（这是唯一可能需要一次短信验证码的场景）。
3. JWT 不落盘同步，Actions 运行时用 session 现换，避免频繁更新。

> 说明：Trae 首次登录/SSO 过期需要短信验证码，属于平台强制的身份验证，
> 无法用脚本合法绕过。规范通过长周期复用，把人工次数压到约每 60 天最多一次。

---

## 5. GitHub 侧自动化

### 5.1 为什么需要 API 凭据

- Actions Secrets 只能通过 API 写入；GitHub 已关闭「账号密码」直接用于 git/API，必须使用 Token。
- 获取 Token 有两条路：
  1. **OAuth 授权（实测可用，推荐）**：在 GitHub 授权页输入账号 + 密码 + 8 位邮箱验证码，
     授权成功后凭据由本机 Git Credential Manager 保存，之后 push / 写 Secrets / 读日志全部自动，
     **无需再手动创建 PAT**。
  2. **Fine-grained PAT**：手动创建，适合不想走 OAuth 或在多台机器复用的场景。
- 无论哪种方式，凭据都只在本机保存，不要提交到仓库。

### 5.2 权限（最小化）

Fine-grained token（仅本仓库）：

| 权限 | 级别 |
|---|---|
| Secrets | Read and write |
| Actions | Read |

Classic token 备选：`repo` + `workflow`。

### 5.3 安全存放

- **不要**写进仓库或脚本明文。
- 推荐 DPAPI 加密后保存：

```powershell
# 保存（一次性）
$pat = Read-Host -AsSecureString "PAT"
ConvertFrom-SecureString $pat | Set-Content "$env:APPDATA\TraeTools\pat.dpapi"

# 读取（脚本内）
$pat = ConvertTo-SecureString (Get-Content "$env:APPDATA\TraeTools\pat.dpapi")
```

- OAuth 授权凭据无固定有效期，断开 GitHub 授权即失效；PAT 建议 90 天轮换，泄露可立即撤销。
- 两种凭据都可按上面的 DPAPI 方式保存，供定时同步脚本使用。

### 5.4 写入 Secrets

见附录 B：`sync_secrets.py`（使用 `PyNaCl` 做 sealed box 加密）。

`--pat` 参数同时接受 PAT 和 OAuth 授权凭据（`gho_...`），二选一即可。

```powershell
python sync_secrets.py --repo fangqiu0510/TRAE-Automatic-sign-in `
  --name TRAE_SESSION_2 --value "<session>" --pat "<PAT 或 OAuth token>"
```

批量同步（读取本机所有账号）：

```powershell
python sync_secrets.py --repo fangqiu0510/TRAE-Automatic-sign-in --auto --pat "<PAT>"
```

---

## 6. 定时与运行

### 6.1 运行时间

```yaml
on:
  schedule:
    # 北京时间 07:08 触发，加 0~30 分钟随机延迟 → 07:08–07:38（07:23±15）
    - cron: "8 23 * * *"
```

```yaml
JITTER_MINUTES: ${{ inputs.jitter_minutes || '30' }}
```

- 手动运行默认 0 延迟，可选 `mode=verify` 只校验不领取。
- `concurrency: trae-checkin` 防止重复领取。
- GitHub 定时任务可能整体延迟数分钟，属正常现象。

### 6.2 本机定时同步（可选，推荐）

```powershell
schtasks /Create /TN "TraeSecretSync" /SC HOURLY /MO 6 /F ^
  /TR "powershell -NoProfile -ExecutionPolicy Bypass -File \"%APPDATA%\TraeTools\sync_all.ps1\""
```

`sync_all.ps1`：读取 session → 校验有效期 → 调用 `sync_secrets.py` 更新对应 Secret。

---

## 7. 任意电脑部署步骤（清单）

前置：
- Windows 10/11，已安装 **WebView2 Runtime**（Win11 自带；Win10 可装 Evergreen）
- Python 3.9+（`python --version` 可用）
- 能访问 GitHub（受限网络配镜像或代理）

| 步骤 | 操作 | 是否需要人工 |
|---|---|---|
| 1 | 安装依赖：`pip install cryptography pynacl -i https://pypi.tuna.tsinghua.edu.cn/simple` | 否 |
| 2 | 拷贝 `%APPDATA%\TraeTools\` 下的 `login-host`、`read_session.py`、`sync_secrets.py` | 否 |
| 3 | 首次登录各账号：运行 `login-host\run_login.cmd`，登录后自动写出 `last_login.json` | **可能需要一次短信验证码** |
| 4 | `python read_session.py "profile目录" --verify` 确认 uid | 否 |
| 5 | 完成 GitHub OAuth 授权（账号+密码+8 位验证码）或创建 PAT；保存凭据（DPAPI）并 `sync_secrets.py` 写入 `TRAE_SESSION[_N]` | 仅首次授权 |
| 6 | 推送 workflow 改动到 main（或网页编辑） | 否* |
| 7 | 触发一次 `workflow_dispatch`（mode=verify），确认所有账号 ✅ | 否 |
| 8 | 创建每 6 小时同步计划任务 | 否 |

\* 推送使用 OAuth 凭据（已保存在 Git Credential Manager）或 PAT/SSH Key 即可免交互；
   GitHub 的首次授权需要一次「账号+密码+8 位邮箱验证码」，完成后不再需要人工。

---

## 8. 目录结构（本机）

```
%APPDATA%\TraeTools\
├─ login-profile\            # 账号2 持久登录配置（勿提交、勿外传）
├─ login-profile-acctN\      # 其他账号（可选）
├─ login-host\
│  ├─ TraeLoginHost.exe      # WebView2 登录宿主
│  ├─ run_login.cmd          # 打开账号2登录窗口
│  └─ ...
├─ read_session.py           # 离线读取 session
├─ sync_secrets.py           # 写入 GitHub Secrets
├─ sync_all.ps1              # 定时任务入口
└─ pat.dpapi                 # DPAPI 加密的 PAT
```

仓库侧：

```
.github/workflows/checkin.yml   # 每日签到（多账号）
checkin.py                      # 签到主程序
autosign.md                     # 本规范
```

---

## 9. 安全要求

1. 任何 session / JWT / PAT **不得**提交到仓库、不得写进日志。
2. 日志脱敏：只打印长度、uid、过期时间，不打印完整凭证。
3. `login-profile` 与 `pat.dpapi` 仅当前 Windows 用户可解密（DPAPI 用户绑定，换机/换用户失效）。
4. PAT 最小权限、定期轮换；不用时删除 Secret 或撤销 token。
5. 多账号错峰（60–120 秒）与随机启动延迟，避免触发 9074。

---

## 10. 失败处理与排障

| 现象 | 原因 | 处理 |
|---|---|---|
| `401 会话已失效` | session 过期（约 14 天） | 重新登录该账号，更新 Secret |
| `9074` | 风控/参与人数过多 | 已自动换设备号重试 5 次；仍失败则减少账号或错峰 |
| Actions 未按时运行 | GitHub 定时延迟/仓库 60 天无提交会停用 schedule | 手动触发一次；定期有提交 |
| Secret 更新后未生效 | Actions 缓存/未触发 | 重新 dispatch 一次 |
| 读取 Cookie 失败 | Chrome `v20` app-bound 加密 | 改用 WebView2 持久配置来源 |
| 换机后读取失败 | DPAPI 绑定用户 | 在新机重新登录一次 |

---

## 11. 验收标准

- [ ] `read_session.py --verify` 返回 HTTP 200 且 uid 正确
- [ ] GitHub Secrets 中存在 `TRAE_SESSION`、`TRAE_SESSION_2`
- [ ] 手动 `workflow_dispatch(mode=verify)` 的汇总里**两个账号都是 ✅**
- [ ] 次日在 07:08–07:38 自动运行且成功
- [ ] session 到期前自动同步任务能更新 Secret（或提前通知）

---

## 12. 已知限制（务必知悉）

1. **Trae 首次登录/SSO 过期**需要短信验证码；这是平台强制的身份验证，任何脚本都无法合法绕过。
2. **GitHub 密码不能直接用于 git/API**，需要先完成一次 OAuth 授权（含 8 位邮箱验证码），
   或创建一次 PAT；授权成功后凭据保存在本机，日常操作全自动。
3. GitHub Actions 的 `schedule` 只对**默认分支**生效，且长时间无提交可能被自动停用。
4. 账号 1 若只存在于另一台电脑，本机无法替它续期；需从该电脑导出 session，或在该电脑部署本规范。

---

## 附录 A：`read_session.py` 核心逻辑

```python
# 读取 WebView2/Chromium Cookie 库中的 X-Cloudide-Session
# 1) DPAPI 解出 os_crypt.encrypted_key
# 2) AES-256-GCM 解密 Cookie 值（v10/v11），去掉前 32 字节 SHA256(host) 前缀
# 3) 输出 session、创建/过期时间；--verify 调 GetUserToken 校验 uid
```

完整实现见：`%APPDATA%\TraeTools\read_session.py`

## 附录 B：`sync_secrets.py` 核心逻辑

```python
# 1) GET  /repos/{owner}/{repo}/actions/secrets/public-key
# 2) SealedBox(public_key).encrypt(value.encode()) → base64
# 3) PUT  /repos/{owner}/{repo}/actions/secrets/{name}
#    body: {"encrypted_value": "...", "key_id": "..."}
#    headers: Authorization: Bearer <PAT>
# 4) 可选：GET /actions/secrets 仅校验名称存在（值不可回读）
```

## 附录 C：GitHub Actions 关键片段

```yaml
jobs:
  checkin:
    runs-on: ubuntu-latest
    timeout-minutes: 30
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with: { python-version: "3.12" }
      - name: Run checkin
        env:
          MODE: ${{ inputs.mode }}
          JITTER_MINUTES: ${{ inputs.jitter_minutes || '30' }}
          TRAE_SESSION: ${{ secrets.TRAE_SESSION }}
          TRAE_JWT: ${{ secrets.TRAE_JWT }}
          TRAE_DEVICE_ID: ${{ secrets.TRAE_DEVICE_ID }}
          TRAE_SESSION_2: ${{ secrets.TRAE_SESSION_2 }}
          TRAE_JWT_2: ${{ secrets.TRAE_JWT_2 }}
          TRAE_DEVICE_ID_2: ${{ secrets.TRAE_DEVICE_ID_2 }}
        run: |
          export TRAE_START_JITTER_MAX=$(( ${JITTER_MINUTES:-30} * 60 ))
          python checkin.py
```
