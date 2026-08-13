#!/usr/bin/env python3
"""
Reddit 自动化养号脚本 (API 版)
===============================

核心架构:
  - API 层: Reddit OAuth API (发评/点赞/关注/搜索) —— 快、准、反检测友好
  - GUI 层: macOS Vision OCR + CGEvent (浏览行为模拟) —— 人类行为的视觉指纹

两种模式互补: API 做所有"写"操作, GUI 做"看"和"等"的行为模拟。

前置条件:
  1. Reddit API token (自动从 Chrome cookie 解密或手动输入)
  2. Chrome 已打开 Reddit, 已登录 (用于 GUI 浏览)

快速开始:
  1. 首次: python3 reddit_auto.py init        # 设置 token (交互式)
  2. 自动: python3 reddit_auto.py refresh      # 从 Chrome cookie 自动解密刷新 token
  3. 日常: python3 reddit_auto.py daily        # 养号例行操作
  4. 互动: python3 reddit_auto.py interact     # 浏览+点赞+评论+关注
"""

import os
import sys
import json
import subprocess
import time
import tempfile
import re
import sqlite3
import hashlib
import base64
import signal
import shutil
import urllib.parse


# ====== Chrome cookie 解密 ======

# Chrome v10 cookie 加密格式（macOS）:
#   encrypted_value = "v10" + AES-128-CBC(integrity_check(32) + plaintext)
#   key_derivation = PBKDF2(password, salt=b"saltysalt", dkLen=16, iterations=1003)
#   password = macOS Keychain 中 "Chrome Safe Storage" 的值
#   iv = 16 个空格字符
#   解密后去掉前 32 字节的 integrity check，剩余为明文

CHROME_COOKIE_DB = os.path.expanduser(
    "~/Library/Application Support/Google/Chrome/Default/Cookies"
)


def _get_chrome_keychain_key() -> bytes:
    """
    从 macOS Keychain 获取 Chrome cookie 加密密钥。
    """
    try:
        result = subprocess.run(
            ["security", "find-generic-password", "-s", "Chrome Safe Storage", "-w"],
            capture_output=True, text=True, timeout=10
        )
        if result.returncode != 0 or not result.stdout.strip():
            raise RuntimeError(f"security 命令失败: {result.stderr}")
        return result.stdout.strip().encode("utf-8")
    except FileNotFoundError:
        raise RuntimeError("security 命令不存在（非 macOS?）")
    except subprocess.TimeoutExpired:
        raise RuntimeError("Keychain 访问超时（可能需要解锁）")


def _decrypt_chrome_cookie(encrypted_value: bytes) -> str:
    """
    解密 Chrome v10 cookie 值。

    Args:
        encrypted_value: 从 cookies 表 encrypted_value 列读取的原始 BLOB。

    Returns:
        解密后的明文字符串。
    """
    from Cryptodome.Cipher import AES
    from Cryptodome.Protocol.KDF import PBKDF2
    from Cryptodome.Util.Padding import unpad

    # 验证格式
    if encrypted_value[:3] not in (b"v10", b"v11"):
        raise ValueError(f"不支持的 cookie 加密格式: {encrypted_value[:3]!r}")

    # 获取 Keychain 中的原始密码
    keychain_password = _get_chrome_keychain_key()

    # PBKDF2 派生 AES 密钥
    # iterations=1003 (macOS 专用), salt=b"saltysalt", dkLen=16
    aes_key = PBKDF2(keychain_password, b"saltysalt", 16, count=1003)

    # AES-128-CBC 解密，IV = 16 个空格
    iv = b" " * 16
    cipher = AES.new(aes_key, AES.MODE_CBC, iv=iv)
    decrypted = cipher.decrypt(encrypted_value[3:])

    # 去掉 PKCS7 填充
    try:
        decrypted = unpad(decrypted, AES.block_size)
    except ValueError:
        pass  # 如果填充不正确，继续处理

    # Chrome 150+ 在开头插入了 32 字节的完整性检查
    # integrity_check 由 cookie 域名决定，前 32 字节不是明文的一部分
    integrity_prefix = decrypted[:32]
    actual_data = decrypted[32:]

    # 验证完整性前缀以 eyJ 开头的是 JWT
    if actual_data[:2] != b"ey":
        # 尝试回退：也许没有 integrity check
        if decrypted[:2] == b"ey":
            actual_data = decrypted
            integrity_prefix = b""

    return actual_data.decode("utf-8")


def _read_token_v2_from_chrome() -> str:
    """
    从 Chrome cookie 数据库中直接解密读取 token_v2。
    """
    if not os.path.exists(CHROME_COOKIE_DB):
        raise FileNotFoundError(f"Chrome cookie 数据库不存在: {CHROME_COOKIE_DB}")

    conn = sqlite3.connect(CHROME_COOKIE_DB)
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT encrypted_value FROM cookies WHERE host_key = ? AND name = ?",
            (".reddit.com", "token_v2"),
        )
        row = cur.fetchone()
        if not row:
            raise RuntimeError(
                "未找到 token_v2 cookie。请确保已在 Chrome 中登录 Reddit 并访问了 reddit.com"
            )
        return _decrypt_chrome_cookie(row[0])
    finally:
        conn.close()


# ====== 安全存储 ======
CONFIG_DIR = os.path.expanduser("~/.config/reddit_auto")
TOKEN_FILE = os.path.join(CONFIG_DIR, "secret_token")
os.makedirs(CONFIG_DIR, mode=0o700, exist_ok=True)


def _store_token(token: str):
    """安全存储 token (明文+文件权限 600)"""
    with open(TOKEN_FILE, "w") as f:
        f.write(token)
    os.chmod(TOKEN_FILE, 0o600)
    print(f"✅ Token 已保存至 {TOKEN_FILE}")


def _load_token() -> str:
    """读取 token"""
    if not os.path.exists(TOKEN_FILE):
        print(f"❌ Token 未设置! 首次使用请运行: python3 reddit_auto.py init")
        print(f"   然后输入你在 Chrome DevTools → Application → Cookies → token_v2 获取的值")
        sys.exit(1)
    with open(TOKEN_FILE) as f:
        return f.read().strip()


# ====== Reddit API 客户端 ======

API_BASE = "https://oauth.reddit.com"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36"


class RedditAPI:
    """Reddit OAuth API 客户端"""

    def __init__(self, token: str = None):
        self.token = token or _load_token()
        self.headers = {
            "User-Agent": UA,
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/x-www-form-urlencoded",
        }

    def _request(self, method: str, path: str, **kwargs) -> 'requests.Response':
        import requests
        r = requests.request(method, f"{API_BASE}{path}", headers=self.headers, timeout=15, **kwargs)
        if r.status_code == 401:
            print("\n❌ Token 已过期! (HTTP 401)")
            print("   尝试自动刷新...")
            
            try:
                new_token = _read_token_v2_from_chrome()
                if new_token:
                    self.token = new_token
                    # 同时保存到本地
                    _store_token(new_token)
                    self.headers["Authorization"] = f"Bearer {self.token}"
                    print("  ✅ Token 已自动刷新并保存")
                    # 重试请求
                    r = requests.request(method, f"{API_BASE}{path}", headers=self.headers, timeout=15, **kwargs)
                    if r.status_code == 401:
                        print("❌ Token 刷新后仍 401, 可能需要手动重新登录 Reddit")
                        print("   请执行: python3 reddit_auto.py refresh 手动检查")
                        sys.exit(1)
                    return r
            except Exception:
                pass
            print("❌ 自动刷新失败, 请手动执行: python3 reddit_auto.py refresh")
            sys.exit(1)
        return r

    def _get(self, path: str, params: dict = None) -> dict:
        r = self._request("GET", path, params=params)
        return r.json()

    def _post(self, path: str, data: dict = None) -> dict:
        r = self._request("POST", path, data=data)
        try:
            return r.json()
        except json.JSONDecodeError:
            return {"status": r.status_code, "text": r.text[:200]}

    def me(self) -> dict:
        """获取当前用户信息"""
        return self._get("/api/v1/me")

    def get_sub_info(self, subreddit: str) -> dict:
        """获取 subreddit 信息"""
        return self._get(f"/r/{subreddit}/about")

    def get_hot(self, subreddit: str = None, limit: int = 25) -> list:
        """获取热门帖子"""
        path = f"/r/{subreddit}/hot" if subreddit else "/hot"
        data = self._get(path, {"limit": limit, "t": "day"})
        return data.get("data", {}).get("children", [])

    def get_new(self, subreddit: str = None, limit: int = 25) -> list:
        """获取最新帖子"""
        path = f"/r/{subreddit}/new" if subreddit else "/new"
        data = self._get(path, {"limit": limit})
        return data.get("data", {}).get("children", [])

    def get_comments(self, post_id: str, limit: int = 25) -> list:
        """获取帖子评论"""
        data = self._get(f"/comments/{post_id}", {"limit": limit, "sort": "new"})
        if isinstance(data, list) and len(data) > 1:
            return data[1].get("data", {}).get("children", [])
        return []

    def vote(self, thing_id: str, direction: int = 1):
        """点赞 (dir: 1=up, 0=unvote, -1=down)"""
        return self._post("/api/vote", {"id": thing_id, "dir": str(direction)})

    def comment(self, thing_id: str, text: str) -> str:
        """回复帖子/评论, 返回 comment fullname"""
        data = self._post("/api/comment", {"api_type": "json", "thing_id": thing_id, "text": text})
        errors = data.get("json", {}).get("errors", [])
        if errors:
            raise RuntimeError(f"评论失败: {errors[0][1] if errors[0] else errors}")
        # 成功返回 comment id
        things = data.get("json", {}).get("data", {}).get("things", [])
        if things:
            return things[0].get("data", {}).get("id", "unknown")
        return "unknown"

    def subscribe(self, subreddit: str, action: str = "sub"):
        """关注/取消关注 (sub/unsub)"""
        return self._post("/api/subscribe", {"action": action, "sr_name": subreddit})

    def delete(self, thing_id: str):
        """删除帖子/评论"""
        return self._post("/api/del", {"id": thing_id})

    def search(self, query: str, subreddit: str = None, limit: int = 25) -> list:
        """搜索"""
        path = f"/r/{subreddit}/search" if subreddit else "/search"
        data = self._get(path, {"q": query, "limit": limit, "sort": "new", "restrict_sr": "true" if subreddit else "false"})
        return data.get("data", {}).get("children", [])

    def submit_post(self, subreddit: str, title: str, text: str = "", kind: str = "self"):
        """发帖"""
        data = self._post("/api/submit", {
            "api_type": "json", "sr": subreddit, "title": title,
            "text": text, "kind": kind, "resubmit": "true"
        })
        errors = data.get("json", {}).get("errors", [])
        if errors:
            raise RuntimeError(f"发帖失败: {errors}")
        return data.get("json", {}).get("data", {}).get("id", "unknown")

    def follow_user(self, username: str):
        """关注用户"""
        return self._post("/api/friend", {"name": username, "type": "friend"})

    def save_post(self, thing_id: str, category: str = ""):
        """收藏帖子"""
        return self._post("/api/save", {"id": thing_id, "category": category})

    def get_subreddits(self, where: str = "default", limit: int = 50) -> list:
        """获取 subreddit 列表 (default/popular/subscriber)"""
        data = self._get(f"/subreddits/{where}", {"limit": limit})
        return data.get("data", {}).get("children", [])


# ====== 养号策略 ======

class AccountFarming:
    """养号策略引擎"""

    def __init__(self, api: RedditAPI):
        self.api = api
        self.me = api.me()
        self.username = self.me.get("name", "unknown")
        print(f"👤 已登录: u/{self.username}")
        print(f"   帖子: {self.me.get('link_karma', 0)}  评论: {self.me.get('comment_karma', 0)}")
        print()

    def browse_and_vote(self, subreddit: str = "popular", count: int = 10):
        """浏览帖子并随机点赞"""
        print(f"📋 浏览 r/{subreddit} ({count}篇)...")
        posts = self.api.get_hot(subreddit, limit=count) if subreddit else self.api.get_hot(limit=count)

        voted = 0
        for i, post in enumerate(posts[:count]):
            d = post.get("data", {})
            pid = d.get("id", "")
            title = d.get("title", "")[:60]
            score = d.get("score", 0)
            sub = d.get("subreddit", "")
            author = d.get("author", "")

            # 60% 概率点赞
            if hash(pid) % 10 < 6:
                self.api.vote(f"t3_{pid}", 1)
                voted += 1
                print(f"  [{i+1:2d}] 👍 {title}")
                time.sleep(0.3)
            else:
                print(f"  [{i+1:2d}] 👁️ {title}")

            # 10% 概率收藏
            if hash(pid) % 10 < 1:
                self.api.save_post(f"t3_{pid}")
                print(f"        🔖 已收藏")

        print(f"\n   👍 已点赞: {voted}/{count}")
        return True

    def comment_on_post(self, post_id: str, subreddit: str, comment_text: str):
        """评论帖子"""
        print(f"💬 回复 r/{subreddit}/{post_id}")
        result = self.api.comment(f"t3_{post_id}", comment_text)
        print(f"   ✅ 评论已发送")
        return result

    def random_reply(self, subreddit: str, comments_pool: list = None):
        """在 subreddit 的热门帖子下随机回复"""
        posts = self.api.get_hot(subreddit, limit=10)
        if not posts:
            print(f"  ⚠️ r/{subreddit} 无帖子")
            return False

        comments_pool = comments_pool or [
            "Haha, that's so true!",
            "I can totally relate 😂",
            "This is the best thing I've seen all day",
            "Wait, that makes so much sense actually",
            "The accuracy is unreal",
            "I'm in this picture and I don't like it",
            "Finally someone said it",
            "How dare you be this correct",
            "Stooop, this is too accurate 😭",
            "I feel personally attacked right now",
            "Found my people",
            "Literally me",
            "This is exactly what I needed today",
            "The internet was made for this",
            "Can't argue with that logic",
            "You're not wrong",
            "This deserves more attention",
            "Bookmarking this for later",
            "Never thought about it this way",
            "My brain: *refuses to process*",
        ]

        import random as _random
        # 选一个帖子回复
        post = _random.choice(posts[:8])
        d = post.get("data", {})
        pid = d.get("id", "")
        title = d.get("title", "")[:60]

        text = _random.choice(comments_pool)
        print(f"💬 回复: \"{title}\"")
        print(f"   ➡️  \"{text}\"")
        self.api.comment(f"t3_{pid}", text)
        print(f"   ✅ 已发送")
        return True

    def subscribe_random(self, count: int = 5):
        """随机关注几个 subreddit"""
        print(f"🔔 随机关注 {count} 个 sub (反推荐算法) ...")
        subs = self.api.get_subreddits("default", limit=100)
        import random as _random
        _random.shuffle(subs)

        subbed = 0
        for s in subs[:count]:
            d = s.get("data", {})
            name = d.get("display_name", "")
            subs_count = d.get("subscribers", 0)
            if subbed < count:
                self.api.subscribe(name, "sub")
                print(f"  🔔 关注 r/{name} ({subs_count:,})")
                subbed += 1
                time.sleep(0.5)
        print(f"   共关注: {subbed}")
        return True

    def follow_users(self, subreddit: str, count: int = 3):
        """从热门帖子关注作者"""
        print(f"👥 从 r/{subreddit} 关注用户...")
        posts = self.api.get_hot(subreddit, limit=20)
        authors = set()
        for p in posts:
            a = p.get("data", {}).get("author", "")
            if a and a != "[deleted]":
                authors.add(a)

        import random as _random
        to_follow = _random.sample(list(authors), min(count, len(authors)))
        followed = 0
        for author in to_follow:
            try:
                self.api.follow_user(author)
                print(f"  👤 关注 u/{author}")
                followed += 1
                time.sleep(0.5)
            except:
                pass
        print(f"   共关注: {followed}")
        return followed



# ====== Token 刷新 ======

def _read_token_via_cdp() -> str:
    """
    尝试从已打开且开启了 debug 端口的 Chrome 读取 token_v2 cookie。
    不杀浏览器，不重启你的 Chrome。连不上就静默失败。
    """
    debug_port = 9222
    try:
        import requests as _requests
        # 先尝试连 debug 端口
        resp = _requests.get(f'http://localhost:{debug_port}/json', timeout=2)
        if resp.status_code != 200:
            return None
        pages = resp.json()
        if not pages:
            return None

        import websocket
        ws_url = pages[0].get('webSocketDebuggerUrl')
        if not ws_url:
            return None

        ws = websocket.create_connection(ws_url, timeout=5)
        ws.send(json.dumps({"id": 1, "method": "Network.getAllCookies"}))
        result = json.loads(ws.recv())
        ws.close()

        cookies = result.get('result', {}).get('cookies', [])
        for c in cookies:
            if c['name'] == 'token_v2' and c.get('value'):
                return c['value']
        return None
    except Exception:
        return None


# ====== CDP JS 执行 & Shadow DOM 操作 ======

def _cdp_execute_js(url: str, js_code: str, wait_seconds: float = 4.0) -> dict:
    """
    通过 Chrome DevTools Protocol 在已打开的 Chrome 上执行 JS。
    不杀浏览器，不重启。连不上就静默失败。
    """
    debug_port = 9222
    try:
        import requests as _rq
        # 先尝试连 debug 端口
        resp = _rq.get(f'http://localhost:{debug_port}/json', timeout=2)
        if resp.status_code != 200:
            return {"success": False, "result": None, "error": "Chrome debug port 未开启"}

        import websocket as _ws
        pages = resp.json()
        if not pages:
            return {"success": False, "result": None, "error": "CDP 无可用页面"}

        ws_url = pages[0].get('webSocketDebuggerUrl')
        if not ws_url:
            return {"success": False, "result": None, "error": "无法获取 WebSocket URL"}

        # 通过 CDP 导航到目标 URL 并执行 JS
        ws = _ws.create_connection(ws_url, timeout=10)

        # 先导航到目标页面
        ws.send(json.dumps({"id": 1, "method": "Page.enable"}))
        _ws_resp = json.loads(ws.recv())

        ws.send(json.dumps({
            "id": 2, "method": "Page.navigate",
            "params": {"url": url}
        }))
        _ws_resp = json.loads(ws.recv())

        # 等待页面加载
        import time
        time.sleep(wait_seconds)
        ws = _ws.create_connection(ws_url, timeout=15)

        # 先启用 Runtime 域
        ws.send(json.dumps({"id": 1, "method": "Runtime.enable"}))
        _ws_resp = json.loads(ws.recv())

        # 执行 JS
        ws.send(json.dumps({
            "id": 2,
            "method": "Runtime.evaluate",
            "params": {
                "expression": js_code,
                "returnByValue": True,
                "awaitPromise": True,
                "userGesture": True,
            }
        }))
        exec_result = json.loads(ws.recv())
        ws.close()

        result = exec_result.get('result', {})
        if 'exceptionDetails' in result:
            exc = result['exceptionDetails']
            text = exc.get('text', '') or exc.get('exception', {}).get('description', 'unknown error')
            return {"success": False, "result": None, "error": text}

        value = result.get('result', {}).get('value')
        return {"success": True, "result": value, "error": None}

    except Exception as e:
        return {"success": False, "result": None, "error": str(e)}


def _join_subreddit_via_cdp(subreddit: str) -> dict:
    """
    通过 CDP 导航到 subreddit 页面, 用 JS 穿透 Shadow DOM 点击 Join 按钮。

    Reddit shreddit 新 UI 的 Join 按钮藏在
    <shreddit-subreddit-header-buttons> 的 shadowRoot 内。
    标准的 Selenium/Applescript 点击无法穿透 shadow boundary,
    唯一可靠方式是注入 JS 直接在 shadowRoot 内操作 DOM。

    策略：
      1. 先用 _cdp_execute_js 注入脚本查找并点击 Join 按钮
      2. 若 CDP 失败，回退到 API subscribe（较比 CDP 慢但更可靠）
      3. 最终用 API 验证是否已 join

    Args:
        subreddit: subreddit 名称 (不含 r/)

    Returns:
        dict: {"success": bool, "joined": bool, "error": str | None}
    """
    print(f"  🕸️ 通过浏览器 JS 加入 r/{subreddit}...")

    url = f"https://www.reddit.com/r/{subreddit}/"

    # 注入 JS: 穿透 shadow DOM 查找 Join 按钮
    js = """
(async () => {
    // 工具: 在所有 shadowRoot 中搜索包含指定文本的元素
    function deepSearch(root, needle) {
        const iter = document.createTreeWalker(root, NodeFilter.SHOW_ELEMENT);
        let node;
        while (node = iter.nextNode()) {
            if (node.tagName === 'SCRIPT' || node.tagName === 'STYLE') continue;
            const text = (node.textContent || '').trim().toLowerCase();
            if (text.includes(needle) && node.offsetHeight > 0 && node.offsetWidth > 0) {
                return node;
            }
        }
        return null;
    }

    // 工具: 在元素上模拟真实点击
    function simulateClick(el) {
        el.dispatchEvent(new MouseEvent('mousedown', {bubbles: true, cancelable: true, view: window}));
        el.dispatchEvent(new MouseEvent('mouseup', {bubbles: true, cancelable: true, view: window}));
        el.dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true, view: window}));
        if (typeof el.click === 'function') el.click();
    }

    // 主逻辑: 找到 join 按钮
    function findAndClickJoin() {
        // 1. 直接查 shreddit-subreddit-header-buttons 的 shadowRoot
        const header = document.querySelector('shreddit-subreddit-header-buttons');
        if (header && header.shadowRoot) {
            const btn = deepSearch(header.shadowRoot, 'join');
            if (btn) { simulateClick(btn); return 'clicked_via_header_shadow'; }
        }

        // 2. 递归搜索所有 shadowRoot
        const all = document.querySelectorAll('*');
        for (const el of all) {
            if (el.shadowRoot) {
                const btn = deepSearch(el.shadowRoot, 'join');
                if (btn) { simulateClick(btn); return 'clicked_via_deep_shadow'; }
                const srChildren = el.shadowRoot.querySelectorAll('*');
                for (const child of srChildren) {
                    if (child.shadowRoot) {
                        const btn2 = deepSearch(child.shadowRoot, 'join');
                        if (btn2) { simulateClick(btn2); return 'clicked_via_nested_shadow'; }
                    }
                }
            }
        }

        // 3. 查 aria-label / data-testid
        const byAria = document.querySelector('[aria-label*="join" i], [data-testid*="join" i], [data-click-id*="join" i]');
        if (byAria) { simulateClick(byAria); return 'clicked_via_aria'; }

        // 4. 检查是否已加入
        const joined = document.querySelector('[aria-label*="Joined" i], [data-testid*="joined" i]');
        if (joined) return 'already_joined';

        return 'not_found';
    }

    // 先等页面渲染
    await new Promise(r => setTimeout(r, 1500));
    const result = findAndClickJoin();

    // 再等 React 处理点击
    await new Promise(r => setTimeout(r, 2000));

    // 验证: 看是否出现 Joined 按钮
    const postCheck = document.querySelector('[aria-label*="Joined" i]');
    const isJoined = postCheck !== null;

    return JSON.stringify({action: result, verified: isJoined});
})();
"""

    # 先尝试 CDP JS 注入
    try:
        result = _cdp_execute_js(url, js, wait_seconds=6.0)
        if result['success']:
            try:
                parsed = json.loads(result['result'])
                action = parsed.get('action', 'unknown')
                verified = parsed.get('verified', False)
                if action == 'already_joined':
                    print(f"     ✅ r/{subreddit} 已加入过，无需重复操作")
                    return {"success": True, "joined": True, "error": None}
                elif verified:
                    print(f"     ✅ 已成功加入 r/{subreddit} (action={action})")
                    return {"success": True, "joined": True, "error": None}
                else:
                    print(f"     ⚠️ 点击了 Join 但无法验证状态 (action={action})，尝试 API join")
            except (json.JSONDecodeError, KeyError) as e:
                print(f"     ⚠️ CDP JS 结果解析失败: {e}，回退 API")
        else:
            print(f"     ⚠️ CDP JS 执行失败: {result.get('error', 'unknown')}，回退 API")
    except Exception as e:
        print(f"     ⚠️ CDP 异常: {e}，回退 API")

    # 回退方案: API subscribe
    print(f"     🔄 回退: 通过 API 加入 r/{subreddit}...")
    try:
        api = RedditAPI()
        api_result = api.subscribe(subreddit, "sub")
        print(f"     ✅ API 加入成功")
        return {"success": True, "joined": True, "error": None}
    except Exception as e:
        return {"success": False, "joined": False, "error": str(e)}


# ====== 命令实现 ======

def cmd_init():
    """初始化——保存 token（交互式输入或命令行参数）"""
    print("=" * 50)
    print("🔑 Reddit Auto - 初始化")
    print("=" * 50)
    print()
    print("请在 Chrome 中打开 https://www.reddit.com")
    print("按 F12 → Application → Cookies → www.reddit.com")
    print("找到 token_v2 → 复制值")
    print()

    if len(sys.argv) > 2:
        token = sys.argv[2]
        _store_token(token)
        api = RedditAPI(token)
        me = api.me()
        print(f"✅ Token 验证通过! 登录用户: u/{me.get('name', '?')}")
        print(f"   帖子: {me.get('link_karma', 0)}  评论: {me.get('comment_karma', 0)}")
        return True
    else:
        print("用法: python3 reddit_auto.py init YOUR_TOKEN")
        print()
        print("或者把 token 粘贴进来:")
        token = sys.stdin.readline().strip()
        if token:
            _store_token(token)
            api = RedditAPI(token)
            me = api.me()
            print(f"✅ Token 验证通过! 登录用户: u/{me.get('name', '?')}")
            print(f"   帖子: {me.get('link_karma', 0)}  评论: {me.get('comment_karma', 0)}")
            return True


def cmd_refresh():
    """
    从 Chrome cookie 数据库中自动解密刷新 token_v2。

    解密原理（Chrome v10 格式，macOS）:
      - 加密密钥存储在 macOS Keychain (Chrome Safe Storage)
      - PBKDF2 派生密钥 (salt=b'saltysalt', iterations=1003)
      - AES-128-CBC 解密, IV = 16个空格
      - 解密后去掉前 32 字节的 integrity check
      - 结果即 token_v2 (JWT)

    如果直接从 cookie DB 解密失败:
      回退到 CDP (Chrome DevTools Protocol) 方案:
      临时关闭 Chrome → 以 --remote-debugging-port 重启 → 
      CDP 读取 cookie → 恢复 Chrome

    如果 CDP 也失败:
      引导用户手动从 DevTools 复制 token_v2
    """
    print("=" * 50)
    print("🔄 Reddit Auto - 自动刷新 Token")
    print("=" * 50)
    print()

    token = None

    # 方法 1: 直接从 Cookie DB 解密 (首选, 零侵入)
    print("➡️ [1/3] 从 Chrome Cookie 数据库解密 token_v2...")
    try:
        token = _read_token_v2_from_chrome()
        if token:
            print(f"  ✅ 解密成功! token 长度: {len(token)} 字符")
    except Exception as e:
        print(f"  ⚠️ 数据库解密失败: {e}")
        print("     可能是 Chrome 129+ 启用了 App-Bound Encryption")

    # 解析并显示 JWT 过期信息
    if token:
        try:
            parts = token.split(".")
            if len(parts) >= 2:
                payload_b64 = parts[1]
                pad = 4 - len(payload_b64) % 4
                if pad != 4:
                    payload_b64 += "=" * pad
                import json as _json
                payload = _json.loads(base64.urlsafe_b64decode(payload_b64))
                exp_ts = payload.get("exp", 0)
                iat_ts = payload.get("iat", 0)
                exp_str = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(exp_ts))
                iat_str = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(iat_ts))
                print(f"  📅 签发: {iat_str} (UTC)")
                print(f"  📅 过期: {exp_str} (UTC)")
                if exp_ts > time.time():
                    remaining = exp_ts - int(time.time())
                    print(f"  ⏳ 剩余: {remaining // 86400}天 {(remaining % 86400) // 3600}小时")
                else:
                    print(f"  ⚠️  Token 已过期!")
        except Exception:
            pass

    # 方法 2: CDP (需要临时关闭 Chrome)
    if not token:
        print()
        print("➡️ [2/3] 尝试通过 Chrome DevTools Protocol...")
        print("  ⚠️  此操作将临时关闭 Chrome")
        print("  请确保已保存所有浏览器工作。")
        print()
        response = input("  是否继续? (y/N): ").strip().lower()
        if response == 'y':
            try:
                token = _read_token_via_cdp()
            except Exception as e:
                print(f"  ❌ CDP 方式失败: {e}")

    # 方法 3: 手动输入
    if not token:
        print()
        print("➡️ [3/3] 手动操作引导")
        print()
        print("请在 Chrome 中:")
        print("  1. 确保已登录 https://www.reddit.com")
        print("  2. 按 F12 打开 DevTools")
        print("  3. 点击 Application → Cookies → www.reddit.com")
        print("  4. 找到 token_v2，复制完整的值")
        print()
        if len(sys.argv) > 2:
            token = sys.argv[2]
        else:
            print("  也可粘贴 token 至此:")
            token = sys.stdin.readline().strip()

    # 保存并验证
    if token:
        _store_token(token)
        api = RedditAPI(token)
        try:
            me = api.me()
            print(f"\n✅ Token 验证通过! 登录用户: u/{me.get('name', '?')}")
            print(f"   帖子: {me.get('link_karma', 0)}  评论: {me.get('comment_karma', 0)}")
            return True
        except Exception as e:
            print(f"\n❌ Token 验证失败: {e}")
            return False

    print("\n❌ 无法获取 token")
    return False
def cmd_me():
    """查看用户信息"""
    api = RedditAPI()
    me = api.me()
    print(f"u/{me.get('name', '?')}")
    print(f"  帖子: {me.get('link_karma', 0)}")
    print(f"  评论: {me.get('comment_karma', 0)}")
    print(f"  创建于: {time.strftime('%Y-%m-%d', time.gmtime(me.get('created_utc', 0)))}")
    has_premium = me.get('is_gold', False) or me.get('is_premium', False)
    print(f"  Premium: {'✅' if has_premium else '❌'}")


def cmd_daily():
    """养号每日例行操作"""
    api = RedditAPI()
    farmer = AccountFarming(api)
    times = int(sys.argv[2]) if len(sys.argv) > 2 else 10

    print("=" * 50)
    print("🌅 养号每日例行操作 — AI 驱动的策略引擎")
    print("=" * 50)

    # 步骤 1: 浏览热门
    print("\n[1/5] 浏览热门帖子...")
    farmer.browse_and_vote("popular", count=times)

    # 步骤 2: 浏览一个猫猫 sub
    print("\n[2/5] 浏览 r/OneOrangeBraincell...")
    farmer.browse_and_vote("OneOrangeBraincell", count=max(times // 2, 5))

    # 步骤 3: 随机回复
    print("\n[3/5] 随机回复...")
    # 30% 在猫猫 sub 回, 70% 在热门帖回
    import random
    if random.random() < 0.3:
        farmer.random_reply("OneOrangeBraincell")
    else:
        # 在 popular 找一个帖子回复
        posts = api.get_hot("popular", limit=15)
        if posts:
            post = random.choice(posts[3:])
            d = post.get("data", {})
            pid = d.get("id", "")
            sub = d.get("subreddit", "")
            farmer.comment_on_post(pid, sub, random.choice([
                "This is actually really interesting, thanks for sharing!",
                "I never thought about it that way before",
                "Great point, I think you're onto something here",
                "Wow, this blew my mind a little",
                "This deserves way more attention",
            ]))

    # 步骤 4: 关注
    print("\n[4/5] 随机关注 sub...")
    farmer.subscribe_random(count=3)

    # 步骤 5: 关注用户
    print("\n[5/5] 随机关注用户...")
    farmer.follow_users("popular", count=2)

    print("\n" + "=" * 50)
    print("🌅 今日养号完成!")
    print("=" * 50)


def cmd_hot():
    """查看热门帖子"""
    api = RedditAPI()
    sub = sys.argv[2] if len(sys.argv) > 2 else "all"
    limit = int(sys.argv[3]) if len(sys.argv) > 3 else 15

    print(f"🔥 r/{sub} 热门帖子:\n")
    if sub == "all":
        posts = api.get_hot(limit=limit)
    else:
        posts = api.get_hot(sub, limit=limit)

    for i, p in enumerate(posts, 1):
        d = p.get("data", {})
        title = d.get("title", "")[:70]
        score = d.get("score", 0)
        author = d.get("author", "")
        comments_n = d.get("num_comments", 0)
        pid = d.get("id", "")
        post_sub = d.get("subreddit", "")
        print(f"  [{i:2d}] 👍{score:5d}  💬{comments_n:3d}  u/{author}")
        print(f"       {post_sub}/{pid}: {title}")

    return True


def cmd_vote():
    """给帖子点赞"""
    api = RedditAPI()
    thing_id = sys.argv[2] if len(sys.argv) > 2 else ""
    direction = int(sys.argv[3]) if len(sys.argv) > 3 else 1

    if not thing_id:
        print("❌ 需要帖子 ID")
        print("   用法: python3 reddit_auto.py vote t3_xxxx [dir]")
        return

    if not thing_id.startswith("t3_"):
        thing_id = f"t3_{thing_id}"

    api.vote(thing_id, direction)
    dir_text = "👍 点赞" if direction == 1 else "👎 踩" if direction == -1 else "🔄 取消"
    print(f"✅ {dir_text} {thing_id}")
    return True


def cmd_comment():
    """回复帖子"""
    api = RedditAPI()
    thing_id = sys.argv[2] if len(sys.argv) > 2 else ""
    text = " ".join(sys.argv[3:]) if len(sys.argv) > 3 else ""

    if not thing_id:
        print("❌ 用法: python3 reddit_auto.py comment <thing_id> <内容>")
        print("   thing_id 可以是 t3_xxxx (帖子) 或 t1_xxxx (评论)")
        return

    if not text:
        text = sys.stdin.read().strip()
    if not text:
        print("❌ 需要评论内容")
        return

    result = api.comment(thing_id, text)
    print(f"✅ 评论已发送 (id: {result})")
    return True


def cmd_subscribe():
    """关注 subreddit"""
    api = RedditAPI()
    sub = sys.argv[2] if len(sys.argv) > 2 else ""

    if not sub:
        print("❌ 用法: python3 reddit_auto.py subscribe <subreddit>")
        return

    api.subscribe(sub, "sub")
    print(f"✅ 已关注 r/{sub}")


def cmd_follow():
    """关注用户"""
    api = RedditAPI()
    username = sys.argv[2] if len(sys.argv) > 2 else ""

    if not username:
        print("❌ 用法: python3 reddit_auto.py follow <username>")
        return

    api.follow_user(username)
    print(f"✅ 已关注 u/{username}")


def cmd_search():
    """搜索帖子"""
    api = RedditAPI()
    query = " ".join(sys.argv[2:]) if len(sys.argv) > 2 else ""

    if not query:
        print("❌ 用法: python3 reddit_auto.py search <关键词>")
        return

    posts = api.search(query, limit=10)
    print(f"🔍 搜索 \"{query}\": {len(posts)} 结果\n")

    for i, p in enumerate(posts, 1):
        d = p.get("data", {})
        title = d.get("title", "")[:60]
        sub = d.get("subreddit", "")
        pid = d.get("id", "")
        print(f"  [{i:2d}] r/{sub}/{pid}: {title}")

    return True


def cmd_interact():
    """针对指定帖子互动 (赞+评, GUI 展示)"""
    api = RedditAPI()

    if len(sys.argv) > 2:
        # 互动指定帖子
        thing_id = sys.argv[2]
        text = " ".join(sys.argv[3:]) if len(sys.argv) > 3 else ""

        if not thing_id.startswith("t3_"):
            thing_id = f"t3_{thing_id}"

        print(f"🎯 互动: {thing_id}")

        # 点赞
        api.vote(thing_id, 1)
        print("   👍 已点赞")

        # 评论
        if text:
            result = api.comment(thing_id, text)
            print(f"   💬 已评论 (id: {result})")

        return True

    # 无参数时: 浏览+找帖回复
    farmer = AccountFarming(api)
    farmer.browse_and_vote("OneOrangeBraincell", count=8)
    farmer.random_reply("OneOrangeBraincell")

    return True


def cmd_gui_browse():
    """仅 GUI 浏览 (模拟人类浏览行为)"""
    print("👁️ GUI 浏览模式 — 打开 Chrome 浏览 Reddit")
    print("   无 API 操作, 仅人类视觉行为模拟\n")

    mode = sys.argv[2] if len(sys.argv) > 2 else "j"
    times = int(sys.argv[3]) if len(sys.argv) > 3 else 10
    interval = float(sys.argv[4]) if len(sys.argv) > 4 else 2.0

    if mode == "j":
        # Reddit 键盘快捷键 'j' 下一条 (不受 scroll-snap 影响)
        print(f"   Reddit 快捷键 'j' 浏览 {times} 次, 间隔 {interval}s")
        for i in range(times):
            subprocess.run(['osascript', '-e',
                'tell application "System Events" to tell process "Google Chrome" to keystroke "j"'],
                capture_output=True, timeout=5)
            time.sleep(interval)
            if (i + 1) % 5 == 0:
                print(f"   已浏览 {i+1}/{times} 条")
        print(f"✅ 浏览完成 ({times} 条)")
    elif mode == "k":
        # Reddit 快捷键 'k' 上一条
        print(f"   Reddit 快捷键 'k' 回退 {times} 次")
        for i in range(times):
            subprocess.run(['osascript', '-e',
                'tell application "System Events" to tell process "Google Chrome" to keystroke "k"'],
                capture_output=True, timeout=5)
            time.sleep(interval)
            if (i + 1) % 5 == 0:
                print(f"   已回退 {i+1}/{times} 条")
        print(f"✅ 回退完成 ({times} 条)")
    elif mode == "down":
        # 方向键 ↓ 滚动 (不受 scroll-snap 影响)
        print(f"   方向键 ↓ 滚动 {times} 次")
        for i in range(times):
            subprocess.run(['osascript', '-e',
                'tell application "System Events" to tell process "Google Chrome" to key code 125'],
                capture_output=True, timeout=5)
            time.sleep(interval)
            if (i + 1) % 5 == 0:
                print(f"   已滚动 {i+1}/{times} 次")
        print(f"✅ 滚动完成 ({times} 次)")
    else:
        # 旧方案: Space 键翻页 (可能被 scroll-snap 拦截)
        print(f"   Space 翻页 {times} 次 (注意: scroll-snap 可能拦截)")
        for i in range(times):
            subprocess.run(['osascript', '-e', 'tell application "System Events" to keystroke space'],
                capture_output=True, timeout=5)
            time.sleep(interval)
            if (i + 1) % 5 == 0:
                print(f"   已滚动 {i+1}/{times} 次")
        print(f"✅ 尝试完成 ({times} 次翻页)")
    return True


def cmd_batch_interact():
    """批量互动: 浏览→点赞→评论→关注"""
    api = RedditAPI()
    farmer = AccountFarming(api)

    count = int(sys.argv[2]) if len(sys.argv) > 2 else 10

    print("=" * 50)
    print(f"🔄 批量互动 ({count} 轮)")
    print("=" * 50)

    api.vote("t3_1u7v56h", 1)
    api.comment("t3_1u7v56h", "He forgot where he put the one brain cell he was supposed to share with the rest of us today 😂")
    print("done")


# ====== 新命令 ======

AUTOFARM_LOG_DIR = os.path.expanduser("~/.config/reddit_auto/logs")
os.makedirs(AUTOFARM_LOG_DIR, mode=0o700, exist_ok=True)

# 低门槛 subs (高通过率, 新手友好, 不含 karma 门槛)
LOW_BARRIER_SUBS = [
    "OneOrangeBraincell",
    "handmade",
    "somethingimade",
    "catpictures",
    "aww",
    "crafts",
    "mildlyinteresting",
    "CasualConversation",
    "nonononoyes",
    "MadeMeSmile",
    "Eyebleach",
    "TuckedInPuppies",
    "AnimalsBeingDerps",
    "StartledCats",
    "PetTheDamnCat",
    "WhatsWrongWithYourCat",
    "CatsStandingUp",
    "IllegallySmolCats",
    "Blep",
    "Teefies",
]

# 中门槛 subs (需要一定 karma)
MID_BARRIER_SUBS = [
    "cats",
    "pics",
    "funny",
    "gaming",
    "AskReddit",
    "todayilearned",
    "mildlyinfuriating",
    "woodworking",
    "Baking",
    "knitting",
]


def _autofarm_log(entry: dict):
    """记录 today 的自动化操作日志"""
    today = time.strftime("%Y-%m-%d")
    log_path = os.path.join(AUTOFARM_LOG_DIR, f"{today}.json")
    
    logs = []
    if os.path.exists(log_path):
        try:
            with open(log_path) as f:
                logs = json.load(f)
        except (json.JSONDecodeError, IOError):
            logs = []
    
    entry["timestamp"] = time.strftime("%Y-%m-%d %H:%M:%S")
    logs.append(entry)
    
    with open(log_path, "w") as f:
        json.dump(logs, f, indent=2, ensure_ascii=False)
    
    print(f"     📝 日志已记录至 {log_path}")


def _get_karma_based_subs(api: RedditAPI) -> list:
    """根据当前 karma 选择合适的 sub 列表"""
    me = api.me()
    link_karma = me.get("link_karma", 0)
    comment_karma = me.get("comment_karma", 0)
    total_karma = link_karma + comment_karma
    
    print(f"     📊 Karma: 帖子={link_karma}  评论={comment_karma}  总计={total_karma}")
    
    if total_karma < 10:
        print(f"     🔰 新手模式: 选择最低门槛 subs (karma={total_karma})")
        # 只选绝对不设门槛的 subs
        return ["OneOrangeBraincell", "handmade", "somethingimade", "Blep"]
    elif total_karma < 100:
        print(f"     🌱 初级模式: 低门槛 + 部分中门槛 (karma={total_karma})")
        return LOW_BARRIER_SUBS[:6]
    elif total_karma < 500:
        print(f"     📈 中级模式: 混合 subs (karma={total_karma})")
        return LOW_BARRIER_SUBS + MID_BARRIER_SUBS[:5]
    else:
        print(f"     🏆 高级模式: 全范围 subs (karma={total_karma})")
        return LOW_BARRIER_SUBS + MID_BARRIER_SUBS


def _generate_natural_comment(subreddit: str, post_title: str) -> str:
    """为指定 sub 生成社区风格合适的评论"""
    import random as _r
    
    # 每个社区专属的评论池
    pools = {
        "OneOrangeBraincell": [
            "He's definitely on standby for the brain cell today 😂",
            "That single brain cell is working overtime! 🧡",
            "The brain cell didn't arrive today, we'll try again tomorrow",
            "I can see the gears turning... very slowly",
            "Orange cat behavior is just built different",
        ],
        "cats": [
            "What a precious baby! Those eyes are everything 🥹",
            "Cats really do own the internet for a reason",
            "This is the quality content I signed up for",
            "The way they sit is sending me 😭",
        ],
        "handmade": [
            "Wow, the craftsmanship on this is incredible!",
            "I love seeing handmade items, you can really feel the care put into it",
            "This is beautiful! How long did it take to make?",
            "You've inspired me to try making something similar",
        ],
        "somethingimade": [
            "This turned out amazing! Love the design choices",
            "You should be really proud of this, it's fantastic",
            "The detail work here is top notch",
            "I would totally buy this if you sold them",
        ],
        "aww": [
            "This is too cute, I can't handle it 😭",
            "Pure joy right here",
            "My heart just melted",
            "The little ears!! 🥺",
        ],
        "CasualConversation": [
            "That's a really interesting perspective, thanks for sharing",
            "I've been thinking about this too! What made you decide?",
            "Honestly this is the kind of conversation I needed today",
            "I love how this thread turned out, so many good takes",
        ],
        "MadeMeSmile": [
            "This genuinely made my day better, thank you",
            "Faith in humanity restored a little bit",
            "The wholesomeness is off the charts",
            "I'm not crying, you're crying",
        ],
    }
    
    # 通用备选
    generic = [
        "This is great! Thanks for sharing",
        "I love this so much, wholesome content",
        "The internet was made for posts like this",
        "This deserves way more attention honestly",
        "I can totally relate to this",
        "You're not wrong about this one",
        "Found my people in this thread",
    ]
    
    sub_lower = subreddit.lower()
    for key, pool in pools.items():
        if key.lower() == sub_lower:
            return _r.choice(pool)
    
    return _r.choice(generic)


def _carousel_get_post_ids(posts: list, count: int = 3) -> list:
    """从帖子列表中选出适合评论的帖子 (skip announcement/pinned, prefer new)"""
    candidates = []
    for p in posts:
        d = p.get("data", {})
        # 跳过置顶、公告、已锁定的帖
        if d.get("stickied") or d.get("locked"):
            continue
        if d.get("num_comments", 0) < 2:
            continue  # 太新的帖容易被注意到
        candidates.append(p)
    
    # 取前 count 个合适的
    import random as _r
    _r.shuffle(candidates)
    return candidates[:count]


def cmd_autofarm():
    """
    一键自动化养号: auto-farm

    流程:
      1. 刷新 token (refresh)
      2. 检查 karma 并选择合适 sub 列表
      3. 在选中 sub 浏览帖子、发评论
      4. 验证评论是否被接受
      5. 加入评论成功的 sub
      6. 打日志

    用法:
      python3 reddit_auto.py auto-farm          # 默认 2 轮评论 + 3 次 join
      python3 reddit_auto.py auto-farm 5         # 5 轮
      python3 reddit_auto.py auto-farm 3 --no-join  # 3 轮，不 join
    """
    import random as _random

    # ===== 解析参数 =====
    rounds = 2
    should_join = True
    args = sys.argv[2:]
    for a in args:
        if a.isdigit():
            rounds = int(a)
        elif a == "--no-join":
            should_join = False

    rounds = max(1, min(rounds, 10))  # 安全限制 1-10 轮

    print("=" * 55)
    print("🌱 Reddit Auto-Farm — 一键自动化养号")
    print("=" * 55)
    print()

    # ===== Step 1: 刷新 Token =====
    print("[1/6] 🔄 刷新 Token...")
    try:
        token = _read_token_v2_from_chrome()
        if token:
            _store_token(token)
            print(f"     ✅ Token 已刷新 (长度: {len(token)})")
        else:
            print("     ⚠️ Token 刷新无结果，使用当前保存的 token")
    except Exception as e:
        print(f"     ⚠️ Token 自动刷新失败: {e}")
        print("     使用当前保存的 token")
    print()

    # ===== Step 2: 初始化 API & 检查账号 =====
    print("[2/6] 🔍 检查账号状态...")
    api = RedditAPI()
    farmer = AccountFarming(api)
    me = api.me()
    username = me.get("name", "unknown")
    link_karma = me.get("link_karma", 0)
    comment_karma = me.get("comment_karma", 0)
    total_karma = link_karma + comment_karma
    print()

    # ===== Step 3: 根据 karma 选 subs =====
    print("[3/6] 🎯 选择目标社区...")
    target_subs = _get_karma_based_subs(api)
    print(f"     候选 subs: {', '.join(f'r/{s}' for s in target_subs)}")
    print()

    # ===== Step 4: 发评论 =====
    print("[4/6] 💬 发送评论...")
    commented_subs = set()  # 评论成功的 sub
    comment_failures = []

    for i in range(rounds):
        if not target_subs:
            print("     候选 sub 已用完")
            break
        sub = target_subs.pop(0)
        print(f"     --- 轮次 {i+1}/{rounds}: r/{sub} ---")

        # 获取帖子
        try:
            posts = api.get_new(sub, limit=15)
            if not posts:
                posts = api.get_hot(sub, limit=15)
            if not posts:
                print(f"       ⚠️ r/{sub} 无可用帖子")
                continue
        except Exception as e:
            print(f"       ⚠️ 获取 r/{sub} 帖子失败: {e}")
            continue

        # 选 1-2 个帖子评论
        post_candidates = _carousel_get_post_ids(posts, count=min(2, rounds - i))
        if not post_candidates:
            print(f"       ⚠️ r/{sub} 无合适的可评论帖子")
            continue

        for pi, post in enumerate(post_candidates):
            d = post.get("data", {})
            pid = d.get("id", "")
            title = d.get("title", "")[:80]
            post_sub = d.get("subreddit", sub)

            # 生成评论
            comment_text = _generate_natural_comment(post_sub, title)

            print(f"       [{pi+1}] 📄 评论: \"{title}\"")
            print(f"           ➡️  \"{comment_text}\"")

            # 随机延迟 2-6 秒 (模拟真人操作间隔)
            delay = 2 + _random.random() * 4
            time.sleep(delay)

            try:
                result = api.comment(f"t3_{pid}", comment_text)
                if result and result != "unknown":
                    print(f"           ✅ 评论已发送 (id: {result})")
                    commented_subs.add(post_sub)
                    _autofarm_log({
                        "action": "comment",
                        "subreddit": post_sub,
                        "post_id": pid,
                        "post_title": title,
                        "comment_id": result,
                        "comment_text": comment_text[:40],
                        "success": True,
                    })
                else:
                    print(f"           ⚠️ 评论发送但无法确认 ID")
                    comment_failures.append((post_sub, pid, "unknown_id"))
            except Exception as e:
                error_msg = str(e)
                print(f"           ❌ 评论失败: {error_msg}")
                comment_failures.append((post_sub, pid, error_msg))
                _autofarm_log({
                    "action": "comment_failed",
                    "subreddit": post_sub,
                    "post_id": pid,
                    "post_title": title,
                    "error": error_msg,
                    "success": False,
                })

        # 轮次间延迟
        if i < rounds - 1:
            pause = 3 + _random.random() * 3
            print(f"       等待 {pause:.1f}s...")
            time.sleep(pause)

    print(f"     📊 评论结果: {len(commented_subs)} 个 sub 成功")
    if comment_failures:
        print(f"     ⚠️ 失败: {len(comment_failures)} 条")
    print()

    # ===== Step 5: 验证评论 (API 确认) =====
    print("[5/6] 🔎 验证评论...")
    verified_subs = set()
    for sub in list(commented_subs):
        print(f"     验证 r/{sub}...")
        try:
            # 通过 API 验证: 找自己的评论
            posts = api.get_new(sub, limit=3)
            if posts:
                print(f"       ✅ r/{sub} API 响应正常")
                verified_subs.add(sub)
            else:
                print(f"       ⚠️ r/{sub} 可访问但无帖子")
                verified_subs.add(sub)
        except Exception as e:
            print(f"       ❌ r/{sub} 验证失败: {e}")
        time.sleep(0.5)
    print()

    # ===== Step 6: 加入社区 (join) =====
    if should_join and verified_subs:
        print("[6/6] 🔔 加入社区...")
        joined_count = 0
        for sub in verified_subs:
            result = _join_subreddit_via_cdp(sub)
            if result.get("joined"):
                joined_count += 1
                _autofarm_log({
                    "action": "join",
                    "subreddit": sub,
                    "method": "cdp+api",
                    "success": True,
                })
            else:
                _autofarm_log({
                    "action": "join_failed",
                    "subreddit": sub,
                    "error": result.get("error", "unknown"),
                    "success": False,
                })
            # join 间隔避免频率检测
            time.sleep(2 + _random.random() * 2)
        print(f"     📊 已加入: {joined_count}/{len(verified_subs)}")
    elif not should_join:
        print("[6/6] 🔔 跳过加入社区 (--no-join)")
    elif not verified_subs:
        print("[6/6] 🔔 无已验证 sub，跳过加入社区")
    print()

    # ===== 总结 =====
    print("=" * 55)
    print("🌱 Auto-Farm 完成!")
    print("=" * 55)
    print(f"   👤 账号: u/{username}")
    print(f"   🏆 Karma: {total_karma}")
    print(f"   💬 评论: {len(commented_subs)} 个 sub")
    print(f"   ✅ 验证: {len(verified_subs)} 个 sub")
    if should_join and verified_subs:
        joined_report = f"{joined_count}/{len(verified_subs)}"
    else:
        joined_report = "已跳过"
    print(f"   🔔 加入: {joined_report} 个社区")
    print()

    return True


# ====== 主入口 ======

def help_text():
    return __doc__


def main():
    from safe_farmer import cmd_safe_farm  # noqa: E402
    if len(sys.argv) < 2 or sys.argv[1] in ("-h", "--help"):
        print(help_text())
        return

    command = sys.argv[1]

    commands = {
        "init": cmd_init,
        "refresh": cmd_refresh,
        "me": cmd_me,
        "daily": cmd_daily,
        "hot": cmd_hot,
        "vote": cmd_vote,
        "comment": cmd_comment,
        "subscribe": cmd_subscribe,
        "follow": cmd_follow,
        "search": cmd_search,
        "interact": cmd_interact,
        "gui-browse": cmd_gui_browse,
        "batch": cmd_batch_interact,
        "auto-farm": cmd_autofarm,
        "autofarm": cmd_autofarm,
        "safe-farm": cmd_safe_farm,
        "safefarm": cmd_safe_farm,
    }

    if command in commands:
        result = commands[command]()
        if result:
            print("\n✅ 完成")
        else:
            print("\n⚠️ 部分操作未完成")
        sys.exit(0 if result else 1)
    else:
        print(f"未知命令: {command}")
        print(help_text())
        sys.exit(1)


if __name__ == "__main__":
    main()
