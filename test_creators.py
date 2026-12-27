import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient

import channels as ch
import douyin as dy
import main


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ch, "dbfile", tmp_path / "channels.sqlite")
    monkeypatch.setattr(dy, "folder", tmp_path / "dy")
    monkeypatch.setattr(main, "root", tmp_path / "bili")
    monkeypatch.setattr(dy, "delay", AsyncMock())
    monkeypatch.setattr(ch, "delay", AsyncMock())
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)


def test_channels(isolated, monkeypatch):
    k = "yt:UC" + "x" * 22
    entries = [("2", "b", 2), ("1", "a", 1)]
    mock = AsyncMock(return_value=("name", entries))
    monkeypatch.setattr(ch, "read_feed", mock)
    downloader = AsyncMock(side_effect=[OSError(), "/b", "/d", "/c"])
    monkeypatch.setattr(ch, "download", downloader)
    asyncio.run(ch.run(ch.Creator(link=k[3:], limit=1, rule=ch.rules.Rule(after=None))))
    assert "待重试" in ch.query("select last from creators")[0]["last"]
    asyncio.run(ch.run())
    asyncio.run(ch.run())
    entries[:0] = [("4", "d", 4), ("3", "c", 3)]
    asyncio.run(ch.run())
    assert [a.args[2] for a in downloader.await_args_list] == ["2", "2", "4", "3"]
    ch.query("update creators set enabled=0")
    asyncio.run(ch.run())
    assert mock.await_count == 4


def test_feed_identity():
    data = "<feed><title>X</title><entry><channelId>UC123</channelId><videoId>abcdefghijk</videoId><published>2025-01-01T00:00:00Z</published></entry></feed>"
    assert len(ch.youtube_feed(data, "UC123")[1]) == 1
    assert not ch.youtube_feed(data, "other")[1]
    with pytest.raises(dy.Problem):
        asyncio.run(ch.resolve("https://bad.example/@account"))
    assert dy.uid_of("https://jingxuan.douyin.com/user/abcd12345?x=1") == "abcd12345"
    assert not dy.cdn("https://example.com/?url=.douyinvod.com")
    assert dy.cookies("#HttpOnly_.douyin.com\tTRUE\t/\tTRUE\t0\tsessionid\tabc") == {
        "sessionid": "abc"
    }


def test_dy_feed(isolated):
    api = AsyncMock()

    def post(i):
        return dict(
            aweme_id=str(10000 + i),
            create_time=i,
            video={"play_addr": {}},
            is_top=i == 1,
        )

    api.get_user_post.return_value = {"items": [post(i) for i in [1, 4, 3, 2]]}
    assert [v["create_time"] for v in asyncio.run(dy.feed(api, "sub", "abc", 1))] == [4]
    assert [
        v["create_time"]
        for v in asyncio.run(dy.feed(api, "sub", "abc", 1, {"10002": True, "since": 2}))
    ] == [4, 3]
    api.get_following_page.side_effect = [
        {
            "items": [{"sec_uid": "abcdefgh", "nickname": "X"}],
            "has_more": True,
            "min_time": 12,
        },
        {"items": [{"sec_uid": "ijklmnop"}]},
    ]
    assert asyncio.run(dy.follows(api, "abc")) == 2
    assert not any(u["enabled"] for u in dy.authors("abc"))


def test_options_and_separation(isolated, monkeypatch):
    monkeypatch.delenv("WITH_DOUYIN", raising=False)
    monkeypatch.delenv("WITH_CHANNELS", raising=False)
    with TestClient(main.app) as c:
        assert c.get("/channels/state").status_code == 503
        assert c.get("/douyin/state").status_code == 503
        assert not dy.folder.exists()
    monkeypatch.setenv("WITH_DOUYIN", "1")
    monkeypatch.setenv("WITH_CHANNELS", "1")
    with TestClient(main.app) as c:
        assert main.scheduler.get_job("channels") and main.scheduler.get_job("douyin")
        dy.put(
            "session",
            {
                "me": {"uid": "abcdefgh", "name": "test"},
                "jar": {"sessionid": "private"},
            },
        )
        assert "private" not in c.get("/douyin/state").text
        assert c.post("/douyin/options", json={}).status_code == 403
        c.headers.update({"X-BiliCron": "1"})
        assert c.post("/douyin/options", json={"enabled": True}).is_success
        assert not c.get("/channels/state").json()["creators"]
        assert main.sql("select * from parts") == []
        assert not list(main.root.iterdir())


def test_sources(isolated, monkeypatch):
    api = AsyncMock()
    api.__aenter__.return_value = api
    api.get_self_info.return_value = {"sec_uid": "abcdefgh", "nickname": "me"}
    monkeypatch.setattr(dy, "client", lambda jar: api)
    asyncio.run(dy.bind({"sessionid": "private"}))
    dy.put("options:abcdefgh", dict(favorite=True, like=True, hot=True))
    dy.sql("insert into authors values(?,?,?,1)", "abcdefgh", "abcdefgh", "nick")

    def page(*ids):
        return {
            "items": [
                dict(aweme_id=str(i), video={"play_addr": {}}, create_time=i)
                for i in ids
            ]
        }

    monkeypatch.setattr(
        dy,
        "browser_posts",
        AsyncMock(
            side_effect=[
                page(10001)["items"],
                page(10001, 10002)["items"],
                page(10002, 10003)["items"],
                [],
                [],
                [],
            ]
        ),
    )
    api.get_user_collection.return_value = page(10001, 10002)
    api.get_user_like.return_value = page(10002, 10003)
    api.get_hot_search_board.return_value = {"items": [{"word": "abc"}]}

    async def topics(api, n, errors):
        yield page(10004)["items"][0]

    monkeypatch.setattr(dy, "trending", topics)
    save = AsyncMock(return_value=True)
    monkeypatch.setattr(dy, "save", save)
    asyncio.run(dy.work("run"))
    assert [x.args[3] for x in save.await_args_list] == [
        "sub",
        "favorite",
        "like",
        "hot",
    ]
    save.reset_mock()
    asyncio.run(dy.work("auto"))
    assert not save.await_count


def test_channel_multiple_tabs(monkeypatch):
    uid = "UC" + "x" * 22
    ydl = AsyncMock(return_value=f"{uid}\n{uid}\nNA")
    monkeypatch.setattr(ch, "ydl", ydl)
    assert asyncio.run(ch.resolve("@creator")) == "yt:" + uid
    ydl.return_value = uid + "\nUC" + "y" * 22
    with pytest.raises(dy.Problem):
        asyncio.run(ch.resolve("@creator"))


def test_scheduled_douyin_queue(isolated, monkeypatch):
    dy.put("session", {"me": {"uid": "alice"}})
    dy.put("options:alice", {"enabled": True, "hot": True})
    calls = []

    async def task(action):
        calls.append(action)
        await asyncio.sleep(0)
        return "ok"

    monkeypatch.setattr(dy, "work", task)
    monkeypatch.setattr(dy, "job", None)

    async def run():
        try:
            dy.launch(dy.work, "manual_board")
            await dy.tick()
            await dy.tick()
            await dy.hot_tick()
            assert dy.pending == {"auto": "alice", "board": "alice"}
            await dy.job
            dy.retry_timer.cancel()
            dy.drain_pending()
            await dy.job
            assert calls == ["manual_board", "auto"]
            dy.pacing.dy.suspend()
            await dy.tick()
            await dy.hot_tick()
            assert set(dy.pending) == {"auto", "board"}
            dy.put("session", {"me": {"uid": "bob"}})
            dy.pacing.dy.until = 0
            dy.retry_timer.cancel()
            dy.drain_pending()
            assert not dy.pending and not dy.busy()
        finally:
            await dy.stop()
            assert dy.retry_timer is None

    asyncio.run(run())


def test_restart_during_scheduled_job(isolated, monkeypatch):
    dy.put("session", {"me": {"uid": "alice"}})
    dy.put("options:alice", {"enabled": True, "hot": True})
    calls = []

    async def task(action):
        calls.append(action)
        if len(calls) == 1:
            await asyncio.Event().wait()
        return "done"

    monkeypatch.setattr(dy, "work", task)
    monkeypatch.setattr(dy, "job", None)

    async def run():
        await dy.tick()
        await asyncio.sleep(0)
        await dy.hot_tick()
        await dy.hot_tick()
        await dy.stop()
        assert len(dy.sql("select * from scheduled")) == 2
        dy.restore_queue()
        await dy.job
        dy.retry_timer.cancel()
        dy.drain_pending()
        await dy.job
        assert calls == ["auto", "auto", "board"]
        assert not dy.sql("select * from scheduled")
        await dy.tick()
        await dy.stop(cancel=True)
        dy.restore_queue()
        assert not dy.busy() and not dy.pending

    asyncio.run(run())


def test_recover_published_file(isolated, tmp_path, monkeypatch):
    monkeypatch.setattr(dy, "root", tmp_path)
    dy.put("session", {"me": {"uid": "alice"}})
    path = tmp_path / "movie.mp4"
    path.write_bytes(b"video")
    dy.sql(
        "insert into publishing values(?,?,?,?,?,?,?,?)",
        "12345",
        "alice",
        "author",
        "movie",
        "sub",
        1000,
        str(path),
        dy.library().fingerprint(path),
    )
    dy.recover_files()
    dy.recover_files()
    assert dy.library().skip("12345")
    assert dy.sql("select path from videos") == [{"path": str(path)}]
    assert not dy.sql("select * from publishing")


def test_verify_lifecycle():
    async def run():
        page = Mock(
            url="https://www.douyin.com/search/example",
            goto=AsyncMock(),
            mouse=AsyncMock(),
        )
        frame = Mock(url="https://rmc.bytedance.com/")
        box = AsyncMock()
        box.is_visible.return_value = True
        box.bounding_box.return_value = dict(x=0, y=0, width=380, height=384)
        frame.locator.return_value = box
        page.frames = [frame]
        job = asyncio.create_task(dy.search_topic(page, "example"))
        await asyncio.sleep(0)
        token = dy.challenge["token"]
        for event in ("down", "down", "up"):
            await dy.verify(dy.Gesture(token=token, event=event))
        assert page.mouse.up.await_count == 2
        page.frames = []
        response = Mock(
            url="https://www.douyin.com/aweme/v1/web/search/item/", status=200
        )
        response.json = AsyncMock(
            return_value={
                "data": [
                    {"aweme_info": {"aweme_id": "123456", "video": {"duration": 1}}}
                ]
            }
        )
        page.on.call_args.args[1](response)
        assert (await asyncio.wait_for(job, 2))["aweme_id"] == "123456"
        assert dy.challenge is None
        with pytest.raises(dy.HTTPException):
            await dy.verify(dy.Gesture(token=token, event="frame"))
        page.frames = [frame]
        job = asyncio.create_task(dy.search_topic(page, "sample"))
        await asyncio.sleep(0)
        job.cancel()
        await asyncio.gather(job, return_exceptions=True)
        assert dy.challenge is None

    asyncio.run(run())
