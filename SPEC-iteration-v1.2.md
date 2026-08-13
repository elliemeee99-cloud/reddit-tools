# Reddit 养号控制台 — v1.2 迭代需求

> **时间**：2026-07-18
> **目标**：修复 token 管理缺陷 + 新增 token 更新功能
> **基于**：v1.0（Codex 实现）+ v1.1（token-help.html）

---

## 问题清单（需修复）

### Bug 1：account_store.add() 保存时 link_karma/comment_karma 写死为 0

文件：`account_store.py`

```python
# 当前代码 — 即使上面 API 成功获取了 link_karma 和 comment_karma，这里也写死为 0
account = {
    ...
    "link_karma": 0,      # ❌ 应该用上面 API 返回的值
    "comment_karma": 0,   # ❌
    ...
}
```

修正：将上方 API 返回的 `link_karma`、`comment_karma` 写入 account dict，变量已存在

### Bug 2：account_store.add() token 验证异常被静默吞掉

当前行为：所有异常（包括 HTTP 401 token 无效、网络超时）都静默 catch，用户添加无效 token 时看不到错误
修正：区分两种场景
- HTTP 401 → 抛 ValueError("Token 无效")，前端显示错误 toast
- 其他异常（网络超时等）→ 可以静默 fallback（允许离线添加，等校验时再确认）

### 缺失功能：无法更新已有账号的 token

当前控制台没有「更新 token」的入口。Genna0019 的 token 过期后无法修复

---

## 新增需求

### API：PATCH /api/accounts/{username}/token

```
PATCH /api/accounts/{username}/token
Body: { "token": "new_token_v2_string" }
Response: { "username": "...", "has_token": true, "token_updated_at": "..." }
Error 400: token 为空
Error 401: 新 token 无效（调 Reddit API me() 验证失败）
Error 404: 账号不存在
```

逻辑：
1. 调 Reddit API `me()` 验证新 token 有效
2. 有效 → 保存到 accounts.json，更新 `token_updated_at` 时间戳
3. 无效 → 返回 HTTP 401 错误，不保存

### 前端 UI：账号详情页 Token 行增加「更新」入口

文件：`static/account.html` + `static/app.js`

当前 Token 行只显示「✅ 已保存」或「❌ 缺失」
改成：显示上次更新日期 + 「更新 Token」按钮

交互：
- 点击「更新 Token」弹出 dialog（包含 textarea + 保存 / 取消）
- 输入新 token → 点击保存 → 调 PATCH API
- 成功后关闭 dialog，刷新页面显示新状态
- 失败显示错误 toast

### 附加优化：SafeRedditAPI 的 UA 修复

文件：`farm_worker.py`

`SafeRedditAPI` 继承自 `reddit_auto.RedditAPI`，当前 UA 是冒充浏览器的（违反 Reddit API 规则），需要修正为：
```
python:reddit-farm-console:v1.2 (by /u/<username>)
```

---

## 硬约束（必须遵守）

1. **不碰用户 Chrome 浏览器** — 没有 `pkill`、`kill` Chrome、CDP、远程调试端口的代码
2. Token 校验只通过 Reddit API 调 `me()` 完成，不通过浏览器
3. 所有文件写入用 atomic write（已有 `_write` 方法的模式）

---

## ⚠️ 审核要求（必须执行，缺一不可）

### 审核第 1 步：API 层面自验（测试脚本）

实现完所有功能后，自己写一个 Python 测试脚本 `self_test.py`，完成以下检查：

```python
# 1. 启动服务（uvicorn 子进程）
# 2. 列出账号（GET /api/accounts）→ 确认返回列表
# 3. 获取单账号详情（GET /api/accounts/Genna0019）→ 确认 has_token=true
# 4. 空 token 更新（PATCH /api/accounts/Genna0019/token 空字符串）→ 应返回 400
# 5. 无效 token 更新（PATCH 传一个 fake token）→ 应返回 401 "Token 无效"
# 6. 不存在的账号（PATCH /api/accounts/nonexistent/token）→ 应返回 404
# 7. 账号详情页应显示 Token 行含「更新 Token」按钮的 HTML
# 8. 停止服务
# 全部 pass → 输出 "✅ 全部 API 测试通过"
# 任何失败 → 输出具体失败信息，退出码非 0
```

### 审核第 2 步：浏览器 E2E 自验（Playwright 脚本）

写一个 Playwright 脚本 `e2e_test.py`，用**无头浏览器**模拟真实用户操作：

```python
# 1. 启动服务（子进程）
# 2. 打开 http://localhost:8081
# 3. 点击 Genna0019 的表格行 → 进入账号详情页
# 4. 确认页面中包含「更新 Token」按钮
# 5. 点击「更新 Token」按钮 → 确认弹出 dialog
# 6. 确认 dialog 中有输入框（textarea）、取消按钮、保存按钮
# 7. 不输入内容直接点保存 → 应显示 toast 提示（可选，不强制）
# 8. 输入无效 token → 点保存 → 确认 toast 显示 "Token 无效"
# 9. 点取消关闭 dialog
# 10. 停止服务
# 全部 pass → 输出 "✅ 全部 E2E 测试通过"
# 任何失败 → 截图保存到 /tmp/e2e_fail.png，输出失败信息，退出码非 0
```

### Codex 输出协议

实现完功能后，按顺序执行：
1. 写测试脚本
2. 跑 API 自验
3. 跑 E2E 自验
4. **全部通过后才算完成**，输出 "✅ 全部测试通过"
5. 不要提前说"做完了"

---

## 代码结构变更

```
reddit-farm-console/
├── server.py            # + PATCH /api/accounts/{username}/token
├── farm_worker.py       # + SafeRedditAPI.__init__ 修正 UA
├── account_store.py     # + update_token() 方法 + 修复 add() 的 bug
├── self_test.py         # (新增) API 层面自验脚本
├── e2e_test.py          # (新增) 浏览器 E2E 自验脚本
└── static/
    ├── account.html     # + Token 更新 dialog
    └── app.js           # + 前端逻辑
```

## 已完成的准备

- SPEC-iteration-v1.2.md（本文档）已就位
- 代码已还原到 v1.0 原始状态
- Playwright 依赖：`pip3 install playwright` + `python3 -m playwright install chromium`

开始实现。先读这个文件，然后逐项实现。实现完后跑 self_test.py 和 e2e_test.py，全部通过后再通知我。
