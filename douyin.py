"""Optional Douyin integration. No Bilibili jobs, records or credentials."""

import asyncio
import notifications
import base64
import json
import os
import re
import secrets
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import quote, urljoin, urlsplit

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

import creator_rules as rules
import pacing
from media import clean, publication_prefix, stamp_file, partial_dir

if os.getenv("WITH_DOUYIN") == "1" and Path("/opt/douyin").is_dir():
    sys.path.append("/opt/douyin")
router = APIRouter(prefix="/douyin")
folder = Path("data/douyin")
root = Path(os.getenv("DOUYIN_ROOT", "douyin-downloads")).absolute()
job = None
pending = {}
retry_timer = None
active_action = None
qr = ""
status = "等待操作"
sources = {"sub": "订阅", "favorite": "收藏", "like": "喜欢", "hot": "抖音热榜"}


class Options(BaseModel):
    enabled: bool = False
    sync: bool = False
    favorite: bool = False
    like: bool = False
    hot: bool = False
    limit: int = Field(10, ge=1, le=50)
    topics: int = Field(5, ge=1, le=20)


class Login(BaseModel):
    cookie: str = Field(min_length=1, max_length=32768)


class Author(BaseModel):
    uid: str = Field(min_length=1, max_length=512)
    enabled: bool = True
    rule: rules.Rule | None = None
    confirm: bool = False


class Problem(Exception):
    pass


def sql(query, *args):
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(sqlite3.connect(folder / "library.sqlite")) as db, db:
        db.row_factory = sqlite3.Row
        db.executescript("""
        create table if not exists settings(k text primary key,v text);
        create table if not exists authors(account text,uid text,name text,enabled integer,primary key(account,uid));
        create table if not exists videos(id text primary key,title text,source text,path text,updated integer);
        create table if not exists scheduled(kind text primary key, account text not null);
        create table if not exists publishing(id text primary key,account text,uid text,title text,
            source text,ts integer,path text,stamp text);
        """)
        return [dict(r) for r in db.execute(query, args)]


def get(k, default=None):
    rows = sql("select v from settings where k=?", k)
    return json.loads(rows[0]["v"]) if rows else default


def put(k, v):
    sql("insert or replace into settings values(?,?)", k, json.dumps(v))


def uid_of(value):
    value = value.strip()
    if value.startswith(("www.douyin.com/", "douyin.com/", "jingxuan.douyin.com/")):
        value = "https://" + value
    if value.startswith(("https://", "http://")):
        p = urlsplit(value)
        if p.hostname in ("www.iesdouyin.com", "iesdouyin.com") and p.path.startswith(
            "/share/user/"
        ):
            value = p.path[len("/share/user/") :].rstrip("/")
            if re.fullmatch(r"[a-zA-Z0-9_-]{8,160}", value):
                return value
        if p.hostname not in (
            "www.douyin.com",
            "douyin.com",
            "jingxuan.douyin.com",
        ) or not p.path.startswith("/user/"):
            raise Problem("请粘贴抖音网页版作者主页链接")
        value = p.path[6:].rstrip("/")
    if not re.fullmatch(r"[a-zA-Z0-9_-]{8,160}", value):
        raise Problem("请填写作者主页链接或 sec_uid")
    return value


async def resolve_author(value):
    share = re.search(r"https://v\.douyin\.com/([A-Za-z0-9_-]{3,48})/?", value)
    if not share:
        return uid_of(value)
    async with httpx.AsyncClient(timeout=10, follow_redirects=False) as http:
        try:
            response = await http.get("https://v.douyin.com/" + share[1] + "/")
            return uid_of(response.headers.get("location", ""))
        except httpx.HTTPError:
            raise Problem("无法展开短链接，请粘贴对应作者主页")


def cookies(raw):
    result = {}
    for line in raw.strip().splitlines():
        line = line.removeprefix("#HttpOnly_")
        if line.startswith("#"):
            continue
        if "\t" in line:
            parts = line.split("\t")
            if len(parts) == 7 and parts[0].lstrip(".") in (
                "douyin.com",
                "www.douyin.com",
            ):
                result[parts[5]] = parts[6]
        else:
            for part in line.split(";"):
                key, sep, val = part.strip().partition("=")
                if sep and re.fullmatch(r"[\w.-]+", key):
                    result[key] = val
    if not result:
        raise Problem("未读到抖音 Cookie")
    return result


def client(jar):
    try:
        from core.api_client import DouyinAPIClient
    except ImportError:
        raise Problem("未安装抖音组件，请按 README 构建抖音版")
    return DouyinAPIClient(cookies=jar)


async def identity(api):
    pacing.dy.check()
    info = await api.get_self_info()
    if not info or not info.get("sec_uid"):
        raise Problem("未能验证抖音登录，请检查网络、账号状态或重新登录")
    return dict(uid=uid_of(info["sec_uid"]), name=info.get("nickname") or "抖音用户")


async def bind(jar):
    async with client(jar) as api:
        me = await identity(api)
    # Store the account and its cookies together. Never return cookies to the UI.
    put("session", dict(me=me, jar=jar))
    return "登录成功 · " + me["name"]


async def launch_browser(pw):
    binary = os.getenv("DOUYIN_BROWSER")
    return await pw.chromium.launch(
        executable_path=binary or None,
        channel="chrome" if not binary and os.name == "nt" else None,
        headless=True,
    )


async def browser_posts(jar, uid, limit, previous, source="sub"):
    """Read the signed-in author's public posts as rendered by Douyin's page."""
    from playwright.async_api import async_playwright

    uid = uid_of(uid)
    async with async_playwright() as pw:
        browser = await launch_browser(pw)
        try:
            ctx = await browser.new_context(locale="zh-CN")
            await ctx.add_cookies(
                [
                    dict(name=k, value=v, domain=".douyin.com", path="/", secure=True)
                    for k, v in jar.items()
                    if k and v
                ]
            )
            page = await ctx.new_page()
            queue = asyncio.Queue()
            endpoint = {
                "sub": "post",
                "favorite": "listcollection",
                "like": "favorite",
            }[source]

            def capture(response):
                u = urlsplit(response.url)
                if (
                    u.hostname == "www.douyin.com"
                    and u.path.startswith("/aweme/")
                    and response.status in (412, 429)
                ):
                    pacing.dy.suspend()
                if (
                    u.hostname == "www.douyin.com"
                    and u.path.rstrip("/") == "/aweme/v1/web/aweme/" + endpoint
                ):
                    queue.put_nowait(response)

            page.on("response", capture)
            await page.goto(
                "https://www.douyin.com/user/" + (uid if source == "sub" else "self"),
                wait_until="domcontentloaded",
                timeout=30000,
            )
            if source != "sub":
                # Wait for the client-side tab handlers after the first render.
                await delay()
                await page.get_by_text(sources[source], exact=True).last.click(
                    timeout=15000
                )
            found = {}
            for _ in range(10):
                try:
                    response = await asyncio.wait_for(queue.get(), 15)
                    obj = await response.json()
                except Exception:
                    pacing.dy.check()
                    if "验证" in await page.title():
                        pacing.dy.suspend()
                        pacing.dy.check()
                    raise Problem("抖音主页未返回作品，请检查登录")
                pacing.dy.check()
                if obj.get("verify_ticket"):
                    pacing.dy.suspend()
                    pacing.dy.check()
                if obj.get("status_code") or not isinstance(
                    obj.get("aweme_list"), list
                ):
                    raise Problem("抖音作品列表不可用")
                for v in obj["aweme_list"]:
                    if usable(v) and (
                        source != "sub" or (v.get("author") or {}).get("sec_uid") == uid
                    ):
                        found[str(v["aweme_id"])] = v
                if obj.get("has_more") not in (1, "1", True):
                    break
                if previous:
                    if any(
                        i in previous and not v.get("is_top") for i, v in found.items()
                    ):
                        break
                elif sum(not v.get("is_top") for v in found.values()) >= limit:
                    break
                if queue.empty():
                    await delay()
                    if queue.empty():
                        await page.mouse.move(680, 500)
                        await page.mouse.wheel(0, 10000)
            if source != "sub":
                if not previous:
                    return list(found.values())[:limit]
                fresh = []
                for key, v in found.items():
                    if key in previous:
                        return fresh
                    fresh.append(v)
                return fresh[:limit]
            if not found:
                raise Problem("未读到该作者的可用视频")
            return select_posts(list(found.values()), limit, previous)
        finally:
            await browser.close()


async def scan_login():
    global qr
    from playwright.async_api import async_playwright

    async with async_playwright() as pw:
        browser = await launch_browser(pw)
        try:
            page = await browser.new_page(locale="zh-CN")
            await page.goto(
                "https://www.douyin.com/", wait_until="domcontentloaded", timeout=30000
            )
            if "验证" in await page.title():
                raise Problem("抖音要求人工验证，请在浏览器完成后导入 Cookie")
            code = page.locator(
                '[class*="qrcode" i] canvas,[class*="qrcode" i] img,img[alt*="二维码"],img[src^="data:image/png;base64"][class*="qr" i]'
            )
            if not await code.count():
                try:
                    await page.get_by_text("登录", exact=True).first.click(timeout=8000)
                except Exception:
                    pass
            try:
                await code.first.wait_for(state="visible", timeout=12000)
            except Exception:
                raise Problem("抖音登录页未显示二维码，请改用 Cookie 登录")
            for i in range(60):
                jar = {
                    c["name"]: c["value"]
                    for c in await page.context.cookies("https://www.douyin.com/")
                }
                if jar.get("sessionid") or jar.get("sessionid_ss"):
                    return await bind(jar)
                if i % 5 == 0 and await code.first.is_visible():
                    qr = base64.b64encode(
                        await code.first.screenshot(timeout=4000)
                    ).decode()
                await asyncio.sleep(2)
            raise Problem("扫码已超时，请重新获取")
        finally:
            await browser.close()


async def delay():
    await pacing.dy.interval()


def items(page):
    if (
        not page
        or page.get("status_code")
        or page.get("items_missing")
        or any((page.get("risk_flags") or {}).values())
        or page.get("raw") == {}
    ):
        raise Problem("平台未返回有效列表，请检查登录或稍后再试")
    return page["items"]


async def follows(api, account):
    cursor = 0
    found = {}
    for _ in range(200):
        await delay()
        page = await api.get_following_page(account, max_time=cursor)
        for user in items(page):
            if user.get("sec_uid"):
                uid = uid_of(user["sec_uid"])
                found[uid] = user.get("nickname") or uid
        if not page.get("has_more"):
            break
        nxt = page.get("min_time")
        if not nxt or nxt == cursor:
            raise Problem("关注分页异常，原订阅已保留")
        cursor = nxt
    else:
        raise Problem("关注超过本轮同步上限，原订阅已保留")
    for uid, name in found.items():
        sql(
            "insert into authors values(?,?,?,0) on conflict(account,uid) do update set name=excluded.name",
            account,
            uid,
            name,
        )
    return len(found)


def usable(v):
    return bool(
        re.fullmatch(r"\d{5,25}", str(v.get("aweme_id", "")))
        and not v.get("images")
        and not v.get("is_ads")
        and v.get("video")
    )


def select_posts(videos, limit, previous):
    videos.sort(key=lambda v: int(v.get("create_time") or 0), reverse=True)
    if not previous:
        return videos[:limit]
    return [
        v
        for v in videos
        if str(v["aweme_id"]) not in previous
        and int(v.get("create_time") or 0) >= previous["since"]
    ]


async def feed(api, source, uid, limit, previous=None, jar=None):
    if jar:
        return await browser_posts(jar, uid, limit, previous, source)
    result = {}
    cursor = 0
    for _ in range(10):
        await delay()
        if source == "sub":
            page = await api.get_user_post(uid, max_cursor=cursor)
        elif source == "favorite":
            page = await api.get_user_collection(max_cursor=cursor)
        else:
            page = await api.get_user_like(uid, max_cursor=cursor)
        for v in items(page):
            if usable(v):
                result[str(v["aweme_id"])] = v
        if previous and any(
            k in previous and not v.get("is_top") for k, v in result.items()
        ):
            break
        if not previous and len(result) >= limit or not page.get("has_more"):
            break
        nxt = page.get("max_cursor")
        if not nxt or nxt == cursor:
            raise Problem("作品分页异常")
        cursor = nxt
    videos = list(result.values())
    if source == "sub":
        return select_posts(videos, limit, previous)
    if previous:
        fresh = []
        for v in videos:
            if str(v["aweme_id"]) in previous:
                break
            fresh.append(v)
        return fresh[:limit] if not any(k in previous for k in result) else fresh
    return videos[:limit]


challenge = None


class Gesture(BaseModel):
    token: str = Field(max_length=64)
    event: str = Field(pattern="^(frame|down|move|up)$")
    x: float = Field(0, ge=0, le=1)
    y: float = Field(0, ge=0, le=1)


class EmptyTopic(Problem):
    """Search returned no playable video for this keyword."""


async def puzzle(page):
    if urlsplit(page.url).hostname != "www.douyin.com":
        return None
    for frame in page.frames:
        if urlsplit(frame.url).hostname == "rmc.bytedance.com":
            box = frame.locator("#captcha_container")
            if await box.is_visible():
                return frame, box


@router.post("/verify")
async def verify(g: Gesture):
    c = challenge
    if not c or c["token"] != g.token:
        raise HTTPException(409, "验证已结束")
    async with c["lock"]:
        try:
            box = c["box"]
            if (
                c is not challenge
                or time.monotonic() >= c["deadline"]
                or urlsplit(c["page"].url).hostname != "www.douyin.com"
                or not await box.is_visible()
            ):
                raise HTTPException(409, "验证页面已变化")
            if g.event == "frame":
                data = await box.screenshot(timeout=1500, type="jpeg", quality=85)
                return base64.b64encode(data).decode()
            rect = await box.bounding_box(timeout=1000)
            mouse = c["page"].mouse
            if not rect or (g.event != "down" and not c["pressed"]):
                raise HTTPException(409, "请重新拖动")
            if g.event == "down" and c["pressed"]:
                await mouse.up()
                c["pressed"] = False
            await mouse.move(
                rect["x"] + g.x * (rect["width"] - 1),
                rect["y"] + g.y * (rect["height"] - 1),
            )
            if g.event == "down":
                await mouse.down()
                c["pressed"] = True
            elif g.event == "up":
                await mouse.up()
                c["pressed"] = False
            return True
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(409, "验证画面已更新")


async def search_topic(page, word, progress=""):
    global challenge, status
    found = asyncio.Queue()

    def capture(response):
        url = urlsplit(response.url)
        if url.hostname == "www.douyin.com" and url.path.startswith("/aweme/"):
            if response.status in (412, 429):
                pacing.dy.suspend()
            elif "search" in url.path and response.status == 200:
                found.put_nowait(response)

    page.on("response", capture)
    deadline = time.monotonic() + 25
    verify_deadline = None
    received_results = False
    try:
        await page.goto(
            "https://www.douyin.com/search/" + quote(word, safe="") + "?type=video",
            wait_until="domcontentloaded",
            timeout=30000,
        )
        while time.monotonic() < deadline:
            pacing.dy.check()
            current = await puzzle(page)
            if current is not None:
                frame, box = current
                if challenge is None or challenge["frame"] is not frame:
                    if verify_deadline is None:
                        verify_deadline = time.monotonic() + 300
                    deadline = verify_deadline
                    challenge = dict(
                        page=page,
                        frame=frame,
                        box=box,
                        lock=asyncio.Lock(),
                        pressed=False,
                        token=secrets.token_hex(16),
                        deadline=deadline,
                    )
                    notifications.event(
                        "captcha",
                        "抖音",
                        "hot",
                        "请在 5 分钟内打开 BiliCron 的抖音页，手动完成验证",
                    )
                    status = f"抖音热榜 {progress} 等待手动验证，请在下方操作"
                await asyncio.sleep(0.45)
                continue
            if challenge:
                challenge = None
                status = f"抖音热榜 {progress} 正在等待搜索结果"
                deadline = min(time.monotonic() + 25, verify_deadline)
            try:
                response = await asyncio.wait_for(found.get(), 0.45)
                obj = await asyncio.wait_for(response.json(), 5)
            except (asyncio.TimeoutError, ValueError):
                continue
            if not isinstance(obj, dict):
                continue
            if obj.get("status_code") in (412, 429, -352, "412", "429", "-352"):
                pacing.dy.suspend()
                pacing.dy.check()
            if not isinstance(obj.get("data"), list) or obj.get("status_code") not in (
                None,
                0,
                "0",
            ):
                continue
            received_results = True
            for item in obj.get("data") or []:
                if isinstance(item, dict):
                    video = item.get("aweme_info") or item
                    if isinstance(video, dict) and usable(video):
                        return video
        if challenge:
            raise Problem("手动验证已超时，请重新检查热榜")
        if not received_results:
            raise Problem("未收到有效搜索结果，请稍后重试")
        raise EmptyTopic("未返回可用视频")
    finally:
        challenge = None
        page.remove_listener("response", capture)


async def video_stream(videos, api, n, errors):
    if videos is not None:
        for video in videos:
            yield video
        return
    try:
        async for video in trending(api, n, errors):
            yield video
    except pacing.Cooling:
        raise
    except Problem as exc:
        errors.append("抖音热榜 · " + str(exc))
    except Exception as exc:
        if pacing.limited(exc):
            pacing.dy.suspend()
            pacing.dy.check()
        errors.append("抖音热榜读取失败，请稍后再试")


async def trending(api, n, errors):
    global status
    from playwright.async_api import async_playwright

    snapshot = get("scheduled_board") if active_action == "board" else None
    if snapshot:
        words = snapshot["words"]
    else:
        await delay()
        words = [
            v["word"] for v in items(await api.get_hot_search_board()) if v.get("word")
        ][:n]
        if words and active_action == "board":
            snapshot = {"words": words, "next": 1}
            put("scheduled_board", snapshot)
    if not words:
        raise Problem("热搜榜暂时为空")
    async with async_playwright() as pw:
        browser = await launch_browser(pw)
        try:
            ctx = await browser.new_context(locale="zh-CN")
            await ctx.add_cookies(
                [
                    dict(name=k, value=v, domain=".douyin.com", path="/", secure=True)
                    for k, v in session()["jar"].items()
                    if k and v
                ]
            )
            for i, word in enumerate(words, 1):
                if snapshot and i < snapshot["next"]:
                    continue
                progress = f"{i}/{len(words)} · {word[:35]}"
                status = "正在检查抖音热榜 " + progress
                if snapshot and snapshot.get("video"):
                    vid = snapshot["video"]
                    if not library().skip(vid):
                        await delay()
                        video = await api.get_video_detail(vid)
                        if (
                            not video
                            or not usable(video)
                            or str(video["aweme_id"]) != vid
                        ):
                            raise Problem("无法恢复热榜视频")
                        yield video
                    snapshot = {"words": words, "next": i + 1}
                    put("scheduled_board", snapshot)
                    continue
                await delay()
                page = await ctx.new_page()
                try:
                    video = await search_topic(page, word, progress)
                except EmptyTopic:
                    errors.append(f"热词 {word[:35]} 未返回视频")
                    continue
                finally:
                    await page.close()
                if snapshot:
                    snapshot.update(next=i, video=str(video["aweme_id"]))
                    put("scheduled_board", snapshot)
                yield video
                if snapshot:
                    snapshot = {"words": words, "next": i + 1}
                    put("scheduled_board", snapshot)
        finally:
            await browser.close()


def addresses(video):
    rates = sorted(
        video.get("bit_rate") or [], key=lambda x: x.get("bit_rate") or 0, reverse=True
    )
    return list(
        dict.fromkeys(
            url
            for obj in [*rates, video]
            for url in (obj.get("play_addr") or {}).get("url_list", [])
            if isinstance(url, str)
        )
    )


def cdn(url):
    p = urlsplit(url)
    return (
        p.scheme == "https"
        and p.port in (None, 443)
        and not p.username
        and any(
            (p.hostname or "").endswith("." + d)
            for d in (
                "douyinvod.com",
                "douyin.com",
                "douyinvod.cn",
                "bytecdn.cn",
                "snssdk.com",
                "amemv.com",
                "bytedance.com",
                "byteimg.com",
            )
        )
    )


async def transfer(http, url, path, vid, seconds):
    receipt = path.with_suffix(".resume.json")
    try:
        saved = json.loads(receipt.read_text())
        if not isinstance(saved, dict):
            saved = {}
    except (FileNotFoundError, ValueError):
        saved = {}
    offset = path.stat().st_size if path.exists() and saved.get("id") == vid else 0
    if offset and offset == saved.get("size"):
        if await valid_movie(path):
            return True
        offset = 0
    tag = saved.get("tag")
    if not isinstance(tag, str) or not re.fullmatch(r'"[!#-~]*"', tag):
        tag = ""
    start = offset if tag else offset - min(65536, offset // 2)
    for _ in range(5):
        if not cdn(url):
            return False
        headers = {"Accept-Encoding": "identity"}
        if offset:
            headers["Range"] = f"bytes={start}-"
            if tag:
                headers["If-Range"] = tag
        async with http.stream("GET", url, headers=headers) as resp:
            if resp.status_code in (412, 429):
                pacing.dy.suspend()
                pacing.dy.check()
            if resp.is_redirect:
                url = urljoin(url, resp.headers["location"])
                continue
            if (
                resp.status_code not in (200, 206)
                or resp.headers.get("content-encoding", "identity") != "identity"
            ):
                return False
            size = int(resp.headers.get("content-length") or 0)
            etag = resp.headers.get("etag", "")
            etag = etag if etag.startswith('"') else ""
            overlap = b""
            replacement = (
                resp.status_code == 200 and path.exists() and path.stat().st_size > 0
            )
            if resp.status_code == 206:
                m = re.fullmatch(
                    r"bytes (\d+)-(\d+)/(\d+)", resp.headers.get("content-range", "")
                )
                if not m:
                    return False
                first, last, total = map(int, m.groups())
                if (
                    first != start
                    or last != total - 1
                    or total < offset
                    or (size and size != total - first)
                    or (offset and tag and etag and etag != tag)
                    or (offset and saved.get("size") and total != saved["size"])
                ):
                    return False
                size = total
                if offset > start:
                    with path.open("rb") as old:
                        old.seek(start)
                        overlap = old.read(offset - start)
            else:
                # Range ignored or representation changed. Never append a full response.
                offset = 0
            lib = library()
            lib.guard(vid, seconds, size)
            approved = lib.approved(vid)
            output = path.with_suffix(".replacement") if replacement else path
            with output.open("ab" if offset else "wb") as f:
                if not offset and not replacement:
                    stage = receipt.with_suffix(".tmp")
                    stage.write_text(json.dumps(dict(id=vid, size=size, tag=etag)))
                    stage.replace(receipt)
                async for chunk in resp.aiter_bytes(262144):
                    if overlap:
                        if not chunk.startswith(overlap):
                            return False
                        chunk = chunk[len(overlap) :]
                        overlap = b""
                    if (
                        not approved
                        and f.tell() + len(chunk) >= rules.limits[1] * 1024**3
                    ):
                        lib.guard(vid, seconds, f.tell() + len(chunk))
                    f.write(chunk)
                if overlap or (size and f.tell() != size):
                    return False
            if replacement:
                if not await valid_movie(output):
                    return False
                receipt.unlink(missing_ok=True)
                output.replace(path)
                return True
            break
    else:
        return False
    return await valid_movie(path)


async def valid_movie(path):
    proc = await asyncio.create_subprocess_exec(
        "ffprobe",
        "-v",
        "error",
        "-protocol_whitelist",
        "file",
        "-f",
        "mov",
        "-show_entries",
        "stream=codec_type",
        "-of",
        "csv=p=0",
        str(path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), 30)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    return proc.returncode == 0 and b"video" in out and b"audio" in out


def finish_publish(row):
    path = Path(row["path"])
    lib = rules.Library(sql, root, row["account"])
    if lib.fingerprint(path) != row["stamp"]:
        raise Problem("待恢复文件与记录不符，已暂停该视频")
    sql(
        "insert or replace into videos values(?,?,?,?,?)",
        row["id"],
        row["title"],
        row["source"],
        str(path),
        int(time.time()),
    )
    lib.record(row["id"], row["uid"], row["title"], row["ts"], path)
    notifications.event("digest", "抖音", row["id"], row["title"])
    sql("delete from publishing where id=?", row["id"])


def recover_files():
    for row in sql("select * from publishing"):
        path = Path(row["path"])
        if not path.exists():
            # Never discard a receipt just because the volume is offline.
            if path.parent.is_dir() and not path.is_symlink():
                sql("delete from publishing where id=?", row["id"])
            continue
        try:
            finish_publish(row)
        except (HTTPException, OSError, Problem):
            continue  # Keep the receipt and block a second copy.


@pacing.dy.download
async def save(api, http, v, source, author):
    oid = str(v["aweme_id"])
    if sql("select 1 from publishing where id=?", oid):
        raise Problem("文件待核对，已阻止重复下载")
    existing = sql("select * from videos where id=?", oid)
    if existing and Path(existing[0]["path"]).is_file():
        return False
    ts = int(v["create_time"])
    title = v.get("desc") or oid
    path = root / author / (publication_prefix(ts) + "_" + clean(title) + ".mp4")
    if path.resolve() != path:
        raise Problem("下载路径异常")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path = path.with_stem(path.stem + "_" + oid)
    if path.exists() or path.is_symlink():
        raise Problem("同名文件已存在，已跳过")
    await delay()
    urls = addresses(v["video"])
    seconds = float(v["video"].get("duration") or v.get("duration") or 0) / 1000
    library().guard(
        oid, seconds, int((v["video"].get("play_addr") or {}).get("data_size") or 0)
    )
    if not urls:
        detail = await api.get_video_detail(oid)
        urls = addresses((detail or {}).get("video") or {})
    with partial_dir(path.parent, "dy", oid) as temp:
        put(
            "transfer:" + oid,
            dict(
                id=oid,
                source=source,
                account=library().account,
                owner=(v.get("author") or {}).get("sec_uid"),
            ),
        )
        tmp = temp / "video.mp4.part"
        for idx, url in enumerate(urls[:3]):
            if idx:
                await delay()
            try:
                if await transfer(http, url, tmp, oid, seconds):
                    break
            except httpx.HTTPError:
                continue
        else:
            raise Problem("无可用音视频流或媒体校验未通过")
        stamp_file(tmp, ts)
        # Keep the resumable file until the final link and database receipt exist.
        verified = temp / "verified.mp4"
        if verified.exists():
            if not verified.samefile(tmp):
                raise Problem("待归档文件已变化，请检查续传目录")
        else:
            os.link(tmp, verified)
        lib = library()
        uid = (
            (v.get("author") or {}).get("sec_uid") if source == "sub" else "@" + source
        )
        sql(
            "insert into publishing values(?,?,?,?,?,?,?,?)",
            oid,
            lib.account,
            uid or author,
            title,
            source,
            ts,
            str(path),
            lib.fingerprint(verified),
        )
        os.link(tmp, path)
        finish_publish(sql("select * from publishing where id=?", oid)[0])
        sql("delete from settings where k=?", "transfer:" + oid)
    return True


def session():
    s = get("session")
    if not s:
        raise Problem("请先登录抖音")
    return s


def authors(account):
    return sql(
        "select uid,name,enabled from authors where account=? order by enabled desc,name",
        account,
    )


def options(account):
    return Options(**get("options:" + account, {}))


def library():
    account = (get("session") or {}).get("me", {}).get("uid", "")
    return rules.Library(sql, root, account)


async def work(action, author=None):
    global status
    s = session()
    account = s["me"]["uid"]
    cfg = options(account)
    lib = library()
    async with client(s["jar"]) as api:
        me = await identity(api)
        if me["uid"] != account:
            raise Problem("登录账号已变化，请重新绑定")
        if action == "check":
            return "登录有效 · " + me["name"]
        if action == "sync":
            return f"已同步 {await follows(api, account)} 位关注，新增默认不启用"
        if action == "add":
            uid = uid_of(author.uid)
            await delay()
            info = await api.get_user_info(uid)
            if not info or info.get("sec_uid") != uid:
                raise Problem("未能读取作者主页")
            if not sql("select 1 from authors where account=? and uid=?", account, uid):
                lib.initialize(uid, author.rule, author.confirm)
            sql(
                "insert or replace into authors values(?,?,?,?)",
                account,
                uid,
                info.get("nickname") or uid,
                int(author.enabled),
            )
            if not author.enabled:
                return "已添加未启用的作者"
        if action == "auto" and cfg.sync:
            await follows(api, account)
        users = {u["uid"]: u["name"] for u in authors(account) if u["enabled"]}
        jobs = [("sub", u) for u in users if action != "add" or u == uid_of(author.uid)]
        if action != "add":
            for kind in ("favorite", "like"):
                if getattr(cfg, kind):
                    jobs.append((kind, account))
            if cfg.hot and action in ("run", "board"):
                jobs.append(("hot", account))
        if action in ("board", "manual_board"):
            jobs = [("hot", account)] if cfg.hot or action == "manual_board" else []
        if action == "resume":
            jobs = [
                (item["source"], item)
                for item in unfinished(account)
                if item["source"] != "sub" or item["owner"] in users
            ]
        if not jobs:
            return "没有启用的下载来源"
        seen = set()
        count = 0
        errors = []
        async with httpx.AsyncClient(
            timeout=45, headers={"Referer": "https://www.douyin.com/"}
        ) as http:
            for source, uid in jobs:
                if action == "resume":
                    item = uid
                    uid = item["owner"] or account
                rule = lib.rule(uid) if source == "sub" else rules.Rule()
                if rule.blocked:
                    continue
                label = users.get(uid, uid) if source == "sub" else sources[source]
                status = "检查中 · " + label
                try:
                    await delay()
                    key = "cursor:" + account + ":" + source + ":" + uid
                    previous = get(key)
                    if action == "resume":
                        detail = None
                        if source in ("sub", "favorite", "like"):
                            posts = await feed(
                                api,
                                source,
                                uid if source == "sub" else account,
                                rule.count(cfg.limit),
                                None,
                                s["jar"],
                            )
                            detail = next(
                                (
                                    post
                                    for post in posts
                                    if str(post["aweme_id"]) == item["id"]
                                ),
                                None,
                            )
                        if detail is None:
                            await delay()
                            detail = await api.get_video_detail(item["id"])
                        if (
                            not detail
                            or not usable(detail)
                            or str(detail["aweme_id"]) != item["id"]
                            or (
                                item["owner"]
                                and detail["author"]["sec_uid"] != item["owner"]
                            )
                        ):
                            raise Problem("续传视频信息暂不可用")
                        videos = [detail]
                    elif source == "hot":
                        videos = None
                    else:
                        videos = await feed(
                            api, source, uid, rule.count(cfg.limit), previous, s["jar"]
                        )
                except Exception as ex:
                    if pacing.limited(ex):
                        pacing.dy.suspend()
                        pacing.dy.check()
                    if type(ex).__name__ == "LoginRequiredError":
                        raise Problem("抖音要求登录，请重新验证账号")
                    errors.append(
                        label + (str(ex) if isinstance(ex, Problem) else "列表读取失败")
                    )
                    continue
                before = len(errors)
                if source == "sub" and action != "resume":
                    present = {str(v["aweme_id"]) for v in videos}
                    for pending in sql(
                        "select * from managed where account=? and uid=? and status in ('待重试','已批准')",
                        account,
                        uid,
                    ):
                        if pending["id"] not in present and rule.accepts(
                            pending["title"], pending["ts"]
                        ):
                            await delay()
                            try:
                                detail = await api.get_video_detail(pending["id"])
                                if (
                                    not detail
                                    or not usable(detail)
                                    or str(detail["aweme_id"]) != pending["id"]
                                    or detail["author"]["sec_uid"] != uid
                                ):
                                    raise Problem("未能重试")
                                videos.append(detail)
                            except Exception:
                                errors.append(label + " · 历史任务待重试")
                async for v in video_stream(videos, api, cfg.topics, errors):
                    oid = str(v["aweme_id"])
                    if oid in seen:
                        continue
                    owner = (v.get("author") or {}).get("sec_uid") or (
                        uid if source == "sub" else ""
                    )
                    owner_rule = lib.rule(owner)
                    ts = int(v.get("create_time") or 0)
                    title = v.get("desc") or oid
                    if lib.skip(oid) or not owner_rule.accepts(title, ts):
                        continue
                    kind = "sub" if owner in users else source
                    dest = (
                        owner_rule.subdir or clean(users.get(owner, label))
                        if kind == "sub"
                        else sources[kind]
                    )
                    if kind == "sub" and dest in (
                        "收藏",
                        "喜欢",
                        "热榜",
                        sources["hot"],
                    ):
                        dest += "（作者）"
                    status = "下载中 · " + dest
                    try:
                        saved = await save(api, http, v, kind, dest)
                        count += int(saved)
                        seen.add(oid)
                    except rules.Large as ex:
                        lib.record(
                            oid,
                            owner if kind == "sub" else "@" + kind,
                            title,
                            ts,
                            status=str(ex),
                        )
                        errors.append(title[:25] + " · 待确认")
                    except Exception as ex:
                        notifications.event("failure", "抖音", oid, title)
                        lib.record(
                            oid, owner if kind == "sub" else "@" + kind, title, ts
                        )
                        if pacing.limited(ex):
                            pacing.dy.suspend()
                            pacing.dy.check()
                        errors.append(
                            oid
                            + " "
                            + (str(ex) if isinstance(ex, Problem) else "下载失败")
                        )
                if (
                    action != "resume"
                    and videos
                    and len(errors) == before
                    and source != "hot"
                ):
                    marker = {str(v["aweme_id"]): True for v in videos}
                    marker.update(dict(list((previous or {}).items())[:100]))
                    marker["since"] = max(
                        [int(v.get("create_time") or 0) for v in videos]
                        + [(previous or {}).get("since", 0)]
                    )
                    put(key, marker)
                if source == "sub" and len(errors) == before:
                    try:
                        lib.retain(uid)
                    except HTTPException as ex:
                        errors.append(label + " · " + str(ex.detail))
        if not errors and action in ("manual_board", "run"):
            if action == "run" and pending_action("auto", account):
                drop_check("auto")
            if pending_action("board", account) and (
                action == "manual_board" or cfg.hot
            ):
                drop_check("board")
        return (
            f"检查 {len(seen)} 条，新增 {count} 条，异常 {len(errors)} 项 "
            + "；".join(errors[:3])
        )


def busy():
    return job is not None and not job.done()


def pending_action(kind, account):
    return pending.get(kind) == account


def drop_check(kind):
    sql("delete from settings where k=?", "retry:" + kind)
    if kind == "board":
        sql("delete from settings where k='scheduled_board'")
    sql("delete from scheduled where kind=?", kind)
    pending.pop(kind, None)


def unfinished(account):
    lib = library()
    for row in sql("select k,v from settings where k like 'transfer:%'"):
        item = json.loads(row["v"])
        if account and item["account"] == account:
            if lib.skip(item["id"]):
                sql("delete from settings where k=?", row["k"])
            else:
                yield item


def restore_queue():
    if not (folder / "library.sqlite").is_file():
        return
    recover_files()
    account = (get("session") or {}).get("me", {}).get("uid")
    if any(unfinished(account)):
        pending["resume"] = account
    left = get("cooldown_until", 0) - time.time()
    if left > 0:
        pacing.dy.until = max(pacing.dy.until, time.monotonic() + left)
    for row in sql("select * from scheduled"):
        if row["kind"] in ("auto", "board"):
            pending[row["kind"]] = row["account"]
    if pending and not busy() and retry_timer is None:
        drain_pending()


def launch(fn, *args):
    global job, status, active_action
    if busy():
        raise HTTPException(409, "抖音任务执行中")

    async def execute():
        global status, qr, active_action
        interrupted = False
        failed = True
        try:
            status = await fn(*args)
            failed = False
        except asyncio.CancelledError:
            interrupted = True
            raise
        except Problem as e:
            status = str(e)
        except pacing.Cooling as ex:
            status = str(ex)
        except Exception:
            status = "操作失败，请检查抖音登录、浏览器组件和网络"
        finally:
            if not interrupted and active_action in ("auto", "board"):
                if failed or pacing.dy.until > time.monotonic():
                    rows = sql(
                        "select account from scheduled where kind=?", active_action
                    )
                    if rows:
                        pending[active_action] = rows[0]["account"]
                        if pacing.dy.until <= time.monotonic():
                            put("retry:" + active_action, time.time() + 4 * 3600)
                else:
                    drop_check(active_action)
            if pacing.dy.until > time.monotonic():
                put("cooldown_until", time.time() + pacing.dy.until - time.monotonic())
            qr = ""
            active_action = None
            put("last", status)
            if pending and not interrupted:
                schedule_pending()

    status = "处理中"
    active_action = args[0] if fn is work and args else None
    job = asyncio.create_task(execute())
    return {"started": True}


def schedule_pending():
    global retry_timer
    if retry_timer is not None:
        retry_timer.cancel()
    due = min((get("retry:" + k, 0) for k in pending), default=0)
    wait = max(8, pacing.dy.until - time.monotonic() + 1, due - time.time())
    retry_timer = asyncio.get_running_loop().call_later(wait, drain_pending)


def drain_pending():
    global retry_timer
    retry_timer = None
    if busy():
        return  # launch() schedules the next check after the active job finishes.
    if pacing.dy.until > time.monotonic():
        schedule_pending()
        return
    for kind in ("resume", "auto", "board"):
        account = pending.pop(kind, None)
        if not account:
            continue
        if get("retry:" + kind, 0) > time.time():
            pending[kind] = account
            continue
        s = get("session")
        if not s or s["me"]["uid"] != account:
            drop_check(kind)
            continue
        cfg = options(account)
        if kind == "resume" or (cfg.enabled and (kind == "auto" or cfg.hot)):
            launch(work, kind)
            return
        drop_check(kind)
    if pending:
        schedule_pending()


def schedule_check(kind):
    if not (folder / "library.sqlite").is_file():
        return
    s = get("session")
    if not s:
        return
    cfg = options(s["me"]["uid"])
    if not cfg.enabled or (kind == "board" and not cfg.hot):
        return
    if active_action == kind:
        return
    sql("insert or replace into scheduled values(?,?)", kind, s["me"]["uid"])
    pending[kind] = s["me"]["uid"]
    if not busy() and retry_timer is None:
        drain_pending()
    elif not busy():
        schedule_pending()


async def tick():
    schedule_check("auto")


async def hot_tick():
    schedule_check("board")


async def stop(*, cancel=False):
    global retry_timer, active_action
    pending.clear()
    if cancel:
        for item in unfinished((get("session") or {}).get("me", {}).get("uid")):
            sql("delete from settings where k=?", "transfer:" + item["id"])
        sql("delete from settings where k in ('retry:auto','retry:board')")
        sql("delete from settings where k='scheduled_board'")
        sql("delete from scheduled")
    if retry_timer is not None:
        retry_timer.cancel()
        retry_timer = None
    if busy():
        job.cancel()
        await asyncio.gather(job, return_exceptions=True)
    active_action = None


@router.get("/state")
async def state():
    s = get("session") or {}
    me = s.get("me", {})
    uid = me.get("uid", "")
    return dict(
        profile=me,
        options=options(uid),
        authors=authors(uid),
        running=busy(),
        queued=[
            label
            for key, label in (
                ("resume", "文件续传"),
                ("auto", "订阅检查"),
                ("board", "热榜检查"),
            )
            if key in pending
        ],
        status=status if busy() else get("last", "等待操作"),
        qr=qr,
        verification=(
            {
                "token": challenge["token"],
                "seconds": max(0, int(challenge["deadline"] - time.monotonic())),
            }
            if challenge
            else None
        ),
        **library().state(),
    )


@router.post("/login")
async def login(body: Login):
    try:
        return launch(bind, cookies(body.cookie))
    except Problem as e:
        raise HTTPException(400, str(e))


@router.post("/options")
async def configure(body: Options):
    if busy():
        raise HTTPException(409, "请等待当前任务结束")
    if not get("session"):
        raise HTTPException(400, "请先登录抖音")
    put("options:" + session()["me"]["uid"], body.model_dump())
    return True


@router.post("/author")
async def author_action(a: Author):
    if busy():
        raise HTTPException(409, "请等待当前任务结束")
    try:
        uid = await resolve_author(a.uid)
        a.uid = uid
        account = session()["me"]["uid"]
    except Problem as e:
        raise HTTPException(400, str(e))
    if sql("select 1 from authors where account=? and uid=?", account, uid):
        sql(
            "update authors set enabled=? where account=? and uid=?",
            int(a.enabled),
            account,
            uid,
        )
        if a.enabled:
            library().initialize(uid, a.rule, a.confirm)
            return launch(work, "add", a)
        return True
    return launch(work, "add", a)


@router.post("/action/{action}")
async def action(action: str):
    if action == "cancel":
        await stop(cancel=True)
        put("last", "已取消")
        return True
    if action == "qr":
        return launch(scan_login)
    if action in ("sync", "run", "check", "manual_board"):
        return launch(work, action)
    if action == "logout" and not busy():
        await stop(cancel=True)
        put("session", None)
        put("last", "已解除抖音绑定，保留下载记录与订阅")
        return True
    raise HTTPException(400, "操作不可用")


rules.install(
    router,
    library,
    busy,
    lambda uid: sql(
        "select 1 from authors where account=? and uid=?", library().account, uid
    ),
    50,
)
