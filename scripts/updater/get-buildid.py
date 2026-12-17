#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""获取 CS2 (AppID 730) 最新 public_buildid 及关键 depot manifest。

★ 2026-11-03 重写(修复"CI 检测不到新版本"):
   原实现依赖 SteamCMD(+app_info_print 730), 但 SteamCMD 的 32 位二进制
   在部分环境跑不起来:
     /root/steamcmd/steamcmd.sh: line 37: /root/steamcmd/linux32/steamcmd:
       cannot execute: required file not found
   该错误导致本脚本恒失败; 而工作流里 `python3 ... | tee current.json`
   又把退出码吞掉, 后面的兜底校验因 heredoc 结束符缩进错误而完全没执行,
   于是 job 一直显示 success、state 永不更新、rebuild 永不触发 ——
   服务器就一直停在旧版本(实测 10-31 之后 10 次 schedule 全是空转)。

   新实现改用纯 HTTP 数据源, 不需要任何二进制:
     主: https://api.steamcmd.net/v1/info/730         (SteamCMD 数据的镜像)
     备: https://api.steampowered.com/ISteamApps/UpToDateCheck/v1/?appid=730&version=0
         返回 required_version 这类数字(如 14195 = 1.41.9.5), 仅用于主源失败时
         在日志里说明"确实落后了", 不参与 buildid 计算。

每次运行输出单行 JSON 到 stdout:
{"buildid":"26393695","depots":{"2347770":"...","2347773":"...","2347771":"..."}}
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

APPID = 730
UA = "cs2-slim-updater/2.1 (+https://github.com/CYanChan/server-update)"

# 关心的 depot: 2347770=共享内容, 2347773=Linux 服务端二进制, 2347771=Windows 服务端二进制
DEPOTS = ("2347770", "2347773", "2347771")

PRIMARY = "https://api.steamcmd.net/v1/info/730"
FALLBACK = ("https://api.steampowered.com/ISteamApps/UpToDateCheck/v1/"
            "?appid=730&version=0")

# steamcmd.net 镜像会长时间不更新（2026-12-17 实测停在 12-07 的 27215354，
# 而 Steam 线上已 27459479 / 1.42.0.2）。镜像 timeupdated 超过这个小时数
# 就认为它陈旧，改用实时 SteamCMD 查询。
STALE_HOURS = 24

STEAMCMD_URL = "https://steamcdn-a.akamaihd.net/client/installer/steamcmd_linux.tar.gz"

# SteamCMD 缓存目录(反复下载 + 自更新很慢); 可用环境变量覆盖
STEAMCMD_CACHE = "/tmp/cs2slim-steamcmd"


def _get(url, timeout=60, retries=3):
    """带重试的 GET, 返回 bytes。"""
    last = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:
            last = e
            print("第 %d/%d 次请求失败: %s" % (attempt, retries, e),
                  file=sys.stderr, flush=True)
            if attempt < retries:
                time.sleep(5 * attempt)
    raise RuntimeError("全部 %d 次请求失败: %s" % (retries, last))


def fetch_primary():
    """从 steamcmd.net 镜像取 buildid + depot gid。

    返回 (buildid, gids, timeupdated)。timeupdated 用于陈旧检测。
    """
    raw = _get(PRIMARY)
    doc = json.loads(raw.decode("utf-8", "replace"))
    app = doc["data"][str(APPID)]
    depots = app["depots"]
    pub = depots["branches"]["public"]
    bid = str(pub.get("buildid", ""))
    if not bid.isdigit():
        raise RuntimeError("buildid 非法: %r" % (bid,))
    tu = pub.get("timeupdated")
    try:
        tu = int(tu)
    except Exception:
        tu = 0

    gids = {}
    for d in DEPOTS:
        node = depots.get(d, {}) or {}
        gid = (node.get("manifests", {}) or {}).get("public", {})
        if isinstance(gid, dict):
            gid = gid.get("gid")
        gids[d] = str(gid or "")
    return bid, gids, tu


def _vdf_parse(text):
    """极简 Valve KeyValues 解析: 返回嵌套 dict(同名重复键取最后一个)。

    SteamCMD 的 stdout 前面会混入日志文本(里面也有引号字符串),
    所以先剥掉 ANSI 转义, 再从独立的 `"<appid>"` 行开始截取 VDF 块。
    """
    # 去掉 ANSI 颜色转义
    text = re.sub(r"\x1b\[[0-9;]*m", "", text)
    lines = text.splitlines()
    start = None
    for idx, ln in enumerate(lines):
        if ln.strip() == '"%d"' % APPID:
            start = idx
            break
    if start is not None:
        text = "\n".join(lines[start:])

    tokens = re.findall(r'"(?:[^"\\]|\\.)*"|[{}]', text)
    stack = [{}]
    i = 0
    while i < len(tokens):
        t = tokens[i]
        if t == "{":
            stack.append({})
            i += 1
            continue
        if t == "}":
            if len(stack) > 1:
                done = stack.pop()
                parent = stack[-1]
                key = parent.get("_pending")
                if key:
                    parent[key] = done
                    parent.pop("_pending", None)
            i += 1
            continue
        if i + 1 < len(tokens) and tokens[i + 1] != "{":
            key = t.strip('"')
            val = tokens[i + 1].strip('"')
            stack[-1][key] = val
            i += 2
            continue
        # key 后面是 '{'
        key = t.strip('"')
        stack[-1]["_pending"] = key
        i += 1
    out = stack[0]
    out.pop("_pending", None)
    return out


def _find_keyval(node, key):
    """递归查找第一个 name == key 的值(字符串)。"""
    if isinstance(node, dict):
        for k, v in node.items():
            if k == key and not isinstance(v, dict):
                return v
            r = _find_keyval(v, key)
            if r is not None:
                return r
    return None


def _descend(node, *names):
    for n in names:
        if isinstance(node, dict) and n in node and isinstance(node[n], dict):
            node = node[n]
        else:
            return None
    return node


def fetch_live_steamcmd(workdir=None):
    """用实时 SteamCMD 取 AppInfo(镜像陈旧或失败时的权威兜底)。

    返回 (buildid, gids)。steamcmd 需要 32 位运行库(lib32gcc-s1),
    不可用或失败时抛异常, 调用方仍可退回镜像。
    """
    own = workdir is None
    if own:
        workdir = tempfile.mkdtemp(prefix="steamcmd-")
    os.makedirs(workdir, exist_ok=True)
    sh = os.path.join(workdir, "steamcmd.sh")
    if not os.path.exists(sh):
        archive = os.path.join(workdir, "steamcmd_linux.tar.gz")
        print("[steamcmd] 下载 SteamCMD ...", file=sys.stderr, flush=True)
        req = urllib.request.Request(STEAMCMD_URL, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=180) as r, \
                open(archive, "wb") as f:
            shutil.copyfileobj(r, f)
        subprocess.run(["tar", "-xzf", archive, "-C", workdir], check=True)
        os.chmod(sh, 0o755)

    env = dict(os.environ)
    env["HOME"] = workdir
    print("[steamcmd] app_info_print 730 ...", file=sys.stderr, flush=True)
    r = subprocess.run(
        [sh, "+login", "anonymous", "+app_info_print", str(APPID), "+quit"],
        cwd=workdir, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        timeout=300,
    )
    out = r.stdout.decode("utf-8", "replace")
    if r.returncode != 0:
        raise RuntimeError("steamcmd 退出码 %d" % r.returncode)
    if '"730"' not in out or '"depots"' not in out:
        raise RuntimeError("steamcmd 输出里没有 730 app info")

    doc = _vdf_parse(out)
    app = doc.get("730") or _find_keyval(doc, "730")
    if not isinstance(app, dict):
        app = doc
    branches = _descend(app, "depots", "branches") or _descend(app, "branches") or {}
    pub = branches.get("public") if isinstance(branches, dict) else None
    if not isinstance(pub, dict):
        raise RuntimeError("steamcmd 输出里没有 public 分支")
    bid = str(pub.get("buildid", ""))
    if not bid.isdigit():
        raise RuntimeError("steamcmd buildid 非法: %r" % (bid,))

    gids = {}
    depots = _descend(app, "depots") or {}
    for d in DEPOTS:
        node = depots.get(d) if isinstance(depots, dict) else None
        gid = None
        if isinstance(node, dict):
            manifests = node.get("manifests") or {}
            if isinstance(manifests, dict):
                pubm = manifests.get("public")
                if isinstance(pubm, dict):
                    gid = pubm.get("gid")
        gids[d] = str(gid or "")
    return bid, gids


def fetch_required_version():
    """备用源: Steam 官方 up-to-date 检查, 取 required_version 数字。"""
    raw = _get(FALLBACK, timeout=30, retries=2)
    doc = json.loads(raw.decode("utf-8", "replace"))
    resp = doc.get("response", {})
    return resp.get("required_version"), resp.get("up_to_date"), resp.get("message")


def _is_stale(timeupdated):
    if not timeupdated:
        return True
    age_h = (time.time() - timeupdated) / 3600.0
    return age_h > STALE_HOURS


def main():
    bid = gids = None
    primary_err = None
    try:
        bid, gids, tu = fetch_primary()
        if _is_stale(tu):
            age_h = (time.time() - tu) / 3600.0 if tu else float("inf")
            print("WARN: steamcmd.net 镜像陈旧(%.1f 小时未更新, buildid=%s),"
                  " 改用实时 SteamCMD" % (age_h, bid), file=sys.stderr, flush=True)
            primary_err = RuntimeError("镜像陈旧 %.1f 小时" % age_h)
            bid = gids = None
    except Exception as e:
        primary_err = e
        print("主数据源失败: %s" % e, file=sys.stderr, flush=True)

    if bid is None:
        live_dir = None
        try:
            cwd_cache = os.environ.get("CS2SLIM_STEAMCMD_DIR") or STEAMCMD_CACHE
            bid, gids = fetch_live_steamcmd(cwd_cache)
            print("[steamcmd] 实时 buildid=%s" % bid, file=sys.stderr, flush=True)
        except Exception as e:
            print("实时 SteamCMD 失败: %s" % e, file=sys.stderr, flush=True)
            try:
                rv, utd, msg = fetch_required_version()
                print("备用源: required_version=%s up_to_date=%s msg=%s"
                      % (rv, utd, msg), file=sys.stderr, flush=True)
            except Exception as e2:
                print("备用源也失败: %s" % e2, file=sys.stderr, flush=True)
            sys.exit("ERROR: 无法获取 CS2 buildid(主备数据源均失败)")
        finally:
            pass

    print(json.dumps({"buildid": bid, "depots": gids},
                     separators=(",", ":"), sort_keys=False))


if __name__ == "__main__":
    main()
