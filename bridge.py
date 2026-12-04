"""MCC bridge client.

Talks to the ``mcc-remote-bridge`` DMCBK plugin inside Minecraft Console Client 2.0:

* REST for request/response calls (status, chat, commands, movement, ...).
* A WebSocket for pushed events (chat lines, deaths, session changes, periodic status).

The client keeps the latest status snapshot and a bounded chat/event history so the
plugin and the WebUI view can render instantly without waiting for a fresh request.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import traceback
from collections import deque
from typing import Any, Awaitable, Callable

import aiohttp

logger = logging.getLogger("astrbot.plugin.mcc_bot.bridge")


class BridgeError(RuntimeError):
    """The bridge answered with an error or could not be reached."""


class MCCBridge:
    """Async client for the mcc-remote-bridge HTTP + WebSocket surface."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 8765,
        token: str = "",
        request_timeout: float = 30.0,
        history_size: int = 300,
        logger: Any = None,
    ) -> None:
        # The host framework supplies its own logger (AstrBot's is loguru-based);
        # stdlib logging is only a fallback for standalone testing.
        self.log = logger if logger is not None else logging.getLogger("astrbot.plugin.mcc_bot.bridge")
        self.base_url = f"http://{host}:{port}"
        self.token = token
        self.request_timeout = request_timeout

        self.status: dict[str, Any] = {}
        self.chat_history: deque[dict[str, Any]] = deque(maxlen=history_size)
        self.event_history: deque[dict[str, Any]] = deque(maxlen=history_size)
        self.ws_connected: bool = False

        self._session: aiohttp.ClientSession | None = None
        self._ws_task: asyncio.Task | None = None
        self._closing = False
        self._listeners: list[Callable[[dict[str, Any]], Awaitable[None]]] = []

    # ------------------------------------------------------------- lifecycle

    async def start(self) -> None:
        if self._ws_task is None and not self._closing:
            self._ws_task = asyncio.create_task(self._ws_loop(), name="mcc-bridge-ws")

    async def stop(self) -> None:
        self._closing = True
        task, self._ws_task = self._ws_task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001 - shutdown path
                pass
        if self._session is not None:
            await self._session.close()
            self._session = None
        self.ws_connected = False

    async def reconnect_now(self) -> None:
        """立刻重连 WebSocket（MCC 刚启动时调用，不等重试退避）。"""
        if self._closing:
            return
        task, self._ws_task = self._ws_task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        await self.start()

    def on_event(self, listener: Callable[[dict[str, Any]], Awaitable[None]]) -> None:
        """Register an async callback invoked for every pushed event."""
        self._listeners.append(listener)

    # ------------------------------------------------------------- REST

    def _headers(self) -> dict[str, str]:
        return {"X-Bridge-Token": self.token} if self.token else {}

    async def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=self.request_timeout)
            self._session = aiohttp.ClientSession(timeout=timeout)
        return self._session

    async def probe(self, timeout: float = 3.0) -> dict[str, Any]:
        """Short-timeout health check used before auto-starting MCC."""
        session = await self._ensure_session()
        async with session.get(
            f"{self.base_url}/health",
            headers=self._headers(),
            timeout=aiohttp.ClientTimeout(total=timeout),
        ) as resp:
            return await resp.json(content_type=None)

    async def get(self, path: str, **params: Any) -> dict[str, Any]:
        session = await self._ensure_session()
        try:
            async with session.get(
                f"{self.base_url}{path}", params={k: v for k, v in params.items() if v is not None}, headers=self._headers()
            ) as resp:
                data = await resp.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            raise BridgeError(f"无法连接 MCC 桥接 ({self.base_url}): {exc}") from exc
        if isinstance(data, dict) and data.get("ok") is False:
            raise BridgeError(str(data.get("error") or "bridge error"))
        return data if isinstance(data, dict) else {}

    async def post(self, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        session = await self._ensure_session()
        try:
            async with session.post(
                f"{self.base_url}{path}", json=payload or {}, headers=self._headers()
            ) as resp:
                data = await resp.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            raise BridgeError(f"无法连接 MCC 桥接 ({self.base_url}): {exc}") from exc
        if isinstance(data, dict) and data.get("ok") is False:
            raise BridgeError(str(data.get("error") or "bridge error"))
        return data if isinstance(data, dict) else {}

    # ------------------------------------------------------------- game calls

    async def health(self) -> dict[str, Any]:
        return await self.get("/health")

    async def full_status(self) -> dict[str, Any]:
        return await self.get("/status")

    async def chatlog(self, limit: int = 50) -> list[dict[str, Any]]:
        data = await self.get("/chatlog", limit=limit)
        return data.get("lines") or []

    async def inventory(self) -> dict[str, Any]:
        return await self.get("/inventory")

    async def send_chat(self, message: str) -> dict[str, Any]:
        return await self.post("/chat", {"message": message})

    async def send_command(self, command: str) -> dict[str, Any]:
        return await self.post("/command", {"command": command})

    async def host_command(self, user_input: str) -> dict[str, Any]:
        """Run a line through MCC's own command dispatcher (connect/reco/...)."""
        return await self.post("/host", {"input": user_input})

    async def connect(self, server: str = "") -> dict[str, Any]:
        return await self.post("/connect", {"server": server})

    async def disconnect(self) -> dict[str, Any]:
        return await self.post("/disconnect")

    async def game_action(self, action: str, **params: Any) -> dict[str, Any]:
        return await self.post(f"/{action}", params)

    # ------------------------------------------------------------- websocket

    async def _ws_loop(self) -> None:
        url = f"{self.base_url.replace('http', 'ws', 1)}/ws"
        reconnect_delay = 1.0
        failures = 0
        while not self._closing:
            try:
                session = await self._ensure_session()
                async with session.ws_connect(
                    url,
                    headers=self._headers(),
                    heartbeat=30,
                    autoping=True,
                ) as ws:
                    self.ws_connected = True
                    reconnect_delay = 1.0
                    if failures:
                        self.log.info(
                            f"MCC bridge websocket 已恢复连接: {url}（此前连续失败 {failures} 次）"
                        )
                    failures = 0
                    self.log.info(f"MCC bridge websocket connected: {url}")
                    async for msg in ws:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            try:
                                event = json.loads(msg.data)
                            except json.JSONDecodeError:
                                continue
                            await self._handle_event(event)
                        elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                            break
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - reconnect loop
                failures += 1
                detail = f"{type(exc).__name__}: {exc}".replace("\n", " ")[:300]
                if failures == 1:
                    # 第一条带完整堆栈，便于定位；其余只记一行，避免刷屏。
                    self.log.warning(
                        "MCC bridge websocket 连接失败（将持续重试，"
                        "请确认 MCC 已启动且 mcc_remote_bridge 已加载、"
                        "bridge_host/bridge_port 配置正确）: "
                        + detail
                    )
                    self.log.debug(traceback.format_exc(limit=6))
                elif failures % 10 == 0:
                    self.log.warning(
                        f"MCC bridge websocket 仍无法连接（已连续失败 {failures} 次）: {detail}"
                    )
            finally:
                self.ws_connected = False
            if self._closing:
                return
            await asyncio.sleep(reconnect_delay)
            reconnect_delay = min(reconnect_delay * 2, 30.0)

    async def _handle_event(self, event: dict[str, Any]) -> None:
        event_type = event.get("type")
        if event_type == "status":
            self.status = event
        elif event_type == "chat":
            self.chat_history.append(event)
        elif event_type in ("session_started", "session_ended", "death", "respawned", "client_status", "gamemode"):
            self.event_history.append(event)
            if event_type == "session_ended":
                # A full status refresh on disconnect: the periodic loop only runs while connected.
                try:
                    self.status = await self.full_status()
                except BridgeError:
                    pass
        for listener in self._listeners:
            try:
                await listener(event)
            except Exception as exc:  # noqa: BLE001 - listener errors must not kill the ws loop
                self.log.exception(f"bridge event listener failed: {exc!r}")

    # ------------------------------------------------------------- helpers

    def cached_status(self) -> dict[str, Any]:
        return self.status or {}

    def cached_chat(self, limit: int = 50) -> list[dict[str, Any]]:
        if limit <= 0:
            return []
        return list(self.chat_history)[-limit:]

    def cached_events(self, limit: int = 50) -> list[dict[str, Any]]:
        if limit <= 0:
            return []
        return list(self.event_history)[-limit:]

    @staticmethod
    def summarize_status(status: dict[str, Any]) -> str:
        """One-line human summary used by /mc status."""
        if not status.get("connected"):
            parts = ["未连接"]
            if status.get("client_status"):
                parts.append(f"(MCC 状态: {status['client_status']})")
            reason = status.get("disconnect_reason")
            if reason:
                parts.append(f"上次断开: {reason}")
            return " ".join(parts)
        server = status.get("server") or {}
        self_info = status.get("self") or {}
        pos = (self_info.get("position") or {})
        players = status.get("players") or []
        bits = [
            f"✅ {status.get('username') or '?'} 在线",
            f"服务器 {server.get('host')}:{server.get('port')} ({server.get('version') or '?'})",
        ]
        if server.get("latency_ms") is not None:
            bits.append(f"延迟 {server['latency_ms']}ms")
        if self_info:
            bits.append(
                f"❤{self_info.get('health')}/20 🍗{self_info.get('food')}/20 "
                f"等级{self_info.get('xp_level')}"
            )
            bits.append(
                f"位置 {pos.get('x')},{pos.get('y')},{pos.get('z')} "
                f"{self_info.get('dimension') or ''} {self_info.get('gamemode') or ''}"
            )
        bits.append(f"在线玩家 {len(players)}")
        return " | ".join(bits)


def format_event_line(event: dict[str, Any]) -> str:
    """Render a pushed bridge event as a short human-readable line."""
    etype = event.get("type")
    ts = event.get("ts")
    time_str = time.strftime("%H:%M:%S", time.localtime(ts / 1000)) if ts else ""
    if etype == "chat":
        sender = event.get("sender")
        text = event.get("text") or ""
        return f"{time_str} 💬 {f'{sender}: ' if sender else ''}{text}"
    if etype == "death":
        return f"{time_str} 💀 机器人死亡了"
    if etype == "respawned":
        return f"{time_str} ✨ 机器人已重生"
    if etype == "session_started":
        return f"{time_str} 🟢 进入服务器 ({event.get('username') or ''})"
    if etype == "session_ended":
        return f"{time_str} 🔴 离开服务器 {('（' + str(event.get('reason')) + '）') if event.get('reason') else ''}"
    if etype == "client_status":
        return f"{time_str} ℹ️ MCC 状态: {event.get('status')}"
    if etype == "gamemode":
        return f"{time_str} 🎮 游戏模式: {event.get('gamemode')}"
    return f"{time_str} {etype or 'event'}: {json.dumps(event, ensure_ascii=False)[:120]}"
