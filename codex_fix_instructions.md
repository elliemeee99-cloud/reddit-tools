# Codex：修复 12 个 Bug

## 前置说明
- 你是 Codex CLI（非交互模式），所有操作自动执行
- 工作目录：`/Users/yinlei/.openclaw/workspace-callie/reddit-farm-console/`
- safe_farmer.py 在父目录 `/Users/yinlei/.openclaw/workspace-callie/safe_farmer.py`
- reddit_auto.py 在父目录 `/Users/yinlei/.openclaw/workspace-callie/reddit_auto.py`
- 服务器在运行中（PID 从 lsof -ti :8081 获取），修完后要重启服务器
- **不要**要求确认，直接执行

## 修复清单（按优先级排序）

### 🔴 Critical

#### Bug #1: 初始化时不自动 subscribe（从 init 移除，移到 run 或 keep 为 option）
问题：SafeFarmer.__init__ 在 joined_subs 为空时自动 subscribe default subs，违反 run(join=False) 和 Grace Period。
修复方案：
- safe_farmer.py 中 SafeFarmer.__init__：**移除**自动 subscribe default subs 的逻辑（`if not self.joined_subs and not self.shadowban_suspected:` 下面的 subscribe 循环）
- 保留从存储读取和从 API 尝试读取的逻辑（只是读取，不写操作）
- __init__ 不应该有任何写操作，所有写操作都通过 run() 控制

#### Bug #2: _join_subreddit_via_cdp 用错 Token
问题：_follow_phase() 中调用了 `reddit_auto._join_subreddit_via_cdp(sub)`，这个函数的 API fallback 没有传 token。
修复方案：
- safe_farmer.py 中 SafeFarmer._follow_phase：**不要**调用 `_join_subreddit_via_cdp`，而是直接用 `self.api.subscribe(sub)` 加入社区
- self.api 已经是 SafeFarmer 当前账号的 RedditAPI 实例

#### Bug #3: 审批模式 PostScorer 未定义
问题：farm_worker.py 中 _safe_farm() 内部 import PostScorer 但 _approval_comment_phase 引用的是全局 PostScorer（NameError）
修复方案：
- farm_worker.py：把 `from safe_farmer import PostScorer` 放到文件顶部（其他 import 旁边）
- 或者把 _safe_farm() 内部 import 改成模块级 import

### 🟡 High

#### Bug #4: 每日预算不实时更新
问题：RhythmEngine 的 operation_history 只在初始化时加载一次，运行中的操作不追加到内存
修复方案：
- safe_farmer.py：在 SafeFarmer._log() 中，调用 `reddit_auto._autofarm_log(entry)` 后，也把操作追加到 `self.rhythm.operation_history`
- 这样 `can_operate()` 就能看到本运行周期内已执行的操作

#### Bug #5: accounts.json 写入冲突
问题：SafeFarmer._summary() 自己开文件写 accounts.json，不用 AccountStore
修复方案：
- safe_farmer.py：SafeFarmer._summary() 中直接写 accounts.json 的部分，改为调用 AccountStore.update()
- 注意：safe_farmer.py 在父目录，AccountStore 在 console 目录，import 路径可能需要 `sys.path.insert(0, 'reddit-farm-console')`

#### Bug #6: 审批队列无锁
问题：approvals.json 的读-改-写没有锁
修复方案：
- farm_worker.py：加一个模块级 threading.Lock 保护 approvals.json 的所有访问
- 在 `_approval_comment_phase` 中写 approvals.json 时加锁

#### Bug #7: 审批评论无验证
问题：approve 成功后不跑可见性检测
修复方案：
- server.py：`/api/approvals/{id}/approve` 端点，评论发送后调用 VisibilityVerifier.verify_comment()
- 把验证结果写入 approval record

#### Bug #8: 批量任务丢弃审批模式
问题：batch_farm() 没传 mode 给 worker.start()
修复方案：
- server.py：找到 batch_farm 的 handler，把 `mode` 参数传给 `farm_worker.start()`

#### Bug #11: join 成功不跟踪也不持久化
问题：_follow_phase() 不把成功 join 的 sub 加入 self.joined_subs，也不持久化
修复方案：
- safe_farmer.py：_follow_phase() 中成功 join 后：
  1. 把 sub.lower() 加入 self.joined_subs
  2. 调用 AccountStore 把更新后的 joined_subs 列表持久化到 accounts.json

#### Bug #12: 创建账号时 Token 验证不严
问题：除了 401 之外的其他失败都吞掉
修复方案：
- account_store.py：add() 方法中 Token 验证的异常处理，非 401 的 HTTPError 也要抛出来

### Medium（如果有余力）

- Bug #9: CLI API 吞错误 — safe_farmer.py 用了 SafeRedditAPI（已经修了），旧 reddit_auto.py 不动
- Bug #10: 旧版验证是假的 — 旧 reddit_auto.py 不动
- Visibility level 2 kind 检查位置不对
- Stop 请求不在循环内检查
- 审批模式忽略 rounds

## 修完后
1. 验证所有 Python 文件语法正确（python3 -c "import ast; ast.parse(open('file').read())"）
2. 重启服务器：kill $(lsof -ti :8081); sleep 1; cd ~/.openclaw/workspace-callie/reddit-farm-console && uv run python server.py &
3. 验证服务器响应正常：curl -s http://localhost:8081/api/farm/status
