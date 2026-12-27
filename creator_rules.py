"""Per-platform author rules and verified, opt-in retention."""

import calendar
import json
import secrets
from datetime import date, datetime
from pathlib import Path
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, Field, field_validator

from media import TZ, clean, day

limits = (4.0, 10.0)


def set_limits(cfg):
    global limits
    limits = (cfg.large_hours, cfg.large_gib)


class Large(Exception):
    pass


def month_ago(today=None):
    today = today or datetime.now(TZ).date()
    year = today.year - int(today.month == 1)
    month = today.month - 1 or 12
    return date(year, month, min(today.day, calendar.monthrange(year, month)[1]))


def excess(items, keep, capacity_gb):
    """Newest first. Reject individually oversized posts before trimming the oldest."""
    cap = int(capacity_gb * 1_000_000_000)
    candidates = []
    drop = []
    used = 0
    for key, size in items:
        if capacity_gb and size > cap:
            drop.append(key)
        else:
            candidates.append((key, size))
            used += size
    while candidates and (
        (capacity_gb and used > cap) or (keep and len(candidates) > keep)
    ):
        key, size = candidates.pop()
        used -= size
        drop.append(key)
    return drop


class Rule(BaseModel):
    capacity_gb: float = Field(10, ge=0, le=1000000, allow_inf_nan=False)
    limit: int | None = Field(None, ge=1, le=50)
    after: date | None = None
    subdir: str = Field("", max_length=100)
    exclude: str = Field("", max_length=2000)
    blocked: bool = False
    keep: int = Field(0, ge=0, le=100000)
    mode: Literal["all", "videos", "shorts"] = "all"

    @field_validator("subdir")
    @classmethod
    def valid_dir(cls, value):
        if value and clean(value) != value:
            raise ValueError("请填写单层子目录名")
        return value

    def accepts(self, title, ts):
        return (
            not self.blocked
            and (not self.after or day(ts) >= self.after.isoformat())
            and not any(
                word.strip().casefold() in title.casefold()
                for word in self.exclude.splitlines()
                if word.strip()
            )
        )

    def count(self, default):
        n = self.limit or default
        return min(n, self.keep) if self.keep else n


class Change(BaseModel):
    uid: str = Field(min_length=1, max_length=180)
    rule: Rule
    confirm: bool = False


class Erase(BaseModel):
    id: str
    confirm: Literal[True]


class Library:
    def __init__(self, sql, root, account):
        self.sql = sql
        self.root = root
        self.account = account
        sql("""create table if not exists author_rules(account text,uid text,rule text,
        primary key(account,uid))""")
        sql("""create table if not exists managed(id text primary key,account text,uid text,
        title text,ts integer,path text,stamp text,status text,updated integer)""")

    def rule(self, uid):
        rows = self.sql(
            "select rule from author_rules where account=? and uid=?", self.account, uid
        )
        return Rule.model_validate_json(rows[0]["rule"]) if rows else Rule()

    def initialize(self, uid, rule=None, confirm=False):
        if not self.sql(
            "select 1 from author_rules where account=? and uid=?", self.account, uid
        ):
            rule = rule or Rule()
            if "after" not in rule.model_fields_set:
                rule.after = month_ago()
            self.change(Change(uid=uid, rule=rule, confirm=confirm))

    def change(self, item):
        if item.rule.keep and not item.confirm:
            raise HTTPException(400, "请确认自动删除旧文件")
        self.sql(
            "insert or replace into author_rules values(?,?,?)",
            self.account,
            item.uid,
            item.rule.model_dump_json(),
        )
        return True

    def state(self):
        return dict(
            rules={
                r["uid"]: json.loads(r["rule"])
                for r in self.sql(
                    "select * from author_rules where account=?", self.account
                )
            },
            history=self.sql(
                "select id,uid,title,ts,path,status,updated from managed where account=? order by (status like '待确认%') desc,updated desc,rowid desc limit 200",
                self.account,
            ),
        )

    def skip(self, vid):
        return bool(
            self.sql(
                "select 1 from managed where id=? and (status in ('已删除','完成') or status like '待确认%')",
                vid,
            )
        )

    def approved(self, vid):
        return bool(
            self.sql(
                "select 1 from managed where id=? and account=? and status='已批准'",
                vid,
                self.account,
            )
        )

    def guard(self, vid, seconds, size):
        hours, gib = limits
        if (seconds >= hours * 3600 or size >= gib * 1024**3) and not self.approved(
            vid
        ):
            raise Large(
                f"待确认 · {seconds / 60:.1f} 分钟 · 预估 {size / 1024**3:.2f} GiB"
            )

    def record(self, vid, uid, title, ts, path="", status="待重试"):
        stamp = ""
        if path:
            p = Path(path)
            if not p.is_file():
                return
            stamp = self.fingerprint(p)
            status = "完成"
        self.sql(
            "insert or replace into managed values(?,?,?,?,?,?,?,?,?)",
            vid,
            self.account,
            uid,
            title,
            ts,
            str(path),
            stamp,
            status,
            int(datetime.now(TZ).timestamp()),
        )

    def fingerprint(self, p):
        if (
            not p.is_absolute()
            or p.resolve() != p
            or not p.is_relative_to(self.root)
            or p.suffix not in (".mp4", ".mkv")
        ):
            raise HTTPException(409, "文件路径已变化")
        st = p.lstat()
        return json.dumps([st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns])

    def remove(self, vid):
        rows = self.sql(
            "select * from managed where account=? and id=? and status='完成'",
            self.account,
            vid,
        )
        if not rows:
            raise HTTPException(409, "找不到已登记的文件")
        row = rows[0]
        p = Path(row["path"])
        if not p.is_file() or self.fingerprint(p) != row["stamp"]:
            raise HTTPException(409, "文件已变更，已跳过")
        tmp = p.with_name(".creator-remove-" + secrets.token_hex(16))
        try:
            p.rename(tmp)
            try:
                self.sql("update managed set status='已删除' where id=?", vid)
                tmp.unlink()
            except Exception:
                if not p.exists():
                    tmp.rename(p)
                self.sql("update managed set status='完成' where id=?", vid)
                raise
        except OSError:
            raise HTTPException(409, "文件删除失败，请检查权限")
        return True

    def retain(self, uid):
        rule = self.rule(uid)
        if rule.blocked or not (rule.keep or rule.capacity_gb):
            return
        rows = self.sql(
            "select * from managed where account=? and uid=? and status='完成' order by ts desc,id desc",
            self.account,
            uid,
        )
        # A missing mount or a replaced file must never make a different file disposable.
        for row in rows:
            p = Path(row["path"])
            if not p.is_file() or self.fingerprint(p) != row["stamp"]:
                raise HTTPException(409, "有文件缺失或变化，暂停自动清理")
        sizes = [(r["id"], Path(r["path"]).stat().st_size) for r in rows]
        for vid in excess(sizes, rule.keep, rule.capacity_gb):
            self.remove(vid)


def install(router, library, busy, valid, max_limit):
    @router.post("/approve")
    async def approve(item: Erase):
        if busy():
            raise HTTPException(409, "请等待当前任务完成")
        lib = library()
        if not lib.sql(
            "select 1 from managed where account=? and id=? and status like '待确认%'",
            lib.account,
            item.id,
        ):
            raise HTTPException(409, "任务已变化")
        lib.sql("update managed set status='已批准' where id=?", item.id)
        return True

    @router.post("/rule")
    async def change_rule(item: Change):
        if busy():
            raise HTTPException(409, "任务运行中，请稍后再修改")
        if not valid(item.uid) or (item.rule.limit or 1) > max_limit:
            raise HTTPException(400, "作者不存在或条数超限")
        return library().change(item)

    @router.post("/remove")
    async def remove_file(item: Erase):
        if busy():
            raise HTTPException(409, "任务运行中，请稍后清理")
        return library().remove(item.id)
