import errno
import hashlib
import json
import shutil
from contextlib import contextmanager
import logging
import os
import random
import re
import struct
import subprocess
import unicodedata
from collections import defaultdict, deque
from datetime import datetime
from decimal import Decimal
from difflib import SequenceMatcher
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo

from bilibili_api.ass import _export_ass_from_xml
from yt_dlp import YoutubeDL

DEFAULT_LARGE_GIB = 10
TZ = ZoneInfo("Asia/Shanghai")


def day(ts):
    return datetime.fromtimestamp(ts, TZ).date().isoformat()


def clean(s):
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f%]', "_", s).strip(" .")
    if re.fullmatch(
        r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³]",
        s.partition(".")[0].rstrip(),
        re.I,
    ):
        s = "_" + s
    return s.encode()[:155].decode(errors="ignore").rstrip(" .") or "未命名"


def names(info, p):
    stamp = publication_prefix(info["pubdate"])
    base = f"{stamp}_{clean(info['title'])}"
    multi = len(info["pages"]) > 1
    if multi:
        stamp = stamp[:5] + str(p["page"]).zfill(2)
    stem = f"{stamp}_{clean(p['part'])}_P{p['page']:02}" if multi else base
    return (
        Path(clean(info["owner"]["name"])) / base,
        stem,
    )


def comment_key(text):
    key = unicodedata.normalize("NFKC", text).casefold()
    key = re.sub(r"\s+|[!?,。．，、~…！？]+$", "", key.strip())
    return re.sub(r"([哈啊哦嘿呜嘻])\1{2,}", r"\1\1", key) or text


def fold_comments(tree, mode):
    # Work on a temporary rendering copy. Keep metadata and advanced modes intact.
    root = tree.getroot()
    groups = defaultdict(deque)
    counts = {}
    dropped = set()
    timed = []
    for node in root.findall("d"):
        fields = node.get("p", "").split(",")
        if (
            len(fields) < 2
            or fields[1] not in ("1", "2", "3", "4", "5", "6")
            or not node.text
        ):
            continue
        if not re.fullmatch(r"\d+(?:\.\d+)?", fields[0]):
            continue
        timed.append((Decimal(fields[0]), node))
    for at, node in sorted(timed, key=lambda pair: pair[0]):
        key = comment_key(node.text) if mode == "similar" else node.text
        fuzzy = mode == "similar" and 10 <= len(key) <= 200
        bucket = (
            (key[:2], tuple(re.findall(r"\d+|[不没无非否未别勿莫错真假]", key)))
            if fuzzy
            else key
        )
        candidates = groups[bucket]
        while candidates and at - candidates[0][0] > 60:
            candidates.popleft()
        best = None
        score = 0.90
        for _, prev, first in candidates:
            if prev == key:
                best = first
                break
            if fuzzy and abs(len(prev) - len(key)) <= 2:
                ratio = SequenceMatcher(None, prev, key, autojunk=False).ratio()
                if ratio >= score:
                    best, score = first, ratio
        if best is None:
            candidates.append((at, key, node))
        else:
            counts[best] = counts.get(best, 1) + 1
            dropped.add(node)
    for node, n in counts.items():
        node.text += f"（{n}）"
    root[:] = [node for node in root if node not in dropped]
    return len(dropped)


def convert(src, dst, mode="similar"):
    with TemporaryDirectory(dir=Path(dst).parent) as folder:
        tmp = Path(folder) / "render.ass"
        if mode != "off":
            tree = ET.parse(src)
            if fold_comments(tree, mode):
                src = Path(folder) / "render.xml"
                tree.write(src, encoding="utf-8", xml_declaration=True)
        _export_ass_from_xml(
            str(src), str(tmp), (1920, 1080), "Microsoft YaHei", 40, 0.85, 8, 5
        )
        tmp.replace(dst)


def select(formats, codec):
    def video(f):
        return (
            f.get("quality") or 0,
            f.get("height") or 0,
            f.get("fps") or 0,
            str(f.get("vcodec"))
            .lower()
            .startswith(
                {
                    "HEVC": ("hev", "hvc", "h265"),
                    "AV1": ("av01", "av1"),
                    "AVC": ("avc", "h264"),
                }[codec]
            ),
            f.get("tbr") or 0,
        )

    def audio(f):
        a = str(f.get("acodec")).lower()
        return (
            int("flac" in a or "30251" in f["format_id"]),
            int(a.startswith(("ec-3", "eac3")) or "30250" in f["format_id"]),
            f.get("tbr") or 0,
        )

    vs = [f for f in formats if f.get("vcodec") != "none"]
    aa = [f for f in formats if f.get("vcodec") == "none"]
    if not vs:
        raise ValueError("没有视频流")
    v = max(vs, key=video)
    if aa and v.get("acodec") == "none":
        return [v, max(aa, key=audio)]
    if v.get("acodec") == "none":
        raise ValueError("没有音频流")
    return [v]


class Quiet:
    def debug(self, *a, **kw):
        pass

    warning = error = debug


def mux(files, out):
    args = ["ffmpeg", "-nostdin", "-loglevel", "error", "-y"]
    for f in files:
        args += ["-i", str(f)]
    args += [
        "-map",
        "0:v:0",
        "-map",
        f"{len(files) - 1}:a:0",
        "-c",
        "copy",
        "-strict",
        "-2",
        str(out),
    ]
    subprocess.run(args, check=True, capture_output=True)


class LargeStream(Exception):
    pass


def stream_size(streams, seconds):
    return sum(
        max(
            f.get("filesize") or 0,
            f.get("filesize_approx") or 0,
            (f.get("tbr") or 0) * 125 * seconds,
        )
        for f in streams
    )


@contextmanager
def partial_dir(parent, platform, *identity):
    """Keep partial streams on the destination volume until publication succeeds."""
    key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:32]
    folder = Path(parent) / (".bilicron-" + platform + "-" + key)
    folder.mkdir(mode=0o700, exist_ok=True)
    if folder.is_symlink() or any(p.is_symlink() for p in folder.rglob("*")):
        raise ValueError("续传目录包含链接")
    try:
        yield folder
    except BaseException:
        try:
            folder.rmdir()
        except OSError:
            pass
        raise
    else:
        shutil.rmtree(folder, ignore_errors=True)


def download(
    bv,
    page,
    dest,
    cookies,
    codec,
    episode_id=None,
    expected=0,
    approved=False,
    large_gib=DEFAULT_LARGE_GIB,
    cid=None,
):
    blocked = 0

    def checked_formats(ctx):
        nonlocal blocked
        streams = select(ctx["formats"], codec)
        size = stream_size(streams, ctx.get("duration") or expected)
        if size >= large_gib * 1024**3 and not approved:
            blocked = size
            raise LargeStream(size)
        return iter(streams)

    with partial_dir(dest.parent, "bili", bv, page, cid, episode_id, codec) as folder:
        _download_streams(
            folder,
            dest,
            cookies,
            checked_formats,
            bv,
            page,
            episode_id,
            expected,
            lambda: blocked,
        )


def _download_streams(
    folder, dest, cookies, checked_formats, bv, page, episode_id, expected, blocked_size
):
    prefix = "stream-"
    try:
        opts = dict(
            noplaylist=True,
            continuedl=True,
            nopart=False,
            skip_unavailable_fragments=False,
            quiet=True,
            logger=Quiet(),
            socket_timeout=40,
            retries=1,
            fragment_retries=1,
            retry_sleep_functions={
                "http": lambda n: random.uniform(12, 30),
                "fragment": lambda n: random.uniform(12, 30),
            },
            concurrent_fragment_downloads=1,
            sleep_interval_requests=random.uniform(1, 3),
            format=checked_formats,
            fixup="never",
            outtmpl=str(folder).replace("%", "%%")
            + "/"
            + prefix
            + "%(format_id)s.%(ext)s",
        )
        with YoutubeDL(opts) as y:
            if cookies.exists():
                y.cookiejar.load(str(cookies))
            info = y.extract_info(
                f"https://www.bilibili.com/bangumi/play/ep{episode_id}"
                if episode_id
                else f"https://www.bilibili.com/video/{bv}/?p={page}",
                download=True,
            )
            files = [x["filepath"] for x in info["requested_downloads"]]
            for stream in info["requested_downloads"]:
                size = stream.get("filesize")
                path = Path(stream["filepath"])
                if (
                    size
                    and stream.get("protocol") in ("http", "https")
                    and path.stat().st_size != size
                ):
                    if path.parent == folder and path.name.startswith(prefix):
                        path.unlink()
                    raise ValueError("流文件大小不符，下次仅重试异常流")
        out = folder / (prefix + "final" + dest.suffix)
        mux(files, out)
        if expected:
            actual = float(
                subprocess.check_output(
                    [
                        "ffprobe",
                        "-v",
                        "error",
                        "-show_entries",
                        "format=duration",
                        "-of",
                        "csv=p=0",
                        str(out),
                    ],
                    timeout=30,
                )
            )
            if abs(actual - expected) > max(2, expected * 0.02):
                raise ValueError("视频时长与投稿不一致，暂不归档")
        out.replace(dest)
    except Exception:
        if blocked_size():
            raise LargeStream(blocked_size()) from None
        raise


def publication_prefix(ts):
    return datetime.fromtimestamp(ts, TZ).strftime("%Y%m%d")[3:] + "01"


def stamp_file(path, ts):
    # Samba DOSATTRIB v5 has a separate Windows creation time (NTTIME).
    # Preserve flags, attributes and unsupported records. Never alter birth time on disk.
    if path.is_symlink() or not path.is_file():
        return
    ns = int(ts) * 10**9
    st = path.stat()
    if st.st_mtime_ns != ns:
        os.utime(path, ns=(st.st_atime_ns, ns), follow_symlinks=os.name == "nt")
    if not hasattr(os, "getxattr"):
        return
    key = "user.DOSATTRIB"
    try:
        raw = os.getxattr(path, key, follow_symlinks=False)
    except OSError as ex:
        if ex.errno != errno.ENODATA:
            return
        raw = struct.pack("<HHIIIQ", 0, 5, 5, 17, 32, 0)
    if len(raw) != 24 or raw[:8] != struct.pack("<HHI", 0, 5, 5):
        return
    data = bytearray(raw)
    data[8] |= 16
    struct.pack_into("<Q", data, 16, (int(ts) + 11644473600) * 10000000)
    if data != raw:
        try:
            os.setxattr(path, key, bytes(data), follow_symlinks=False)
        except OSError as exc:
            logging.getLogger("bilicron").warning("共享创建时间写入失败 %s", exc.errno)


def stamp_media(movie, ts):
    if not ts or movie.resolve() != movie:
        return
    for ext in (movie.suffix, ".xml", ".ass", ".jpg", ".png"):
        try:
            stamp_file(movie.with_suffix(ext), ts)
        except OSError as exc:
            logging.getLogger("bilicron").warning("发布时间写入失败 %s", exc.errno)
