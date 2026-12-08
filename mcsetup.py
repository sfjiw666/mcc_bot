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
import time
import zipfile
from pathlib import Path
from typing import Any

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

# 安装流程的固定步骤（key, 展示名）。download/extract/config/plugin 由本模块推进，
# start（启动 MCC 进程）由调用方在进程拉起后标记。
INSTALL_STEPS: list[tuple[str, str]] = [
    ("download", "下载 MCC 运行包"),
    ("extract", "解压 MCC"),
    ("config", "生成配置"),
    ("plugin", "安装桥接插件"),
    ("start", "启动 MCC 进程"),
]

# 下载/解压进度刷新节流（秒）：进度字典更新本身便宜，但高频写没必要。
PROGRESS_FLUSH_INTERVAL = 0.2


def _fresh_counters() -> dict[str, Any]:
    return {"done": 0, "total": 0, "percent": None}


def _fresh_progress() -> dict[str, Any]:
    return {
        "phase": "idle",  # idle | running | done | error
        "current": None,  # 进行中的步骤 key
        "message": "",
        "error": None,
        "steps": [
            {"key": key, "label": label, "state": "pending", "detail": ""}
            for key, label in INSTALL_STEPS
        ],
        "download": {**_fresh_counters(), "speed_bps": None, "source": "", "file": ""},
        "extract": _fresh_counters(),
        "started_at": None,
        "finished_at": None,
        "updated_at": None,
    }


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
        account_kind: str = "offline",
    ) -> None:
        self.log = logger
        self.root = Path(data_dir) / "mcc"
        self.username = (username or "AstrBot").strip() or "AstrBot"
        self.download_url = (download_url or "").strip()
        self.bundled_bridge_dir = Path(bundled_bridge_dir) if bundled_bridge_dir else None
        self.account_kind = "microsoft" if account_kind == "microsoft" else "offline"
        self.server_address = ""
        self.server_version = "auto"
        self._exe: Path | None = None

        self.mcc_dir = self.root / "Mcc"
        self.config_dir = self.root / "configurations"
        self.plugins_dir = self.root / "plugins"
        self.download_dir = self.root / "downloads"
        # 可视化安装进度（跨线程读写的普通 dict：只做字段级赋值，GIL 保证原子性）
        self.progress = _fresh_progress()

    # ------------------------------------------------------------- progress

    def begin_install(self) -> None:
        """开始一轮安装：重置进度并进入 running（由安装入口调用，避免日常
        ensure_ready 把进度卡误点亮）。"""
        self.progress = _fresh_progress()
        self.progress["phase"] = "running"
        self.progress["message"] = "开始安装 MCC"
        self.progress["started_at"] = time.time() * 1000
        self.progress["updated_at"] = time.time() * 1000

    def mark_step(self, key: str, state: str, detail: str = "") -> None:
        """推进某个安装步骤（仅 running 阶段生效；日常调用是无害的空操作）。"""
        if self.progress["phase"] != "running":
            return
        for step in self.progress["steps"]:
            if step["key"] == key:
                step["state"] = state
                step["detail"] = detail
        active = next((s["key"] for s in self.progress["steps"] if s["state"] == "active"), None)
        self.progress["current"] = active
        step_label = next((s["label"] for s in self.progress["steps"] if s["key"] == key), key)
        if state == "active":
            self.progress["message"] = f"{step_label}{('：' + detail) if detail else ''}…"
        elif state == "done":
            self.progress["message"] = f"{step_label}完成{('：' + detail) if detail else ''}"
        elif state == "error":
            self.progress["message"] = f"{step_label}失败{('：' + detail) if detail else ''}"
        self.progress["updated_at"] = time.time() * 1000

    def complete_install(self, message: str = "安装完成") -> None:
        if self.progress["phase"] != "running":
            return
        now = time.time() * 1000
        self.progress["phase"] = "done"
        self.progress["message"] = message
        self.progress["current"] = None
        self.progress["finished_at"] = now
        self.progress["updated_at"] = now

    def fail_install(self, error: str) -> None:
        if self.progress["phase"] != "running":
            return
        now = time.time() * 1000
        for step in self.progress["steps"]:
            if step["state"] == "active":
                step["state"] = "error"
        self.progress["phase"] = "error"
        self.progress["current"] = None
        self.progress["message"] = "安装失败"
        self.progress["error"] = error
        self.progress["finished_at"] = now
        self.progress["updated_at"] = now

    def _flush_download(self, source: str = "", file: str = "", final: bool = False) -> None:
        dl = self.progress["download"]
        if source:
            dl["source"] = source
        if file:
            dl["file"] = file
        done, total = int(dl["done"]), int(dl["total"])
        dl["percent"] = round(done * 100 / total, 1) if total > 0 else None
        started = dl.get("_started")
        if started:
            elapsed = max(time.time() - started, 0.001)
            dl["speed_bps"] = round(done / elapsed, 0)
        if final:
            dl.pop("_started", None)
        self.progress["updated_at"] = time.time() * 1000

    def _flush_extract(self, done: int, total: int, final: bool = False) -> None:
        ex = self.progress["extract"]
        ex["done"], ex["total"] = done, total
        ex["percent"] = round(done * 100 / total, 1) if total > 0 else None
        if final:
            ex.pop("_last_flush", None)
        self.progress["updated_at"] = time.time() * 1000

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
        else:
            self.mark_step("extract", "done", "MCC 已存在，跳过解压")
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
        self.mark_step("extract", "active", archive.name)
        self.log.info(f"MCC auto-setup: 解压 {archive.name} -> {self.mcc_dir}")
        count = self._extract_archive(archive, kind)
        self._flush_extract(count, count, final=True)
        self.mark_step("extract", "done", f"{count} 个文件 -> {self.mcc_dir}")
        self.log.info(f"MCC auto-setup: 解压完成（{count} 个文件）")

    def _extract_archive(self, archive: Path, kind: str) -> int:
        """逐成员解压并刷新进度（与 extractall 同样的路径净化逻辑），返回文件数。"""
        done = 0
        total = 0
        if kind == "zip":
            with zipfile.ZipFile(archive) as zf:
                members = [m for m in zf.infolist() if not m.is_dir()]
                total = len(members)
                self._flush_extract(0, total)
                for member in members:
                    zf.extract(member, self.mcc_dir)
                    done += 1
                    self._flush_extract_throttled(done, total)
        else:
            with tarfile.open(archive, "r:gz") as tf:
                members = [m for m in tf.getmembers() if m.isfile()]
                total = len(members)
                self._flush_extract(0, total)
                for member in members:
                    tf.extract(member, self.mcc_dir)
                    done += 1
                    self._flush_extract_throttled(done, total)
        return done

    def _flush_extract_throttled(self, done: int, total: int) -> None:
        last = self.progress["extract"].get("_last_flush", 0.0)
        now = time.time()
        if now - last >= PROGRESS_FLUSH_INTERVAL or done >= total:
            self.progress["extract"]["_last_flush"] = now
            self._flush_extract(done, total, final=done >= total)

    async def download_release(self) -> Path:
        """Download the platform release archive into the cache dir.

        依次尝试：配置的镜像直链 → 本插件仓库的运行时附件 → MCC 官方发行包。
        """
        asset, _ = platform_asset()
        self.download_dir.mkdir(parents=True, exist_ok=True)
        archive = self.download_dir / asset
        if archive.exists() and archive.stat().st_size > 0:
            self.mark_step("download", "done", f"已缓存 {archive.name}，跳过下载")
            self.progress["download"].update(
                {"file": archive.name, "source": "本地缓存", "total": archive.stat().st_size,
                 "done": archive.stat().st_size, "percent": 100.0, "speed_bps": None}
            )
            self.progress["updated_at"] = time.time() * 1000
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
                    self.mark_step("download", "active", f"下载源：{label}")
                    self.log.info(f"MCC auto-setup: 开始下载（{label}）{url}")
                    self.progress["download"].update(
                        {"source": label, "file": asset, "done": 0, "total": 0,
                         "percent": None, "speed_bps": None, "_started": time.time()}
                    )
                    self.progress["updated_at"] = time.time() * 1000
                    async with session.get(url) as resp:
                        resp.raise_for_status()
                        total = int(resp.headers.get("Content-Length") or 0)
                        done = 0
                        last_report = 0
                        last_flush = 0.0
                        tmp = archive.with_suffix(archive.suffix + ".part")
                        with open(tmp, "wb") as fh:
                            async for chunk in resp.content.iter_chunked(256 * 1024):
                                fh.write(chunk)
                                done += len(chunk)
                                now = time.time()
                                if now - last_flush >= PROGRESS_FLUSH_INTERVAL:
                                    last_flush = now
                                    self.progress["download"]["done"] = done
                                    self.progress["download"]["total"] = total
                                    self._flush_download()
                                if total and done - last_report >= 10 * 1024 * 1024:
                                    last_report = done
                                    self.log.info(
                                        f"MCC auto-setup: 下载进度 {done * 100 // max(total, 1)}%"
                                    )
                        if total and done < total:
                            raise IOError(f"下载不完整: {done}/{total} 字节")
                        tmp.replace(archive)
                    self.progress["download"]["done"] = done
                    self.progress["download"]["total"] = total or done
                    self._flush_download(final=True)
                    self.mark_step("download", "done", f"{self._fmt_mb(done)}（来源：{label}）")
                    self.log.info(f"MCC auto-setup: 下载完成 -> {archive}")
                    return archive
                except Exception as exc:  # noqa: BLE001 - 换下一个源继续
                    last_error = exc
                    self.mark_step(
                        "download", "active", f"下载源不可用（{label}）：{type(exc).__name__}，尝试下一个源"
                    )
                    self.log.warning(
                        f"MCC auto-setup: 下载源不可用（{label}）: {type(exc).__name__}: {exc}"
                    )
        raise last_error if last_error else IOError("所有下载源均失败")

    @staticmethod
    def _fmt_mb(num_bytes: float) -> str:
        return f"{num_bytes / (1024 * 1024):.1f} MB"

    def _write_configs(self) -> None:
        host, port = self._parse_server_address()
        version = (self.server_version or "auto").strip() or "auto"
        servers_file = self.config_dir / "servers.toml"
        # servers.toml 与 accounts.toml 同为插件拥有的生成配置：每次按最新
        # 地址/版本重写。Version 指定具体版本可跳过状态探测——部分服务器
        # （带反机器人/防火墙防护）会拒绝 ping，导致 "Could not determine
        # the server version (status ping failed)" 而无法连接。
        servers_file.write_text(
            "Active = \"auto\"\n"
            "\n"
            "[[Server]]\n"
            "Name = \"auto\"\n"
            f"Host = \"{host}\"\n"
            f"Port = {port}\n"
            f"Version = \"{version}\"\n"
            "Kind = \"normal\"\n",
            encoding="utf-8",
        )

        # 账号配置始终跟随插件配置（登录方式/角色名在 WebUI 可改）。
        self.write_account_config()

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
        self.mark_step("config", "done", str(self.config_dir))
        self.log.info(f"MCC auto-setup: 配置已生成于 {self.config_dir}")

    def _parse_server_address(self) -> tuple[str, int]:
        """把插件配置的服务器地址解析成 (host, port)，空/非法时回退 localhost:25565。"""
        raw = (self.server_address or "").strip()
        if not raw:
            return "localhost", 25565
        # 支持 "host:port"、"[ipv6]:port"、裸 host（端口默认 25565）
        if raw.startswith("[") and "]" in raw:
            host, _, rest = raw[1:].partition("]")
            port_part = rest.lstrip(":")
            port = int(port_part) if port_part.isdigit() else 25565
            return host or "localhost", port
        host, _, port_part = raw.partition(":")
        port = int(port_part) if port_part.isdigit() else 25565
        return host.strip() or "localhost", port

    def write_account_config(self) -> None:
        """(Re)write accounts.toml with the configured login kind + username.

        Microsoft 正版走设备码流程：MCC 自行打印设备码并等待浏览器授权，
        令牌（SessionCache/ProfileKeyCache = disk）以 Login 名缓存，之后免登录。
        """
        self.config_dir.mkdir(parents=True, exist_ok=True)
        kind = self.account_kind
        accounts_file = self.config_dir / "accounts.toml"
        accounts_file.write_text(
            "Active = \"bot\"\n"
            "SessionCache = \"disk\"\n"
            "ProfileKeyCache = \"disk\"\n"
            "CacheDirectory = \"cache\"\n"
            "\n"
            "[[Account]]\n"
            "Name = \"bot\"\n"
            f"Kind = \"{kind}\"\n"
            f"Login = \"{self.username}\"\n",
            encoding="utf-8",
        )
        self.log.info(f"MCC auto-setup: 账号配置已更新（{kind} / {self.username}）")

    def clear_mcc_auth_cache(self) -> bool:
        '''清除 MCC 的登录令牌缓存（configurations/cache），下次连接将重新走设备码授权。'''
        cache_dir = self.config_dir / "cache"
        if not cache_dir.is_dir():
            return False
        removed = False
        for child in cache_dir.iterdir():
            try:
                if child.is_dir():
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    child.unlink()
                removed = True
            except OSError:
                pass
        if removed:
            self.log.info("MCC auto-setup: 登录令牌缓存已清除（下次连接需重新授权）")
        return removed

    def _install_bridge_plugin(self) -> None:
        """Copy the bundled mcc_remote_bridge source package into MCC plugins.

        当桥接插件版本与 lock 登记版本不一致时，清除全部安装状态（lock/缓存/
        版本快照/包目录），让后续的首次安装路径以新版本重建——MCC 安装器拒绝
        同版本覆盖（"must release a new version"），版本化重装是唯一可靠刷新方式。
        """
        if self.bundled_bridge_dir is None or not self.bundled_bridge_dir.is_dir():
            self.mark_step("plugin", "error", "未找到随插件附带的源码包，需手动放入 MCC plugins 目录")
            self.log.warning(
                "MCC auto-setup: 未找到随插件附带的 mcc_remote_bridge 源码包，"
                "桥接插件需要手动放入 MCC 的 plugins 目录"
            )
            return

        bundled_version = self._read_manifest_version(
            self.bundled_bridge_dir / "plugin.toml"
        )
        lock = self.plugins_dir / "plugins.lock.toml"
        lock_version = self._read_lock_release_version(lock)
        version_changed = (
            lock.exists() and bundled_version and lock_version and bundled_version != lock_version
        )
        if version_changed:
            self.log.info(
                f"MCC auto-setup: 桥接插件版本变更 {lock_version} -> {bundled_version}，"
                "清除旧安装状态以重建"
            )
            for path in (
                lock,
                self.plugins_dir / "cache" / "source" / BRIDGE_PLUGIN_ID,
                self.plugins_dir / "versions" / BRIDGE_PLUGIN_ID,
                self.plugins_dir / "userdata" / BRIDGE_PLUGIN_ID,
                self.plugins_dir / BRIDGE_PLUGIN_ID,
            ):
                if path.is_dir():
                    shutil.rmtree(path, ignore_errors=True)
                elif path.exists():
                    try:
                        path.unlink()
                    except OSError:
                        pass

        target = self.plugins_dir / BRIDGE_PLUGIN_ID
        marker = target / "plugin.toml"
        needs_copy = not marker.exists()
        if not needs_copy:
            bundled_cs = self.bundled_bridge_dir / "RemoteBridge.cs"
            installed_cs = target / "RemoteBridge.cs"
            if bundled_cs.exists() and installed_cs.exists():
                needs_copy = _file_digest(bundled_cs) != _file_digest(installed_cs)
        if needs_copy:
            self.mark_step("plugin", "active", "复制源码包到 MCC plugins 目录")
            if target.exists():
                shutil.rmtree(target, ignore_errors=True)
            shutil.copytree(self.bundled_bridge_dir, target)
            self.mark_step("plugin", "done", f"已安装到 {target}")
            self.log.info(f"MCC auto-setup: 桥接插件已安装到 {target}")
        else:
            self.mark_step("plugin", "done", "桥接插件已是最新，跳过复制")

    @staticmethod
    def _read_manifest_version(manifest: Path) -> str:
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
    def _read_lock_release_version(lock: Path) -> str:
        try:
            import re as _re

            text = lock.read_text(encoding="utf-8")
            match = _re.search(
                r"\[\[plugins\]\].*?^\[plugins\.release\].*?^version\s*=\s*\"([^\"]+)\"",
                text,
                _re.M | _re.S,
            )
            return match.group(1) if match else ""
        except OSError:
            return ""

    def _refresh_installed_snapshot(self) -> None:
        """同步 MCC 实际加载的版本快照（versions/<id>/<ver>/<any>/<sha>/）。

        仅在 lock 与快照版本一致（未触发 _install_bridge_plugin 的重建路径）时
        用于内容级刷新；版本变更走重建路径，本方法直接跳过。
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
