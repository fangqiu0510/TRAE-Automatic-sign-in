using System;
using System.Collections.Generic;
using System.Linq;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using System.Threading.Tasks;

namespace TraeCheckin;

/// <summary>
/// 云端 secret 自动同步：账号重新登录 / 导入本机登录态 / 风控换号后，
/// 把最新的 Session 与 DeviceId 自动写回 GitHub Actions secret，
/// 避免云端因 Session 过期或设备号不一致而签到失败。
///
/// 约束：
///   · 只在已授权 GitHub（GitHubToken 非空）且 fork 仓库存在时写入；
///   · 每账号记录已同步签名，签名相同不产生任何网络请求；
///   · 同一时刻只允许一个同步任务，避免并发写同一 secret。
/// </summary>
public static class CloudSecretSync
{
    private static readonly SemaphoreSlim Gate = new(1, 1);

    /// <summary>账号 Session + DeviceId 的同步签名（哈希后落盘，不保存明文凭证副本）。</summary>
    public static string ComputeSignature(TraeAccount account)
    {
        var raw = (account.Session ?? "") + "|" + (account.DeviceId ?? "");
        return Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(raw)));
    }

    /// <summary>
    /// 检测并同步有变化的账号 secret，返回实际更新的账号数。
    /// 返回 0 表示无变化、未授权或尚未部署；log 可为空。
    /// </summary>
    public static async Task<int> SyncIfChangedAsync(
        AppConfig? cfg, Action<string>? log = null, bool force = false)
    {
        if (cfg == null || string.IsNullOrEmpty(cfg.GitHubToken)) return 0;

        var accounts = cfg.Accounts
            .Where(a => a.Enabled)
            .Take(GitHubApiClient.MaxCloudAccounts)
            .ToList();
        if (accounts.Count == 0) return 0;

        var pending = new List<(int Index, TraeAccount Account, string Signature)>();
        for (int i = 0; i < accounts.Count; i++)
        {
            var acc = accounts[i];
            if (string.IsNullOrEmpty(acc.Session) || string.IsNullOrEmpty(acc.DeviceId)) continue;
            var signature = ComputeSignature(acc);
            if (!force && string.Equals(signature, acc.CloudSecretSignature, StringComparison.Ordinal))
                continue;
            pending.Add((i + 1, acc, signature));
        }
        if (pending.Count == 0) return 0;

        // 已有同步任务在跑时不排队，下一轮（登录/启动）自然会再次检测
        if (!await Gate.WaitAsync(0)) return 0;
        try
        {
            var api = new GitHubApiClient();
            string token = cfg.GitHubToken!;
            string login = cfg.GitHubLogin ?? "";
            if (string.IsNullOrEmpty(login))
            {
                login = await api.GetLoginAsync(token) ?? "";
                if (string.IsNullOrEmpty(login))
                {
                    log?.Invoke("云端凭证自动同步：GitHub 授权已失效，跳过");
                    return 0;
                }
                cfg.GitHubLogin = login;
            }

            // 未部署（没有 fork）时静默跳过，避免对普通本地用户产生无意义请求
            int forkStatus = await api.CheckForkAsync(token, login);
            if (forkStatus != 200)
            {
                log?.Invoke($"云端凭证自动同步：未检测到已部署的 fork（HTTP {forkStatus}），跳过");
                return 0;
            }

            int updated = 0;
            foreach (var (index, acc, signature) in pending)
            {
                var sessionName = GitHubApiClient.SessionSecretNameFor(index);
                var deviceName = GitHubApiClient.DeviceSecretNameFor(index);
                bool ok = await api.SetSecretAsync(token, login, sessionName, acc.Session!)
                          && await api.SetSecretAsync(token, login, deviceName, acc.DeviceId ?? "");
                if (!ok)
                {
                    log?.Invoke($"云端凭证自动同步失败（账号 {index}）：{api.LastError ?? "未知原因"}");
                    continue;
                }
                acc.CloudSecretSignature = signature;
                updated++;
                log?.Invoke($"已自动更新云端凭证：账号 {index}（{sessionName} / {deviceName}）");
            }

            if (updated > 0)
            {
                try { cfg.Save(); } catch { /* 保存失败不影响本次同步结果 */ }
            }
            return updated;
        }
        catch (Exception ex)
        {
            log?.Invoke("云端凭证自动同步异常：" + ex.Message);
            return 0;
        }
        finally
        {
            Gate.Release();
        }
    }
}
