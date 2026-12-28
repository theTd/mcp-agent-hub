# 审批策略：接线说明

这个模块判断一张审批卡能不能不等人就答复，并记录依据。它不启动进程、不调模型、不按键，也不开启或提交事务。
所有错误的处理都一样：**照常发布卡片，由人或父 Agent 决定**。

## 数据归谁

| 数据 | 唯一写入者 | 说明 |
| --- | --- | --- |
| `sessions`、`receipts`、`events` | 服务端 `Store` | 占用、投递和原生确认仍只走现有的 `handoff` |
| `policy_sessions`、`policy_principles`、`policy_decisions` | `ledger`，在服务端打开的事务里 | 规则、前缀、原则、预算、评审和审计 |
| `context` | 服务端 | **完全可信**。不得把 worker 能控制的内容写进去，表里注明的除外 |
| `request`、`details` | 引擎适配器 | 不可信。只会让判断更严，不会放宽 |
| `review`（全局评审设置） | 配置中的 `approval.reviewer` | 缺少或非法时不评审 |

## 需要服务端改的一处

`Store::commit` 自己开事务。请让它在写会话和回执的同一个 `tx` 里再执行一个回调，例如
`policy: Option<&mut dyn FnMut(&Connection) -> Result<()>>`。回调出错，整次提交回滚。
在事务外调用任何写函数都会得到 `503 transaction_required`。建表语句是 `ledger::SCHEMA`，放进服务端自己的迁移。

## 流程

`request` 是 `json!(Request)`，且必须是**写入 `claim` 之前**的那一份。`handoff` 会先填 `claim` 再提交，
请在此之前取好 JSON 交给回调，否则策略会把它当成已被占用，返回 `STALE`。

1. **创建或修改会话设置**：`ledger::configure(tx, ctx, change)`。键为 `approval_mode`、`approval_reviewer`、`gate_mode`、`rules`、`approve_once_prefixes`。
2. **出现新卡片，发布之前**：
   1. 在写线程之外运行 `inspect(ctx, request)`，结果放入 `ctx.facts`。慢盘可能阻塞它。事实超过 30 秒即作废。
   2. `s = ledger::settings(db, ctx, review)`，再 `advice = evaluate(&s, ctx, request)`。
   3. 按 `advice.action` 处理：

   | action | 做法 |
   | --- | --- |
   | `approve` / `deny` | 走 `handoff`，在它的提交事务里调 `ledger::claim(tx, ctx, review, request, advice.digest, command_id)` |
   | `review` | 在事务里调 `ledger::open_review`，见第 3 步 |
   | `ask` 或其他 | 发布卡片，带上 `reason`、`suggestion`、`principle_required`。有 `shadow` 或 `suggestion` 时用 `ledger::note` 留档 |

   `claim` 会按已提交的设置重新判断并扣预算。`STALE` 表示情况已变：回滚，发布卡片，不要重试按键。
   返回值直接用作 `Claim`：`actor`（如 `policy:rule`）、`command_id`、`decision`、`deny_reason`。
   `command_id` 由服务端新生成。此时请求的 `principle_required` 必须仍为 `false`，它只约束发布后的人工答复。
3. **评审**：`open_review` 返回的 `state` 有三种：
   - `open`：先提交，再启动评审者，任务文本就是 `ticket.task`。评审者必须用引擎自己的开关禁掉全部工具和 MCP，并且是叶子。
   - `busy`：在 `retry_by_ms` 前再试，过期就发布卡片。
   - `ask`：发布卡片，带上 `reason`。其中三种来自接线：
     - `reviewer_not_isolated`：没有 `reviewer.toolless == true`。
     - `intent_unknown`：`task.turn_id` 不是当前轮次。
     - `review_lost`：同一张卡的评审已经开过，但调用方又来开一次，说明它丢了评审者。旧评审随即作废。

   等待期间不唤醒父 Agent，`ledger::held` 可随时查询。

   评审者结束后重新 `inspect`，再在 `handoff` 的提交事务里调
   `ledger::close_review(tx, ctx, review, request, review_id, reply, command_id)`。没有回复时传 `None`。
   返回 `approve` 就继续投递。返回 `ask` 就提交这条结果并发布卡片。评审期间父 Agent 又给了指示时，结论作废。
4. **人或父 Agent 答复**：在 `respond` 的占用事务里调 `ledger::answered(tx, ctx, request, answer)`。它会作废进行中的评审，所以人总能抢先。
   `answer` 为 `{actor,command_id,decision,deny_reason,approval_principle,one_off,share,uses,expires_at_ms}`。
   `share=true` 才让原则在 `ctx.group` 内共享。未共享的答复只影响本会话自己的原则。
   请求已被占用、已过期或不属于当前轮次时返回 `STALE`。
   此时原则只记在答复的行里，等第 5 步才生效。返回值是它将来的编号。
5. **投递结果**：`ledger::conclude(tx, ctx, request_id, outcome)`，与对应的会话事件同一事务。

   | outcome | 何时 | 答复里的原则 |
   | --- | --- | --- |
   | `refused` | 确定没有输入，即 `input_refused`。只有它退还次数 | 不生效 |
   | `confirmed` | 原生记录证明引擎照做 | 生效，并撤销相反的旧原则 |
   | `failed` | 原生记录证明引擎做了别的 | 只有禁止生效，不撤销旧原则 |
   | `unconfirmed` | 会话结束或卡片被换掉，仍无证据 | 同上 |

   `unconfirmed` 之后仍可再报 `confirmed` 或 `failed`，重复调用无副作用。迟到的确认不会盖过之后作出的相反决定。
   同一主体只要还有一条 `claimed` 或 `unconfirmed`，规则、前缀、门禁和评审都不再自动批准。
   带占用的卡片被新卡片顶替时，请在同一事务里报 `unconfirmed`。

6. **卡片消失、换轮、取消、归档**：`ledger::withdraw(tx, ctx)`。
7. **定时器**：`ledger::expire(tx, now)`。**启动时**，在恢复会话之前：`ledger::recover(tx, now)`。两者返回需要发布的 `(session_id, request_id)`。旧评审和旧占用不会重发。
8. **查看与撤销**：`ledger::principles`、`ledger::revoke`、`ledger::audit`。读取可用只读连接。

## `context` 字段

| 字段 | 内容 |
| --- | --- |
| `now_ms`、`requested_at_ms` | 当前时间、卡片出现时间 |
| `session_id`、`session_instance`、`turn_id` | 当前绑定。与请求不符即 `stale` |
| `engine`、`cwd`、`extra_roots` | 引擎名、绝对工作目录、额外根目录 |
| `task_id`、`group` | 任务与协作组，可空 |
| `task` | `{title,text,turn_id,message,review_notes}`。`text` 是首轮任务，`message` 是 `turn_id` 这一轮的指示。只给评审者看 |
| `reviewer` | `{engine,toolless}`。`toolless` 只能由服务端按引擎的原生开关得出，不能来自配置或提示词 |
| `engine_private`、`forbidden` | 引擎自己的目录、禁止触碰的目录，如 Hub 数据目录 |
| `screen_matched` | 见下 |
| `mcp_annotations` | `{server:{tool:{readOnlyHint,destructiveHint}}}`，来自 Hub 自己的 MCP 登记，不是模型的说法 |
| `facts` | `inspect` 的结果 |

`screen_matched` 只在适配器证明提示与原生调用是同一件事时为 `true`：

- OMP、AGY、Kimi：`incomplete_command` 为 `false`。
- Claude、Codex：请求来自钩子或 app-server，且完整。
- 豆包：卡片对上了唯一的未结调用。`card:` 开头的 `call_id` 是适配器自编的，一律问人。

## 适配器还缺什么

不补也安全，只是都会问人。

- AGY、Kimi、豆包没有给出文件或 MCP 调用的参数。要让这些请求进入评审或自动通过，请把模型的原始输入放进 `details.arguments`。
- 规则只匹配确定的 argv。`bash`、`sh`、`zsh` 的纯文字命令可直接得出；Codex 的 `exec_command`、AGY 的 `run_command` 和 PowerShell 需要适配器提供原生 `details.argv`。
- OMP 的 `bash` 会吃掉反斜杠，`C:\tools\a.exe` 在那里跑不起来，前缀请写 `C:/tools/a.exe`。AGY 用 PowerShell，两种写法都行。
- 警告标记放在 `details` 顶层：`bypass_sandbox`、`additional_permissions`、`network`、`grant_root`、`questions`。新增同类标记时，请同时加进 `subject.rs`。

## 与旧 Python 门禁的差别

只在更严的方向有差别，由 `tools/rust_policy_test.py` 对照：

- 规则和前缀只代替评审者，不代替人。门禁认为必须问人的，它们都不能批准：硬线（含任何 `git push`）、受保护文件、
  目录外的目标、读凭据或太长的脚本、目标不明的删除和 Git 改动、已有的禁止原则。
- 规则只管工作区内的目标，额外根目录也不行。前缀可用于全部会话目录，它自己写明的程序和参数可以在目录外。
- 没有预算历史、事实过期、命令超过 4000 字符或任务超过 16000 个 UTF-16 单元时问人。
- `git clean`、`reset`、`restore`、`rm` 等目标不明的改动，以及复合命令里的删除，直接问人，不交给模型。
- 只有 `approval_principle` 有内容的批准才形成许可。
- 旧门禁能证明某些内联 Python 无害，这里不做，这类代码交给评审或人。
