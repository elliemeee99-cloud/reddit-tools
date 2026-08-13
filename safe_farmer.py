"""
Reddit 安全自动养号引擎
========================

替代 cmd_autofarm 的安全版本，核心改进：
- Grace Period：新号先浏览后写
- 节奏控制：模拟真人操作密度
- 可见性检测链：评论后验证是否 visible
- 健康度评分：持续追踪账号状态
- DeepSeek 评论生成（可选）

使用方式：
  python3 reddit_auto.py safe-farm         # 默认 2 轮
  python3 reddit_auto.py safe-farm 5       # 5 轮
  python3 reddit_auto.py safe-farm 3 --no-deepseek
  python3 reddit_auto.py safe-farm 3 --no-grace
"""

import os
import sys
import json
import time
import random
from datetime import datetime, timezone
from typing import Optional

# Add parent dir so we can import reddit_auto
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import reddit_auto

# ====== Paths ======
CONFIG_DIR = os.path.expanduser("~/.config/reddit_auto")
DEEPSEEK_KEY_FILE = os.path.join(CONFIG_DIR, "deepseek_key")
GEMINI_KEY_FILE = os.path.join(CONFIG_DIR, "gemini_key")
ACCOUNTS_FILE = os.path.join(CONFIG_DIR, "accounts.json")

# ====== Grace Period ======

class GracePeriod:
    """新号前 N 天逐步开放操作权限。"""

    LITE_DAYS = 3      # 0-3: 仅浏览
    NORMAL_DAYS = 7    # 4-7: 浏览+点赞+1评论
    FULL_DAYS = 14     # 8-14: 正常低频率

    @staticmethod
    def get_account_age_days(username: str) -> Optional[int]:
        """从 accounts.json 获取账号注册天数。如果找不到，保守返回 0。"""
        try:
            with open(ACCOUNTS_FILE) as f:
                data = json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            return None

        accounts = data
        if isinstance(data, dict) and "accounts" in data:
            accounts = data["accounts"]

        for acc in (accounts if isinstance(accounts, list) else accounts.values()):
            if acc.get("username", "").lower() == username.lower():
                created = acc.get("reddit_created_at") or acc.get("created_at")
                if created:
                    created_dt = datetime.fromisoformat(created)
                    if created_dt.tzinfo is None:
                        from datetime import timezone as _tz
                        created_dt = created_dt.replace(tzinfo=_tz.utc)
                    return (datetime.now(timezone.utc) - created_dt).days
        return None

    @staticmethod
    def get_limits(account_age_days: Optional[int], comment_karma: int) -> dict:
        """
        返回当前可操作的限制：
        {"browse": bool, "vote": bool, "comment_max": int, "follow_max": int}
        """
        if account_age_days is None:
            # 未知年龄，保守模式
            return {"browse": True, "vote": False, "comment_max": 0, "follow_max": 0}

        if account_age_days < GracePeriod.LITE_DAYS:
            return {"browse": True, "vote": False, "comment_max": 0, "follow_max": 0}
        elif account_age_days < GracePeriod.NORMAL_DAYS:
            return {"browse": True, "vote": True, "comment_max": 1, "follow_max": 2}
        elif account_age_days < GracePeriod.FULL_DAYS:
            return {"browse": True, "vote": True, "comment_max": 2, "follow_max": 3}
        else:
            return GracePeriod._karma_limits(comment_karma)

    @staticmethod
    def _karma_limits(comment_karma: int) -> dict:
        if comment_karma < 10:
            return {"browse": True, "vote": True, "comment_max": 1, "follow_max": 3}
        elif comment_karma < 100:
            return {"browse": True, "vote": True, "comment_max": 2, "follow_max": 3}
        else:
            return {"browse": True, "vote": True, "comment_max": 3, "follow_max": 5}


# ====== Rhythm Engine ======

class RhythmEngine:
    """智能节奏控制，模拟真人行为模式。"""

    # 各类操作间隔（秒）
    # Reduced for console use: ~1/10th of original delays
    DELAYS = {
        "browse": (1, 3),
        "vote": (2, 5),
        "comment": (5, 15),
        "follow": (2, 4),
        "browse_page": (3, 8),  # 翻页间阅读时间
    }

    # 每日上限
    DAILY_BUDGET = {
        "comment": 10,
        "vote": 5,
        "follow": 3,
        "browse": 30,
    }

    def __init__(self, username: str | None = None):
        self.username = username
        self.operation_history = []  # [(timestamp, type), ...]
        self.last_operation_time = None
        self._load_today_log()

    def _load_today_log(self):
        """读取今日操作日志，计算已用量。"""
        today = time.strftime("%Y-%m-%d")
        log_path = os.path.join(CONFIG_DIR, "logs", f"{today}.json")
        if os.path.exists(log_path):
            try:
                with open(log_path) as f:
                    logs = json.load(f)
                for entry in logs:
                    # Filter by username if set — prevents other accounts' comments from consuming this account's budget
                    if self.username and entry.get("username", "").lower() != self.username.lower():
                        continue
                    ts = entry.get("timestamp", "")
                    op = entry.get("action", "unknown")
                    self.operation_history.append((ts, op))
            except (json.JSONDecodeError, IOError):
                pass

    def get_usage(self) -> dict:
        """返回今日各类操作已用量。"""
        usage = {"comment": 0, "vote": 0, "follow": 0, "browse": 0}
        today = time.strftime("%Y-%m-%d")
        for ts, op in self.operation_history:
            if not ts.startswith(today):
                continue
            if op in usage:
                usage[op] += 1
            elif op in ("comment", "vote", "follow", "browse"):
                usage[op] += 1
        return usage

    def can_operate(self, op_type: str) -> bool:
        """检查今日是否还能执行某类操作。"""
        usage = self.get_usage()
        return usage.get(op_type, 0) < self.DAILY_BUDGET.get(op_type, 999)

    def next_delay(self, op_type: str) -> float:
        """返回操作前等待的秒数。"""
        min_d, max_d = self.DELAYS.get(op_type, (1, 3))
        delay = random.uniform(min_d, max_d)

        # 如果距离上次操作太近，强制拉长间隔
        if self.last_operation_time:
            elapsed = time.time() - self.last_operation_time
            if elapsed < delay:
                time.sleep(delay - elapsed)

        self.last_operation_time = time.time()
        return delay

    def browse_delay(self):
        """浏览帖子间隔（翻页间阅读时间）。"""
        delay = random.uniform(*self.DELAYS["browse_page"])
        time.sleep(delay)


# ====== Visibility Verifier ======

class VisibilityVerifier:
    """三级可见性检测链。"""

    @staticmethod
    def verify_comment(api: reddit_auto.RedditAPI, post_id: str, comment_id: str, username: str) -> dict:
        """
        三级检测某条评论是否 visible。

        返回：
        {"visible": bool, "level": int, "detail": str}
        """
        # Level 1: GET 帖子评论列表
        result = VisibilityVerifier._level1(api, post_id, comment_id)
        if result["visible"]:
            return {**result, "level": 1}

        # 等待几秒再试 Level 1（Reddit 可能有延迟）
        time.sleep(5)
        result = VisibilityVerifier._level1(api, post_id, comment_id)
        if result["visible"]:
            return {**result, "level": 1}

        # Level 2: 用户 overview
        result = VisibilityVerifier._level2(api, username, comment_id)
        if result["visible"]:
            return {**result, "level": 2}

        # Level 3: 无 token 公开访问
        result = VisibilityVerifier._level3(post_id, comment_id)
        if result["visible"]:
            return {**result, "level": 3}

        return {"visible": False, "level": 0, "detail": "三级检测均未找到评论"}

    @staticmethod
    def _level1(api: reddit_auto.RedditAPI, post_id: str, comment_id: str) -> dict:
        """Level 1: 从帖子评论列表搜索。"""
        try:
            comments = api.get_comments(post_id, limit=50)
            for c in comments:
                d = c.get("data", {})
                if d.get("id") == comment_id:
                    return {"visible": True, "detail": f"Found in post comments (id={comment_id})"}
            return {"visible": False, "detail": "Not in post comments"}
        except Exception as e:
            return {"visible": False, "detail": f"Level 1 error: {e}"}

    @staticmethod
    def _level2(api: reddit_auto.RedditAPI, username: str, comment_id: str) -> dict:
        """Level 2: 从用户 overview 搜索。"""
        try:
            data = api._get(f"/user/{username}/overview", {"limit": 25})
            children = data.get("data", {}).get("children", [])
            for c in children:
                d = c.get("data", {})
                if d.get("id") == comment_id and d.get("kind") == "t1":
                    return {"visible": True, "detail": f"Found in user overview (id={comment_id})"}
            return {"visible": False, "detail": "Not in user overview"}
        except Exception as e:
            return {"visible": False, "detail": f"Level 2 error: {e}"}

    @staticmethod
    def _level3(post_id: str, comment_id: str) -> dict:
        """Level 3: 无 token 直接访问评论 URL。"""
        import requests
        url = f"https://www.reddit.com/r/all/comments/{post_id}/_/{comment_id}/"
        headers = {"User-Agent": reddit_auto.UA}
        try:
            r = requests.get(url, headers=headers, timeout=10, allow_redirects=False)
            if r.status_code == 200 and comment_id in r.text[:5000]:
                return {"visible": True, "detail": f"Public accessible (status={r.status_code})"}
            return {"visible": False, "detail": f"Public check: status={r.status_code}"}
        except Exception as e:
            return {"visible": False, "detail": f"Level 3 error: {e}"}


# ====== Health Score ======

class HealthScore:
    """账号健康度评分（0-100）。"""

    @staticmethod
    def calculate(api: reddit_auto.RedditAPI, username: str,
                  comment_visible_rate: float = 1.0,
                  shadowban_detected: bool = False) -> dict:
        """
        计算账号健康度。

        返回：
        {"score": int, "factors": dict}
        """
        if shadowban_detected:
            return {"score": 0, "factors": {"shadowban": "Detected, score=0"}}

        score = 100
        factors = {}

        # 获取账号信息
        try:
            me = api.me()
            link_karma = me.get("link_karma", 0)
            comment_karma = me.get("comment_karma", 0)
            total_karma = link_karma + comment_karma
            factors["karma"] = {"link": link_karma, "comment": comment_karma, "total": total_karma}
        except Exception as e:
            factors["karma_error"] = str(e)
            total_karma = 0

        # 评论可见率权重
        if comment_visible_rate < 0.5:
            score -= 40
            factors["visible_rate"] = f"Too low ({comment_visible_rate:.0%}), -40"
        elif comment_visible_rate < 0.8:
            score -= 15
            factors["visible_rate"] = f"Below target ({comment_visible_rate:.0%}), -15"
        else:
            factors["visible_rate"] = f"Good ({comment_visible_rate:.0%})"

        # 账号太新且 karma 太低
        age_days = GracePeriod.get_account_age_days(username)
        if age_days is not None and age_days > 7 and total_karma < 5:
            score -= 20
            factors["karma_growth"] = f"Low karma ({total_karma}) after {age_days}d, -20"

        # 近期操作异常
        rhythm = RhythmEngine()
        usage = rhythm.get_usage()
        if usage.get("comment", 0) > 10:  # 注释过多
            score -= 15
            factors["comment_volume"] = f"High ({usage['comment']}), -15"

        # 检查用户是否被 banned
        try:
            me_check = api._get("/api/v1/me")
            if me_check.get("is_suspended", False):
                score -= 100
                factors["suspended"] = "Account suspended!"
        except Exception:
            pass

        score = max(0, min(100, score))
        return {"score": score, "factors": factors}


# ====== PostScorer — LLM 驱动帖子评分引擎 ======

class PostScorer:
    """LLM 驱动帖子评分引擎。评分 >= 7 分才进入评论阶段。"""

    SCORE_THRESHOLD = 7

    DIMENSIONS = {
        "customer_authenticity": "Is this a real person asking a genuine question or sharing a real problem? (0-10)",
        "need_intensity": "Does this post express a clear need, pain point, or purchase intent? (0-10)",
        "timeliness": "Was this posted within the last 24 hours? (0-10, 10=fresh, 0=old)",
        "heat": "Combined upvote count and comment count indicating community engagement. (0-10)",
        "is_c_end": "Is this a C-end consumer (individual) asking for personal use? (yes/no)",
        "is_b_end": "Is this a small B-end business asking for commercial use? (yes/no)",
    }

    def __init__(self):
        self.api_key = self._load_key()

    def _load_key(self) -> Optional[str]:
        if os.path.exists(GEMINI_KEY_FILE):
            with open(GEMINI_KEY_FILE) as f:
                key = f.read().strip()
                if key:
                    print("     PostScorer: Gemini key loaded")
                    return key
        print("     PostScorer: No Gemini key, fallback to rule engine")
        return None

    def _rule_based_score(self, post_data: dict) -> dict:
        """Rule engine fallback scoring."""
        d = post_data.get("data", post_data)
        title = (d.get("title", "") or "").lower()
        score = d.get("score", 0)
        num_comments = d.get("num_comments", 0)
        created_utc = d.get("created_utc", 0)

        # timeliness: age < 24h -> 8, else -> 3
        import time as _time
        age_hours = (_time.time() - created_utc) / 3600 if created_utc else 999
        timeliness = 8 if age_hours < 24 else 3

        # heat: upvotes > 50 and comments > 5 -> 7
        heat = 7 if (score > 50 and num_comments > 5) else 3 if (score > 10 or num_comments > 2) else 1

        # need_intensity: keyword matching
        keywords = ["help", "question", "recommend", "anyone", "suggest", "looking for",
                     "need", "issue", "problem", "worth", "best", "thoughts"]
        need_intensity = 0
        for kw in keywords:
            if kw in title:
                need_intensity += 2
        need_intensity = min(need_intensity, 10)

        # customer_authenticity: simple heuristic
        customer_authenticity = 5
        if age_hours < 24 and len(title) > 10:
            customer_authenticity = 7

        total = customer_authenticity + need_intensity + timeliness + heat
        total_score = min(10, round(total / 4))

        return {
            "score": total_score,
            "details": {
                "customer_authenticity": customer_authenticity,
                "need_intensity": need_intensity,
                "timeliness": timeliness,
                "heat": heat,
                "is_c_end": need_intensity >= 4,
                "is_b_end": False,
                "method": "rule_based",
            }
        }

    def _llm_score(self, post_data: dict) -> Optional[dict]:
        """Score using Gemini API."""
        if not self.api_key:
            return None

        d = post_data.get("data", post_data)
        title = d.get("title", "") or ""
        content = d.get("selftext", d.get("body", "")) or ""
        subreddit = d.get("subreddit", "")
        score = d.get("score", 0)
        num_comments = d.get("num_comments", 0)

        prompt = (
            "You are a Reddit post scoring assistant for a company that sells pet supplies/lifestyle products.\n\n"
            "Score this Reddit post on the following dimensions (0-10 for each):\n\n"
            "1. customer_authenticity: Is this a real person asking a genuine question?\n"
            "2. need_intensity: Does this post express a clear need, pain point, or purchase intent?\n"
            "3. timeliness: Was this posted within the last 24 hours?\n"
            "4. heat: Combined upvote + comment count engagement level.\n\n"
            "Also classify: is this a C-end consumer or B-end business?\n\n"
            f"Post title: {title}\n"
            f"Post content: {content[:200]}\n"
            f"Subreddit: {subreddit}\n"
            f"Upvotes: {score}\n"
            f"Comments: {num_comments}\n\n"
            'Return JSON: {"customer_authenticity": N, "need_intensity": N, "timeliness": N, "heat": N, "is_c_end": bool, "is_b_end": bool, "total_score": N}\n'
        )

        try:
            import requests
            resp = requests.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={self.api_key}",
                headers={
                    "Content-Type": "application/json",
                },
                json={
                    "contents": [
                        {"parts": [{"text": f"You are a Reddit post scoring assistant. Return only valid JSON.\n\n{prompt}"}]}
                    ],
                    "generationConfig": {
                        "maxOutputTokens": 200,
                        "temperature": 0.3,
                    },
                },
                timeout=15,
            )
            data = resp.json()
            text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
            # extract JSON
            import re as _re
            json_match = _re.search(r'\{.*\}', text, _re.DOTALL)
            if json_match:
                result = json.loads(json_match.group())
                total = result.get("total_score", 0)
                if not isinstance(total, (int, float)):
                    total = 0
                for key in ("is_c_end", "is_b_end"):
                    if key in result and not isinstance(result[key], bool):
                        result[key] = str(result[key]).lower() in ("true", "yes", "1")
                result["method"] = "llm"
                return {
                    "score": int(round(total)),
                    "details": result,
                }
            return None
        except Exception as e:
            print(f"     PostScorer API call failed: {e}")
            return None

    def score(self, post_data: dict) -> dict:
        """Score a single post. Returns {"score": int, "details": dict}"""
        llm_result = self._llm_score(post_data)
        if llm_result:
            return llm_result
        return self._rule_based_score(post_data)

    def score_batch(self, posts: list, min_score: int = 7) -> list:
        """Batch score, return posts with score >= min_score sorted descending. Max 10 posts scored."""
        scored = []
        to_score = posts[:10]
        print(f"     PostScorer: scoring {len(to_score)} posts...")

        for i, post in enumerate(to_score):
            result = self.score(post)
            data = post.get("data", post)
            title = data.get("title", "")[:60]
            s = result["score"]
            scored.append((s, post, result))
            method = result["details"].get("method", "?")
            print(f"       [{i+1}/{len(to_score)}] score={s} \"{title}\" — {method}")

        qualified = [(s, post, result) for s, post, result in scored if s >= min_score]
        qualified.sort(key=lambda x: x[0], reverse=True)

        result_posts = []
        for s, post, details in qualified:
            data = post.get("data", post)
            result_posts.append({
                "post": post,
                "score": s,
                "details": details,
            })

        print(f"       OK: {len(result_posts)}/{len(to_score)} qualified (>= {min_score})")
        return result_posts


# ====== Gemini Comment Generator ======

class DeepSeekCommentGenerator:
    """使用 Gemini API 生成自然、多样化的评论。"""

    STYLES = {
        "agree": "Agree with the post briefly. Sound like a real person scrolling on their phone — short, maybe a typo, no perfect grammar.",
        "add_value": "Add a personal observation or quick experience related to this. Be genuine, not helpful. No 'I think' or 'In my experience' — just say it.",
        "question": "Ask one casual question. Not a deep question. Something a random passerby might actually ask.",
        "humor": "Make a light, offhand joke. Not a punchline. More like a witty aside you'd mutter to yourself.",
        "relate": "Share one quick personal thing that this post reminded you of. No storytelling. Just 'oh yeah, that reminds me of X'.",
        "conversation": "React like you're talking to a friend. Short. A little opinionated. Don't over-explain.",
    }

    def __init__(self):
        self.api_key = self._load_key()

    def _load_key(self) -> Optional[str]:
        if os.path.exists(GEMINI_KEY_FILE):
            with open(GEMINI_KEY_FILE) as f:
                key = f.read().strip()
                if key:
                    print("     Gemini key loaded")
                    return key
        print("     No Gemini key, fallback to static templates")
        return None

    def generate(self, subreddit: str, post_title: str, post_content_snippet: str = "") -> Optional[str]:
        """Generate a natural comment. Returns None for static template fallback."""
        if not self.api_key:
            return None

        style = random.choice(list(self.STYLES.keys()))
        style_desc = self.STYLES[style]

        prompt = (
            f"r/{subreddit} - {post_title}\n\n"
            f"Write one short comment in response to this post. {style_desc}\n\n"
            "RULES:\n"
            "- MAX 2 SENTENCES. Ideally 1.\n"
            "- NO emojis\n"
            "- NO markdown, NO quotes, NO asterisks\n"
            "- NO ALL CAPS. Write like a normal person texting.\n"
            "- AVOID AI phrases: 'This is beautiful', 'Thanks for sharing', 'I love this', 'Wholesome', 'Made my day', 'This deserves more attention'\n"
            "- AVOID being generic. Reference something specific from the post.\n"
            "- WRONG: 'This is incredible, the craftsmanship is amazing'\n"
            "- RIGHT: 'oh wow that came out great'\n"
            "- WRONG: 'This deserves way more attention'\n"
            "- RIGHT: 'wait this is actually really cool'\n"
            "- If unsure, just react like a person scrolling on their phone. Short and casual.\n"
        )
        if post_content_snippet:
            prompt += f"Post content: {post_content_snippet[:200]}\n"

        try:
            import requests
            system_prompt = "You write casual Reddit comments. No markdown. No quotes. 1-2 sentences."
            resp = requests.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={self.api_key}",
                headers={
                    "Content-Type": "application/json",
                },
                json={
                    "contents": [
                        {"parts": [{"text": f"{system_prompt}\n\n{prompt}"}]}
                    ],
                    "generationConfig": {
                        "maxOutputTokens": 120,
                        "temperature": 1.0,
                    },
                },
                timeout=15,
            )
            data = resp.json()
            text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
            text = text.strip('"').strip("'").strip()
            if 3 < len(text) < 280:
                print(f"     [Gemini] style={style} comment=\"{text[:60]}...\"")
                return text
            return None
        except Exception as e:
            print(f"     Gemini API call failed: {e}")
            return None


# ====== Safe Farmer ======

class SafeFarmer:
    """安全养号引擎主类。"""

    def __init__(self, api: reddit_auto.RedditAPI, username: str,
                 deepseek_enabled: bool = True, grace_period_enabled: bool = True):
        self.api = api
        self.username = username
        self.deepseek_enabled = deepseek_enabled
        self.grace_period_enabled = grace_period_enabled
        self.rhythm = RhythmEngine(username=username)
        self.comment_generator = DeepSeekCommentGenerator() if deepseek_enabled else None
        self.logs = []

        # 账号信息
        me = api.me()
        self.link_karma = me.get("link_karma", 0)
        self.comment_karma = me.get("comment_karma", 0)
        self.total_karma = self.link_karma + self.comment_karma

        # Grace Period
        self.age_days = GracePeriod.get_account_age_days(username)
        if self.grace_period_enabled and self.age_days is not None:
            self.limits = GracePeriod.get_limits(self.age_days, self.comment_karma)
        else:
            # Grace Period 禁用或无法确定年龄 → 按 karma 限制
            self.limits = GracePeriod._karma_limits(self.comment_karma)

        # Shadowban 跟踪（放在 joined_subs 初始化前，确保被引用前已定义）
        self.shadowban_suspected = False
        self.consecutive_invisible = 0
        self.total_comments_today = 0
        self.visible_comments_today = 0

        # 已加入的社区（防止重复加入）——优先从存储读取，避免 Reddit API 路径问题
        self.joined_subs = set()
        try:
            from account_store import AccountStore
            store = AccountStore()
            acct = store.get(self.username, public=True)
            if acct:
                stored = acct.get("joined_subs", [])
                if stored:
                    self.joined_subs = set(s.lower() for s in stored if s)
                    print(f"   从存储读取 {len(self.joined_subs)} 个已加入社区")
        except Exception as e:
            print(f"   [WARN] 从存储读取 joined_subs 失败: {e}")

        # 尝试从 Reddit API 获取已加入社区（/api/v1/me/subreddits 是 OAuth2 兼容路径）
        # 但绕过 get_subreddits("subscriber") 因为旧路径 404
        try:
            raw = api._request("GET", "/api/v1/me/subreddits", params={"limit": 100, "where": "subscriber"})
            if raw.status_code == 200:
                data = raw.json()
                api_joined_subs = set()
                for child in data.get("data", {}).get("children", []):
                    display_name = child.get("data", {}).get("display_name", "")
                    if display_name:
                        api_joined_subs.add(display_name.lower())
                if len(api_joined_subs) > len(self.joined_subs):
                    self.joined_subs = api_joined_subs
                    from account_store import AccountStore
                    AccountStore().update(
                        self.username,
                        {"joined_subs": list(self.joined_subs)},
                    )
                    print(f"   从 API 同步 {len(self.joined_subs)} 个已加入社区到存储")
                elif api_joined_subs:
                    print(f"   从 API 读取 {len(api_joined_subs)} 个已加入社区（与存储一致）")
        except Exception as e:
            print(f"   [WARN] /api/v1/me/subreddits 失败: {e}")

        # health_result 初始化
        self.health_result = {"score": 100}

    def _log(self, phase: str, action: str, detail: str, success: bool = True, **extra):
        entry = {
            "phase": phase,
            "action": action,
            "detail": detail,
            "success": success,
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "username": self.username,
            **extra,
        }
        self.logs.append(entry)
        reddit_auto._autofarm_log(entry)
        # 同时追加到 RhythmEngine 的 operation_history，确保每日预算实时更新
        self.rhythm.operation_history.append((entry.get("timestamp", ""), entry.get("action", "unknown")))

    def _browse_phase(self, rounds: int = 2):
        """Phase 1: 浏览阶段。"""
        print("\n[Phase 1/6] 浏览阶段...")
        if not self.limits["browse"]:
            print("   Grace Period 限制：今日不允许浏览")
            return

        # 选择 subs
        subs = reddit_auto._get_karma_based_subs(self.api)
        if not subs:
            subs = ["popular"]

        browsed = 0
        for sub in subs[:rounds]:
            if not self.rhythm.can_operate("browse"):
                break
            try:
                posts = self.api.get_hot(sub, limit=10)
                count = len(posts)
                browsed += count
                print(f"   r/{sub} — {count} 篇浏览")
                self._log("browse", "browse", f"r/{sub}: {count} posts", subreddit=sub)
                # 模拟阅读延迟（30-120 秒/页）
                self.rhythm.browse_delay()
                self.rhythm.next_delay("browse")
            except Exception as e:
                print(f"   r/{sub} 浏览异常: {e}")

        print(f"   浏览 {browsed} 篇帖子")

    def _vote_phase(self, rounds: int = 3):
        """Phase 2: 点赞阶段。"""
        print("\n[Phase 2/6] 点赞阶段...")
        if not self.limits["vote"]:
            print("   Grace Period 限制：今日不允许点赞")
            return

        subs = reddit_auto._get_karma_based_subs(self.api)
        voted = 0
        for sub in subs[:2]:
            if not self.rhythm.can_operate("vote"):
                break
            try:
                posts = self.api.get_hot(sub, limit=10)
                for post in posts[:rounds]:
                    if not self.rhythm.can_operate("vote"):
                        break
                    data = post.get("data", {})
                    pid = data.get("id", "")
                    score = data.get("score", 0)
                    title = data.get("title", "")[:60]

                    # 只给高赞帖点赞（score > 100，避免给垃圾帖点赞）
                    if score < 100:
                        continue

                    post_url = f"https://www.reddit.com/r/{sub}/comments/{pid}/_/"

                    try:
                        self.api.vote(f"t3_{pid}", 1)
                        voted += 1
                        print(f"   [{voted}] {title} (score={score})")
                        self._log("vote", "vote", f"t3_{pid}: {title}", post_id=pid, post_title=title, subreddit=sub, post_url=post_url)
                        self.rhythm.next_delay("vote")
                    except Exception as e:
                        print(f"   点赞失败: {e}")

                    # 10% 概率收藏
                    if random.random() < 0.1:
                        try:
                            self.api.save_post(f"t3_{pid}")
                            print(f"   收藏帖子")
                            self._log("vote", "save", f"t3_{pid}", post_id=pid, subreddit=sub)
                        except Exception:
                            pass
            except Exception as e:
                print(f"   r/{sub} 异常: {e}")

        print(f"   点赞 {voted} 条")

    def _comment_phase(self, rounds: int = 2):
        """Phase 3: 评论阶段（核心风险操作）。"""
        print("\n[Phase 3/6] 评论阶段...")
        max_comments = self.limits["comment_max"]
        if max_comments == 0:
            print("   Grace Period 限制：今日不允许评论")
            return

        if self.shadowban_suspected:
            print("   疑似 Shadowban，跳过评论")
            return

        # 取子集，不全部使用
        subs = reddit_auto._get_karma_based_subs(self.api)
        random.shuffle(subs)

        commented = 0
        self.consecutive_invisible = 0

        # rounds is the desired number of successful comments, not the number
        # of communities to inspect. A community with no eligible post should
        # not consume the only attempt when rounds=1.
        requested_comments = max(1, int(rounds))
        effective_max = min(requested_comments, max_comments)
        for sub in subs:
            if commented >= effective_max or not self.rhythm.can_operate("comment"):
                break

            try:
                posts = self.api.get_new(sub, limit=15)
                if not posts:
                    posts = self.api.get_hot(sub, limit=15)
                if not posts:
                    continue

                candidates = reddit_auto._carousel_get_post_ids(posts, count=1)
                if not candidates:
                    continue

                post = candidates[0]
                data = post.get("data", {})
                pid = data.get("id", "")
                title = data.get("title", "")[:120]

                # 生成评论
                comment_text = None
                if self.comment_generator and self.deepseek_enabled:
                    comment_text = self.comment_generator.generate(sub, title)
                if not comment_text:
                    comment_text = reddit_auto._generate_natural_comment(sub, title)

                print(f"   r/{sub}: \"{title[:50]}...\"")
                print(f"      -> \"{comment_text[:60]}...\"")

                # 等待（最长间隔）
                self.rhythm.next_delay("comment")

                # 发评论
                try:
                    result = self.api.comment(f"t3_{pid}", comment_text)
                    if result and result != "unknown":
                        commented += 1
                        self.total_comments_today += 1
                        print(f"      OK 评论已发送 (id: {result})")

                        # 评论成功后自动加入社区（订阅失败不影响后续评论验证流程）
                        if sub.lower() not in self.joined_subs:
                            try:
                                self.api.subscribe(sub)
                                self.joined_subs.add(sub.lower())
                                print(f"      自动加入 r/{sub}")
                                self._log("join", "auto_join", f"r/{sub}", subreddit=sub)
                                try:
                                    from account_store import AccountStore
                                    AccountStore().update(
                                        self.username,
                                        {"joined_subs": list(self.joined_subs)},
                                    )
                                except Exception as e:
                                    print(f"      [WARN] 持久化 joined_subs 失败: {e}")
                            except Exception as e:
                                print(f"      [WARN] 自动加入 r/{sub} 失败: {e}")

                        comment_url = f"https://www.reddit.com/r/{sub}/comments/{pid}/_/{result}"
                        post_url = f"https://www.reddit.com/r/{sub}/comments/{pid}/_/"
                        self._log("comment", "comment", f"r/{sub} t3_{pid}: {comment_text[:40]}",
                                  subreddit=sub, post_id=pid, post_title=title,
                                  comment_text=comment_text[:80], comment_url=comment_url, post_url=post_url)

                        # Post-op 验证
                        verification = VisibilityVerifier.verify_comment(
                            self.api, pid, result, self.username
                        )

                        # 将可见性检测结果写回最新一条日志（内存 + 持久文件）
                        if self.logs:
                            self.logs[-1]["verification"] = verification
                            # 同步更新日志文件中的 verification 字段
                            try:
                                import json
                                log_path = os.path.join(CONFIG_DIR, "logs", f"{time.strftime('%Y-%m-%d')}.json")
                                if os.path.exists(log_path):
                                    with open(log_path, "r+") as f:
                                        file_logs = json.load(f)
                                        # 从后往前找匹配的 comment 条目
                                        for i in range(len(file_logs) - 1, -1, -1):
                                            fl = file_logs[i]
                                            if fl.get("action") == "comment" and fl.get("post_id") == pid and fl.get("username") == self.username:
                                                fl["verification"] = verification
                                                break
                                        f.seek(0)
                                        f.truncate()
                                        json.dump(file_logs, f, indent=2, ensure_ascii=False)
                            except Exception:
                                pass
                        if verification["visible"]:
                            print(f"      OK 可见性检测通过 (Level {verification['level']})")
                            self.visible_comments_today += 1
                            self.consecutive_invisible = 0
                        else:
                            print(f"      WARN 可见性检测失败: {verification['detail']}")
                            self.consecutive_invisible += 1
                            if self.consecutive_invisible >= 2:
                                print("      连续 2 条不可见，标记 Shadowban 疑似")
                                self.shadowban_suspected = True
                                break
                    else:
                        print(f"      WARN 评论发送但无法确认 ID")
                except Exception as e:
                    print(f"      ERROR 评论失败: {e}")
                    self._log("comment", "comment_failed", f"r/{sub}: {e}", success=False, subreddit=sub, error=str(e))

            except Exception as e:
                print(f"   r/{sub} 准备评论时异常: {e}")

        print(f"   完成 {commented} 条评论")

    def _follow_phase(self):
        """Phase 4: 关注阶段。"""
        import json, os
        _dbg = {"joined_subs": sorted(list(self.joined_subs)), "time": __import__("time").strftime("%H:%M:%S")}
        with open(os.path.expanduser("~/.config/reddit_auto/debug_joined.json"), "w") as _f:
            json.dump(_dbg, _f)
        print(f"\n[Phase 4/6] 关注阶段... (joined_subs={sorted(self.joined_subs)})")
        if self.limits["follow_max"] == 0:
            print("   Grace Period 限制：今日不允许关注")
            return

        subs = reddit_auto._get_karma_based_subs(self.api)
        followed = 0
        users_followed = 0
        max_follow = min(self.limits["follow_max"], 3)

        # 1) 加入社区（跳过已加入的）
        for sub in subs[:max_follow]:
            if not self.rhythm.can_operate("follow"):
                break
            if self.shadowban_suspected:
                break
            # 跳过已经加入的社区（大小写不敏感比较）
            if sub.lower() in self.joined_subs:
                print(f"   r/{sub} 已加入，跳过")
                continue

            try:
                self.api.subscribe(sub)
                followed += 1
                self.joined_subs.add(sub.lower())
                print(f"   加入 r/{sub}")
                self._log("follow", "join", f"r/{sub}", subreddit=sub)
                # 持久化 joined_subs 到存储
                try:
                    from account_store import AccountStore
                    account_store = AccountStore()
                    account_store.update(self.username, {"joined_subs": list(self.joined_subs)})
                except Exception:
                    pass
                self.rhythm.next_delay("follow")
            except Exception as e:
                print(f"   加入 r/{sub} 失败: {e}")

        # 2) 关注热门帖子的作者（最多 1 个）
        if followed > 0 and not self.shadowban_suspected:
            try:
                posts = self.api.get_hot(subs[0], limit=10)
                authors = set()
                for p in posts:
                    a = p.get("data", {}).get("author", "")
                    if a and a != "[deleted]":
                        authors.add(a)
                if authors and self.rhythm.can_operate("follow"):
                    author = list(authors)[0]
                    try:
                        self.api.follow_user(author)
                        users_followed += 1
                        print(f"   关注 u/{author}")
                        self._log("follow", "follow_user", f"u/{author}", target_user=author)
                        self.rhythm.next_delay("follow")
                    except Exception as e:
                        print(f"   关注用户失败: {e}")
            except Exception as e:
                print(f"   获取热门作者失败: {e}")

        print(f"   加入 {followed} 个社区，关注 {users_followed} 个用户")

    def _verify_phase(self):
        """Phase 5: Post-op 验证（健康度检查）。"""
        print("\n[Phase 5/6] 健康度检查...")

        # 计算评论可见率
        visible_rate = 1.0 if self.total_comments_today == 0 else (self.visible_comments_today / self.total_comments_today)

        health = HealthScore.calculate(
            self.api, self.username,
            comment_visible_rate=visible_rate,
            shadowban_detected=self.shadowban_suspected
        )
        score = health["score"]
        factors = health["factors"]

        print(f"   健康度: {score}/100")

        if score >= 80:
            print(f"   良好")
        elif score >= 50:
            print(f"   一般: {', '.join(f'{k}={v}' for k, v in factors.items() if isinstance(v, str) and any(c.isdigit() for c in v))}")
        else:
            print(f"   警告: {', '.join(str(v) for v in factors.values() if isinstance(v, str))}")

        self._log("health", "health_check",
                  f"score={score} visible_rate={visible_rate:.0%} shadowban={self.shadowban_suspected}",
                  score=score, visible_rate=visible_rate, shadowban_suspected=self.shadowban_suspected)

        return health

    def _summary(self):
        """Phase 6: 全天总结。"""
        print("\n[Phase 6/6] 日志总结")
        print(f"   账号: u/{self.username}")
        print(f"   Karma: 帖子={self.link_karma} 评论={self.comment_karma} 总计={self.total_karma}")
        print(f"   注册天数: {self.age_days if self.age_days else '未知'}")
        print(f"   Shadowban: {'疑似' if self.shadowban_suspected else '正常'}")

        # 保存日志到 accounts.json（使用 AccountStore 避免写入冲突）
        if not hasattr(self, 'health_result'):
            self.health_result = {"score": 100}
        try:
            from account_store import AccountStore
            account_store = AccountStore()
            account_store.update(self.username, {
                "last_health_score": self.health_result.get("score", 100),
                "shadowban_suspected": self.shadowban_suspected,
                "last_safe_farm": time.strftime("%Y-%m-%d %H:%M:%S"),
            })
        except Exception as e:
            print(f"   [WARN] 保存账号状态失败: {e}")

    def run(self, rounds: int = 2, join: bool = True) -> dict:
        """运行完整养号流水线。"""
        print("=" * 55)
        print("Safe Farm -- 安全自动养号")
        print("=" * 55)
        print(f"   账号: u/{self.username}")
        print(f"   Karma: {self.total_karma}")
        print(f"   注册: {self.age_days}d")
        print(f"   Grace Period: {'启用' if self.grace_period_enabled else '跳过'}")
        print(f"     评论上限: {self.limits['comment_max']}/天")
        print(f"     点赞: {'OK' if self.limits['vote'] else 'NO'}")
        print(f"     关注上限: {self.limits['follow_max']}/天")

        # Phase 0: Shadowban 预检
        print("\n[Phase 0/6] Shadowban 预检...")
        me_check = self.api.me()
        if me_check.get("is_suspended", False):
            print("   账号已被封禁! 跳过所有操作")
            self.shadowban_suspected = True
            print("\n因账号异常跳过所有操作")
            return {"username": self.username, "karma": self.total_karma, "health_score": 0, "shadowban_suspected": True, "logs": self.logs}
        # 快速预检：查看首页帖子能否正常返回
        try:
            test_posts = self.api.get_hot(limit=3)
            if not test_posts:
                # An empty listing can be caused by filters, transient Reddit
                # behaviour, or the selected feed. It is not shadowban proof.
                print("   热门帖子列表为空，继续执行（不据此判定 Shadowban）")
        except Exception as e:
            print(f"   API 预检异常: {e}")
        else:
            print("   API 响应正常")

        # Phase 1: 浏览
        self._browse_phase(rounds)

        # Phase 2: 点赞
        self._vote_phase(rounds)

        # Phase 3: 评论（如果未被 Shadowban）
        if not self.shadowban_suspected:
            self._comment_phase(rounds)
        else:
            print("\n[Phase 3/6] 跳过评论（疑似 Shadowban）")

        # Phase 4: 关注
        if join:
            self._follow_phase()

        # Phase 5: 健康检查
        self.health_result = self._verify_phase()

        # Phase 6: 总结
        self._summary()

        print()
        print("=" * 55)
        print("Safe Farm 完成!")
        print("=" * 55)

        return {
            "username": self.username,
            "karma": self.total_karma,
            "health_score": self.health_result["score"],
            "shadowban_suspected": self.shadowban_suspected,
            "logs": self.logs,
        }


# ====== 命令行入口 ======

def cmd_safe_farm():
    """
    safe-farm: 安全自动养号

    用法:
      python3 reddit_auto.py safe-farm          # 默认 2 轮
      python3 reddit_auto.py safe-farm 5        # 5 轮
      python3 reddit_auto.py safe-farm 3 --no-deepseek
      python3 reddit_auto.py safe-farm 3 --no-grace
    """
    rounds = 2
    deepseek_enabled = True
    grace_period_enabled = True
    join = True

    args = sys.argv[2:]
    for a in args:
        if a.isdigit():
            rounds = int(a)
        elif a == "--no-deepseek":
            deepseek_enabled = False
        elif a == "--no-grace":
            grace_period_enabled = False
        elif a == "--no-join":
            join = False

    rounds = max(1, min(rounds, 10))

    # 初始化 API
    api = reddit_auto.RedditAPI()
    me = api.me()
    username = me.get("name", "unknown")

    farmer = SafeFarmer(api, username,
                        deepseek_enabled=deepseek_enabled,
                        grace_period_enabled=grace_period_enabled)
    result = farmer.run(rounds=rounds, join=join)
    return result["health_score"] >= 50
