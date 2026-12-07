---
name: trae-auto-checkin
description: Trae 多账号自动签到的运维与排障。当用户要求获取或刷新 Session、核对账号 uid、同步 GitHub Secrets、触发或核查 Actions 签到、处理 9074 风控或定时未触发时使用。不用于从零搭建新项目或通用 GitHub 教学。
---

# Trae 自动签到运维

基于本仓库实测流程执行操作。详细设计规范见仓库根目录 `autosign.md`（含附录脚本），主程序为 `checkin.py`，工作流为 `.github/workflows/checkin.yml`。

## 核心链路

```
X-Cloudide-Session（约 14 天）
  → POST /cloudide/api/v3/common/GetUserToken 换 Cloud-IDE-JWT
  → POST /trae/api/v2/ug/checkin_credits/status 查状态
  → POST /trae/api/v2/ug/checkin_credits/claim  领取
  → 等 10–15 秒后再查 status 复核
```

请求头：`Authorization: Cloud-IDE-JWT <token>`、`X-User-Region: cn`、`x-device-id: <16 位纯数字>`。

- 鉴权失败常表现为 **HTTP 200 + code 1001**，不是 401；必须按业务码判断。
- `claim` 成功响应**不含积分数**，到账金额以复核 `status.credits` 为准。
- JWT 失效时脚本自动回退 Session 换新，不需要人工干预。

## 账号与 Secrets

- 账号 1：`TRAE_SESSION`、`TRAE_JWT`、`TRAE_DEVICE_ID`（无后缀）
- 账号 N：`TRAE_SESSION_N`、`TRAE_JWT_N`、`TRAE_DEVICE_ID_N`，N=2..4；两者皆空即停止扫描
- 账号 2 起的签到前等待由 `TRAE_CHECKIN_DELAY_MIN/MAX`（秒）控制，当前 workflow 为 360/720
- Secret 只写不可读回；备份只放本机被忽略的 `trae_session.txt`

## 本机工具（%APPDATA%\TraeTools）

| 文件 | 用途 |
|---|---|
| `read_session.py` | 从 WebView2/Chrome Cookie 离线读取并验证 Session |
| `sync_secrets.py` | PyNaCl 加密后写入 GitHub Secret |
| `sync_all.ps1` | 每 6 小时同步（计划任务 `TraeSecretSync`） |
| `dispatch_checkin.ps1` | 每日兜底触发 workflow_dispatch（计划任务 `TraeCheckinDispatch`） |
| `login-host\` | WebView2 登录窗口，用于重新登录 |
| `pat.dpapi` | DPAPI 加密的 GitHub 凭据 |

GitHub 凭据也可直接从 Git Credential Manager 读取（`git credential fill`），不要打印到日志。

## 常用操作

1. **取 Session 并核对账号**：运行 `read_session.py --verify`；用 `GetUserToken` 换 JWT，再调 `GetUserInfo`，以 `Result.UserID` 核对公开 uid。
2. **写 Secret**：`sync_secrets.py --repo fangqiu0510/TRAE-Automatic-sign-in --name TRAE_SESSION_2 --value <session>`。
3. **触发签到**：`POST /repos/{owner}/{repo}/actions/workflows/checkin.yml/dispatches`，body `{"ref":"main","inputs":{"mode":"run","jitter_minutes":"0"}}`；`mode=verify` 只验凭证。
4. **核查结果**：下载 `actions/runs/{id}/logs`，看每个账号的 `[账号 N]` 行与最终汇总；不要只看 conclusion=success。
5. **核查定时**：`actions/runs?event=schedule` 的运行数才是「定时是否真的执行」的证据。

## Git 同步（固定流程，不要每次重试直连）

统一使用脚本 `scripts/git_sync.py`：

```powershell
python .trae/skills/trae-auto-checkin/scripts/git_sync.py status   # 本地/远程 HEAD 是否一致
python .trae/skills/trae-auto-checkin/scripts/git_sync.py pull     # 直连失败自动改用镜像，再 ff-only 合并
python .trae/skills/trae-auto-checkin/scripts/git_sync.py push     # 直连失败自动改用 API 推送
```

- 通道顺序：拉取 = 直连 → `gh-proxy.com` 镜像；推送 = 直连 → GitHub API（blob → tree → commit → 更新 ref）。
- API 推送逐个提交校验 blob/tree/commit 的 SHA 与本地完全一致，全部通过后才更新远程引用，**不会改写历史**；任一步不一致即中止。
- 凭据自动读取 `GITHUB_TOKEN` 或 Git Credential Manager，不要打印。
- API 推送不支持合并提交，遇到时先恢复直连或换网络。

## 排障速查（按此顺序，避免重走弯路）

| 现象 | 处理 |
|---|---|
| 定时没跑 | 先查 `event=schedule` 运行数；配置正确也可能不触发，用 `TraeCheckinDispatch` 兜底，不要反复改 cron |
| 9074 参与用户太多 | 必须带 **45–75 秒冷却**重试；秒级连打 5 次基本必败，等 120 秒再试常能成功 |
| 签到成功但显示 0 积分 | 看复核 `status.credits`，不要看 claim 响应 |
| 汇总报「JWT 失效」 | 看完整日志确认真因；Session 回退后的业务失败（如 9074）才是重点 |
| uid 与预期不符 | 用 `GetUserInfo.UserID` 核对；JWT `data.id` 是内部 id，两者不同不代表拿错账号 |
| Session 失效（200+1001 或 401） | 重新登录（需短信验证码，平台强制），再写 Secret；桌面端 CloudSecretSync 可自动同步 |
| git fetch/push Connection reset 或 443 无法连接 | 直接用 `scripts/git_sync.py pull/push`（自动切换镜像/API），不要在直连上反复重试 |
| 跨机取凭证 | 只传 Session 字符串；Cookies 数据库有 DPAPI 用户绑定，拷贝无效 |

## 禁止事项

- 不在日志、聊天、提交中打印完整 Session/JWT/Token，只打印长度与 uid。
- 不提交 `trae_session.txt`、`mailgithub.txt`（已在 `.gitignore`）。
- 不用 JWT `data.id` 当作公开 uid 比对。
- 不对 9074 做无冷却高频重试。
- 不凭「工作流 active + cron 正确」就断定定时已执行。
- 未获明确指示不执行 `git push`。

## 参考

- `autosign.md`：完整设计规范、实测复盘、附录 A/B/C 脚本
- `checkin.py`：签到主程序（重试、复核、汇总逻辑）
- `.github/workflows/checkin.yml`：当前 cron、账号间隔、超时配置
