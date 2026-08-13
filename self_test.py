#!/usr/bin/env python3
"""v1.2 API acceptance test. Run with: python3 self_test.py"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parent
BASE_URL = "http://127.0.0.1:8081"


class MockRedditHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/api/v1/me":
            body = json.dumps({"message": "Unauthorized"}).encode()
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_error(404)

    def log_message(self, _format: str, *args: Any) -> None:
        pass


def request(path: str, method: str = "GET", body: dict[str, Any] | None = None) -> tuple[int, Any]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE_URL + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as response:
            raw = response.read()
            content_type = response.headers.get("Content-Type", "")
            return response.status, json.loads(raw) if "application/json" in content_type else raw.decode()
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        return exc.code, json.loads(raw) if raw else None


def wait_for_server(process: subprocess.Popen[Any]) -> None:
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"服务启动失败，退出码 {process.returncode}")
        try:
            status, _ = request("/api/accounts")
            if status == 200:
                return
        except (OSError, urllib.error.URLError):
            pass
        time.sleep(0.1)
    raise RuntimeError("等待服务启动超时")


def stop_process(process: subprocess.Popen[Any]) -> None:
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def main() -> int:
    mock = ThreadingHTTPServer(("127.0.0.1", 0), MockRedditHandler)
    threading.Thread(target=mock.serve_forever, daemon=True).start()
    env = os.environ.copy()
    env["REDDIT_API_BASE"] = f"http://127.0.0.1:{mock.server_port}"
    service = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "server:app", "--host", "127.0.0.1", "--port", "8081"],
        cwd=ROOT,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        wait_for_server(service)

        status, accounts = request("/api/accounts")
        assert status == 200 and isinstance(accounts, list), "GET /api/accounts 未返回列表"

        status, account = request("/api/accounts/Genna0019")
        assert status == 200, f"获取 Genna0019 失败: HTTP {status}"
        assert account.get("has_token") is True, "Genna0019 的 has_token 不是 true"

        status, error = request("/api/accounts/Genna0019/token", "PATCH", {"token": ""})
        assert status == 400, f"空 Token 预期 400，实际 {status}: {error}"

        status, error = request(
            "/api/accounts/Genna0019/token",
            "PATCH",
            {"token": "fake-token-for-v1.2-self-test"},
        )
        assert status == 401 and error.get("detail") == "Token 无效", f"无效 Token 预期 401 Token 无效，实际 {status}: {error}"

        status, error = request("/api/accounts/nonexistent/token", "PATCH", {"token": "fake-token"})
        assert status == 404, f"不存在账号预期 404，实际 {status}: {error}"

        status, account_html = request("/static/account.html")
        assert status == 200 and "Token" in account_html and "更新 Token" in account_html, "账号详情模板缺少 Token 更新入口"
        status, app_js = request("/static/app.js")
        assert status == 200 and 'id="update-token"' in app_js and "更新 Token" in app_js, "Token 行缺少更新按钮"

        print("✅ 全部 API 测试通过")
        return 0
    except Exception as exc:
        print(f"❌ API 测试失败: {exc}", file=sys.stderr)
        return 1
    finally:
        stop_process(service)
        mock.shutdown()
        mock.server_close()


if __name__ == "__main__":
    raise SystemExit(main())
