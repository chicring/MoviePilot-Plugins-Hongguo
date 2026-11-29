"""
红果榜单入库的核心逻辑，不依赖 MoviePilot，便于单独测试。

流程：拉取榜单 → 解析剧集与季 → 用 ohg 下载并解密最高画质 → 交给上传器写入存储。
上传器由调用方提供（MoviePilot 存储或本地目录），只需实现 ensure_dir / upload / exists。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Optional, Protocol

# 榜单目录：内容分组 → 榜单 ID 与名称（来自 ohg rank --shorts 的输出）
BOARDS: dict[str, dict] = {
    "all": {"name": "全部", "category": None, "boards": {
        "ranklist_hot_sc": "推荐榜", "ranklist_hot_play_sc": "热播榜", "ranklist_prestige": "臻果榜",
        "ranklist_new_rank_sc": "新剧榜", "ranklist_hot_search_sc": "热搜榜",
        "ranklist_chase_update": "追更榜", "ranklist_must_watch": "必看榜", "ranklist_followed": "收藏榜"}},
    "series_album": {"name": "系列剧", "category": None, "boards": {
        "series_album_hot_sc": "推荐榜", "series_album_new_rank": "新季榜"}},
    "human": {"name": "真人剧", "category": "真人剧", "boards": {
        "human_hot_sc": "推荐榜", "human_hot_play": "热播榜", "human_new_rank": "新剧榜",
        "human_hot_search": "热搜榜", "human_must_watch": "必看榜", "human_followed": "收藏榜"}},
    "comic_series_rank": {"name": "漫剧", "category": "漫剧", "boards": {
        "comic_series_hot_rank": "推荐榜", "comic_series_hot_play": "热播榜",
        "comic_series_new_rank": "新剧榜", "comic_series_hot_search": "热搜榜"}},
    "ai_playlet": {"name": "AI剧", "category": "AI剧", "boards": {
        "ai_playlet_hot_sc": "推荐榜", "ai_playlet_hot_play": "热播榜", "ai_playlet_new_rank": "新剧榜",
        "ai_playlet_hot_search": "热搜榜", "ai_playlet_must_watch": "必看榜", "ai_playlet_followed": "收藏榜"}},
}


def board_options() -> list[dict]:
    """给配置页用的榜单选项。"""
    opts = []
    for content, grp in BOARDS.items():
        for bid, bname in grp["boards"].items():
            opts.append({"title": f"{grp['name']} · {bname}", "value": bid})
    return opts


def board_content(board_id: str) -> str:
    """榜单 ID 所属的内容分组。"""
    for content, grp in BOARDS.items():
        if board_id in grp["boards"]:
            return content
    return "all"


_BAD = re.compile(r'[\\/:*?"<>|\r\n\t]')


def safe_name(name: str) -> str:
    """去掉文件名里不允许的字符。"""
    name = _BAD.sub(" ", name or "").strip().strip(".").rstrip("：:-—_·， ")
    return re.sub(r"\s+", " ", name)[:80] or "未命名"


def parse_year(text) -> Optional[int]:
    m = re.search(r"(20\d{2}|19\d{2})-\d{2}-\d{2}", str(text or ""))
    return int(m.group(1)) if m else None


def parse_date(text) -> Optional[str]:
    m = re.search(r"((?:19|20)\d{2}-\d{2}-\d{2})", str(text or ""))
    return m.group(1) if m else None


def compress_ranges(nums: Iterable[int]) -> str:
    """[1,2,3,5] → '1-3,5'。"""
    nums = sorted(set(nums))
    out, i = [], 0
    while i < len(nums):
        j = i
        while j + 1 < len(nums) and nums[j + 1] == nums[j] + 1:
            j += 1
        out.append(f"{nums[i]}-{nums[j]}" if j > i else str(nums[i]))
        i = j + 1
    return ",".join(out)


def xml_escape(s) -> str:
    return (str(s or "").replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


class OhgError(RuntimeError):
    pass


class Ohg:
    """ohg 命令行的薄封装。"""

    def __init__(self, binary: str, config_dir: str, signer_url: str = "", signer_token: str = "",
                 timeout: int = 120):
        self.binary = binary
        self.env = dict(os.environ)
        self.env["OHG_CONFIG_DIR"] = config_dir
        if signer_url:
            self.env["OHG_SIGNER_URL"] = signer_url
        if signer_token:
            self.env["OHG_SIGNER_TOKEN"] = signer_token
        self.env["PATH"] = self.env.get("PATH", "") + ":/usr/local/bin:/usr/bin:/bin"
        self.timeout = timeout
        Path(config_dir).mkdir(parents=True, exist_ok=True)

    def run(self, args: list[str], timeout: Optional[int] = None) -> subprocess.CompletedProcess:
        p = subprocess.run([self.binary, *args], env=self.env, capture_output=True, text=True,
                           timeout=timeout or self.timeout)
        return p

    def json(self, args: list[str], retries: int = 2):
        last = ""
        for attempt in range(retries + 1):
            p = self.run([*args, "--json"])
            if p.returncode == 0 and p.stdout.strip():
                try:
                    return json.loads(p.stdout)
                except json.JSONDecodeError as e:
                    last = f"bad json: {e}"
            else:
                last = (p.stderr or p.stdout).strip()[-500:]
            time.sleep(2 * (attempt + 1))
        raise OhgError(f"ohg {' '.join(args)}: {last}")

    def rank(self, board: str, pages: int) -> list[dict]:
        content = board_content(board)
        items, cursor = [], None
        for _ in range(max(1, pages)):
            args = ["rank", "--shorts", "--content", content, "--board", board]
            if cursor:
                args += ["--cursor", cursor]
            data = self.json(args)
            for it in data.get("items") or []:
                if it.get("series_id"):
                    items.append(it)
            cursor = data.get("cursor")
            if not data.get("has_more") or not cursor:
                break
        return items

    def info(self, series_id: str) -> dict:
        data = self.json(["info", series_id])
        if isinstance(data, list):
            data = data[0] if data else {}
        return data

    def seasons(self, series_id: str) -> dict:
        return self.json(["seasons", series_id])

    def episodes(self, series_id: str) -> list[dict]:
        data = self.json(["episodes", series_id])
        return (data.get("items") if isinstance(data, dict) else data) or []

    def download(self, series_id: str, episodes: list[int], out_dir: str, jobs: int,
                 quality: str = "best", timeout: int = 3600) -> dict[int, Path]:
        """下载并解密指定分集，返回 {集号: 文件}。失败的集不在结果里。"""
        Path(out_dir).mkdir(parents=True, exist_ok=True)
        p = self.run(["download", series_id, "--episodes", compress_ranges(episodes), "--dir", out_dir,
                      "--jobs", str(jobs), "--quality", quality], timeout=timeout)
        got: dict[int, Path] = {}
        for f in Path(out_dir).glob("*.mp4"):
            m = re.search(r"(\d+)", f.stem)
            if m and int(m.group(1)) in episodes and f.stat().st_size > 0:
                got[int(m.group(1))] = f
        if not got and p.returncode != 0:
            raise OhgError((p.stderr or p.stdout).strip()[-500:])
        return got


class Uploader(Protocol):
    """存储抽象：目录用 '/' 分隔的绝对路径。"""

    def ensure_dir(self, path: str) -> None: ...

    def upload(self, local: Path, dir_path: str, name: str) -> bool: ...

    def list_names(self, dir_path: str) -> set[str]: ...


class LocalUploader:
    """本地目录实现，测试和本地存储都能用。"""

    def __init__(self, root: str):
        self.root = Path(root)

    def _p(self, path: str) -> Path:
        return self.root / path.lstrip("/")

    def ensure_dir(self, path: str) -> None:
        self._p(path).mkdir(parents=True, exist_ok=True)

    def upload(self, local: Path, dir_path: str, name: str) -> bool:
        self.ensure_dir(dir_path)
        shutil.copyfile(local, self._p(dir_path) / name)
        return True

    def list_names(self, dir_path: str) -> set[str]:
        d = self._p(dir_path)
        return {x.name for x in d.iterdir()} if d.exists() else set()


@dataclass
class Settings:
    root: str = "/短剧精选"
    boards: list[str] = field(default_factory=lambda: ["ranklist_prestige"])
    pages: int = 5
    max_new_series: int = 30          # 每次运行最多新增多少部剧，0 为不限
    total_limit: int = 0              # 入库总数上限，0 为不限
    by_category: bool = True          # 按 真人剧/漫剧/AI剧 分目录
    jobs: int = 4
    batch: int = 20                   # 每批下载多少集，控制本地临时空间
    episode_nfo: bool = False
    episode_thumb: bool = False
    update_existing: bool = True      # 已入库的剧补新集
    all_seasons: bool = True          # 同一系列的其他季一起入库
    tmp_dir: str = ""
    priority: list = field(default_factory=list)  # 优先入库的剧集 ID，不受每次新增数量限制


class Syncer:
    """一次同步运行。state 是可序列化的 dict，由调用方保存。"""

    def __init__(self, ohg: Ohg, uploader: Uploader, settings: Settings, state: dict,
                 log: Callable[[str], None] = print, save: Callable[[dict], None] = lambda s: None,
                 stop: Optional[threading.Event] = None):
        self.ohg, self.up, self.s, self.state = ohg, uploader, settings, state
        self.log, self.save = log, save
        self.stop = stop or threading.Event()
        self.state.setdefault("series", {})
        self.state.setdefault("history", [])
        self.stats = {"new_series": 0, "episodes": 0, "failed": 0}

    # ---------- 选剧 ----------
    def collect(self) -> list[tuple[str, str]]:
        """返回 [(series_id, category)]，按榜单顺序去重。"""
        seen, out = set(), []
        for board in self.s.boards:
            try:
                items = self.ohg.rank(board, self.s.pages)
            except OhgError as e:
                self.log(f"榜单 {board} 获取失败：{e}")
                continue
            cat = BOARDS.get(board_content(board), {}).get("category")
            self.log(f"榜单 {board}：{len(items)} 部")
            for it in items:
                sid = str(it["series_id"])
                if sid not in seen:
                    seen.add(sid)
                    out.append((sid, cat))
        return out

    def category_of(self, info: dict, hint: Optional[str]) -> str:
        if hint:
            return hint
        return "真人剧" if info.get("content_type") == 1 else "漫剧"

    # ---------- 剧目录 ----------
    def resolve(self, sid: str, hint: Optional[str]) -> dict:
        info = self.ohg.info(sid)
        title = info.get("title") or sid
        show, season_no, poster_url, album_id = title, 1, info.get("cover_url"), None
        siblings: list[str] = []
        show_plot = info.get("description") or ""
        if info.get("is_multi_season") or info.get("related_album_id"):
            try:
                alb = self.ohg.seasons(sid)
                album_id = alb.get("id")
                show = alb.get("title") or title
                for se in alb.get("seasons") or []:
                    if str(se.get("series_id")) == sid:
                        season_no = int(se.get("index") or 1)
                        poster_url = se.get("cover_url") or poster_url
                first = (alb.get("seasons") or [{}])[0]
                siblings = [str(x.get("series_id")) for x in alb.get("seasons") or []
                            if x.get("series_id") and str(x.get("series_id")) != sid
                            and (x.get("episode_count") or 0) > 0]
                if first.get("series_id") and str(first["series_id"]) != sid:
                    try:
                        show_plot = self.ohg.info(str(first["series_id"])).get("description") or show_plot
                    except OhgError:
                        pass
                self.state.setdefault("albums", {})
                if album_id and first.get("cover_url"):
                    self.state["albums"].setdefault(album_id, {"poster": first.get("cover_url")})
            except OhgError as e:
                self.log(f"{title}：取季信息失败，按单季处理（{e}）")
        tags = [r.get("text") for r in info.get("rows") or [] if r.get("kind") == 3 and r.get("text")]
        actors = []
        for r in info.get("rows") or []:
            if r.get("kind") == 33 and str(r.get("text", "")).startswith("演员"):
                actors = [a for a in re.split(r"\s+", r["text"].split("·", 1)[-1]) if a]
        rating = None
        for r in info.get("rows") or []:
            m = re.match(r"([\d.]+)分", str(r.get("text", ""))) if r.get("kind") == 4 else None
            if m:
                rating = m.group(1)
        cat = self.category_of(info, hint)
        show_dir = "/".join(x for x in [self.s.root.rstrip("/"),
                                         cat if self.s.by_category else None, safe_name(show)] if x)
        return {"id": sid, "title": title, "show": show, "season": season_no, "album": album_id,
                "show_dir": show_dir, "category": cat, "poster": poster_url,
                "plot": show_plot, "siblings": siblings, "tags": tags, "actors": actors, "rating": rating,
                "premiered": parse_date(info.get("created_at")), "year": parse_year(info.get("created_at")),
                "episode_count": info.get("episode_count"), "status": info.get("status"),
                "done": [], "added": time.strftime("%Y-%m-%d %H:%M:%S")}

    def season_dir(self, meta: dict) -> str:
        return f"{meta['show_dir']}/Season {int(meta['season']):02d}"

    def ep_name(self, meta: dict, n: int) -> str:
        return f"{safe_name(meta['show'])} - S{int(meta['season']):02d}E{n:03d}"

    # ---------- 元数据 ----------
    def tvshow_nfo(self, meta: dict) -> str:
        lines = ["<?xml version=\"1.0\" encoding=\"utf-8\" standalone=\"yes\"?>", "<tvshow>",
                 f"  <title>{xml_escape(meta['show'])}</title>",
                 f"  <plot>{xml_escape(meta['plot'])}</plot>",
                 f"  <studio>红果短剧</studio>",
                 f"  <uniqueid type=\"hongguo\" default=\"true\">{xml_escape(meta.get('album') or meta['id'])}</uniqueid>"]
        if meta.get("premiered"):
            lines.append(f"  <premiered>{meta['premiered']}</premiered>")
        if meta.get("year"):
            lines.append(f"  <year>{meta['year']}</year>")
        if meta.get("rating"):
            lines.append(f"  <rating>{meta['rating']}</rating>")
        for g in meta.get("tags") or []:
            lines.append(f"  <genre>{xml_escape(g)}</genre>")
        lines.append(f"  <tag>{xml_escape(meta['category'])}</tag>")
        for a in meta.get("actors") or []:
            lines.append(f"  <actor><name>{xml_escape(a)}</name></actor>")
        lines.append("  <lockdata>true</lockdata>")
        lines.append("</tvshow>")
        return "\n".join(lines) + "\n"

    def episode_nfo(self, meta: dict, ep: dict) -> str:
        n = int(ep["number"])
        rt = max(1, round((ep.get("duration_seconds") or 0) / 60))
        return ("<?xml version=\"1.0\" encoding=\"utf-8\" standalone=\"yes\"?>\n<episodedetails>\n"
                f"  <title>{xml_escape(ep.get('title') or f'第{n}集')}</title>\n"
                f"  <season>{int(meta['season'])}</season>\n  <episode>{n}</episode>\n"
                f"  <runtime>{rt}</runtime>\n  <lockdata>true</lockdata>\n</episodedetails>\n")

    def fetch_image(self, url: str, dst: Path) -> bool:
        """下载图片并统一转成 jpg（红果封面有 heic）。"""
        if not url:
            return False
        raw = dst.with_suffix(".src")
        try:
            import urllib.request
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=30) as r, open(raw, "wb") as f:
                shutil.copyfileobj(r, f)
            p = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(raw), "-frames:v", "1",
                                "-q:v", "2", str(dst)], capture_output=True, timeout=60)
            return p.returncode == 0 and dst.exists() and dst.stat().st_size > 0
        except Exception as e:  # noqa: BLE001
            self.log(f"封面下载失败：{e}")
            return False
        finally:
            raw.unlink(missing_ok=True)

    @staticmethod
    def make_landscape(src: Path, dst: Path, frame_time: Optional[float] = None) -> bool:
        """做 1920x1080 横图：横向素材直接缩放裁切；竖向素材用模糊放大的自身做底、原图居中。"""
        inp = ["-i", str(src)] if frame_time is None else ["-ss", f"{frame_time:.2f}", "-i", str(src)]
        probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                "stream=width,height", "-of", "csv=p=0", str(src)],
                               capture_output=True, text=True, timeout=30)
        try:
            w, h = [int(x) for x in probe.stdout.strip().split(",")[:2]]
        except ValueError:
            return False
        if w >= h:
            vf = ["-vf", "scale=1920:1080:force_original_aspect_ratio=increase,crop=1920:1080"]
        else:
            vf = ["-filter_complex",
                  "[0:v]split[a][b];[a]scale=1920:1080:force_original_aspect_ratio=increase,crop=1920:1080,"
                  "gblur=sigma=40,eq=brightness=-0.12[bg];[b]scale=-2:1080[fg];[bg][fg]overlay=(W-w)/2:0"]
        p = subprocess.run(["ffmpeg", "-v", "error", "-y", *inp, *vf, "-frames:v", "1", "-q:v", "3", str(dst)],
                           capture_output=True, timeout=120)
        return p.returncode == 0 and dst.exists() and dst.stat().st_size > 0

    def write_landscape(self, meta: dict, work: Path, existing: set[str], episode: Optional[Path] = None) -> None:
        """补 landscape.jpg（缩略图）和 fanart.jpg（背景图），Emby 横版位置不再空着。"""
        if "landscape.jpg" in existing and "fanart.jpg" in existing:
            return
        poster = work / "poster_src.jpg"
        album_poster = (self.state.get("albums", {}).get(meta.get("album") or "", {}) or {}).get("poster")
        have_poster = poster.exists() or self.fetch_image(album_poster or meta.get("poster"), poster)
        if "landscape.jpg" not in existing and have_poster:
            f = work / "landscape.jpg"
            if self.make_landscape(poster, f):
                self.up.upload(f, meta["show_dir"], "landscape.jpg")
                existing.add("landscape.jpg")
        if "fanart.jpg" not in existing:
            f = work / "fanart.jpg"
            ok = False
            if episode and episode.exists():
                dur = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
                                      "csv=p=0", str(episode)], capture_output=True, text=True, timeout=30)
                try:
                    t = min(30.0, float(dur.stdout.strip()) * 0.4)
                except ValueError:
                    t = 5.0
                ok = self.make_landscape(episode, f, frame_time=t)
            if not ok and have_poster:
                ok = self.make_landscape(poster, f)
            if ok:
                self.up.upload(f, meta["show_dir"], "fanart.jpg")
                existing.add("fanart.jpg")

    def write_show_meta(self, meta: dict, work: Path, existing: set[str]) -> None:
        self.up.ensure_dir(meta["show_dir"])
        if "tvshow.nfo" not in existing:
            f = work / "tvshow.nfo"
            f.write_text(self.tvshow_nfo(meta), encoding="utf-8")
            self.up.upload(f, meta["show_dir"], "tvshow.nfo")
        album_poster = (self.state.get("albums", {}).get(meta.get("album") or "", {}) or {}).get("poster")
        if "poster.jpg" not in existing:
            f = work / "poster.jpg"
            if self.fetch_image(album_poster or meta.get("poster"), f):
                self.up.upload(f, meta["show_dir"], "poster.jpg")
        if meta["season"] > 1 or meta.get("album"):
            sdir = self.season_dir(meta)
            self.up.ensure_dir(sdir)
            name = f"season{int(meta['season']):02d}-poster.jpg"
            if name not in existing and meta.get("poster"):
                f = work / name
                if self.fetch_image(meta["poster"], f):
                    self.up.upload(f, meta["show_dir"], name)

    # ---------- 同步一部剧 ----------
    def sync_series(self, meta: dict) -> int:
        sid = meta["id"]
        eps = [e for e in self.ohg.episodes(sid) if e.get("playable", True) and e.get("number")]
        done = set(int(x) for x in meta.get("done") or [])
        sdir = self.season_dir(meta)
        self.up.ensure_dir(sdir)
        try:
            remote = self.up.list_names(sdir)
        except Exception:  # noqa: BLE001
            remote = set()
        for e in eps:
            if f"{self.ep_name(meta, int(e['number']))}.mp4" in remote:
                done.add(int(e["number"]))
        todo = [e for e in eps if int(e["number"]) not in done]
        meta["episode_count"] = max(len(eps), meta.get("episode_count") or 0)
        if not todo:
            meta["done"] = sorted(done)
            if not meta.get("landscape"):
                work = Path(tempfile.mkdtemp(prefix=f"hg_{sid}_", dir=Path(self.s.tmp_dir or tempfile.gettempdir())))
                try:
                    existing = self.up.list_names(meta["show_dir"])
                    self.write_landscape(meta, work, existing)
                    meta["landscape"] = "landscape.jpg" in existing and "fanart.jpg" in existing
                except Exception as e:  # noqa: BLE001
                    self.log(f"{meta['title']} 横图生成失败：{e}")
                finally:
                    shutil.rmtree(work, ignore_errors=True)
            return 0
        base = Path(self.s.tmp_dir or tempfile.gettempdir())
        work = Path(tempfile.mkdtemp(prefix=f"hg_{sid}_", dir=base))
        uploaded = 0
        try:
            try:
                show_existing = self.up.list_names(meta["show_dir"])
            except Exception:  # noqa: BLE001
                show_existing = set()
            self.write_show_meta(meta, work, show_existing)
            show_existing = set(show_existing)
            by_no = {int(e["number"]): e for e in todo}
            nos = sorted(by_no)
            for i in range(0, len(nos), max(1, self.s.batch)):
                if self.stop.is_set():
                    break
                chunk = nos[i:i + self.s.batch]
                d = work / f"b{i}"
                try:
                    got = self.ohg.download(sid, chunk, str(d), self.s.jobs)
                except (OhgError, subprocess.TimeoutExpired) as e:
                    self.log(f"{meta['title']}：下载 {compress_ranges(chunk)} 失败：{e}")
                    self.stats["failed"] += len(chunk)
                    continue
                self.stats["failed"] += len(set(chunk) - set(got))
                if got and not meta.get("landscape"):
                    try:
                        self.write_landscape(meta, work, show_existing, episode=got[min(got)])
                        meta["landscape"] = "landscape.jpg" in show_existing and "fanart.jpg" in show_existing
                    except Exception as e:  # noqa: BLE001
                        self.log(f"{meta['title']} 横图生成失败：{e}")
                for n in sorted(got):
                    name = self.ep_name(meta, n)
                    ok = self.up.upload(got[n], sdir, f"{name}.mp4")
                    got[n].unlink(missing_ok=True)
                    if not ok:
                        self.log(f"{meta['title']} 第{n}集上传失败")
                        self.stats["failed"] += 1
                        continue
                    if self.s.episode_nfo:
                        f = d / f"{name}.nfo"
                        f.write_text(self.episode_nfo(meta, by_no[n]), encoding="utf-8")
                        self.up.upload(f, sdir, f.name)
                    if self.s.episode_thumb and by_no[n].get("cover_url"):
                        f = d / f"{name}-thumb.jpg"
                        if self.fetch_image(by_no[n]["cover_url"], f):
                            self.up.upload(f, sdir, f.name)
                    done.add(n)
                    uploaded += 1
                    self.stats["episodes"] += 1
                meta["done"] = sorted(done)
                self.save(self.state)
                shutil.rmtree(d, ignore_errors=True)
        finally:
            shutil.rmtree(work, ignore_errors=True)
        meta["done"] = sorted(done)
        meta["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
        return uploaded

    # ---------- 一次运行 ----------
    def run(self) -> dict:
        self.state["run_id"] = time.strftime("%Y%m%d%H%M%S")
        series = self.state["series"]
        prio = [(str(sid), None) for sid in dict.fromkeys(self.s.priority) if str(sid) not in series]
        if prio:
            self.log(f"优先入库 {len(prio)} 部：{', '.join(x for x, _ in prio)}")
        candidates = self.collect()
        pset = {x for x, _ in prio}
        new = [(sid, cat) for sid, cat in candidates if sid not in series and sid not in pset]
        if self.s.max_new_series > 0:
            new = new[: self.s.max_new_series]
        if self.s.total_limit > 0:
            new = new[: max(0, self.s.total_limit - len(series))]
        new = prio + new
        self.log(f"榜单共 {len(candidates)} 部，已入库 {len(series)} 部，本次新增 {len(new)} 部")
        # 优先入库的剧最先处理：没入库的先入库，入库了但没下完的先续传
        prio_ids = {str(x) for x in self.s.priority}
        for sid, cat in prio:
            if self.stop.is_set():
                break
            if sid not in series:
                self._add_new(sid, cat, series)
        prio_family = set(prio_ids)
        for sid in prio_ids:
            prio_family.update((series.get(sid) or {}).get("siblings") or [])
        if self.s.update_existing:
            for sid, meta in list(series.items()):
                if self.stop.is_set():
                    break
                if sid in prio_family:
                    self._update_one(meta)
        if self.s.all_seasons:
            # 上次中断时可能有同系列的季还没登记，补上
            for sid, meta in list(series.items()):
                for sib in meta.get("siblings") or []:
                    if self.stop.is_set() or sib in series:
                        continue
                    try:
                        m = self.resolve(sib, meta["category"])
                    except OhgError:
                        continue
                    m["show_dir"] = meta["show_dir"]
                    series[sib] = m
                    self.save(self.state)
        if self.s.update_existing:
            for sid, meta in sorted(series.items(), key=lambda kv: kv[0] not in prio_family):
                if self.stop.is_set():
                    break
                self._update_one(meta)
        for sid, cat in new:
            if self.stop.is_set():
                break
            if sid in series:
                continue
            self._add_new(sid, cat, series)
        self.state["last_run"] = time.strftime("%Y-%m-%d %H:%M:%S")
        self.state["last_stats"] = self.stats
        self.save(self.state)
        return self.stats

    def _add_new(self, sid: str, cat, series: dict) -> None:
        try:
            meta = self.resolve(sid, cat)
        except OhgError as e:
            self.log(f"{sid} 取详情失败：{e}")
            return
        batch = [meta]
        if self.s.all_seasons:
            for sib in meta.get("siblings") or []:
                if sib in series or self.stop.is_set():
                    continue
                try:
                    batch.append(self.resolve(sib, meta["category"]))
                except OhgError as e:
                    self.log(f"{meta['show']} 其他季 {sib} 取详情失败：{e}")
        for m in batch:
            if self.stop.is_set():
                break
            m["show_dir"] = meta["show_dir"]
            m["added_run"] = self.state["run_id"]
            series[m["id"]] = m
            self.stats["new_series"] += 1
            n = self.sync_series(m)
            self.log(f"入库 {m['show']} 第{m['season']}季：{n} 集 → {self.season_dir(m)}")
            self._history(m, n)
            self.save(self.state)

    def _update_one(self, meta: dict) -> None:
        if meta.get("updated") and meta.get("added_run") == self.state.get("run_id"):
            return
        if meta.get("status") == 1 and meta.get("landscape") \
                and len(meta.get("done") or []) >= (meta.get("episode_count") or 1):
            return
        try:
            n = self.sync_series(meta)
        except OhgError as e:
            self.log(f"{meta['title']} 更新失败：{e}")
            return
        if n:
            self.log(f"更新 {meta['show']} 第{meta['season']}季：+{n} 集")
            self._history(meta, n)
        self.save(self.state)

    def _history(self, meta: dict, n: int) -> None:
        h = self.state["history"]
        h.insert(0, {"time": time.strftime("%m-%d %H:%M"), "title": meta["title"],
                     "category": meta["category"], "episodes": n})
        del h[50:]
