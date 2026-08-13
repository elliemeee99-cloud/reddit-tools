"""Single background farming worker with SSE-friendly event delivery."""

from __future__ import annotations

import io
import json
import os
import queue
import random
import sys
import tempfile
import threading
import time
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import reddit_auto  # noqa: E402  - required direct import of the existing module

from account_store import AccountStore, TokenInvalidError  # noqa: E402

from safe_farmer import PostScorer, SafeFarmer  # noqa: E402  - Phase 1 safe farming engine


LOG_DIR = Path(os.path.expanduser("~/.config/reddit_auto/logs"))
APPROVALS_LOCK = threading.RLock()
APPROVALS_FILE = Path(os.path.expanduser("~/.config/reddit_auto/approvals.json"))


class SafeRedditAPI(reddit_auto.RedditAPI):
    """RedditAPI variant that never reads, opens, or controls a browser."""

    def __init__(self, token: str, username: str) -> None:
        super().__init__(token)
        self.headers["User-Agent"] = f"python:reddit-farm-console:v1.2 (by /u/{username})"

    def _request(self, method: str, path: str, **kwargs: Any):
        import requests

        api_base = os.environ.get("REDDIT_API_BASE", reddit_auto.API_BASE)
        response = requests.request(method, f"{api_base}{path}", headers=self.headers, timeout=15, **kwargs)
        if response.status_code == 401:
            raise TokenInvalidError("Token 无效")
        if response.status_code >= 400:
            raise RuntimeError(f"Reddit API 请求失败（HTTP {response.status_code}）: {response.text[:160]}")
        return response

    def get_post_comments(self, subreddit: str, post_id: str) -> Any:
        """Fetch a post's comments using the subreddit-qualified endpoint."""
        return self._get(f"/r/{subreddit}/comments/{post_id}")

    def get_user_overview(self, username: str, limit: int = 1) -> dict[str, Any]:
        """Fetch the user's most recent public activity."""
        return self._get(f"/user/{username}/overview", {"limit": limit})


class FarmWorker:
    def __init__(self, store: AccountStore) -> None:
        self.store = store
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._subscribers: list[queue.Queue] = []
        self._event_history: list[dict] = []  # SSE event history for page refresh recovery
        self._status: dict[str, Any] = {"running": False, "task_id": None, "current_account": None, "operation": None, "started_at": None}

    def subscribe(self) -> queue.Queue:
        channel: queue.Queue = queue.Queue(maxsize=200)
        with self._lock:
            self._subscribers.append(channel)
        return channel

    def unsubscribe(self, channel: queue.Queue) -> None:
        with self._lock:
            if channel in self._subscribers:
                self._subscribers.remove(channel)

    def emit(
        self,
        message: str,
        level: str = "info",
        structured: dict[str, Any] | None = None,
        **extra: Any,
    ) -> None:
        event = {
            "message": message,
            "level": level,
            "account": extra.pop("account", None),
            "task_id": extra.pop("task_id", None),
            "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
            "structured": structured,
            **extra,
        }
        with self._lock:
            self._event_history.append(event)
            if len(self._event_history) > 500:
                self._event_history = self._event_history[-300:]
            subscribers = list(self._subscribers)
        for channel in subscribers:
            try:
                channel.put_nowait(event)
            except queue.Full:
                pass

    def status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._status)

    def stop(self) -> bool:
        if not self.status()["running"]:
            return False
        self._stop.set()
        self.emit("已请求停止，当前 API 操作结束后退出", "warning")
        return True

    def start(self, usernames: list[str], operation: str, rounds: int = 2, join: bool = True, post: bool = False, interval: int = 0, mode: str = "auto") -> str:
        with self._lock:
            if self._status["running"]:
                raise RuntimeError("已有任务正在执行")
            task_id = uuid.uuid4().hex[:12]
            self._stop.clear()
            self._status = {"running": True, "task_id": task_id, "current_account": None, "operation": operation, "started_at": datetime.now().astimezone().isoformat(timespec="seconds")}
            self._thread = threading.Thread(target=self._run, args=(task_id, usernames, operation, max(1, min(rounds, 10)), join, post, max(0, interval), mode), daemon=True, name=f"farm-{task_id}")
            self._thread.start()
            return task_id

    def _run(self, task_id: str, usernames: list[str], operation: str, rounds: int, join: bool, post: bool, interval: int, mode: str = "auto") -> None:
        self.emit(f"任务 {task_id} 开始，共 {len(usernames)} 个账号", task_id=task_id)
        try:
            for index, username in enumerate(usernames):
                if self._stop.is_set():
                    break
                with self._lock:
                    self._status["current_account"] = username
                self.emit(f"{username}: 开始 {operation} (mode={mode})", account=username, task_id=task_id)
                try:
                    self._run_account(username, operation, rounds, join, post, mode)
                    self.emit(f"{username}: ✅ 完成", "success", account=username, task_id=task_id)
                except Exception as exc:
                    self.store.update(username, {"status": "异常", "last_operation": datetime.now().astimezone().isoformat(timespec="seconds")})
                    self.emit(f"{username}: ❌ {exc}", "error", account=username, task_id=task_id)
                if index < len(usernames) - 1 and interval and not self._stop.is_set():
                    self.emit(f"等待 {interval} 秒后执行下一个账号", account=username, task_id=task_id)
                    if self._stop.wait(interval):
                        break
        finally:
            stopped = self._stop.is_set()
            self.emit("任务已停止" if stopped else "全部任务执行完成", "warning" if stopped else "success", task_id=task_id)
            with self._lock:
                self._status = {"running": False, "task_id": task_id, "current_account": None, "operation": operation, "started_at": self._status["started_at"]}

    def _run_account(self, username: str, operation: str, rounds: int, join: bool, post: bool, mode: str = "auto") -> None:
        account = self.store.get(username, public=False)
        if not account:
            raise RuntimeError("账号不存在")
        api = SafeRedditAPI(account["token"], username)
        me = api.me()
        actual = me.get("name", username)
        if actual.lower() != username.lower():
            raise RuntimeError(f"Token 属于 u/{actual}，与配置账号不一致")
        profile = self._profile(me, api)
        self.store.update(username, profile)
        self.emit(f"{username}: Token 有效，Karma {profile['link_karma'] + profile['comment_karma']}", "success", account=username)

        if operation == "refresh":
            return
        if post:
            self.emit(f"{username}: 发帖尚需素材与标题，本次安全跳过", "warning", account=username)
        if operation == "browse":
            self._browse(api, username, rounds)
        elif operation == "auto":
            self._safe_farm(api, username, rounds, join, mode)
        elif operation == "comment":
            self._comment(api, username, rounds, join)
        else:
            raise RuntimeError(f"不支持的操作类型: {operation}")
        self.store.update(username, {"status": "正常", "last_operation": datetime.now().astimezone().isoformat(timespec="seconds")})

    def _profile(self, me: dict[str, Any], api: SafeRedditAPI) -> dict[str, Any]:
        username = me.get("name", "")

        def stored_joined_subs() -> list[str]:
            """Keep the last known subscriptions when Reddit cannot list them."""
            try:
                account = self.store.get(username, public=True)
            except Exception:
                return []
            if not account:
                return []
            stored = account.get("joined_subs", [])
            return list(stored) if isinstance(stored, list) else []

        joined: list[str] = []
        try:
            raw = api._request("GET", "/api/v1/me/subreddits", params={"limit": 100, "where": "subscriber"})
            if raw.status_code == 200:
                data = raw.json()
                joined = [c.get("data", {}).get("display_name", "") for c in data.get("data", {}).get("children", [])]
                joined = [x for x in joined if x]
            if not joined:
                joined = stored_joined_subs()
        except Exception:
            # Reddit returns 404 for this endpoint on some OAuth2 tokens.
            # Never let a transient/API-specific failure erase saved state.
            joined = stored_joined_subs()
        created = me.get("created_utc")
        return {"link_karma": me.get("link_karma", 0), "comment_karma": me.get("comment_karma", 0), "reddit_created_at": datetime.fromtimestamp(created).astimezone().date().isoformat() if created else None, "joined_subs": joined, "status": "正常", "last_checked": datetime.now().astimezone().isoformat(timespec="seconds")}

    def _browse(self, api: SafeRedditAPI, username: str, rounds: int) -> None:
        posts = api.get_hot(limit=max(rounds, 5))
        for i, post in enumerate(posts[:rounds], 1):
            if self._stop.is_set():
                return
            data = post.get("data", {})
            self.emit(f"{username}: 👁️ 浏览 {i}/{rounds} r/{data.get('subreddit', '?')} · {data.get('title', '')[:55]}", account=username)
            self._write_log(username, "browse", subreddit=data.get("subreddit"), post_id=data.get("id"), success=True)

    def _comment(self, api: SafeRedditAPI, username: str, rounds: int, should_join: bool) -> None:
        subs = list(reddit_auto._get_karma_based_subs(api))
        random.shuffle(subs)
        for i, sub in enumerate(subs[:rounds], 1):
            if self._stop.is_set():
                return
            self.emit(f"{username}: 查找 r/{sub} 的合适帖子 ({i}/{rounds})", account=username)
            posts = api.get_new(sub, limit=15) or api.get_hot(sub, limit=15)
            candidates = reddit_auto._carousel_get_post_ids(posts, count=1)
            if not candidates:
                self.emit(f"{username}: r/{sub} 无合适帖子，跳过", "warning", account=username)
                continue
            data = candidates[0].get("data", {})
            text = reddit_auto._generate_natural_comment(data.get("subreddit", sub), data.get("title", ""))
            post_id = data.get("id")
            subreddit = data.get("subreddit") or sub
            comment_id = api.comment(f"t3_{post_id}", text)
            comment_url = f"https://www.reddit.com/r/{subreddit}/comments/{post_id}/_/{comment_id}"

            # Reddit's write response can arrive before the comment is visible in
            # listings. Verification is deliberately best-effort: a transient API
            # failure must never stop the remaining rounds/accounts.
            time.sleep(3)
            verified = self._verify_comment(api, subreddit, post_id, comment_id)
            history_verified: bool | None = None
            if verified:
                history_verified = self._verify_comment_history(api, username, comment_id)

            log_values: dict[str, Any] = {
                "subreddit": subreddit,
                "post_id": post_id,
                "post_title": data.get("title", "")[:80],
                "comment_id": comment_id,
                "comment_text": text[:80],
                "comment_url": comment_url,
                "success": comment_id != "unknown",
                "verified": verified,
            }
            if history_verified is not None:
                log_values["history_verified"] = history_verified
            self._write_log(username, "comment", **log_values)

            verification_text = "已验证" if verified else "待确认"
            verification_level = "success" if verified else "warning"
            self.emit(
                f"{username}: {'✅' if verified else '⚠️'} 评论 {i}/{rounds} r/{subreddit} · {verification_text}",
                verification_level,
                account=username,
            )
            if should_join:
                api.subscribe(sub, "sub")
                self._write_log(username, "join", subreddit=sub, method="reddit_api", success=True)
                self.emit(f"{username}: 🔔 已加入 r/{sub}", "success", account=username)
            if i < rounds and self._stop.wait(2 + random.random() * 2):
                return

    @staticmethod
    def _bare_comment_id(value: Any) -> str:
        comment_id = str(value or "")
        return comment_id[3:] if comment_id.startswith("t1_") else comment_id

    @classmethod
    def _tree_contains_comment(cls, value: Any, comment_id: str) -> bool:
        """Search a Reddit listing, including arbitrarily nested replies."""
        if isinstance(value, list):
            return any(cls._tree_contains_comment(item, comment_id) for item in value)
        if not isinstance(value, dict):
            return False
        data = value.get("data")
        if isinstance(data, dict):
            candidate = data.get("id") or data.get("name")
            if cls._bare_comment_id(candidate) == comment_id:
                return True
        return any(cls._tree_contains_comment(child, comment_id) for child in value.values())

    def _verify_comment(self, api: SafeRedditAPI, subreddit: str, post_id: str, comment_id: str) -> bool:
        target = self._bare_comment_id(comment_id)
        if not target or target == "unknown":
            return False
        try:
            listing = api.get_post_comments(subreddit, post_id)
            # A comments response is [post listing, comments listing]. Excluding
            # the first element avoids ever confusing the post with a comment.
            comments = listing[1:] if isinstance(listing, list) else listing
            return self._tree_contains_comment(comments, target)
        except Exception as exc:
            self.emit(f"评论 API 验证失败，稍后可从日志链接确认: {exc}", "warning")
            return False

    def _verify_comment_history(self, api: SafeRedditAPI, username: str, comment_id: str) -> bool:
        target = self._bare_comment_id(comment_id)
        try:
            overview = api.get_user_overview(username, limit=1)
            children = overview.get("data", {}).get("children", [])
            if not children:
                return False
            latest = children[0]
            data = latest.get("data", {}) if isinstance(latest, dict) else {}
            candidate = data.get("id") or data.get("name")
            return latest.get("kind") in (None, "t1") and self._bare_comment_id(candidate) == target
        except Exception as exc:
            self.emit(f"用户历史验证失败（不影响后续任务）: {exc}", "warning", account=username)
            return False

    def _safe_farm(self, api: SafeRedditAPI, username: str, rounds: int, join: bool, mode: str = "auto") -> dict:
        """Run SafeFarmer's full safe farming pipeline, piping output through SSE.

        In mode='approval', generated comments are saved to approvals.json
        instead of being posted to Reddit.
        """

        scorer = PostScorer() if mode == "approval" else None

        # SafeFarmer.__init__ calls api.me() internally, so we wrap our SafeRedditAPI
        # as a reddit_auto.RedditAPI (duck-typing compatible via the shared base).
        farmer = SafeFarmer(api, username, deepseek_enabled=True, grace_period_enabled=True)

        # Capture SafeFarmer's print() output and emit via SSE
        old_stdout = sys.stdout
        buf = io.StringIO()
        sys.stdout = buf

        try:
            if mode == "approval":
                self.emit(f"{username}: 🏁 审批模式 — 评论将保存到待审批队列", "warning", account=username)
                # Approval mode: do browsing/voting/joining but intercept comments
                result = self._safe_farm_approval(api, username, rounds, join, farmer, scorer, buf)
            else:
                # Auto mode: run phases one by one with flushes for real-time SSE
                result = self._safe_farm_auto(api, username, rounds, join, farmer, buf)
            self._flush_safe_farm_output(buf, username)
            # emit the summary as structured SSE events
            health = result.get("health_score", 0)
            sb = result.get("shadowban_suspected", False)
            self.emit(
                f"{username}: 🌱 Safe Farm 完成 — 健康度 {health}/100{' ⚠️ Shadowban' if sb else ''}",
                "success" if health >= 50 else "warning",
                account=username,
            )

            # Update the account store with health data
            self.store.update(username, {
                "last_health_score": health,
                "shadowban_suspected": sb,
                "last_safe_farm": time.strftime("%Y-%m-%d %H:%M:%S"),
            })

            return result
        except Exception as exc:
            self._flush_safe_farm_output(buf, username)
            self.emit(f"{username}: ❌ Safe Farm 异常: {exc}", "error", account=username)
            raise
        finally:
            sys.stdout = old_stdout

    def _safe_farm_auto(self, api: SafeRedditAPI, username: str, rounds: int, join: bool,
                        farmer: Any, buf: io.StringIO) -> dict:
        """Auto mode: run all phases one by one with flushes between each for real-time SSE."""
        last_log_count = 0

        # Phase 1: Browse
        farmer._browse_phase(rounds)
        last_log_count = self._flush_safe_farm_output(buf, username, farmer, last_log_count)

        # Phase 2: Vote
        if not self._stop.is_set():
            farmer._vote_phase(rounds)
            last_log_count = self._flush_safe_farm_output(buf, username, farmer, last_log_count)

        # Phase 3: Comment (if not shadowbanned)
        if not self._stop.is_set() and not farmer.shadowban_suspected:
            farmer._comment_phase(rounds)
            last_log_count = self._flush_safe_farm_output(buf, username, farmer, last_log_count)
        elif farmer.shadowban_suspected:
            print("\n[Phase 3/6] 跳过评论（疑似 Shadowban）")
            last_log_count = self._flush_safe_farm_output(buf, username, farmer, last_log_count)

        # Phase 4: Follow
        if join and not self._stop.is_set():
            farmer._follow_phase()
            last_log_count = self._flush_safe_farm_output(buf, username, farmer, last_log_count)

        # Phase 5: Health check
        farmer.health_result = farmer._verify_phase()
        last_log_count = self._flush_safe_farm_output(buf, username, farmer, last_log_count)

        # Phase 6: Summary
        farmer._summary()
        self._flush_safe_farm_output(buf, username, farmer, last_log_count)

        return {
            "username": farmer.username,
            "karma": farmer.total_karma,
            "health_score": farmer.health_result["score"],
            "shadowban_suspected": farmer.shadowban_suspected,
            "logs": farmer.logs,
        }

    def _safe_farm_approval(self, api: SafeRedditAPI, username: str, rounds: int, join: bool,
                            farmer: Any, scorer: Any, buf: io.StringIO) -> dict:
        """Approval mode: run browsing/voting/joining, but save comments to approvals.json instead of posting.

        Uses PostScorer to pick high-quality posts, generates comments via DeepSeek,
        and writes them to approvals.json for manual review.
        """
        last_log_count = 0
        self.emit(f"{username}: 🏁 审批模式评论阶段 — 使用 PostScorer 评分", "warning", account=username)

        # Run Phase 1 (browse) and Phase 2 (vote) via farmer
        # We capture and flush output manually for these phases
        farmer._browse_phase(rounds)
        last_log_count = self._flush_safe_farm_output(buf, username, farmer, last_log_count)

        if not self._stop.is_set():
            farmer._vote_phase(rounds)
            last_log_count = self._flush_safe_farm_output(buf, username, farmer, last_log_count)

        # Approval comment phase: score posts, generate comments, save to approvals
        if not self._stop.is_set() and not farmer.shadowban_suspected:
            self._approval_comment_phase(api, username, farmer, scorer, rounds, buf)

        # Phase 4: follow
        if join and not self._stop.is_set():
            farmer._follow_phase()
            last_log_count = self._flush_safe_farm_output(buf, username, farmer, last_log_count)

        # Phase 5: health check
        farmer.health_result = farmer._verify_phase()
        last_log_count = self._flush_safe_farm_output(buf, username, farmer, last_log_count)

        # Phase 6: summary
        farmer._summary()
        self._flush_safe_farm_output(buf, username, farmer, last_log_count)

        return {
            "username": farmer.username,
            "karma": farmer.total_karma,
            "health_score": farmer.health_result["score"],
            "shadowban_suspected": farmer.shadowban_suspected,
            "logs": farmer.logs,
        }

    def _approval_comment_phase(self, api: SafeRedditAPI, username: str, farmer: Any,
                                scorer: Any, rounds: int, buf: io.StringIO) -> None:
        """Generate comments with scoring, save to approvals.json."""
        max_comments = min(farmer.limits["comment_max"], rounds)
        if max_comments == 0:
            print("   Grace Period 限制：今日不允许评论")
            return

        subs = list(reddit_auto._get_karma_based_subs(api))
        random.shuffle(subs)

        from safe_farmer import DeepSeekCommentGenerator
        comment_gen = DeepSeekCommentGenerator()

        approved_count = 0
        for i, sub in enumerate(subs[:max_comments]):
            if approved_count >= max_comments or self._stop.is_set():
                break

            posts = api.get_new(sub, limit=15)
            if not posts:
                posts = api.get_hot(sub, limit=15)
            if not posts:
                continue

            # Score posts using PostScorer
            if scorer:
                scored_posts = scorer.score_batch(posts, min_score=PostScorer.SCORE_THRESHOLD)
            else:
                scored_posts = [{"post": p, "score": 5, "details": {"method": "none"}}
                                for p in reddit_auto._carousel_get_post_ids(posts, count=1)]

            if not scored_posts:
                print(f"   r/{sub}: 无合格帖子 (评分 < {PostScorer.SCORE_THRESHOLD})")
                continue

            best = scored_posts[0]
            post = best["post"]
            post_data = post.get("data", post)
            pid = post_data.get("id", "")
            title = post_data.get("title", "")[:120]
            score_val = best["score"]

            # Generate comment
            comment_text = comment_gen.generate(sub, title) if comment_gen else None
            if not comment_text:
                comment_text = reddit_auto._generate_natural_comment(sub, title)

            print(f"   r/{sub}: \"{title[:50]}...\" (评分={score_val})")
            print(f"      -> \"{comment_text[:60]}...\"")

            # Save to approvals.json
            approval_id = uuid.uuid4().hex[:12]
            approval_entry = {
                "id": approval_id,
                "username": username,
                "post_id": pid,
                "post_title": title,
                "post_content": post_data.get("selftext", post_data.get("body", ""))[:200],
                "post_url": f"https://www.reddit.com/r/{sub}/comments/{pid}/",
                "subreddit": sub,
                "draft_comment": comment_text,
                "status": "pending",
                "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "score": score_val,
                "score_details": best.get("details", {}),
            }

            # Read existing approvals and append
            with APPROVALS_LOCK:
                try:
                    existing = json.loads(APPROVALS_FILE.read_text(encoding="utf-8")) if APPROVALS_FILE.exists() else []
                except (OSError, json.JSONDecodeError):
                    existing = []
                existing.append(approval_entry)
                APPROVALS_FILE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                APPROVALS_FILE.write_text(json.dumps(existing, ensure_ascii=False, indent=2), encoding="utf-8")

            approved_count += 1
            self.emit(f"{username}: 评论待审批 r/{sub} (评分={score_val})", "warning", account=username)

            self._flush_safe_farm_output(buf, username)

            if i < max_comments - 1 and self._stop.wait(2 + random.random() * 2):
                break

    def _flush_safe_farm_output(
        self,
        buf: io.StringIO,
        username: str,
        farmer: Any | None = None,
        last_log_count: int = 0,
    ) -> int:
        """Flush SafeFarmer stdout and newly appended structured logs through SSE."""
        text = buf.getvalue()
        buf.truncate(0)
        buf.seek(0)
        if text:
            for line in text.strip().splitlines():
                if line.strip():
                    self.emit(f"{username}: {line}", account=username)

        if farmer is None:
            return last_log_count

        logs = farmer.logs
        for entry in logs[last_log_count:]:
            verification = entry.get("verification")
            if isinstance(verification, dict):
                verification = {
                    "visible": verification.get("visible"),
                    "level": verification.get("level"),
                    "detail": verification.get("detail"),
                }
            else:
                verification = None

            structured = {
                "action": entry.get("action"),
                "phase": entry.get("phase"),
                "success": entry.get("success"),
                "subreddit": entry.get("subreddit"),
                "post_id": entry.get("post_id"),
                "post_title": entry.get("post_title"),
                "post_url": entry.get("post_url"),
                "comment_url": entry.get("comment_url"),
                "comment_text": entry.get("comment_text"),
                "verification": verification,
                "username": entry.get("username", username),
                "timestamp": entry.get("timestamp"),
            }
            message = f"{username}: {entry.get('detail') or entry.get('action') or 'SafeFarmer 日志'}"
            level = "success" if entry.get("success", True) else "error"
            self.emit(message, level, account=username, structured=structured)

        return len(logs)

    def _write_log(self, username: str, action: str, **values: Any) -> None:
        LOG_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = LOG_DIR / f"{date.today().isoformat()}.json"
        entry = {"username": username, "action": action, **values, "timestamp": datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")}
        with self._lock:
            try:
                logs = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
            except (OSError, json.JSONDecodeError):
                logs = []
            logs.append(entry)
            fd, tmp_name = tempfile.mkstemp(prefix="logs-", suffix=".json", dir=LOG_DIR)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(logs, handle, ensure_ascii=False, indent=2)
                os.chmod(tmp_name, 0o600)
                os.replace(tmp_name, path)
            finally:
                if os.path.exists(tmp_name):
                    os.unlink(tmp_name)


def read_logs(username: str, log_date: str | None = None, date_from: str | None = None, date_to: str | None = None, all_logs: bool = False) -> list[dict[str, Any]]:
    """Read logs for a username, optionally filtered by date range.

    Supports both legacy single-date mode (via log_date) and range mode
    (via date_from / date_to). If all_logs is True, reads all log files.
    """
    if all_logs:
        results: list[dict[str, Any]] = []
        if LOG_DIR.exists():
            for path in sorted(LOG_DIR.glob("*.json")):
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                results.extend(
                    entry for entry in data
                    if str(entry.get("username", "")).lower() == username.lower()
                )
        return results

    if date_from and date_to:
        # Range mode
        try:
            d_from = date.fromisoformat(date_from)
            d_to = date.fromisoformat(date_to)
        except ValueError as exc:
            raise ValueError("日期格式必须是 YYYY-MM-DD") from exc
    elif date_from:
        # Single start date
        d_from = d_to = date.fromisoformat(date_from)
    elif log_date:
        # Legacy single-date mode
        d_from = d_to = date.fromisoformat(log_date)
    else:
        d_from = d_to = date.today()

    if d_from > d_to:
        raise ValueError("起始日期不能晚于结束日期")

    results: list[dict[str, Any]] = []
    current = d_from
    while current <= d_to:
        day_str = current.isoformat()
        path = LOG_DIR / f"{day_str}.json"
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                data = []
            results.extend(
                entry for entry in data
                if str(entry.get("username", "")).lower() == username.lower()
            )
        current = date.fromordinal(current.toordinal() + 1)

    return results
