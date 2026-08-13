#!/usr/bin/env python3
"""v1.2 browser acceptance test. Run with: python3 e2e_test.py"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from playwright.sync_api import Page, sync_playwright


ROOT = Path(__file__).resolve().parent
BASE_URL = "http://localhost:8081"
SCREENSHOT = "/tmp/e2e_fail.png"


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


def wait_for_server(process: subprocess.Popen[Any]) -> None:
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"服务启动失败，退出码 {process.returncode}")
        try:
            with urllib.request.urlopen(f"{BASE_URL}/api/accounts", timeout=1) as response:
                if response.status == 200:
                    return
        except OSError:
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


def run_browser_test(page: Page) -> None:
    page.goto(BASE_URL, wait_until="domcontentloaded")
    row = page.locator('tr[data-user="Genna0019"]')
    row.wait_for(state="visible")
    row.click()
    page.wait_for_url("**/#/account/Genna0019")

    update_button = page.get_by_role("button", name="更新 Token", exact=True)
    update_button.wait_for(state="visible")
    update_button.click()

    dialog = page.get_by_role("dialog", name="更新 Token")
    dialog.wait_for(state="visible")
    textarea = dialog.locator("textarea")
    assert textarea.is_visible(), "dialog 中没有 textarea"
    assert dialog.get_by_role("button", name="取消", exact=True).is_visible(), "dialog 中没有取消按钮"
    save = dialog.get_by_role("button", name="保存", exact=True)
    assert save.is_visible(), "dialog 中没有保存按钮"

    save.click()
    page.locator("#toast .toast", has_text="Token 不能为空").wait_for(state="visible")

    textarea.fill("fake-token-for-v1.2-e2e-test")
    save.click()
    page.locator("#toast .toast", has_text="Token 无效").wait_for(state="visible")

    dialog.get_by_role("button", name="取消", exact=True).click()
    dialog.wait_for(state="hidden")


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
    page: Page | None = None
    try:
        wait_for_server(service)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page(locale="zh-CN")
                try:
                    run_browser_test(page)
                except Exception:
                    page.screenshot(path=SCREENSHOT, full_page=True)
                    raise
            finally:
                browser.close()
        print("✅ 全部 E2E 测试通过")
        return 0
    except Exception as exc:
        if page is not None:
            try:
                page.screenshot(path=SCREENSHOT, full_page=True)
            except Exception:
                pass
        print(f"❌ E2E 测试失败: {exc}", file=sys.stderr)
        print(f"失败截图: {SCREENSHOT}", file=sys.stderr)
        return 1
    finally:
        stop_process(service)
        mock.shutdown()
        mock.server_close()


if __name__ == "__main__":
    raise SystemExit(main())
