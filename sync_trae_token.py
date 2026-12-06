#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从本机 Trae CN 客户端读取当前账号的 Cloud-IDE-JWT，并写入 Windows 用户环境变量。

原理（Trae CN 1.107.x 实测）：
  客户端把当前登录态加密保存在
    %APPDATA%\\Trae CN\\User\\globalStorage\\storage.json
  的 `iCubeAuthInfo://icube.cloudide` 键中。密文格式为：
    6 字节头 + 32 字节随机 key + AES-CBC 密文
  AES key / IV 由该 32 字节 key 经 SHA-512 与固定掩码派生，
  解密后是 JSON，其中 `token` 字段就是 `Cloud-IDE-JWT`。

  本脚本只读 storage.json，不修改客户端文件，也不会把完整 token 打印到终端。

依赖：
  仅本脚本需要 cryptography（checkin.py 仍保持标准库）：
    .venv\\Scripts\\python.exe -m pip install cryptography

用法：
  .venv\\Scripts\\python.exe sync_trae_token.py
  .venv\\Scripts\\python.exe sync_trae_token.py --account 2
  .venv\\Scripts\\python.exe sync_trae_token.py --dry-run

多账号限制：
  客户端同一时刻只保留“当前登录账号”的 iCubeAuthInfo://icube.cloudide。
  切换登录后重新运行本脚本，并用 --account N 写入 TRAE_JWT_N。
"""

import argparse
import base64
import datetime
import hashlib
import json
import os
import sys
import warnings

warnings.filterwarnings("ignore", message="Python 3.7 is no longer supported")

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except Exception:
        pass

try:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
except ImportError:
    print("缺少 cryptography 依赖，请先执行：")
    print("  .venv\\Scripts\\python.exe -m pip install cryptography")
    sys.exit(2)


# byteCrypto 固定掩码（来自客户端 out-build/vs/base/common/byteCrypto.js）
KFE = bytes([191, 192, 216, 250, 122, 246, 220, 97, 31, 254, 98, 27, 8, 72, 71, 176,
             135, 99, 96, 18, 127, 101, 203, 104, 211, 102, 191, 125, 37, 72, 150, 156,
             51, 229, 121, 35, 17, 153, 141, 177, 110, 131, 150, 128, 172, 255, 254, 6,
             18, 140, 55, 62, 236, 249, 135, 64, 135, 12, 117, 4, 89, 149, 168, 209])
JFE = bytes([246, 204, 26, 232, 232, 70, 129, 109, 223, 146, 169, 242, 23, 241, 105, 145,
             50, 196, 165, 42, 254, 120, 3, 54, 244, 207, 209, 85, 53, 6, 138, 106,
             175, 148, 31, 204, 186, 186, 165, 182, 87, 142, 49, 10, 39, 110, 26, 154,
             86, 56, 173, 125, 18, 64, 198, 225, 99, 99, 83, 82, 191, 134, 76, 170])
YFE = bytes([82, 9, 106, 213, 48, 54, 165, 56, 191, 64, 163, 158, 129, 243, 215, 251,
             124, 227, 57, 130, 155, 47, 255, 135, 52, 142, 67, 68, 196, 222, 233, 203,
             84, 123, 148, 50, 166, 194, 35, 61, 238, 76, 149, 11, 66, 250, 195, 78,
             8, 46, 161, 102, 40, 217, 36, 178, 118, 91, 162, 73, 109, 139, 209, 37])
XFE = bytes([31, 221, 168, 51, 136, 7, 199, 49, 177, 18, 16, 89, 39, 128, 236, 95,
             96, 81, 127, 169, 25, 181, 74, 13, 45, 229, 122, 159, 147, 201, 156, 239,
             160, 224, 59, 77, 174, 42, 245, 176, 200, 235, 187, 60, 131, 83, 153, 97,
             23, 43, 4, 126, 186, 119, 214, 38, 225, 105, 20, 99, 85, 33, 12, 125])

CLIENT_DIRS = ["Trae CN", "TRAE CN", "TRAE", "Trae", "TRAE SOLO CN", "TRAE SOLO"]
JWT_SCHEME = "Cloud-IDE-JWT "


def _mask(version):
    if version == 1:
        return bytes(a ^ b for a, b in zip(YFE, XFE))
    return bytes(a ^ b for a, b in zip(KFE, JFE))


def _derive(key, version):
    """复刻客户端 Hfe()：SHA-512(key) + 掩码 -> SHA-512 -> 前 16B key / 后 16B IV。"""
    first = hashlib.sha512(key).digest()
    n = first + _mask(version)
    n = hashlib.sha512(n).digest() + n[64:]
    return n[:16], n[16:32]


def decrypt_blob(value):
    """解密 storage.json 中 iCubeAuthInfo://* 的值；失败返回 None。"""
    try:
        raw = base64.b64decode(value)
    except Exception:
        return None
    if len(raw) < 38:
        return None
    key, ciphertext = raw[6:38], raw[38:]
    for version in (1, 2):
        try:
            aes_key, iv = _derive(key, version)
            dec = Cipher(algorithms.AES(aes_key), modes.CBC(iv)).decryptor()
            plain = dec.update(ciphertext) + dec.finalize()
            pad = plain[-1]
            if pad < 1 or pad > 16 or plain[-pad:] != bytes([pad]) * pad:
                continue
            plain = plain[:-pad]
            # 前 64 字节是 SHA-512(正文)，用于完整性校验
            if len(plain) < 64 or hashlib.sha512(plain[64:]).digest() != plain[:64]:
                continue
            return plain[64:]
        except Exception:
            continue
    return None


def jwt_payload(token):
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        return json.loads(base64.urlsafe_b64decode(part).decode("utf-8"))
    except Exception:
        return None


def find_client_dirs(explicit=None):
    if explicit:
        return [explicit]
    appdata = os.environ.get("APPDATA", "")
    return [os.path.join(appdata, name) for name in CLIENT_DIRS
            if os.path.isdir(os.path.join(appdata, name))]


def read_storage(storage_path):
    with open(storage_path, "r", encoding="utf-8", errors="replace") as f:
        return json.load(f)


def extract_current(storage):
    """返回 (token, user_id, device_id) 或 (None, None, None)。"""
    data = None
    for key, value in storage.items():
        if key == "iCubeAuthInfo://icube.cloudide" and isinstance(value, str):
            plain = decrypt_blob(value)
            if plain:
                try:
                    data = json.loads(plain.decode("utf-8"))
                    break
                except Exception:
                    pass
    token = ((data or {}).get("token") or "").strip()
    if token.lower().startswith(JWT_SCHEME.lower()):
        token = token[len(JWT_SCHEME):].strip()
    if token.count(".") != 2:
        token = None
    user_id = str((data or {}).get("userId") or "")

    device_id = None
    for key in storage:
        if key.startswith("iCubeAuthInfo://icube-dc:"):
            suffix = key.split(":", 2)[-1]
            if suffix.isdigit():
                device_id = suffix
                break
    return token, user_id, device_id


def set_user_env(name, value):
    """写 HKCU\\Environment 并广播 WM_SETTINGCHANGE。"""
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
    os.environ[name] = value

    try:
        import ctypes
        from ctypes import wintypes
        result = wintypes.DWORD()
        ctypes.windll.user32.SendMessageTimeoutW(
            0xFFFF, 0x001A, 0, "Environment", 0x0002, 5000, ctypes.byref(result))
    except Exception:
        pass


def main():
    parser = argparse.ArgumentParser(description="从本机 Trae CN 读取当前账号 JWT 并写入用户环境变量")
    parser.add_argument("--account", type=int, default=1, help="账号序号，默认 1（写入 TRAE_JWT_N）")
    parser.add_argument("--dry-run", action="store_true", help="只读取并显示信息，不写环境变量")
    parser.add_argument("--data-dir", help="指定 Trae 数据目录（默认自动查找 %%APPDATA%%\\Trae CN）")
    parser.add_argument("--no-device-id", action="store_true", help="不自动写入 TRAE_DEVICE_ID")
    args = parser.parse_args()

    if os.name != "nt":
        print("本脚本仅支持 Windows（需要写入 HKCU\\Environment）。")
        return 1

    if args.account < 1:
        print("账号序号必须 >= 1")
        return 2

    dirs = find_client_dirs(args.data_dir)
    if not dirs:
        print("未找到 Trae 客户端数据目录（%APPDATA%\\Trae CN）。")
        return 1

    storage_path = None
    storage = None
    for d in dirs:
        p = os.path.join(d, "User", "globalStorage", "storage.json")
        if os.path.isfile(p):
            try:
                storage = read_storage(p)
                storage_path = p
                break
            except Exception as e:
                print("读取失败 %s: %s" % (p, e))

    if storage is None:
        print("未找到可读取的 storage.json。请先启动并登录 Trae CN。")
        return 1

    token, user_id, device_id = extract_current(storage)
    if not token:
        print("未能从 %s 解出当前账号 token。" % storage_path)
        print("可能原因：客户端尚未登录、版本存储格式变化，或客户端正在写入。")
        return 2

    payload = jwt_payload(token)
    if not payload:
        print("token payload 解析失败，客户端存储格式可能已变化。")
        return 2
    exp = payload.get("exp")
    exp_text = ""
    if exp:
        exp_dt = datetime.datetime.fromtimestamp(int(exp), datetime.timezone(datetime.timedelta(hours=8)))
        exp_text = exp_dt.strftime("%Y-%m-%d %H:%M:%S") + " (北京时间)"
        if exp_dt <= datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))):
            print("当前 token 已过期（%s），请在 Trae CN 中重新登录后再运行。" % exp_text)
            return 2

    env_name = "TRAE_JWT" if args.account == 1 else "TRAE_JWT_%d" % args.account
    env_value = JWT_SCHEME + token

    print("来源: %s" % storage_path)
    print("账号序号: %d" % args.account)
    if user_id:
        print("用户 ID: %s" % user_id)
    print("Token: 已读取，长度=%d%s" % (len(token), (", 到期=" + exp_text) if exp_text else ""))
    print("环境变量: %s%s" % (env_name, "（dry-run，未写入）" if args.dry_run else ""))

    if args.dry_run:
        return 0

    set_user_env(env_name, env_value)
    saved = os.environ.get(env_name, "")
    if saved != env_value:
        print("环境变量写入校验失败。")
        return 2
    print("已写入用户环境变量 %s（长度=%d），新开的终端会自动生效。" % (env_name, len(saved)))

    if device_id and not args.no_device_id:
        dev_name = "TRAE_DEVICE_ID" if args.account == 1 else "TRAE_DEVICE_ID_%d" % args.account
        if os.environ.get(dev_name):
            print("设备号: 已保留现有 %s" % dev_name)
        else:
            set_user_env(dev_name, device_id)
            print("设备号: 已写入 %s=%s" % (dev_name, device_id))

    return 0


if __name__ == "__main__":
    sys.exit(main())
