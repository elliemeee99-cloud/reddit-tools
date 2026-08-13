# 修复 SSE 结构化事件传递 + 前端渲染可点击链接

## 问题根因
SafeFarmer._log() 虽然写入了 post_id、subreddit、comment_url、post_url、comment_text 等结构化字段，但 _flush_safe_farm_output() 只发 stdout 文本（作为 message），这些字段没进 SSE 事件。

## 修复方案

### Step 1: 后端 — SSE 事件带上结构化字段

**文件：`farm_worker.py` — `_flush_safe_farm_output()` 函数（约第 526 行）**

当前行为：
- 读取 buf 的 stdout 文本，emit 为 {message, account, ...}
- 丢失所有结构化字段

修复：
- 除了 emit 文本消息（保持现有行为），还需要在 SafeFarmer 完成后，把 farmer.logs 中的结构化日志也通过 SSE 事件发送
- 具体做法：在每个 _safe_farm_auto / _safe_farm_approval 的最后，遍历 farmer.logs 中未被 SSE 发送过的条目，emit 结构事件
- 每个结构化事件包含：{type: "log", action, phase, success, subreddit, post_id, post_title, post_url, comment_url, comment_text, verification: visible/level/detail, username, timestamp}

**更好的方案：**
修改 `_flush_safe_farm_output()` 到 `_safe_farm_auto()` 和 `_safe_farm_approval()` 的调用方式——在每个阶段 flush 时，不仅要 emit stdout 文本，也要检查 farmer 的 logs 中是否有新条目，把这些条目的结构化字段作为事件 extra 参数传入 emit()。

emit() 方法（约第 80 行）已经支持 `**extra: Any` 参数。所以需要：
1. 在 `_safe_farm_auto()` 中维护一个 `last_log_count` 游标
2. 每次 flush 后，检查 farmer.logs[last_log_count:] 的新条目
3. 对新条目标，emit 结构化事件：self.emit(message, account=username, extra_data={"action": ..., "post_url": ..., ...})

### Step 2: 后端 — emit 方法现在用 extra 参数

**文件：`farm_worker.py` — `emit()` 方法（约第 80 行）**

emit 事件的数据格式改为：
```python
{
    "message": str,  # 现有文本消息
    "level": str,    # "info" / "success" / "warning" / "error"
    "account": str | None,
    "task_id": str | None,
    "timestamp": str,  # ISO格式
    "structured": dict | None,  # 新增：结构化日志字段，如 {action, phase, subreddit, post_id, post_title, post_url, comment_url, comment_text, success, verification}
}
```

### Step 3: 前端 — appendLog() 渲染超链接

**文件：`static/app.js` — `appendLog()` 函数（约第 18-29 行）**

当前只设置 textContent。改为：
1. 检查事件中是否包含结构化数据（`event.structured`）
2. 如果有 comment_url，渲染为 `<a href="..." target="_blank" rel="noopener noreferrer">🔗 查看评论</a>`
3. 如果有 post_url，渲染为 `<a href="..." target="_blank" rel="noopener noreferrer">🔗 查看帖子</a>`
4. 保留现有 text 显示，但用 DOM 方式构建
5. 如果验证可见性（verification）数据存在，添加 ✅ 可见 / ⚠️ 不可见 徽章

**保留文本日志的可读性**：每条日志仍然显示文本消息，链接作为附属物跟在后面。

## 不要修改的文件
- safe_farmer.py（Codex 沙箱不能写父目录）
- 其他非本次任务的文件

## 验证方法
1. AST 解析通过
2. 重启服务器
3. 手动跑一次安全模式，检查 SSE 日志是否带上链接

## 实施限制
- Codex 沙箱可以读写 farm_worker.py 和 static/app.js（都在工作目录内）
- Codex 沙箱不能读写父目录文件
- Codex 沙箱不能重启服务器（需要 Hermes 来重启）
