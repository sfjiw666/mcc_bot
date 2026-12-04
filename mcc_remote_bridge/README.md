# mcc-remote-bridge

一个 MCC 2.0（Minecraft Console Client，DMCBK 插件体系）的**源码插件**，在 MCC 进程内
开启一个本地 **HTTP + WebSocket** 控制面，让外部程序（例如 AstrBot 插件
`astrbot_plugin_mcc_bot`）能够监视会话并操控 Minecraft 客户端。

> 二次开发说明：本插件基于 MCC 2.0.0-early-access.13 的插件体系（DMCBK 0.1.0-preview.8 /
> UMPK 0.9.0-beta.7）开发，是「插件化二次开发」的 MCC 侧产物，不修改 MCC 本体源码。

## 功能

| 能力 | 说明 |
| --- | --- |
| 状态快照 | 连接状态、角色名、服务器信息（版本/品牌/延迟/TPS）、血量/饥饿/经验、位置/朝向/维度、在线玩家 |
| 聊天与命令 | 游戏内发言、以机器人身份执行服务器命令、执行 MCC 本体命令（connect/reco/…） |
| 移动与交互 | 转向/看向、直线移动、A* 寻路（GoalBlock/GoalNear）、挖掘/使用方块、攻击实体、切换快捷栏、潜行/疾跑/挥手、重生 |
| 背包 | 背包槽位、手持物品、耐久、附魔摘要 |
| 实时推送 | WebSocket 每秒状态帧 + 聊天/死亡/重生/模式/断线等事件 |
| 聊天日志 | 环形缓冲最近 N 条游戏聊天，供外部查询 |

## 安装

把本目录（含 `plugin.toml`、`RemoteBridge.cs`、`defaults/`、`lang/`）放入 MCC 的插件根目录：

```
<配置目录的父目录>/plugins/mcc-remote-bridge/
```

或临时加载：`/plugins load <绝对路径>/mcc-remote-bridge`。MCC 会在运行时用内置 Roslyn
编译 `RemoteBridge.cs`（源码插件，无需自行编译）。

## 设置（defaults/settings.toml，用户值放插件 data 旁的 settings.toml）

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `Port` | 8765 | HTTP/WS 端口 |
| `BindHost` | 127.0.0.1 | 绑定地址；`+` 绑定所有网卡（需要管理员权限） |
| `AuthToken` | 空 | 共享令牌；设置后所有请求需带 `X-Bridge-Token` 头或 `?token=` 参数；留空时仅允许本机回环访问 |
| `MaxLogLines` | 300 | 聊天环形缓冲长度 |
| `StatusIntervalMs` | 1000 | WebSocket 状态帧间隔 |
| `AllowNonLoopback` | false | 无令牌时是否允许非回环客户端（不建议） |

## HTTP API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 插件存活、MCC 客户端状态 |
| GET | `/status` | 完整状态快照 JSON |
| GET | `/inventory` | 背包摘要 |
| GET | `/chatlog?limit=N` | 最近聊天 |
| POST | `/chat` `{"message": "..."}` | 游戏内发言 |
| POST | `/command` `{"command": "list"}` | 服务器命令（自动补 `/`） |
| POST | `/host` `{"input": "reco"}` | 走 MCC 命令分发器（connect/reco/…，返回捕获输出） |
| POST | `/connect` `{"server": "local"}` | 连接服务器（留空重连） |
| POST | `/disconnect` | 断开连接 |
| POST | `/look` `{"yaw":..,"pitch":..}` 或 `{"x":..,"y":..,"z":..}` | 转向 |
| POST | `/move` `{"x":..,"y":..,"z":..}` | 直线移动（物理步进） |
| POST | `/nav` `{"x":..,"y":..,"z":..,"range":1}` | 寻路（需要 Pathfinding 特性） |
| POST | `/dig` `{"x":..,"y":..,"z":..}` | 挖掘 |
| POST | `/use` `{"x":..,"y":..,"z":..}` | 使用/放置 |
| POST | `/attack` `{"radius":4}` 或 `{"entity_id":123}` | 攻击 |
| POST | `/respawn` `/slot` `{"slot":0}` `/sneak` `{"on":true}` `/sprint` `/swing` | 杂项动作 |
| GET | `/ws` | WebSocket 升级（事件推送） |

WS 推送事件（JSON，一行一条）：`hello`、`status`（周期）、`chat`、`death`、`respawned`、
`gamemode`、`session_started`、`session_ended`、`client_status`。

## 排错

- **端口被占用 / 无权限绑定**：换 `Port`，或保持 `BindHost=127.0.0.1`。
- **401 unauthorized**：`AuthToken` 不匹配；跨机访问请设置令牌或 `AllowNonLoopback=true`。
- **MCC 里 `/plugins list` 看不到**：确认插件目录位于配置目录的**同级** `plugins/`，
  或用 `MCC_PLUGINS` 环境变量指定插件根目录。
- **编译失败**：查看 `/plugins load` 输出的 CS 错误；源码插件不含隐式 using。

## License

MIT。遵循 MCC/DMCBK/UMPK 的开源许可。
