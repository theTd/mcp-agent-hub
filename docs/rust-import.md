# 旧配置和历史的一次性导入

```
hub import --source DIR --receipts FILE --data-dir NEW
hub import --show --data-dir NEW [--session ID | --offset N --limit N]
```

第一条导入，第二条只读查看报告、设置和历史。成功时标准输出是一个 JSON，失败时退出码为 3（与服务相同），原因写入标准错误。

## 准备

1. 按 [切换手册](rust-cutover.md) 收尾并正常退出旧 Hub。
2. `DIR` 放停写后的 `hub_state.db`、`wait_inbox.db`、`agent_profiles.json`，有 `engine_accounts.json`、`account_usage.db` 或 `resume_on_start*.json` 时一并放入。
3. `NEW` 必须不存在或为空。已有的 Hub 目录和放着其他文件的目录会被拒绝，且不会写入任何内容。`FILE` 不能放在其中。
4. `FILE` 是父端自己保存的领取记录，每个会话的每一轮一条。同一句柄改绑到新一轮后，之前各轮仍需各自的记录。没有答案的轮次 `content` 为 null。没有句柄的派生会话省略 `handle`。

```json
[{"sid":"codex-1","turn":"turn-1","handle":"wh_…","result":"result:codex-1:turn-1","content":"完整答案"}]
```

## 领取记录怎样核对

旧库中能查到的每一轮都要有一条记录，来源是句柄当前绑定、句柄保存的结果、收件箱里的完成事件，以及由父端派生或被等待过的会话的当前轮和上一轮。

- 会话、轮次和句柄必须对得上，多余或重复的记录也会中止导入。
- `content` 须等于送出的答案或归档的答案（忽略首尾空白）。旧库已没有答案可比对时拒绝。
- `result` 须等于句柄保存的结果编号。编号已被后一轮清掉时，须是该轮完成事件的编号，或编号中含有该会话和轮次。
- `any_settled` 组只证明先结束的成员，其余成员要有自己的记录。
- 收件箱里仍有未领取的提问、审批或投递失败时拒绝。未领取的完成或崩溃事件，只有该轮已被上述记录证明时才放行。处理办法是启动旧 Hub，反复查询等待地址直到没有剩余，再重新收尾。

## 保证

- 导入期间以拒绝写入的方式打开原件，报告记录每个文件的 SHA-256。NEW 中只产生 `legacy.db` 和 `hub.lock`。
- 先检查再写入。未结束的任务、待审批、结果未确认的命令、未完成的重启恢复，已批准但未确认的按键，以及缺失或不符的领取记录都会使整次导入中止，并一次列出原因（最多 100 条）。没有跳过选项。
- 旧版不会再更新两种状态，它们不算未决：父端回答审批后的 `sent`，以及对已归档会话执行 `terminate_session` 的未知结果（归档本身就是终态证据）。
- 设置用新版服务的同一套类型校验。单个无效值不采用并列入 `not_applied`。`profiles`、`routing_presets` 或 `engine_accounts.json` 整体损坏时中止，需先在旧版修复。
- 所有内容在一个事务中写入，再次读取原件逐条比对并核对条数后，才标为 `ready`。中断或失败的目录不能启动服务，可以重跑，也可以换新目录。
- 用相同文件重跑返回原报告并加 `already_imported`，不写入。文件不同则拒绝。

## 不带入的内容

报告的 `not_applied` 逐项列出未采用的设置和原因。环境变量值、启动参数、静态请求头、已保存的密钥和账号登录都需要重新设置。旧版的“不限并发”没有对应项，改用新版默认值。审核或评审服务地址中可能带密钥的部分、不是环境变量名的 `api_key_env` 也不复制。旧审批、原则和派发暂停只作历史。会话详情的 `withheld` 列出隐去的启动字段。对话正文按原样保留，其中若有密钥不会被识别。

## 验证

```
python -B -X utf8 tools/test_rust_import.py [--hub hub.exe]
<封装版的 Python 3.14> -I -B -S -X utf8 tools/test_rust_import.py [--hub hub.exe] --rehearsal RESOURCES PACKAGES ImportTests.test_data_of_a_real_old_hub
```

第一条用旧版的数据库类生成合成数据，约半分钟。第二条另起一个隔离的旧 Hub，导入它停写后的数据，再确认旧 Hub 能用原件重新启动，参数见切换手册。

## 服务端接口

| 函数 | 用途 |
| --- | --- |
| `import::check(data)` | 取得 `hub.lock` 后、接单前调用。没有 `legacy.db` 时通过，未完成时报错 |
| `import::settings(data)` | `profiles` 和 `concurrency` 的字段与受信配置一致，缺少的字段沿用受信配置。`profiles` 从不含 `cwd`、`home`，旧值不是绝对路径时也没有 `executable`。说明文字、思考等级和停用模型在 `profile_info`，评审设置在 `approval.review`，账号用量在 `usage` |
| `import::list(data, offset, limit)` | 会话摘要，新的在前，每页 1–200 条 |
| `import::detail(data, sid)` | 只接受 `legacy_` 前缀的标识。含答案、终端文本、`events` 和按旧表分组的 `records` |

只有旧版提供了 `account_usage.db`，导入结果才包含 `usage`。服务端读取其中的 `cooldowns` 来选择可用账号。

```json
{"v":1,
 "cooldowns":[{"engine":"codex","account":"<账号 ID 或 default>","model":null,"until_ms":0,"at_ms":0}],
 "rate_limits":[{"engine":"codex","account":"default","primary_used_pct":40,"secondary_used_pct":null,"primary_resets_at_ms":0,"secondary_resets_at_ms":null,"at_ms":0}],
 "totals":[{"engine":"codex","account":"default","model":"m","input_tokens":0,"cache_read_tokens":0,"output_tokens":0,"total_tokens":0,"first_ms":0,"last_ms":0}]}
```

`model` 为 null 的冷却对整个账号有效。只含未过期的冷却和仍存在的账号，不含原因文本和凭据。导入后沿用原截止时间 `until_ms`，不会从导入时重新计时。

后两项仅供桌面所有者查询。历史会话均为 `read_only:true`、`archived:true`、`resumable:false`，不在 `runtime.db` 中，因此不能作为命令目标。
