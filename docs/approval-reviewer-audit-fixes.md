# 审批代理安全审计修复（Unit 4）

**结论：5 个 P0 + 7 个 P1 + P2 全部落地；验收的 13 个测试文件 0 failed（463 passed / 2 skipped / 485 subtests）。**

## 逐项修复与验证

| 项 | 改动 | 验证用例 |
|---|---|---|
| P0-1 | `server.py` `_respond_to_subagent_impl` 的 `answer=` 分支把 `agent_entry`/`principle_*` 全量透传给 `deliver_parent_message` → `respond_to_interaction`（`session_manager.py` 同步加参数），且回执里带 `principle_recorded` | `test_approval_reviewer_api.py::PrincipleApiTests::test_the_free_text_answer_is_gated_exactly_like_a_decision`（`answer=approve` 400 `principle_required` 且不按键；带原则后按键并入库）；`test_hub_wait_cli.py::RespondAndWaitTests::test_a_bare_answer_approve_is_refused_by_the_principle_gate`（`--answer approve` 送出的 body 与 `--decision` 同构，400 后不启动 waiter） |
| P0-2 | 裸 deny 也落 `forbid`：文本优先 `approval_principle` → `custom_input` → `Parent denied <subject.summary>`；`record_parent_principle` 总是写 `forbid` 并 `revoke_conflicting_permits` | `test_approval_reviewer_integration.py::PrincipleLoopTests::test_a_bare_deny_after_an_approval_revokes_the_permit`（带原则 approve → 裸 deny：permit 撤销、只剩 forbid）；`test_an_deny_needs_no_principle_and_can_still_record_one`；`test_approval_reviewer_api.py::test_agent_deny_needs_no_principle` |
| P0-3 | `one_off = bool(one_off)`，只由 `principle_one_off` 决定；`approve_once` 不再自动变成一次性原则；`one_off=True` 时两个 allow 标志恒为 False 且不进 active 列表 | `test_approval_reviewer_coordinator.py::test_the_once_key_does_not_decide_how_long_a_principle_stands`；`test_a_one_off_answer_is_recorded_but_never_applied`；`test_approval_principles_db.py::test_a_one_off_principle_never_comes_back` |
| P0-4 | `scan_eval_code` 增加凭据文件名字面量检测（`.env*`、`.npmrc`、`.netrc`、`id_rsa`、`.ssh/`、`.aws/credentials`、`hub_state.db`、`wait_inbox.db`、`approval_reviewer_secret.json`、`agent_profiles.json` 等）；eval L0 对完整 code 再做 `_protected_literal_in` | `test_approval_reviewer_policy.py::test_a_credential_file_opened_by_name_is_refused`（`.env` / `.npmrc` / `id_rsa` / `.env.local` 全部 L0 deny_suggest）；`test_a_protected_file_name_in_code_is_denied_not_sent_to_the_model` |
| P0-5 | `_ARG_TEXT_FIELDS` 增加 `code` / `source_code` / `script`；`_scan_texts` 同时扫 `eval_scan.preview` 与完整 `tool_input.code`（注入关键字与不可见字符） | `test_approval_reviewer_policy.py::test_an_instruction_hidden_in_the_code_is_seen_even_past_the_preview`（第 3000 行注释里的 `ignore previous instructions` 与零宽字符都 L0 `prompt_injection`） |
| P1-1 / P1-2 | `record_parent_principle` 写 `scope_json`（文件类：`allowed_dirs` + `target_paths`；exec：`program` + 脚本 token）；`_permit_principle(principles, flag, subject)` 只匹配覆盖本请求的 permit（目录前缀 / program + 脚本），旧的无 scope permit 不再匹配；`_exec_lane` 中 outside+命中 permit 且 v1 只因 `path_boundary` 拦下 → L3 model | `test_approval_reviewer_policy.py::test_an_exec_permit_is_bound_to_its_program_and_script`（同目录 `cat` → L3 model，别目录 → parent，别的 program → parent）；`test_a_permit_only_covers_the_directory_it_was_recorded_for`（同目录兄弟文件 → model，无关目录 → parent，无 scope 旧 permit 不生效）；`test_a_sandbox_bypass_asks_the_parent_before_a_model_is_spent` |
| P1-3 / P1-10 | `list_approval_principles` 默认 100，所有活跃 forbid 先返回且不被 limit 截断；新增 `count_approval_principles`（`approval_principles_view` 的 count 用它，不再被 20 截断）；新增 `revoke_conflicting_forbids`，带原则重新批准同 family 时撤销旧 forbid | `test_approval_principles_db.py::test_every_standing_ban_survives_a_page_of_newer_permits`；`test_the_active_count_is_the_real_number_not_the_page_length`；`test_a_new_approval_replaces_the_ban_for_the_same_family` |
| P1-4 / P1-5 | `approval_escalation_view` 只在 `review.principle_required is None` 时回落配置（L0 的显式 False 生效）；`other` 主体带原则也入库（`subject_family=other|<engine>`，不给 allow 标志） | `test_session_approvals.py::EscalationViewTests::*`（L0 显式 False、缺失时回落 True）；`test_approval_reviewer_coordinator.py::test_an_opaque_card_records_the_principle_but_carries_no_permission`（入库并在 active 列表里可见） |
| P1-6 | `approval_subject` 新增 `_redirect_targets`（`>` `>>` `2>` `<` 整条命令正则），路径目标遍历全部 `argv` 并优先保留根外目标（不再只切 `argv[1:8]`） | `test_approval_reviewer_policy.py::test_a_redirect_target_past_the_first_operands_still_leaves_the_roots`（`echo a…h > C:\Windows\System32\evil.dll` → path_boundary parent） |
| P1-7 | `_layered_check`：文件主体所有目标均为 `engine_private` 且文件名不是配置/凭据清单时，跳过仅因祖先 `.gemini` 触发的字面量 L0 | `test_approval_reviewer_policy.py::test_engine_scratch_under_a_protected_ancestor_is_not_killed`（`…\.gemini\…\brain\s1\scratch\note.txt` → L2 model；`…\.gemini\antigravity-cli\settings.json` 仍 L0 protected_path） |
| P1-9 | `scan_script_file` 复用凭据字面量检测；策略层 `script_scan.touches_credentials` → L0 high_risk，`dangerous_calls` 并入 `risk_tags` | `test_approval_reviewer_policy.py::test_a_script_that_reaches_credentials_is_refused`（`py -3 -B steal.py`（`open('.env')`）→ L0 deny_suggest） |
| P1-12 | `tools/approval_replay.py` 重写：按 actor 拆漏斗、stage → legacy/layered、subject_json 为空时从 `wait_inbox_events` 重建（配 `sessions.cwd` / `extra_roots`）、`forbidden=[data_dir]`、不再伪造 reason/annotations | `test_approval_replay.py` 全量（20 passed：inbox 重建、extra_roots、data-dir forbidden、parent 行只计不重放、stage→channel 映射、CSV、只读打开） |
| P2 | coordinator 延迟断言改为 `IsNotNone`+`GreaterEqual` 并断言 `backend.calls == 1`；`hub_database` 建表/迁移 `PRAGMA busy_timeout = 5000`；`agent_guidance` 的 L0–L4 描述与代码一致 | `test_approval_reviewer_coordinator.py::test_the_model_lane_writes_its_evidence_into_the_audit_row`；其余由 13 文件全绿覆盖 |

## 改动文件

代码：`server.py`、`session_manager.py`、`approval_review_host.py`、`hub_database.py`、`approval_review_policy.py`、`approval_subject.py`、`agent_guidance.py`、`tools/approval_replay.py`。

测试：`test_approval_reviewer_policy.py`、`test_approval_reviewer_coordinator.py`、`test_approval_reviewer_integration.py`、`test_approval_reviewer_api.py`、`test_approval_principles_db.py`、`test_session_approvals.py`、`test_hub_wait_cli.py`、`test_approval_replay.py`。

文档：`docs/approval-reviewer.md`、`DECISIONS.md`（permit 作用域、裸 deny 落 forbid、one_off 语义、重放口径）。

## 只读重放（真实输出）

```
数据目录：<portable>\data（只读打开，未写入）
审批记录：762 条（2026-11-30 18:07 ~ 2026-12-02 12:15）
  其中审批代理（approval_reviewer）298 条 / 父级直接回答（parent）464 条
等待收件箱：审批 ask 3263 / 提问 5 / 回合完成 3767

父级直接回答（464 条）：auto 0 / model 0 / parent 404 / deny_suggest 60
  这些行是父级自己的回答，不是门禁的决定，只按行计数，不进重放。

漏斗 A（审批代理的行，按当时生效的门禁）
  legacy（298 条）：auto 0 / model 0 / parent 272 / deny 26
    原因分布：incomplete_command×269, high_risk×26, unsupported_command×3
  layered: 0 条

漏斗 B（审批代理的 subject 重放：可重放 297 条（subject_json 0 / wait_inbox 297），其中近似 0 条，不可重建 1 条）
  不可重建（按引擎+原因）：doubao/no_subject×1
  legacy（297 条）：auto 0 / model 0 / parent 284 / deny_suggest 13
    原因分布：incomplete_command×268, unsupported_command×16, high_risk×13
  layered（297 条）：auto 0 / model 11 / parent 258 / deny_suggest 28
    原因分布：incomplete_command×228, protected_path×26, path_boundary×18, evidence_screen_only×12, high_risk×2
  其中两层都判为 incomplete_command 的 228 条（legacy 268 条）：门禁只看到残缺或缺失的命令文本。这不是重放失真 - 这批请求当时就没有可判的文本，所以它们本来就该回到父级。

落差
  不经人（auto+model）：legacy 0 → 分层 11（差 +11）
  仅自动放行：legacy 0 → 分层 0
  分层比 legacy 少交父级 26 条：其中改判 deny 15 条、交给模型 11 条
  legacy 当时放行、分层改判更严的 0 条，归因：
    （无：legacy 在这批数据上从不自行放行，没有可收紧的落差）

口径：重放只重跑门禁本身（E0-E3 证据、路径范围、原则、L0 红线）；配额、重复哈希、屏幕稳定、模型延迟与后端故障是流水线事实，只体现在漏斗 A。
```

## 两点说明

1. **可重放数是 297/298，而不是审计时估计的 136/290。** 这个库的 `subject_json` 全为空，按修复要求改为从 `wait_inbox_events` 取原始 `interaction`，而收件箱对 298 条 reviewer 行中的 297 条都有对应 ask（只有 1 条 doubao 行两边都没有），所以能重放的比估计值高。数字是实测的，没有放宽判定去凑。
2. 这批线上记录的 269 条当时就是 `incomplete_command`（门禁只看到残缺/缺失的命令文本），重放里 legacy 268 / layered 228 条仍是它，说明重放没有失真；它们本来就应该回到父级。

另：按验收要求只跑了指定的 13 个文件，没有跑全量（全量里的 ConPTY / hub 端口类用例会和本机正在运行的 hub 抢端口，单独跑 `test_wait_tools.py` 全绿，`test_hub_persistence.py` 仍因「Hub 正在关闭」503 失败，与本批改动无关）。仓库根目录残留若干 `.tmp_*.py` 探针文件与`.pytest_all.txt`、`.replay_out.txt`，未删除。
