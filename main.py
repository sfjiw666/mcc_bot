"""astrbot_plugin_mcc_bot

Let an AstrBot bot steer a Minecraft character played by Minecraft Console Client 2.0
(MCC). The MCC side runs the ``mcc-remote-bridge`` DMCBK plugin, which exposes a local
HTTP + WebSocket control surface; this plugin consumes it and provides:

* the ``/mc ...`` chat command group (status, chat, server commands, movement, ...),
* LLM tools so ``@bot 去看看周围`` style natural-language control works,
* an AstrBot WebUI view (``views/console``) that renders live status and operations,
* optional MCC process management (start/stop/restart from the WebUI),
* event push into subscribed chat sessions.

All game traffic goes through the bridge client in ``bridge.py``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import MessageChain, filter
from astrbot.api.event import AstrMessageEvent
from astrbot.api.star import Context, Star
from astrbot.api.web import error_response, json_response, request, stream_response
from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path
from astrbot.core.star.filter.command import GreedyStr

from .bridge import BridgeError, MCCBridge, format_event_line
from .mcsetup import MCCAutoSetup
from .process import MCCProcessManager

PLUGIN_NAME = "astrbot_plugin_mcc_bot"
BRIDGE_PLUGIN_DIR = "mcc-remote-bridge"
PUSH_MAX_CHARS = 1600
MS_DEVICE_CODE_RE = re.compile(
    r"To sign in, open (\S+) in a browser and enter the code: (\S+)"
)
# 授权相关日志行（含本地化变体的宽匹配）
MS_AUTH_LINE_RE = re.compile(
    r"(sign[ -]?in|microsoft|device[ .-]?code|认证|授权|登录)", re.I
)
MS_AUTH_FAIL_RE = re.compile(
    r"(fail|error|exception|denied|refused|timed?[ _-]?out|unreachable|无法|失败|异常|超时|拒绝)",
    re.I,
)


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(256 * 1024), b""):
                h.update(chunk)
    except OSError:
        return ""
    return h.hexdigest()


def match_keyword(text: str, keywords: list[str]) -> str | None:
    """返回第一个命中（大小写不敏感的子串包含）的关键词，未命中返回 None。"""
    if not text:
        return None
    folded = text.casefold()
    for keyword in keywords:
        needle = (keyword or "").strip()
        if needle and needle.casefold() in folded:
            return needle
    return None


class ChatKeywordStore:
    """聊天关键词监控的持久化存储（插件数据目录 keywords.json）。

    关键词增删刻意不走 AstrBotConfig：保存插件配置会热重载插件（终止 MCC
    进程再由看门狗拉起），关键词这种高频小编辑不应触发整插件重启。
    """

    def __init__(self, data_dir: str | Path) -> None:
        self.path = Path(data_dir) / "keywords.json"
        self.enabled = True
        self.keywords: list[str] = []
        self._load()

    def _load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return  # 首次使用或文件损坏：按默认（空列表、启用）开始
        self.enabled = bool(data.get("enabled", True))
        seen: set[str] = set()
        keywords: list[str] = []
        for raw in data.get("keywords") or []:
            keyword = str(raw).strip()
            if keyword and keyword.casefold() not in seen:
                seen.add(keyword.casefold())
                keywords.append(keyword)
        self.keywords = keywords

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps(
                {"enabled": self.enabled, "keywords": self.keywords},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

    def snapshot(self) -> dict:
        return {"enabled": self.enabled, "keywords": list(self.keywords)}

    def set_enabled(self, on: bool) -> None:
        self.enabled = bool(on)
        self._save()

    def add(self, keyword: str) -> bool:
        cleaned = (keyword or "").strip()
        if not cleaned:
            return False
        if any(cleaned.casefold() == k.casefold() for k in self.keywords):
            return False
        self.keywords.append(cleaned)
        self._save()
        return True

    def remove(self, keyword: str) -> bool:
        needle = (keyword or "").strip().casefold()
        before = len(self.keywords)
        self.keywords = [k for k in self.keywords if k.casefold() != needle]
        if len(self.keywords) != before:
            self._save()
            return True
        return False


def _kill_pid(pid: int) -> None:
    """跨平台强杀进程（用于外部 MCC 实例的可靠停止）。"""
    if sys.platform.startswith("win"):
        subprocess.run(
            ["taskkill", "/F", "/PID", str(pid)],
            capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    else:
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass

# Actions the WebUI and chat commands share with the bridge.
ACTION_SPECS = {
    "look": "转向指定坐标或角度",
    "move": "直线移动到指定坐标",
    "nav": "寻路到指定坐标",
    "dig": "挖掘指定坐标的方块",
    "use": "使用/放置指定坐标的方块",
    "attack": "攻击指定实体或最近的生物",
    "respawn": "重生",
    "slot": "切换快捷栏(0-8)",
    "sneak": "潜行开关",
    "sprint": "疾跑开关",
    "swing": "挥手",
}


class MCBotPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config

        self.bridge = MCCBridge(
            host=str(config.get("bridge_host") or "127.0.0.1"),
            port=int(config.get("bridge_port") or 8765),
            token=str(config.get("bridge_token") or ""),
            request_timeout=float(config.get("request_timeout") or 30.0),
            logger=logger,
        )
        self.process_mgr = MCCProcessManager(
            exe_path=str(config.get("mcc_exe_path") or ""),
            config_dir=str(config.get("mcc_config_dir") or ""),
            logger=logger,
        )

        self.bridge.on_event(self._on_bridge_event)
        self._sse_queues: set[asyncio.Queue] = set()
        self._started = False
        self._expect_mcc = False
        self._had_bridge_before = False
        self._ws_down_count = 0
        self._external_mcc = False
        self._watchdog_task: asyncio.Task | None = None
        # 自动安装：跨调用的 setup 实例（携带可视化安装进度）与并发保护。
        self._setup: MCCAutoSetup | None = None
        self._install_task: asyncio.Task | None = None
        # 微软正版设备码状态: idle -> pending(展示设备码) -> ok(已缓存令牌)
        self.msa: dict = {"state": "idle", "url": None, "code": None, "updated_at": None}
        self._msa_pushed_code: str | None = None  # 已推送过的设备码（防同码重复推送）
        self._ver_hint_last = 0.0  # 版本探测失败提示的限频时间戳
        self._manual_disconnect = False  # 用户主动断开：抑制自动重连，直到再次发起连接
        self._msa_success_pushed = False  # 授权成功通知只需发一次
        # 聊天关键词监控（WebUI 可热增删，存插件数据目录，见 ChatKeywordStore）
        self.keyword_store = ChatKeywordStore(Path(get_astrbot_plugin_data_path()) / PLUGIN_NAME)
        self._register_web_apis()
        self._wire_process_mgr(self.process_mgr)
        self._start_watchdog()

    def _start_watchdog(self) -> None:
        """看门狗：WebUI 保存配置会重载插件（on_astrbot_loaded 不会再次触发），
        由看门狗在重载后自动恢复 MCC 桥接/进程。"""
        if self._watchdog_task is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # 无事件循环时退化为惰性启动（首次使用时拉起）
        self._watchdog_task = loop.create_task(self._watchdog_loop())

    async def _watchdog_loop(self) -> None:
        await asyncio.sleep(5)
        while True:
            try:
                if not self._started:
                    await self._ensure_started()
                elif self.process_mgr.is_configured():
                    auto = bool(self.config.get("manage_mcc_process")) or bool(
                        self.config.get("auto_setup_mcc", True)
                    )
                    if (
                        auto
                        and self._expect_mcc
                        and not self.process_mgr.is_running()
                    ):
                        logger.warning("检测到 MCC 进程退出，自动重启")
                        await self.process_mgr.start()
                        asyncio.create_task(self._kick_bridge_after_mcc_start())
                    elif self.process_mgr.is_running() and self._account_config_changed():
                        logger.warning("检测到登录方式/账号名变更，重写账号配置并重启 MCC")
                        self._make_setup().write_account_config()
                        await self.process_mgr.restart()
                        asyncio.create_task(self._kick_bridge_after_mcc_start())
                        if self._should_auto_connect():
                            server = self._server_connect_target()
                            if server:
                                asyncio.create_task(self._auto_connect_when_ready(server))
                    elif not self.bridge.ws_connected:
                        self._ws_down_count += 1
                        if self._ws_down_count >= 2:
                            self._ws_down_count = 0
                            await self.bridge.reconnect_now()
                    else:
                        self._ws_down_count = 0
                    # 外部实例消失且自动模式开启 → 拉起自己的托管 MCC
                    if (
                        auto
                        and not self.process_mgr.is_running()
                        and not self._expect_mcc
                        and self._had_bridge_before
                    ):
                        try:
                            await self.bridge.probe(timeout=2.0)
                        except Exception:
                            self._had_bridge_before = False
                            logger.warning("外部 MCC 实例已消失，自动拉起插件托管的 MCC")
                            asyncio.create_task(self._auto_setup_and_start())
                    # 托管 + 开启自动连服：会话断了(MCC 还活着)时自动重连
                    if (
                        self.process_mgr.is_running()
                        and self._should_auto_connect()
                    ):
                        try:
                            await self.bridge.probe(timeout=2.0)
                            status_now = self.bridge.cached_status() or {}
                            if not status_now.get("connected"):
                                # 用户主动断开：不自动重连，等用户再次发起连接
                                if self._manual_disconnect:
                                    self._session_down_count = 0
                                    logger.debug("用户主动断开会话，跳过自动重连")
                                # 正在等待微软授权 / MCC 连接流程进行中时绝不发新连接：
                                # 每一次新的 connect 都会取消 MCC 正在进行的认证，
                                # 设备码被刷新，用户永远完不成授权、令牌无法落盘。
                                # （Created/Disconnected=空闲，可安全发起连接）
                                elif status_now.get("client_status") in (
                                    "Connecting", "Authenticating", "Configuring", "Reconnecting",
                                ) or self.msa.get("state") == "pending":
                                    self._session_down_count = 0
                                    logger.debug(
                                        f"MCC 正在连接/认证（client_status="
                                        f"{status_now.get('client_status')}, msa={self.msa.get('state')}），"
                                        "等待其完成，不重复发起连接"
                                    )
                                else:
                                    self._session_down_count = getattr(self, "_session_down_count", 0) + 1
                                    if self._session_down_count >= 3:
                                        self._session_down_count = 0
                                        logger.info("检测到会话断开，自动重新连接服务器")
                                        server = self._server_connect_target()
                                        result = await self.bridge.connect(server)
                                        routing = (result or {}).get("result") or {}
                                        if routing.get("action") != "CommandExecuted":
                                            logger.warning(
                                                f"自动重连未执行（{routing.get('action')} {routing.get('status') or ''}）"
                                            )
                            else:
                                self._session_down_count = 0
                        except Exception:
                            pass
            except Exception as exc:  # noqa: BLE001 - 看门狗自身必须存活
                logger.debug(f"watchdog tick error: {type(exc).__name__}: {exc}")
            if self.bridge.ws_connected:
                self._had_bridge_before = True
            await asyncio.sleep(15)

    def _account_config_changed(self) -> bool:
        """比较 accounts.toml 与插件配置的登录方式/角色名是否一致。"""
        acc_file = Path(self.process_mgr.config_dir) / "accounts.toml"
        try:
            text = acc_file.read_text(encoding="utf-8")
        except OSError:
            return False
        want_kind = "microsoft" if str(self.config.get("account_kind") or "offline") == "microsoft" else "offline"
        want_user = str(self.config.get("mc_username") or "AstrBot")
        kind = re.search(r'^Kind\s*=\s*"([^"]+)"', text, re.M)
        login = re.search(r'^Login\s*=\s*"([^"]+)"', text, re.M)
        cur_kind = kind.group(1) if kind else ""
        cur_user = login.group(1) if login else ""
        return cur_kind != want_kind or cur_user != want_user

    def _make_setup(self) -> MCCAutoSetup:
        """持久化数据固定在 AstrBot 插件数据目录内，禁止任何外部路径。

        setup 实例跨调用复用（安装进度状态挂在它身上），配置项每次按最新值刷新。
        """
        if self._setup is None:
            base = Path(get_astrbot_plugin_data_path())
            self._setup = MCCAutoSetup(
                logger=logger,
                data_dir=base / PLUGIN_NAME,
                bundled_bridge_dir=Path(__file__).parent / "mcc_remote_bridge",
            )
        self._setup.username = str(self.config.get("mc_username") or "AstrBot").strip() or "AstrBot"
        self._setup.download_url = str(self.config.get("mcc_download_url") or "").strip()
        self._setup.server_address = str(self.config.get("mc_server_address") or "").strip()
        self._setup.server_version = str(self.config.get("mc_version") or "auto").strip() or "auto"
        self._setup.account_kind = (
            "microsoft" if str(self.config.get("account_kind") or "offline") == "microsoft" else "offline"
        )
        return self._setup

    def _install_running(self) -> bool:
        return self._install_task is not None and not self._install_task.done()

    def _server_connect_target(self) -> str:
        """配置驱动的连接目标。

        填了具体版本（mc_version != auto）时连接 servers.toml 的 "auto" 条目
        （其 Version 字段会写为该版本，MCC 跳过状态探测直接握手——部分服务器
        拒绝 status ping，探测会失败）；否则保持 host:port 原样（ping 自动探测）。
        """
        version = str(self.config.get("mc_version") or "auto").strip() or "auto"
        if version.casefold() != "auto":
            return "auto"
        return str(self.config.get("mc_server_address") or "").strip()

    @staticmethod
    def _version_ping_hint(message: str) -> str:
        """连接结果疑似"服务器拒绝版本探测"时追加可操作的修复提示。"""
        if "Could not determine the server version" in message:
            return (
                message
                + "（提示：该服务器拒绝了 MCC 的版本探测。请在插件配置「MC 版本」填写"
                "该服务器的具体版本（如 1.21.1）后重试；版本号可在服务器列表或其群里查到）"
            )
        return message

    def _wire_process_mgr(self, mgr: MCCProcessManager) -> None:
        """挂接 MCC 控制台行回调（process_mgr 可能在自动安装后被替换）。"""
        mgr.add_line_hook(self._on_mcc_line)

    def _should_auto_connect(self) -> bool:
        """是否应自动发起连接。微软正版模式下只要配了服务器地址就连接——
        连接过程会触发设备码授权，这是正版登录的必经步骤。"""
        server = self._server_connect_target()
        if not server:
            return False
        if str(self.config.get("account_kind") or "offline") == "microsoft":
            return True
        return bool(self.config.get("auto_connect"))

    def _on_mcc_line(self, text: str) -> None:
        """Watch MCC console for the Microsoft device-code sign-in line.

        同时捕获授权失败/异常行（如网络无法访问微软授权端点），在登录卡片上
        如实展示 MCC 的反馈，而不是让用户面对无提示的等待。
        """
        # Linux 终端会给代码/URL 加 ANSI 颜色码，先剥离再匹配。
        clean = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text)
        match = MS_DEVICE_CODE_RE.search(clean)
        now = time.time() * 1000
        if match:
            self.msa = {
                "state": "pending",
                "url": match.group(1),
                "code": match.group(2),
                "updated_at": now,
                "last_line": None,
                "error": None,
            }
            logger.info(
                f"微软正版登录: 请打开 {match.group(1)} 输入代码 {match.group(2)} 完成授权"
            )
            self._push_msa_credentials(match.group(1), match.group(2))
            return
        # 服务器拒绝版本探测（status ping 被对端断开）：给出可操作的修复提示（限频）。
        if "Could not determine the server version" in clean:
            if now - getattr(self, "_ver_hint_last", 0.0) > 60_000:
                self._ver_hint_last = now
                logger.warning(
                    "检测到服务器拒绝 MCC 版本探测（连接时 status ping 被对端断开）。"
                    "修复：在插件配置「MC 版本」填写该服务器的具体版本（如 1.21.1）并保存，"
                    "插件会让 MCC 按指定版本直接握手、跳过探测。"
                )
        # 授权过程/失败的可见行：包含微软登录关键词的行都记录，便于用户排查。
        if MS_AUTH_LINE_RE.search(clean) and len(clean) <= 400:
            state = self.msa.get("state")
            if MS_AUTH_FAIL_RE.search(clean):
                if state in ("pending", "idle", "error", ""):
                    self.msa = {
                        "state": "error",
                        "url": self.msa.get("url"),
                        "code": self.msa.get("code"),
                        "updated_at": now,
                        "last_line": clean,
                        "error": clean,
                    }
                    logger.warning(f"微软正版授权异常: {clean}")
            elif state in ("pending", "error", ""):
                self.msa = {
                    **self.msa,
                    "state": self.msa.get("state") or "idle",
                    "updated_at": now,
                    "last_line": clean,
                }

    # ---------------------------------------------------------------- msa push

    def _push_msa_credentials(self, url: str, code: str) -> None:
        """把正版登录链接与设备码推送到订阅会话（QQ 等），聊天平台即可完成授权。

        hook 在事件循环线程内被调用，可直接建任务；同一设备码不重复推送。
        """
        if code == self._msa_pushed_code:
            return
        self._msa_pushed_code = code
        self._msa_success_pushed = False  # 新一轮授权：成功通知重新可用
        if not bool(self.config.get("push_msa", True)):
            return
        try:
            asyncio.get_running_loop().create_task(self._send_msa_push(url, code))
        except RuntimeError:
            pass  # 无运行中的事件循环（极端时序）：放弃推送，WebUI 登录卡仍可见

    async def _send_msa_push(self, url: str, code: str) -> None:
        umos = list(self.config.get("push_umos") or [])
        if not umos:
            logger.info(f"正版登录设备码已捕获（未配置推送会话，仅 WebUI 展示）: {url} 代码 {code}")
            return
        text = f"🔐 正版登录：请在浏览器打开 {url} 并输入代码 {code} 完成授权（15 分钟内有效）"
        chain = MessageChain().message(text[:PUSH_MAX_CHARS])
        for umo in umos:
            try:
                await self.context.send_message(umo, chain)
                logger.info(f"正版登录设备码已推送到会话 {umo}")
            except Exception as exc:  # noqa: BLE001 - 单个会话失败不影响其他
                logger.warning(f"设备码推送会话 {umo} 失败: {exc}")

    def _push_msa_success(self) -> None:
        """授权成功后通知订阅会话（一次授权只通知一次）。"""
        if self._msa_success_pushed or not bool(self.config.get("push_msa", True)):
            return
        self._msa_success_pushed = True
        try:
            asyncio.get_running_loop().create_task(self._send_msa_success())
        except RuntimeError:
            pass

    async def _send_msa_success(self) -> None:
        umos = list(self.config.get("push_umos") or [])
        if not umos:
            return  # 无订阅会话：成功通知无处可发，静默
        chain = MessageChain().message("✅ 微软正版授权成功，登录令牌已缓存（之后启动免登录）")
        for umo in umos:
            try:
                await self.context.send_message(umo, chain)
            except Exception as exc:  # noqa: BLE001 - 单个会话失败不影响其他
                logger.warning(f"授权成功通知会话 {umo} 失败: {exc}")

    # ================================================================ lifecycle

    @filter.on_astrbot_loaded()
    async def on_astrbot_loaded(self):
        """AstrBot 启动完成即拉起 MCC/桥接，无需等待首次使用。"""
        try:
            await self._ensure_started()
        except Exception as exc:  # noqa: BLE001 - 启动失败不阻塞 AstrBot
            logger.error(f"MCC 自动启动失败: {type(exc).__name__}: {exc}")

    async def _ensure_started(self) -> None:
        """Start background work on first use (the plugin __init__ has no loop yet)."""
        if self._started:
            return
        self._started = True

        # 1) 外部 MCC 已经在跑：直接使用现有实例，同时准备托管能力。
        try:
            await self.bridge.probe(timeout=3.0)
            logger.info("检测到已在运行的 MCC 桥接，直接使用现有实例")
            self._external_mcc = True
            self._had_bridge_before = True
            await self.bridge.start()
            asyncio.create_task(self._adopt_or_prepare())
            return
        except Exception:
            pass

        # 2) WS 常驻重连：MCC 何时启动都能自动接上。
        await self.bridge.start()

        # 3) 手动托管模式（用户自己填了 MCC 路径）。
        if bool(self.config.get("manage_mcc_process")) and self.process_mgr.is_configured():
            await self._start_managed_process()
            return

        # 4) 全自动模式：下载 MCC、装桥接插件、启动并桥接。
        if bool(self.config.get("auto_setup_mcc", True)):
            asyncio.create_task(self._auto_setup_and_start())

    async def _adopt_or_prepare(self) -> None:
        """外部 MCC 场景下也备好托管能力：确保运行时就绪并接管进程管理。

        运行时缺失(尚未下载)时静默跳过——用户点「启动」或看门狗会走完整自动流程。
        """
        try:
            setup = self._make_setup()
            paths = await setup.ensure_ready()
        except Exception as exc:
            logger.debug(f"MCC 运行时延迟准备: {type(exc).__name__}: {exc}")
            return
        if not self.process_mgr.is_configured():
            self.process_mgr = MCCProcessManager(
                exe_path=paths["exe_path"],
                config_dir=paths["config_dir"],
                logger=logger,
            )
            self._wire_process_mgr(self.process_mgr)
            logger.info("MCC 托管能力已就绪（当前为外部实例，可通过控制台停止/重启）")

    async def _start_managed_process(self) -> dict:
        if self.process_mgr.is_running():
            return {"ok": True, "pid": self.process_mgr._process.pid if self.process_mgr._process else None}
        result = await self.process_mgr.start()
        if result.get("ok"):
            self._expect_mcc = True
            self._manual_disconnect = False  # 进程重新拉起后恢复自动连接
            logger.info(f"MCC 进程已由插件启动 (pid {result.get('pid')})")
            asyncio.create_task(self._kick_bridge_after_mcc_start())
        else:
            logger.warning(f"MCC 进程启动失败: {result.get('error')}")
        return result

    async def _kick_bridge_after_mcc_start(self) -> None:
        """MCC 启动后立即探活并让桥接 WS 马上连上（不等重试退避）。"""
        for _ in range(12):
            await asyncio.sleep(1.5)
            try:
                await self.bridge.probe(timeout=1.5)
                await self.bridge.reconnect_now()
                return
            except Exception:
                continue

    async def _auto_setup_and_start(self) -> None:
        # 并发保护：watchdog / WebUI / 首启可能同时触发，同一时间只跑一轮安装。
        if self._install_running():
            logger.info("MCC 自动安装已在进行中，忽略重复触发")
            return
        self._install_task = asyncio.current_task()
        setup = self._make_setup()
        setup.begin_install()
        try:
            await setup.download_release()
            paths = await setup.ensure_ready()
        except Exception as exc:
            setup.fail_install(f"{type(exc).__name__}: {exc}")
            logger.error(
                f"MCC 自动安装失败: {type(exc).__name__}: {exc}"
                "（请检查服务器能否访问 GitHub；或在插件配置里手动填写 MCC 路径并开启托管模式）"
            )
            return

        setup.mark_step("start", "active")
        self.process_mgr = MCCProcessManager(
            exe_path=paths["exe_path"],
            config_dir=paths["config_dir"],
            logger=logger,
        )
        self._wire_process_mgr(self.process_mgr)
        result = await self._start_managed_process()
        if result.get("ok"):
            setup.mark_step("start", "done", f"pid {result.get('pid') or '?'}")
            setup.complete_install("MCC 已就绪，等待桥接连接")
        else:
            setup.fail_install(str(result.get("error") or "MCC 进程启动失败"))
        asyncio.create_task(
            self._register_bridge_plugin(
                Path(paths["plugins_dir"]),
                Path(__file__).parent / "mcc_remote_bridge",
            )
        )

        server = self._server_connect_target()
        if self._should_auto_connect():
            asyncio.create_task(self._auto_connect_when_ready(server))

    async def _register_bridge_plugin(self, plugins_dir: Path, bundled_dir: Path) -> None:
        """让 MCC 官方安装器登记/刷新桥接插件。

        自动发现依赖安装器生成的 plugins.lock.toml；编译缓存按安装时记录的版本/sha
        命中，源码或版本更新后必须重装一次才会编译新版本。以附带包的版本号与 lock
        登记版本比对（MCC 安装器也以版本判断可否覆盖）。
        """
        lock = plugins_dir / "plugins.lock.toml"
        bundled_version = self._read_plugin_version(bundled_dir / "plugin.toml")
        lock_version = self._read_lock_version(lock)
        needs = not lock.exists() or (
            bundled_version and lock_version and bundled_version != lock_version
        )
        if not needs:
            return
        await asyncio.sleep(4)  # 等 MCC 命令系统就绪
        target = (plugins_dir / BRIDGE_PLUGIN_DIR).resolve()
        ok = self.process_mgr.send_command(f"/plugins install {target.as_posix()} yes")
        if ok:
            logger.info("已通过 MCC 安装器登记桥接插件（首次安装执行一次）")
        else:
            logger.warning("无法向 MCC 发送安装命令（进程未就绪或已退出）")

    @staticmethod
    def _read_plugin_version(manifest: Path) -> str:
        try:
            for line in manifest.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line.startswith("version"):
                    _, _, value = line.partition("=")
                    return value.strip().strip('"').strip("'")
        except OSError:
            pass
        return ""

    @staticmethod
    def _read_lock_version(lock: Path) -> str:
        try:
            text = lock.read_text(encoding="utf-8")
        except OSError:
            return ""
        match = re.search(r"\[\[plugins\]\].*?^version\s*=\s*\"([^\"]+)\"", text, re.M | re.S)
        return match.group(1) if match else ""

    async def _auto_connect_when_ready(self, server: str) -> None:
        """等桥接就绪后发起一次连接（会话级重试由看门狗的自动重连负责）。"""
        self._manual_disconnect = False  # 显式连接请求解除「手动断开」抑制
        for _ in range(120):
            try:
                await self.bridge.probe(timeout=2.0)
                break
            except Exception:
                await asyncio.sleep(1)
        else:
            logger.warning("MCC 桥接长时间未就绪，自动连接服务器已取消")
            return
        try:
            await self.bridge.connect(server)
            logger.info(f"MCC 已自动连接服务器: {server}")
        except BridgeError as exc:
            logger.warning(f"MCC 自动连接服务器失败: {self._version_ping_hint(str(exc))}")

    async def terminate(self):
        self._started = False
        if self._watchdog_task is not None:
            self._watchdog_task.cancel()
            self._watchdog_task = None
        if self._install_task is not None and not self._install_task.done():
            self._install_task.cancel()
            self._install_task = None
        await self.bridge.stop()
        # 关闭/重载插件时终止托管的 MCC 进程，避免后台孤儿进程。
        # （重载场景：新实例的看门狗会自动重新拉起 MCC 并恢复桥接/会话。）
        if self.process_mgr.is_configured() and self.process_mgr.is_running():
            try:
                await self.process_mgr.stop()
                logger.info("插件终止：托管的 MCC 进程已停止")
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"插件终止时停止 MCC 失败: {exc}")
        for queue in self._sse_queues:
            queue.put_nowait(None)
        self._sse_queues.clear()

    # ================================================================ event push

    async def _on_bridge_event(self, event: dict) -> None:
        """Forward selected bridge events to chat sessions and SSE viewers."""
        # SSE viewers see everything.
        payload = json.dumps(event, ensure_ascii=False, default=str)
        for queue in list(self._sse_queues):
            try:
                queue.put_nowait(payload)
            except asyncio.QueueFull:
                pass  # a slow viewer drops frames rather than blocking the pump

        etype = event.get("type")
        # 聊天关键词监控：命中即整条转发到推送会话（QQ 等）
        if etype == "chat":
            await self._check_chat_keywords(event)
        # 微软设备码授权成功：MCC 进入配置/游戏阶段即代表令牌已获取并缓存。
        if (
            etype == "client_status"
            and event.get("status") in ("Configuring", "Playing")
            and self.msa.get("state") == "pending"
        ):
            self.msa = {
                "state": "ok",
                "url": None,
                "code": None,
                "updated_at": time.time() * 1000,
            }
            logger.info("微软正版登录成功，认证令牌已由 MCC 缓存（下次启动免登录）")
            self._push_msa_success()

        umos = list(self.config.get("push_umos") or [])
        if not umos:
            return
        text: str | None = None
        if etype == "chat" and bool(self.config.get("push_chat")):
            sender = event.get("sender")
            text = f"💬 {f'{sender}: ' if sender else ''}{event.get('text') or ''}"
        elif etype == "death" and bool(self.config.get("push_death", True)):
            text = "💀 Minecraft 机器人死亡了，可用 /mc respawn 让它重生"
        elif etype == "respawned" and bool(self.config.get("push_death", True)):
            text = "✨ 机器人已重生"
        elif etype == "session_started" and bool(self.config.get("push_session", True)):
            text = f"🟢 Minecraft 机器人已进入服务器 ({event.get('username') or ''})"
        elif etype == "session_ended" and bool(self.config.get("push_session", True)):
            reason = event.get("reason")
            text = f"🔴 Minecraft 机器人离开了服务器 {f'（{reason}）' if reason else ''}"
        if not text:
            return
        text = text[:PUSH_MAX_CHARS]
        chain = MessageChain().message(text)
        for umo in umos:
            try:
                await self.context.send_message(umo, chain)
            except Exception as exc:  # noqa: BLE001 - one dead session must not block others
                logger.warning("push to %s failed: %s", umo, exc)

    async def _check_chat_keywords(self, event: dict) -> None:
        """聊天关键词监控：命中则把整条聊天转发到推送会话，并在 WebUI 事件流标记。

        - 机器人自己的发言不参与匹配（转发自己说的话没有意义，也避免触发循环）
        - 关键词命中推送独立于 push_chat 开关：开了监控就推，关掉 push_chat 不影响
        - 未绑定推送会话时只记录日志与 WebUI 事件，不推送
        """
        store = self.keyword_store
        if not store.enabled or not store.keywords:
            return
        sender = str(event.get("sender") or "").strip()
        text = str(event.get("text") or "")
        if not text:
            return
        own_name = str(self.config.get("mc_username") or "AstrBot").strip()
        if sender and own_name and sender.casefold() == own_name.casefold():
            return
        keyword = match_keyword(text, store.keywords)
        if keyword is None:
            return

        # WebUI 事件流同步显示命中（SSE）
        hit_event = {
            "type": "keyword_hit",
            "ts": event.get("ts") or time.time() * 1000,
            "keyword": keyword,
            "sender": sender,
            "text": text,
        }
        payload = json.dumps(hit_event, ensure_ascii=False, default=str)
        for queue in list(self._sse_queues):
            try:
                queue.put_nowait(payload)
            except asyncio.QueueFull:
                pass

        umos = list(self.config.get("push_umos") or [])
        if not umos:
            logger.info(f"聊天关键词「{keyword}」命中（未配置推送会话，仅记录）: {sender}: {text[:100]}")
            return
        push_text = f"🔑 关键词「{keyword}」命中 {f'{sender}：' if sender else ''}{text}"[:PUSH_MAX_CHARS]
        chain = MessageChain().message(push_text)
        for umo in umos:
            try:
                await self.context.send_message(umo, chain)
                logger.info(f"聊天关键词「{keyword}」命中，已推送到会话 {umo}: {sender}: {text[:80]}")
            except Exception as exc:  # noqa: BLE001 - 单个会话失败不影响其他
                logger.warning(f"关键词推送会话 {umo} 失败: {exc}")

    def _is_admin(self, event: AstrMessageEvent) -> bool:
        if event.is_admin():
            return True
        extra = {str(u).strip() for u in (self.config.get("extra_admins") or [])}
        return str(event.get_sender_id()).strip() in extra

    def _bind_push_session(self, umo: str, remove: bool = False) -> list[str]:
        umos = list(self.config.get("push_umos") or [])
        if remove:
            umos = [u for u in umos if u != umo]
        elif umo not in umos:
            umos.append(umo)
        self.config["push_umos"] = umos
        self.config.save_config()
        return umos

    @staticmethod
    def _err(event: AstrMessageEvent, message: str):
        return event.plain_result(f"❌ {message}")

    async def _bridge_call(self, coro):
        """Await a bridge call and translate BridgeError into a friendly message."""
        await self._ensure_started()
        try:
            return await coro, None
        except BridgeError as exc:
            return None, str(exc)

    # ================================================================ commands

    @filter.command_group("mc")
    def mc(self):
        """Minecraft 机器人控制指令组"""

    @mc.command("status")
    async def mc_status(self, event: AstrMessageEvent):
        """查看机器人当前状态"""
        result, err = await self._bridge_call(self.bridge.full_status())
        if err:
            yield event.plain_result(f"❌ {err}（MCC 未运行？）")
            return
        status = result or {}
        yield event.plain_result(self.bridge.summarize_status(status))

    @mc.command("say")
    async def mc_say(self, event: AstrMessageEvent, message: GreedyStr):
        """让机器人在游戏里说话：/mc say 大家好"""
        result, err = await self._bridge_call(self.bridge.send_chat(message))
        if err:
            yield event.plain_result(f"❌ {err}")
            return
        yield event.plain_result(f"💬 已在游戏内发言：{message}")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @mc.command("cmd")
    async def mc_cmd(self, event: AstrMessageEvent, command: GreedyStr):
        """以机器人身份执行服务器命令：/mc cmd list"""
        command = command.strip()
        if not command:
            yield event.plain_result("用法：/mc cmd <命令>")
            return
        result, err = await self._bridge_call(self.bridge.send_command(command))
        if err:
            yield event.plain_result(f"❌ {err}")
            return
        yield event.plain_result(f"⌘ 已执行 /{command.lstrip('/')}（结果看游戏内聊天 /mc log）")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @mc.command("connect")
    async def mc_connect(self, event: AstrMessageEvent, server: str = ""):
        """连接服务器：/mc connect [服务器名或host:port]，留空用/reco重连"""
        server = server.strip()
        # 与配置地址一致时套用版本直连目标，让「MC 版本」配置对手动连接生效
        if server and server == str(self.config.get("mc_server_address") or "").strip():
            server = self._server_connect_target()
        self._manual_disconnect = False
        result, err = await self._bridge_call(self.bridge.connect(server))
        if err:
            yield event.plain_result(f"❌ {self._version_ping_hint(err)}")
            return
        msg = result.get("message") or f"已发起连接 {server or '(上次服务器)'}"
        yield event.plain_result(f"🔌 {self._version_ping_hint(msg)}")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @mc.command("disconnect")
    async def mc_disconnect(self, event: AstrMessageEvent):
        """断开服务器连接"""
        _, err = await self._bridge_call(self.bridge.disconnect())
        if err:
            yield event.plain_result(f"❌ {err}")
            return
        self._manual_disconnect = True
        yield event.plain_result("🔌 已断开连接（自动重连已暂停，/mc connect 可恢复）")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @mc.command("host")
    async def mc_host(self, event: AstrMessageEvent, user_input: GreedyStr):
        """执行 MCC 本体命令（connect/reco/health/look 等）：/mc host <命令>"""
        result, err = await self._bridge_call(self.bridge.host_command(user_input))
        if err:
            yield event.plain_result(f"❌ {err}")
            return
        parts = [f"action={result.get('action')}"]
        if result.get("status"):
            parts.append(f"status={result['status']}")
        if result.get("message"):
            parts.append(str(result["message"])[:800])
        yield event.plain_result(" | ".join(parts))

    @mc.command("players")
    async def mc_players(self, event: AstrMessageEvent):
        """查看在线玩家"""
        result, err = await self._bridge_call(self.bridge.full_status())
        if err:
            yield event.plain_result(f"❌ {err}")
            return
        players = (result or {}).get("players") or []
        if not players:
            yield event.plain_result("未连接或没有在线玩家")
            return
        lines = [f"在线玩家 {len(players)}："]
        for player in players[:50]:
            name = player.get("name") or "?"
            latency = player.get("latency")
            gamemode = player.get("gamemode") or ""
            lines.append(f"· {name}（{gamemode}{'，' + str(latency) + 'ms' if latency is not None else ''}）")
        yield event.plain_result("\n".join(lines)[:PUSH_MAX_CHARS])

    @mc.command("pos")
    async def mc_pos(self, event: AstrMessageEvent):
        """查看机器人位置"""
        result, err = await self._bridge_call(self.bridge.full_status())
        if err:
            yield event.plain_result(f"❌ {err}")
            return
        self_info = (result or {}).get("self") or {}
        if not self_info:
            yield event.plain_result("未连接服务器")
            return
        pos = self_info.get("position") or {}
        yield event.plain_result(
            f"📍 {pos.get('x')}, {pos.get('y')}, {pos.get('z')} | "
            f"{self_info.get('dimension') or '?'} | {self_info.get('gamemode') or '?'} | "
            f"朝向 yaw={self_info.get('yaw')} pitch={self_info.get('pitch')}"
        )

    @mc.command("inv")
    async def mc_inv(self, event: AstrMessageEvent):
        """查看机器人背包"""
        result, err = await self._bridge_call(self.bridge.inventory())
        if err:
            yield event.plain_result(f"❌ {err}")
            return
        inv = result or {}
        slots = inv.get("slots") or []
        items = [s for s in slots if s and s.get("item")]
        if not items:
            yield event.plain_result("背包是空的（或未连接）")
            return
        held = inv.get("held_slot")
        lines = [f"背包物品 {len(items)} 种（手持栏位 {held}）："]
        for slot in items[:40]:
            name = slot.get("name") or slot.get("item")
            count = slot.get("count") or 1
            marker = "✋" if slot.get("slot") == held else "·"
            damage = ""
            if slot.get("max_damage") and slot.get("damage"):
                damage = f"（耐久 {slot['max_damage'] - slot['damage']}/{slot['max_damage']}）"
            lines.append(f"{marker} {name} x{count}{damage}")
        yield event.plain_result("\n".join(lines)[:PUSH_MAX_CHARS])

    @mc.command("log")
    async def mc_log(self, event: AstrMessageEvent, limit: int = 15):
        """查看最近的游戏聊天：/mc log [条数]"""
        limit = max(1, min(limit, 100))
        result, err = await self._bridge_call(self.bridge.chatlog(limit))
        if err:
            yield event.plain_result(f"❌ {err}")
            return
        lines = result or []
        if not lines:
            yield event.plain_result("暂无聊天记录")
            return
        out = []
        for line in lines:
            sender = line.get("sender")
            out.append(f"{f'{sender}: ' if sender else ''}{line.get('text') or ''}")
        yield event.plain_result(("\n".join(out))[:PUSH_MAX_CHARS])

    @mc.command("bind")
    async def mc_bind(self, event: AstrMessageEvent):
        """把当前会话加入游戏事件推送"""
        umos = self._bind_push_session(event.unified_msg_origin)
        yield event.plain_result(f"✅ 已订阅推送（共 {len(umos)} 个会话）")

    @mc.command("unbind")
    async def mc_unbind(self, event: AstrMessageEvent):
        """把当前会话移出游戏事件推送"""
        umos = self._bind_push_session(event.unified_msg_origin, remove=True)
        yield event.plain_result(f"✅ 已退订推送（剩余 {len(umos)} 个会话）")

    @mc.command("keywords")
    async def mc_keywords(self, event: AstrMessageEvent):
        """查看聊天关键词监控配置"""
        snap = self.keyword_store.snapshot()
        if not snap["keywords"]:
            yield event.plain_result(
                "未设置关键词。管理员可 /mc kwadd <关键词> 添加，或在 WebUI「关键词监控」卡设置；"
                "命中后整条聊天会推送到订阅会话（/mc bind）。"
            )
            return
        umos = list(self.config.get("push_umos") or [])
        lines = [
            f"关键词监控{'开启' if snap['enabled'] else '已暂停'}，共 {len(snap['keywords'])} 个：",
            "· " + "\n· ".join(snap["keywords"][:50]),
            f"推送目标 {len(umos)} 个会话（/mc bind 绑定当前会话）",
        ]
        yield event.plain_result("\n".join(lines)[:PUSH_MAX_CHARS])

    @filter.permission_type(filter.PermissionType.ADMIN)
    @mc.command("kwadd")
    async def mc_kwadd(self, event: AstrMessageEvent, keyword: GreedyStr):
        """添加聊天监控关键词：/mc kwadd 收菜"""
        cleaned = keyword.strip()
        if not cleaned:
            yield event.plain_result("用法：/mc kwadd <关键词>")
            return
        if self.keyword_store.add(cleaned):
            yield event.plain_result(
                f"✅ 已添加关键词「{cleaned}」（共 {len(self.keyword_store.keywords)} 个），"
                "命中后整条聊天推送到订阅会话"
            )
        else:
            yield event.plain_result("该关键词已存在")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @mc.command("kwdel")
    async def mc_kwdel(self, event: AstrMessageEvent, keyword: GreedyStr):
        """删除聊天监控关键词：/mc kwdel 收菜"""
        cleaned = keyword.strip()
        if self.keyword_store.remove(cleaned):
            yield event.plain_result(f"✅ 已删除关键词「{cleaned}」（剩 {len(self.keyword_store.keywords)} 个）")
        else:
            yield event.plain_result("未找到该关键词")

    @mc.command("goto")
    async def mc_goto(self, event: AstrMessageEvent, x: float, y: float, z: float, range_: int = 0):
        """寻路走到坐标：/mc goto x y z [允许偏差]"""
        result, err = await self._bridge_call(self.bridge.game_action("nav", x=x, y=y, z=z, range=range_))
        if err:
            yield event.plain_result(f"❌ {err}")
            return
        yield event.plain_result(f"🚶 正在寻路到 {x}, {y}, {z}")

    @mc.command("look")
    async def mc_look(self, event: AstrMessageEvent, x: float, y: float, z: float):
        """看向坐标：/mc look x y z"""
        result, err = await self._bridge_call(self.bridge.game_action("look", x=x, y=y, z=z))
        if err:
            yield event.plain_result(f"❌ {err}")
            return
        yield event.plain_result(f"👀 已看向 {x}, {y}, {z}")

    @mc.command("dig")
    async def mc_dig(self, event: AstrMessageEvent, x: int, y: int, z: int):
        """挖掘指定坐标方块：/mc dig x y z"""
        result, err = await self._bridge_call(self.bridge.game_action("dig", x=x, y=y, z=z))
        if err:
            yield event.plain_result(f"❌ {err}")
            return
        yield event.plain_result("⛏️ 挖掘完成（或已尝试）")

    @mc.command("attack")
    async def mc_attack(self, event: AstrMessageEvent, radius: float = 4.0):
        """攻击附近生物：/mc attack [半径]"""
        result, err = await self._bridge_call(self.bridge.game_action("attack", radius=radius))
        if err:
            yield event.plain_result(f"❌ {err}")
            return
        yield event.plain_result("⚔️ 已攻击附近目标")

    @mc.command("respawn")
    async def mc_respawn(self, event: AstrMessageEvent):
        """让死亡机器人重生"""
        result, err = await self._bridge_call(self.bridge.game_action("respawn"))
        if err:
            yield event.plain_result(f"❌ {err}")
            return
        yield event.plain_result("✨ 已请求重生")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @mc.command("start")
    async def mc_start(self, event: AstrMessageEvent):
        """启动 MCC 进程（需在配置里开启托管）"""
        if not self.process_mgr.is_configured():
            yield event.plain_result("❌ 未配置 MCC 路径，请在插件配置页填写「托管 MCC 进程」相关项")
            return
        result = await self.process_mgr.start()
        if result.get("ok"):
            yield event.plain_result(f"✅ MCC 已启动（pid {result.get('pid')}）")
        else:
            yield event.plain_result(f"❌ {result.get('error')}")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @mc.command("stop")
    async def mc_stop(self, event: AstrMessageEvent):
        """停止 MCC 进程（需在配置里开启托管）"""
        self._expect_mcc = False
        result = await self.process_mgr.stop()
        if result.get("ok"):
            yield event.plain_result("✅ MCC 已停止")
        else:
            yield event.plain_result(f"❌ {result.get('error')}")

    @mc.command("bridge")
    async def mc_bridge(self, event: AstrMessageEvent):
        """查看与 MCC 桥接的连接诊断"""
        await self._ensure_started()
        health = None
        err = None
        try:
            health = await self.bridge.health()
        except BridgeError as exc:
            err = str(exc)
        lines = [
            f"桥接: {'✅ 已连接' if err is None else '❌ ' + err}",
            f"WebSocket: {'✅' if self.bridge.ws_connected else '❌ 未连接'}",
            f"MCC进程: {'运行中' if self.process_mgr.is_running() else '未由本插件运行'}（托管{'开' if bool(self.config.get('manage_mcc_process')) else '关'}）",
        ]
        if health:
            lines.append(f"bridge版本: {health.get('version')} | MCC状态: {health.get('client_status')}")
        yield event.plain_result("\n".join(lines))

    # ================================================================ llm tools

    @filter.llm_tool(name="mc_get_status")
    async def tool_mc_status(self, event: AstrMessageEvent) -> str:
        """获取Minecraft机器人的状态：是否在线、所在服务器、血量饥饿、位置坐标、在线玩家等。"""
        try:
            status = await self.bridge.full_status()
            return self.bridge.summarize_status(status)
        except BridgeError as exc:
            return f"查询失败: {exc}"

    @filter.llm_tool(name="mc_send_chat")
    async def tool_mc_chat(self, event: AstrMessageEvent, message: str) -> str:
        """让Minecraft机器人在游戏内聊天发言。

        Args:
            message(string): 要在游戏内说的话
        """
        try:
            await self.bridge.send_chat(message)
            return f"已在游戏内发言: {message}"
        except BridgeError as exc:
            return f"发言失败: {exc}"

    @filter.llm_tool(name="mc_run_server_command")
    async def tool_mc_command(self, event: AstrMessageEvent, command: str) -> str:
        """以Minecraft机器人身份执行一条服务器命令(不带斜杠)。

        Args:
            command(string): 服务器命令，例如 list、say hello、spawn
        """
        try:
            await self.bridge.send_command(command)
            return f"已执行命令: /{command.lstrip('/')}"
        except BridgeError as exc:
            return f"执行失败: {exc}"

    @filter.llm_tool(name="mc_navigate")
    async def tool_mc_navigate(self, event: AstrMessageEvent, x: float, y: float, z: float) -> str:
        """让Minecraft机器人寻路走到指定坐标。

        Args:
            x(number): 目标X坐标
            y(number): 目标Y坐标
            z(number): 目标Z坐标
        """
        try:
            await self.bridge.game_action("nav", x=x, y=y, z=z, range=1)
            return f"正在寻路到 {x}, {y}, {z}"
        except BridgeError as exc:
            return f"寻路失败: {exc}"

    @filter.llm_tool(name="mc_look_at")
    async def tool_mc_look(self, event: AstrMessageEvent, x: float, y: float, z: float) -> str:
        """让Minecraft机器人转头看向指定坐标。

        Args:
            x(number): 目标X坐标
            y(number): 目标Y坐标
            z(number): 目标Z坐标
        """
        try:
            await self.bridge.game_action("look", x=x, y=y, z=z)
            return f"已看向 {x}, {y}, {z}"
        except BridgeError as exc:
            return f"失败: {exc}"

    @filter.llm_tool(name="mc_recent_chat")
    async def tool_mc_recent_chat(self, event: AstrMessageEvent) -> str:
        """获取Minecraft服务器最近的游戏内聊天记录。"""
        try:
            lines = await self.bridge.chatlog(20)
            if not lines:
                return "暂无聊天记录"
            out = []
            for line in lines:
                sender = line.get("sender")
                out.append(f"{f'{sender}: ' if sender else ''}{line.get('text') or ''}")
            return "\n".join(out)[:1500]
        except BridgeError as exc:
            return f"查询失败: {exc}"

    @filter.llm_tool(name="mc_nearby_entities")
    async def tool_mc_entities(self, event: AstrMessageEvent) -> str:
        """获取Minecraft机器人周围的环境信息：位置、维度、血量、附近的玩家名单。"""
        try:
            status = await self.bridge.full_status()
            self_info = status.get("self") or {}
            players = status.get("players") or []
            pos = self_info.get("position") or {}
            return (
                f"位置 {pos.get('x')},{pos.get('y')},{pos.get('z')}，"
                f"维度 {self_info.get('dimension')}，血量 {self_info.get('health')}/20，"
                f"饥饿 {self_info.get('food')}/20，附近玩家 {[p.get('name') for p in players]}"
            )
        except BridgeError as exc:
            return f"查询失败: {exc}"

    # ================================================================ web api

    def _register_web_apis(self) -> None:
        prefix = f"/{PLUGIN_NAME}"
        register = self.context.register_web_api

        register(f"{prefix}/status", self.api_status, ["GET"], "机器人状态快照")
        register(f"{prefix}/inventory", self.api_inventory, ["GET"], "背包")
        register(f"{prefix}/chatlog", self.api_chatlog, ["GET"], "最近聊天")
        register(f"{prefix}/events", self.api_events, ["GET"], "事件 SSE 流")
        register(f"{prefix}/chat", self.api_chat, ["POST"], "发送游戏聊天")
        register(f"{prefix}/command", self.api_command, ["POST"], "执行服务器命令")
        register(f"{prefix}/host", self.api_host, ["POST"], "执行 MCC 本体命令")
        register(f"{prefix}/connect", self.api_connect, ["POST"], "连接服务器")
        register(f"{prefix}/disconnect", self.api_disconnect, ["POST"], "断开连接")
        register(f"{prefix}/action", self.api_action, ["POST"], "游戏动作(look/move/nav/...)")
        register(f"{prefix}/process", self.api_process, ["POST"], "MCC 进程控制")
        register(f"{prefix}/process_logs", self.api_process_logs, ["GET"], "MCC 进程日志")
        register(f"{prefix}/setup", self.api_setup, ["GET"], "MCC 自动安装进度")
        register(f"{prefix}/push_sessions", self.api_push_sessions, ["GET"], "推送会话列表")
        register(f"{prefix}/keywords", self.api_keywords, ["GET"], "聊天关键词监控配置")
        register(f"{prefix}/keywords", self.api_keywords_post, ["POST"], "增删聊天关键词/开关")
        register(f"{prefix}/msa", self.api_msa, ["GET"], "微软正版登录状态")
        register(f"{prefix}/account", self.api_account, ["POST"], "设置登录方式并重启 MCC")
        register(f"{prefix}/msa_logout", self.api_msa_logout, ["POST"], "清除正版令牌缓存并重新授权")

    async def api_status(self):
        await self._ensure_started()
        try:
            status = await self.bridge.full_status()
        except BridgeError as exc:
            status = {
                "connected": False,
                "client_status": "BridgeUnreachable",
                "error": str(exc),
            }
        owned_running = self.process_mgr.is_running()
        external = False
        if not owned_running:
            try:
                await self.bridge.probe(timeout=2.0)
                external = True
                self._external_mcc = True
            except Exception:
                external = False
        return json_response(
            {
                "status": status,
                "ws": self.bridge.ws_connected,
                "process": {
                    "managed": (
                        bool(self.config.get("auto_setup_mcc", True))
                        or bool(self.config.get("manage_mcc_process"))
                        or self.process_mgr.is_configured()
                    ),
                    "running": owned_running,
                    "external": external,
                    "started_at": self.process_mgr.started_at,
                },
                "push_sessions": list(self.config.get("push_umos") or []),
                "manual_disconnected": self._manual_disconnect,
            }
        )

    async def api_inventory(self):
        try:
            return json_response(await self.bridge.inventory())
        except BridgeError as exc:
            return error_response(str(exc), status_code=502)

    async def api_chatlog(self):
        limit = request.query.get("limit", 50, type=int)
        return json_response({"lines": self.bridge.cached_chat(limit)})

    async def api_events(self):
        queue: asyncio.Queue = asyncio.Queue(maxsize=200)
        self._sse_queues.add(queue)

        async def stream():
            try:
                yield 'data: {"type": "hello"}\n\n'
                while True:
                    item = await queue.get()
                    if item is None:
                        break
                    yield f"data: {item}\n\n"
            finally:
                self._sse_queues.discard(queue)

        return stream_response(stream())

    async def api_chat(self):
        payload = await request.json(default={})
        message = str(payload.get("message") or "").strip()
        if not message:
            return error_response("message is required", status_code=400)
        try:
            await self.bridge.send_chat(message)
            return json_response({"ok": True})
        except BridgeError as exc:
            return error_response(str(exc), status_code=502)

    async def api_command(self):
        payload = await request.json(default={})
        command = str(payload.get("command") or "").strip()
        if not command:
            return error_response("command is required", status_code=400)
        try:
            data = await self.bridge.send_command(command)
            return json_response({"ok": True, "result": data})
        except BridgeError as exc:
            return error_response(str(exc), status_code=502)

    async def api_host(self):
        payload = await request.json(default={})
        user_input = str(payload.get("input") or "").strip()
        if not user_input:
            return error_response("input is required", status_code=400)
        try:
            data = await self.bridge.host_command(user_input)
            return json_response({"ok": True, "result": data})
        except BridgeError as exc:
            return error_response(str(exc), status_code=502)

    async def api_connect(self):
        payload = await request.json(default={})
        server = str(payload.get("server") or "").strip()
        # 手输目标与配置的服务器地址一致时，套用版本直连目标（servers.toml 条目），
        # 让「MC 版本」配置对手动连接同样生效
        if server and server == str(self.config.get("mc_server_address") or "").strip():
            server = self._server_connect_target()
        self._manual_disconnect = False
        try:
            data = await self.bridge.connect(server)
            result = data or {}
            message = result.get("message")
            if message:
                result["message"] = self._version_ping_hint(str(message))
            return json_response({"ok": True, "result": data})
        except BridgeError as exc:
            return error_response(self._version_ping_hint(str(exc)), status_code=502)

    async def api_disconnect(self):
        try:
            await self.bridge.disconnect()
            self._manual_disconnect = True
            return json_response({"ok": True, "manual_disconnected": True})
        except BridgeError as exc:
            return error_response(str(exc), status_code=502)

    async def api_action(self):
        payload = await request.json(default={})
        action = str(payload.get("action") or "").strip()
        params = payload.get("params") or {}
        if action not in ACTION_SPECS:
            return error_response(f"unknown action: {action}", status_code=400)
        if not isinstance(params, dict):
            return error_response("params must be an object", status_code=400)
        try:
            data = await self.bridge.game_action(action, **params)
            return json_response({"ok": True, "result": data})
        except BridgeError as exc:
            return error_response(str(exc), status_code=502)

    async def api_process(self):
        """MCC 进程控制。对外部实例(非本插件启动)通过桥接 /exit 优雅退出。"""
        payload = await request.json(default={})
        action = str(payload.get("action") or "").strip()
        owned_running = self.process_mgr.is_running()
        external_alive = False
        if not owned_running:
            try:
                await self.bridge.probe(timeout=2.0)
                external_alive = True
            except Exception:
                external_alive = False

        if action == "start":
            if owned_running:
                return json_response({"ok": False, "error": "MCC 已在运行"})
            if external_alive:
                return json_response({"ok": False, "error": "MCC 已在运行（外部实例）"})
            if self._install_running():
                return json_response({"ok": True, "pid": None, "message": "MCC 安装进行中，请查看「MCC 安装进度」卡片"})
            if not self.process_mgr.is_configured() and bool(self.config.get("auto_setup_mcc", True)):
                asyncio.create_task(self._auto_setup_and_start())
                return json_response({"ok": True, "pid": None, "message": "正在自动下载并启动 MCC（可在「MCC 安装进度」卡查看进展）"})
            result = await self.process_mgr.start()
            if result.get("ok"):
                self._expect_mcc = True
            return json_response(result)
        if action == "stop":
            if owned_running:
                self._expect_mcc = False
                result = await self.process_mgr.stop()
                return json_response(result)
            if external_alive:
                self._expect_mcc = False
                # 外部实例同样按 PID 强杀，保证任何状态下（含认证等待）都能停止。
                try:
                    health = await self.bridge.probe(timeout=2.0)
                    pid = (health or {}).get("pid")
                    if pid:
                        _kill_pid(int(pid))
                        return json_response({"ok": True, "message": f"已终止外部 MCC 进程 (pid {pid})"})
                except Exception:
                    pass
                try:
                    await self.bridge.host_command("/exit")
                    return json_response({"ok": True, "message": "已向外部 MCC 发送退出命令"})
                except BridgeError as exc:
                    return error_response(str(exc), status_code=502)
            return json_response({"ok": False, "error": "MCC 未在运行"})
        if action == "restart":
            if owned_running:
                await self.process_mgr.stop()
                self._expect_mcc = True
                result = await self.process_mgr.start()
                if result.get("ok"):
                    self._manual_disconnect = False  # 进程重新拉起后恢复自动连接
                    asyncio.create_task(self._kick_bridge_after_mcc_start())
                return json_response(result)
            if external_alive:
                try:
                    await self.bridge.host_command("/exit")
                except BridgeError as exc:
                    return error_response(str(exc), status_code=502)
                await asyncio.sleep(4)
                if not self.process_mgr.is_configured() and bool(self.config.get("auto_setup_mcc", True)):
                    asyncio.create_task(self._auto_setup_and_start())
                    return json_response({"ok": True, "pid": None, "message": "外部 MCC 已退出，正在自动下载并启动"})
                result = await self.process_mgr.start()
                if result.get("ok"):
                    self._manual_disconnect = False  # 进程重新拉起后恢复自动连接
                    asyncio.create_task(self._kick_bridge_after_mcc_start())
                return json_response(result)
            return json_response({"ok": False, "error": "MCC 未在运行，可直接点启动"})
        return error_response("action must be start|stop|restart", status_code=400)

    async def api_process_logs(self):
        limit = request.query.get("limit", 80, type=int)
        return json_response({"lines": self.process_mgr.recent_logs(limit)})

    async def api_setup(self):
        """MCC 自动安装进度（步骤列表 + 下载/解压字节进度 + 错误信息）。"""
        progress = self._setup.progress if self._setup is not None else None
        return json_response({"setup": progress, "installing": self._install_running()})

    async def api_push_sessions(self):
        return json_response({"sessions": list(self.config.get("push_umos") or [])})

    async def api_keywords(self):
        return json_response(self.keyword_store.snapshot())

    async def api_keywords_post(self):
        payload = await request.json(default={})
        action = str(payload.get("action") or "").strip()
        if action == "set_enabled":
            self.keyword_store.set_enabled(bool(payload.get("enabled")))
        elif action == "add":
            keyword = str(payload.get("keyword") or "")
            if not keyword.strip():
                return error_response("keyword is required", status_code=400)
            if not self.keyword_store.add(keyword):
                return json_response({"ok": False, "error": "关键词已存在或为空"})
        elif action == "remove":
            keyword = str(payload.get("keyword") or "")
            if not self.keyword_store.remove(keyword):
                return json_response({"ok": False, "error": "关键词不存在"})
        else:
            return error_response("action must be set_enabled|add|remove", status_code=400)
        logger.info(f"聊天关键词监控已更新: {self.keyword_store.snapshot()}")
        return json_response({"ok": True, **self.keyword_store.snapshot()})

    async def api_msa(self):
        return json_response(
            {
                "msa": self.msa,
                "account_kind": str(self.config.get("account_kind") or "offline"),
                "username": str(self.config.get("mc_username") or "AstrBot"),
                "client_status": (self.bridge.cached_status() or {}).get("client_status"),
                "server": str(self.config.get("mc_server_address") or "").strip(),
                "auto_connect": self._should_auto_connect(),
            }
        )

    async def api_msa_logout(self):
        """清除 MCC 登录令牌缓存并重启 MCC，强制重新走设备码授权。"""
        self.msa = {"state": "idle", "url": None, "code": None, "updated_at": None}
        self._msa_pushed_code = None
        self._msa_success_pushed = False
        cleared = False
        try:
            cleared = self._make_setup().clear_mcc_auth_cache()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"清除令牌缓存失败: {exc}")
        restarted = False
        if self.process_mgr.is_configured() and self.process_mgr.is_running():
            await self.process_mgr.restart()
            restarted = True
            if self._should_auto_connect():
                server = self._server_connect_target()
                if server:
                    asyncio.create_task(self._auto_connect_when_ready(server))
        return json_response(
            {
                "ok": True,
                "cleared": cleared,
                "restarted": restarted,
                "message": "令牌缓存已清除，重新连接后将弹出新的设备码" if cleared else "未找到令牌缓存",
            }
        )

    async def api_account(self):
        payload = await request.json(default={})
        kind = str(payload.get("kind") or "").strip()
        username = str(payload.get("username") or "").strip()
        if kind not in ("offline", "microsoft"):
            return error_response("kind must be offline|microsoft", status_code=400)
        if not username:
            return error_response("username is required", status_code=400)

        self.config["account_kind"] = kind
        self.config["mc_username"] = username
        self.config.save_config()

        # 重新生成 accounts.toml 并重启 MCC 以应用新登录方式。
        setup = self._make_setup()
        setup.write_account_config()
        self.msa = {"state": "idle", "url": None, "code": None, "updated_at": None}
        self._msa_pushed_code = None
        self._msa_success_pushed = False

        restarted = False
        message = None
        owned_running = self.process_mgr.is_running()
        if owned_running:
            await self.process_mgr.restart()
            restarted = True
            asyncio.create_task(self._kick_bridge_after_mcc_start())
        else:
            # MCC 未在运行：自动模式下直接拉起（含首次下载场景）。
            if bool(self.config.get("auto_setup_mcc", True)) or self.process_mgr.is_configured():
                asyncio.create_task(self._auto_setup_and_start())
                message = "正在启动 MCC 以应用新登录方式"
            else:
                message = "MCC 未由插件托管，重启 MCC 后生效"
        # 微软正版：应用后立即发起一次连接以弹出设备码（不依赖 auto_connect 配置）。
        if kind == "microsoft" or self._should_auto_connect():
            server = self._server_connect_target()
            if server:
                asyncio.create_task(self._auto_connect_when_ready(server))
        return json_response({"ok": True, "kind": kind, "username": username, "restarted": restarted, "message": message})
