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
# 随本插件发行、长期维护的 MCC 运行时附件（与本插件同一仓库的 Release，
# 安装插件能通的网络环境下载它们同样可达）。
BUNDLED_RUNTIME_BASE = (
    "https://github.com/sfjiw666/mcc_bot/releases/download/mcc-runtime"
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
        self._exe: Path | None = None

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
        if self._exe is not None and self._exe.exists():
            return self._exe
        found = self._locate_exe()
        if found is not None:
            self._exe = found
            return found
        # 兜底：保持旧签名语义，让上层错误信息可读。
        if sys.platform.startswith("win"):
            return self.mcc_dir / "Mcc.Cli.exe"
        return self.mcc_dir / "Mcc.Cli"

    def _locate_exe(self) -> Path | None:
        """在解压目录里递归查找 MCC 可执行文件（兼容任意压缩包内层目录结构）。"""
        for pattern in ("Mcc.Cli.exe", "Mcc.Cli", "Mcc.Cli*"):
            try:
                hits = sorted(self.mcc_dir.rglob(pattern))
            except OSError:
                continue
            for hit in hits:
                if hit.is_file():
                    return hit
        return None

    # ------------------------------------------------------------- steps

    def _ensure_ready_sync(self) -> dict[str, str]:
        self.mcc_dir.mkdir(parents=True, exist_ok=True)
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.plugins_dir.mkdir(parents=True, exist_ok=True)
        self.download_dir.mkdir(parents=True, exist_ok=True)

        exe = self.exe_path()
        if exe is None or not exe.exists():
            self._extract_release()
            exe = self.exe_path()
        if exe is None or not exe.exists():
            try:
                listing = ", ".join(p.name for p in list(self.mcc_dir.iterdir())[:8]) or "(空)"
            except OSError:
                listing = "(不可读)"
            raise FileNotFoundError(
                f"MCC 可执行文件未找到（解压目录: {self.mcc_dir}，内容: {listing}）"
            )
        if sys.platform != "win32":
            try:
                os.chmod(exe, 0o755)
            except OSError:
                pass

        self._write_configs()
        self._install_bridge_plugin()
        self._refresh_installed_snapshot()
        return {
            "exe_path": str(exe),
            "config_dir": str(self.config_dir),
            "plugins_dir": str(self.plugins_dir),
        }

    def _extract_release(self) -> None:
        asset, kind = platform_asset()
        archive = self.download_dir / asset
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
        self.log.info("MCC auto-setup: 解压完成")

    async def download_release(self) -> Path:
        """Download the platform release archive into the cache dir.

        依次尝试：配置的镜像直链 → 本插件仓库的运行时附件 → MCC 官方发行包。
        """
        asset, _ = platform_asset()
        self.download_dir.mkdir(parents=True, exist_ok=True)
        archive = self.download_dir / asset
        if archive.exists() and archive.stat().st_size > 0:
            return archive

        urls = []
        if self.download_url:
            urls.append(("配置的镜像", self.download_url))
        urls.append(("随插件发行附件", f"{BUNDLED_RUNTIME_BASE}/{asset}"))
        urls.append(("MCC 官方发布", f"{RELEASE_BASE}/{asset}"))

        timeout = aiohttp.ClientTimeout(total=None, sock_read=120)
        last_error: Exception | None = None
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for label, url in urls:
                try:
                    self.log.info(f"MCC auto-setup: 开始下载（{label}）{url}")
                    async with session.get(url) as resp:
                        resp.raise_for_status()
                        total = int(resp.headers.get("Content-Length") or 0)
                        done = 0
                        last_report = 0
                        tmp = archive.with_suffix(archive.suffix + ".part")
                        with open(tmp, "wb") as fh:
                            async for chunk in resp.content.iter_chunked(256 * 1024):
                                fh.write(chunk)
                                done += len(chunk)
                                if total and done - last_report >= 10 * 1024 * 1024:
                                    last_report = done
                                    self.log.info(
                                        f"MCC auto-setup: 下载进度 {done * 100 // max(total, 1)}%"
                                    )
                        if total and done < total:
                            raise IOError(f"下载不完整: {done}/{total} 字节")
                        tmp.replace(archive)
                    self.log.info(f"MCC auto-setup: 下载完成 -> {archive}")
                    return archive
                except Exception as exc:  # noqa: BLE001 - 换下一个源继续
                    last_error = exc
                    self.log.warning(
                        f"MCC auto-setup: 下载源不可用（{label}）: {type(exc).__name__}: {exc}"
                    )
        raise last_error if last_error else IOError("所有下载源均失败")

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

    def _refresh_installed_snapshot(self) -> None:
        """同步 MCC 实际加载的版本快照（versions/<id>/<ver>/<any>/<sha>/）。

        MCC 的自动发现/编译缓存都锚定安装器生成的快照与 lock；只更新
        plugins/<id> 目录不会生效。内容不一致时覆盖快照并清除编译缓存，
        让 MCC 下次启动重新编译新源码。
        """
        lock = self.plugins_dir / "plugins.lock.toml"
        if not lock.exists() or self.bundled_bridge_dir is None:
            return
        try:
            text = lock.read_text(encoding="utf-8")
        except OSError:
            return
        import re as _re

        version_match = _re.search(
            r"\[\[plugins\]\].*?^version\s*=\s*\"([^\"]+)\"", text, _re.M | _re.S
        )
        sha_match = _re.search(r'^source-revision\s*=\s*\"([^\"]+)\"', text, _re.M)
        if not version_match or not sha_match:
            return
        snapshot = (
            self.plugins_dir / "versions" / BRIDGE_PLUGIN_ID / version_match.group(1) / "any" / sha_match.group(1)
        )
        if not snapshot.is_dir():
            return  # 首次安装路径：lock 尚无快照，交由安装器登记

        bundled_cs = self.bundled_bridge_dir / "RemoteBridge.cs"
        snapshot_cs = snapshot / "RemoteBridge.cs"
        if bundled_cs.exists() and snapshot_cs.exists():
            if _file_digest(bundled_cs) == _file_digest(snapshot_cs):
                return  # 快照与随插件源码一致，无需刷新

        shutil.rmtree(snapshot, ignore_errors=True)
        shutil.copytree(self.bundled_bridge_dir, snapshot)
        cache = self.plugins_dir / "cache" / "source" / BRIDGE_PLUGIN_ID
        if cache.is_dir():
            for dll in cache.glob("*.dll"):
                try:
                    dll.unlink()
                except OSError:
                    pass
        self.log.info("MCC auto-setup: 桥接插件快照已刷新（下次启动编译新版本）")


def _file_digest(path: Path) -> str:
    import hashlib

    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(256 * 1024), b""):
                h.update(chunk)
    except OSError:
        return ""
    return h.hexdigest()
