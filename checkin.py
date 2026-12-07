#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Trae 每日签到脚本（GitHub Actions / 本地通用）
github:8535463@qq.com
设计目标：无人值守时尽可能签到成功，失败时给出可执行的明确原因。

签到链路：
  1. 优先用 TRAE_JWT 查询签到状态；JWT 失效（约 8 小时）时自动回退到
     TRAE_SESSION 换取新 JWT 后继续，不需要人工重新复制 Token。
  2. 先查状态再领取：今日已签到直接算成功，不重复领取。
  3. 命中风控 9074 时自动更换 16 位设备号重试（最多 5 次）。
  4. 领取成功后等待 10-15 秒再复核状态，确认积分是否真正到账。
  5. 网络抖动 / 5xx / 429 自动退避重试，避免偶发失败。
  6. 结果写入 GitHub Step Summary，并可通过飞书 Webhook 推送。

依赖：仅标准库，无第三方依赖。

环境变量（账号 1 无后缀，账号 N≥2 加 _N 后缀）：
  TRAE_SESSION / TRAE_SESSION_N      X-Cloudide-Session Cookie（约 14 天，主凭证）
  TRAE_JWT / TRAE_JWT_N              Cloud-IDE-JWT（约 8 小时，可选，优先尝试）
  TRAE_DEVICE_ID / TRAE_DEVICE_ID_N  16 位设备号（可选，缺省随机）
  TRAE_API_BASE                      接口根地址（默认 https://api.trae.cn）
  TRAE_CHECKIN_DELAY_MIN/MAX         账号 2 起签到前随机等待区间（默认 60/120 秒）
  TRAE_START_JITTER_MAX              启动前随机等待上限秒数（默认 0，用于错峰）
  TRAE_VERIFY_ONLY                   1=只检查凭证有效性，不执行签到
  FEISHU_WEBHOOK                     全部账号汇总推送（可选）

用法：
  python checkin.py
  TRAE_VERIFY_ONLY=1 python checkin.py
"""

import datetime
import json
import os
import random
import sys
import time
import urllib.error
import urllib.request

BASE = os.environ.get("TRAE_API_BASE", "https://api.trae.cn").rstrip("/")
JWT_SCHEME = "Cloud-IDE-JWT "
DEFAULT_DELAY_MIN = 60.0
DEFAULT_DELAY_MAX = 120.0
HTTP_RETRIES = 3
RETRY_BACKOFF = 3.0
MAX_9074_RETRY = 5
# Trae 对失效凭证可能返回 HTTP 200 + 业务码 1001（而不是 401），两者都要识别
AUTH_FAILURE_CODES = (401, 1001)


def log(message):
    """统一的带 flush 输出，保证 Actions 日志实时可见。"""
    print(message, flush=True)


def env_flag(name, default=False):
    """读取布尔型环境变量（1/true/yes/on）。"""
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def normalize_jwt(raw):
    """去掉 Authorization 可能带上的 Cloud-IDE-JWT 前缀和首尾空白。"""
    s = (raw or "").strip()
    if s.lower().startswith(JWT_SCHEME.lower()):
        s = s[len(JWT_SCHEME):].strip()
    return s


def _json(text):
    """宽松解析 JSON；失败时返回带 raw 的字典，便于日志定位。"""
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return {"raw": (text or "")[:300]}
    return data if isinstance(data, dict) else {"raw": (text or "")[:300]}


def _post(path, headers, body="", retries=HTTP_RETRIES):
    """POST 请求，返回 (status, text)。

    非 2xx 不抛异常：签到业务错误需要读取响应体判断。仅对网络异常、
    429 与 5xx 做退避重试，避免把业务失败误判成网络问题。
    """
    url = BASE + path
    status, text = 0, ""
    for attempt in range(retries):
        req = urllib.request.Request(url, data=body.encode("utf-8"), headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            status = e.code
            text = e.read().decode("utf-8", errors="replace")
            if (status == 429 or status >= 500) and attempt + 1 < retries:
                time.sleep(RETRY_BACKOFF * (attempt + 1))
                continue
            return status, text
        except Exception as e:  # URLError、超时、连接重置等
            status, text = 0, str(e)
            if attempt + 1 < retries:
                time.sleep(RETRY_BACKOFF * (attempt + 1))
    return status, text


def get_token(session):
    """用 X-Cloudide-Session 换取全新 JWT；会话失效时抛出可读异常。"""
    headers = {
        "Cookie": "X-Cloudide-Session=" + session,
        "Referer": "https://www.trae.cn/",
        "Origin": "https://www.trae.cn",
        "User-Agent": "TraeCheckin/1.0",
        "Accept": "application/json, text/plain, */*",
    }
    status, text = _post("/cloudide/api/v3/common/GetUserToken", headers)
    data = _json(text)
    result = data.get("Result")
    token = result.get("Token") if isinstance(result, dict) else None
    if status == 401:
        raise RuntimeError(
            "会话已失效(HTTP 401)：X-Cloudide-Session 约 14 天过期，"
            "请在 Trae 重新登录后更新 TRAE_SESSION")
    if status == 0:
        raise RuntimeError("无法连接 Trae 接口：" + (text[:200] or "未知网络错误"))
    if status != 200 or not token:
        raise RuntimeError("GetUserToken 失败：HTTP %s %s" % (status, text[:200]))
    return token


def api_call(action, token, device_id):
    """调用签到状态 / 领取接口，返回 (status, body)。"""
    headers = {
        "Authorization": JWT_SCHEME + token,
        "X-User-Region": "cn",
        "x-device-id": device_id,
        "Content-Type": "application/json",
        "User-Agent": "TraeCheckin/1.0",
    }
    status, text = _post("/trae/api/v2/ug/checkin_credits/" + action, headers, "{}")
    return status, _json(text)


def is_auth_failure(status, body):
    """是否为凭证失效（应换下一个凭证重试），而非业务失败。

    Trae 实测：失效 JWT 会返回 HTTP 200 + {"code": 1001}，
    因此不能只看 HTTP 状态码。
    """
    if status in (401, 403):
        return True
    code = body.get("code")
    try:
        code = int(code)
    except (TypeError, ValueError):
        return False
    return code in AUTH_FAILURE_CODES


def claim(name, token, device_id):
    """执行签到，返回 (ok, credits, reason, auth_failed, 最终设备号)。"""
    status, body = api_call("claim", token, device_id)
    if is_auth_failure(status, body):
        return False, 0, "凭证无效(HTTP %s)" % status, True, device_id

    code = body.get("code", -1)
    attempt = 1
    while code == 9074 and attempt < MAX_9074_RETRY:
        device_id = random_device_id()
        attempt += 1
        log("[%s] 命中风控 9074，换新设备号 %s 重试（第 %d 次）" % (name, device_id, attempt))
        time.sleep(random.uniform(45, 75))
        status, body = api_call("claim", token, device_id)
        if is_auth_failure(status, body):
            return False, 0, "凭证无效(HTTP %s)" % status, True, device_id
        code = body.get("code", -1)

    credits = body.get("credits", 0)
    if status == 200 and (code == 0 or body.get("checked_in")):
        return True, credits, "签到成功", False, device_id
    reason = body.get("message") or (("HTTP %s" % status) if status else "网络异常")
    if code == 9074:
        reason = "风控 9074（参与用户太多），已重试 %d 次" % MAX_9074_RETRY
    return False, 0, str(reason)[:160], False, device_id


def confirm_checked_in(token, device_id):
    """签到后复核状态，返回 (state, body)。

    state：checked=已签到 / not_checked=状态未刷新 / unknown=查询请求失败。
    """
    status, body = api_call("status", token, device_id)
    if status != 200:
        return "unknown", body
    return ("checked" if body.get("checked_in") else "not_checked"), body


def iter_tokens(session, jwt):
    """按优先级惰性产出 (token, 来源, 错误)。

    JWT 优先（无需换新）；JWT 缺失或失效时才用 Session 换新 Token。
    惰性生成可避免 JWT 可用时多打一次 GetUserToken 请求。
    """
    if jwt:
        token = normalize_jwt(jwt)
        if token:
            yield token, "TRAE_JWT", None
        else:
            yield None, "TRAE_JWT", "TRAE_JWT 内容为空或格式不正确"
    if session:
        try:
            yield get_token(session), "TRAE_SESSION", None
        except RuntimeError as e:
            yield None, "TRAE_SESSION", str(e)


def run_account(index, session, jwt, device_id, verify_only=False):
    """处理单个账号，返回结果字典。"""
    name = "账号 %d" % index
    device_id = device_id or random_device_id()
    log("[%s] device_id=%s" % (name, device_id))

    auth_errors = []
    last_reason = ""

    for token, source, error in iter_tokens(session, jwt):
        if not token:
            if error:
                auth_errors.append(error)
                log("[%s] %s 不可用：%s" % (name, source, error))
            continue

        log("[%s] 使用 %s（长度 %d）" % (name, source, len(token)))
        status, body = api_call("status", token, device_id)

        if is_auth_failure(status, body):
            reason = "%s 已失效" % source
            auth_errors.append(reason)
            log("[%s] %s，尝试其它凭证" % (name, reason))
            continue

        if status != 200:
            last_reason = "网络异常，无法连接 Trae 接口" if status == 0 else "状态查询失败：HTTP %s" % status
            log("[%s] %s" % (name, last_reason))
            break

        code = body.get("code", 0)
        if not body.get("checked_in") and code not in (0, "0", None):
            last_reason = str(body.get("message") or ("状态接口返回 code=%s" % code))[:160]
            log("[%s] %s" % (name, last_reason))
            break

        checked = bool(body.get("checked_in"))
        credits = body.get("credits", 0)

        if verify_only:
            reason = "凭证有效，今日" + ("已签到" if checked else "未签到")
            log("[%s] %s（当前积分 %s）" % (name, reason, credits))
            return _result(name, True, checked, credits, source, reason)

        if checked:
            log("[%s] 今日已签到，跳过重复领取（当前积分 %s）" % (name, credits))
            return _result(name, True, True, credits, source, "今日已签到")

        ok, got, reason, auth_failed, device_id = claim(name, token, device_id)
        if ok:
            # Trae 的签到状态有延迟：等待 10-15 秒再复核，确认本次是否真正到账
            wait = random.uniform(10, 15)
            log("[%s] 签到请求已提交，等待 %.0f 秒后复核状态…" % (name, wait))
            time.sleep(wait)
            state, after_body = confirm_checked_in(token, device_id)
            if state == "checked":
                # claim 接口返回的 credits 可能为 0，以复核状态中的当日奖励为准
                if got <= 0 and isinstance(after_body, dict):
                    try:
                        got = int(after_body.get("credits", 0) or 0)
                    except (TypeError, ValueError):
                        got = 0
                log("[%s] 复核成功：已签到，本次获得 %s 积分" % (name, got))
                return _result(name, True, False, got, source, "签到成功，获得 %s 积分" % got)
            if state == "not_checked":
                last_reason = "领取接口返回成功，但等待 15 秒后状态仍未显示已签到"
                log("[%s] %s" % (name, last_reason))
                return _result(name, False, False, got, source, last_reason)
            # unknown：复核请求本身失败，保留领取成功的结论
            log("[%s] 复核请求失败，但领取接口已返回成功，本次获得 %s 积分" % (name, got))
            return _result(name, True, False, got, source, "签到成功，状态复核失败")

        if auth_failed:
            auth_errors.append("%s %s" % (source, reason))
            log("[%s] %s，尝试其它凭证" % (name, reason))
            continue

        last_reason = reason
        log("[%s] 签到失败：%s" % (name, reason))
        break

    if auth_errors:
        if last_reason:
            last_reason = "%s（另有凭证失效：%s）" % (last_reason, auth_errors[-1])
        else:
            last_reason = "；".join(auth_errors[-2:])
    if not last_reason:
        last_reason = "缺少可用凭证"
    return _result(name, False, False, 0, "", last_reason)


def _result(name, ok, already, credits, source, reason):
    return {
        "account": name,
        "ok": ok,
        "already": already,
        "credits": credits,
        "source": source,
        "reason": reason,
    }


def notify_feishu(webhook, text):
    """向飞书机器人推送一条文本消息；webhook 为空则跳过。"""
    if not webhook:
        return None
    try:
        payload = json.dumps({"msg_type": "text", "content": {"text": text}}).encode("utf-8")
        req = urllib.request.Request(
            webhook, data=payload,
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status
    except Exception:
        return None


def beijing_now_str():
    """返回北京时间字符串（GitHub Actions 运行在 UTC，需 +8 小时）。"""
    return (datetime.datetime.utcnow() + datetime.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")


def write_step_summary(lines):
    """写入 GitHub Actions 任务摘要；本地运行或写入失败时静默跳过。"""
    path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except Exception as e:
        log("写入 Step Summary 失败：%s" % e)


def iter_accounts():
    """按顺序产出 (账号序号, session, jwt, device_id)。

    账号 N 读取 TRAE_SESSION[_N] / TRAE_JWT[_N]，两者都缺即停止。
    """
    n = 1
    while True:
        suffix = "" if n == 1 else "_%d" % n
        session = os.environ.get("TRAE_SESSION" + suffix, "").strip()
        jwt = os.environ.get("TRAE_JWT" + suffix, "").strip()
        if not session and not jwt:
            break
        yield n, session, jwt, os.environ.get("TRAE_DEVICE_ID" + suffix, "").strip()
        n += 1


def parse_delay(name, default):
    """读取一个等待秒数；空值用默认值，非法值告警后回退默认值。"""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        log("警告：%s=%r 不是数字，使用默认 %.0f 秒" % (name, raw, default))
        return default
    if value < 0:
        log("警告：%s 不能为负数，按 0 秒处理" % name)
        return 0.0
    return value


def get_delay_range():
    """返回账号 2 起使用的随机等待区间（秒），默认 60-120 秒。"""
    delay_min = parse_delay("TRAE_CHECKIN_DELAY_MIN", DEFAULT_DELAY_MIN)
    delay_max = parse_delay("TRAE_CHECKIN_DELAY_MAX", DEFAULT_DELAY_MAX)
    if delay_min > delay_max:
        log("警告：TRAE_CHECKIN_DELAY_MIN 大于 MAX，已自动交换")
        delay_min, delay_max = delay_max, delay_min
    return delay_min, delay_max


def random_wait(delay_min, delay_max, previous=None):
    """返回区间内的随机秒数；尽量保证与上一次间隔至少相差 1 秒。"""
    if delay_max <= delay_min:
        return delay_min
    for _ in range(20):
        delay = random.uniform(delay_min, delay_max)
        if previous is None or abs(delay - previous) >= 1.0:
            return delay
    return random.uniform(delay_min, delay_max)


def random_device_id():
    """随机生成 16 位数字风控设备号（仅在缺省或换号时使用）。"""
    return str(random.randint(10**15, 10**16 - 1))


def main():
    accounts = list(iter_accounts())
    if not accounts:
        log("错误：缺少环境变量 TRAE_SESSION 或 TRAE_JWT（多账号用 _2、_3 … 后缀）")
        write_step_summary(["## Trae 签到", "", "❌ 未配置任何账号凭证"])
        return 1

    verify_only = env_flag("TRAE_VERIFY_ONLY")
    jitter = parse_delay("TRAE_START_JITTER_MAX", 0.0)
    if jitter > 0:
        wait = random.uniform(0, jitter)
        log("启动随机延迟 %.0f 秒（上限 %.0f 秒），用于错开签到高峰" % (wait, jitter))
        time.sleep(wait)

    webhook = os.environ.get("FEISHU_WEBHOOK", "").strip()
    delay_min, delay_max = get_delay_range()
    last_delay = None
    results = []

    for index, session, jwt, device_id in accounts:
        # 账号 2 起每次签到前随机等待，降低请求密度（凭证检查模式无需等待）
        if index > 1 and not verify_only:
            delay = random_wait(delay_min, delay_max, last_delay)
            last_delay = delay
            log("[账号 %d] 随机等待 %.1f 秒后执行（区间 %.0f-%.0f 秒）"
                % (index, delay, delay_min, delay_max))
            time.sleep(delay)
        results.append(run_account(index, session, jwt, device_id, verify_only))

    ok_results = [r for r in results if r["ok"]]
    fail_results = [r for r in results if not r["ok"]]
    title = "凭证检查" if verify_only else "签到"
    now = beijing_now_str()

    summary = ["## Trae %s结果" % title, "", "时间：%s（北京时间）" % now, ""]
    for r in results:
        summary.append("- %s：%s %s" % (r["account"], "✅" if r["ok"] else "❌", r["reason"]))
    if fail_results:
        summary.append("")
        summary.append("> 提示 401 / 会话失效时，请登录 Trae 更新 `TRAE_SESSION`；"
                       "提示 9074 时可减少账号数或错峰执行。")

    write_step_summary(summary)

    log("")
    log("===== 汇总 =====")
    for line in summary[2:]:
        log(line)

    if webhook:
        text = ["Trae 多账号%s结果" % title, "时间：%s" % now]
        if ok_results:
            text.append("成功：" + "、".join(r["account"] for r in ok_results))
        if fail_results:
            text.append("失败：" + "、".join("%s（%s）" % (r["account"], r["reason"])
                                          for r in fail_results))
        notify_feishu(webhook, "\n".join(text))

    return 0 if not fail_results else 1


if __name__ == "__main__":
    sys.exit(main())
