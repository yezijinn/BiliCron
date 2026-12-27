import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import main
import media


def test_selection():
    streams = [
        dict(vcodec="avc1", acodec="none", quality=80, tbr=8000),
        dict(vcodec="hev1", acodec="none", quality=80, tbr=4000),
        dict(vcodec="none", acodec="mp4a", format_id="30280", tbr=320),
        dict(vcodec="none", acodec="flac", format_id="30251", tbr=900),
    ]
    assert media.select(streams, "HEVC") == [streams[1], streams[3]]
    streams[0]["quality"] = 120
    assert media.select(streams, "HEVC")[0] == streams[0]


def test_parse():
    assert main.parse("Cookie: SESSDATA=x=y; buvid3=abc")["SESSDATA"] == "x=y"
    assert main.parse("#HttpOnly_.bilibili.com\tTRUE\t/\tTRUE\t0\tSESSDATA\txyz") == {
        "SESSDATA": "xyz"
    }


def test_rules(monkeypatch):
    monkeypatch.setattr(main, "pause", AsyncMock())
    u = AsyncMock()
    u.get_videos.return_value = {
        "list": {
            "vlist": [
                dict(bvid=str(i), created=1704067200 - i * 86400) for i in range(30)
            ]
        }
    }

    async def collect(after, limit):
        return [v["bvid"] async for v in main.posts(u, after, limit)]

    assert len(asyncio.run(collect(None, 10))) == 10
    assert asyncio.run(collect("2023-12-30", 10)) == ["0", "1", "2"]
    assert asyncio.run(collect("2023-12-30", 1)) == ["0"]


def test_directory():
    assert main.directory("/downloads/a") == main.root / "a"
    for s in ["../outside", "/etc", "/downloads/../etc"]:
        with pytest.raises(HTTPException):
            main.directory(s)


def test_service(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main, "root", tmp_path / "downloads")
    monkeypatch.setenv("ADMIN_PASSWORD", "test")
    monkeypatch.setattr(main, "pause", AsyncMock())
    with TestClient(main.app) as client:
        assert client.get("/state").status_code == 401
        client.auth = ("admin", "test")
        assert client.post("/sub", json={"uid": 2}).status_code == 403
        client.headers.update({"X-BiliCron": "1"})
        assert client.post("/sub", json={"uid": 2, "limit": 1}).is_success
        assert client.post("/config", json={"cron": "bad"}).status_code == 400
        assert client.get("/state").json()["subs"][0]["limit"] == 1
        info = dict(
            bvid="BVtest",
            pubdate=1704067200,
            owner={"name": "UP"},
            title="a:b",
            pages=[
                {"page": 1, "part": "一", "cid": 123},
                {"page": 2, "part": "二", "cid": 456},
            ],
        )
        calls = []

        def download(bv, n, dest, *_):
            calls.append(n)
            dest.write_bytes(b"test")

        monkeypatch.setattr(main, "download", download)
        v = AsyncMock()
        v.get_danmaku_xml.side_effect = [
            ValueError(),
            '<i><d p="1,1,25,16777215,0,0,0,0">test</d></i>',
            "<i></i>",
        ]

        def run(i):
            asyncio.run(
                main.part(
                    v, info, info["pages"][i], main.root, main.Config(cover=False)
                )
            )

        run(0)
        assert main.sql("select * from parts")[0]["error"]
        run(0)
        run(1)
        run(0)
        assert calls == [1, 2]
        assert v.get_danmaku_xml.call_count == 3
        assert v.get_danmaku_xml.call_args.kwargs["cid"] == 456
        rows = main.sql("select * from parts")
        assert len(rows) == 2 and all(
            r["ass"] and r["xml"] and not r["error"] for r in rows
        )
        assert len(list(main.root.rglob("*.mkv"))) == 2
        assert len({Path(r["path"]).parent for r in rows}) == 1


def test_board_order_and_overlap(monkeypatch, tmp_path):
    monkeypatch.setattr(
        main.hot,
        "get_weekly_hot_videos_list",
        AsyncMock(return_value={"list": [{"number": 404}]}),
    )
    monkeypatch.chdir(tmp_path)
    main.data.mkdir()
    main.sql("create table kv(key text primary key,value text)")
    monkeypatch.setattr(main, "pause", AsyncMock())
    items = [{"bvid": str(i), "title": "t", "owner": {"mid": 1}} for i in range(50)]
    for obj, method in [
        (main.hot, "get_hot_videos"),
        (main.hot, "get_weekly_hot_videos"),
        (main.rank, "get_rank"),
    ]:
        monkeypatch.setattr(obj, method, AsyncMock(return_value={"list": items}))
    records = asyncio.run(
        main.collect_boards(main.Boards(popular=True, weekly=True, ranking=True))
    )
    assert len(records) == 3
    assert all(
        [x["bvid"] for x in rows] == [str(i) for i in range(20)]
        for rows in records.values()
    )
    main.hot.get_weekly_hot_videos.assert_awaited_once_with(404)
    seen = set()
    instance = AsyncMock()
    instance.get_info.return_value = {"pages": []}
    monkeypatch.setattr(main.video, "Video", lambda **kw: instance)

    async def check():
        for rows in records.values():
            for item in rows:
                await main.process(item["bvid"], tmp_path, None, main.Config(), seen)

    asyncio.run(check())
    assert instance.get_info.await_count == 20


def test_seven_days(monkeypatch, tmp_path):
    monkeypatch.setattr(main, "get", lambda key, default=None: default)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main, "root", tmp_path)
    main.data.mkdir()
    main.sql(
        "create table parts(bvid text,cid integer,page integer,path text,video integer,xml integer,ass integer,cover integer,error text,primary key(bvid,cid,page))"
    )
    monkeypatch.setattr(main, "pause", AsyncMock())
    v = AsyncMock()
    monkeypatch.setattr(main.video, "Video", lambda **kw: v)
    now = main.time.time()
    for cid, age in [(1, 6), (2, 7), (3, 8)]:
        path = tmp_path / f"{cid}.mkv"
        path.write_bytes(b"media")
        path.with_suffix(".xml").write_text("old")
        main.sql(
            "insert into parts values(?,?,?,?,1,1,0,0,?)",
            (f"BV{cid}", cid, 1, str(path), ""),
        )
    main.migrate()
    for i in [1, 2, 3]:
        main.sql(
            "update parts set downloaded=? where cid=?", (now - (5 + i) * 86400, i)
        )
    mtime = (tmp_path / "1.mkv").stat().st_mtime_ns
    v.get_danmaku_xml.return_value = "<i><chatid>1</chatid></i>"
    assert asyncio.run(main.refresh_recent(None, main.Config())) == 1
    assert (tmp_path / "1.ass").exists()
    assert (tmp_path / "2.xml").read_text() == "old"
    assert (tmp_path / "3.xml").read_text() == "old"
    v.get_danmaku_xml.return_value = "<i><chatid>9</chatid></i>"
    assert asyncio.run(main.refresh_recent(None, main.Config())) == 0
    assert (tmp_path / "1.xml").read_text() == "<i><chatid>1</chatid></i>"
    assert (tmp_path / "1.mkv").stat().st_mtime_ns == mtime
    monkeypatch.setattr(main, "download", lambda *args: pytest.fail("重复下载"))
    page = {"page": 1, "cid": 1, "part": "changed"}
    info = dict(
        bvid="BV1",
        pubdate=1704067200,
        owner={"name": "UP"},
        title="changed",
        pages=[page],
    )
    asyncio.run(
        main.part(
            v, info, page, tmp_path / "new", main.Config(container="mp4", cover=False)
        )
    )
    assert len(main.sql("select * from parts")) == 3


def test_priority_and_migration(tmp_path, monkeypatch):
    from archive import BOARD_NAMES, relocate, winners

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main, "root", tmp_path)
    main.data.mkdir()
    main.sql("create table kv(key text primary key,value text)")
    main.sql("create table parts(bvid text,path text)")
    snap = {key: [dict(bvid="BV1")] for key in ["popular", "weekly", "ranking"]}
    assert winners(snap) == {"BV1": "ranking"}
    main.put("snapshots", {"popular": snap["popular"]})
    old = tmp_path / "Creator" / "title_BV1"
    old.mkdir(parents=True)
    for n in (1, 2):
        path = old / f"P{n}.mkv"
        path.write_bytes(b"test")
        path.with_suffix(".xml").write_text("<i/>")
        main.sql("insert into parts values(?,?)", ("BV1", str(path)))
    main.archive_init()
    for source in ["weekly", "ranking", "sub", "popular"]:
        dest = tmp_path / BOARD_NAMES.get(source, "Creator")
        relocate(main.data / "state.db", tmp_path, "BV1", source, dest)
        paths = [Path(r["path"]) for r in main.sql("select path from parts")]
        assert all(p.exists() and p.with_suffix(".xml").exists() for p in paths)
        assert len(list(tmp_path.rglob("*.mkv"))) == 2
    assert paths[0].parent == old


def test_flat_single(tmp_path, monkeypatch):
    from archive import flatten_singles, relocate

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main, "root", tmp_path)
    main.data.mkdir()
    main.sql("create table archives(bvid text primary key,source text,folder text)")
    main.sql("create table parts(bvid text,path text)")
    old = tmp_path / "综合热门" / "title_BV1"
    old.mkdir(parents=True)
    for ext in [".mkv", ".ass", ".jpg", ".xml"]:
        (old / (old.name + ext)).write_bytes(b"test")
    main.sql("insert into archives values(?,?,?)", ("BV1", "popular", str(old)))
    main.sql("insert into parts values(?,?)", ("BV1", str(old / "title_BV1.mkv")))
    flatten_singles(main.data / "state.db", tmp_path)
    assert not old.exists()
    assert len(list(old.parent.iterdir())) == 4
    relocate(main.data / "state.db", tmp_path, "BV1", "sub", tmp_path / "UP")
    assert all(f.is_file() for f in (tmp_path / "UP").iterdir())
    assert len(list((tmp_path / "UP").iterdir())) == 4
    assert Path(main.sql("select path from parts")[0]["path"]).exists()
    flatten_singles(main.data / "state.db", tmp_path, False)
    nested = Path(main.sql("select path from parts")[0]["path"])
    assert nested.parent.name == "title_BV1" and nested.is_file()
    assert len(list(nested.parent.iterdir())) == 4
    flatten_singles(main.data / "state.db", tmp_path)
    assert (tmp_path / "UP" / "title_BV1.mkv").exists()


def test_compact_names(tmp_path):
    import sqlite3

    from archive import migrate_names

    db = tmp_path / "db"
    with sqlite3.connect(db) as con:
        con.execute("create table archives(bvid text,folder text)")
        con.execute("create table parts(bvid text,path text)")
        for i in [1, 2]:
            bv = f"BV{i}"
            folder = tmp_path / f"2026-12-23_a.b_{bv}"
            con.execute("insert into archives values(?,?)", (bv, str(folder)))
            if i == 2:
                folder.mkdir()
                (folder / "poster.jpg").write_bytes(b"jpg")
            for n in range(i):
                m = (
                    folder / f"P0{n + 1}_x.y.mkv"
                    if i == 2
                    else tmp_path / (folder.name + ".mkv")
                )
                con.execute("insert into parts values(?,?)", (bv, str(m)))
                for ext in [".mkv", ".xml", ".ass"] + ([".jpg"] if i == 1 else []):
                    m.with_suffix(ext).write_bytes(b"test")
    migrate_names(db, tmp_path)
    migrate_names(db, tmp_path)
    for (name,) in con.execute("select path from parts"):
        m = Path(name)
        assert m.relative_to(tmp_path).parts[0].startswith("20261223_")
        assert all(
            m.with_suffix(ext).exists() for ext in [".mkv", ".xml", ".ass", ".jpg"]
        )
    assert not list(tmp_path.rglob("poster.jpg"))


def test_login_flow(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from yt_dlp.cookies import YoutubeDLCookieJar

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main, "root", tmp_path / "downloads")
    monkeypatch.setenv("ADMIN_PASSWORD", "test")

    def account(c):
        assert c.sessdata == "sample"
        return dict(
            name="test", mid=42, face="https://example.org/a", vip={"status": 1}
        )

    monkeypatch.setattr(main.user, "get_self_info", AsyncMock(side_effect=account))

    def make_qr():
        q = Mock()
        q.generate_qrcode = AsyncMock()
        q.get_qrcode_picture.return_value.content = b"image"
        q.check_state = AsyncMock(
            side_effect=[SimpleNamespace(value=v) for v in ["scan", "confirm", "done"]]
        )
        q.get_credential.return_value = main.Credential(
            sessdata="sample", dedeuserid="42", bili_jct="test"
        )
        return q

    monkeypatch.setattr(main.login_v2, "QrCodeLogin", make_qr)

    def setup(c):
        c.auth = ("admin", "test")
        c.headers.update({"X-BiliCron": "1"})

    with TestClient(main.app) as c:
        setup(c)
        tokens = [c.post("/qr").json()["token"] for _ in range(2)]
        assert tokens[0] != tokens[1]

        def poll(t):
            return c.post("/poll", json={"token": t}).json()

        assert poll(tokens[1]) == "scan"
        assert [poll(tokens[0]) for _ in range(3)] == ["scan", "confirm", "done"]
        assert poll(tokens[1]) == "timeout"
        assert c.get("/state").json()["profile"]["vip"]
        assert c.post("/cookie", content="invalid").status_code == 400
        assert c.post("/check").is_success
        raw = main.cookies.read_bytes()
        jar = YoutubeDLCookieJar()
        jar.load(str(main.cookies))
        assert "SESSDATA=sample" in jar.get_cookie_header("https://api.bilibili.com/")
    with TestClient(main.app) as c:
        setup(c)
        assert c.post("/check").is_success
        assert c.post("/unbind").is_success and not main.cookies.exists()
        assert c.post("/cookie", content=raw).is_success
        assert c.post("/cookie", content="SESSDATA=sample; bili_jct=test").is_success
        assert c.post("/unbind").is_success
        assert c.get("/state").json()["profile"] == {}


def test_no_password_and_title_column(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main, "root", tmp_path / "downloads")
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    with TestClient(main.app) as client:
        assert client.get("/state").status_code == 200
        assert (
            client.get("/state", headers={"Sec-Fetch-Site": "cross-site"}).status_code
            == 403
        )
        assert client.post("/sub", json={"uid": 1}).status_code == 403
        main.sql("insert into parts(bvid,cid,page,title) values('BV1',1,1,'测试标题')")
        assert client.get("/state").json()["parts"][0]["title"] == "测试标题"


def test_title_migration_and_collisions(tmp_path, monkeypatch):
    from archive import migrate_titles

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main, "root", tmp_path / "downloads")
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    with TestClient(main.app):
        for i in [1, 2]:
            base = main.root / f"20261223_同名_BV{i}"
            movie = base.with_suffix(".mkv")
            movie.write_bytes(str(i).encode())
            movie.with_suffix(".xml").write_text("<i/>")
            main.sql("insert into archives values(?,?,?)", (f"BV{i}", "sub", str(base)))
            main.sql(
                "insert into parts(bvid,cid,page,path) values(?,?,1,?)",
                (f"BV{i}", i, str(movie)),
            )
        for _ in range(2):
            migrate_titles(main.data / "state.db", main.root, {})
        for m in ["同名_20261223.mkv", "同名_2_20261223.mkv"]:
            assert (main.root / m).exists() and (main.root / m).with_suffix(
                ".xml"
            ).exists()
        main.apply_layout("nested")
        assert (main.root / "同名_20261223" / "同名_20261223.mkv").exists()
        main.apply_layout("flat")
        assert len(list(main.root.glob("*.mkv"))) == 2


@pytest.mark.parametrize(
    "duration,should_merge", [("1800", False), ("1800.01", False), ("1799.999", True)]
)
def test_merge_threshold(tmp_path, monkeypatch, duration, should_merge):
    from decimal import Decimal

    import join_parts

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main, "root", tmp_path / "downloads")
    monkeypatch.setenv("ADMIN_PASSWORD", "test")
    with TestClient(main.app):
        base = main.root / "测试_20261212"
        base.mkdir()
        pages = []
        for i in [1, 2]:
            path = base / f"视频_P0{i}_20261212.mkv"
            path.write_bytes(b"media")
            path.with_suffix(".xml").write_bytes(
                f"<i><chatid>{i}</chatid></i>".encode()
            )
            main.sql(
                "insert into parts(bvid,cid,page,path,video,xml,error,downloaded) values('BV1',?,?,?,1,1,'',1)",
                (i, i, str(path)),
            )
            pages.append(dict(page=i, cid=i))
        monkeypatch.setattr(
            join_parts, "inspect_media", lambda p: (Decimal(duration), None, None)
        )

        def fail(*args):
            raise RuntimeError("模拟合并失败")

        monkeypatch.setattr(join_parts, "concatenate", fail)
        args = (
            main.data / "state.db",
            main.root,
            base,
            "BV1",
            pages,
            main.Config(ass=False),
        )
        if should_merge:
            with pytest.raises(RuntimeError):
                join_parts.merge_short(*args)
        else:
            assert "60" in join_parts.merge_short(*args)
        assert len(list(base.glob("*.mkv"))) == 2


def test_joined_xml_refresh(tmp_path, monkeypatch):
    import json
    from xml.etree import ElementTree as ET

    monkeypatch.setattr(main, "pause", AsyncMock())
    v = AsyncMock()
    v.get_danmaku_xml.side_effect = [
        f'<i><chatid>{i}</chatid><d p="1.25,1,25,16777215,0,0,0,0">hi</d></i>'
        for i in (7, 8)
    ]
    xml = tmp_path / "joined.xml"
    manifest = [dict(cid=7, offset="0"), dict(cid=8, offset="12.375")]
    asyncio.run(main.fetch_xml(v, 7, xml, True, json.dumps(manifest)))
    assert [x.get("p").split(",")[0] for x in ET.parse(xml).findall("d")] == [
        "1.25",
        "13.625",
    ]
    assert xml.with_suffix(".ass").exists()


def test_short_merge_end_to_end(tmp_path, monkeypatch):
    import json
    import shutil
    import subprocess

    import join_parts

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("requires ffmpeg and ffprobe")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main, "root", tmp_path / "downloads")
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    with TestClient(main.app) as client:
        base = main.root / "合并测试_20261223"
        base.mkdir()
        pages = [dict(page=i, cid=100 + i, part=f"第{i}段") for i in (1, 2)]
        for i in (1, 2):
            path = base / f"第{i}段_P0{i}_20261223.mkv"
            subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=size=160x120:rate=25",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440",
                    "-t",
                    "1",
                    "-c:v",
                    "libx264",
                    "-c:a",
                    "aac",
                    str(path),
                ],
                check=True,
            )
            path.with_suffix(".xml").write_text(
                f'<i><chatid>{100 + i}</chatid><d p="0.1,1,25,16777215,0,0,0,0">hi</d></i>'
            )
            path.with_suffix(".jpg").write_bytes(b"cover")
            main.sql(
                "insert into parts(bvid,cid,page,path,video,xml,error,downloaded,title,part_title) values('BVsample',?,?,?,1,1,'',1,'合并测试',?)",
                (100 + i, i, str(path), f"第{i}段"),
            )
        assert "已无损合并" in join_parts.merge_short(
            main.data / "state.db", main.root, base, "BVsample", pages, main.Config()
        )
        assert not base.exists()
        assert {p.suffix for p in main.root.iterdir()} == {
            ".mkv",
            ".jpg",
            ".xml",
            ".ass",
        }
        record = client.get("/state").json()["parts"][0]
        assert record["title"] == "合并测试" and record["part_count"] == 2
        assert [
            x["cid"]
            for x in json.loads(main.sql("select segments from parts")[0]["segments"])
        ] == [101, 102]
        original = Path(record["path"])
        assert 1.9 < float(join_parts.inspect_media(original)[0]) < 2.3
        assert original.name == "合并测试_20261223.mkv"
        monkeypatch.setattr(main, "pause", AsyncMock())
        monkeypatch.setattr(main, "download", lambda *args: pytest.fail("重复下载"))
        v = AsyncMock()
        v.get_info.return_value = dict(
            bvid="BVsample",
            title="合并测试",
            pubdate=1797984000,
            pages=pages,
            owner=dict(name="测试"),
        )
        monkeypatch.setattr(main.video, "Video", lambda **kw: v)
        main.sql("insert into archives values('BVsample','sub',?)", (str(base),))
        asyncio.run(main.process("BVsample", main.root, None, main.Config(), set()))
        assert len(main.sql("select * from parts")) == 1
        migrated = Path(main.sql("select path from parts")[0]["path"])
        assert migrated.is_file() and migrated.stem.startswith(
            media.publication_prefix(1797984000)
        )


def test_schedule_and_refresh_settings(monkeypatch, tmp_path):
    from datetime import datetime, timedelta

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main, "root", tmp_path / "downloads")
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    cron = main.trigger(main.Config())
    base = datetime(2026, 12, 1, tzinfo=media.TZ)
    prev = None
    for i in range(12):
        fire = cron.get_next_fire_time(prev, prev or base)
        delta = fire - (base + timedelta(hours=i * 4))
        assert 0 <= delta.total_seconds() <= 300
        prev = fire
    with TestClient(main.app) as c:
        c.headers.update({"X-BiliCron": "1"})
        for days in [-1, 91, 0, 7, 90]:
            res = c.post("/config", json={"refresh_days": days, "jitter_seconds": 0})
            assert res.is_success == (0 <= days <= 90)
            if res.is_success:
                assert c.get("/state").json()["config"]["refresh_days"] == days
                assert main.scheduler.get_job("daily").next_run_time.minute == 0
    monkeypatch.setattr(main, "sql", lambda *a: pytest.fail("0 天不应扫描弹幕任务"))
    assert asyncio.run(main.refresh_recent(None, main.Config(refresh_days=0))) == 0


@pytest.mark.parametrize("count,maximum", [(0, 0), (1, 1), (3, 1), (4, 1), (10, 1)])
def test_serial_workers(count, maximum):
    async def test():
        batch = main.DownloadBatch()
        active = peak = finished = 0

        async def job():
            nonlocal active, peak, finished
            active += 1
            peak = max(active, peak)
            await asyncio.sleep(0.005)
            active -= 1
            finished += 1

        batch.jobs = [(str(i), job) for i in range(count)]
        await batch.execute()
        assert peak == maximum and finished == count

    asyncio.run(test())


def test_cooldown_and_block(monkeypatch):
    delays = []

    async def mock_sleep(seconds):
        delays.append(seconds)

    monkeypatch.setattr(main.asyncio, "sleep", mock_sleep)

    async def test():
        batch = main.DownloadBatch()
        await batch.before_download()
        async with main.pacing.bili.transfer():
            pass
        async with main.pacing.bili.transfer():
            pass
        await batch.before_download()
        assert 3 <= delays[0] <= 8 and 11.9 <= delays[1] <= 30 and 3 <= delays[2] <= 8

        async def blocked():
            raise RuntimeError("HTTP 412")

        batch.jobs = [("1", blocked), ("2", lambda: pytest.fail("触发限制后仍下载"))]
        with pytest.raises(RuntimeError, match="412"):
            await batch.execute()

    asyncio.run(test())


def test_series_rules():
    assert main.Config().series == ""
    cfg = main.Config(
        series="https://www.bilibili.com/bangumi/play/ep100367?from=test\nep100367\nss5786 | 猫咪日常 | 2"
    )
    assert cfg.series.splitlines() == [
        "https://www.bilibili.com/bangumi/play/ep100367",
        "ep100367",
        "ss5786 | 猫咪日常 | 2",
    ]
    for bad in ("https://other.example/ep1", "ss1|剧名|0", "ep1|剧名|-2"):
        with pytest.raises(ValueError):
            main.Config(series=bad)


def test_episode_path():
    path = main.episode_path("猫咪日常", 2, dict(title="3", long_title="新朋友"))
    assert path.as_posix() == "番剧/猫咪日常/Season 2/S02E03-新朋友-猫咪日常"
    path = main.episode_path("猫" * 100, 1, dict(title="123", long_title="猫" * 100))
    assert len(path.name.encode()) < 240


def test_free_only(monkeypatch):
    monkeypatch.setattr(main, "sql", lambda *_: [])

    class Show:
        def __init__(self, **kw):
            pass

        async def get_episode_list(self):
            return {
                "main_section": {
                    "episodes": [
                        dict(title=str(i), badge=badge, status=2, id=i, cid=i, aid=i)
                        for i, badge in enumerate(["", "会员", "限免"], 1)
                    ]
                }
            }

    monkeypatch.setattr(main.bangumi, "Bangumi", Show)
    monkeypatch.setattr(main, "pause", AsyncMock())
    process = AsyncMock()
    monkeypatch.setattr(main, "process", process)
    asyncio.run(main.series_jobs(main.Config(series="ss1|剧|2"), None, set(), None))
    assert [x.kwargs["episode"][1]["id"] for x in process.await_args_list] == [1, 3]


def test_windows_paths(tmp_path):
    import sqlite3

    from archive import available_base

    assert media.clean(r'A\/:*?"<>|B') == "A" + "_" * 9 + "B"
    for reserved in ["CON", "nul.txt", "AUX .mkv", "com1", "LPT²", "PRN", "CONOUT$"]:
        assert media.clean(reserved) == "_" + reserved
    assert media.clean(" .. ") == "未命名"
    assert media.clean("中文. ") == "中文"
    assert media.clean("A/B") == media.clean("A?B") == "A_B"
    with sqlite3.connect(":memory:") as db:
        db.execute("create table archives(folder text)")
        base = tmp_path / "A_B_20261201"
        base.with_suffix(".xml").touch()
        assert available_base(db, base).name == "A_B_2_20261201"
    assert len(media.clean("猫" * 200).encode()) <= 155


def test_auto_follow(monkeypatch, tmp_path):
    eps = [
        dict(
            title=str(i + 25), id=i, cid=i, aid=i, status=2, badge="", long_title="标题"
        )
        for i in range(1, 3)
    ]

    class Show:
        def __init__(self, **kw):
            pass

        async def get_episode_list(self):
            return {"main_section": {"episodes": eps}}

        async def get_raw(self):
            return (
                {
                    "title": "示例 第二季",
                    "series": {"series_title": "示例"},
                    "season_id": 9,
                    "seasons": [{"season_id": 9, "season_title": "第二季"}],
                },
                None,
            )

    monkeypatch.setattr(main.bangumi, "Bangumi", Show)
    monkeypatch.setattr(main, "pause", AsyncMock())
    cfg = main.Config(series="https://www.bilibili.com/bangumi/play/ep2?share=1")
    assert asyncio.run(main.preview_series(cfg)) == ["S02E02-标题-示例 · 从此集追更"]
    done = {}
    monkeypatch.setattr(main, "sql", lambda q, args: done.get(args[0], []))
    process = AsyncMock()
    monkeypatch.setattr(main, "process", process)
    asyncio.run(main.series_jobs(cfg, None, set(), None))
    assert process.await_count == 1
    for ext in ("mkv", "jpg", "xml", "ass"):
        (tmp_path / ("ep2." + ext)).write_bytes(b"ok")
    done[2] = [dict(path=str(tmp_path / "ep2.mkv"), error="")]
    eps.append(dict(eps[-1], id=3, cid=3, aid=3, title="28"))
    asyncio.run(main.series_jobs(cfg, None, set(), None))
    assert [c.kwargs["episode"][1]["id"] for c in process.await_args_list] == [2, 3]
    assert len(asyncio.run(main.resolve_series("ep2"))[2]) == 1
    assert len(asyncio.run(main.resolve_series("ss9"))[2]) == 3


def test_manual_queue(monkeypatch):
    async def check():
        gate = asyncio.Event()
        monkeypatch.setattr(main, "task", asyncio.create_task(gate.wait()))
        monkeypatch.setattr(main, "manual_pending", False)
        work = AsyncMock()
        monkeypatch.setattr(main, "run", work)
        assert (await main.trigger_manual())["queued"]
        assert (await main.trigger_manual())["queued"]
        await asyncio.sleep(0)
        work.assert_not_awaited()
        gate.set()
        await main.task
        work.assert_awaited_once_with(False, manual=True)
        assert not main.busy() and not main.manual_pending
        assert not (await main.trigger_manual())["queued"]
        await main.task
        assert work.await_count == 2

    asyncio.run(check())


def test_manual_priority(monkeypatch):
    monkeypatch.setattr(main, "social", main.Social)
    events = []

    async def posts(*args):
        for i in range(5):
            events.append("check")
            yield {"bvid": str(i)}

    async def process(bv, *args, batch, **kwargs):
        async def job():
            events.append("download")

        batch.jobs.append((bv, job))

    async def boards(*args):
        events.append("boards")
        return {}

    async def refresh(*args):
        events.append("refresh")

    monkeypatch.setattr(main, "config", main.Config)
    monkeypatch.setattr(main, "sql", lambda *_: [])
    monkeypatch.setattr(
        main,
        "get",
        lambda key, default=None: "flat" if key == "active_layout" else default,
    )
    monkeypatch.setattr(main, "boards", main.Boards)
    monkeypatch.setattr(main, "cred", lambda: None)
    monkeypatch.setattr(main.user, "User", lambda *a, **k: None)
    monkeypatch.setattr(main, "posts", posts)
    monkeypatch.setattr(
        main,
        "subscriptions",
        lambda: [
            dict(uid=1, name="A", enabled=True, clear_date=True, limit=5, path="")
        ],
    )
    monkeypatch.setattr(main, "process", process)
    monkeypatch.setattr(main, "collect_boards", boards)
    monkeypatch.setattr(main, "refresh_recent", refresh)
    asyncio.run(main.run(False, manual=True))
    assert events == ["check"] * 4 + ["download"] * 4 + [
        "check",
        "download",
        "refresh",
    ]


def test_reference_parser(monkeypatch):
    import feeds

    bv = "BV15KU6z3EpN"
    for text in [
        bv,
        "bv15KU6z3EpN",
        "https://m.bilibili.com/video/" + bv + "?p=2",
        "【标题】 https://www.bilibili.com/video/" + bv + "/?share=1",
    ]:
        assert asyncio.run(feeds.parse_video(text)) == bv
    for text in [
        "https://www.bilibili.com.evil/video/" + bv,
        "https://www.bilibili.com@evil.com/video/" + bv,
        bv + "extra",
        "https://b23.tv/../private",
        "https://www.bilibili.com/bangumi/play/ep1",
    ]:
        with pytest.raises(ValueError):
            asyncio.run(feeds.parse_video(text))

    async def mock(request):
        return feeds.httpx.Response(
            302,
            headers={
                "location": "http://127.0.0.1/private"
                if request.url.path == "/bad"
                else "https://www.bilibili.com/video/" + bv
            },
        )

    cls = feeds.httpx.AsyncClient
    monkeypatch.setattr(
        feeds.httpx,
        "AsyncClient",
        lambda **kw: cls(transport=feeds.httpx.MockTransport(mock), **kw),
    )
    assert asyncio.run(feeds.parse_video("【分享】 https://b23.tv/abc")) == bv
    with pytest.raises(ValueError):
        asyncio.run(feeds.parse_video("https://b23.tv/bad"))


def test_feed_boundaries():
    import feeds

    rows = [str(i) for i in range(20)]
    for k, data in [("like", rows), ("favorite", {x: 100 - int(x) for x in rows})]:
        init = feeds.advance(k, {}, data)
        assert init["pending"] == rows[:10]
        init["pending"] = ["3"]
        assert feeds.advance(k, init, data)["pending"] == ["3"]
        update = ["new", *rows[:19]] if k == "like" else {"new": 100, **data}
        assert feeds.advance(k, init, update)["pending"] == ["3", "new"]


def test_direct_and_promotions(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main, "root", tmp_path / "downloads")
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    monkeypatch.setattr(main, "pause", AsyncMock())
    bv = "BV15KU6z3EpN"
    v = AsyncMock()
    v.get_info.return_value = dict(
        bvid=bv,
        pubdate=1704067200,
        owner=dict(name="甲", mid=55),
        title="测试",
        pages=[dict(page=1, cid=7, part="一")],
    )
    v.get_danmaku_xml.return_value = "<i></i>"
    monkeypatch.setattr(main.video, "Video", lambda **kw: v)
    calls = []

    def download(bv, page, dest, *_):
        calls.append(bv)
        dest.write_bytes(b"movie")

    monkeypatch.setattr(main, "download", download)
    with TestClient(main.app) as client:
        client.headers.update({"X-BiliCron": "1"})
        client.post("/config", json={"cover": False, "ass": False})
        assert client.post("/direct", json={"text": "invalid"}).status_code == 400
        assert client.post("/direct", json={"text": bv}).json()["started"]
        import time

        for _ in range(100):
            if not main.quick_tasks:
                break
            time.sleep(0.01)
        assert (
            "已完成" in client.post("/direct", json={"text": bv}).json()["message"]
            or "已经下载" in client.post("/direct", json={"text": bv}).json()["message"]
        )
        for src, folder in [
            ("direct", "独立下载"),
            ("like", "点赞"),
            ("favorite", "收藏"),
            ("popular", "收藏"),
        ]:
            asyncio.run(
                main.process(bv, main.root, None, main.config(), set(), source=src)
            )
            path = Path(main.sql("select path from parts")[0]["path"])
            assert path.parent.name == folder and path.with_suffix(".xml").exists()
        client.post("/sub", json={"uid": 55, "path": "盘二"})
        asyncio.run(
            main.process(bv, main.root, None, main.config(), set(), source="like")
        )
        assert (
            Path(main.sql("select path from parts")[0]["path"]).parent
            == main.root / "盘二" / "甲"
        )
        assert calls == [bv]


def test_favorites_pagination(monkeypatch):
    import feeds

    folders = AsyncMock(
        return_value={"list": [dict(id=1, media_count=25), dict(id=2, media_count=2)]}
    )

    def item(n, t, kind=2):
        return dict(bvid=f"BV1{n:09}", type=kind, fav_time=t)

    content = AsyncMock(
        side_effect=[
            dict(medias=[item(1, 200)], has_more=True),
            dict(medias=[item(2, 150), item(3, 10)], has_more=False),
            dict(medias=[item(2, 210), item(4, 220, 24)], has_more=False),
        ]
    )
    monkeypatch.setattr(feeds.favorite_list, "get_video_favorite_list", folders)
    monkeypatch.setattr(feeds.favorite_list, "get_video_favorite_list_content", content)
    found = asyncio.run(feeds.favorites(1, None, AsyncMock(), 100))
    assert feeds.advance("favorite", dict(stamp=100), found)["pending"] == [
        item(2, 210)["bvid"],
        item(1, 200)["bvid"],
    ]
    assert content.await_count == 3


def test_activity_classification(monkeypatch):
    monkeypatch.setattr(main, "subscriptions", lambda: [])
    monkeypatch.setattr(main, "get", lambda *_: {"ranking": [{"bvid": "BVtest"}]})
    info = {"owner": {"mid": 1}, "bvid": "BVtest"}
    v = AsyncMock()
    c = main.Credential(sessdata="example")
    for fav, liked, expected in [
        (True, True, "favorite"),
        (False, 1, "like"),
        (False, 0, "ranking"),
    ]:
        v.has_favoured.return_value = fav
        v.has_liked.return_value = liked
        assert asyncio.run(main.direct_source(v, info, c)) == expected
    assert asyncio.run(main.direct_source(v, dict(info, bvid="other"), c)) == "direct"


@pytest.mark.parametrize(
    "pages,seconds,size,blocked",
    [
        (19, 60, 1, False),
        (20, 60, 1, True),
        (1, 14400, 0, True),
        (1, 1, 10 * 1024**3, True),
    ],
)
def test_large_thresholds(tmp_path, monkeypatch, pages, seconds, size, blocked):
    state = {}
    monkeypatch.setattr(main, "get", state.get)
    monkeypatch.setattr(main, "put", state.__setitem__)
    info = dict(
        title="A",
        pages=[dict(cid=i, duration=seconds, size=size) for i in range(pages)],
    )
    assert main.check_size("BV1", info, "like", main.Config(), tmp_path) == blocked
    if blocked:
        item = state["warnings"]["BV1"]
        assert item["count"] == pages
        assert main.check_size("BV1", info, "like", main.Config(), tmp_path)
        assert item == state["warnings"]["BV1"]
        state["approved:BV1"] = item["sig"]
        assert not main.check_size("BV1", info, "like", main.Config(), tmp_path)
        info["pages"][0]["cid"] = 999
        assert main.check_size("BV1", info, "like", main.Config(), tmp_path)


def test_confirm_large(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main, "root", tmp_path / "downloads")
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    monkeypatch.setattr(main, "pause", AsyncMock())
    bv = "BV15KU6z3EpN"
    info = dict(
        bvid=bv,
        pubdate=1704067200,
        owner=dict(name="甲", mid=55),
        title="大任务",
        pages=[dict(page=1, cid=7, part="一", duration=14400)],
    )
    v = AsyncMock()
    v.get_info.return_value = info
    monkeypatch.setattr(main.video, "Video", lambda **kw: v)
    job = AsyncMock()
    monkeypatch.setattr(main, "download_post", job)
    with TestClient(main.app) as client:
        client.headers.update({"X-BiliCron": "1"})
        asyncio.run(
            main.process(bv, main.root, None, main.config(), set(), source="favorite")
        )
        job.assert_not_awaited()
        warning = client.get("/state").json()["warnings"][0]
        assert "暂停" in client.post("/direct", json={"text": bv}).json()["message"]
        url = "/confirm-video/" + bv
        assert (
            client.post(
                url, json={"token": warning["token"], "confirmed": False}
            ).status_code
            == 422
        )
        assert (
            client.post(url, json={"token": "invalid", "confirmed": True}).status_code
            == 409
        )
        job.assert_not_awaited()
        body = {"token": warning["token"], "confirmed": True}
        assert client.post(url, json=body).is_success
        assert client.post(url, json=body).status_code == 409
        import time

        for _ in range(100):
            if not main.quick_tasks:
                break
            time.sleep(0.01)
        job.assert_awaited_once()


@pytest.mark.parametrize("gib,limit", [(11, 10), (0.5, 0.5)])
def test_stream_size_limit(tmp_path, monkeypatch, gib, limit):
    class Probe:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def extract_info(self, *args, **kw):
            self.opts["format"](
                dict(
                    formats=[
                        dict(
                            format_id="1",
                            vcodec="avc1",
                            acodec="aac",
                            filesize=gib * 1024**3,
                        )
                    ]
                )
            )
            pytest.fail("不应开始传输")

    monkeypatch.setattr(media, "YoutubeDL", Probe)
    with pytest.raises(media.LargeStream):
        media.download(
            "bv",
            1,
            tmp_path / "out.mkv",
            tmp_path / "cookies.txt",
            "HEVC",
            large_gib=limit,
        )
    assert not list(tmp_path.iterdir())


def test_large_settings_persist(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main, "root", tmp_path / "downloads")
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    defaults = dict(large_parts=20, large_hours=4, large_gib=10)
    custom = dict(large_parts=3, large_hours=0.5, large_gib=1.25)
    with TestClient(main.app) as client:
        client.headers.update({"X-BiliCron": "1"})
        main.put("config", {"limit": 7})
        state = client.get("/state").json()
        assert state["large_defaults"] == defaults
        assert all(state["config"][k] == v for k, v in defaults.items())
        assert client.post("/config", json={**state["config"], **custom}).is_success
        for bad in [
            dict(large_parts=0),
            dict(large_parts=1.2),
            dict(large_hours=-1),
            dict(large_gib=0),
            dict(large_hours="inf"),
        ]:
            assert client.post("/config", json=bad).status_code == 422
    with TestClient(main.app) as client:
        state = client.get("/state").json()
        assert all(state["config"][k] == v for k, v in custom.items())
        assert state["config"]["limit"] == 7


@pytest.mark.parametrize("count,seconds,size", [(2, 30, 0), (1, 1800, 0), (1, 2, 0.25)])
def test_custom_limits_keep_pending(tmp_path, monkeypatch, count, seconds, size):
    state = {}
    monkeypatch.setattr(main, "get", state.get)
    monkeypatch.setattr(main, "put", state.__setitem__)
    info = dict(
        title="A",
        pages=[
            dict(cid=i, duration=seconds, size=size * 1024**3) for i in range(count)
        ],
    )
    assert not main.check_size("BV1", info, "like", main.Config(), tmp_path)
    lowered = main.Config(large_parts=2, large_hours=0.5, large_gib=0.25)
    assert main.check_size("BV1", info, "like", lowered, tmp_path)
    token = state["warnings"]["BV1"]["token"]
    assert main.check_size("BV1", info, "like", main.Config(), tmp_path)
    assert state["warnings"]["BV1"]["token"] == token


def test_cleanup(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main, "root", tmp_path / "downloads")
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    with TestClient(main.app) as client:
        client.headers.update({"X-BiliCron": "1"})
        bv = "BV15KU6z3EpN"
        path = main.root / "trip.mkv"
        for ext in (".mkv", ".xml", ".jpg", ".txt"):
            path.with_suffix(ext).write_bytes(b"file")
        main.sql(
            "insert into parts(bvid,cid,page,path,title,video,xml,ass,cover,error) values(?,1,1,?,'trip',1,1,1,1,'')",
            (bv, str(path)),
        )
        main.sql(
            "insert into archives values(?,'sub',?)", (bv, str(path.with_suffix("")))
        )
        assert client.get("/resources").json()["items"][0]["changed"] == 1
        assert client.post("/cleanup/sync", json={}).json() == 1

        def preview(mode):
            return client.post(
                "/cleanup/preview", json=dict(ids=[bv], mode=mode)
            ).json()["token"]

        def delete(token):
            return client.post(
                "/cleanup/delete", json=dict(token=token, confirmed=True)
            )

        token = preview("cover")
        assert (
            client.post(
                "/cleanup/delete", json=dict(token=token, confirmed=False)
            ).status_code
            == 422
        )
        assert delete(token).json()["count"] == 1
        assert delete(token).status_code == 409
        token = preview("all")
        path.write_bytes(b"changed")
        assert delete(token).status_code == 409 and path.exists()
        assert delete(preview("all")).json()["count"] == 2
        assert not path.exists() and path.with_suffix(".txt").exists()
        assert not main.sql("select * from archives")
        assert bv in client.get("/resources").json()["removed"]
        assert "已清理" in client.post("/direct", json={"text": bv}).json()["message"]
        assert client.post("/cleanup/allow/" + bv, json={}).is_success
        assert not main.get("removed")


def test_space_links_and_blocks(monkeypatch):
    link = "https://space.bilibili.com/123?spm_id_from=333.337.search-card.all.click"
    assert main.Sub(uid=link).uid == 123
    with pytest.raises(ValueError):
        main.Sub(uid="https://space.bilibili.com.evil/123")
    rules = main.BlockRules(creators=link + "\n123", keywords="Test\n广告")
    assert rules.creators == "123"
    monkeypatch.setattr(
        main, "get", {"blocks": rules.model_dump(), "removed": {"gone": "gone"}}.get
    )
    assert main.blocked("x", 123)
    assert main.blocked("x", 1, "abcTEST")
    assert main.denied(dict(bvid="x", title="abc", pages=[dict(part="这是广告")]))
    assert main.blocked("gone")
    assert not main.blocked("x", 12, "abcd")


def test_board_schedule():
    from datetime import datetime

    def at(hour):
        return datetime(2026, 12, 1, hour, tzinfo=main.TZ)

    b = main.Boards(weekly=True)
    assert not main.board_due(at(8), b, {})
    assert main.board_due(at(10), b, {}) == ["weekly"]
    item = dict(day="2026-12-01", tries=1, next=at(14).timestamp())
    h = {"weekly": item}
    assert not main.board_due(at(13), b, h)
    assert main.board_due(at(14), b, h)
    item.update(tries=2, next=at(22).timestamp())
    assert not main.board_due(at(21), b, h)
    assert main.board_due(at(22), b, h)
    item.update(tries=3)
    assert not main.board_due(at(23), b, h)


def test_add_profile(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main, "root", tmp_path / "downloads")
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    u = AsyncMock()
    u.get_user_info.return_value = {"name": "示例"}
    monkeypatch.setattr(main.user, "User", lambda *a, **kw: u)
    run = AsyncMock()
    monkeypatch.setattr(main, "run", run)
    with TestClient(main.app) as client:
        client.headers.update({"X-BiliCron": "1"})
        assert client.post(
            "/sub?added=true",
            json={"uid": "https://space.bilibili.com/123?x=1", "limit": 3},
        ).is_success
        assert client.get("/state").json()["subs"][0]["name"] == "示例"
        run.assert_awaited_once_with(False, only_uid=123)


def test_board_failure_isolated(monkeypatch):
    state = {}
    monkeypatch.setattr(main, "get", state.get)
    monkeypatch.setattr(main, "put", state.__setitem__)
    monkeypatch.setattr(main, "pause", AsyncMock())
    fetch = AsyncMock(
        side_effect=[
            [dict(bvid="test", title="题", owner={"mid": 1})],
            RuntimeError("412"),
        ]
    )
    monkeypatch.setattr(main, "get_board", fetch)
    b = main.Boards(ranking=True, weekly=True)
    with pytest.raises(RuntimeError):
        asyncio.run(main.collect_boards(b, ["ranking", "weekly"]))
    h = state["board_history"]
    assert h["ranking"]["done"] and h["weekly"]["tries"] == 1
    assert state["snapshots"]["ranking"][0]["bvid"] == "test"
    assert 14398 < h["weekly"]["next"] - main.time.time() <= 14400
    monkeypatch.setattr(main, "get_board", AsyncMock(side_effect=ValueError()))
    asyncio.run(main.collect_boards(b, ["weekly"]))
    assert (
        h["weekly"]["tries"] == 2
        and 28798 < h["weekly"]["next"] - main.time.time() <= 28800
    )


@pytest.mark.parametrize(
    "source",
    ["ranking", "popular", "weekly", "direct", "like", "favorite", "sub", "series"],
)
def test_block_across_sources(monkeypatch, source):
    v = AsyncMock()
    v.get_info.return_value = dict(
        bvid="test",
        owner=dict(mid=999),
        title="题",
        pages=[dict(cid=1, page=1, part="题")],
    )
    monkeypatch.setattr(main.video, "Video", lambda **kwargs: v)
    monkeypatch.setattr(main, "pause", AsyncMock())
    monkeypatch.setattr(main, "get", {"blocks": {"creators": "999"}}.get)
    monkeypatch.setattr(
        main, "sql", lambda *a: pytest.fail("blocked item must not be archived")
    )
    asyncio.run(
        main.process("test", main.root, None, main.Config(), set(), source=source)
    )
    v.get_info.assert_awaited_once()


def test_short_date_prefix():
    from datetime import datetime
    from archive import split_stamp

    for year, month, day, expected in [
        (2026, 12, 25, "61225"),
        (2027, 1, 5, "70105"),
        (2030, 1, 1, "00101"),
    ]:
        ts = datetime(year, month, day, 0, 0, tzinfo=media.TZ).timestamp()
        assert media.publication_prefix(ts) == expected + "01"
        assert split_stamp(expected + "_标题_20260101") == ("标题_20260101", expected)


def test_publication_time(tmp_path, monkeypatch):
    import sqlite3
    from datetime import datetime

    from archive import available_base, migrate_time

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main, "root", tmp_path / "downloads")
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    ts = int(datetime(2026, 12, 12, 12, 12, 37, tzinfo=media.TZ).timestamp())
    info = dict(pubdate=ts, owner={"name": "甲"}, title="标题", pages=[{}, {}])
    base, part = media.names(info, dict(part="第一集", page=1))
    assert base.name == "6121201_标题" and part == "6121201_第一集_P01"
    with TestClient(main.app):
        db = main.data / "state.db"
        old = main.root / "甲" / "标题_20261212"
        old.mkdir(parents=True)
        main.sql("insert into archives values('B','sub',?)", (str(old),))
        f = old / "第一集_P01_20261212.mkv"
        main.sql(
            "insert into parts(bvid,cid,page,path,downloaded) values('B',1,1,?,123)",
            (str(f),),
        )
        for ext in (".mkv", ".xml", ".ass", ".jpg"):
            f.with_suffix(ext).write_bytes(b"test")
        for _ in range(2):
            assert migrate_time(db, main.root, "B", ts) == main.root / base
        dest = main.root / base / (part + ".mkv")
        assert main.sql("select path,downloaded from parts")[0] == dict(
            path=str(dest), downloaded=123
        )
        for ext in (".mkv", ".xml", ".ass", ".jpg"):
            assert dest.with_suffix(ext).stat().st_mtime == ts
        with sqlite3.connect(db) as con:
            assert available_base(con, main.root / base).name == "6121201_标题-2"
        main.sql("update archives set source='series'")
        assert migrate_time(db, main.root, "B", ts + 60) is None
        assert dest.stat().st_mtime == ts


def test_retention(tmp_path, monkeypatch):
    import time

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main, "root", tmp_path / "downloads")
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    with TestClient(main.app) as client:
        client.headers.update({"X-BiliCron": "1"})
        for i, (source, uid, stamp) in enumerate(
            [
                ("sub", 1, 101),
                ("sub", 1, 100),
                ("sub", 1, 102),
                ("series", 1, 99),
                ("sub", 2, 98),
                ("favorite", 1, 97),
                ("sub", 1, 0),
            ]
        ):
            bv = f"BV{i}"
            main.put("owner:" + bv, uid)
            main.put("published:" + bv, stamp)
            main.sql(
                "insert into archives values(?,?,?)", (bv, source, str(main.root / bv))
            )
            pages = 2 if i == 1 else 1
            main.put("pages:" + bv, pages + int(i == 2))
            for page in range(pages):
                path = main.root / f"{bv}-{page}.mkv"
                for ext in (".mkv", ".xml", ".ass", ".jpg"):
                    path.with_suffix(ext).write_bytes(b"test")
                main.sql(
                    "insert into parts(bvid,cid,page,path,title,video,xml,ass,cover,error,downloaded) values(?,?,?,?,?,1,1,1,1,'',?)",
                    (
                        bv,
                        page + 1,
                        page + 1,
                        str(path),
                        bv,
                        time.time() if i == 1 else 0,
                    ),
                )
        rule = dict(uid=1, limit=1)
        assert client.post("/sub", json=rule).is_success
        main.apply_retention(main.subscriptions())
        assert len(list(main.root.glob("*.mkv"))) == 8
        assert (
            client.post("/sub/preview", json=dict(rule, capacity_gb=0)).json()["count"]
            == 0
        )
        assert client.post(
            "/sub/preview", json=dict(rule, capacity_gb=40 / 10**9)
        ).json()["titles"] == ["BV1"]
        assert (
            client.post("/sub/preview", json=dict(rule, capacity_gb=48 / 10**9)).json()[
                "count"
            ]
            == 0
        )
        rule.update(auto_clean=True, keep=1)
        assert client.post("/sub", json=dict(rule, keep=0)).status_code == 422
        assert client.post("/sub/preview", json=rule).json() == dict(
            count=1, titles=["BV1"]
        )
        assert client.post("/sub", json=rule).is_success
        checked = main.subscriptions()
        assert client.post("/sub", json=dict(rule, enabled=False)).is_success
        main.apply_retention(checked)
        assert not main.blocked("BV1")
        assert client.post("/sub", json=rule).is_success
        main.apply_retention(main.subscriptions())
        assert main.blocked("BV1")
        assert not list(main.root.glob("BV1-*"))
        assert len(list(main.root.glob("*.mkv"))) == 6
        assert not main.sql("select * from parts where bvid='BV1'")
        assert not main.sql("select * from archives where bvid='BV1'")
        assert asyncio.run(main.refresh_recent(None, main.Config())) == 0


def test_comment_merge(tmp_path):
    from media import convert

    src = tmp_path / "raw.xml"
    out = src.with_suffix(".ass")

    def item(at, text):
        return f'<d p="{at},1,25,16777215,0,0,0,0">{text}</d>'

    data = (
        "<i><chatid>7</chatid>"
        + item("60.001", "精彩")
        + item(60, "精彩")
        + item(0, "精彩")
        + "".join(item(n / 10, "赞") for n in range(100))
        + "</i>"
    )
    src.write_bytes(data.encode())
    for mode in ["similar", "exact", "off", "similar"]:
        convert(src, out, mode)
        s = out.read_text("utf-8")
        assert src.read_bytes() == data.encode()
        if mode == "off":
            assert "（100）" not in s and s.count("赞") == 100
        else:
            assert "赞（100）" in s and s.count("赞") == 1
            assert "精彩（2）" in s and s.count("精彩") == 2


def test_similar_comments():
    from xml.etree import ElementTree as ET

    from media import fold_comments

    texts = [
        "好看",
        "好看！！",
        "不好看",
        "这段视频拍得非常精彩呀",
        "这段视频拍得非常精彩啊",
        "这段视频拍得不非常精彩呀",
        "这个镜头是在第1分钟拍的",
        "这个镜头是在第2分钟拍的",
    ]
    root = ET.Element("i")
    for t in texts:
        ET.SubElement(root, "d", p="2,1").text = t
    ET.SubElement(root, "d", p="2,7").text = "好看"
    tree = ET.ElementTree(root)
    assert fold_comments(tree, "exact") == 0
    assert fold_comments(tree, "similar") == 2
    assert root[0].text == "好看（2）" and root[-1].text == "好看"


def test_preview_pauses_only_restricted_video(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main, "root", tmp_path / "downloads")
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    info = dict(is_upower_exclusive=True, is_upower_preview=True, is_upower_play=False)
    info.update(bvid="BVtest", pages=[], title="test")
    assert main.preview_only(info)
    assert not main.preview_only(dict(info, is_upower_play=True))
    assert not main.preview_only({})
    with TestClient(main.app) as client:
        main.sql(
            "insert into parts(bvid,cid,page,path,video,error) values('BVtest',1,1,'a',0,'视频 ValueError')"
        )
        main.put("transfer:BVtest", {"target": "test"})
        main.put("transfer:BVnormal", {"target": "normal"})
        asyncio.run(
            main.process(
                "BVtest", main.root, None, main.Config(), set(), prepared=(None, info)
            )
        )
        assert [r["key"] for r in main.due_transfers()] == ["transfer:BVnormal"]
        assert main.get("transfer:BVtest")["target"] == "test"
        counts = client.get("/state").json()["counts"]
        assert counts["restricted"] == 1 and counts["errors"] == 0
        main.put("transfer:BVtest", {"check_access": 1})
        assert len(main.due_transfers()) == 2
        assert main.reason(ValueError("sensitive")) == "ValueError"
