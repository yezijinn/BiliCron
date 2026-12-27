"""Optional notifications. No credentials or exception text in public responses."""

import asyncio
import base64
import hashlib
import hmac
import os
import re
import smtplib
import sqlite3
import ssl
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ValidationError

router = APIRouter(prefix="/notifications")
DB = Path("data/notifications.sqlite")
TZ = ZoneInfo("Asia/Shanghai")
SECRET = ("hook", "sign", "password")
CHANNELS = ("mail", "feishu")


class Settings(BaseModel):
    mail: bool = False
    feishu: bool = False
    host: str = ""
    port: int = 465
    sender: str = ""
    recipient: str = ""
    password: str = ""
    hook: str = ""
    sign: str = ""
    digest: bool = True
    failure: bool = True
    captcha: bool = True
    at: str = "21:00"

    def validate_channel(self, channel):
        if channel == "feishu":
            if not re.fullmatch(
                r"https://open\.feishu\.cn/open-apis/bot/v2/hook/[a-zA-Z0-9_-]{12,128}",
                self.hook,
            ):
                raise HTTPException(400, "请填写国内飞书自定义机器人完整 Webhook")
        elif channel == "mail":
            if not re.fullmatch(
                r"[a-zA-Z0-9.-]{1,253}", self.host
            ) or self.port not in (465, 587):
                raise HTTPException(400, "请检查 SMTP 服务器和端口")
            if not self.password or not all(
                re.fullmatch(r"[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}", x)
                for x in (self.sender, self.recipient)
            ):
                raise HTTPException(400, "请检查发件地址、收件地址和 SMTP 授权码")
        else:
            raise HTTPException(400, "未知渠道")


@contextmanager
def connection():
    fd = os.open(DB, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    os.close(fd)
    db = sqlite3.connect(DB, timeout=1)
    try:
        with db:
            db.execute(
                "create table if not exists settings(id integer primary key, value text)"
            )
            db.execute("""create table if not exists events(
                channel text, kind text, item text, title text, created integer, due integer,
                tries integer default 0, sent integer default 0, primary key(channel,kind,item))""")
            yield db
    finally:
        db.close()


def read(db):
    row = db.execute("select value from settings where id=1").fetchone()
    return Settings.model_validate_json(row[0]) if row else Settings()


@router.get("")
def view():
    with connection() as db:
        cfg = read(db)
        out = cfg.model_dump(exclude=set(SECRET))
        out["stored"] = [k for k in SECRET if getattr(cfg, k)]
        out["failed"] = db.execute(
            "select count(*) from events where sent=0 and tries>=3"
        ).fetchone()[0]
        return out


@router.post("")
async def save(request: Request):
    try:
        raw = await request.json()
        cfg = Settings.model_validate(raw)
    except (ValueError, ValidationError):
        raise HTTPException(400, "通知设置格式错误") from None
    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", cfg.at):
        raise HTTPException(400, "请填写有效汇总时间")
    with connection() as db:
        old = read(db)
        for key in SECRET:
            if not getattr(cfg, key) and not raw.get("clear_" + key):
                setattr(cfg, key, getattr(old, key))
        if (cfg.host, cfg.sender) != (old.host, old.sender) and not raw.get("password"):
            cfg.password = ""
        if cfg.hook != old.hook and not raw.get("sign"):
            cfg.sign = ""
        for ch in CHANNELS:
            if getattr(cfg, ch):
                cfg.validate_channel(ch)
            if (
                not getattr(cfg, ch)
                or (ch == "mail" and old.recipient != cfg.recipient)
                or (ch == "feishu" and old.hook != cfg.hook)
            ):
                db.execute("delete from events where channel=?", (ch,))
        for kind in ("captcha", "failure", "digest"):
            if not getattr(cfg, kind):
                db.execute("delete from events where kind=?", (kind,))
        if old.at != cfg.at:
            db.execute(
                "update events set due=? where kind='digest' and sent=0 and tries=0",
                (next_due(cfg.at, time.time()),),
            )
        db.execute(
            "insert or replace into settings values(1,?)", (cfg.model_dump_json(),)
        )
    return view()


def next_due(at, now):
    local = datetime.fromtimestamp(now, TZ)
    target = local.replace(
        hour=int(at[:2]), minute=int(at[3:]), second=0, microsecond=0
    )
    return int((target if target > local else target + timedelta(days=1)).timestamp())


def event(kind, platform, key, title):
    if not DB.exists():
        return
    try:
        with connection() as db:
            cfg = read(db)
            now = int(time.time())
            item = f"{platform}:{key}"
            if kind == "digest":
                db.execute(
                    "delete from events where kind='failure' and item=?", (item,)
                )
            if not getattr(cfg, kind):
                return
            for ch in CHANNELS:
                if not getattr(cfg, ch):
                    continue
                due = next_due(cfg.at, now) if kind == "digest" else now
                cooldown = {"captcha": 300, "failure": 3600, "digest": 86400}[kind]
                db.execute(
                    """delete from events where channel=? and kind=? and item=?
                            and created<=? and (sent=1 or tries>=3)""",
                    (ch, kind, item, now - cooldown),
                )
                db.execute(
                    "insert or ignore into events values(?,?,?,?,?,?,0,0)",
                    (
                        ch,
                        kind,
                        item,
                        platform + " · " + " ".join(str(title).split())[:120],
                        now,
                        due,
                    ),
                )
    except (sqlite3.Error, OSError, ValueError):
        # A notification failure must never interrupt a transfer.
        return


def deliver(cfg, ch, text):
    cfg.validate_channel(ch)
    if ch == "mail":
        msg = EmailMessage()
        msg["From"], msg["To"] = cfg.sender, cfg.recipient
        msg["Subject"] = text.splitlines()[0]
        msg.set_content(text)
        context = ssl.create_default_context()
        if cfg.port == 465:
            client = smtplib.SMTP_SSL(cfg.host, cfg.port, timeout=10, context=context)
        else:
            client = smtplib.SMTP(cfg.host, cfg.port, timeout=10)
        with client:
            if cfg.port == 587:
                client.starttls(context=context)
            client.login(cfg.sender, cfg.password)
            client.send_message(msg)
    else:
        payload = {"msg_type": "text", "content": {"text": text}}
        if cfg.sign:
            ts = str(int(time.time()))
            key = (ts + "\n" + cfg.sign).encode()
            payload.update(
                timestamp=ts,
                sign=base64.b64encode(hmac.digest(key, b"", hashlib.sha256)).decode(),
            )
        r = httpx.post(cfg.hook, json=payload, timeout=10, trust_env=False)
        r.raise_for_status()
        obj = r.json()
        if obj.get("code", obj.get("StatusCode")) != 0:
            raise ValueError("rejected")


@router.post("/test/{channel}")
async def test_channel(channel: str):
    with connection() as db:
        cfg = read(db)
    cfg.validate_channel(channel)
    try:
        await asyncio.to_thread(
            deliver, cfg, channel, "BiliCron 通知测试\n通知渠道已连通。"
        )
    except (
        OSError,
        ValueError,
        httpx.HTTPError,
        AttributeError,
        smtplib.SMTPException,
    ):
        raise HTTPException(
            502, "发送失败，请检查网络、授权码或机器人安全设置"
        ) from None
    return {"ok": True}


def flush():
    if not DB.exists():
        return
    now = int(time.time())
    with connection() as db:
        db.execute(
            "delete from events where created<? or (kind='captcha' and created<?)",
            (now - 7 * 86400, now - 300),
        )
    for ch in CHANNELS:
        for kind, label in (
            ("captcha", "等待手动验证"),
            ("failure", "下载失败"),
            ("digest", "新增视频汇总"),
        ):
            with connection() as db:
                cfg = read(db)
                if not getattr(cfg, ch) or not getattr(cfg, kind):
                    continue
                rows = db.execute(
                    """select item,title,created from events where channel=? and kind=?
                    and sent=0 and due<=? and tries<3 order by created""",
                    (ch, kind, now),
                ).fetchall()
            if not rows:
                continue
            text = "BiliCron · " + label + "\n" + "\n".join(x[1] for x in rows[:40])
            if len(rows) > 40:
                text += f"\n另有 {len(rows) - 40} 条，请到下载记录查看。"
            try:
                deliver(cfg, ch, text)
                sent = 1
            except (
                OSError,
                ValueError,
                httpx.HTTPError,
                AttributeError,
                smtplib.SMTPException,
            ):
                sent = 0
            with connection() as db:
                db.executemany(
                    """update events set sent=?,tries=tries+1,due=?
                    where channel=? and kind=? and item=? and created=?""",
                    [
                        (sent, now + 60, ch, kind, key, created)
                        for key, _, created in rows
                    ],
                )
