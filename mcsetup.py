"""MCC auto-setup.

When the AstrBot plugin cannot reach the bridge (MCC not running), it can set
MCC up by itself:

1. download the MCC 2.0 release for the current platform (a local cache file
   short-circuits repeat downloads),
2. extract it into the plugin data directory,
3. generate ``accounts.toml`` / ``servers.toml`` / ``client.toml`` for an
   offline account,
4. copy the bundled ``mcc_remote_bridge`` source plugin into MCC's plugins
   folder (MCC compiles it at runtime).

Everything lives under one root so deleting that directory resets the setup.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
import tarfile
import zipfile
from pathlib import Path

import aiohttp

RELEASE_BASE = (
    "https://github.com/MCCTeam/Minecraft-Console-Client/releases/download/"
    "v2.0.0-early-access.13"
)
BRIDGE_PLUGIN_ID = "mcc-remote-bridge"


def platform_asset() -> tuple[str, str]:
    """Return (release asset file name, archive kind) for this machine."""
    if sys.platform.startswith("win"):
        return "Mcc-v2.0.0-early-access.13-win-x64.zip", "zip"
    if sys.platform == "darwin":
        return "Mcc-v2.0.0-early-access.13-osx-x64.tar.gz", "tar"
    machine = (os.uname().machine if hasattr(os, "uname") else "").lower()
    if "arm" in machine or "aarch64" in machine:
        return "Mcc-v2.0.0-early-access.13-linux-arm64.tar.gz", "tar"
    return "Mcc-v2.0.0-early-access.13-linux-x64.tar.gz", "tar"


class MCCAutoSetup:
    """Prepare a self-contained MCC installation inside ``data_dir``."""

    def __init__(
        self,
        logger,
        data_dir: str | Path,
        username: str = "AstrBot",
        download_url: str = "",
        bundled_bridge_dir: str | Path | None = None,
    ) -> None:
        self.log = logger
        self.root = Path(data_dir) / "mcc"
        self.username = (username or "AstrBot").strip() or "AstrBot"
        self.download_url = (download_url or "").strip()
        self.bundled_bridge_dir = Path(bundled_bridge_dir) if bundled_bridge_dir else None

        self.mcc_dir = self.root / "Mcc"
        self.config_dir = self.root / "configurations"
        self.plugins_dir = self.root / "plugins"
        self.download_dir = self.root / "downloads"

    # ------------------------------------------------------------- public

    async def ensure_ready(self) -> dict[str, str]:
        """Make sure MCC + bridge plugin + configs exist; return the paths."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self._ensure_ready_sync)

    def exe_path(self) -> Path:
        if sys.platform.startswith("win"):
            return self.mcc_dir / "Mcc.Cli.exe"
        candidate = self.mcc_dir / "Mcc.Cli"
        if candidate.exists():
            return candidate
        return self.mcc_dir / "Mcc.Cli.exe"

    # ------------------------------------------------------------- steps

    def _ensure_ready_sync(self) -> dict[str, str]:
        self.mcc_dir.mkdir(parents=True, exist_ok=True)
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.plugins_dir.mkdir(parents=True, exist_ok=True)
        self.download_dir.mkdir(parents=True, exist_ok=True)

        exe = self.exe_path()
        if not exe.exists():
            self._extract_release()
        if sys.platform != "win32":
            try:
                os.chmod(exe, 0o755)
            except OSError:
                pass
        if not exe.exists():
            raise FileNotFoundError(f"MCC 可执行文件未找到: {exe}")

        self._write_configs()
        self._install_bridge_plugin()
        return {
            "exe_path": str(exe),
            "config_dir": str(self.config_dir),
            "plugins_dir": str(self.plugins_dir),
        }

    def _extract_release(self) -> None:
        asset, kind = platform_asset()
        url = self.download_url or f"{RELEASE_BASE}/{asset}"
        archive = self.download_dir / (url.split("/")[-1] or asset)
        if not archive.exists():
            raise FileNotFoundError(
                f"MCC 发行包尚未缓存: {archive}（下载由插件异步执行，首次需要联网）"
            )
        self.log.info(f"MCC auto-setup: 解压 {archive.name} -> {self.mcc_dir}")
        if kind == "zip":
            with zipfile.ZipFile(archive) as zf:
                zf.extractall(self.mcc_dir)
        else:
            with tarfile.open(archive, "r:gz") as tf:
                tf.extractall(self.mcc_dir)
            # Some tars wrap the payload in a subfolder; flatten one level if so.
            entries = [p for p in self.mcc_dir.iterdir()]
            if len(entries) == 1 and entries[0].is_dir():
                inner = entries[0]
                for child in inner.iterdir():
                    shutil.move(str(child), str(self.mcc_dir / child.name))
                inner.rmdir()
        self.log.info("MCC auto-setup: 解压完成")

    async def download_release(self) -> Path:
        """Download the platform release archive into the cache dir."""
        asset, _ = platform_asset()
        url = self.download_url or f"{RELEASE_BASE}/{asset}"
        self.download_dir.mkdir(parents=True, exist_ok=True)
        archive = self.download_dir / (url.split("/")[-1] or asset)
        if archive.exists() and archive.stat().st_size > 0:
            return archive

        self.log.info(f"MCC auto-setup: 开始下载 {url}")
        timeout = aiohttp.ClientTimeout(total=None, sock_read=120)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url) as resp:
                resp.raise_for_status()
                total = int(resp.headers.get("Content-Length") or 0)
                done = 0
                last_report = 0
                with open(archive, "wb") as fh:
                    async for chunk in resp.content.iter_chunked(256 * 1024):
                        fh.write(chunk)
                        done += len(chunk)
                        if total and done - last_report >= 10 * 1024 * 1024:
                            last_report = done
                            self.log.info(
                                f"MCC auto-setup: 下载进度 {done * 100 // max(total, 1)}%"
                            )
        self.log.info(f"MCC auto-setup: 下载完成 -> {archive}")
        return archive

    def _write_configs(self) -> None:
        host, port = "localhost", 25565
        servers_file = self.config_dir / "servers.toml"
        if servers_file.exists():
            return  # user edits survive
        servers_file.write_text(
            "Active = \"auto\"\n"
            "\n"
            "[[Server]]\n"
            "Name = \"auto\"\n"
            f"Host = \"{host}\"\n"
            f"Port = {port}\n"
            "Version = \"auto\"\n"
            "Kind = \"normal\"\n",
            encoding="utf-8",
        )

        accounts_file = self.config_dir / "accounts.toml"
        if not accounts_file.exists():
            accounts_file.write_text(
                "Active = \"bot\"\n"
                "SessionCache = \"disk\"\n"
                "ProfileKeyCache = \"disk\"\n"
                "CacheDirectory = \"cache\"\n"
                "\n"
                "[[Account]]\n"
                "Name = \"bot\"\n"
                "Kind = \"offline\"\n"
                f"Login = \"{self.username}\"\n",
                encoding="utf-8",
            )

        client_file = self.config_dir / "client.toml"
        if not client_file.exists():
            client_file.write_text(
                "[Connection]\n"
                "AutoConnect = false\n"
                "\n"
                "[Gameplay]\n"
                "Terrain = true\n"
                "Inventory = true\n"
                "Entity = true\n"
                "Physics = true\n"
                "Pathfinding = true\n"
                "AutoRespawn = false\n"
                "MoveHeadWhileWalking = true\n"
                "MovementSpeed = 2\n"
                "ShowEffectMessages = true\n",
                encoding="utf-8",
            )
        self.log.info(f"MCC auto-setup: 配置已生成于 {self.config_dir}")

    def _install_bridge_plugin(self) -> None:
        """Copy the bundled mcc_remote_bridge source package into MCC plugins."""
        if self.bundled_bridge_dir is None or not self.bundled_bridge_dir.is_dir():
            self.log.warning(
                "MCC auto-setup: 未找到随插件附带的 mcc_remote_bridge 源码包，"
                "桥接插件需要手动放入 MCC 的 plugins 目录"
            )
            return

        target = self.plugins_dir / BRIDGE_PLUGIN_ID
        marker = target / "plugin.toml"
        src_marker = self.bundled_bridge_dir / "plugin.toml"
        needs_copy = not marker.exists()
        if marker.exists() and src_marker.exists():
            # Refresh when the bundled copy is newer than the installed one.
            needs_copy = src_marker.stat().st_mtime > marker.stat().st_mtime
        if not needs_copy:
            return
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)
        shutil.copytree(self.bundled_bridge_dir, target)
        self.log.info(f"MCC auto-setup: 桥接插件已安装到 {target}")
