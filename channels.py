"""Public creator feeds, isolated from both account integrations."""

import asyncio
import notifications
import http.cookiejar
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
from contextlib import closing
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit
from xml.etree import ElementTree as ET

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

import creator_rules as rules
import pacing
from douyin import Problem


async def delay():
    await pacing.yt.interval()


from media import clean, publication_prefix, stamp_file, partial_dir

router = APIRouter(prefix="/channels")
dbfile = Path("data/channels.sqlite")
root = Path(os.getenv("CHANNELS_ROOT", "channel-downloads")).absolute()
job = None
message = "等待检查"


def proxy_address():
    path = dbfile.parent / "youtube.proxy"
    return (
        path.read_text().strip() if path.is_file() else os.getenv("YOUTUBE_PROXY", "")
    )


class ProxySettings(BaseModel):
    address: str = Field(max_length=512)


@router.get("/proxy")
async def proxy_config():
    value = proxy_address()
    return {"address": value if "@" not in value else ""}


@router.post("/proxy/{action}")
async def configure_proxy(action: str, item: ProxySettings):
    if busy():
        raise HTTPException(409, "请等频道任务完成后再操作")
    value = item.address.strip()
    if value:
        try:
            url = urlsplit(value)
            if (
                url.scheme not in ("http", "https", "socks5")
                or not url.port
                or not url.hostname
                or url.username is not None
                or url.path not in ("", "/")
                or url.query
                or url.fragment
                or re.search(r"[\s\\?#]", value)
            ):
                raise ValueError
        except ValueError:
            raise HTTPException(400, "请填写协议、主机及端口，不含账号密码或路径")
    async with sync_lock:
        if action == "save":
            dbfile.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=dbfile.parent) as td:
                tmp = Path(td) / "proxy"
                tmp.write_text(value)
                tmp.chmod(0o600)
                tmp.replace(dbfile.parent / "youtube.proxy")
            return "已保存 YouTube 代理" if value else "YouTube 已改为直连"
        if action != "test":
            raise HTTPException(404)
        try:
            async with httpx.AsyncClient(
                proxy=value or None, trust_env=False, timeout=10
            ) as client:
                response = await client.get("https://www.youtube.com/generate_204")
                if response.status_code == 204:
                    return "YouTube 连接成功"
        except (httpx.HTTPError, ValueError, ImportError, OSError):
            pass
        raise HTTPException(400, "YouTube 连接失败，请检查地址和网络")


class Creator(BaseModel):
    link: str = Field(min_length=1, max_length=512)
    limit: int = Field(1, ge=1, le=15)
    rule: rules.Rule | None = None
    confirm: bool = False


def query(q, *args):
    with closing(sqlite3.connect(dbfile)) as db, db:
        db.row_factory = sqlite3.Row
        db.executescript("""
        create table if not exists creators(k text primary key,name text,n integer,enabled integer,last text,latest integer);
        create table if not exists entries(k text,id text,title text,ts integer,path text,primary key(k,id));
        create table if not exists formats(id text primary key,kind text);
        """)
        return [dict(r) for r in db.execute(q, args)]


def library():
    return rules.Library(query, root, "yt")


async def execute(*cmd, timeout=60):
    p = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        out, err = await asyncio.wait_for(p.communicate(), timeout)
        if p.returncode:
            if pacing.limited(err.decode("utf8", "replace")):
                pacing.yt.suspend()
                pacing.yt.check()
            raise Problem("解析或下载失败，请核对网络及视频权限")
        return out.decode("utf8", "replace").strip()
    finally:
        if p.returncode is None:
            p.kill()
            await p.wait()


async def ydl(*args, timeout=45):
    pacing.yt.check()
    return await execute(
        sys.executable,
        "-X",
        "utf8",
        "-m",
        "yt_dlp",
        "--ignore-config",
        "--no-cache-dir",
        "--no-warnings",
        "--socket-timeout",
        "15",
        "--retries",
        "1",
        "--concurrent-fragments",
        "1",
        "--fragment-retries",
        "1",
        "--retry-sleep",
        "10",
        "--sleep-requests",
        "1.5",
        "--js-runtimes",
        "node",
        "--proxy",
        proxy_address(),
        *args,
        timeout=timeout,
    )


async def resolve(value):
    value = value.strip()
    if re.fullmatch(r"UC[\w-]{22}", value):
        return "yt:" + value
    if value.startswith("@"):
        value = "https://www.youtube.com/" + value
    url = urlsplit(value if "://" in value else "https://" + value)
    path = unquote(url.path).strip("/")
    if url.hostname in {"youtube.com", "www.youtube.com", "m.youtube.com"}:
        head = path.split("/")[0]
        if re.fullmatch(r"@[\w.-]{1,100}", head):
            uid = await ydl(
                "--flat-playlist",
                "--playlist-end",
                "1",
                "--print",
                "playlist:channel_id",
                "https://www.youtube.com/" + quote(head, safe="@"),
            )
            ids = {
                line.strip()
                for line in uid.splitlines()
                if re.fullmatch(r"UC[A-Za-z0-9_-]{22}", line.strip())
            }
            if len(ids) == 1:
                uid = ids.pop()
        else:
            uid = path.split("/")[1] if path.startswith("channel/") else ""
        if re.fullmatch(r"UC[A-Za-z0-9_-]{22}", uid):
            return "yt:" + uid
    raise Problem("请使用 YouTube 频道主页、@账号或频道 ID")


def youtube_feed(data, uid, formats=None):
    doc = ET.fromstring(data)
    videos = []
    for item in doc.findall("{*}entry"):
        vid = item.findtext("{*}videoId", "")
        if item.findtext("{*}channelId") != uid or not re.fullmatch(r"[\w-]{11}", vid):
            continue
        ts = int(datetime.fromisoformat(item.findtext("{*}published")).timestamp())
        if formats is not None:
            href = next(
                (
                    n.get("href", "")
                    for n in item.findall("{*}link")
                    if n.get("rel", "alternate") == "alternate"
                ),
                "",
            )
            formats[vid] = (
                "shorts" if urlsplit(href).path.startswith("/shorts/") else "videos"
            )
        videos.append((vid, item.findtext("{*}title") or vid, ts))
    return doc.findtext("{*}title"), videos


async def read_feed(k):
    _, uid = k.split(":")
    url = "https://www.youtube.com/feeds/videos.xml?channel_id=" + uid
    async with httpx.AsyncClient(
        timeout=25, proxy=proxy_address() or None, trust_env=False
    ) as http:
        r = await http.get(url)
        r.raise_for_status()
        formats = {}
        name, entries = youtube_feed(r.content, uid, formats)
        for vid, kind in formats.items():
            query("insert or replace into formats values(?,?)", vid, kind)
    if not name or not entries:
        raise Problem("未读到该作者的公开投稿，请检查主页或稍后重试")
    return name, sorted(entries, key=lambda x: x[2], reverse=True)


@pacing.yt.download
async def download(k, name, vid, title, ts):
    site = k.split(":")[0]
    url = "https://www.youtube.com/watch?v=" + vid
    base = root / "YouTube" / (library().rule(k).subdir or clean(name))
    if base.resolve() != base:
        raise Problem("存储目录异常")
    base.mkdir(parents=True, exist_ok=True)
    dst = base / (publication_prefix(ts) + "_" + clean(title) + ".mkv")
    with partial_dir(base, "yt", k, vid) as cache:
        file = cache / "clip.mkv"
        if not file.is_file():
            await fetch_streams(cache, site, url, k, vid)
        if not file.is_file():
            raise Problem("暂无可用媒体或超出大小限制")
        try:
            streams = await execute(
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "stream=codec_type",
                "-of",
                "csv=p=0",
                str(file),
            )
            if "audio" not in streams or "video" not in streams:
                raise Problem("音视频校验失败")
            duration_file = cache / "duration"
            if duration_file.is_file():
                expected = float(duration_file.read_text())
                actual = float(
                    await execute(
                        "ffprobe",
                        "-v",
                        "error",
                        "-show_entries",
                        "format=duration",
                        "-of",
                        "csv=p=0",
                        str(file),
                    )
                )
                if expected and abs(actual - expected) > max(3, expected * 0.02):
                    raise Problem("视频时长不符，暂不归档")
        except (Problem, ValueError):
            file.unlink()
            raise
        stamp_file(file, ts)
        for candidate in (dst, dst.with_stem(dst.stem + "_" + vid)):
            if candidate.is_symlink():
                continue
            if candidate.exists():
                if not file.samefile(candidate):
                    continue
            else:
                os.link(file, candidate)
            library().record(vid, k, title, ts, str(candidate))
            query(
                "update entries set path=? where k=? and id=?", str(candidate), k, vid
            )
            return str(candidate)
        raise Problem("同名文件冲突")


async def fetch_streams(cache, site, url, k, vid):
    args = []
    cookie = dbfile.parent / (site + ".cookies.txt")
    with tempfile.TemporaryDirectory(dir=dbfile.parent) as private:
        if cookie.is_file() and not cookie.is_symlink():
            copy = Path(private) / "cookies.txt"
            shutil.copyfile(cookie, copy)
            args = ["--cookies", str(copy)]
        info = json.loads(
            await ydl(*args, "--no-playlist", "--dump-single-json", url, timeout=120)
        )
        if (
            info.get("id") != vid
            or info.get("channel_id") != k[3:]
            or info.get("is_live")
            or info.get("is_upcoming")
        ):
            raise Problem("作品与频道不匹配或尚未发布")
        duration = info.get("duration") or 0
        (cache / "duration").write_text(str(duration))
        size = sum(
            fmt.get("filesize")
            or fmt.get("filesize_approx")
            or (fmt.get("tbr") or 0) * 125 * duration
            for fmt in info.get("requested_formats") or [info]
        )
        library().guard(vid, duration, size)
        formats = info.get("requested_formats") or [info]
        variant = [
            (f.get("format_id"), f.get("filesize"), f.get("protocol")) for f in formats
        ]
        metadata = Path(private) / "media.json"
        metadata.write_text(json.dumps(info), encoding="utf8")
        await delay()
        with partial_dir(cache, "streams", variant) as streams_dir:
            tmp = str(streams_dir)
            await ydl(
                *args,
                "--continue",
                "--part",
                "--abort-on-unavailable-fragments",
                "--load-info-json",
                str(metadata),
                "--no-playlist",
                "--quiet",
                "--no-progress",
                "--match-filter",
                "!is_live & !is_upcoming",
                "--merge-output-format",
                "mkv",
                "--remux-video",
                "mkv",
                "-P",
                tmp,
                "-o",
                "clip.%(ext)s",
                timeout=3600,
            )
            (streams_dir / "clip.mkv").replace(cache / "clip.mkv")


def eligible(rule, vid, title, ts):
    return rule.accepts(title, ts) and (
        rule.mode == "all"
        or bool(query("select 1 from formats where id=? and kind=?", vid, rule.mode))
    )


def enqueue(k, name, n, entries):
    rule = library().rule(k)
    n = rule.count(n)
    first = not query("select 1 from creators where k=?", k)
    if first:
        query(
            "insert into creators values(?,?,?,1,'等待下载',?)",
            k,
            name,
            n,
            entries[0][2],
        )
    else:
        query("update creators set name=?,latest=? where k=?", name, entries[0][2], k)
    # Remember the initial backlog without downloading it on subsequent checks.
    initial = query("select max(ts) as t from entries where k=?", k)[0]["t"]
    hits = 0
    for vid, title, ts in entries:
        match = eligible(rule, vid, title, ts)
        skip = not match or (hits >= n if initial is None else ts < initial)
        hits += int(match)
        query(
            "insert or ignore into entries values(?,?,?,?,?)",
            k,
            vid,
            title,
            ts,
            "-" if skip else "",
        )


async def run(creator=None, resume=False):
    global message
    try:
        lib = library()
        if creator:
            k = await resolve(creator.link)
            await delay()
            name, entries = await read_feed(k)
            if not query("select 1 from creators where k=?", k):
                lib.initialize(k, creator.rule, creator.confirm)
            enqueue(k, name, creator.limit, entries)
            query("update creators set enabled=1 where k=?", k)
            rows = [dict(k=k, name=name, n=creator.limit)]
        else:
            rows = query(
                "select * from creators where enabled=1"
                + (
                    " and exists(select 1 from entries where entries.k=creators.k and path='')"
                    if resume
                    else ""
                )
            )
        successful = errors = 0
        for row in rows:
            k = row["k"]
            rule = lib.rule(k)
            if rule.blocked:
                continue
            message = "检查中 · " + row["name"]
            try:
                name = row["name"]
                feed_ok = True
                if not creator and not resume:
                    try:
                        await delay()
                        name, entries = await read_feed(k)
                        enqueue(k, name, row["n"], entries)
                    except Exception as ex:
                        if pacing.limited(ex):
                            pacing.yt.suspend()
                            pacing.yt.check()
                        feed_ok = False
                        errors += 1
                errors_here = 0
                for v in query(
                    "select * from entries where k=? and path='' order by ts desc", k
                ):
                    if lib.skip(v["id"]) or not eligible(
                        rule, v["id"], v["title"], v["ts"]
                    ):
                        continue
                    await delay()
                    try:
                        path = await download(k, name, v["id"], v["title"], v["ts"])
                        lib.record(v["id"], k, v["title"], v["ts"], path)
                        query(
                            "update entries set path=? where k=? and id=?",
                            path,
                            k,
                            v["id"],
                        )
                        notifications.event("digest", "YouTube", v["id"], v["title"])
                        successful += 1
                    except rules.Large as ex:
                        lib.record(v["id"], k, v["title"], v["ts"], status=str(ex))
                        errors_here += 1
                    except Exception as ex:
                        notifications.event("failure", "YouTube", v["id"], v["title"])
                        if pacing.limited(ex):
                            pacing.yt.suspend()
                            pacing.yt.check()
                        if not lib.skip(v["id"]):
                            lib.record(v["id"], k, v["title"], v["ts"])
                        errors_here += 1
                errors += errors_here
                last = (
                    f"{errors_here} 条待重试，请检查网络、Cookie 或视频权限"
                    if errors_here
                    else "检查完成"
                )
                if not feed_ok:
                    last = "主页读取失败，已保留历史任务"
                elif not errors_here and not resume:
                    lib.retain(k)
            except pacing.Cooling:
                raise
            except HTTPException as ex:
                errors += 1
                last = str(ex.detail)
            except Exception:
                errors += 1
                last = "主页读取失败，已保留原记录"
            query("update creators set last=? where k=?", last, k)
        message = f"检查 {len(rows)} 个作者，新增 {successful} 条，异常 {errors} 项"
    except Problem as ex:
        message = str(ex)
    except Exception as ex:
        if pacing.limited(ex):
            pacing.yt.suspend()
            message = "YouTube 风控，暂停 30–60 分钟"
        else:
            message = "未能读取公开频道或作者主页"


def busy():
    return sync_lock.locked() or (job is not None and not job.done())


async def tick():
    if (
        dbfile.exists()
        and not busy()
        and query("select 1 from creators where enabled=1")
    ):
        start()


def resume_downloads():
    if dbfile.is_file():
        library()
    if (
        dbfile.is_file()
        and not busy()
        and query(
            "select 1 from entries e join creators c on e.k=c.k where c.enabled=1 "
            "and e.path='' and not exists(select 1 from managed m where m.id=e.id "
            "and (m.status in ('完成','已删除') or m.status like '待确认%')) limit 1"
        )
    ):
        start(resume=True)
        return True
    return False


async def stop():
    if busy():
        job.cancel()
        await asyncio.gather(job, return_exceptions=True)


def start(creator=None, resume=False):
    global job, message
    if busy():
        raise HTTPException(409, "作者追更正在运行")
    message = "正在读取作者主页"
    job = asyncio.create_task(run(creator, resume=resume))
    return True


def youtube_cookies(text):
    if "\t" in text and ("youtube.com\t" in text):
        pairs = []
        for line in text.splitlines():
            parts = line.removeprefix("#HttpOnly_").split("\t")
            if len(parts) == 7 and parts[0].lstrip(".") in (
                "youtube.com",
                "www.youtube.com",
            ):
                pairs.append(parts[5] + "=" + parts[6])
        text = "; ".join(pairs)
    header = re.search(r"(?im)^cookie[ \t]*:?[ \t]*(?:\r?\n)?([^\r\n]+)", text)
    raw = header[1] if header else text.strip()
    if "\n" in raw or "\r" in raw:
        raise Problem("请选择 YouTube 的 Cookie 请求头")
    values = {}
    for part in raw.split(";"):
        name, sep, value = part.strip().partition("=")
        if (
            sep
            and re.fullmatch(r"[A-Za-z0-9_.-]+", name)
            and re.fullmatch(r"[!-~]+", value)
        ):
            values[name] = value
    if not any(k in values for k in ("SID", "__Secure-3PSID", "__Secure-1PSID")):
        raise Problem("未发现 YouTube 会话")
    return values


async def verify_youtube(text):
    jar = youtube_cookies(text)
    await validate(jar)
    await store_cookie(jar)
    return True


async def validate(jar):
    pacing.yt.check()
    async with httpx.AsyncClient(
        timeout=20,
        follow_redirects=False,
        trust_env=False,
        proxy=proxy_address() or None,
    ) as http:
        r = await http.get("https://www.youtube.com/feed/channels", cookies=jar)
        if r.status_code in (412, 429):
            pacing.yt.suspend()
            pacing.yt.check()
        if r.status_code != 200 or not re.search(r'"LOGGED_IN"\s*:\s*true\b', r.text):
            raise Problem("YouTube 未确认登录，请更新 Cookie。公开频道仍可单独追更")


async def store_cookie(jar):
    dbfile.parent.mkdir(parents=True, exist_ok=True)
    dest = dbfile.parent / "yt.cookies.txt"
    with tempfile.TemporaryDirectory(dir=dbfile.parent) as td:
        tmp = Path(td) / "session.txt"
        with tmp.open("x", encoding="utf8", newline="\n") as f:
            f.write("# Netscape HTTP Cookie File\n")
            for k, v in jar.items():
                f.write(f".youtube.com\tTRUE\t/\tTRUE\t0\t{k}\t{v}\n")
        tmp.chmod(0o600)
        tmp.replace(dest)
    return True


async def subscribed_channels():
    cookie = dbfile.parent / "yt.cookies.txt"
    if not cookie.is_file() or cookie.is_symlink():
        raise Problem("请先绑定 YouTube")
    with tempfile.TemporaryDirectory(dir=dbfile.parent) as td:
        tmp = Path(td) / "yt.txt"
        shutil.copyfile(cookie, tmp)
        output = await ydl(
            "--cookies",
            str(tmp),
            "--flat-playlist",
            "--dump-json",
            "https://www.youtube.com/feed/channels",
            timeout=120,
        )
    mapped = {}
    for line in output.splitlines():
        entry = json.loads(line)
        uid = entry.get("channel_id") or entry.get("id") or ""
        if re.fullmatch(r"UC[A-Za-z0-9_-]{22}", uid):
            mapped["yt:" + uid] = entry.get("channel") or entry.get("title") or uid
    if not mapped:
        raise Problem("未读到订阅频道，请检查登录状态或订阅列表")
    return mapped


sync_lock = asyncio.Lock()


@router.post("/account/{action}")
async def account(action: str, body: dict):
    if busy() or sync_lock.locked():
        raise HTTPException(409, "频道任务正在运行")
    async with sync_lock:
        dest = dbfile.parent / "yt.cookies.txt"
        if action == "logout":
            dest.unlink(missing_ok=True)
            return "已移除本地凭证，公开频道订阅保留"
        try:
            if action == "login":
                text = body.get("cookie", "")
                if not isinstance(text, str) or len(text) > 65536:
                    raise Problem("Cookie 格式错误")
                await verify_youtube(text)
                return "登录验证通过，凭证已保存"
            if action == "check" and dest.is_file() and not dest.is_symlink():
                jar = http.cookiejar.MozillaCookieJar(str(dest))
                jar.load(ignore_discard=True, ignore_expires=True)
                for cookie in jar:
                    if cookie.expires == 0:
                        cookie.expires = None
                await validate(jar)
                return "YouTube 登录有效"
        except (Problem, pacing.Cooling) as e:
            raise HTTPException(400, str(e))
        except Exception:
            raise HTTPException(400, "验证失败，请检查网络或凭证")
        raise HTTPException(400, "请先绑定账号")


@router.post("/sync")
async def sync_channels():
    if busy() or sync_lock.locked():
        raise HTTPException(409, "频道任务正在运行")
    async with sync_lock:
        try:
            found = await subscribed_channels()
        except Exception:
            raise HTTPException(400, "未读到频道，请检查 YouTube 登录和网络")
        for k, name in found.items():
            query(
                "insert into creators values(?,?,1,0,'待启用',0) on conflict(k) do update set name=excluded.name",
                k,
                name,
            )
        return len(found)


@router.get("/state")
async def state():
    return dict(
        running=busy(),
        bound=(dbfile.parent / "yt.cookies.txt").is_file(),
        message=message,
        **library().state(),
        creators=query(
            "select c.*,(select count(*) from entries e where e.k=c.k and e.path not in ('','-') and not exists(select 1 from managed m where m.id=e.id and m.status='已删除')) as total from creators c order by enabled desc,name"
        ),
    )


@router.post("/subscribe")
async def subscribe(item: Creator):
    if item.rule and (item.rule.limit or 1) > 15:
        raise HTTPException(400, "首次最多取 15 条")
    return start(item)


@router.post("/run")
async def check():
    return start()


@router.post("/toggle")
async def toggle(k: str, enabled: bool):
    if busy():
        raise HTTPException(409, "请等当前追更任务完成")
    if enabled and query("select 1 from creators where k=? and latest=0", k):
        library().initialize(k)
    query("update creators set enabled=? where k=?", int(enabled), k)
    if enabled and query("select 1 from creators where k=? and latest=0", k):
        return start(Creator(link=k[3:], limit=1))
    return True


rules.install(
    router,
    library,
    busy,
    lambda uid: query("select 1 from creators where k=?", uid),
    15,
)
