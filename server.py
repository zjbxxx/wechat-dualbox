#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""微信双开助手 — 本地服务（仅标准库，兼容 Python 3.9+）"""

import glob
import json
import os
import plistlib
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import base64
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
WEB = os.path.join(HERE, "web")
ICON_CACHE = os.path.join(tempfile.gettempdir(), "wdb_icons")
try:
    os.makedirs(ICON_CACHE, exist_ok=True)
except OSError:
    pass

ORIGIN = "/Applications/WeChat.app"
ORIGIN_BUNDLE = "com.tencent.xinWeChat"
APP_ROOT = "/Applications"

# 官方包备份目录：微信自动更新会把副本整个换成官方包，这里存一份干净的源，
# 重建副本时优先用它（版本比 /Applications 里的原版可能更新）
SOURCES = os.path.expanduser("~/Library/Application Support/WeChatDualBox/sources")
try:
    os.makedirs(SOURCES, exist_ok=True)
except OSError:
    pass

# 微信更新器会替换这些位置；用 uchg 锁住，让它无法覆盖副本
LOCK_PATHS = ("Contents/Info.plist", "Contents/MacOS",
              "Contents/_CodeSignature", "Contents/Frameworks/Sparkle.framework")

TENCENT_TEAM = "5A4RE8SF68"

# 每次重签，CDHash 都会变，通知中心里登记的「代码签名要求」就对不上了。
# 重签后重新登记一次，通知才能重新绑定到这个副本身上。
LSREGISTER = ("/System/Library/Frameworks/CoreServices.framework/Frameworks/"
              "LaunchServices.framework/Support/lsregister")

TOKEN = uuid.uuid4().hex
JOBS = {}
JOBS_LOCK = threading.Lock()
STATE_CACHE = {"at": 0, "data": None}
LAST_PING = {"at": 0, "hit": False}


def run(cmd, timeout=600, env=None):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
        return p.returncode, (p.stdout or "").strip(), (p.stderr or "").strip()
    except subprocess.TimeoutExpired:
        return 124, "", "命令超时"
    except Exception as e:  # noqa: BLE001
        return 1, "", str(e)


def plist_get(app, key):
    rc, out, _ = run(["/usr/libexec/PlistBuddy", "-c", "Print :" + key,
                      os.path.join(app, "Contents/Info.plist")], timeout=10)
    return out if rc == 0 and out else None


def plist_set(app, key, value):
    rc, out, err = run(["/usr/libexec/PlistBuddy", "-c", "Set :%s %s" % (key, value),
                        os.path.join(app, "Contents/Info.plist")], timeout=10)
    return rc == 0, err


def running_pids(app):
    """副本的全部进程号。pkill -f 匹配的是可执行文件绝对路径，
    所以子进程（WeChatAppEx 等）也会因为路径前缀相同被一并算进来。"""
    rc, out, _ = run(["/usr/bin/pgrep", "-f", os.path.join(app, "Contents/MacOS/WeChat")], timeout=10)
    if rc != 0:
        return []
    return [int(x) for x in out.split() if x.isdigit()]


def is_running(app):
    return bool(running_pids(app))


def quit_app(app, log=None):
    exe = os.path.join(app, "Contents/MacOS/WeChat")
    for _ in range(3):
        run(["/usr/bin/pkill", "-f", exe], timeout=10)
        time.sleep(0.8)
        if not is_running(app):
            return True
    run(["/usr/bin/pkill", "-9", "-f", exe], timeout=10)
    time.sleep(0.5)
    return not is_running(app)


def container_of(bundle_id):
    return os.path.expanduser("~/Library/Containers/%s" % bundle_id)


def dir_size_mb(path):
    total = 0
    try:
        for root, dirs, files in os.walk(path):
            for f in files:
                try:
                    total += os.path.getsize(os.path.join(root, f))
                except OSError:
                    pass
            if total > 40 * 1024 * 1024 * 1024:
                break
    except OSError:
        pass
    return round(total / 1024 / 1024)


def sign_info(app):
    rc, out, err = run(["/usr/bin/codesign", "-dv", "--verbose=2", app], timeout=30)
    blob = out + err
    adhoc = "Signature=adhoc" in blob or "flags=0x2(adhoc)" in blob
    team = None
    m = re.search(r"TeamIdentifier=(\S+)", blob)
    if m and m.group(1) != "not":
        team = m.group(1)
    rc2, _, _ = run(["/usr/bin/codesign", "--verify", "--deep", "--strict", app], timeout=120)
    return {"adhoc": adhoc, "valid": rc2 == 0, "team": team,
            "official": bool(team == TENCENT_TEAM and not adhoc)}


def copy_health(app):
    """判断副本当前状态。

    hijacked 表示微信的自动更新已经把副本整体替换成了官方包：
    签名回到腾讯官方、Bundle ID 回到 com.tencent.xinWeChat，
    于是两个 app 身份相同，点哪个都启动原版。
    """
    si = sign_info(app)
    bid = plist_get(app, "CFBundleIdentifier")
    hijacked = bool(si["official"] and bid == ORIGIN_BUNDLE)
    return {
        "bundleId": bid,
        "hijacked": hijacked,
        "locked": is_locked(app),
        "dirLocked": is_dir_locked(app),
        "adhoc": si["adhoc"],
        "official": si["official"],
        "valid": si["valid"],
        "team": si["team"],
    }


def _has_flag(path, flag="uchg"):
    rc, out, _ = run(["/bin/ls", "-ldO", path], timeout=10)
    return rc == 0 and (" " + flag) in (" " + out)


def is_locked(app):
    """内部关键文件是否被锁"""
    return _has_flag(os.path.join(app, "Contents/Info.plist"))


def is_dir_locked(app):
    """副本目录本身是否被锁。

    这才是真正能挡住整包替换的那一层：Sparkle 装更新是「rename 旧包 → 放新包」，
    只要目录本身带 uchg，rename 和 rm 都会被内核直接拒绝（Operation not permitted），
    而仅仅锁住目录里的文件，拦不住这种目录级替换。
    """
    return _has_flag(app)


def set_lock(app, on, log=None):
    flag = "uchg" if on else "nouchg"
    done = 0
    # 解锁先解目录、加锁最后锁目录：目录一旦上了 uchg，里面的条目就增删不得了
    if not on:
        run(["/usr/bin/chflags", flag, app], timeout=60)
    for rel in LOCK_PATHS:
        p = os.path.join(app, rel)
        if not os.path.exists(p):
            continue
        rc, _, _ = run(["/usr/bin/chflags", "-R", flag, p], timeout=180)
        if rc == 0:
            done += 1
    if on:
        rc, _, _ = run(["/usr/bin/chflags", flag, app], timeout=60)
        if rc == 0:
            done += 1
            if log:
                log("已锁定副本目录：整包替换会被文件系统直接拒绝", "ok")
        elif log:
            log("目录锁定失败，微信仍可能整包替换它", "warn")
    elif log:
        log("已解除锁定，可以改写副本", "info")
    return done


# --- 自动更新防护 ---------------------------------------------------------
# Sparkle 的开关有两层：Info.plist 里的是「出厂默认值」，~/Library/Preferences/
# <BundleID>.plist 里的是「运行时值」，后者优先。微信界面里的开关写的是后者。
# 所以只改 Info.plist 没用——旧副本会带着历史偏好继续每 5 分钟检查一次，
# 而 Sparkle 装更新是目录级 rename 整包替换，uchg 锁内部文件根本拦不住。
# 必须两层一起关。偏好是按 Bundle ID 存的，所以副本之间互不影响。

SU_KEYS = ("SUEnableAutomaticChecks", "SUAutomaticallyUpdate")
SU_INTERVAL = 8640000  # 秒；100 天，等于长期不再检查


def su_prefs(bundle_id):
    """读某个 Bundle ID 的 Sparkle 运行时偏好。

    不能用 plutil -convert json：偏好里有 SULastCheckTime 这种日期类型，
    JSON 表示不了，转出来直接失败。走 xml1 + plistlib 最稳。
    """
    if not bundle_id:
        return {}
    cands = [
        os.path.expanduser("~/Library/Preferences/%s.plist" % bundle_id),
        # 万一副本是带沙箱跑的，偏好会被关进它自己的容器
        os.path.expanduser("~/Library/Containers/%s/Data/Library/Preferences/%s.plist"
                           % (bundle_id, bundle_id)),
    ]
    p = next((x for x in cands if os.path.exists(x)), None)
    if not p:
        return {}
    rc, out, _ = run(["/usr/bin/plutil", "-convert", "xml1", "-o", "-", p], timeout=10)
    if rc != 0 or not out:
        return {}
    try:
        data = plistlib.loads(out.encode("utf-8", "replace"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def as_bool(v):
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v)
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes")
    return None


def auto_update_state(app, bundle_id):
    """off = 已关死；risky = 还会自己检查并安装更新；unknown = 读不到。"""
    prefs = su_prefs(bundle_id)
    vals = []
    for k in SU_KEYS:
        v = as_bool(prefs.get(k))
        if v is None:
            v = as_bool(plist_get(app, k))
        vals.append(v)
    if all(v is None for v in vals):
        return "unknown"
    return "risky" if any(vals) else "off"


def su_disable(bundle_id, log=None):
    """把自动更新的运行时偏好也关掉。副本没运行时会话里更稳。"""
    if not bundle_id:
        return False
    ok = True
    for k in SU_KEYS:
        rc, _, _ = run(["/usr/bin/defaults", "write", bundle_id, k, "-bool", "false"], timeout=10)
        ok = ok and rc == 0
    run(["/usr/bin/defaults", "write", bundle_id, "SUScheduledCheckInterval",
         "-int", str(SU_INTERVAL)], timeout=10)
    # 触发一次读，逼 cfprefsd 立刻落盘，避免进程退出时用内存旧值盖回去
    run(["/usr/bin/defaults", "read", bundle_id, "SUEnableAutomaticChecks"], timeout=10)
    if log:
        log("已写入关闭偏好（注意：微信启动后 5 秒内会自己改回来，这层挡不住）" if ok
            else "运行时偏好写入失败，可能需要在副本界面里手动关闭自动更新",
            "info" if ok else "warn")
    return ok


def clear_prefs(bundle_id, log=None):
    """删掉副本留下的偏好文件，避免删除后还残余 <BundleID>.plist。"""
    if not bundle_id:
        return
    p = os.path.expanduser("~/Library/Preferences/%s.plist" % bundle_id)
    if not os.path.exists(p):
        return
    run(["/usr/bin/defaults", "delete", bundle_id], timeout=10)
    if not os.path.exists(p) and log:
        log("已清理偏好文件 %s.plist" % bundle_id, "info")


def version_key(v):
    try:
        return tuple(int(x) for x in re.split(r"[._-]", str(v)) if x.isdigit())
    except Exception:  # noqa: BLE001
        return ()


def best_source(log=None):
    """挑一个用来复制新副本的官方包：官方备份里版本最高的，否则用 /Applications 里的原版。"""
    cands = []
    for p in sorted(glob.glob(os.path.join(SOURCES, "*.app"))):
        v = plist_get(p, "CFBundleShortVersionString")
        if v:
            cands.append((version_key(v), p, v))
    if os.path.isdir(ORIGIN):
        v = plist_get(ORIGIN, "CFBundleShortVersionString")
        if v:
            cands.append((version_key(v), ORIGIN, v))
    if not cands:
        return None, None
    cands.sort(key=lambda t: t[0])
    _, path, ver = cands[-1]
    if log and path != ORIGIN:
        log("使用官方备份包 %s（%s）" % (os.path.basename(path), ver), "info")
    return path, ver


def is_copy_path(path):
    rp = os.path.realpath(path)
    if not rp.startswith(APP_ROOT + "/") or rp == os.path.realpath(ORIGIN):
        return False
    name = os.path.basename(rp)
    if not (name.startswith("WeChat") and name.endswith(".app")):
        return False
    suffix = name[len("WeChat"):-len(".app")]
    return suffix.isdigit()


def bundle_for_suffix(suffix):
    return ORIGIN_BUNDLE + str(suffix)


ICON_SIZES = [(16, "icon_16x16"), (32, "icon_16x16@2x"), (32, "icon_32x32"),
              (64, "icon_32x32@2x"), (128, "icon_128x128"), (256, "icon_128x128@2x"),
              (256, "icon_256x256"), (512, "icon_256x256@2x"),
              (512, "icon_512x512"), (1024, "icon_512x512@2x")]


def icns_from_png(png, out_icns):
    tmp = tempfile.mkdtemp(prefix="wdbicon")
    iconset = os.path.join(tmp, "AppIcon.iconset")
    os.makedirs(iconset)
    for size, name in ICON_SIZES:
        run(["/usr/bin/sips", "-z", str(size), str(size), png,
             "--out", os.path.join(iconset, name + ".png")], timeout=60)
    rc, _, err = run(["/usr/bin/iconutil", "-c", "icns", iconset, "-o", out_icns], timeout=120)
    shutil.rmtree(tmp, ignore_errors=True)
    return rc == 0, err


def icon_paths(app):
    res = os.path.join(app, "Contents/Resources")
    return {
        "res": res,
        "icns": os.path.join(res, "AppIcon.icns"),
        "orig": os.path.join(res, "AppIcon.orig.icns"),
        "custom": os.path.join(res, "AppIcon.custom.icns"),
    }


def resign_quiet(app, keep_lock=False):
    """ad-hoc 重签副本。注意：不能带 sandbox entitlements——
    ad-hoc 签名无法承载沙箱，带上后 app 会启动即退出。"""
    run(["/usr/bin/xattr", "-cr", app], timeout=120)
    rc, _, _ = run(["/usr/bin/codesign", "--force", "--deep", "--sign", "-", app], timeout=300)
    rc2, _, _ = run(["/usr/bin/codesign", "--verify", "--deep", "--strict", app], timeout=120)
    if rc2 != 0:
        run(["/usr/bin/codesign", "--force", "--deep", "--sign", "-", app], timeout=300)
        rc2, _, _ = run(["/usr/bin/codesign", "--verify", "--deep", "--strict", app], timeout=120)
    if keep_lock:
        set_lock(app, True)
    return rc2 == 0


def apply_icon(app, icns_src_or_none, restore=False):
    """把 icns 装进副本；icns_src_or_none 为 None 且 restore=True 时还原官方图标。"""
    p = icon_paths(app)
    plist = os.path.join(app, "Contents/Info.plist")
    was_locked = is_locked(app)
    if was_locked:
        set_lock(app, False)
    if not os.path.exists(p["orig"]) and os.path.exists(p["icns"]):
        shutil.copy2(p["icns"], p["orig"])
    if restore:
        if not os.path.exists(p["orig"]):
            if was_locked:
                set_lock(app, True)
            return True, "已是官方图标"
        shutil.copy2(p["orig"], p["icns"])
        for f in (p["custom"], p["orig"]):
            if os.path.exists(f):
                os.remove(f)
        run(["/usr/libexec/PlistBuddy", "-c", "Set :CFBundleIconFile AppIcon", plist], timeout=10)
    else:
        shutil.copy2(icns_src_or_none, p["icns"])
        shutil.copy2(icns_src_or_none, p["custom"])
        run(["/usr/libexec/PlistBuddy", "-c", "Delete :CFBundleIconName", plist], timeout=10)
        run(["/usr/libexec/PlistBuddy", "-c", "Set :CFBundleIconFile AppIcon", plist], timeout=10)
    ok = resign_quiet(app)
    if was_locked:
        set_lock(app, True)
    run(["/usr/bin/touch", app], timeout=10)
    run(["/usr/bin/killall", "Dock"], timeout=15)
    return ok, "" if ok else "签名校验失败"


def badge_icns_for(suffix):
    """返回内置编号角标 icns 路径；没有则返回 None"""
    if not str(suffix).isdigit():
        return None
    png = os.path.join(HERE, "icons", "badge-%s.png" % suffix)
    if not os.path.exists(png):
        return None
    out = os.path.join(tempfile.mkdtemp(prefix="wdbbadge"), "badge.icns")
    ok, _ = icns_from_png(png, out)
    return out if ok else None



def next_suffix():
    used = []
    for p in glob.glob(APP_ROOT + "/WeChat*.app"):
        n = os.path.basename(p)[len("WeChat"):-len(".app")]
        if n.isdigit():
            used.append(int(n))
    i = 2
    while i in used:
        i += 1
    return str(i)


def build_state(force=False):
    if not force and STATE_CACHE["data"] and time.time() - STATE_CACHE["at"] < 4:
        return STATE_CACHE["data"]

    origin = {
        "path": ORIGIN,
        "exists": os.path.isdir(ORIGIN),
        "version": None,
        "bundleId": None,
    }
    if origin["exists"]:
        origin["version"] = plist_get(ORIGIN, "CFBundleShortVersionString")
        origin["bundleId"] = plist_get(ORIGIN, "CFBundleIdentifier")

    copies = []
    # 可用的最高官方版本：副本低于它才算「可更新」
    _, best_ver = best_source()
    for p in sorted(glob.glob(APP_ROOT + "/WeChat*.app")):
        if not is_copy_path(p):
            continue
        suffix = os.path.basename(p)[len("WeChat"):-len(".app")]
        h = copy_health(p)
        ver = plist_get(p, "CFBundleShortVersionString")
        # 数据目录按“应该有的”Bundle ID 推断：副本被官方更新覆盖后
        # 当前 ID 会变回原版，但它的数据仍在 com.tencent.xinWeChat<suffix> 里
        expected = bundle_for_suffix(suffix)
        cdir = container_of(expected)
        ip = icon_paths(p)
        try:
            icon_v = int(os.path.getmtime(ip["icns"]))
        except OSError:
            icon_v = 0
        copies.append({
            "name": os.path.basename(p)[:-4],
            "suffix": suffix,
            "path": p,
            "version": ver,
            "bundleId": h["bundleId"],
            "expectedBundleId": expected,
            "valid": h["valid"],
            "adhoc": h["adhoc"],
            "official": h["official"],
            "hijacked": h["hijacked"],
            "locked": h["locked"],
            "dirLocked": h["dirLocked"],
            "team": h["team"],
            "running": is_running(p),
            "container": cdir,
            "hasData": os.path.isdir(cdir),
            "stale": bool(ver and best_ver and version_key(ver) < version_key(best_ver)),
            "autoUpdate": auto_update_state(p, expected),
            "iconV": icon_v,
            "customIcon": os.path.exists(ip["custom"]),
        })

    data = {
        "origin": origin,
        "copies": copies,
        "sourceVersion": best_ver,
        "nextSuffix": next_suffix(),
        "writable": os.access(APP_ROOT, os.W_OK),
        "runningCount": len([c for c in copies if c["running"]]),
        "home": os.path.expanduser("~"),
    }
    STATE_CACHE["data"] = data
    STATE_CACHE["at"] = time.time()
    return data


class Job(object):
    def __init__(self, action):
        self.id = uuid.uuid4().hex[:12]
        self.action = action
        self.logs = []
        self.done = False
        self.ok = False
        self.error = None
        self.started = time.time()

    def add(self, text, level="info"):
        self.logs.append({"t": round(time.time() - self.started, 2), "level": level, "text": text})

    def step(self, cmd, timeout=900, check=True):
        self.add("$ " + " ".join(cmd), "cmd")
        rc, out, err = run(cmd, timeout=timeout)
        for line in (out.splitlines() + err.splitlines())[:40]:
            if line.strip():
                self.add("  " + line.strip(), "out")
        if check and rc != 0:
            raise RuntimeError("命令失败 (exit %d): %s" % (rc, " ".join(cmd[:2])))
        return rc, out, err


def job_get(jid):
    with JOBS_LOCK:
        j = JOBS.get(jid)
        if not j:
            return None
        return {
            "id": j.id, "action": j.action, "done": j.done, "ok": j.ok,
            "error": j.error, "logs": j.logs[-200:],
        }


def discard_bundle(job, path):
    """删掉一个旧包。官方签名的包受系统「App 管理」保护，逐文件删除可能被拒，
    此时退化为整体移动到临时目录（同卷 rename，不受限制）。"""
    rc, _, _ = run(["/bin/rm", "-rf", path], timeout=900)
    if rc == 0 and not os.path.exists(path):
        return True
    dest = os.path.join(tempfile.gettempdir(), "wdb_trash")
    os.makedirs(dest, exist_ok=True)
    tgt = os.path.join(dest, os.path.basename(path) + "." + uuid.uuid4().hex[:6])
    rc2, _, _ = run(["/bin/mv", path, tgt], timeout=180)
    if rc2 == 0:
        job.add("旧包受系统保护无法直接删除，已移到 %s（可手动清理）" % tgt, "warn")
        return True
    return False


def build_copy(job, target, suffix, src=None, custom_icns=None):
    """在 target 处从官方包重建一个可用的副本。

    关键点：绝不在官方签名的包上原地修改——系统会以 Operation not permitted
    拒绝，所以永远是「复制出一个新包再改」。
    """
    if src is None:
        src, ver = best_source(job.add)
    else:
        ver = plist_get(src, "CFBundleShortVersionString")
    if not src or not os.path.isdir(src):
        raise RuntimeError("找不到可用的官方微信包")
    if os.path.exists(target):
        raise RuntimeError("目标已存在：%s" % target)

    job.add("从 %s（%s）复制" % (os.path.basename(src), ver or "未知版本"), "info")
    job.step(["/usr/bin/ditto", src, target], timeout=1800)
    job.step(["/usr/bin/xattr", "-cr", target], check=False)

    plist = os.path.join(target, "Contents/Info.plist")
    bid = bundle_for_suffix(suffix)
    ok, err = plist_set(target, "CFBundleIdentifier", bid)
    if not ok:
        raise RuntimeError("写入 Bundle ID 失败：" + err)
    job.add("Bundle ID = %s" % bid, "ok")

    # 关掉副本的自动更新：微信更新器会整包替换，就地抹掉我们做的所有改动
    for k in ("SUEnableAutomaticChecks", "SUAutomaticallyUpdate"):
        run(["/usr/libexec/PlistBuddy", "-c", "Delete :" + k, plist], timeout=10)
        run(["/usr/libexec/PlistBuddy", "-c", "Add :" + k + " bool false", plist], timeout=10)
    job.add("已关闭该副本的自动更新", "ok")

    icns = custom_icns or badge_icns_for(suffix)
    if icns:
        ip = icon_paths(target)
        if os.path.exists(ip["icns"]) and not os.path.exists(ip["orig"]):
            shutil.copy2(ip["icns"], ip["orig"])   # 留一份官方图标，供“恢复默认”用
        shutil.copy2(icns, ip["res"] + "/AppIcon.icns")
        shutil.copy2(icns, ip["res"] + "/AppIcon.custom.icns")
        run(["/usr/libexec/PlistBuddy", "-c", "Delete :CFBundleIconName", plist], timeout=10)
        run(["/usr/libexec/PlistBuddy", "-c", "Set :CFBundleIconFile AppIcon", plist], timeout=10)
        job.add("图标已换成编号 %s 的配色" % suffix, "info")

    if not resign_quiet(target):
        raise RuntimeError("签名校验失败")
    job.add("ad-hoc 签名校验通过", "ok")

    set_lock(target, True, job.add)
    # Info.plist 里的开关只是默认值，这里把运行时偏好也一起关死
    su_disable(bid, job.add)
    # 签名换了，通知中心里的旧登记就失效了：重新登记，让它认新签名
    if run([LSREGISTER, "-f", target], timeout=60)[0] == 0:
        job.add("已在启动服务中重新登记（通知可以正常绑定）", "info")
    return target


def do_create(job, suffix):
    target = os.path.join(APP_ROOT, "WeChat%s.app" % suffix)
    if os.path.exists(target):
        raise RuntimeError("目标已存在：%s" % target)
    if not os.path.isdir(ORIGIN):
        raise RuntimeError("未找到官方微信 /Applications/WeChat.app")
    job.add("开始创建副本 WeChat%s.app" % suffix, "head")
    build_copy(job, target, suffix)
    run(["/usr/bin/open", target], timeout=20)
    job.add("已启动 %s，可以扫码登录了" % os.path.basename(target), "ok")
    return target


def do_resign(job, path):
    if not is_copy_path(path):
        raise RuntimeError("拒绝操作：这不是副本")
    if copy_health(path)["hijacked"]:
        raise RuntimeError("这个副本已被官方更新覆盖，请用「修复副本」而不是「修复签名」")
    job.add("解除文件锁定", "info")
    set_lock(path, False)
    job.add("重新清理扩展属性", "info")
    job.step(["/usr/bin/xattr", "-cr", path], check=False)
    job.step(["/usr/bin/codesign", "--force", "--deep", "--sign", "-", path], timeout=600)
    rc, _, _ = run(["/usr/bin/codesign", "--verify", "--deep", "--strict", path], timeout=120)
    if rc != 0:
        raise RuntimeError("签名校验失败")
    set_lock(path, True, job.add)
    suffix = os.path.basename(path)[len("WeChat"):-len(".app")]
    su_disable(bundle_for_suffix(suffix), job.add)
    # 重签后 CDHash 变了，通知中心的旧登记会失效，重新登记让它认新签名
    run([LSREGISTER, "-f", path], timeout=60)
    job.add("签名已修复", "ok")


def do_refresh(job, path):
    """用官方最新包重建这个副本。数据在容器里，不受影响。
    同时用于修复「被官方自动更新覆盖」的副本。"""
    if not is_copy_path(path):
        raise RuntimeError("拒绝操作：这不是副本")
    suffix = os.path.basename(path)[len("WeChat"):-len(".app")]
    health = copy_health(path)
    if health["hijacked"]:
        job.add("检测到该副本已被官方更新整包覆盖，将重建为独立副本", "warn")

    job.add("解除文件锁定", "info")
    set_lock(path, False)
    job.add("退出副本进程", "info")
    if not quit_app(path):
        raise RuntimeError("无法退出副本，请手动退出后重试")

    custom = None
    srcp = icon_paths(path)
    if os.path.exists(srcp["custom"]):
        keep = tempfile.mkdtemp(prefix="wdbkeep")
        custom = os.path.join(keep, "custom.icns")
        shutil.copy2(srcp["custom"], custom)
        job.add("保留了自定义图标，稍后重新应用", "info")

    old = path + ".old"
    if os.path.exists(old):
        discard_bundle(job, old)
    job.step(["/bin/mv", path, old], timeout=180)
    job.add("旧包已移开，开始重建", "info")
    try:
        build_copy(job, path, suffix, custom_icns=custom)
    except Exception:
        job.add("重建失败，正在回滚", "err")
        if os.path.exists(path):
            discard_bundle(job, path)
        run(["/bin/mv", old, path], timeout=180)
        set_lock(path, health["locked"])
        raise
    discard_bundle(job, old)
    job.add("已重建到 " + (plist_get(path, "CFBundleShortVersionString") or "最新版"), "ok")
    run(["/usr/bin/open", path], timeout=20)


def wipe_container(job, cdir):
    """清空一个副本的聊天数据。

    ~/Library/Containers/<id> 这个根目录归系统容器管理器管，普通进程删不掉
    （连 metadata.plist 都动不了，报 Operation not permitted）。
    但根目录下面的 Data 是可以删的——删掉 Data 就等于重置账号，
    下次启动微信会重建一个空的，效果与删除容器一致。
    """
    if not os.path.isdir(cdir):
        return True
    rc, _, _ = run(["/bin/rm", "-rf", cdir], timeout=600)
    if rc == 0 and not os.path.exists(cdir):
        job.add("容器数据已删除（下次登录需重新扫码验证）", "warn")
        return True

    cleared = 0
    try:
        entries = os.listdir(cdir)
    except OSError as e:
        job.add("无法读取容器目录：%s" % e, "err")
        return False
    for name in entries:
        if name.startswith(".com.apple.containermanagerd"):
            continue
        rc2, _, _ = run(["/bin/rm", "-rf", os.path.join(cdir, name)], timeout=600)
        if rc2 == 0:
            cleared += 1
    empty = not any(not n.startswith(".com.apple.containermanagerd")
                    for n in os.listdir(cdir))
    if empty:
        job.add("聊天数据已清空（容器空壳由系统保留，不影响使用）", "warn")
        return True
    job.add("数据目录受系统保护未能完全清空，可手动在访达中删除：%s" % cdir, "err")
    return False


def do_remove(job, path, delete_data):
    if not is_copy_path(path):
        raise RuntimeError("拒绝操作：这不是副本")
    suffix = os.path.basename(path)[len("WeChat"):-len(".app")]
    bid = bundle_for_suffix(suffix)
    job.add("解除文件锁定", "info")
    set_lock(path, False)
    job.add("退出副本进程", "info")
    quit_app(path)
    # 必须先反注册再删：路径还在时 -u 才生效，删完就只剩指向空气的登记了
    if run([LSREGISTER, "-u", path], timeout=60)[0] == 0:
        job.add("已从启动服务注销", "info")
    if not discard_bundle(job, path):
        raise RuntimeError("无法删除副本，可能被系统占用")
    job.add("应用已删除", "ok")
    if delete_data and bid:
        cdir = container_of(bid)
        if os.path.isdir(cdir):
            wipe_container(job, cdir)
        else:
            job.add("没有找到聊天数据目录，无需清理", "info")
    if bid:
        clear_prefs(bid, job.add)


def do_guard(job, path):
    """让这个副本不可能被官方更新整包替换。

    先说清一件事：微信每次启动都会自己把「检查更新」重新打开 —— 实测退出后把偏好写成 0，
    启动 5 秒内就变回 1、间隔也改回 300 秒。开关这一层是关不掉的，写 plist 也没用
    （SUFeedURL 是代码里动态传的，Info.plist 里压根没有这个键）。

    所以真正的防线不是关开关，而是给副本目录本身加 uchg：Sparkle 装更新必须先
    「rename 旧包」才能把新包放进来，而目录带 uchg 时这一步会被内核直接拒绝。
    锁内部文件只能防就地改写，拦不住目录级替换，这是之前判断失误的地方。
    """
    if not is_copy_path(path):
        raise RuntimeError("拒绝操作：这不是副本")
    suffix = os.path.basename(path)[len("WeChat"):-len(".app")]
    bid = bundle_for_suffix(suffix)

    before = auto_update_state(path, bid)
    already = is_dir_locked(path)
    job.add("当前自动更新：%s" % {"off": "已关闭", "risky": "开着（微信会定期检查）",
                                  "unknown": "读不到"}.get(before, before), "info")
    if before == "off" and already:
        job.add("自动更新已关闭，副本目录也已上锁，无需改动", "ok")
        return

    was_running = is_running(path)
    if was_running:
        job.add("先退出副本（它运行时会抢着把偏好改回去）", "info")
        if not quit_app(path, job.add):
            raise RuntimeError("无法退出副本，请手动退出后重试")
        time.sleep(1.5)

    # 第一层：尽量把偏好关掉。微信下次启动可能又打开，所以这层只是加分项。
    su_disable(bid, job.add)

    # 第二层（真正的防线）：锁内部文件 + 锁副本目录
    if not already:
        job.add("给副本目录本身加锁 —— 这一步才是真正挡住整包替换的", "info")
    set_lock(path, True, job.add)
    if not is_dir_locked(path):
        raise RuntimeError("目录锁定失败，副本仍可能被整包替换")

    if was_running:
        run(["/usr/bin/open", path], timeout=20)
        job.add("已重新启动副本", "ok")
        # 微信启动 5 秒内就会把「检查更新」改回 1，等够再复查，免得又报一个假成功
        time.sleep(8)

    after = auto_update_state(path, bid)
    if after == "off":
        job.add("自动更新偏好已关闭，副本目录也已上锁", "ok")
    else:
        job.add("开关又被微信自己打开了（启动后几秒内就会，间隔 5 分钟）—— 这一层关不掉，别指望它",
                "warn")
    job.add("副本目录已上锁：即使它下载了新版本，也无法替换这个副本 —— 这才是真正的防线", "ok")


def do_icon(job, path, mode, data=None):
    if not is_copy_path(path):
        raise RuntimeError("拒绝操作：这不是副本")
    if copy_health(path)["hijacked"]:
        raise RuntimeError("这个副本已被官方更新覆盖，请先点「修复副本」再改图标")
    suffix = "".join(ch for ch in os.path.basename(path)[6:-4] if ch.isalnum())
    if mode == "restore":
        job.add("恢复官方图标", "info")
        ok, msg = apply_icon(path, None, restore=True)
        if not ok:
            raise RuntimeError(msg or "签名校验失败")
        job.add("已恢复官方图标", "ok")
        return

    if mode == "badge":
        icns = badge_icns_for(suffix)
        if not icns:
            raise RuntimeError("没有 %s 对应的内置角标（仅支持 2-9）" % suffix)
        job.add("使用编号角标 %s" % suffix, "info")
    else:
        if not data:
            raise RuntimeError("没有收到图片数据")
        raw = data.split(",", 1)[-1]
        tmpdir = tempfile.mkdtemp(prefix="wdbup")
        src = os.path.join(tmpdir, "src")
        with open(src, "wb") as f:
            f.write(base64.b64decode(raw))
        png = os.path.join(tmpdir, "icon.png")
        rc, _, err = run(["/usr/bin/sips", "-s", "format", "png", "-Z", "1024", src,
                          "--out", png], timeout=120)
        if rc != 0 or not os.path.exists(png):
            raise RuntimeError("图片无法解析：" + (err or "格式不支持"))
        job.add("图片已转换为 PNG", "info")
        icns = os.path.join(tmpdir, "icon.icns")
        ok, err = icns_from_png(png, icns)
        if not ok:
            raise RuntimeError("生成 icns 失败：" + err)

    job.add("写入图标并重新签名", "info")
    ok, msg = apply_icon(path, icns)
    if not ok:
        raise RuntimeError(msg or "签名校验失败")
    # 重签后同步刷新启动服务，通知身份跟着新签名走
    run([LSREGISTER, "-f", path], timeout=60)
    job.add("图标已更新（Dock 已刷新）", "ok")


def run_job(jid):
    with JOBS_LOCK:
        job = JOBS[jid]
    try:
        job.add("任务开始：%s" % job.action, "head")
        if job.action == "create":
            do_create(job, job.params["suffix"])
        elif job.action == "resign":
            do_resign(job, job.params["path"])
        elif job.action == "refresh" or job.action == "repair":
            do_refresh(job, job.params["path"])
        elif job.action == "guard":
            do_guard(job, job.params["path"])
        elif job.action == "remove":
            do_remove(job, job.params["path"], job.params.get("deleteData", False))
        elif job.action == "icon_badge":
            do_icon(job, job.params["path"], "badge")
        elif job.action == "icon_file":
            do_icon(job, job.params["path"], "file", job.params.get("data"))
        elif job.action == "icon_restore":
            do_icon(job, job.params["path"], "restore")
        elif job.action == "launch":
            run(["/usr/bin/open", job.params["path"]], timeout=20)
            job.add("已启动", "ok")
        elif job.action == "quit":
            pids = running_pids(job.params["path"])
            if pids:
                job.add("正在结束进程：%s" % ", ".join(str(p) for p in pids), "info")
            else:
                job.add("没有发现正在运行的进程", "info")
            ok = quit_app(job.params["path"])
            job.add("已退出" if ok else "仍有进程未退出，可再点一次", "ok" if ok else "warn")
        job.ok = True
    except Exception as e:  # noqa: BLE001
        job.error = str(e)
        job.add(str(e), "err")
    finally:
        job.done = True
        job.add("任务结束", "head")
        STATE_CACHE["at"] = 0


class Handler(BaseHTTPRequestHandler):
    server_version = "wechat-dualbox/1.0"

    def log_message(self, *args):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        raw = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _auth(self):
        return self.headers.get("X-Token") == TOKEN

    def do_GET(self):
        from urllib.parse import urlparse
        u = urlparse(self.path)
        p = u.path
        if p in ("/", "/index.html"):
            fp = os.path.join(WEB, "index.html")
            if not os.path.exists(fp):
                return self._send(500, "ui missing", "text/plain")
            with open(fp, "rb") as f:
                return self._send(200, f.read(), "text/html; charset=utf-8")
        if p == "/api/ping":
            LAST_PING["at"] = time.time()
            LAST_PING["hit"] = True
            return self._send(200, json.dumps({"ok": True}))
        if p == "/api/icon":
            from urllib.parse import parse_qs
            q = parse_qs(u.query)
            if q.get("t", [""])[0] != TOKEN:
                return self._send(403, "forbidden", "text/plain")
            app = q.get("path", [""])[0]
            if not is_copy_path(app):
                return self._send(404, "not found", "text/plain")
            icns = icon_paths(app)["icns"]
            if not os.path.exists(icns):
                return self._send(404, "no icon", "text/plain")
            key = "%s_%d" % (os.path.basename(app), int(os.path.getmtime(icns)))
            out = os.path.join(ICON_CACHE, key + ".png")
            if not os.path.exists(out):
                run(["/usr/bin/sips", "-s", "format", "png", "-Z", "128", icns, "--out", out], timeout=30)
            if not os.path.exists(out):
                return self._send(404, "convert failed", "text/plain")
            with open(out, "rb") as f:
                return self._send(200, f.read(), "image/png")
        if not self._auth():
            return self._send(403, json.dumps({"error": "forbidden"}))
        if p == "/api/state":
            return self._send(200, json.dumps(build_state(force=u.query.find("force") >= 0)))
        if p.startswith("/api/job"):
            from urllib.parse import parse_qs
            jid = parse_qs(u.query).get("id", [""])[0]
            j = job_get(jid)
            if not j:
                return self._send(404, json.dumps({"error": "no job"}))
            return self._send(200, json.dumps(j))
        return self._send(404, json.dumps({"error": "not found"}))

    def do_POST(self):
        from urllib.parse import urlparse
        p = urlparse(self.path).path
        if not self._auth():
            return self._send(403, json.dumps({"error": "forbidden"}))
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except Exception:  # noqa: BLE001
            return self._send(400, json.dumps({"error": "bad json"}))
        if p == "/api/action":
            action = body.get("action")
            if action not in ("create", "resign", "refresh", "repair", "remove", "launch", "quit",
                              "guard", "icon_badge", "icon_file", "icon_restore"):
                return self._send(400, json.dumps({"error": "unknown action"}))
            if action == "create":
                suffix = str(body.get("suffix") or next_suffix())
                if not re.match(r"^[A-Za-z0-9]{1,3}$", suffix):
                    return self._send(400, json.dumps({"error": "后缀只能是 1-3 位字母或数字"}))
            job = Job(action)
            job.params = body
            with JOBS_LOCK:
                JOBS[job.id] = job
            threading.Thread(target=run_job, args=(job.id,), daemon=True).start()
            return self._send(200, json.dumps({"job": job.id}))
        if p == "/api/reveal":
            path = body.get("path")
            if path and os.path.exists(path):
                run(["/usr/bin/open", "-R", path], timeout=20)
                return self._send(200, json.dumps({"ok": True}))
            return self._send(404, json.dumps({"error": "not found"}))
        if p == "/api/openurl":
            path = body.get("path")
            if path and os.path.isdir(path):
                run(["/usr/bin/open", path], timeout=20)
                return self._send(200, json.dumps({"ok": True}))
            return self._send(404, json.dumps({"error": "not found"}))
        return self._send(404, json.dumps({"error": "not found"}))


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


PARENT_PID = os.getppid()
WATCHDOG_OFF = os.environ.get("WDB_NO_WATCHDOG") == "1" or "--no-watchdog" in sys.argv


def watchdog():
    """只在外壳真的退出后才自尽。

    不能靠页面心跳判断存活：WKWebView 切到后台会暂停 JS 定时器，
    心跳一断就把服务杀掉，用户切回来点任何按钮都会得到 Load failed。
    改成盯父进程；心跳只作为 30 分钟的兜底。
    """
    while True:
        time.sleep(3)
        if WATCHDOG_OFF:
            continue
        if os.getppid() != PARENT_PID:
            os._exit(0)
        if LAST_PING["hit"] and time.time() - LAST_PING["at"] > 1800:
            os._exit(0)


def main():
    url_file = None
    if "--url-file" in sys.argv:
        url_file = sys.argv[sys.argv.index("--url-file") + 1]
    port = free_port()
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    url = "http://127.0.0.1:%d/?t=%s" % (port, TOKEN)
    if url_file:
        with open(url_file, "w") as f:
            f.write(url)
    threading.Thread(target=watchdog, daemon=True).start()
    print("serving", url)
    srv.serve_forever()


if __name__ == "__main__":
    main()
