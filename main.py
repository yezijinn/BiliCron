import hashlib
import asyncio
import notifications
import base64
import io
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
import time
from contextlib import asynccontextmanager, closing
from contextvars import ContextVar
from datetime import date, datetime
from functools import partial
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Literal
from xml.etree import ElementTree

import httpx
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from bilibili_api import Credential, aid2bvid, bangumi, hot, login_v2, rank, user, video
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response
from PIL import Image
from pydantic import BaseModel, Field, field_validator

import channels
import creator_rules
import douyin
import feeds
import pacing
from archive import (
    BOARD_NAMES,
    SOURCE_NAMES,
    available_base,
    flatten_singles,
    migrate_names,
    migrate_time,
    migrate_titles,
    relocate,
    split_stamp,
    winners,
)
from join_parts import merge_short, xml_timeline
from media import (
    DEFAULT_LARGE_GIB,
    TZ,
    LargeStream,
    clean,
    convert,
    day,
    download,
    names,
    stamp_media,
)

data = Path("data")
logs = Path("logs")
root = Path(os.getenv("DOWNLOAD_ROOT", "downloads")).resolve()
cookies = data / "cookies.txt"
log = logging.getLogger("bilicron")
log.setLevel(logging.INFO)
scheduler = AsyncIOScheduler(timezone=TZ)
task = None
manual_pending = False
progress = ""
qr_sessions = {}
account_lock = asyncio.Lock()
quick_tasks = {}
quick_status = {}
video_locks = {}


def sql(q, args=()):
    with closing(sqlite3.connect(data / "state.db")) as db:
        db.row_factory = sqlite3.Row
        rows = [dict(r) for r in db.execute(q, args)]
        db.commit()
        return rows


def get(k, default=None):
    rows = sql("select value from kv where key=?", (k,))
    return json.loads(rows[0]["value"]) if rows else default


def put(k, v):
    sql("insert or replace into kv values(?,?)", (k, json.dumps(v)))


class Rules(BaseModel):
    path: str = ""
    after: date | None = None
    limit: int | None = Field(None, ge=0)


def series_rule(line):
    key, *fields = [x.strip() for x in line.split("|")]
    match = re.fullmatch(
        r"(?:https?://(?:www\.|m\.)?bilibili\.com/bangumi/play/)?((?:ss|ep)[1-9]\d{0,11})/?(?:[?#].*)?",
        key,
    )
    if (
        not match
        or len(fields) > 2
        or (len(fields) == 2 and not re.fullmatch(r"[1-9]\d{0,2}", fields[1]))
    ):
        raise ValueError("番剧格式为 ep100367 或 ss5786 | 猫咪日常 | 1")
    return (
        ("https://www.bilibili.com/bangumi/play/" if key.startswith("http") else "")
        + match[1],
        fields[0] if fields else "",
        int(fields[1]) if len(fields) == 2 else None,
    )


class Config(Rules):
    series: str = Field("", max_length=8192)

    @field_validator("series")
    @classmethod
    def normalize(cls, value):
        rows = []
        for line in value.splitlines():
            if line.strip():
                key, name, season = series_rule(line)
                rows.append(
                    f"{key} | {name} | {season}"
                    if season
                    else (f"{key} | {name}" if name else key)
                )
        return "\n".join(dict.fromkeys(rows))

    path: str = "/downloads"
    limit: int = 10
    cron: str = "0 */4 * * *"
    large_parts: int = Field(20, ge=1)
    large_hours: float = Field(4, ge=0.01, allow_inf_nan=False)
    large_gib: float = Field(DEFAULT_LARGE_GIB, ge=0.01, allow_inf_nan=False)
    refresh_days: int = Field(7, ge=0, le=90)
    jitter_seconds: int = Field(300, ge=0, le=1800)
    codec: Literal["HEVC", "AV1", "AVC"] = "HEVC"
    container: Literal["mp4", "mkv"] = "mkv"
    ass: bool = True
    merge_comments: Literal["off", "exact", "similar"] = "similar"
    cover: bool = True
    sync: bool = False
    layout: Literal["flat", "nested"] = "flat"


def parse_uid(value):
    m = re.fullmatch(
        r"(?:(?:https?://)?space\.bilibili\.com/)?([1-9][0-9]{0,18})(?:/[^?#\s]*)?(?:[?#][^\s]*)?",
        str(value).strip(),
        re.I,
    )
    if not m or int(m[1]) > 9223372036854775807:
        raise ValueError("请输入 UID 或 B 站个人主页链接")
    return int(m[1])


class BlockRules(BaseModel):
    creators: str = Field("", max_length=20000)
    keywords: str = Field("", max_length=20000)

    @field_validator("creators")
    @classmethod
    def ids(cls, v):
        return "\n".join(
            dict.fromkeys(
                str(parse_uid(line)) for line in v.splitlines() if line.strip()
            )
        )

    @field_validator("keywords")
    @classmethod
    def words(cls, v):
        return "\n".join(
            dict.fromkeys(line.strip() for line in v.splitlines() if line.strip())
        )


def blocked(bv, uid=None, *titles):
    if bv in get("removed", {}):
        return True
    rules = get("blocks", {})
    if str(uid) in rules.get("creators", "").splitlines():
        return True
    return any(
        word.casefold() in str(t).casefold()
        for word in rules.get("keywords", "").splitlines()
        for t in titles
        if t
    )


def denied(info):
    return blocked(
        info["bvid"],
        info.get("owner", {}).get("mid"),
        info.get("title"),
        *(p.get("part") for p in info.get("pages", [])),
    )


class Sub(Rules):
    capacity_gb: float = Field(10, ge=0, le=1000000, allow_inf_nan=False)
    auto_clean: bool = False
    keep: int = Field(10, ge=1, le=100000)

    @field_validator("uid", mode="before")
    @classmethod
    def normalize_uid(cls, value):
        return parse_uid(value)

    uid: int = Field(gt=0, le=9223372036854775807)
    enabled: bool = True
    clear_date: bool = False


class Boards(BaseModel):
    popular: bool = False
    weekly: bool = False
    ranking: bool = False
    week: int = Field(0, ge=0)
    limit: int = Field(20, ge=1, le=50)


class Social(BaseModel):
    favorite: bool = False
    like: bool = False


def social():
    return Social(**get("social", {}))


def boards():
    return Boards(**get("boards", {}))


def migrate():
    columns = {r["name"] for r in sql("pragma table_info(parts)")}
    for col in ("title", "part_title", "segments"):
        if col not in columns:
            sql(f"alter table parts add column {col} text not null default ''")
    for col in ("downloaded", "refreshed"):
        if col not in columns:
            sql(f"alter table parts add column {col} real")
    sql("create index if not exists media_cid on parts(cid)")
    for row in sql("select rowid,path from parts where downloaded is null"):
        path = Path(row["path"])
        if path.resolve().is_relative_to(root) and exists(path):
            sql(
                "update parts set downloaded=?,video=1 where rowid=?",
                (path.stat().st_mtime, row["rowid"]),
            )


def config():
    return Config(**get("config", {}))


def directory(s):
    s = s.strip()
    if s == "/downloads":
        return root
    dest = (root / s.removeprefix("/downloads/")).resolve()
    if (
        not dest.is_relative_to(root)
        or ".." in Path(s).parts
        or (s.startswith("/") and not s.startswith("/downloads/"))
    ):
        raise HTTPException(400, "目录必须位于 /downloads 下")
    return dest


def trigger(c):
    try:
        cron = CronTrigger.from_crontab(c.cron, timezone=TZ)
        now = datetime.now(TZ)
        first = cron.get_next_fire_time(None, now)
        if not first:
            raise ValueError("无可用运行时间")
        following = cron.get_next_fire_time(first, first)
        # A delayed fire should not skip the next slot of a frequent custom rule.
        cron.jitter = (
            min(c.jitter_seconds, max(0, int((following - first).total_seconds()) - 1))
            if following
            else 0
        )
        return cron
    except Exception:
        raise HTTPException(400, "Cron 表达式无效，请填写五段")


@asynccontextmanager
async def lifespan(app):
    global scheduler, account_lock, task, manual_pending, progress
    manual_pending = False
    progress = ""
    task = None
    scheduler = AsyncIOScheduler(timezone=TZ)
    account_lock = asyncio.Lock()
    for platform in (pacing.bili, pacing.dy, pacing.yt):
        platform.reset()
    video_locks.clear()
    quick_tasks.clear()
    quick_status.clear()
    qr_sessions.clear()
    if os.getenv("ADMIN_PASSWORD") == "请换成自己的随机长密码":
        raise RuntimeError("请替换示例管理密码，或留空以关闭验证")
    for p in (data, logs, root):
        p.mkdir(exist_ok=True)
    h = RotatingFileHandler(
        logs / "app.log", maxBytes=2000000, backupCount=4, encoding="utf8"
    )
    h.setFormatter(
        logging.Formatter("%(asctime)s  %(message)s", datefmt="%m-%d %H:%M:%S")
    )
    log.addHandler(h)
    sql("create table if not exists kv(key text primary key,value text)")
    sql(
        "create table if not exists subs(uid integer primary key,name text default '',source text,rule text,active integer default 1)"
    )
    sql(
        "create table if not exists parts(bvid text,cid integer,page integer,path text,video integer,xml integer,ass integer,cover integer,error text,primary key(bvid,cid,page))"
    )
    sql(
        "update parts set error='上次下载中断' where error in ('处理中','任务中断或处理中')"
    )
    migrate()
    archive_init()
    if not get("compact_date"):
        migrate_names(data / "state.db", root)
        put("compact_date", True)
    if not get("title_first"):
        known = {
            x["bvid"]: x["title"]
            for items in get("snapshots", {}).values()
            for x in items
        }
        migrate_titles(data / "state.db", root, known)
        put("title_first", True)
    apply_layout(config().layout)
    creator_rules.set_limits(config())
    scheduler.add_job(start, trigger(config()), id="daily", misfire_grace_time=3600)
    scheduler.add_job(
        board_tick, "interval", seconds=60, id="boards", next_run_time=datetime.now(TZ)
    )
    if os.getenv("WITH_DOUYIN") == "1":
        scheduler.add_job(
            douyin.tick,
            trigger(config()),
            id="douyin",
        )
        scheduler.add_job(
            douyin.hot_tick, "cron", hour=10, minute=0, jitter=300, id="dyhot"
        )
    if os.getenv("WITH_CHANNELS") == "1":
        channels.resume_downloads()
        scheduler.add_job(
            channels.tick,
            trigger(config()),
            id="channels",
        )
    scheduler.add_job(
        retry_downloads, "interval", seconds=45, jitter=8, id="resume_files"
    )
    retry_after.clear()
    scheduler.add_job(
        notifications.flush,
        "interval",
        seconds=15,
        id="notifications",
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        refresh_numbers, "interval", seconds=30, id="numbers", max_instances=1
    )
    scheduler.start()
    if os.getenv("WITH_DOUYIN") == "1":
        douyin.restore_queue()
    log.info("服务启动")
    if not get("short_parts_checked"):
        pending = sql(
            "select bvid from parts group by bvid having count(distinct page)>1"
        )
        if pending:
            task = asyncio.create_task(upgrade_parts(pending))
        else:
            put("short_parts_checked", True)
    if due_transfers():
        task = asyncio.create_task(resume_transfers(task))
    yield
    scheduler.shutdown(wait=False)
    await douyin.stop()
    await channels.stop()
    if task and not task.done():
        task.cancel()
    for job in list(quick_tasks.values()):
        job.cancel()
    log.removeHandler(h)
    h.close()


versionCode = 20261224
app = FastAPI(
    version=str(versionCode),
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


app.include_router(douyin.router)
app.include_router(channels.router)
app.include_router(notifications.router)


@app.middleware("http")
async def auth(req: Request, call):
    password = os.getenv("ADMIN_PASSWORD", "")
    if password:
        expected = "Basic " + base64.b64encode(("admin:" + password).encode()).decode()
        if not secrets.compare_digest(
            req.headers.get("authorization", "").encode(), expected.encode()
        ):
            return Response(
                status_code=401,
                headers={"WWW-Authenticate": 'Basic realm="BiliCron", charset="UTF-8"'},
            )
    elif req.headers.get("sec-fetch-site") == "cross-site":
        return Response(status_code=403)
    if req.method != "GET" and req.headers.get("x-bilicron") != "1":
        return Response(status_code=403)
    if req.url.path.startswith("/douyin/") and os.getenv("WITH_DOUYIN") != "1":
        return Response(
            '{"detail":"请先按 README 启用抖音组件"}',
            status_code=503,
            media_type="application/json",
        )
    if req.url.path.startswith("/channels/") and os.getenv("WITH_CHANNELS") != "1":
        return Response(
            '{"detail":"请按 README 开启作者追更组件"}',
            status_code=503,
            media_type="application/json",
        )
    res = await call(req)
    res.headers.update(
        {
            "Cache-Control": "no-store",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "no-referrer",
        }
    )
    return res


@app.get("/")
async def home():
    return FileResponse("index.html")


def parse(raw):
    d = {}
    for line in raw.lstrip("\ufeff").splitlines():
        line = line.removeprefix("#HttpOnly_")
        if not line or line.startswith("#"):
            continue
        cols = line.split("\t")
        if len(cols) == 7:
            if cols[0].lstrip(".") == "bilibili.com" or cols[0].endswith(
                ".bilibili.com"
            ):
                d[cols[5]] = cols[6]
        else:
            for pair in line.removeprefix("Cookie:").split(";"):
                k, _, v = pair.strip().partition("=")
                if re.fullmatch(r"[\w.-]+", k) and v:
                    d[k] = v
    return {
        k: v
        for k, v in d.items()
        if v and re.fullmatch(r"[\w.-]+", k) and not re.search(r"[\t\r\n]", v)
    }


def cred():
    return (
        Credential.from_cookies(parse(cookies.read_text("utf8")))
        if cookies.exists()
        else Credential()
    )


async def bind(d=None):
    try:
        if d is not None and not d.get("SESSDATA"):
            raise ValueError()
        c = Credential.from_cookies(d.copy()) if d else cred()
        me = await user.get_self_info(c)
        profile = dict(
            name=me["name"],
            face=me["face"].replace("http:", "https:"),
            uid=me["mid"],
            vip=bool(me.get("vip", {}).get("status", me.get("vipStatus"))),
            valid=True,
        )
    except Exception:
        if d is None:
            put("profile", {**get("profile", {}), "valid": False})
        raise HTTPException(400, "无法验证登录，请检查 Cookie 或网络")
    if d:
        if (busy() or quick_tasks) and get("profile", {}).get("uid") != profile["uid"]:
            raise HTTPException(409, "有任务运行中，请稍后再切换账号")
        tmp = cookies.with_suffix(".tmp")
        tmp.write_text(
            "# Netscape HTTP Cookie File\n"
            + "".join(
                f".bilibili.com\tTRUE\t/\tTRUE\t0\t{k}\t{v}\n"
                for k, v in d.items()
                if v and k != "sessdata"
            ),
            "utf8",
        )
        tmp.chmod(0o600)
        tmp.replace(cookies)
        qr_sessions.clear()
        if get("profile", {}).get("uid") != profile["uid"]:
            sql("delete from subs where source='follow'")
    put("profile", profile)
    return profile


@app.post("/cookie")
async def cookie(req: Request):
    raw = (await req.body()).decode("utf8", errors="ignore")
    async with account_lock:
        return await bind(parse(raw))


@app.post("/check")
async def check():
    async with account_lock:
        return await bind()


@app.post("/unbind")
async def unbind():
    async with account_lock:
        if busy() or quick_tasks:
            raise HTTPException(409, "请等当前任务结束后再解除绑定")
        qr_sessions.clear()
        cookies.unlink(missing_ok=True)
        put("profile", {})
        sql("delete from subs where source='follow'")


@app.post("/qr")
async def generate():
    async with account_lock:
        current = login_v2.QrCodeLogin()
        try:
            await current.generate_qrcode()
            image = base64.b64encode(current.get_qrcode_picture().content).decode()
        except Exception:
            raise HTTPException(502, "二维码生成失败，请重试")
        if len(qr_sessions) >= 8:
            qr_sessions.pop(next(iter(qr_sessions)))
        token = secrets.token_urlsafe(24)
        qr_sessions[token] = (current, time.monotonic() + 180)
        return {"token": token, "image": image}


class Scan(BaseModel):
    token: str


@app.post("/poll")
async def poll(scan: Scan):
    async with account_lock:
        current, expiry = qr_sessions.get(scan.token, (None, 0))
        if not current or time.monotonic() >= expiry:
            qr_sessions.pop(scan.token, None)
            return "timeout"
        try:
            state = await current.check_state()
        except Exception:
            raise HTTPException(502, "查询扫码状态失败，请刷新二维码")
        if state.value == "done":
            qr_sessions.pop(scan.token, None)
            await bind(current.get_credential().get_cookies())
        elif state.value == "timeout":
            qr_sessions.pop(scan.token, None)
        return state.value


def subscriptions():
    return [
        dict(**json.loads(r["rule"]), name=r["name"], source=r["source"])
        for r in sql("select * from subs where active=1 order by source desc,name")
    ]


async def refresh_numbers():
    from archive import number_files

    if busy() or quick_tasks or douyin.busy() or channels.busy():
        return
    try:
        count = number_files(
            data,
            root,
            (douyin.folder / "library.sqlite", douyin.root),
            (channels.dbfile, channels.root),
        )
        if count:
            log.info("按投稿日期更新了 %d 个文件的编号", count)
    except (OSError, ValueError, sqlite3.Error) as ex:
        log.warning("文件编号未完成 %s", reason(ex))


def busy():
    return task is not None and not task.done()


def history():
    rows = sql("select * from parts order by rowid desc limit 150")
    for r in rows:
        r["part_count"] = len(json.loads(r.pop("segments") or "[]")) or 1
    return rows


@app.get("/state")
async def state():
    nxt = scheduler.get_job("daily").next_run_time
    with open(logs / "app.log", "rb") as f:
        f.seek(max(0, os.fstat(f.fileno()).st_size - 24000))
        lines = f.read().decode(errors="ignore").splitlines()[-100:]
    return dict(
        blocks=get("blocks", {}),
        dy_enabled=os.getenv("WITH_DOUYIN") == "1",
        dy_verification=douyin.challenge is not None,
        cooling={
            p.name: max(0, int(p.until - time.monotonic()))
            for p in (pacing.bili, pacing.dy, pacing.yt)
        },
        channels_enabled=os.getenv("WITH_CHANNELS") == "1",
        config=config(),
        large_defaults=Config().model_dump(
            include={"large_parts", "large_hours", "large_gib"}
        ),
        active_layout=get("active_layout"),
        boards=boards(),
        social=social(),
        quick=quick_status,
        warnings=warnings_for_ui(),
        snapshots=get("snapshots", {}),
        profile=get("profile", {}),
        subs=subscriptions(),
        running=busy(),
        manual_pending=manual_pending,
        progress=progress if busy() else "",
        next=nxt.strftime("%m-%d %H:%M:%S") if nxt else "-",
        logs=lines,
        parts=history(),
        counts=sql(
            "select count(*) total,count(case when error not in ('','处理中',?) then 1 end) errors,count(case when error=? then 1 end) restricted,count(case when error='处理中' then 1 end) pending from parts",
            (PREVIEW, PREVIEW),
        )[0],
    )


@app.post("/blocks")
async def save_blocks(rules: BlockRules):
    put("blocks", rules.model_dump())
    return rules


@app.post("/boards")
async def save_boards(b: Boards):
    put("boards", b.model_dump())


def apply_layout(layout):
    try:
        count = flatten_singles(data / "state.db", root, layout == "flat")
        if count:
            log.info("目录结构已切换 · 整理 %s 条单 P 记录", count)
        put("active_layout", layout)
    except (OSError, ValueError, sqlite3.Error) as e:
        log.error("整理目录失败，检查重名文件与权限 %s", reason(e))
        raise HTTPException(409, "整理目录失败，请检查重名文件与权限")


@app.post("/config")
async def save(c: Config):
    directory(c.path)
    cron = trigger(c)
    if not busy() and not quick_tasks and c.layout != get("active_layout"):
        apply_layout(c.layout)
    scheduler.reschedule_job("daily", trigger=cron)
    for name in ("douyin", "channels"):
        if scheduler.get_job(name):
            scheduler.reschedule_job(name, trigger=trigger(c))
    put("config", c.model_dump(mode="json"))
    creator_rules.set_limits(c)


@app.post("/sub")
async def sub(s: Sub, added: bool = False):
    global task
    if added and blocked("", s.uid):
        raise HTTPException(400, "此 UP 主已被拉黑")
    directory(s.path)
    if (
        "after" not in s.model_fields_set
        and not s.clear_date
        and (
            added
            or (
                s.enabled
                and not any(r["uid"] == s.uid and r["enabled"] for r in subscriptions())
            )
        )
    ):
        s.after = creator_rules.month_ago()
    name = ""
    if added:
        try:
            await pause()
            name = (await user.User(s.uid, credential=cred()).get_user_info())["name"]
        except Exception as ex:
            if "风控" in reason(ex):
                raise HTTPException(429, "B 站限制访问，请稍后添加")
            raise HTTPException(400, "无法读取主页，请检查 UID 或稍后重试")
    sql(
        "insert into subs(uid,name,source,rule) values(?,?,'manual',?) on conflict(uid) do update set rule=excluded.rule,active=1,name=case when excluded.name='' then subs.name else excluded.name end",
        (s.uid, name, s.model_dump_json()),
    )
    if added and s.enabled:
        previous = task if busy() else None

        async def check():
            if previous:
                await previous
            await run(False, only_uid=s.uid)

        task = asyncio.create_task(check())
        return {
            "message": name
            + (" 已排队，当前任务后检查" if previous else " 已开始检查并下载")
        }
    return {"message": "已保存"}


@app.post("/delete/{uid}")
async def delete(uid: int):
    sql("delete from subs where uid=?", (uid,))


active_batch = ContextVar("active_batch", default=None)


class DownloadBatch:
    """One job per BV. All entry points share the same transfer lane."""

    def __init__(self):
        self.jobs = []
        self.processed = 0
        self.reserved = set()
        self.stop = False
        self.access = asyncio.Lock()

    async def before_download(self):
        await pause()
        if self.stop:
            raise RuntimeError("412")

    async def execute(self):
        count = len(self.jobs)
        log.info("待下载 %d 条投稿，同平台逐条下载", count)
        jobs = iter(self.jobs)

        async def worker():
            global progress
            for bv, job in jobs:
                if self.stop:
                    return
                try:
                    progress = f"下载中 · {bv} · 已处理 {self.processed} 条"
                    await job()
                    self.processed += 1
                except Exception as e:
                    log.error("%s 下载失败 %s", bv, reason(e))
                    if "风控" in reason(e):
                        self.stop = True
                        return

        token = active_batch.set(self)
        try:
            await worker()
        finally:
            active_batch.reset(token)
        if self.stop:
            raise RuntimeError("412")


async def pause():
    batch = active_batch.get()
    if batch is None:
        await pacing.bili.interval()
        return
    async with batch.access:
        if batch.stop:
            raise RuntimeError("412")
        await pacing.bili.interval()
        if batch.stop:
            raise RuntimeError("412")


async def follows(c):
    me = await user.get_self_info(c)
    u = user.User(me["mid"], credential=c)
    found = {}
    pn = 1
    while True:
        await pause()
        resp = await u.get_followings(pn=pn, ps=50)
        items = resp.get("list") or []
        before = len(found)
        found.update({int(x["mid"]): x["uname"] for x in items})
        if len(found) >= resp.get("total", float("inf")):
            break
        if before == len(found):
            raise ValueError("关注列表不完整")
        if len(items) < 50 and "total" not in resp:
            break
        pn += 1
    with closing(sqlite3.connect(data / "state.db")) as db:
        db.execute("update subs set active=0 where source='follow'")
        for uid, name in found.items():
            db.execute(
                "insert into subs(uid,name,source,rule) values(?,?,'follow',?) on conflict(uid) do update set name=excluded.name,active=1",
                (uid, name, Sub(uid=uid, enabled=False).model_dump_json()),
            )
        db.commit()
    log.info("关注同步完成，共 %s 人", len(found))


async def posts(u, after, limit):
    seen = set()
    pn = 1
    while True:
        await pause()
        r = await u.get_videos(pn=pn, ps=30)
        items = r["list"]["vlist"]
        if not items:
            break
        old = len(seen)
        for x in items:
            if x["bvid"] in seen:
                continue
            seen.add(x["bvid"])
            if not after or day(x["created"]) >= str(after):
                yield x
            if limit and len(seen) >= limit:
                return
        if (
            len(seen) == old
            or len(items) < 30
            or (after and day(items[-1]["created"]) < str(after))
        ):
            break
        pn += 1


async def cover(url, dst):
    async with httpx.AsyncClient(timeout=30) as client:
        res = await client.get(url.replace("http:", "https:"))
        res.raise_for_status()
    tmp = Path(str(dst) + ".tmp")
    with Image.open(io.BytesIO(res.content)) as im:
        im.convert("RGB").save(tmp, "JPEG", quality=95)
    tmp.replace(dst)


def reason(e):
    code = getattr(e, "code", None)
    if pacing.limited(e):
        pacing.bili.suspend()
        return "风控，暂停本平台 30–60 分钟"
    if isinstance(e, ValueError) and str(e) in {
        "没有视频流",
        "没有音频流",
        "续传目录包含链接",
        "流文件大小不符，下次仅重试异常流",
        "视频时长与投稿不一致，暂不归档",
    }:
        return str(e)
    if isinstance(e, OSError):
        return f"文件系统错误 {e.errno}"
    return type(e).__name__ + (f" ({code})" if code else "")


def exists(p):
    return p.is_file() and p.stat().st_size > 0


retry_after = {}
PREVIEW = "充电专属 · 当前账号仅可试看"


def due_transfers():
    return sql(
        """select key,value from kv where key like 'transfer:%'
           and coalesce(json_extract(value,'$.check_access'),0)<=?""",
        (time.time(),),
    )


def preview_only(info):
    return (
        info.get("is_upower_exclusive")
        and info.get("is_upower_preview")
        and not info.get("is_upower_play")
    )


def hold_preview(bv):
    # Keep the original destination and queue identity across restarts.
    transfer = get("transfer:" + bv)
    if transfer:
        transfer["check_access"] = int(time.time()) + 86400
        put("transfer:" + bv, transfer)
    sql("update parts set error=? where bvid=? and video=0", (PREVIEW, bv))
    log.info("%s %s，跳过不完整视频", bv, PREVIEW)


async def retry_downloads():
    """Retry interrupted files without refreshing every subscription."""
    global task
    now = time.monotonic()
    for gate in (pacing.bili, pacing.dy, pacing.yt):
        due, delay = retry_after.get(gate, (0, 60))
        if now < max(due, gate.until):
            continue
        if gate is pacing.bili:
            if busy() or quick_tasks:
                continue
            pending = bool(due_transfers())
            if pending:
                task = asyncio.create_task(resume_transfers(None))
        elif gate is pacing.dy:
            if (
                os.getenv("WITH_DOUYIN") != "1"
                or douyin.busy()
                or douyin.pending
                or not (douyin.folder / "library.sqlite").is_file()
            ):
                continue
            account = (douyin.get("session") or {}).get("me", {}).get("uid")
            pending = bool(
                account
                and douyin.sql(
                    "select 1 from settings where k like 'transfer:%' limit 1"
                )
                and any(douyin.unfinished(account))
            )
            if pending:
                douyin.pending["resume"] = account
                douyin.drain_pending()
        else:
            if os.getenv("WITH_CHANNELS") != "1" or channels.busy():
                continue
            pending = channels.resume_downloads()
        if pending:
            retry_after[gate] = (now + delay, min(delay * 2, 1800))
        else:
            retry_after.pop(gate, None)


async def resume_transfers(previous):
    if previous:
        await previous
    for row in due_transfers():
        bv = row["key"].split(":", 1)[1]
        item = json.loads(row["value"])
        if blocked(bv) or bv in get("paused_videos", []):
            continue
        uid = item.get("uid")
        if uid and not any(s["enabled"] and s["uid"] == uid for s in subscriptions()):
            continue
        ep = item["episode"]
        episode = (Path(ep[0]), ep[1]) if ep else None
        target = Path(item["target"])
        if not target.resolve().is_relative_to(root):
            continue
        try:
            await process(
                bv,
                target,
                cred(),
                config(),
                set(),
                uid=uid,
                source=item["source"],
                episode=episode,
            )
            if complete(bv):
                sql("delete from kv where key=?", (row["key"],))
        except Exception as exc:
            log.warning("%s 恢复下载失败 %s", bv, reason(exc))
            if pacing.limited(exc):
                break


@pacing.bili.serial
async def part(v, info, p, target, cfg, archive=None):
    bv, cid, n = info["bvid"], p["cid"], p["page"]
    folder, stem = names(info, p)
    folder = archive or target / folder
    if len(info["pages"]) == 1:
        stem = folder.name
        if cfg.layout == "flat" or info.get("episode_id"):
            folder = folder.parent
    movie = folder / (stem + "." + cfg.container)
    errors = []
    key = (bv, cid, n)
    prev = sql("select * from parts where cid=? order by video desc", (cid,))
    # Preserve a previous cut when an uploader replaces the video under the same title.
    if sql("select 1 from parts where path=? and cid<>?", (str(movie), cid)):
        name, stamp = (
            split_stamp(movie.stem)
            if not info.get("episode_id")
            else (movie.stem, "修订")
        )
        movie = movie.with_stem(
            f"{stamp}_{name}_cid{cid}"
            if movie.stem.startswith(stamp + "_")
            else f"{name}_cid{cid}_{stamp}"
        )
    if prev:
        old = Path(prev[0]["path"])
        if old.resolve().is_relative_to(root) and exists(old):
            movie = old
            folder = old.parent
            key = tuple(prev[0][k] for k in ("bvid", "cid", "page"))
    xml, ass = movie.with_suffix(".xml"), movie.with_suffix(".ass")
    jpg = movie.with_suffix(".jpg")
    paths = [movie, xml, ass, jpg]
    if not all(f.resolve().is_relative_to(root) for f in paths):
        raise ValueError("非法路径")

    downloaded = (
        (prev[0]["downloaded"] if prev and prev[0]["path"] == str(movie) else None)
        if exists(movie)
        else None
    )
    refreshed = prev[0]["refreshed"] if prev and downloaded else None

    segments = prev[0]["segments"] if prev and exists(movie) else ""
    title = info["title"]
    part_title = p["part"] if len(info["pages"]) > 1 else ""

    def record(err):
        nonlocal downloaded
        if exists(movie) and not downloaded:
            downloaded = movie.stat().st_mtime
        sql(
            "insert or replace into parts(bvid,cid,page,path,video,xml,ass,cover,error,downloaded,refreshed,title,part_title,segments) values(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                *key,
                str(movie),
                *[int(exists(f)) for f in paths],
                err,
                downloaded,
                refreshed,
                title,
                part_title,
                segments,
            ),
        )

    if (
        prev
        and prev[0]["path"] == str(movie)
        and not prev[0]["error"]
        and all(
            exists(f) for f, on in zip(paths, [True, True, cfg.ass, cfg.cover]) if on
        )
    ):
        if key[0] == bv and (title, part_title) != (
            prev[0]["title"],
            prev[0]["part_title"],
        ):
            sql(
                "update parts set title=?,part_title=? where bvid=? and cid=? and page=?",
                (title, part_title, *key),
            )
        return
    log.info("%s P%02d · %s", bv, n, stem)
    new_video = not exists(movie)
    stage = "建目录"
    stop = False
    try:
        folder.mkdir(parents=True, exist_ok=True)
        record("处理中")
        for stage, f, on in zip(
            ["视频", "XML", "ASS", "封面"], paths, [True, True, cfg.ass, cfg.cover]
        ):
            if not on or exists(f):
                continue
            try:
                existing = None
                if f == jpg and len(info["pages"]) > 1:
                    existing = next(
                        (
                            x
                            for x in folder.glob("*.jpg")
                            if not x.is_symlink() and exists(x)
                        ),
                        None,
                    )
                if f == movie and active_batch.get() is not None:
                    await active_batch.get().before_download()
                elif (
                    f != ass
                    and not existing
                    and not (info.get("_quick") and f == movie and n == 1)
                ):
                    await pause()
                if f == movie:
                    extra = (
                        info.get("episode_id"),
                        p.get("duration")
                        or (info.get("duration") if len(info["pages"]) == 1 else 0)
                        or 0,
                        info.get("_approved", False),
                        cfg.large_gib,
                    )
                    async with pacing.bili.transfer():
                        if denied(info):
                            record("黑名单已阻止下载")
                            return
                        ep = info.get("_episode")
                        put(
                            "transfer:" + bv,
                            dict(
                                target=str(target),
                                source=info.get("_source", "sub"),
                                uid=info.get("_uid"),
                                episode=[str(ep[0]), ep[1]] if ep else None,
                            ),
                        )
                        worker = asyncio.create_task(
                            asyncio.to_thread(
                                download, bv, n, movie, cookies, cfg.codec, *extra, cid
                            )
                        )
                        try:
                            await asyncio.shield(worker)
                        except asyncio.CancelledError:
                            await worker
                            raise
                    record("处理中")
                elif f == xml:
                    await fetch_xml(
                        v,
                        cid,
                        xml,
                        bool(segments and cfg.ass),
                        segments,
                        cfg.merge_comments,
                    )
                elif f == ass:
                    if exists(xml):
                        await asyncio.to_thread(convert, xml, ass, cfg.merge_comments)
                else:
                    if existing:
                        tmp = jpg.with_suffix(".jpg.tmp")
                        shutil.copyfile(existing, tmp)
                        tmp.replace(jpg)
                    else:
                        await cover(info["pic"], jpg)
                if not exists(f):
                    raise ValueError("空文件")
            except LargeStream as exc:
                check_size(
                    bv,
                    info,
                    info["_source"],
                    cfg,
                    folder,
                    info.get("_episode"),
                    actual=exc.args[0],
                )
                record("等待大任务确认")
                return
            except Exception as e:
                errors.append(stage + " " + reason(e))
                if "风控" in errors[-1]:
                    stop = True
                    if active_batch.get() is not None:
                        active_batch.get().stop = True
                    break
    except Exception as e:
        errors.append(stage + " " + reason(e))
    if not info.get("episode_id") and key[0] == bv:
        stamp_media(movie, info.get("pubdate"))
    record(" / ".join(errors))
    if new_video and exists(movie):
        notifications.event("digest", "B 站", bv, title)
    elif new_video and errors:
        notifications.event("failure", "B 站", bv, title)
    if complete(bv):
        sql("delete from kv where key=?", ("transfer:" + bv,))
    log.info("%s P%02d · %s", bv, n, " / ".join(errors) or "已完成")
    if stop:
        raise RuntimeError("412")


@pacing.bili.serial
async def fetch_xml(v, cid, xml, make_ass, segments="", mode="similar"):
    if segments:
        manifest = json.loads(segments)
        sources = []
        for item in manifest:
            if sources:
                await pause()
            sources.append(await v.get_danmaku_xml(cid=item["cid"]))
        raw = xml_timeline(sources, manifest).decode()
    else:
        raw = await v.get_danmaku_xml(cid=cid)
    tree = ElementTree.fromstring(raw)
    if tree.tag != "i" or tree.findtext("chatid", str(cid)) != str(cid):
        raise ValueError("XML 或 CID 不匹配")
    # Prepare both sidecars before replacing either of the existing files.
    with tempfile.NamedTemporaryFile(
        dir=xml.parent, suffix=".xml", delete=False
    ) as temp:
        src = Path(temp.name)
    sub = src.with_suffix(".ass")
    try:
        src.write_bytes(raw.encode())
        if make_ass:
            await asyncio.to_thread(convert, src, sub, mode)
            if not exists(sub):
                raise ValueError("ASS")
        src.replace(xml)
        if make_ass:
            sub.replace(xml.with_suffix(".ass"))
    finally:
        for f in (src, sub, Path(str(sub) + ".tmp")):
            f.unlink(missing_ok=True)


async def refresh_recent(c, cfg, before=None):
    window = cfg.refresh_days * 86400
    if not window:
        log.info("弹幕仅首次下载，不进行定期更新")
        return 0
    now = time.time()
    rows = sql(
        "select rowid,* from parts where video=1 and downloaded>? and downloaded<=? order by downloaded",
        (now - window, now if before is None else before),
    )
    count = 0
    for r in rows:
        if blocked(r["bvid"], get("owner:" + r["bvid"]), r["title"], r["part_title"]):
            continue
        path = Path(r["path"])
        if not path.resolve().is_relative_to(root) or not exists(path):
            continue
        try:
            await pause()
            if time.time() - r["downloaded"] >= window:
                continue
            v = video.Video(bvid=r["bvid"], credential=c)
            await fetch_xml(
                v,
                r["cid"],
                path.with_suffix(".xml"),
                cfg.ass,
                r["segments"],
                cfg.merge_comments,
            )
            stamp_media(path, get("published:" + r["bvid"]))
            sql(
                "update parts set xml=1,ass=?,refreshed=? where rowid=?",
                (int(exists(path.with_suffix(".ass"))), time.time(), r["rowid"]),
            )
            count += 1
        except Exception as e:
            log.error("弹幕刷新失败 %s P%s · %s", r["bvid"], r["page"], reason(e))
            if "风控" in reason(e):
                raise
    log.info("%d 天内弹幕更新完成，共 %d 条视频", cfg.refresh_days, count)
    return count


async def get_board(key, b):
    if key == "popular":
        res = await hot.get_hot_videos(pn=1, ps=b.limit)
    elif key == "weekly":
        week = b.week
        if not week:
            week = (await hot.get_weekly_hot_videos_list())["list"][0]["number"]
            await pause()
        res = await hot.get_weekly_hot_videos(week)
        log.info("每周必看 · 第 %s 期", week)
    else:
        res = await rank.get_rank()
    return res["list"][: b.limit]


def archive_init():
    sql(
        "create table if not exists archives(bvid text primary key,source text,folder text)"
    )
    # Databases predating source tracking used creator folders for all downloads.
    if get("layout_v2"):
        return
    picks = winners(get("snapshots", {}))
    for row in sql("select bvid,path from parts group by bvid"):
        bv = row["bvid"]
        source = picks.get(bv, "sub")
        parent = (
            directory(config().path) / BOARD_NAMES[source]
            if source != "sub"
            else Path(row["path"]).parent.parent
        )
        relocate(data / "state.db", root, bv, source, parent)
    put("layout_v2", True)


def board_due(now, b, history):
    today = now.date().isoformat()
    due = []
    for key in BOARD_NAMES:
        if not getattr(b, key):
            continue
        h = history.get(key, {})
        if h.get("day") != today:
            if now.hour == 10 or h.get("planned") == today:
                due.append(key)
        elif not h.get("done") and h["tries"] < 3 and now.timestamp() >= h["next"]:
            due.append(key)
    return due


async def board_tick():
    global task
    b = boards()
    now = datetime.now(TZ)
    history = get("board_history", {})
    due = board_due(now, b, history)
    if busy() or quick_tasks:
        if now.hour == 10 and due:
            for key in due:
                history.setdefault(key, {})["planned"] = now.date().isoformat()
            put("board_history", history)
        return
    if due or any(
        getattr(b, k)
        and h.get("pending")
        and h.get("day") == now.date().isoformat()
        and h.get("resume_at", float("inf")) <= time.time()
        for k, h in history.items()
    ):
        task = asyncio.create_task(board_run(b, due))


async def collect_boards(b, due=None):
    snapshots = get("snapshots", {}) if due is not None else {}
    history = get("board_history", {})
    now = datetime.now(TZ)
    day_key = now.date().isoformat()
    for key in ("ranking", "popular", "weekly"):
        label = BOARD_NAMES[key]
        if not getattr(b, key) or (due is not None and key not in due):
            continue
        old = history.get(key, {})
        tries = (old.get("tries", 0) if old.get("day") == day_key else 0) + 1
        h = history[key] = dict(day=day_key, tries=tries, done=False)
        try:
            await pause()
            rows = await get_board(key, b)
            if not rows:
                raise ValueError("空榜单")
            snapshots[key] = [
                dict(bvid=x["bvid"], title=x["title"], uid=x["owner"]["mid"])
                for x in rows
            ]
            h["done"] = True
            h["pending"] = True
            log.info("%s · 取前 %d 条", label, len(rows))
        except Exception as e:
            h["next"] = time.time() + (4 if tries == 1 else 8) * 3600
            log.warning(
                "%s 第 %d 次读取失败 %s · %s",
                label,
                tries,
                reason(e),
                "今日停止"
                if tries >= 3
                else ("4 小时后重试" if tries == 1 else "8 小时后重试"),
            )
            if "风控" in reason(e):
                # Stop API calls for this pass; defer unrequested boards without charging an attempt.
                for rest in due or []:
                    if (
                        rest == key
                        or history.get(rest, {}).get("done")
                        and history[rest].get("day") == day_key
                    ):
                        continue
                    if history.get(rest, {}).get("day") != day_key:
                        history[rest] = dict(
                            day=day_key, tries=0, next=h["next"], done=False
                        )
                    else:
                        history[rest]["next"] = max(
                            history[rest].get("next", 0), h["next"]
                        )
                for entry in history.values():
                    if entry.get("pending"):
                        entry["resume_at"] = time.time() + 4 * 3600
                put("board_history", history)
                put("snapshots", snapshots)
                raise
        put("board_history", history)
        put("snapshots", snapshots)
    return snapshots


async def board_run(b, due):
    global progress
    progress = "正在检查每日榜单"
    try:
        snaps = await collect_boards(b, due)
        cfg = config()
        c = cred()
        seen = set()
        batch = DownloadBatch()
        history = get("board_history", {})
        ready = {
            k: v
            for k, v in snaps.items()
            if getattr(b, k) and history.get(k, {}).get("pending")
        }
        for key in ready:
            history[key].pop("resume_at", None)
        put("board_history", history)
        for bv, source in winners(ready).items():
            item = next(x for x in snaps[source] if x["bvid"] == bv)
            if blocked(bv, item["uid"], item["title"]):
                continue
            progress = "检查" + BOARD_NAMES[source]
            await process(
                bv, directory(cfg.path), c, cfg, seen, source=source, batch=batch
            )
        await batch.execute()
        for key in ready:
            history[key]["pending"] = False
        put("board_history", history)
    except Exception as ex:
        log.error("榜单任务停止 %s", reason(ex))


async def try_merge(base, bv, pages, cfg):
    try:
        result = await asyncio.to_thread(
            merge_short, data / "state.db", root, base, bv, pages, cfg
        )
        if result.startswith("已无损"):
            for r in sql("select path from parts where bvid=?", (bv,)):
                stamp_media(Path(r["path"]), get("published:" + bv))
        log.info("%s · %s", bv, result)
        return result.startswith(("已无损", "总时长"))
    except Exception as e:
        log.error("%s 无损合并未通过，保留原分 P · %s", bv, reason(e))
        return False


async def upgrade_parts(pending):
    c = cred()
    success = True
    for item in pending:
        bv = item["bvid"]
        try:
            base = Path(
                sql("select folder from archives where bvid=?", (bv,))[0]["folder"]
            )
            await pause()
            info = await video.Video(bvid=bv, credential=c).get_info()
            pages = info["pages"]
            success = await try_merge(base, bv, pages, config()) and success
        except Exception as e:
            success = False
            log.error("%s 旧分 P 检查失败 %s", bv, reason(e))
            if "风控" in reason(e):
                break
    if success:
        put("short_parts_checked", True)
    log.info("已有多 P 视频检查结束")


async def download_post(v, info, target, cfg, archive):
    for page in info["pages"]:
        await part(v, info, page, target, cfg, archive)
        if denied(info) or info["bvid"] in get("warnings", {}):
            return
    if len(info["pages"]) > 1:
        await try_merge(archive, info["bvid"], info["pages"], cfg)
    if info.get("_uid") and info.get("_source") == "sub" and not info.get("episode_id"):
        apply_retention(
            [r for r in subscriptions() if r["uid"] == info["_uid"]], capacity_only=True
        )


def missing_media(pages):
    missing = set()
    for p in pages:
        records = sql("select path from parts where cid=?", (p["cid"],))
        if not any(exists(Path(r["path"])) for r in records):
            missing.add(p["cid"])
    return missing


def episode_path(show, season, e):
    show = clean(show)
    title = clean(e.get("long_title") or "第" + str(e["title"]) + "集")
    title = (
        title.encode()[: 220 - len(show.encode())].decode(errors="ignore").rstrip(" .")
    )
    return (
        Path("番剧")
        / show
        / f"Season {season}"
        / f"S{season:02}E{int(e['title']):02}-{title}-{show}"
    )


def season_number(label):
    match = re.search(
        r"第\s*([一二三四五六七八九十两0-9]+)\s*[季期]|\bSeason\s*(\d+)|\bS(\d+)\b",
        label,
        re.I,
    )
    if not match:
        return None
    value = next(x for x in match.groups() if x).replace("两", "二")
    if value.isdecimal():
        return int(value)
    digits = "零一二三四五六七八九"
    if "十" in value:
        left, _, right = value.partition("十")
        if len(left) <= 1 and len(right) <= 1 and "十" not in right:
            return (digits.index(left) if left else 1) * 10 + digits.index(right)
    if len(value) == 1:
        return digits.index(value)
    return None


def series_metadata(raw):
    title = raw.get("title") or raw["season_title"]
    label = next(
        (
            x.get("season_title", "")
            for x in raw.get("seasons") or []
            if x.get("season_id") == raw.get("season_id")
        ),
        "",
    )
    season = season_number(label) or season_number(title) or 1
    name = (
        (raw.get("series") or {}).get("series_title")
        if season_number(label) or season_number(title)
        else None
    )
    name = (
        name
        or re.sub(
            r"\s*(?:第\s*[一二三四五六七八九十两0-9]+\s*[季期]|Season\s*\d+|\bS\d+)\s*$",
            "",
            title,
            flags=re.I,
        ).strip()
        or title
    )
    return name, season


async def resolve_series(line):
    key, name, season = series_rule(line)
    token = key.rsplit("/", 1)[-1]
    ep = token.startswith("ep")
    num = int(token[2:])
    b = bangumi.Bangumi(**({"epid": num} if ep else {"ssid": num}))
    eps = (await b.get_episode_list())["main_section"]["episodes"]
    if not name or not season:
        detected, n = series_metadata((await b.get_raw())[0])
        name = name or detected
        season = season or n
    eps = [dict(e) for e in eps if re.fullmatch(r"[0-9]{1,5}", str(e.get("title", "")))]
    if not eps:
        raise ValueError("没有数字集号的正片")
    if season > 1 and int(eps[0]["title"]) > 1:
        offset = int(eps[0]["title"]) - 1
        for e in eps:
            e["title"] = str(int(e["title"]) - offset)
    if ep:
        pos = next((i for i, e in enumerate(eps) if e["id"] == num), None)
        if pos is None:
            raise ValueError("未找到该集正片")
        eps = eps[pos:] if key.startswith("https://") else eps[pos : pos + 1]
    return name, season, eps


@app.post("/series-preview")
async def preview_series(cfg: Config):
    results = []
    for line in cfg.series.splitlines():
        if results:
            await pause()
        try:
            name, season, eps = await resolve_series(line)
            key = series_rule(line)[0]
            mode = (
                "仅本集"
                if key.startswith("ep")
                else "从此集追更"
                if "/ep" in key
                else "整季追更"
            )
            results.append(f"{episode_path(name, season, eps[0]).name} · {mode}")
        except Exception as exc:
            results.append("暂时无法识别，请检查正片链接")
            if "风控" in reason(exc):
                break
    return results


async def series_jobs(cfg, c, seen, batch):
    for line in cfg.series.splitlines():
        key = series_rule(line)[0]
        try:
            await pause()
            name, season, eps = await resolve_series(line)
            available = [
                e
                for e in eps
                if e.get("status") == 2
                and e.get("badge") in ("", "限免")
                and e.get("cid")
            ]
            series_key = "season-" + key.rsplit("/", 1)[-1]
            remaining = [
                e for e in available if not complete(aid2bvid(e["aid"]), False)
            ]
            if remaining:
                group = dict(
                    title=f"{name} Season {season}",
                    pages=[
                        dict(cid=e["cid"], duration=(e.get("duration") or 0) / 1000)
                        for e in remaining
                    ],
                )
                if check_size(
                    series_key,
                    group,
                    "series",
                    cfg,
                    directory(cfg.path),
                    season_line=line,
                ):
                    continue
            count = 0
            for e in eps:
                if (
                    e.get("status") != 2
                    or e.get("badge") not in ("", "限免")
                    or not re.fullmatch(r"[0-9]{1,5}", str(e["title"]))
                    or not e.get("cid")
                ):
                    continue
                count += 1
                rows = sql("select path,error from parts where cid=?", (e["cid"],))
                if any(
                    not r["error"]
                    and all(
                        exists(Path(r["path"]).with_suffix(ext))
                        for ext in [Path(r["path"]).suffix, ".xml"]
                        + ([".ass"] if cfg.ass else [])
                        + ([".jpg"] if cfg.cover else [])
                    )
                    for r in rows
                ):
                    continue
                await process(
                    aid2bvid(e["aid"]),
                    directory(cfg.path),
                    c,
                    cfg,
                    seen,
                    source="series",
                    batch=batch,
                    episode=(episode_path(name, season, e), e),
                )
            log.info("番剧 %s 可用免费正片 %d 集", key, count)
        except Exception as ex:
            log.error("番剧 %s 检查失败 %s", key, reason(ex))
            if "风控" in reason(ex):
                raise


def video_lock(bv):
    return video_locks.setdefault(bv, asyncio.Lock())


async def process(
    bv,
    target,
    c,
    cfg,
    seen,
    uid=None,
    source="sub",
    batch=None,
    episode=None,
    prepared=None,
):
    if blocked(bv, uid):
        return
    if not episode and not prepared and bv in quick_tasks:
        log.info("%s 已暂停或正在单独下载，本轮跳过", bv)
        return
    async with video_lock(bv):
        return await process_locked(
            bv, target, c, cfg, seen, uid, source, batch, episode, prepared
        )


async def process_locked(
    bv, target, c, cfg, seen, uid, source, batch, episode, prepared
):
    if (
        not prepared
        and (get("transfer:" + bv) or {}).get("check_access", 0) > time.time()
    ):
        return
    if bv in seen or blocked(bv, uid):
        return
    seen.add(bv)
    try:
        if prepared:
            v, info = prepared
            info["_quick"] = True
        else:
            await pause()
            v = video.Video(bvid=bv, credential=c)
            info = await v.get_info()
        if denied(info) or (episode and blocked(bv, None, episode[0].name)):
            log.info("%s 命中黑名单，跳过", bv)
            if prepared:
                quick_status[bv] = "命中黑名单，已跳过"
            return
        if not episode and preview_only(info):
            hold_preview(bv)
            return
        if info.get("owner", {}).get("mid"):
            put("owner:" + bv, info["owner"]["mid"])
        if not episode and (
            info.get("redirect_url")
            or sql("select 1 from archives where source='series' and bvid=?", (bv,))
        ):
            log.info("%s 番剧由番剧订阅独立管理", bv)
            return
        if not info["pages"]:
            raise ValueError("缺少分 P")
        if episode:
            rel, e = episode
            if e["cid"] not in [p["cid"] for p in info["pages"]] or not info.get(
                "duration"
            ):
                raise ValueError("剧集信息不匹配")
            info.update(
                episode_id=e["id"],
                title=rel.name,
                pages=[dict(cid=e["cid"], part=rel.name, page=1)],
                pic=e["cover"],
            )
            parent = target / rel.parent
        else:
            rel = names(info, info["pages"][0])[0]
            if source != "sub":
                rule = next(
                    (
                        r
                        for r in subscriptions()
                        if r["enabled"] and r["uid"] == info["owner"].get("mid")
                    ),
                    None,
                )
                if rule:
                    uid = rule["uid"]
                    target = directory(rule["path"] or cfg.path)
                    source = "sub"
                elif source == "like" and not prepared and c and c.has_sessdata():
                    await pause()
                    if await v.has_favoured():
                        source = "favorite"
            parent = target / (SOURCE_NAMES[source] if source != "sub" else rel.parent)
        if uid and source == "sub" and not prepared and not episode:
            selected = next(
                (r for r in subscriptions() if r["uid"] == uid and r["enabled"]), None
            )
            if selected and not selected.get("clear_date"):
                since = selected.get("after") or cfg.after
                if (
                    since
                    and day(info["pubdate"]) < str(since)
                    and not complete(bv, full=False)
                ):
                    return
        if uid:
            # Keep existing co-author folders, avoid spawning new ones for collaborations.
            current = sql("select name from subs where uid=?", (uid,))
            original = (
                clean(current[0]["name"]) if current and current[0]["name"] else ""
            )
            if original and (
                info["owner"].get("mid") != uid
                or (not parent.exists() and (target / original).is_dir())
            ):
                parent = target / original
            if not original or info["owner"].get("mid") == uid:
                sql("update subs set name=? where uid=?", (parent.name, uid))
        archive = await asyncio.to_thread(
            relocate, data / "state.db", root, bv, source, parent
        )
        if archive is None:
            with closing(sqlite3.connect(data / "state.db")) as db:
                archive = available_base(db, parent / rel.name)
            if not archive.resolve().is_relative_to(root):
                raise ValueError("非法归档路径")
            sql("insert into archives values(?,?,?)", (bv, source, str(archive)))
        if not episode and get("published:" + bv) != info.get("pubdate"):
            archive = (
                await asyncio.to_thread(
                    migrate_time, data / "state.db", root, bv, info["pubdate"]
                )
                or archive
            )
        pages = info["pages"]
        put("pages:" + bv, len(pages))
        combined = sql(
            "select path,segments from parts where bvid=? and segments!=''", (bv,)
        )
        if combined and exists(Path(combined[0]["path"])):
            stored = json.loads(combined[0]["segments"])
            if [x["cid"] for x in stored] != [x["cid"] for x in pages]:
                log.warning("%s 分 P 列表变更，已保留原合并视频，请核对", bv)
                return
            await part(v, {**info, "pages": pages[:1]}, pages[0], target, cfg, archive)
            return
        info.update(_source=source, _episode=episode, _uid=uid)
        if missing_media(pages) and check_size(bv, info, source, cfg, archive, episode):
            return
        job = partial(download_post, v, info, target, cfg, archive)
        missing = missing_media(pages) if batch is not None else set()
        if not missing:
            await job()
        elif not missing.intersection(batch.reserved):
            batch.reserved.update(missing)

            async def queued():
                async with video_lock(bv):
                    current = sql("select folder from archives where bvid=?", (bv,))
                    await download_post(
                        v,
                        info,
                        target,
                        cfg,
                        Path(current[0]["folder"]) if current else archive,
                    )

            batch.jobs.append((bv, queued))
        else:
            log.info("%s 已有相同 CID 排队，跳过重复下载", bv)
    except Exception as e:
        notifications.event("failure", "B 站", bv, bv)
        log.error("%s 处理失败 %s", bv, reason(e))
        if "风控" in reason(e):
            raise


async def run(sync_only, resume=False, manual=False, only_uid=None):
    global progress
    progress = "正在检查订阅"
    started = time.time()
    cfg = config()
    c = cred()
    log.info("开始%s", "同步关注" if sync_only else "检查订阅")
    try:
        if (cfg.sync and not only_uid) or sync_only:
            try:
                await follows(c)
            except Exception as e:
                log.error("同步失败 %s", reason(e))
                if "风控" in reason(e):
                    return
        if sync_only:
            return
        selected_uids = only_uid if isinstance(only_uid, set) else {only_uid}
        sources = [s for s in subscriptions() if s["enabled"]]
        sources = [
            r
            for r in sources
            if (not only_uid or r["uid"] in selected_uids) and not blocked("", r["uid"])
        ]
        checked = []
        seen = set()
        batch = DownloadBatch()
        completed = {}
        if resume or manual:
            # Only skip intact single-page files from this interrupted batch.
            for r in sql(
                "select p.path,p.bvid,a.source,a.folder from parts p join archives a on a.bvid=p.bvid where p.error=''"
            ):
                f = Path(r["path"])
                if f.stem != Path(r["folder"]).name or not all(
                    exists(x)
                    for x in (
                        f,
                        f.with_suffix(".xml"),
                        f.with_suffix(".ass"),
                        f.with_suffix(".jpg"),
                    )
                ):
                    continue
                completed[r["bvid"]] = r["source"]

        async def flush():
            if batch.jobs:
                await batch.execute()
                batch.jobs.clear()

        for i, s in enumerate(sources, 1):
            uid = s["uid"]
            label = f"检查订阅 {i}/{len(sources)} · {s['name'] or uid}"
            progress = label
            log.info("检查 UID %s", uid)
            try:
                u = user.User(uid, credential=c)
                after = None if s["clear_date"] else s["after"] or cfg.after
                limit = cfg.limit if s["limit"] is None else s["limit"]
                if s.get("auto_clean"):
                    limit = min(limit or s["keep"], s["keep"])
                target = directory(s["path"] or cfg.path)
                async for x in posts(u, after, limit):
                    if blocked(x["bvid"], uid, x.get("title")):
                        continue
                    if completed.get(x["bvid"]) == "sub":
                        seen.add(x["bvid"])
                        continue
                    await process(x["bvid"], target, c, cfg, seen, uid, batch=batch)
                    if manual and len(batch.jobs) >= 4:
                        await flush()
                        progress = label
                checked.append(s)
            except Exception as e:
                log.error("UID %s 检查失败 %s", uid, reason(e))
                if "风控" in reason(e):
                    return
        if manual:
            await flush()
        if only_uid:
            await flush()
            apply_retention(checked)
            return
        if social().favorite or social().like:
            try:
                await social_jobs(c, cfg, seen, batch)
            except Exception as ex:
                log.error("账号动态检查失败 %s", reason(ex))
                if "风控" in reason(ex):
                    raise
            if manual:
                await flush()
        progress = "正在检查番剧"
        await series_jobs(cfg, c, seen, batch)
        await flush()
        finish_social(batch)
        if not resume:
            apply_retention(checked)
            progress = "正在更新旧视频弹幕"
            await refresh_recent(c, cfg, started)
        log.info("本次共检查 %d 个不同 BV", len(seen))
    except Exception as e:
        log.error("任务提前结束 %s", reason(e))
    finally:
        log.info("本次任务结束")
        if not quick_tasks and get("active_layout") != config().layout:
            try:
                apply_layout(config().layout)
            except HTTPException:
                pass


async def start(sync_only=False, resume=False):
    global task
    if busy():
        return False
    task = asyncio.create_task(run(sync_only, resume))
    return True


@app.post("/run")
async def launch(sync: bool = False, resume: bool = False):
    if not await start(sync, resume):
        raise HTTPException(409, "已有任务进行中")


@app.post("/sub/check")
async def check_selected(uids: list[int]):
    global task
    if busy() or manual_pending:
        raise HTTPException(409, "已有任务进行中")
    selected = set(uids)
    if not selected or not selected.issubset(
        {r["uid"] for r in subscriptions() if r["enabled"]}
    ):
        raise HTTPException(400, "请指定已启用的订阅")
    task = asyncio.create_task(run(False, manual=True, only_uid=selected))
    return {"checking": len(selected)}


@app.post("/manual")
async def trigger_manual():
    global task, manual_pending
    if manual_pending:
        return {"queued": True}
    previous = task if busy() else None
    manual_pending = previous is not None

    async def dispatch():
        global manual_pending
        if previous:
            try:
                await previous
            except Exception as exc:
                log.error("上一轮任务异常 %s", reason(exc))
            finally:
                manual_pending = False
        await run(False, manual=True)

    task = asyncio.create_task(dispatch())
    return {"queued": previous is not None}


@app.post("/social")
async def save_social(value: Social):
    put("social", value.model_dump())


def complete(bv, full=True):
    rows = sql("select path,error,segments from parts where bvid=?", (bv,))
    return (
        bool(rows)
        and (bool(rows[0]["segments"]) or len(rows) >= get("pages:" + bv, 1))
        and all(exists(Path(r["path"])) and (not full or not r["error"]) for r in rows)
    )


async def social_jobs(c, cfg, seen, batch, pending_only=False):
    global progress
    settings = social()
    if not c or not c.has_sessdata():
        log.warning("收藏和点赞需要先绑定 B 站账号")
        return
    await pause()
    uid = int((await user.get_self_info(c))["mid"])
    if uid != get("profile", {}).get("uid"):
        raise ValueError("账号不匹配")
    batch.social_keys = []
    for source in ("favorite", "like"):
        if not getattr(settings, source):
            continue
        label = SOURCE_NAMES[source]
        progress = f"读取账号{label}"
        key = f"social:{uid}:{source}"
        old = get(key, {})
        try:
            items = (
                None
                if pending_only
                else (
                    await feeds.favorites(uid, c, pause, old.get("stamp"))
                    if source == "favorite"
                    else await feeds.likes(uid, c, pause)
                )
            )
            state = old if pending_only else feeds.advance(source, old, items)
            put(key, state)
        except Exception as e:
            log.error("%s读取失败，保留上次进度 · %s", label, reason(e))
            if "风控" in reason(e):
                raise
            state = old
        batch.social_keys.append(key)
        pending = state.get("pending", [])
        log.info("%s · 待核对 %d 条", label, len(pending))
        for i, bv in enumerate(pending, 1):
            progress = f"检查{label} {i}/{len(pending)}"
            await process(
                bv, directory(cfg.path), c, cfg, seen, source=source, batch=batch
            )


def finish_social(batch):
    for key in getattr(batch, "social_keys", []):
        state = get(key, {})
        if state:
            state["pending"] = [
                bv
                for bv in state["pending"]
                if not complete(bv) and bv not in get("removed", {})
            ]
            put(key, state)


async def social_only(pending_only=False):
    global progress
    try:
        batch = DownloadBatch()
        await social_jobs(cred(), config(), set(), batch, pending_only)
        await batch.execute()
        finish_social(batch)
    except Exception as ex:
        log.error("账号动态检查中止 %s", reason(ex))
    finally:
        log.info("账号动态检查结束")


@app.post("/social-run")
async def start_social(pending_only: bool = False):
    global task
    if busy():
        raise HTTPException(409, "已有任务运行，请稍后重试")
    if not cred().has_sessdata():
        raise HTTPException(400, "请先绑定 B 站账号")
    task = asyncio.create_task(social_only(pending_only))


class Direct(BaseModel):
    text: str = Field(min_length=1, max_length=4096)


async def direct_source(v, info, c):
    if any(r["enabled"] and r["uid"] == info["owner"]["mid"] for r in subscriptions()):
        return "direct"  # process_locked resolves the subscription and its custom root.
    if c.has_sessdata():
        if await v.has_favoured():
            return "favorite"
        if await v.has_liked():
            return "like"
    return winners(get("snapshots", {})).get(info["bvid"], "direct")


@app.post("/direct")
async def direct(req: Direct):
    try:
        bv = await feeds.parse_video(req.text)
    except (ValueError, httpx.HTTPError):
        raise HTTPException(
            400, "无法识别，请粘贴一条 B 站视频链接、b23.tv 短链或 BV 号"
        )
    if bv in get("removed", {}):
        return dict(bvid=bv, message="已清理并阻止重下，请在资源清理中解除")
    if blocked(bv, get("owner:" + bv)):
        return dict(bvid=bv, message="命中黑名单，已跳过")
    if bv in get("warnings", {}) or bv in get("paused_videos", []):
        return dict(bvid=bv, message="大任务已暂停，请在待确认列表核对后再下载")
    if bv in quick_tasks or video_lock(bv).locked():
        return dict(bvid=bv, message="该视频正在处理，请勿重复提交")
    if complete(bv, False):
        return dict(bvid=bv, message="该视频已经下载，已跳过")
    if len(quick_tasks) >= 2:
        raise HTTPException(409, "已有两条链接正在处理，请稍后再试")
    c = cred()
    cfg = config()

    async def start_video():
        try:
            await pause()
            v = video.Video(bvid=bv, credential=c)
            info = await v.get_info()
            if denied(info):
                quick_status[bv] = "命中黑名单，已跳过"
                return
            if preview_only(info):
                hold_preview(bv)
                quick_status[bv] = PREVIEW
                return
            if info.get("redirect_url"):
                quick_status[bv] = "番剧请使用下载设置中的番剧订阅"
                return
            if info.get("bvid") != bv or not info.get("pages"):
                raise ValueError("无效视频")
            if not missing_media(info["pages"]):
                quick_status[bv] = "已下载相同 CID 的视频，已跳过"
                return
            source = await direct_source(v, info, c)
            quick_status[bv] = "正在下载 · " + info["title"]
            await process(
                bv,
                directory(cfg.path),
                c,
                cfg,
                set(),
                source=source,
                prepared=(v, info),
            )
            rows = sql("select path,error from parts where bvid=?", (bv,))
            if bv in get("warnings", {}):
                quick_status[bv] = "大任务已暂停，请核对下方的下载确认"
            elif complete(bv, False):
                quick_status[bv] = (
                    ("下载完成" if complete(bv) else "视频已保存，外挂文件待重试")
                    + " · "
                    + rows[0]["path"]
                )
            else:
                quick_status[bv] = "下载失败，请查看下载记录和日志"
        except Exception as ex:
            quick_status[bv] = "未能获取视频，请检查链接、账号或视频可用性"
            log.error("%s 单条下载失败 %s", bv, reason(ex))
        finally:
            quick_tasks.pop(bv, None)
            if (
                not quick_tasks
                and not busy()
                and get("active_layout") != config().layout
            ):
                apply_layout(config().layout)

    if len(quick_status) >= 30:
        for old in list(quick_status):
            if old not in quick_tasks:
                quick_status.pop(old)
                break
    quick_status[bv] = "正在识别视频"
    quick_tasks[bv] = asyncio.create_task(start_video())
    return dict(bvid=bv, message="已立即启动", started=True)


def warnings_for_ui():
    return [
        dict(
            key=k,
            **{
                field: item[field]
                for field in (
                    "title",
                    "count",
                    "seconds",
                    "gib",
                    "free",
                    "token",
                    "reason",
                )
            },
        )
        for k, item in get("warnings", {}).items()
    ]


def check_size(key, info, source, cfg, path, episode=None, season_line=None, actual=0):
    pages = info["pages"]
    seconds = int(
        sum(p.get("duration") or 0 for p in pages) or info.get("duration") or 0
    )
    # Use conservative video + audio profiles when the actual stream size is unknown.
    height = (info.get("dimension") or {}).get("height", 0)
    mbps = 60 if height > 2160 else 24 if height > 1080 else 6
    estimate = seconds * mbps * 125000
    if key in get("paused_videos", []):
        samples = sql("select page,path from parts where bvid=? and video=1", (key,))
        measured = [
            (Path(r["path"]).stat().st_size, pages[r["page"] - 1].get("duration") or 0)
            for r in samples
            if r["page"] <= len(pages) and exists(Path(r["path"]))
        ]
        if sum(d for _, d in measured) > 0:
            estimate = (
                seconds * sum(n for n, _ in measured) / sum(d for _, d in measured)
            )
    size = max(actual, sum(p.get("size") or 0 for p in pages), estimate)
    sig = [cfg.codec, [p["cid"] for p in pages], seconds]
    approved = get("approved:" + key)
    info["_approved"] = approved == sig or bool(
        season_line
        and approved
        and approved[0] == cfg.codec
        and set(sig[1]).issubset(approved[1])
    )
    if info["_approved"]:
        return False
    reasons = []
    if len(pages) >= cfg.large_parts:
        reasons.append("分集较多")
    if seconds / 3600 >= cfg.large_hours:
        reasons.append("总时长较长")
    if size >= cfg.large_gib * 1024**3:
        reasons.append("预计体积较大")
    if key in get("paused_videos", []):
        reasons.append("手动暂停")
    pending = get("warnings", {})
    if not reasons and key not in pending:
        return False
    if pending.get(key, {}).get("sig") == sig:
        return True
    while not path.exists():
        path = path.parent
    pending[key] = dict(
        title=info["title"],
        count=len(pages),
        seconds=seconds,
        gib=round(size / 1024**3, 1),
        free=round(shutil.disk_usage(path).free / 1024**3, 1),
        sig=sig,
        token=secrets.token_hex(16),
        source=source,
        reason="、".join(reasons) or "内容有变更",
        episode=[str(episode[0]), episode[1]] if episode else None,
        line=season_line,
    )
    put("warnings", pending)
    log.warning("%s 共 %d 集或分 P，等待用户确认，未启动下载", key, len(pages))
    return True


class Confirmation(BaseModel):
    token: str
    confirmed: Literal[True]


@app.post("/confirm-video/{key}")
async def confirm_video(key: str, body: Confirmation):
    pending = get("warnings", {})
    item = pending.get(key)
    if not item or item["token"] != body.token:
        raise HTTPException(409, "确认已失效，请刷新页面")
    if len(quick_tasks) >= 2 or key in quick_tasks:
        raise HTTPException(409, "已有下载任务，请稍后重试")
    if item["line"] and item["line"] not in config().series.splitlines():
        raise HTTPException(409, "该番剧订阅已移除")
    if blocked(key, get("owner:" + key), item["title"]):
        raise HTTPException(409, "已被黑名单阻止")
    put("approved:" + key, item["sig"])
    put("paused_videos", [x for x in get("paused_videos", []) if x != key])
    del pending[key]
    put("warnings", pending)

    async def resume():
        try:
            cfg = config()
            c = cred()
            if item["line"]:
                batch = DownloadBatch()
                await series_jobs(
                    cfg.model_copy(update={"series": item["line"]}), c, set(), batch
                )
                await batch.execute()
            else:
                e = item["episode"]
                episode = (Path(e[0]), e[1]) if e else None
                async with video_lock(key):
                    await process_locked(
                        key,
                        directory(cfg.path),
                        c,
                        cfg,
                        set(),
                        None,
                        item["source"],
                        None,
                        episode,
                        None,
                    )
            quick_status[key] = (
                "任务规模变化，请重新确认"
                if key in get("warnings", {})
                else "已处理，请查看下载记录"
            )
        except Exception as ex:
            log.error("确认后下载失败 %s %s", key, reason(ex))
            quick_status[key] = "下载失败，请查看日志"
        finally:
            quick_tasks.pop(key, None)

    quick_status[key] = "已确认，准备下载"
    quick_tasks[key] = asyncio.create_task(resume())
    return dict(bvid=key, message="已确认，准备下载")


# Cleanup operates only on tracked paths. Clients never supply filesystem paths.
cleanup_plans = {}
KINDS = ("video", "xml", "ass", "cover")


def inventory():
    groups = {}
    owners = {}
    for r in sql("select * from parts order by bvid,page"):
        bv = r["bvid"]
        p = Path(r["path"])
        g = groups.setdefault(
            bv,
            dict(
                bv=bv,
                title=r["title"] or p.stem,
                folder=str(p.parent),
                date=0,
                parts=0,
                missing=0,
                unsafe=False,
                files={},
                updates=[],
            ),
        )
        g["date"] = max(g["date"], r["downloaded"] or 0)
        g["parts"] += len(json.loads(r["segments"] or "[]")) or 1
        if (
            p.suffix.lower() not in (".mp4", ".mkv")
            or not p.is_relative_to(root)
            or ".." in p.parts
        ):
            g["unsafe"] = True
            continue
        flags = []
        for kind, f in zip(
            KINDS,
            (p, p.with_suffix(".xml"), p.with_suffix(".ass"), p.with_suffix(".jpg")),
        ):
            if owners.setdefault(f, bv) != bv:
                g["unsafe"] = groups[owners[f]]["unsafe"] = True
            try:
                if (
                    f.resolve() != f
                    or f.is_symlink()
                    or (f.exists() and not f.is_file())
                ):
                    g["unsafe"] = True
                    break
                st = f.stat()
            except FileNotFoundError:
                flags.append(0)
                continue
            except (OSError, RuntimeError):
                g["unsafe"] = True
                break
            flags.append(int(bool(r[kind]) and st.st_size > 0))
            if r[kind] or kind == "video":
                g["files"][str(f)] = (
                    kind,
                    st.st_size,
                    st.st_dev,
                    st.st_ino,
                    st.st_mtime_ns,
                )
        if len(flags) == 4:
            g["missing"] += not flags[0]
            if flags != [r[k] for k in KINDS]:
                g["updates"].append((*flags, bv, r["cid"], r["page"]))
    return groups


def guard_cleanup(req, *, empty_warning=False):
    if not empty_warning and (busy() or quick_tasks):
        raise HTTPException(409, "正在执行任务，请结束后再清理")
    origin = req.headers.get("origin")
    if origin and origin != str(req.base_url).rstrip("/"):
        raise HTTPException(403, "仅允许同源操作")


@app.get("/resources")
async def resources():
    groups = await asyncio.to_thread(inventory)
    items = []
    for g in groups.values():
        files = g.pop("files")
        g["changed"] = len(g.pop("updates"))
        g["sizes"] = {k: sum(v[1] for v in files.values() if v[0] == k) for k in KINDS}
        items.append(g)
    return dict(items=items, removed=get("removed", {}))


class Selection(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=1000)
    mode: Literal["all", "cover", "ass", "xml", "extras"]


def cleanup_files(selection):
    groups = inventory()
    files = {}
    titles = {}
    for bv in selection.ids:
        g = groups.get(bv)
        if not g or g["unsafe"]:
            raise HTTPException(409, "路径冲突或记录已变化，请重新核对")
        if g["missing"] and selection.mode == "all":
            raise HTTPException(409, "包含缺失视频，请先核对实际文件，已取消整批删除")
        titles[bv] = g["title"]
        for name, stamp in g["files"].items():
            if selection.mode in ("all", stamp[0]) or (
                selection.mode == "extras" and stamp[0] != "video"
            ):
                files[name] = stamp
    if not files:
        raise HTTPException(400, "选中资源没有可清理的目标文件")
    return files, titles


@app.post("/cleanup/preview")
async def preview_cleanup(req: Request, selection: Selection):
    guard_cleanup(req)
    files, titles = await asyncio.to_thread(cleanup_files, selection)
    token = secrets.token_urlsafe(24)
    if len(cleanup_plans) >= 12:
        cleanup_plans.pop(next(iter(cleanup_plans)))
    cleanup_plans[token] = (time.monotonic() + 180, selection, files, titles)
    return dict(token=token, files=list(files), size=sum(x[1] for x in files.values()))


class CleanupConfirm(BaseModel):
    token: str
    confirmed: Literal[True]


@app.post("/cleanup/delete")
async def delete_resources(req: Request, body: CleanupConfirm):
    guard_cleanup(req)
    plan = cleanup_plans.pop(body.token, None)
    if not plan or plan[0] < time.monotonic():
        raise HTTPException(409, "预览已失效，请重新预览")
    _, selection, files, titles = plan
    if await asyncio.to_thread(cleanup_files, selection) != (files, titles):
        raise HTTPException(409, "文件已变化，请重新预览")
    guard_cleanup(req)
    return erase_files(selection, files, titles)


class RejectWarning(BaseModel):
    token: str
    preview: str = ""


def rejection_files(key):
    group = inventory().get(key)
    if group and group["unsafe"]:
        raise HTTPException(409, "文件路径冲突，请先核对资源清理页")
    files = dict(group["files"]) if group else {}
    for row in sql("select path,cid,page from parts where bvid=?", (key,)):
        p = Path(row["path"])
        for codec in ("HEVC", "AV1", "AVC"):
            identity = (key, row["page"], row["cid"], None, codec)
            tag = hashlib.sha256(
                json.dumps(identity, sort_keys=True).encode()
            ).hexdigest()[:32]
            folder = p.parent / (".bilicron-bili-" + tag)
            if folder.resolve() != folder or not folder.is_relative_to(root):
                raise HTTPException(409, "续传路径异常")
            if not folder.is_dir():
                continue
            for f in folder.iterdir():
                if (
                    f.is_symlink()
                    or not f.is_file()
                    or not f.name.startswith("stream-")
                ):
                    raise HTTPException(409, "续传目录有未识别文件，请先核对")
                st = f.stat()
                files[str(f)] = (
                    "partial",
                    st.st_size,
                    st.st_dev,
                    st.st_ino,
                    st.st_mtime_ns,
                )
    return files


@app.post("/reject-video/{key}")
async def reject_video(key: str, body: RejectWarning, req: Request):
    item = get("warnings", {}).get(key)
    if (
        not item
        or item.get("token") != body.token
        or item.get("line")
        or not key.startswith("BV")
    ):
        raise HTTPException(409, "投稿已变化，请刷新页面")
    if key in quick_tasks or video_lock(key).locked():
        raise HTTPException(409, "该投稿正在处理，请稍后重试")
    guard_cleanup(
        req, empty_warning=not sql("select 1 from parts where bvid=?", (key,))
    )
    files = rejection_files(key)
    signature = hashlib.sha256(
        json.dumps([body.token, files], sort_keys=True).encode()
    ).hexdigest()
    if not body.preview:
        return dict(
            preview=signature, count=len(files), size=sum(x[1] for x in files.values())
        )
    if not secrets.compare_digest(signature, body.preview):
        raise HTTPException(409, "文件已变化，请重新预览")
    result = erase_files(Selection(ids=[key], mode="all"), files, {key: item["title"]})
    put("paused_videos", [x for x in get("paused_videos", []) if x != key])
    for name in files:
        folder = Path(name).parent
        if folder.name.startswith(".bilicron-bili-"):
            try:
                folder.rmdir()
            except OSError:
                pass
    return result


def erase_files(selection, files, titles):
    staged = {}
    removed = get("removed", {})
    warnings = get("warnings", {})
    try:
        with closing(sqlite3.connect(data / "state.db")) as db, db:
            db.execute("begin immediate")
            for name, stamp in files.items():
                path = Path(name)
                st = path.lstat()
                if (
                    path.resolve() != path
                    or (st.st_size, st.st_dev, st.st_ino, st.st_mtime_ns) != stamp[1:]
                ):
                    raise OSError("文件变化")
                temp = path.with_name(".bilicron-clean-" + secrets.token_hex(16))
                path.rename(temp)
                staged[path] = temp
            for bv, title in titles.items():
                if selection.mode == "all":
                    db.execute("delete from parts where bvid=?", (bv,))
                    db.execute("delete from archives where bvid=?", (bv,))
                    db.execute(
                        "delete from kv where key in (?,?,?)",
                        ("approved:" + bv, "pages:" + bv, "transfer:" + bv),
                    )
                    removed[bv] = title
                    warnings.pop(bv, None)
                else:
                    for k in KINDS[1:]:
                        if selection.mode in ("extras", k):
                            db.execute(f"update parts set {k}=0 where bvid=?", (bv,))
            for key, val in [("removed", removed), ("warnings", warnings)]:
                db.execute(
                    "insert or replace into kv values(?,?)", (key, json.dumps(val))
                )
    except (OSError, sqlite3.Error):
        for path, temp in reversed(list(staged.items())):
            if not path.exists() and not path.is_symlink():
                temp.rename(path)
        raise HTTPException(409, "文件发生变化或权限不足，已中止清理")
    failures = []
    for temp in staged.values():
        try:
            temp.unlink()
        except OSError:
            failures.append(str(temp))
    log.info(
        "资源清理 · %s · 删除 %d 个文件，残留 %d 个",
        selection.mode,
        len(files) - len(failures),
        len(failures),
    )
    return dict(count=len(files) - len(failures), failed=failures)


@app.post("/cleanup/sync")
async def sync_files(req: Request):
    guard_cleanup(req)
    groups = await asyncio.to_thread(inventory)
    guard_cleanup(req)
    updates = [u for g in groups.values() if not g["unsafe"] for u in g["updates"]]
    if updates and all(g["missing"] or g["unsafe"] for g in groups.values()):
        raise HTTPException(409, "未检测到有效媒体，请先确认下载盘挂载正常")
    with closing(sqlite3.connect(data / "state.db")) as db, db:
        db.executemany(
            "update parts set video=?,xml=?,ass=?,cover=? where bvid=? and cid=? and page=?",
            updates,
        )
    return len(updates)


@app.post("/cleanup/allow/{bv}")
async def allow_again(req: Request, bv: str):
    guard_cleanup(req)
    removed = get("removed", {})
    removed.pop(bv, None)
    put("removed", removed)


def retention_candidates(rule, groups):
    if (
        not rule.enabled
        or not (rule.auto_clean or rule.capacity_gb)
        or blocked("", rule.uid)
    ):
        return []
    rows = sql(
        """select a.bvid from archives a
                join kv o on o.key='owner:'||a.bvid
                join kv p on p.key='published:'||a.bvid
                where a.source='sub' and o.value=? and cast(p.value as integer)>0
                and not exists(select 1 from parts x where x.bvid=a.bvid and x.video is not 1)
                order by cast(p.value as integer) desc,a.bvid""",
        (str(rule.uid),),
    )
    valid = []
    for row in rows:
        bv = row["bvid"]
        g = groups.get(bv)
        if g and not g["unsafe"] and not g["missing"] and complete(bv):
            valid.append((bv, sum(stamp[1] for stamp in g["files"].values())))
        elif g and (g["unsafe"] or g["missing"]):
            return []
    return creator_rules.excess(
        valid, rule.keep if rule.auto_clean else 0, rule.capacity_gb
    )


@app.post("/sub/preview")
async def preview_retention(rule: Sub):
    groups = await asyncio.to_thread(inventory)
    ids = retention_candidates(rule, groups)
    return dict(count=len(ids), titles=[groups[b]["title"] for b in ids[:5]])


def apply_retention(checked, capacity_only=False):
    active = [
        s
        for s in checked
        if (s.get("auto_clean") or s.get("capacity_gb", 10)) and s.get("enabled")
    ]
    if not active or quick_tasks:
        return
    try:
        current = subscriptions()
        groups = inventory()
        for s in active:
            if not any(
                Sub.model_validate(r) == Sub.model_validate(s)
                for r in current
                if r["uid"] == s["uid"]
            ):
                continue
            rule = Sub.model_validate(s)
            if capacity_only:
                rule.auto_clean = False
            ids = retention_candidates(rule, groups)[:1000]
            if not ids:
                continue
            selection = Selection(ids=ids, mode="all")
            files, titles = cleanup_files(selection)
            expected = {k: v for b in ids for k, v in groups[b]["files"].items()}
            if files != expected:
                log.warning("UID %s 文件变化，跳过自动清理", s["uid"])
                continue
            result = erase_files(selection, files, titles)
            log.info(
                "UID %s 自动清理 %d 条投稿 %s，残留 %d 个文件",
                s["uid"],
                len(ids),
                ",".join(ids),
                len(result["failed"]),
            )
    except Exception as ex:
        log.error("自动清理中止 %s", reason(ex))
