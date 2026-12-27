import asyncio
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

import channels as yt
import creator_rules as rules
import douyin as dy
import main
import pacing


def test_large_requires_confirmation(tmp_path, monkeypatch):
    monkeypatch.setattr(yt, "dbfile", tmp_path / "test.db")
    lib = yt.library()
    monkeypatch.setattr(rules, "limits", (1, 1))
    with pytest.raises(rules.Large) as exc:
        lib.guard("video", 3600, 5)
    lib.record("video", "author", "title", 123, status=str(exc.value))
    assert lib.skip("video")
    lib.sql("update managed set status='已批准' where id='video'")
    lib.guard("video", 3600, 5)
    assert not lib.skip("video")
    with pytest.raises(rules.Large):
        lib.guard("other", 1, 1024**3)


def test_real_download_lanes():
    assert hasattr(main.part, "__wrapped__")
    assert hasattr(yt.download, "__wrapped__")
    assert hasattr(dy.save, "__wrapped__")


def test_skip_blocked_channels_and_retry_when_feed_down(tmp_path, monkeypatch):
    monkeypatch.setattr(yt, "dbfile", tmp_path / "channels.sqlite")
    monkeypatch.setattr(yt, "delay", AsyncMock())
    k = "yt:UC" + "x" * 22
    yt.enqueue(k, "name", 1, [("video", "ok", 1000)])
    lib = yt.library()
    lib.change(rules.Change(uid=k, rule=rules.Rule(blocked=True)))
    read = AsyncMock(side_effect=OSError())
    download = AsyncMock(return_value=str(tmp_path / "test.mkv"))
    monkeypatch.setattr(yt, "read_feed", read)
    monkeypatch.setattr(yt, "download", download)
    asyncio.run(yt.run())
    assert not read.await_count and not download.await_count
    lib.change(rules.Change(uid=k, rule=rules.Rule()))
    asyncio.run(yt.run())
    assert read.await_count == download.await_count == 1


def test_serial_per_platform_cross_platform_parallel(monkeypatch):
    async def run():
        gates = [pacing.bili, pacing.dy, pacing.yt]
        active = [0] * 3
        peak = [0] * 3
        all_started = asyncio.Event()

        async def transfer(i):
            active[i] += 1
            peak[i] = max(active[i], peak[i])
            if sum(active) == 3:
                all_started.set()
            await asyncio.wait_for(all_started.wait(), 1)
            active[i] -= 1

        monkeypatch.setattr(pacing.random, "uniform", lambda *_: 0)
        await asyncio.gather(
            *(g.download(transfer)(i) for i, g in enumerate(gates) for _ in range(4))
        )
        assert peak == [1, 1, 1]

    asyncio.run(run())


def test_cooldown_and_throttle_isolation(monkeypatch):
    async def run():
        async def hit():
            raise RuntimeError("HTTP 429 Too Many Requests")

        with pytest.raises(RuntimeError):
            await pacing.dy.download(hit)()
        with pytest.raises(pacing.Cooling):
            await pacing.dy.download(AsyncMock())()
        pacing.yt.check()
        pacing.bili.check()
        assert main.reason(RuntimeError("HTTP 412")).startswith("风控")
        with pytest.raises(pacing.Cooling):
            await pacing.bili.interval()
        pacing.yt.check()
        assert not pacing.limited(RuntimeError("video id 14123456"))

    asyncio.run(run())


def test_channel_rules_and_cleanup(tmp_path, monkeypatch):
    monkeypatch.setattr(yt, "dbfile", tmp_path / "state.sqlite")
    monkeypatch.setattr(yt, "root", tmp_path)
    lib = yt.library()
    uid = "yt:example"
    policy = rules.Rule(keep=1, exclude="广告\nAD", after="2024-01-01", mode="videos")
    assert not policy.accepts("advert", 1800000000)
    assert policy.accepts("电影", 1704067200)
    assert not policy.accepts("电影", 1704038399)
    with pytest.raises(HTTPException):
        lib.change(rules.Change(uid=uid, rule=policy))
    lib.change(rules.Change(uid=uid, rule=policy, confirm=True))
    for vid, kind in [("1", "shorts"), ("2", "videos"), ("3", "videos")]:
        yt.query("insert into formats values(?,?)", vid, kind)
    yt.enqueue(uid, "abc", 1, [(v, "ok", 1800000000 - int(v)) for v in "123"])
    assert yt.query("select id from entries where path=''") == [{"id": "2"}]
    for vid in ["2", "3"]:
        f = tmp_path / (vid + ".mkv")
        f.write_bytes(b"movie")
        lib.record(vid, uid, "ok", 1800000000 - int(vid), f)
    lib.retain(uid)
    assert not (tmp_path / "3.mkv").exists()
    assert (tmp_path / "2.mkv").exists()
    assert lib.skip("3")
    (tmp_path / "2.mkv").write_bytes(b"replacement")
    with pytest.raises(HTTPException):
        lib.remove("2")
    assert (tmp_path / "2.mkv").read_bytes() == b"replacement"


def test_dy_rules_and_account_scope(tmp_path, monkeypatch):
    monkeypatch.setattr(dy, "folder", tmp_path)
    dy.put("session", dict(me=dict(uid="userA")))
    lib = dy.library()
    lib.change(rules.Change(uid="author", rule=rules.Rule(blocked=True)))
    assert not lib.rule("author").accepts("test", 100)
    dy.put("session", dict(me=dict(uid="userB")))
    assert not dy.library().rule("author").blocked
    with pytest.raises(ValueError):
        rules.Rule(subdir="../unsafe")


def test_youtube_type_and_cookie():
    xml = '<feed><entry><channelId>u</channelId><videoId>abcdefghijk</videoId><link href="https://www.youtube.com/shorts/abcdefghijk"/><published>2026-01-01T00:00:00Z</published></entry></feed>'
    types = {}
    yt.youtube_feed(xml, "u", types)
    assert types == {"abcdefghijk": "shorts"}
    text = ".youtube.com\tTRUE\t/\tTRUE\t0\tSID\texample\n.other.com\tTRUE\t/\tTRUE\t0\tSID\tother"
    assert yt.youtube_cookies(text) == {"SID": "example"}


def test_calendar_and_capacity():
    from datetime import date

    assert rules.month_ago(date(2024, 3, 31)) == date(2024, 2, 29)
    assert rules.month_ago(date(2027, 1, 5)) == date(2026, 12, 5)
    assert rules.month_ago(date(2026, 3, 31)) == date(2026, 2, 28)
    rows = [("new", 600000000), ("middle", 400000000), ("old", 200000000)]
    assert rules.excess(rows, 0, 1) == ["old"]
    assert rules.excess(rows, 0, 0) == []
    assert rules.excess(rows, 1, 1) == ["old", "middle"]
    assert rules.excess(rows, 0, 0.6) == ["old", "middle"]
    assert rules.excess([("big", 1100000000), *rows], 0, 1) == ["big", "old"]
