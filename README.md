# astrbot_plugin_mcc_bot

让 AstrBot 机器人操控 **Minecraft Console Client 2.0 (MCC)** 里的 MC 角色，在服务器中游玩：
状态监控、聊天发言、服务器命令、寻路移动、挖掘交互、事件推送，以及 **WebUI 实时控制台**。

> 游戏客户端是 MCC 2.0（C#/.NET 10，DMCBK/UMPK 协议栈，非 mineflayer）。
> 本仓库已附带 MCC 侧配套插件 [`mcc_remote_bridge/`](mcc_remote_bridge/)（DMCBK 源码插件，
> 在 MCC 进程内开启本地 HTTP + WebSocket 控制面），两部分一起部署才能工作。

## 工作原理

```
QQ/微信/TG/Discord... ──► AstrBot 插件 (本插件, Python)
                            │  HTTP REST + WebSocket (默认 127.0.0.1:8765)
                            ▼
                   MCC 2.0 + mcc-remote-bridge 插件
                            │  DMCBK/UMPK Minecraft Java 协议栈
                            ▼
                     Minecraft Java 服务器

AstrBot WebUI ──► 插件详情页 → 「MC 控制台」视图
                    ├─ 实时状态: 血量/饥饿/经验/位置/维度/延迟/在线玩家/背包
                    ├─ 操作: 连接/断开/聊天/命令/寻路/挖掘/攻击/重生/快捷栏
                    └─ 事件流: 聊天记录、死亡、掉线 (SSE 实时推送)
```

## 环境要求

| 依赖 | 说明 |
| --- | --- |
| AstrBot | >= 4.5.7（用到了 v4.5.7 的 `context.register_web_api` 新式视图桥接） |
| MCC 2.0 | Minecraft-Console-Client 2.0.0-early-access.13（或相近的 2.0 版本）+ 仓库附带的 mcc_remote_bridge 插件 |
| Minecraft 服务器 | MCC 支持的 Java 版服务器（1.8.9 ~ 26.3） |
| Python 依赖 | aiohttp（requirements.txt 已声明） |

## 安装（装好即用）

1. 把本仓库放入 `AstrBot/data/plugins/`（WebUI 插件市场「从 GitHub 仓库安装」填仓库地址，
   或下载 zip 后「从文件安装」均可）。
2. 完成。**首次触发任意 /mc 指令或打开控制台时**，插件会自动：
   下载 MCC 2.0（按平台选择官方发行包，支持自定义镜像直链）→ 解压到插件数据目录 →
   生成离线账号与服务器配置 → 安装附带的 `mcc_remote_bridge` 桥接插件 → 启动 MCC →
   建立 WebSocket 桥接 →（可选）自动进入配置的服务器。
3. 安装全程可在 **MC 控制台的「MCC 安装进度」卡** 实时观看：五步进度、下载百分比/速度/下载源、
   解压文件数，失败时给出原因与排查建议。
4. 已有自建 MCC？在配置里关闭「自动安装」或改填手动路径即可；外部 MCC 在线时插件直接复用，不会重复启动。
5. 要自动进服：配置里开启「MCC 启动后自动连接服务器」并填写地址（如 127.0.0.1:25565）。

## 指令一览（`/mc ...`）

| 指令 | 说明 | 权限 |
| --- | --- | --- |
| `/mc status` | 机器人状态摘要 | 所有人 |
| `/mc say <话>` | 游戏内发言 | 所有人 |
| `/mc players` / `pos` / `inv` / `log [n]` | 在线玩家 / 位置 / 背包 / 最近聊天 | 所有人 |
| `/mc goto x y z [偏差]` | 寻路到坐标 | 所有人 |
| `/mc look x y z` | 看向坐标 | 所有人 |
| `/mc dig x y z` | 挖掘方块 | 所有人 |
| `/mc attack [半径]` | 攻击附近生物 | 所有人 |
| `/mc respawn` | 重生 | 所有人 |
| `/mc bind` / `unbind` | 订阅/退订游戏事件推送 | 所有人 |
| `/mc bridge` | 桥接连接诊断 | 所有人 |
| `/mc cmd <命令>` | 以机器人身份执行服务器命令 | 管理员 |
| `/mc connect [服务器]` / `disconnect` | 连接/断开 | 管理员 |
| `/mc host <命令>` | 执行 MCC 本体命令（带输出回显） | 管理员 |
| `/mc start` / `stop` | 启动/停止 MCC 进程（托管模式） | 管理员 |

也可以 **@机器人 用自然语言指挥**（LLM 工具）：
"看看机器人状态" / "让它在游戏里说你好" / "去 x=100 y=64 z=200" / "最近服务器里都在聊什么"。

## WebUI 可视化视图「MC 控制台」

插件详情页 → **MC 控制台**：

- **状态卡**：血量/饥饿/经验条、位置、维度、朝向、延迟、TPS、在线玩家列表
- **背包卡**：物品标签列表 + 快捷栏切换（点 1-9 直接切换手持）
- **操作卡**：连接/断开/重生、转向/寻路/直线走、挖掘/使用/攻击、潜行/疾跑/挥手
- **聊天卡**：游戏聊天、服务器命令、MCC 本体命令三路输入 + 实时聊天记录
- **事件流**：进入/离开/死亡/重生/模式变化实时滚动（SSE）
- **安装进度卡**：自动安装 MCC 时展示五步进度（下载 → 解压 → 配置 → 桥接插件 → 启动），
  下载/解压阶段有实时百分比进度条、字节数与速度、当前下载源；失败时展示原因与排查建议；
  全部完成无误后自动收起卡片，为页面腾出空间（下一轮安装自动重新出现）
- **进程卡**（托管模式）：启动/停止/重启 MCC，查看 MCC 控制台日志

## 微软正版登录

配置里把「登录方式」设为**微软正版**（或在 WebUI「MC 控制台」登录卡片里切换）：

1. 在登录卡片「应用并重启 MCC」后，插件自动发起连接并弹出设备码，实时显示：
   第 1 步 打开 https://www.microsoft.com/link（一键复制）→ 第 2 步 输入代码（一键复制）
2. 在浏览器完成微软授权（支持邮箱验证/双因素，都在微软页面里操作，插件不接触凭据）
3. 授权成功后**令牌由 MCC 自动缓存（以你指定的角色名/账号名命名）**，之后启动免登录

> 旧式「账号密码」直登已被微软基本限制，本插件只提供设备码流程。

## 配置

| 配置项 | 说明 |
| --- | --- |
| 登录方式 | 离线模式 / 微软正版（设备码授权，令牌自动缓存） |
| MC 角色名 / 账号名 | 离线=游戏内名字；正版=令牌缓存标识（保持固定） |
| 桥接地址/端口/Token | 对应 mcc_remote_bridge 的 BindHost/Port/AuthToken |
| 托管 MCC 进程 | 开启后插件负责 MCC 进程的启动/停止/重启/崩溃监控 |
| MCC 可执行文件/配置目录 | 托管模式必填 |
| 推送会话 | 游戏事件要推送到的群聊/私聊（也可 /mc bind 快速添加） |
| 推送开关 | 聊天 / 死亡重生 / 连接状态变化 |
| 额外管理员 | 允许使用敏感指令的用户 ID |

## 目录结构

```
astrbot_plugin_mcc_bot/
├── main.py            # 插件入口：/mc 指令组、LLM 工具、Web API、SSE、进程托管
├── bridge.py          # MCC 桥接客户端（REST + WebSocket + 自动重连 + 状态缓存）
├── process.py         # MCC 子进程管理（可选托管模式）
├── build_view.py      # 把 views/console 的 css/js 内联进 index.html 的构建脚本
├── views/console/     # WebUI 可视化控制台（自包含 index.html + 源文件）
├── .astrbot-plugin/   # 视图元数据与双语文案
├── _conf_schema.json  # WebUI 配置
├── metadata.yaml      # 插件元数据
├── requirements.txt   # Python 依赖（aiohttp）
└── mcc_remote_bridge/ # 附：MCC 侧桥接插件（DMCBK 源码包，放入 MCC 的 plugins 目录）
```

## 安全提示

- `/mc cmd` 与 `/mc host` 可以让机器人执行任意服务器/MCC 命令，仅限管理员使用。
- 桥接默认只允许本机回环访问；跨机部署请设置 AuthToken。

## License

MIT
