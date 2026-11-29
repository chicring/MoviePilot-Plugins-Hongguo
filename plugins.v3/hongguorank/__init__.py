"""
红果榜单入库：按红果短剧的榜单把剧集下载成最高画质，解密后写入 MoviePilot 的存储（115、本地等），
同时生成 Emby/Jellyfin 能读的 tvshow.nfo 和海报。只增不删，已入库的剧会定时补新集。
"""

from __future__ import annotations

import os
import platform
import shutil
import tarfile
import threading
import urllib.request
from pathlib import Path
from typing import Any, Optional

from apscheduler.triggers.cron import CronTrigger

from app.chain.storage import StorageChain
from app.schemas.types import MessageType
from app.sdk import scheduler as scheduler_sdk
from app.sdk.logging import logger
from app.sdk.plugin import _PluginBase
from app.sdk.services import StorageHelper

from .core import Ohg, Settings, Syncer, board_options

_run_lock = threading.Lock()


class MPUploader:
    """把 core 的上传接口落到 MoviePilot 的存储链上。"""

    def __init__(self, storage: str):
        self.storage = storage
        self.chain = StorageChain()
        self._folders: dict[str, Any] = {}

    def _folder(self, path: str):
        item = self._folders.get(path)
        if item is None:
            item = self.chain.get_folder(self.storage, Path(path))
            if not item:
                raise RuntimeError(f"无法创建或读取目录 {self.storage}:{path}")
            self._folders[path] = item
        return item

    def ensure_dir(self, path: str) -> None:
        self._folder(path)

    def upload(self, local: Path, dir_path: str, name: str) -> bool:
        for attempt in range(3):
            try:
                if self.chain.upload_file(self._folder(dir_path), local, new_name=name):
                    return True
            except Exception as e:  # noqa: BLE001
                logger.warning(f"【红果榜单】上传 {name} 出错（第{attempt + 1}次）：{e}")
            self._folders.pop(dir_path, None)
        return False

    def list_names(self, dir_path: str) -> set[str]:
        items = self.chain.list_files(self._folder(dir_path)) or []
        return {i.name for i in items if i.name}


DEFAULT_OHG_URL = "https://raw.githubusercontent.com/chicring/MoviePilot-Plugins-Hongguo/main/bin/ohg-linux-{arch}"


class HongguoRank(_PluginBase):
    """红果短剧榜单入库。"""

    plugin_name = "红果榜单入库"
    plugin_desc = "按红果短剧榜单下载最高画质并解密，写入 115/本地存储并生成 NFO，只增不删、定时补新集。"
    plugin_icon = "https://raw.githubusercontent.com/jxxghp/MoviePilot-Plugins/main/icons/Moviepilot_A.png"
    plugin_version = "1.0.5"
    plugin_author = "chicring"
    author_url = "https://github.com/chicring"
    plugin_config_prefix = "hongguorank_"
    plugin_order = 60
    auth_level = 1

    _enabled = False
    _cron = "0 */3 * * *"
    _notify = True
    _storage = "u115"
    _cfg: dict[str, Any] = {}
    _stop: Optional[threading.Event] = None

    # ---------------- 生命周期 ----------------
    def init_plugin(self, config: dict | None = None) -> None:
        self.stop_service()
        config = config or {}
        self._cfg = config
        self._enabled = bool(config.get("enabled"))
        self._cron = (config.get("cron") or "0 */3 * * *").strip()
        self._notify = bool(config.get("notify", True))
        self._storage = config.get("storage") or "u115"
        self._stop = threading.Event()
        if config.get("onlyonce"):
            config["onlyonce"] = False
            self.update_config(config)
            scheduler_sdk.add_plugin_once_job(self.__class__.__name__, "run_once", self.sync,
                                              "红果榜单入库：立即运行一次", delay_seconds=3)
        if self._enabled and self._priority_entries() and not config.get("onlyonce"):
            scheduler_sdk.add_plugin_once_job(self.__class__.__name__, "run_once", self.sync,
                                              "红果榜单入库：处理优先入库", delay_seconds=15)
        if config.get("reset_state"):
            config["reset_state"] = False
            self.update_config(config)
            self.save_data("state", {})
            logger.info("【红果榜单】已清空入库记录")

    def get_state(self) -> bool:
        return self._enabled

    @staticmethod
    def get_command() -> list[dict[str, Any]]:
        return []

    def get_api(self) -> list[dict[str, Any]]:
        return []

    def get_service(self) -> list[dict[str, Any]]:
        if not self._enabled or not self._cron:
            return []
        try:
            trigger = CronTrigger.from_crontab(self._cron)
        except ValueError:
            logger.error(f"【红果榜单】定时表达式无效：{self._cron}")
            return []
        return [{"id": "HongguoRank.Sync", "name": "红果榜单入库", "trigger": trigger,
                 "func": self.sync, "kwargs": {}}]

    def stop_service(self) -> None:
        if self._stop:
            self._stop.set()
        try:
            scheduler_sdk.remove_plugin_once_job(self.__class__.__name__, "run_once")
        except Exception:  # noqa: BLE001
            pass

    # ---------------- ohg ----------------
    def _ohg_binary(self) -> Optional[str]:
        path = (self._cfg.get("ohg_path") or "").strip()
        if path:
            return path if os.path.isfile(path) else None
        target = self.get_data_path() / "bin" / "ohg"
        if target.is_file():
            return str(target)
        url = (self._cfg.get("ohg_url") or "").strip()
        if not url:
            found = shutil.which("ohg")
            if found:
                return found
            url = DEFAULT_OHG_URL
        arch = "arm64" if platform.machine().lower() in ("aarch64", "arm64") else "amd64"
        url = url.replace("{arch}", arch)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".download")
        logger.info(f"【红果榜单】下载 ohg：{url}")
        req = urllib.request.Request(url, headers={"User-Agent": "MoviePilot"})
        with urllib.request.urlopen(req, timeout=120) as r, open(tmp, "wb") as f:
            shutil.copyfileobj(r, f)
        if tarfile.is_tarfile(tmp):
            with tarfile.open(tmp) as tf:
                member = next((m for m in tf.getmembers() if m.name.endswith("/ohg") or m.name == "ohg"), None)
                if not member:
                    raise RuntimeError("压缩包里没有 ohg")
                with tf.extractfile(member) as src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst)
            tmp.unlink(missing_ok=True)
        else:
            tmp.replace(target)
        target.chmod(0o755)
        return str(target)

    def _priority_entries(self) -> list[str]:
        """配置里的「优先入库」加上数据目录 priority.txt，每行一个剧集 ID 或剧名。"""
        lines = str(self._cfg.get("priority") or "").splitlines()
        f = self.get_data_path() / "priority.txt"
        if f.is_file():
            lines += f.read_text(encoding="utf-8").splitlines()
        return [x.strip() for x in lines if x.strip() and not x.strip().startswith("#")]

    def _priority_ids(self, ohg: Ohg) -> list[str]:
        ids = []
        for entry in self._priority_entries():
            if entry.isdigit():
                ids.append(entry)
                continue
            try:
                r = ohg.json(["search", entry])
                items = r.get("items") if isinstance(r, dict) else r
                hit = next((i for i in items or [] if i.get("episode_count")), None)
                if hit:
                    ids.append(str(hit.get("id") or hit.get("series_id")))
                    logger.info(f"【红果榜单】优先入库「{entry}」→ {hit.get('title')}")
                else:
                    logger.warning(f"【红果榜单】优先入库「{entry}」没搜到")
            except Exception as e:  # noqa: BLE001
                logger.warning(f"【红果榜单】优先入库「{entry}」搜索失败：{e}")
        return ids

    def _settings(self) -> Settings:
        c = self._cfg

        def num(key: str, default: int) -> int:
            try:
                return int(c.get(key) if c.get(key) not in (None, "") else default)
            except (TypeError, ValueError):
                return default

        tmp = (c.get("tmp_dir") or "").strip() or str(self.get_data_path() / "tmp")
        Path(tmp).mkdir(parents=True, exist_ok=True)
        return Settings(
            root="/" + (c.get("root") or "/短剧精选").strip().strip("/"),
            boards=c.get("boards") or ["ranklist_prestige"],
            pages=num("pages", 5), max_new_series=num("max_new_series", 30),
            total_limit=num("total_limit", 0), by_category=bool(c.get("by_category", True)),
            jobs=num("jobs", 4), batch=num("batch", 20),
            episode_nfo=bool(c.get("episode_nfo", False)), episode_thumb=bool(c.get("episode_thumb", False)),
            update_existing=bool(c.get("update_existing", True)), all_seasons=bool(c.get("all_seasons", True)),
            tmp_dir=tmp)

    # ---------------- 主任务 ----------------
    def sync(self) -> None:
        entries_before = None
        if not _run_lock.acquire(blocking=False):
            logger.info("【红果榜单】上一次同步还在运行，跳过")
            return
        try:
            binary = self._ohg_binary()
            if not binary:
                logger.error("【红果榜单】找不到 ohg，请在设置里填写 ohg 路径或下载地址")
                return
            ohg = Ohg(binary, str(self.get_data_path() / "ohg"),
                      signer_url=(self._cfg.get("signer_url") or "").strip(),
                      signer_token=(self._cfg.get("signer_token") or "").strip())
            state = self.get_data("state") or {}
            entries_before = self._priority_entries()
            settings = self._settings()
            settings.priority = self._priority_ids(ohg)
            syncer = Syncer(ohg, MPUploader(self._storage), settings, state,
                            log=lambda m: logger.info(f"【红果榜单】{m}"),
                            save=lambda s: self.save_data("state", s), stop=self._stop)
            stats = syncer.run()
            logger.info(f"【红果榜单】完成：新增 {stats['new_series']} 部，上传 {stats['episodes']} 集，失败 {stats['failed']} 集")
            if self._notify and (stats["new_series"] or stats["episodes"] or stats["failed"]):
                self.post_message(mtype=MessageType.Plugin, title="【红果榜单入库】",
                                  text=f"新增 {stats['new_series']} 部，上传 {stats['episodes']} 集，失败 {stats['failed']} 集")
        except Exception as e:  # noqa: BLE001
            entries_before = None
            logger.error(f"【红果榜单】运行出错：{e}", exc_info=True)
        finally:
            _run_lock.release()
        # 运行期间改了「优先入库」：那次保存触发的任务会被调度器跳过，这里补跑一轮
        try:
            if entries_before is not None and self._enabled and not self._stop.is_set():
                added = [e for e in self._priority_entries() if e not in entries_before]
                if added:
                    logger.info(f"【红果榜单】运行期间新增优先入库 {len(added)} 项，30 秒后补跑")
                    scheduler_sdk.add_plugin_once_job(self.__class__.__name__, "run_once", self.sync,
                                                      "红果榜单入库：处理优先入库", delay_seconds=30)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"【红果榜单】补跑优先入库失败：{e}")

    # ---------------- 页面 ----------------
    def get_form(self) -> tuple[list[dict], dict[str, Any]]:
        storages = [{"title": s.name or s.type, "value": s.type} for s in StorageHelper.get_storagies()] \
            or [{"title": "115网盘", "value": "u115"}, {"title": "本地", "value": "local"}]

        def col(md: int, comp: dict) -> dict:
            return {"component": "VCol", "props": {"cols": 12, "md": md}, "content": [comp]}

        def sw(model: str, label: str, hint: str = "") -> dict:
            return {"component": "VSwitch", "props": {"model": model, "label": label, "hint": hint,
                                                      "persistent-hint": bool(hint)}}

        def tf(model: str, label: str, hint: str = "", typ: str = "text", ph: str = "") -> dict:
            return {"component": "VTextField", "props": {"model": model, "label": label, "hint": hint,
                                                         "persistent-hint": bool(hint), "type": typ,
                                                         "placeholder": ph}}

        form = [{
            "component": "VForm",
            "content": [
                {"component": "VRow", "content": [
                    col(3, sw("enabled", "启用插件")), col(3, sw("onlyonce", "立即运行一次")),
                    col(3, sw("notify", "完成后通知")), col(3, sw("reset_state", "清空入库记录", "只清记录，不删文件")),
                ]},
                {"component": "VRow", "content": [
                    col(4, {"component": "VSelect", "props": {"model": "storage", "label": "存储", "items": storages,
                                                              "hint": "MoviePilot 里配置好的存储", "persistent-hint": True}}),
                    col(4, tf("root", "存储目录", "剧集写到这个目录下", ph="/短剧精选")),
                    col(4, tf("cron", "执行周期", "5 位 cron", ph="0 */3 * * *")),
                ]},
                {"component": "VRow", "content": [
                    col(12, {"component": "VSelect", "props": {"model": "boards", "label": "榜单", "items": board_options(),
                                                               "multiple": True, "chips": True, "closable-chips": True}}),
                ]},
                {"component": "VRow", "content": [
                    col(3, tf("pages", "每个榜单页数", "每页约 10 部", "number")),
                    col(3, tf("max_new_series", "每次最多新增", "部，0 为不限", "number")),
                    col(3, tf("total_limit", "入库总数上限", "部，0 为不限", "number")),
                    col(3, tf("jobs", "下载并发", "", "number")),
                ]},
                {"component": "VRow", "content": [
                    col(3, sw("by_category", "按 真人剧/漫剧/AI剧 分目录")),
                    col(3, sw("all_seasons", "同系列其他季一起入库")),
                    col(3, sw("update_existing", "已入库的剧补新集")),
                    col(3, sw("episode_nfo", "生成分集 NFO", "会多一次上传")),
                ]},
                {"component": "VRow", "content": [
                    col(3, sw("episode_thumb", "上传分集封面", "会多一次上传")),
                    col(3, tf("batch", "每批集数", "控制本地临时空间", "number")),
                    col(6, tf("tmp_dir", "临时目录", "下载解密用，留空为插件数据目录")),
                ]},
                {"component": "VRow", "content": [col(12, {"component": "VTextarea", "props": {
                    "model": "priority", "label": "优先入库", "rows": 2, "persistent-hint": True,
                    "hint": "每行一个剧集 ID 或剧名，下次运行时排在最前面，不受每次新增数量限制；保存后会自动跑一次"}})]},
                {"component": "VRow", "content": [
                    col(4, tf("ohg_path", "ohg 路径", "留空则用插件数据目录 bin/ohg")),
                    col(8, tf("ohg_url", "ohg 下载地址", "留空用本仓库自带的 ohg；支持 tar.gz，{arch} 会替换为 amd64/arm64")),
                ]},
                {"component": "VRow", "content": [
                    col(8, tf("signer_url", "签名服务地址（可选）", "openhongguo-signer，内置签名失效时使用")),
                    col(4, tf("signer_token", "签名服务 token", "", "password")),
                ]},
                {"component": "VRow", "content": [col(12, {"component": "VAlert", "props": {
                    "type": "info", "variant": "tonal",
                    "text": "只存最高画质。目录结构：存储目录/分类/剧名/Season NN/剧名 - SNNENNN.mp4，并生成 tvshow.nfo 和海报。"
                            "Emby 媒体库建议只开 NFO 读取、关闭在线刮削。只增不删。"}})]},
            ],
        }]
        defaults = {
            "enabled": False, "onlyonce": False, "notify": True, "reset_state": False,
            "storage": "u115", "root": "/短剧精选", "cron": "0 */3 * * *",
            "boards": ["ranklist_prestige", "ranklist_must_watch", "ranklist_hot_play_sc"],
            "pages": 7, "max_new_series": 30, "total_limit": 0, "jobs": 4, "batch": 20,
            "by_category": True, "all_seasons": True, "update_existing": True,
            "episode_nfo": False, "episode_thumb": False, "tmp_dir": "",
            "priority": "", "ohg_path": "", "ohg_url": "", "signer_url": "", "signer_token": "",
        }
        return form, defaults

    def get_page(self) -> list[dict]:
        state = self.get_data("state") or {}
        series = state.get("series") or {}
        eps = sum(len(m.get("done") or []) for m in series.values())
        shows = len({m.get("show_dir") for m in series.values()})
        last = state.get("last_stats") or {}
        rows = [{"component": "tr", "content": [
            {"component": "td", "text": h.get("time")}, {"component": "td", "text": h.get("title")},
            {"component": "td", "text": h.get("category")}, {"component": "td", "text": str(h.get("episodes"))},
        ]} for h in (state.get("history") or [])[:30]]
        return [
            {"component": "VAlert", "props": {"type": "info", "variant": "tonal", "text":
                f"已入库 {shows} 部剧（{len(series)} 季），共 {eps} 集。上次运行：{state.get('last_run') or '无'}，"
                f"新增 {last.get('new_series', 0)} 季，上传 {last.get('episodes', 0)} 集，失败 {last.get('failed', 0)} 集。"}},
            {"component": "VTable", "props": {"density": "compact", "class": "mt-2"}, "content": [
                {"component": "thead", "content": [{"component": "tr", "content": [
                    {"component": "th", "text": "时间"}, {"component": "th", "text": "剧名"},
                    {"component": "th", "text": "分类"}, {"component": "th", "text": "集数"}]}]},
                {"component": "tbody", "content": rows},
            ]},
        ]
