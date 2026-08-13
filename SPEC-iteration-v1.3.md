# Reddit 养号控制台 — v1.3 迭代：评论验证

> **目标**：发完评论后能验证评论真的发布成功了
> **基于**：v1.2（token 更新功能）

---

## 需求

### 1. API 二次验证（方案 1）

`farm_worker.py` 的 `_comment()` 发完评论后，增加验证步骤：

```
1. 发评论 → 拿到 comment_id
2. 等 3 秒（给 Reddit 处理时间）
3. 调 GET /r/{sub}/comments/{post_id} 获取帖子评论列表
4. 检查评论列表是否包含 comment_id
5. 日志记录 verified: true/false
```

### 2. 评论链接

每条评论生成可点击的 URL：
```
https://www.reddit.com/r/{subreddit}/comments/{post_id}/_/{comment_id}
```
存入日志的 `comment_url` 字段。

### 3. 前端展示

`static/app.js` 的日志行：
- 评论成功 → 显示 ✅ 已验证 或 ⚠️ 待确认
- 评论链接显示为可点击的文字（显示域名+路径即可，或直接用完整 URL）
- verified 字段缺失时（旧日志）不显示验证状态

### 4. 用户历史兜底（方案 2）

`_comment()` 在方案 1 验证通过后，额外调 `GET /user/{username}/overview?limit=1`
- 检查最新一条评论是否匹配 comment_id
- 不匹配不报错，仅日志记录 `history_verified: false`
- 主要用于数据积累，后续做 shadowban 分析

---

## 硬约束

1. 不碰 Chrome 浏览器
2. 验证失败不阻断流程（继续发下一条）
3. 旧日志（无 verified 字段）兼容显示

---

## 审核要求

实现完功能后，Codex 自己运行：

1. `python3 self_test.py` — API 测试通过
2. `python3 e2e_test.py` — 浏览器 E2E 测试通过

两个都通过才算完成。
