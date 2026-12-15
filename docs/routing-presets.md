# 路由预设

在控制台顶栏点击「路由」，选择名称即可全局启用。提示中的「撤销」和菜单里的「切回」都可以回到上一套规则。其他窗口再次修改预设后，过期的撤销请求会被拒绝。

「设置 → 路由指南」左栏用来选择编辑对象。保存当前生效的规则会立即更新指南。保存其他预设不会切换，选择「保存并启用」才会切换。可复制、排序、对比或删除非活动预设。对比显示基准到编辑内容的行级变化，最多比较前 400 行、展示 120 行。超时是全局设置。

## 存储与并发

首次读取旧配置时，Hub 把原指令作为默认预设展示。首次路由写入时在 agent_profiles.json 中持久化 routing_presets，旧字段 global_routing_instructions 同步保存生效文本供旧版读取。升级后只编辑旧字段不会覆盖预设。

GET /api/profiles 返回 presets。POST /api/routing-guide 接受 preset_action。启用示例为

```json
{"preset_action":{"op":"activate","id":"default","version":3}}
```

version 取自最新 presets.version，排序和删除也使用这一版本。编辑时使用单条预设的 version 作为 expected，新建时 id 留空且 expected 为 0。保存并启用还要核对编辑开始时的 revision。收到 HTTP 409 时先保留草稿并核对新值。旧客户端省略 preset_action 时仍会更新当前规则，无法进行乐观并发校验。

同源控制台窗口使用 BroadcastChannel 通知刷新。正在运行及排队的任务维持原派发参数。下一次读取指南和新建的路由审查使用新规则。对于能识别会话或进程且读过旧指南的 MCP 调用方，Hub 在派发成功的响应中附带 routing_notice，提示下一次派发前重新读取 list_agent_profiles。不要重发已接受的请求。重启后读取记录清空。
