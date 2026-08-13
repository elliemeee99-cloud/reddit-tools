"""Reddit farming console. Run with: python3 server.py"""

from __future__ import annotations

import asyncio
import json
import os
import queue
from datetime import datetime
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response

from account_store import AccountStore, TokenInvalidError
from farm_worker import APPROVALS_LOCK, FarmWorker, SafeRedditAPI, read_logs
from safe_farmer import VisibilityVerifier


BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
store = AccountStore()
worker = FarmWorker(store)
app = FastAPI(title="Reddit 养号控制台", version="1.3.0")

# ====== Basic Auth 配置 ======
# 通过环境变量 AUTH_USERNAME / AUTH_PASSWORD 设置
# 默认关闭（AUTH_DISABLED=true 或未设置时跳过鉴权）
AUTH_USERNAME = os.environ.get("AUTH_USERNAME", "")
AUTH_PASSWORD = os.environ.get("AUTH_PASSWORD", "")
AUTH_DISABLED = os.environ.get("AUTH_DISABLED", "true").lower() in ("true", "1", "yes")


class AuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if AUTH_DISABLED:
            return await call_next(request)
        auth = request.headers.get("Authorization", "")
        if not auth.startswith("Basic "):
            return Response("Unauthorized", status_code=401, headers={"WWW-Authenticate": "Basic"})
        import base64
        try:
            decoded = base64.b64decode(auth[6:]).decode("utf-8")
            username, _, password = decoded.partition(":")
        except Exception:
            return Response("Unauthorized", status_code=401, headers={"WWW-Authenticate": "Basic"})
        if username != AUTH_USERNAME or password != AUTH_PASSWORD:
            return Response("Unauthorized", status_code=401, headers={"WWW-Authenticate": "Basic"})
        return await call_next(request)


app.add_middleware(AuthMiddleware)

# ====== Approval store ======
APPROVALS_FILE = Path(os.path.expanduser("~/.config/reddit_auto/approvals.json"))


def _read_approvals() -> list[dict[str, Any]]:
    with APPROVALS_LOCK:
        try:
            data = json.loads(APPROVALS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data
        except (OSError, json.JSONDecodeError):
            pass
    return []


def _write_approvals(items: list[dict[str, Any]]) -> None:
    with APPROVALS_LOCK:
        APPROVALS_FILE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        APPROVALS_FILE.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")


def _approval_to_public(item: dict[str, Any]) -> dict[str, Any]:
    """Remove internal fields before returning to frontend."""
    return item


class AccountCreate(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    token: str = Field(min_length=1)


class TokenUpdate(BaseModel):
    token: str


class FarmRequest(BaseModel):
    rounds: int = Field(default=2, ge=1, le=10)
    join: bool = True
    post: bool = False
    operation: str = "auto"
    mode: str = Field(default="auto", pattern="^(auto|approval)$")


class BatchRequest(FarmRequest):
    usernames: list[str] = Field(min_length=1)
    interval: int = Field(default=30, ge=0, le=3600)


@app.get("/api/accounts")
def accounts() -> list[dict[str, Any]]:
    return store.list()


@app.post("/api/accounts", status_code=201)
def add_account(body: AccountCreate) -> dict[str, Any]:
    try:
        return store.add(body.username, body.token)
    except ValueError as exc:
        if str(exc) == "Token 无效":
            raise HTTPException(401, str(exc)) from exc
        raise HTTPException(409, str(exc)) from exc


@app.get("/api/accounts/{username}")
def account(username: str) -> dict[str, Any]:
    found = store.get(username)
    if not found:
        raise HTTPException(404, "账号不存在")
    return found


@app.patch("/api/accounts/{username}/token")
def update_account_token(username: str, body: TokenUpdate) -> dict[str, Any]:
    if not body.token.strip():
        raise HTTPException(400, "Token 不能为空")
    try:
        updated = store.update_token(username, body.token)
    except TokenInvalidError as exc:
        raise HTTPException(401, "Token 无效") from exc
    except Exception as exc:
        raise HTTPException(502, "Token 验证失败，请稍后重试") from exc
    if updated is None:
        raise HTTPException(404, "账号不存在")
    return {
        "username": updated["username"],
        "has_token": updated["has_token"],
        "token_updated_at": updated["token_updated_at"],
    }


@app.delete("/api/accounts/{username}")
def delete_account(username: str) -> dict[str, bool]:
    if worker.status()["running"] and worker.status()["current_account"] == username:
        raise HTTPException(409, "该账号正在执行任务")
    if not store.delete(username):
        raise HTTPException(404, "账号不存在")
    return {"deleted": True}


def start_for(username: str, operation: str, body: FarmRequest) -> dict[str, Any]:
    if not store.get(username):
        raise HTTPException(404, "账号不存在")
    try:
        task_id = worker.start([username], operation, body.rounds, body.join, body.post, mode=body.mode)
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"accepted": True, "task_id": task_id}


@app.post("/api/accounts/{username}/refresh", status_code=202)
def refresh(username: str) -> dict[str, Any]:
    return start_for(username, "refresh", FarmRequest(rounds=1, join=False))


@app.post("/api/accounts/{username}/farm", status_code=202)
def farm(username: str, body: FarmRequest) -> dict[str, Any]:
    return start_for(username, body.operation, body)


@app.post("/api/accounts/batch-farm", status_code=202)
def batch_farm(body: BatchRequest) -> dict[str, Any]:
    missing = [name for name in body.usernames if not store.get(name)]
    if missing:
        raise HTTPException(404, f"账号不存在: {', '.join(missing)}")
    try:
        task_id = worker.start(
            body.usernames,
            body.operation,
            body.rounds,
            body.join,
            body.post,
            body.interval,
            mode=body.mode,
        )
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"accepted": True, "task_id": task_id}


@app.post("/api/farm/stop")
def stop() -> dict[str, bool]:
    return {"stopping": worker.stop()}


@app.get("/api/farm/events/history")
def events_history() -> list[dict[str, Any]]:
    """Return recent farm events for page refresh recovery."""
    return list(worker._event_history)[-100:]

@app.get("/api/farm/status")
def farm_status() -> dict[str, Any]:
    return worker.status()


@app.get("/api/accounts/{username}/logs")
def logs(
    username: str,
    log_date: str = Query(default=None, alias="date"),
    date_from: str = Query(default=None),
    date_to: str = Query(default=None),
    all: int = Query(default=0),
) -> list[dict[str, Any]]:
    if not store.get(username):
        raise HTTPException(404, "账号不存在")
    try:
        return read_logs(username, log_date=log_date, date_from=date_from, date_to=date_to, all_logs=bool(all))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/farm/events")
async def events(request: Request) -> StreamingResponse:
    channel = worker.subscribe()

    async def stream():
        try:
            yield f"event: status\ndata: {json.dumps(worker.status(), ensure_ascii=False)}\n\n"
            while not await request.is_disconnected():
                try:
                    item = await asyncio.to_thread(channel.get, True, 15)
                    yield f"event: log\ndata: {json.dumps(item, ensure_ascii=False)}\n\n"
                except queue.Empty:
                    yield ": keep-alive\n\n"
        finally:
            worker.unsubscribe(channel)

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/approvals/pending")
def approvals_pending() -> list[dict[str, Any]]:
    """返回待审批列表。"""
    items = _read_approvals()
    pending = [i for i in items if i.get("status") == "pending"]
    return [_approval_to_public(i) for i in pending]


@app.get("/api/approvals/all")
def approvals_all(status: str = Query(default=None)) -> list[dict[str, Any]]:
    """返回所有审批条目，可选按状态过滤。"""
    items = _read_approvals()
    if status:
        items = [i for i in items if i.get("status") == status]
    return [_approval_to_public(i) for i in items]


class ApproveAction(BaseModel):
    pass  # Body not needed, but keep for extensibility


@app.post("/api/approvals/{approval_id}/approve")
def approval_approve(approval_id: str) -> dict[str, Any]:
    """通过审批 → 发送评论到 Reddit。"""
    with APPROVALS_LOCK:
        items = _read_approvals()
        found = next((item for item in items if item.get("id") == approval_id), None)
        if not found:
            raise HTTPException(404, "审批条目不存在")
        if found.get("status") != "pending":
            raise HTTPException(400, f"条目状态为 {found.get('status')}，不可审批")

        username = found.get("username", "")
        account = store.get(username, public=False)
        if not account:
            raise HTTPException(404, "账号不存在或 token 已丢失")

        api = SafeRedditAPI(account["token"], username)
        post_id = found.get("post_id", "")
        comment_text = found.get("draft_comment", "")
        try:
            result = api.comment(f"t3_{post_id}", comment_text)
            verification = VisibilityVerifier.verify_comment(api, post_id, result, username)
            found["status"] = "approved"
            found["approved_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
            found["comment_id"] = result
            found["verification"] = verification
            _write_approvals(items)
            worker.emit(
                f"{username}: {'✅' if verification['visible'] else '⚠️'} 审批通过，评论已发送并完成可见性检测 (id={result})",
                "success" if verification["visible"] else "warning",
                account=username,
            )
            return {"status": "approved", "comment_id": result, "verification": verification}
        except Exception as e:
            raise HTTPException(502, f"评论发送失败: {e}")


@app.post("/api/approvals/{approval_id}/reject")
def approval_reject(approval_id: str) -> dict[str, Any]:
    """拒绝审批。"""
    with APPROVALS_LOCK:
        items = _read_approvals()
        found = next((item for item in items if item.get("id") == approval_id), None)
        if not found:
            raise HTTPException(404, "审批条目不存在")
        if found.get("status") != "pending":
            raise HTTPException(400, f"条目状态为 {found.get('status')}，不可拒绝")
        found["status"] = "rejected"
        found["rejected_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
        _write_approvals(items)
    worker.emit(f"{found.get('username')}: ❌ 审批拒绝", "warning", account=found.get("username"))
    return {"status": "rejected"}


@app.post("/api/approvals/{approval_id}/rewrite")
def approval_rewrite(approval_id: str) -> dict[str, Any]:
    """打回重写 → LLM 重新生成评论。"""
    with APPROVALS_LOCK:
        items = _read_approvals()
        found = next((item for item in items if item.get("id") == approval_id), None)
        if not found:
            raise HTTPException(404, "审批条目不存在")
        if found.get("status") != "pending":
            raise HTTPException(400, f"条目状态为 {found.get('status')}，不可重写")

        from safe_farmer import DeepSeekCommentGenerator

        generator = DeepSeekCommentGenerator()
        post_title = found.get("post_title", "")
        subreddit = found.get("subreddit", "")
        new_comment = generator.generate(subreddit, post_title)

        if new_comment:
            found["draft_comment"] = new_comment
            found["rewritten_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
            found["rewrite_count"] = found.get("rewrite_count", 0) + 1
            _write_approvals(items)
            worker.emit(f"{found.get('username')}: 🔄 审批重写，新草稿已生成", "success", account=found.get("username"))
            return {"status": "rewritten", "draft_comment": new_comment}
        raise HTTPException(502, "LLM 重写失败，请手动编辑或拒绝")


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


if __name__ == "__main__":
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8081"))
    uvicorn.run(app, host=host, port=port)
