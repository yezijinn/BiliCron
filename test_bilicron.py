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
    assert asyncio.run(collect("2023-12-30", 10)) == ["0", "1"]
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
