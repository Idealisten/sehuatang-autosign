#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
色花堂 (sehuatang.net) 自动后台签到工具
- 自动从本地 Chrome 提取登录 Cookies (包括 Discuz 认证与 Cloudflare cf_clearance)
- 自动识别验证码类型 (GoCaptcha: slide / drag / rotate) 并通过图像算法精准识别求解
- 遇到点选汉字验证码 (click) 自动刷新切换为滑块/拖拽/旋转验证码
- 自动完成每日签到并获取奖励统计
- 支持 macOS 原生系统通知
- 支持 launchd 后台定时任务和 daemon 守护进程模式
"""

import os
import re
import sys
import time
import json
import base64
import shutil
import socket
import sqlite3
import logging
import argparse
import tempfile
import subprocess
from pathlib import Path
from datetime import datetime, timedelta

import requests
from bs4 import BeautifulSoup
import cv2
import numpy as np
import pycookiecheat

# 基础配置
DEFAULT_DOMAIN = "https://www.sehuatang.net"
FORUM_URL = f"{DEFAULT_DOMAIN}/forum.php"
SIGN_PAGE_URL = f"{DEFAULT_DOMAIN}/plugin.php?id=dd_sign:index"
CAPTCHA_URL = f"{DEFAULT_DOMAIN}/misc.php?mod=captcha"
# 2026-12 论坛改版后的新版 SiteCaptcha 验证码接口（需要 scene=sign）
CAPTCHA_GET_URL = f"{DEFAULT_DOMAIN}/misc.php?mod=captcha&scene=sign&action=get"
CAPTCHA_CHECK_URL = f"{DEFAULT_DOMAIN}/misc.php?mod=captcha&scene=sign&action=check"
DO_SIGN_URL = f"{DEFAULT_DOMAIN}/plugin.php?id=dd_sign&ac=sign_v2"

DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36"
)

LOG_FILE = Path(__file__).resolve().parent / "sehuatang_sign.log"

# 配置日志记录器
logger = logging.getLogger("SehuatangSign")
logger.setLevel(logging.INFO)

formatter = logging.Formatter(
    "[%(asctime)s] [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
)

# 控制台输出
console_handler = logging.StreamHandler(sys.stdout)
console_handler.setFormatter(formatter)
logger.addHandler(console_handler)

# 文件输出
file_handler = logging.FileHandler(LOG_FILE, encoding="utf-8")
file_handler.setFormatter(formatter)
logger.addHandler(file_handler)


CONFIG_FILE = Path(__file__).resolve().parent / "config.json"
USER_CONFIG_FILE = Path.home() / ".sehuatang/config.json"
STATE_FILE = Path(__file__).resolve().parent / "sign_state.json"
USER_STATE_FILE = Path.home() / ".sehuatang/sign_state.json"
COOKIES_FILE = Path(__file__).resolve().parent / "cookies.json"
USER_COOKIES_FILE = Path.home() / ".sehuatang/cookies.json"

# 论坛（Discuz）按北京时间切换“每日签到”的日期，与电脑本地时区无关。
# 用户可能在不同时区使用电脑，因此签到日期必须以论坛服务器日期为准。
try:
    from zoneinfo import ZoneInfo

    FORUM_TZ = ZoneInfo("Asia/Shanghai")
except Exception:  # pragma: no cover
    FORUM_TZ = None

# 从服务器响应头 Date 解析出的论坛当天日期 (YYYY-MM-DD)，优先级最高
_SERVER_TODAY = ""


def set_server_today_from_headers(resp):
    """从 HTTP 响应头 Date 提取论坛服务器当天的日期（按北京时间）"""
    global _SERVER_TODAY
    try:
        from email.utils import parsedate_to_datetime

        raw = resp.headers.get("Date")
        if not raw:
            return
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            return
        if FORUM_TZ is not None:
            dt = dt.astimezone(FORUM_TZ)
        _SERVER_TODAY = dt.strftime("%Y-%m-%d")
    except Exception:
        pass


def forum_today_str() -> str:
    """
    返回论坛当前“签到日”的日期字符串 (YYYY-MM-DD)。
    优先使用服务器 Date 头；否则按北京时间计算，避免跨时区漏签。
    """
    if _SERVER_TODAY:
        return _SERVER_TODAY
    if FORUM_TZ is not None:
        return datetime.now(FORUM_TZ).strftime("%Y-%m-%d")
    return datetime.now().strftime("%Y-%m-%d")


def get_last_signed_date() -> str:
    """获取本地记录的最后一次成功签到日期 (YYYY-MM-DD)"""
    for p in [USER_STATE_FILE, STATE_FILE]:
        if p.exists():
            try:
                with open(p, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    return data.get("last_signed_date", "")
            except Exception:
                pass
    return ""


def save_signed_state(username: str):
    """保存今日签到成功状态（日期以论坛服务器日期为准，而非电脑本地日期）"""
    today_str = forum_today_str()
    local_now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    data = {
        "last_signed_date": today_str,
        "username": username,
        "updated_at": local_now,
        "local_updated_at": local_now,
        "tz": str(datetime.now().astimezone().tzinfo),
    }
    for p in [STATE_FILE, USER_STATE_FILE]:
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            with open(p, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
        except Exception as e:
            logger.debug(f"保存签到状态文件 {p} 出错: {e}")


def load_config() -> dict:
    """加载配置信息 (从当前目录或 ~/.sehuatang/config.json)"""
    config = {}
    for p in [CONFIG_FILE, USER_CONFIG_FILE]:
        if p.exists():
            try:
                with open(p, "r", encoding="utf-8") as f:
                    config.update(json.load(f))
            except Exception as e:
                logger.warning(f"读取配置文件 {p} 出错: {e}")

    # 支持环境变量覆盖
    if "BARK_KEY" in os.environ:
        config["bark_key"] = os.environ["BARK_KEY"]
    if "BARK_SERVER" in os.environ:
        config["bark_server"] = os.environ["BARK_SERVER"]
    return config


def send_macos_notification(title: str, message: str, subtitle: str = ""):
    """发送 macOS 原生通知"""
    try:
        sub_part = f'subtitle "{subtitle}"' if subtitle else ""
        cmd = f'display notification "{message}" with title "{title}" {sub_part}'
        subprocess.run(["osascript", "-e", cmd], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        logger.debug(f"发送系统通知失败: {e}")


def send_bark_notification(title: str, message: str, subtitle: str = "", bark_key: str = None, bark_server: str = None) -> bool:
    """发送 Bark iOS 客户端通知推送"""
    config = load_config()
    key = bark_key or config.get("bark_key", "")
    server = bark_server or config.get("bark_server", "https://api.day.app")

    if not key:
        return False

    key = str(key).strip()
    server = str(server).strip().rstrip("/")

    # 判断 key 是否本身就是完整 URL
    if key.startswith("http://") or key.startswith("https://"):
        target_url = key
    else:
        target_url = f"{server}/{key}"

    payload = {
        "title": title,
        "body": message,
        "group": "色花堂",
        "icon": "https://www.sehuatang.net/favicon.ico",
    }
    if subtitle:
        payload["subtitle"] = subtitle

    explicit_proxy = (os.environ.get("SEHUATANG_HTTP_PROXY") or config.get("http_proxy") or "").strip()
    try:
        if explicit_proxy:
            s = requests.Session()
            s.trust_env = False
            s.proxies = {"http": explicit_proxy, "https": explicit_proxy}
            resp = s.post(target_url, json=payload, timeout=8)
        else:
            resp = requests.post(target_url, json=payload, timeout=8)
        if resp.status_code == 200:
            res_json = resp.json()
            if res_json.get("code") == 200:
                logger.info(f"📱 Bark 消息推送成功: 【{title}】{message}")
                return True
        logger.warning(f"Bark 推送响应非 200: HTTP {resp.status_code} - {resp.text}")
        return False
    except requests.exceptions.ProxyError as e:
        logger.warning(f"Bark 推送遭遇代理异常 ({e})，切换为直连模式重试...")
        try:
            s = requests.Session()
            s.trust_env = False
            resp = s.post(target_url, json=payload, timeout=8)
            if resp.status_code == 200 and resp.json().get("code") == 200:
                logger.info(f"📱 Bark 直连推送成功: 【{title}】{message}")
                return True
        except Exception as e2:
            logger.error(f"Bark 直连推送失败: {e2}")
            return False
    except Exception as e:
        logger.error(f"Bark 推送失败: {e}")
        return False


def notify_user(title: str, message: str, subtitle: str = "", notify_macos: bool = True) -> bool:
    """统一通知分发：系统通知 + Bark 远程推送。返回 Bark 是否推送成功。"""
    if notify_macos:
        send_macos_notification(title, message, subtitle)
    return send_bark_notification(title, message, subtitle)


def get_chrome_user_agent() -> str:
    """尝试获取本机安装的 Chrome 真实主版本号构造 UA"""
    try:
        chrome_bin = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
        if os.path.exists(chrome_bin):
            out = subprocess.check_output([chrome_bin, "--version"]).decode("utf-8").strip()
            # 输出例如: Google Chrome 156.0.8078.73
            parts = out.split()
            if len(parts) >= 3:
                version = parts[2]
                major = version.split(".")[0]
                return (
                    f"Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    f"AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
                )
    except Exception:
        pass
    return DEFAULT_UA


def get_system_proxy_endpoint():
    """读取 macOS 系统代理配置，返回 (host, port)；无代理或非 macOS 返回 None"""
    if sys.platform != "darwin":
        return None
    try:
        out = subprocess.check_output(["scutil", "--proxy"], timeout=5).decode("utf-8", "replace")
    except Exception:
        return None
    if "HTTPEnable : 1" not in out and "HTTPSEnable : 1" not in out:
        return None
    host_m = re.search(r"(?:HTTPS|HTTP)Proxy\s*:\s*(\S+)", out)
    port_m = re.search(r"(?:HTTPS|HTTP)Port\s*:\s*(\d+)", out)
    if host_m and port_m:
        try:
            return host_m.group(1), int(port_m.group(1))
        except ValueError:
            return None
    return None


def is_local_proxy_dead() -> bool:
    """
    判断系统代理是否指向本机端口、但该端口并没有程序在监听。
    典型场景：Clash / Surge 等代理软件未启动或正在重启，此时所有请求都会 Connection refused。
    """
    endpoint = get_system_proxy_endpoint()
    if not endpoint:
        return False
    host, port = endpoint
    if host not in ("127.0.0.1", "localhost", "::1"):
        return False
    try:
        with socket.create_connection((host, port), timeout=1.5):
            return False
    except Exception:
        return True


def is_proxy_like_error(exc: Exception) -> bool:
    """判断异常是否属于“代理不可用”类错误（可切换直连恢复）"""
    if isinstance(exc, requests.exceptions.ProxyError):
        return True
    text = str(exc).lower()
    for kw in ("proxy", "tunnel connection failed", "connection refused", "failed to establish a new connection"):
        if kw in text:
            return True
    return False


def get_default_gateway() -> str:
    """读取默认路由网关 IP"""
    for cmd in (["/sbin/route", "-n", "get", "default"], ["route", "-n", "get", "default"]):
        try:
            out = subprocess.check_output(cmd, timeout=5, stderr=subprocess.DEVNULL).decode("utf-8", "replace")
            m = re.search(r"gateway:\s*([0-9.]+)", out)
            if m:
                return m.group(1)
        except Exception:
            continue
    return ""


def get_current_wifi_ssid() -> str:
    """
    尝试获取当前 Wi-Fi SSID。
    注意：macOS 新版可能因缺少定位权限而把 SSID 脱敏（<redacted>），此时函数返回空串。
    """
    try:
        out = subprocess.check_output(
            ["networksetup", "-getairportnetwork", "en0"], timeout=5, stderr=subprocess.DEVNULL
        ).decode("utf-8", "replace").strip()
        if ":" in out and "not associated" not in out.lower():
            ssid = out.split(":", 1)[1].strip()
            if ssid:
                return ssid
    except Exception:
        pass
    try:
        out = subprocess.check_output(["ipconfig", "getsummary", "en0"], timeout=5).decode("utf-8", "replace")
        m = re.search(r"^\s*SSID\s*:\s*(.+)$", out, re.M)
        if m:
            ssid = m.group(1).strip()
            if ssid and "redacted" not in ssid.lower():
                return ssid
    except Exception:
        pass
    return ""


def is_openwrt_gateway(gateway: str) -> bool:
    """探测默认网关是否为 OpenWrt/LuCI 路由器"""
    if not gateway:
        return False
    try:
        s = requests.Session()
        s.trust_env = False
        r = s.get(f"http://{gateway}/", timeout=4)
        t = r.text.lower()
        return ("luci" in t) or ("openwrt" in t)
    except Exception:
        return False


def probe_direct_connectivity(timeout: int = 12) -> bool:
    """
    真连接探测：不走系统代理直接访问论坛首页。
    只要能拿到任意 HTTP 响应（200 或 403 Cloudflare 验证页），就说明当前直连/透明代理链路可用。
    """
    try:
        s = requests.Session()
        s.trust_env = False
        s.headers.update({"User-Agent": DEFAULT_UA})
        r = s.get(FORUM_URL, timeout=timeout, allow_redirects=False)
        return r.status_code < 500
    except Exception:
        return False


def detect_transparent_proxy() -> tuple[bool, str]:
    """
    判断当前 Wi-Fi 是否存在透明代理（无需系统代理 / Shadowrocket）。
    依次检查：
      1. Wi-Fi SSID 名称是否含 openwrt（如 OpenWrt_5G / OpenWrt_2.4G）
      2. 默认网关是否为 OpenWrt/LuCI 路由器
      3. 真连接探测：绕过系统代理访问论坛，能拿到 HTTP 响应即说明透明代理可用
    """
    ssid = get_current_wifi_ssid()
    if ssid and "openwrt" in ssid.lower():
        return True, f"Wi-Fi 名称含 openwrt（{ssid}）"
    gw = get_default_gateway()
    if gw and is_openwrt_gateway(gw):
        return True, f"默认网关 {gw} 是 OpenWrt/LuCI 路由器"
    if probe_direct_connectivity():
        return True, "直连探测成功（透明代理链路可用）"
    return False, "未检测到透明代理"


def notify_failure_once_per_day(message: str, subtitle: str = "签到失败"):
    """定时任务失败时，每天最多推送一次告警，避免同样错误反复轰炸手机"""
    today_str = forum_today_str()
    state = {}
    for p in [STATE_FILE, USER_STATE_FILE]:
        if p.exists():
            try:
                with open(p, "r", encoding="utf-8") as f:
                    state = json.load(f)
                break
            except Exception:
                state = {}
    if state.get("last_failure_notified_date") == today_str:
        return
    pushed = notify_user("色花堂自动签到", message, subtitle)
    # 只有推送成功（或未配置 Bark）才记为今日已通知；
    # 若因网络/代理问题推送失败，后续有网络时仍能补发这条告警。
    if pushed or not load_config().get("bark_key"):
        state["last_failure_notified_date"] = today_str
        for p in [STATE_FILE, USER_STATE_FILE]:
            try:
                p.parent.mkdir(parents=True, exist_ok=True)
                with open(p, "w", encoding="utf-8") as f:
                    json.dump(state, f, indent=2, ensure_ascii=False)
            except Exception:
                pass


def get_chrome_cookies(profile_name: str = "Default") -> dict:
    """
    从 Chrome 浏览器提取 sehuatang.net 的 cookies
    支持指定 Profile，若 Default 不存在则尝试自动探测有 cookie 的 profile
    """
    chrome_base = Path.home() / "Library/Application Support/Google/Chrome"
    cookie_paths = []

    if profile_name:
        cookie_paths.append(chrome_base / profile_name / "Cookies")
        cookie_paths.append(chrome_base / profile_name / "Network/Cookies")

    cookie_paths.append(chrome_base / "Default/Cookies")
    cookie_paths.append(chrome_base / "Default/Network/Cookies")

    # 遍历其他 profile 目录
    for p in chrome_base.glob("Profile *"):
        if p.is_dir():
            cookie_paths.append(p / "Cookies")
            cookie_paths.append(p / "Network/Cookies")

    cookies = {}
    found_path = None

    for c_path in cookie_paths:
        if not c_path.exists():
            continue
        try:
            # 首先尝试直接利用 pycookiecheat 读取
            res = pycookiecheat.chrome_cookies(DEFAULT_DOMAIN, cookie_file=c_path)
            if res and any("auth" in k or "saltkey" in k for k in res.keys()):
                cookies = res
                found_path = c_path
                break
        except Exception:
            # 如果直接读取被锁定，复制到临时文件再读
            try:
                with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
                    tmp_path = tmp.name
                shutil.copy2(c_path, tmp_path)
                res = pycookiecheat.chrome_cookies(DEFAULT_DOMAIN, cookie_file=tmp_path)
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
                if res and any("auth" in k or "saltkey" in k for k in res.keys()):
                    cookies = res
                    found_path = c_path
                    break
            except Exception:
                pass

    if not cookies:
        logger.error("未在 Chrome 中找到 sehuatang.net 的有效登录 Cookie！")
        logger.error("请确认已在 Chrome 浏览器中成功登录 sehuatang.net。")
        return {}

    logger.info(f"成功从 Chrome 读取到 {len(cookies)} 个 Cookie 项 (路径: {found_path})")
    return cookies


def try_remote_push_cookies(local_file: Path):
    """如果配置了 remote_sync (如局域网IP、Tailscale IP)，自动通过 scp 推送至电脑 B"""
    config = load_config()
    sync_cfg = config.get("remote_sync")
    if not sync_cfg or not sync_cfg.get("enabled"):
        return

    host = sync_cfg.get("host")
    user = sync_cfg.get("user")
    remote_path = sync_cfg.get("remote_path", "~/.sehuatang/cookies.json")
    port = sync_cfg.get("port", 22)

    if not host or not user:
        return

    target_spec = f"{user}@{host}:{remote_path}"
    logger.info(f"正在尝试自动推送 cookies 至电脑 B ({target_spec})...")
    try:
        cmd = [
            "scp",
            "-P", str(port),
            "-o", "ConnectTimeout=5",
            "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=accept-new",
            str(local_file),
            target_spec
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        if res.returncode == 0:
            logger.info(f"🚀 成功将最新 Cookies 自动同步至电脑 B: {target_spec}")
        else:
            logger.warning(f"自动同步至电脑 B 失败 (退出码 {res.returncode}): {res.stderr.strip()}")
    except Exception as e:
        logger.warning(f"推送至电脑 B 发生异常: {e}")


def get_cookies_and_ua(profile_name: str = "Default") -> tuple[dict, str]:
    """
    获取色花堂的 Cookies 与匹配的 User-Agent。
    优先级：
    1. 本地 cookies.json 文件
    2. 用户目录 ~/.sehuatang/cookies.json
    3. iCloud Drive 自动同步目录 (~/Library/Mobile Documents/com~apple~CloudDocs/.sehuatang/cookies.json)
    4. 环境变量 SEHUATANG_COOKIES
    5. 本机 Chrome 数据库动态解密读取
    """
    icloud_file = Path.home() / "Library/Mobile Documents/com~apple~CloudDocs/.sehuatang/cookies.json"
    search_paths = [COOKIES_FILE, USER_COOKIES_FILE, icloud_file]

    for p in search_paths:
        if p.exists():
            try:
                with open(p, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, dict):
                        if "cookies" in data and isinstance(data["cookies"], dict):
                            cookies = data["cookies"]
                            ua = data.get("user_agent") or DEFAULT_UA
                            logger.info(f"成功从配置文件 {p} 加载了 {len(cookies)} 个 Cookie 项")
                            return cookies, ua
                        elif any("auth" in k or "saltkey" in k for k in data.keys()):
                            logger.info(f"成功从配置文件 {p} 加载了 {len(data)} 个 Cookie 项")
                            return data, DEFAULT_UA
            except Exception as e:
                logger.warning(f"读取 cookies 配置文件 {p} 出错: {e}")

    # 尝试从环境变量 SEHUATANG_COOKIES 读取 (支持 JSON 字符串)
    if "SEHUATANG_COOKIES" in os.environ:
        try:
            env_data = json.loads(os.environ["SEHUATANG_COOKIES"])
            if isinstance(env_data, dict):
                if "cookies" in env_data:
                    return env_data["cookies"], env_data.get("user_agent", DEFAULT_UA)
                return env_data, DEFAULT_UA
        except Exception as e:
            logger.warning(f"解析环境变量 SEHUATANG_COOKIES 出错: {e}")

    # 从本机 Chrome 浏览器解密读取
    cookies = get_chrome_cookies(profile_name=profile_name)
    ua = get_chrome_user_agent()
    return cookies, ua


def export_cookies_to_file(output_path: Path = None, profile_name: str = "Default") -> bool:
    """将当前电脑 Chrome 中的 Cookies 和 User-Agent 导出为 cookies.json，自动同步至 iCloud 及远程电脑B"""
    cookies = get_chrome_cookies(profile_name=profile_name)
    if not cookies:
        logger.error("未找到有效的 Chrome Cookie，无法导出")
        return False

    ua = get_chrome_user_agent()
    data = {
        "user_agent": ua,
        "export_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "cookies": cookies
    }

    target_file = output_path or COOKIES_FILE
    targets = [target_file]

    # 如果系统开启了 iCloud Drive，自动同步一份到 iCloud Drive
    icloud_file = Path.home() / "Library/Mobile Documents/com~apple~CloudDocs/.sehuatang/cookies.json"
    if icloud_file.parent.parent.exists():
        targets.append(icloud_file)

    success = False
    for target in targets:
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(target, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
            logger.info(f"✅ 成功将登录凭据写入: {target}")
            success = True
        except Exception as e:
            logger.error(f"导出 cookies 到 {target} 失败: {e}")

    # 尝试推送到电脑 B (如果配置了 remote_sync)
    try_remote_push_cookies(target_file)
    return success


class SehuatangSigner:
    def __init__(self, cookies: dict, user_agent: str = None):
        self.session = requests.Session()
        self.user_agent = user_agent or get_chrome_user_agent()
        self.headers = {
            "User-Agent": self.user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Referer": SIGN_PAGE_URL,
        }
        self.session.headers.update(self.headers)
        self.session.cookies.update(cookies)
        self.username = None
        self.formhash = None
        # 论坛可能临时关闭验证码服务，届时本标志为 True，跳过验证码直接签到
        self.captcha_disabled = False
        # 新版 SiteCaptcha 校验通过后得到的签到票据
        self.captcha_ticket = ""

        # 可选：通过环境变量或 config.json 指定显式代理（如本地直连中转代理）
        explicit_proxy = (os.environ.get("SEHUATANG_HTTP_PROXY") or load_config().get("http_proxy") or "").strip()
        if explicit_proxy:
            self.session.trust_env = False
            self.session.proxies = {"http": explicit_proxy, "https": explicit_proxy}
            logger.info(f"使用指定代理: {explicit_proxy}")
        else:
            # 自适应网络：当前 Wi-Fi 有透明代理（如 OpenWrt 路由器）时，绕过系统代理直接走透明代理
            try:
                transparent, reason = detect_transparent_proxy()
            except Exception as e:
                transparent, reason = False, f"探测异常: {e}"
            if transparent:
                self.session.trust_env = False
                logger.info(f"网络自适应：检测到透明代理（{reason}），本次不使用系统代理，直连通过透明代理访问")
            # 预检：若系统代理指向本机端口但代理软件未运行，直接切直连，避免整轮超时
            elif is_local_proxy_dead():
                logger.warning("检测到系统代理端口未监听（代理软件未启动），本次自动切换为直连模式")
                self.session.trust_env = False
            else:
                logger.info(f"网络自适应：{reason}，使用系统默认网络设置")

    def check_login(self, max_retries: int = 3) -> tuple[bool, str]:
        """
        检查登录状态并解析用户名
        返回: (是否成功, 原因: "success" | "cookie_expired" | "network_error")
        """
        for attempt in range(1, max_retries + 1):
            try:
                resp = self.session.get(FORUM_URL, timeout=25)
                # 以服务器 Date 头作为“论坛今天”的权威日期，兼容跨时区使用
                set_server_today_from_headers(resp)
                if resp.status_code != 200:
                    logger.warning(f"访问论坛主页状态码异常 (尝试 {attempt}/{max_retries}): {resp.status_code}")
                    time.sleep(3)
                    continue

                soup = BeautifulSoup(resp.text, "html.parser")
                user_el = soup.select_one(".vwmy a") or soup.select_one("strong.vwmy")
                if user_el:
                    self.username = user_el.get_text(strip=True)
                    logger.info(f"登录状态正常，当前用户: 【{self.username}】")
                    formhash_input = soup.find("input", {"name": "formhash"})
                    if formhash_input:
                        self.formhash = formhash_input.get("value")
                    return True, "success"
                else:
                    logger.warning("页面已响应但未找到用户信息，Cookie 可能已过期！")
                    return False, "cookie_expired"
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
                if is_proxy_like_error(e):
                    logger.warning(f"代理连接异常 ({e})，自动切换为直连模式重试...")
                    self.session.trust_env = False
                    time.sleep(2)
                    continue
                logger.warning(f"连接色花堂超时/网络波动 (尝试 {attempt}/{max_retries}): {e}")
                if attempt < max_retries:
                    time.sleep(4 * attempt)
                else:
                    logger.error(f"连续 {max_retries} 次连接色花堂超时")
                    return False, "network_error"
            except Exception as e:
                logger.error(f"检查登录异常: {e}")
                if attempt < max_retries:
                    time.sleep(3)
                else:
                    return False, "network_error"
        return False, "network_error"

    def check_signed_in_status(self, max_retries: int = 3) -> tuple[bool, str, str]:
        """
        检查今日签到状态
        返回: (是否已签到, 状态描述文本, 错误标识: "ok" | "network_error")
        """
        for attempt in range(1, max_retries + 1):
            try:
                resp = self.session.get(SIGN_PAGE_URL, timeout=25)
                if resp.status_code != 200:
                    time.sleep(3)
                    continue

                if "维护" in resp.text or "maintenance" in resp.text.lower():
                    logger.warning("访问签到页面提示: 网站正在数据库升级维护中")
                    return False, "网站维护中", "maintenance"

                if "插件不存在或已关闭" in resp.text:
                    logger.warning("访问签到页面提示: 签到插件暂未开放或已关闭")
                    return False, "签到插件暂未开启", "maintenance"

                soup = BeautifulSoup(resp.text, "html.parser")
                btn = soup.find(id="signin-btn")
                btn_container = soup.select_one(".ddpc_sign_btna")

                # 如果存在 signin-btn，说明尚未签到
                if btn:
                    btn_text = btn.get_text(strip=True)
                    if "未签到" in btn_text or "点击签到" in btn_text:
                        return False, "今日未签到", "ok"

                # 如果容器中有 "已签到"
                if btn_container and "已签到" in btn_container.get_text():
                    return True, "今日已签到", "ok"

                # 再次检查页面文本
                if "今日已签到" in resp.text:
                    return True, "今日已签到", "ok"

                return False, "今日未签到", "ok"
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
                if is_proxy_like_error(e):
                    logger.warning(f"获取签到页遭遇代理异常 ({e})，切换为直连模式...")
                    self.session.trust_env = False
                    time.sleep(2)
                    continue
                logger.warning(f"获取签到页面超时 (尝试 {attempt}/{max_retries}): {e}")
                time.sleep(3)
            except Exception as e:
                logger.error(f"检查签到状态出错: {e}")
                time.sleep(2)
        return False, "网络超时无法打开签到页", "network_error"

    def _solve_slide(self, master_b64: str, thumb_b64: str, display_y: int) -> str:
        """求解 slide (水平滑块) 验证码"""
        m_bytes = base64.b64decode(master_b64.split(",", 1)[1])
        t_bytes = base64.b64decode(thumb_b64.split(",", 1)[1])
        master = cv2.imdecode(np.frombuffer(m_bytes, np.uint8), cv2.IMREAD_COLOR)
        thumb = cv2.imdecode(np.frombuffer(t_bytes, np.uint8), cv2.IMREAD_UNCHANGED)

        alpha = thumb[:, :, 3] if thumb.shape[2] == 4 else None
        thumb_bgr = thumb[:, :, :3] if thumb.shape[2] == 4 else thumb

        m_edges = cv2.Canny(cv2.cvtColor(master, cv2.COLOR_BGR2GRAY), 100, 200)
        t_edges = cv2.Canny(cv2.cvtColor(thumb_bgr, cv2.COLOR_BGR2GRAY), 100, 200)
        if alpha is not None:
            t_edges[alpha == 0] = 0

        res = cv2.matchTemplate(m_edges, t_edges, cv2.TM_CCOEFF_NORMED)
        _, _, _, max_loc = cv2.minMaxLoc(res)
        logger.info(f"[验证码识别] Slide 滑块匹配坐标: x={max_loc[0]}, y={display_y}")
        return f"{max_loc[0]},{display_y}"

    def _solve_drag(self, master_b64: str, thumb_b64: str) -> str:
        """求解 drag (区域拖拽) 验证码"""
        m_bytes = base64.b64decode(master_b64.split(",", 1)[1])
        t_bytes = base64.b64decode(thumb_b64.split(",", 1)[1])
        master = cv2.imdecode(np.frombuffer(m_bytes, np.uint8), cv2.IMREAD_COLOR)
        thumb = cv2.imdecode(np.frombuffer(t_bytes, np.uint8), cv2.IMREAD_UNCHANGED)

        alpha = thumb[:, :, 3] if thumb.shape[2] == 4 else None
        thumb_bgr = thumb[:, :, :3] if thumb.shape[2] == 4 else thumb

        m_edges = cv2.Canny(cv2.cvtColor(master, cv2.COLOR_BGR2GRAY), 100, 200)
        t_edges = cv2.Canny(cv2.cvtColor(thumb_bgr, cv2.COLOR_BGR2GRAY), 100, 200)
        if alpha is not None:
            t_edges[alpha == 0] = 0

        res = cv2.matchTemplate(m_edges, t_edges, cv2.TM_CCOEFF_NORMED)
        _, _, _, max_loc = cv2.minMaxLoc(res)
        logger.info(f"[验证码识别] Drag 拖拽匹配坐标: x={max_loc[0]}, y={max_loc[1]}")
        return f"{max_loc[0]},{max_loc[1]}"

    def _solve_rotate(self, master_b64: str, thumb_b64: str) -> str:
        """求解 rotate (旋转角度) 验证码"""
        m_bytes = base64.b64decode(master_b64.split(",", 1)[1])
        t_bytes = base64.b64decode(thumb_b64.split(",", 1)[1])
        master = cv2.imdecode(np.frombuffer(m_bytes, np.uint8), cv2.IMREAD_COLOR)
        thumb = cv2.imdecode(np.frombuffer(t_bytes, np.uint8), cv2.IMREAD_COLOR)

        H, W = master.shape[:2]
        h, w = thumb.shape[:2]
        cy, cx = H // 2, W // 2
        crop = master[cy - h // 2 : cy + h // 2, cx - w // 2 : cx + w // 2]

        mask = np.zeros((h, w), dtype=np.uint8)
        cv2.circle(mask, (w // 2, h // 2), int(w // 2 * 0.9), 255, -1)

        best_angle = 0
        best_score = -1e9
        for angle in range(0, 360):
            M = cv2.getRotationMatrix2D((w // 2, h // 2), -angle, 1.0)
            rot = cv2.warpAffine(thumb, M, (w, h))
            res = cv2.matchTemplate(crop, rot, cv2.TM_CCORR_NORMED, mask=mask)
            score = res[0][0]
            if score > best_score:
                best_score = score
                best_angle = angle

        logger.info(f"[验证码识别] Rotate 旋转匹配角度: {best_angle}° (匹配度: {best_score:.4f})")
        return str(best_angle)

    def solve_captcha_and_verify(self, max_retries: int = 10) -> bool:
        """
        新版 SiteCaptcha 验证码流程（2026-12 论坛改版）：
          1. POST misc.php?mod=captcha&scene=sign&action=get   → 获取 captcha_id + 验证码图片
          2. POST misc.php?mod=captcha&scene=sign&action=check → 提交 captcha_id + value → 拿到 ticket
          3. 签到请求 sign_v2 时以表单 POST 携带 captcha_ticket=ticket
        还兼容旧版：如果服务端提示"验证码服务未启用"，则跳过验证码直接签到。
        """
        caption_headers = {
            "X-Requested-With": "XMLHttpRequest",
            "Referer": SIGN_PAGE_URL,
        }
        for attempt in range(1, max_retries + 1):
            time.sleep(2.0)  # 避免触发 429 频率限制
            try:
                resp = self.session.post(CAPTCHA_GET_URL, data={}, headers=caption_headers, timeout=20)
                if "维护" in resp.text or "maintenance" in resp.text.lower():
                    logger.warning("获取验证码时发现色花堂正在进行网站数据库升级维护")
                    return False
                res_data = resp.json()
            except Exception as e:
                if is_proxy_like_error(e):
                    logger.warning(f"获取验证码遭遇代理异常 ({e})，切换为直连模式重试...")
                    self.session.trust_env = False
                    time.sleep(2)
                    continue
                logger.warning(f"获取验证码网络失败 (尝试 {attempt}/{max_retries}): {e}")
                continue

            if res_data.get("code") != 200:
                msg = str(res_data.get("message", ""))
                # 兼容旧版/管理员临时关闭验证码的情况
                if "验证码服务未启用" in msg or ("未启用" in msg and "验证码" in msg):
                    logger.info(f"ℹ️ 论坛当前未启用验证码服务（{res_data}），跳过验证码步骤，直接执行签到")
                    self.captcha_disabled = True
                    return True
                logger.warning(f"获取验证码服务端返回异常 (尝试 {attempt}/{max_retries}): {res_data}")
                time.sleep(3.0)
                continue

            d = res_data.get("data", {})
            c_type = d.get("type")
            captcha_id = d.get("captcha_id")
            logger.info(f"第 {attempt} 次获取验证码，类型: 【{c_type}】")

            if c_type == "click":
                logger.info("点选验证码较复杂，自动刷新切换为滑块/旋转...")
                continue

            value = None
            try:
                if c_type == "slide":
                    value = self._solve_slide(
                        d["master_image_base64"], d["thumb_image_base64"], d.get("display_y", 0)
                    )
                elif c_type == "drag":
                    value = self._solve_drag(d["master_image_base64"], d["thumb_image_base64"])
                elif c_type == "rotate":
                    value = self._solve_rotate(d["master_image_base64"], d["thumb_image_base64"])
                else:
                    logger.warning(f"未知验证码类型: {c_type}，刷新重试")
                    continue
            except Exception as e:
                logger.error(f"验证码图像处理异常: {e}")
                continue

            # 提交验证结果（新版需要 captcha_id + value 表单）
            try:
                check_resp = self.session.post(
                    CAPTCHA_CHECK_URL,
                    headers=caption_headers,
                    data={"captcha_id": captcha_id or "", "value": str(value)},
                    timeout=15,
                )
                check_res = check_resp.json()
                ticket = check_res.get("ticket")
                if check_res.get("data") == "ok" and ticket:
                    self.captcha_ticket = ticket
                    logger.info("🎉 验证码校验通过，已获得签到票据 (ticket)")
                    return True
                if check_res.get("code") in (422, 410):
                    logger.info(f"验证码已过期或未命中（{check_res.get('message')}），重新获取...")
                    continue
                logger.warning(f"验证码校验未通过: {check_res}，重新获取...")
            except Exception as e:
                logger.error(f"提交验证码校验异常: {e}")

        logger.error(f"连续 {max_retries} 次尝试均未能通过验证码校验")
        return False

    def do_sign(self) -> tuple[bool, str]:
        """执行签到请求并返回结果（新版需携带 captcha_ticket 表单）"""
        try:
            sign_headers = {
                "X-Requested-With": "XMLHttpRequest",
                "Referer": SIGN_PAGE_URL,
            }
            if self.captcha_ticket:
                resp = self.session.post(
                    DO_SIGN_URL,
                    headers=sign_headers,
                    data={"captcha_ticket": self.captcha_ticket},
                    timeout=20,
                )
            else:
                # 兜底：未拿到 ticket 时退化走旧版 GET 流程
                resp = self.session.get(DO_SIGN_URL, headers=sign_headers, timeout=20)
            try:
                data = resp.json()
            except Exception:
                if "插件不存在或已关闭" in resp.text:
                    return False, "官方签到插件当前暂未开启"
                if "维护" in resp.text:
                    return False, "网站维护中"
                return False, "返回非 JSON 格式响应"
            if data and data.get("code") == 200:
                msg = data.get("message", "签到成功")
                logger.info(f"✅ 签到成功: {msg}")
                return True, msg
            else:
                msg = data.get("message", "未知错误") if data else "无响应数据"
                logger.warning(f"签到请求返回非200: {msg}")
                return False, msg
        except Exception as e:
            if is_proxy_like_error(e) and self.session.trust_env:
                logger.warning(f"签到请求遭遇代理异常 ({e})，切换为直连模式重试...")
                self.session.trust_env = False
                time.sleep(2)
                return self.do_sign()
            logger.error(f"执行签到请求出错: {e}")
            return False, str(e)


def run_sign_process(notify: bool = True, profile: str = "Default", max_rounds: int = 3, silent_if_signed: bool = False) -> bool:
    """
    运行完整的签到流程，具备本地状态记忆与多轮网络容错机制
    """
    # 注意：这里必须用“论坛服务器日期”而非电脑本地日期。
    # 用户出国/跨时区时，本地日期与论坛日期可能相差一天，用本地日期会误判为已签到而漏签。
    today_str = forum_today_str()
    last_signed = get_last_signed_date()

    # 如果是后台定时保底巡检，且本地已记录今日成功签到，则直接静默退出，不发网络请求也不骚扰手机
    if silent_if_signed and last_signed == today_str:
        logger.info(f"本地状态记录显示论坛今日 ({today_str}) 已签到成功，跳过本次保底巡检")
        return True

    logger.info("=" * 50)
    logger.info("开始执行色花堂自动签到流程")

    cookies, ua = get_cookies_and_ua(profile_name=profile)
    if not cookies:
        if notify:
            notify_user("色花堂自动签到", "未在 Chrome 或 cookies.json 中找到有效登录凭据", "失败")
        return False

    signer = SehuatangSigner(cookies, user_agent=ua)

    for round_num in range(1, max_rounds + 1):
        if round_num > 1:
            logger.info(f"--- 进行第 {round_num}/{max_rounds} 轮签到尝试 ---")

        # 1. 检查登录状态
        login_ok, login_status = signer.check_login(max_retries=3)
        if not login_ok:
            if login_status == "cookie_expired":
                msg = "登录 Cookie 已失效，请在 Chrome 重新登录色花堂"
                logger.error(msg)
                if notify:
                    notify_user("色花堂自动签到", msg, "登录失效")
                return False
            elif login_status == "network_error":
                if round_num < max_rounds:
                    wait_sec = 20 * round_num
                    logger.warning(f"网络连接色花堂超时 (网络波动)，等待 {wait_sec} 秒后进行下一轮重试...")
                    time.sleep(wait_sec)
                    continue
                else:
                    err_msg = "连接色花堂服务器超时 (多次重试均未响应)，当前网络波动或网站繁忙"
                    logger.error(err_msg)
                    # 失败告警每天最多推送一次，避免保底巡检反复轰炸手机
                    if notify:
                        notify_failure_once_per_day(
                            f"{err_msg}，Cookie 仍然有效无需重新登录；后台会在后续保底时段自动重试",
                            "网络超时",
                        )
                    return False
            else:
                if round_num < max_rounds:
                    time.sleep(10)
                    continue
                return False

        # 2. 检查是否已经签到
        already_signed, status_msg, check_err = signer.check_signed_in_status(max_retries=3)
        if check_err == "maintenance":
            logger.warning("色花堂当前处于维护期，跳过本次尝试，等待下次保底执行")
            return False

        if check_err == "network_error":
            if round_num < max_rounds:
                logger.warning("获取签到页面超时，稍后重试...")
                time.sleep(15)
                continue
            else:
                logger.error("打开签到页面超时")
                if notify:
                    notify_failure_once_per_day("连接签到页面超时，后台会在后续保底时段自动重试", "网络超时")
                return False

        if already_signed:
            info_msg = f"用户【{signer.username}】今日已完成签到，无需重复操作"
            logger.info(info_msg)
            save_signed_state(signer.username)
            if notify and not silent_if_signed:
                notify_user("色花堂自动签到", info_msg, "今日已签到")
            return True

        logger.info(f"用户【{signer.username}】当前状态: {status_msg}，开始破解验证码并签到...")

        # 3. 求解验证码
        if not signer.solve_captcha_and_verify(max_retries=10):
            fail_msg = "验证码自动识别校验未通过，准备重试..."
            logger.error(fail_msg)
            if round_num < max_rounds:
                time.sleep(10)
                continue
            if notify:
                notify_failure_once_per_day("验证码自动识别校验失败，后台会在后续保底时段自动重试", "验证码失败")
            return False

        # 4. 执行签到
        success, result_msg = signer.do_sign()
        if success:
            ok_msg = f"用户【{signer.username}】{result_msg}"
            logger.info(f"🎉 {ok_msg}")
            save_signed_state(signer.username)
            if notify:
                notify_user("色花堂自动签到", ok_msg, "签到成功")
            return True
        else:
            err_msg = f"签到请求未成功: {result_msg}"
            logger.error(err_msg)
            if round_num < max_rounds:
                time.sleep(10)
                continue
            if notify:
                notify_failure_once_per_day(err_msg, "签到失败")
            return False

    return False


def run_daemon_loop(hour: int = 0, minute: int = 1, notify: bool = True, profile: str = "Default"):
    """常驻后台守护进程模式，每天固定时间自动签到"""
    logger.info(f"启动守护进程模式，每日 {hour:02d}:{minute:02d} 自动签到")
    # 启动时首先检查一次
    run_sign_process(notify=notify, profile=profile)

    while True:
        now = datetime.now()
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        sleep_seconds = (target - now).total_seconds()
        logger.info(f"下次签到时间: {target.strftime('%Y-%m-%d %H:%M:%S')} (等待 {int(sleep_seconds)} 秒)")
        time.sleep(sleep_seconds)
        try:
            run_sign_process(notify=notify, profile=profile)
        except Exception as e:
            logger.error(f"守护进程运行签到出现未捕获异常: {e}")


def main():
    parser = argparse.ArgumentParser(description="色花堂 (sehuatang.net) 自动后台签到工具")
    parser.add_argument("--check", action="store_true", help="仅检查登录与签到状态，不执行签到")
    parser.add_argument("--no-notify", action="store_true", help="禁用 macOS 桌面通知")
    parser.add_argument("--profile", default="Default", help="指定 Chrome Profile 名称 (默认: Default)")
    parser.add_argument("--daemon", action="store_true", help="以守护进程模式常驻后台运行")
    parser.add_argument("--hour", type=int, default=0, help="守护进程模式每日执行小时 (默认: 0)")
    parser.add_argument("--minute", type=int, default=1, help="守护进程模式每日执行分钟 (默认: 1)")
    parser.add_argument("--silent-if-signed", action="store_true", help="若今日已签到则静默退出，不发送通知推送")
    parser.add_argument("--export-cookies", nargs="?", const="cookies.json", help="导出当前 Chrome 登录凭据至 cookies.json (便于拷贝到电脑B使用)")
    parser.add_argument("--bark-key", help="设置或指定 Bark Key (或完整 Bark URL)")
    parser.add_argument("--test-bark", nargs="?", const="", help="测试发送一条 Bark 推送通知")

    args = parser.parse_args()

    if args.bark_key:
        cfg = load_config()
        cfg["bark_key"] = args.bark_key
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2, ensure_ascii=False)
        if USER_CONFIG_FILE.parent.exists():
            with open(USER_CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(cfg, f, indent=2, ensure_ascii=False)
        print(f"✅ 已保存 Bark Key: {args.bark_key}")

    if args.test_bark is not None:
        key = args.test_bark if args.test_bark else args.bark_key
        ok = send_bark_notification("色花堂签到测试", "这是一条 Bark 测试推送通知，配置正常！", "推送测试", bark_key=key)
        if ok:
            print("🎉 Bark 测试通知推送成功！请在 iPhone 检查接收。")
            sys.exit(0)
        else:
            print("❌ Bark 测试通知推送失败，请检查 Key 或网络连接。")
            sys.exit(1)
    notify = not args.no_notify

    if args.export_cookies:
        out_file = Path(args.export_cookies)
        ok = export_cookies_to_file(output_path=out_file, profile_name=args.profile)
        if ok:
            print(f"🎉 成功导出 cookies 文件: {out_file}")
            print("💡 使用方式：将该文件复制到电脑 B 的项目目录下，电脑 B 无需登录即可直接自动签到！")
            sys.exit(0)
        else:
            print("❌ 导出失败，请确认本地 Chrome 已登录色花堂")
            sys.exit(1)

    if args.check:
        cookies, ua = get_cookies_and_ua(profile_name=args.profile)
        if not cookies:
            print("❌ 未在 Chrome 或 cookies.json 中找到有效登录 Cookie")
            sys.exit(1)
        signer = SehuatangSigner(cookies, user_agent=ua)
        login_ok, login_msg = signer.check_login()
        if not login_ok:
            print(f"❌ 登录状态检测失败: {login_msg}")
            sys.exit(1)
        signed, msg, _ = signer.check_signed_in_status()
        print(f"✅ 用户: {signer.username} | 状态: {msg}")
        sys.exit(0)

    if args.daemon:
        run_daemon_loop(hour=args.hour, minute=args.minute, notify=notify, profile=args.profile)
    else:
        success = run_sign_process(notify=notify, profile=args.profile, silent_if_signed=args.silent_if_signed)
        sys.exit(0 if success else 1)


if __name__ == "__main__":
    main()
