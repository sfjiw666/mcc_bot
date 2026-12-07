"""MCC process manager.

Optionally launches Minecraft Console Client as a child process, captures its console
output for the WebUI, and stops it cleanly. Connection state itself is always read from
the bridge plugin, so this module stays entirely process-level.
"""

from __future__ import annotations

import asyncio
import collections
import os
import shutil
import signal
import subprocess
import sys
import time
from typing import Any

# 上架规范：日志记录器只能来自 astrbot.api，禁止内置 logging / loguru。
from astrbot.api import logger as astrbot_logger


class MCCProcessManager:
    """Spawn/stop Mcc.Cli.exe and expose its recent console output."""

    def __init__(
        self,
        exe_path: str,
        config_dir: str,
        log_size: int = 200,
        logger: Any = None,
    ) -> None:
        # 日志记录器必须来自 astrbot.api（宿主框架在 main.py 中显式传入；
        # 未传入时直接使用模块级导入的 astrbot logger）。
        self.log = logger if logger is not None else astrbot_logger
        self.exe_path = exe_path
        self.config_dir = config_dir
        self._process: subprocess.Popen[bytes] | None = None
        self._reader_task: asyncio.Task | None = None
        self.logs: collections.deque[dict[str, Any]] = collections.deque(maxlen=log_size)
        self.started_at: float | None = None
        self.last_exit: dict[str, Any] | None = None
        self._line_hooks: list[Any] = []

    def add_line_hook(self, hook) -> None:
        """Register a callback invoked with every MCC console line (stripped)."""
        self._line_hooks.append(hook)

    # ------------------------------------------------------------- state

    def is_configured(self) -> bool:
        return bool(self.exe_path) and bool(self.config_dir)

    def is_running(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def recent_logs(self, limit: int = 100) -> list[dict[str, Any]]:
        if limit <= 0:
            return []
        return list(self.logs)[-limit:]

    # ------------------------------------------------------------- control

    def send_command(self, text: str) -> bool:
        """Write one line into MCC's stdin (MCC host command, e.g. '/plugins install ... yes')."""
        proc = self._process
        if proc is None or proc.stdin is None or proc.poll() is not None:
            return False
        try:
            proc.stdin.write((text.rstrip("\n") + "\n").encode("utf-8", errors="replace"))
            proc.stdin.flush()
            self._log_line("system", f"-> MCC stdin: {text}")
            return True
        except (OSError, ValueError):
            return False

    async def start(self) -> dict[str, Any]:
        if not self.is_configured():
            return {"ok": False, "error": "未配置 MCC 可执行文件路径或配置目录"}
        if self.is_running():
            return {"ok": False, "error": "MCC 进程已在运行"}

        exe = self.exe_path
        if not os.path.isabs(exe) and not shutil.which(exe):
            return {"ok": False, "error": f"找不到 MCC 可执行文件: {exe}"}
        if not os.path.isdir(self.config_dir):
            return {"ok": False, "error": f"MCC 配置目录不存在: {self.config_dir}"}

        try:
            creationflags = 0
            kwargs: dict[str, Any] = {}
            if sys.platform == "win32":
                creationflags = subprocess.CREATE_NO_WINDOW  # type: ignore[attr-defined]
            else:
                # 脱离 AstrBot 的进程组，避免终端信号误伤 MCC。
                kwargs["start_new_session"] = True
            env = dict(os.environ)
            # 精简容器镜像常缺 libicu；.NET 不变全球化可去掉该依赖。
            env.setdefault("DOTNET_SYSTEM_GLOBALIZATION_INVARIANT", "1")
            self._process = subprocess.Popen(
                [exe, "--configurations", self.config_dir],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                creationflags=creationflags,
                env=env,
                **kwargs,
            )
        except PermissionError as exc:
            self._process = None
            return {
                "ok": False,
                "error": f"启动 MCC 失败（无执行权限）: {exc}；请在服务器上执行 chmod +x <Mcc.Cli 路径>",
            }
        except OSError as exc:
            self._process = None
            return {"ok": False, "error": f"启动 MCC 失败: {exc}"}

        self.started_at = time.time()
        self._log_line("system", f"MCC 进程已启动 (pid {self._process.pid})")
        self._reader_task = asyncio.create_task(self._read_output(), name="mcc-log-reader")
        asyncio.create_task(self._watch_fast_exit(), name="mcc-fast-exit-watch")
        return {"ok": True, "pid": self._process.pid}

    async def _watch_fast_exit(self) -> None:
        """进程启动后数秒内即退出时，给出常见原因提示（如容器缺系统库）。"""
        await asyncio.sleep(6)
        proc = self._process
        if proc is None or proc.poll() is None:
            return
        code = proc.returncode
        self._log_line(
            "system",
            f"MCC 进程启动后立即退出 (exit={code})。常见原因: "
            "容器/精简系统缺少 .NET 运行库依赖(libicu/libstdc++，可安装或用 "
            "DOTNET_SYSTEM_GLOBALIZATION_INVARIANT=1)；CPU 架构与下载包不匹配；"
            "可查看上方 MCC 输出的具体报错。",
        )
        self.log.warning(
            f"MCC 进程启动后立即退出 (exit={code})，"
            "常见原因: 缺 libicu/libstdc++ 系统库、架构不匹配；详见进程日志输出"
        )

    async def stop(self, grace_seconds: float = 8.0) -> dict[str, Any]:
        proc = self._process
        if proc is None or proc.poll() is not None:
            self._process = None
            return {"ok": False, "error": "MCC 进程未在运行"}

        # MCC's classic REPL quits cleanly when stdin reaches EOF; try /exit first so
        # plugins see the normal shutdown path, then close stdin, then hard-kill.
        try:
            if proc.stdin is not None:
                proc.stdin.write(b"/exit\n")
                proc.stdin.flush()
        except (OSError, ValueError):
            pass

        try:
            await asyncio.wait_for(asyncio.to_thread(proc.wait, 2.0), timeout=2.0)
        except (asyncio.TimeoutError, TypeError):
            try:
                await asyncio.wait_for(self._wait_proc(proc), timeout=max(0.5, grace_seconds - 2.0))
            except asyncio.TimeoutError:
                pass

        if proc.poll() is None and proc.stdin is not None:
            try:
                proc.stdin.close()
            except (OSError, ValueError):
                pass
            try:
                await asyncio.wait_for(self._wait_proc(proc), timeout=grace_seconds)
            except asyncio.TimeoutError:
                pass

        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass

        code = proc.poll()
        self._log_line("system", f"MCC 进程已停止 (exit={code})")
        self.last_exit = {"at": time.time(), "code": code}
        self._process = None
        self.started_at = None
        if self._reader_task is not None:
            self._reader_task.cancel()
            self._reader_task = None
        return {"ok": True, "exit_code": code}

    async def restart(self) -> dict[str, Any]:
        if self.is_running():
            await self.stop()
            await asyncio.sleep(2)
        return await self.start()

    @staticmethod
    async def _wait_proc(proc: subprocess.Popen[bytes]) -> int:
        while proc.poll() is None:
            await asyncio.sleep(0.2)
        return proc.returncode or 0

    # ------------------------------------------------------------- output

    async def _read_output(self) -> None:
        proc = self._process
        if proc is None or proc.stdout is None:
            return
        loop = asyncio.get_running_loop()
        try:
            while self.is_running():
                line = await loop.run_in_executor(None, proc.stdout.readline)
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").rstrip("\r\n")
                if text.strip():
                    self._log_line("mcc", text)
                    for hook in self._line_hooks:
                        try:
                            hook(text)
                        except Exception:  # noqa: BLE001 - hook errors must not kill the reader
                            self.log.exception("MCC line hook failed")
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - reader must never crash the plugin
            self.log.exception("MCC log reader stopped")
        finally:
            if self._process is not None and self._process.poll() is not None:
                self._log_line("system", f"MCC 进程退出 (exit={self._process.poll()})")
                self.last_exit = {"at": time.time(), "code": self._process.poll()}
                self._process = None
                self.started_at = None

    def _log_line(self, kind: str, text: str) -> None:
        self.logs.append({"ts": time.time() * 1000, "kind": kind, "text": text})
        if kind == "mcc":
            self.log.info(f"MCC: {text[:200]}")
