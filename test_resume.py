import asyncio
import json
import os
from unittest.mock import AsyncMock

import httpx
import pytest

import channels
import douyin
import media
import main
import pacing


def test_cache_survives_interruption(tmp_path):
    with pytest.raises(asyncio.CancelledError):
        with media.partial_dir(tmp_path, "bili", "BV", 1, 42) as folder:
            (folder / "track.part").write_bytes(b"begin")
            raise asyncio.CancelledError
    with media.partial_dir(tmp_path, "bili", "BV", 1, 43) as changed:
        assert not (changed / "track.part").exists()
    with media.partial_dir(tmp_path, "bili", "BV", 1, 42) as restored:
        assert (restored / "track.part").read_bytes() == b"begin"
    assert not restored.exists()


def test_youtube_network_recovery_only_pending(monkeypatch, tmp_path):
    monkeypatch.setattr(channels, "dbfile", tmp_path / "channels.sqlite")
    monkeypatch.setattr(channels, "root", tmp_path)
    monkeypatch.setattr(channels, "job", None)
    monkeypatch.setattr(channels, "delay", AsyncMock())
    feed = AsyncMock(side_effect=AssertionError("should not refresh subscriptions"))
    monkeypatch.setattr(channels, "read_feed", feed)
    k = "yt:UC" + "x" * 22
    channels.enqueue(k, "author", 2, [("new", "a", 20), ("old", "b", 10)])
    channels.query("update entries set path='saved' where id='old'")
    movie = tmp_path / "new.mkv"
    movie.write_bytes(b"test")
    download = AsyncMock(return_value=str(movie))
    monkeypatch.setattr(channels, "download", download)

    async def run():
        assert channels.resume_downloads()
        await channels.job
        assert not channels.resume_downloads()
        assert download.await_count == 1
        assert download.await_args.args[2] == "new"
        assert not feed.await_count

    asyncio.run(run())


def test_network_retry_backoff_and_cooling(monkeypatch):
    monkeypatch.setenv("WITH_CHANNELS", "1")
    monkeypatch.setenv("WITH_DOUYIN", "0")
    monkeypatch.setattr(main, "sql", lambda *a: [])
    monkeypatch.setattr(main, "retry_after", {})
    monkeypatch.setattr(channels, "busy", lambda: False)
    calls = []
    monkeypatch.setattr(channels, "resume_downloads", lambda: calls.append(1) or True)

    async def run():
        await main.retry_downloads()
        await main.retry_downloads()
        assert len(calls) == 1
        main.retry_after.clear()
        pacing.yt.suspend()
        await main.retry_downloads()
        assert len(calls) == 1

    asyncio.run(run())


def test_douyin_publish_resumed_part(tmp_path, monkeypatch):
    monkeypatch.setattr(douyin, "folder", tmp_path / "db")
    monkeypatch.setattr(douyin, "root", tmp_path)
    monkeypatch.setattr(douyin, "delay", AsyncMock())
    monkeypatch.setattr(douyin, "valid_movie", AsyncMock(return_value=True))
    douyin.put("session", {"me": {"uid": "test"}})
    author = tmp_path / "author"
    author.mkdir()
    with pytest.raises(InterruptedError):
        with media.partial_dir(author, "dy", "12345") as temp:
            (temp / "video.mp4.part").write_bytes(b"complete")
            (temp / "video.mp4.resume.json").write_text(
                json.dumps(dict(id="12345", size=8))
            )
            raise InterruptedError
    movie = dict(
        aweme_id="12345",
        create_time=1800000000,
        author=dict(sec_uid="uid"),
        video=dict(play_addr=dict(url_list=["https://a.douyinvod.com/video"])),
    )
    assert asyncio.run(douyin.save(None, None, movie, "sub", "author"))
    assert douyin.library().skip("12345")
    assert len(list(author.iterdir())) == 1
    assert next(author.glob("*.mp4")).read_bytes() == b"complete"


@pytest.mark.parametrize(
    "case", ["range", "ignored", "wrong_offset", "changed", "no_etag"]
)
def test_douyin_ranges(tmp_path, monkeypatch, case):
    monkeypatch.setattr(douyin, "folder", tmp_path)
    monkeypatch.setattr(douyin, "valid_movie", AsyncMock(return_value=True))
    path = tmp_path / "video.mp4.part"
    path.write_bytes(b"abcd")
    tag = "" if case == "no_etag" else '"v1"'
    path.with_suffix(".resume.json").write_text(
        json.dumps(dict(id="1", size=8, tag=tag))
    )

    def server(request):
        start = 2 if case == "no_etag" else 4
        assert request.headers["range"] == f"bytes={start}-"
        if case == "ignored":
            return httpx.Response(200, content=b"12345678")
        if case == "wrong_offset":
            start = 1
        return httpx.Response(
            206,
            headers={
                "Content-Range": f"bytes {start}-7/8",
                "ETag": '"v2"' if case == "changed" else tag,
            },
            content=b"abcdefgh"[start:],
        )

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(server)) as client:
            return await douyin.transfer(
                client, "https://a.douyinvod.com/movie", path, "1", 1
            )

    ok = asyncio.run(run())
    if case in ("wrong_offset", "changed"):
        assert not ok and path.read_bytes() == b"abcd"
    else:
        assert ok
        assert path.read_bytes() == (b"12345678" if case == "ignored" else b"abcdefgh")


def test_youtube_interrupted_after_link(tmp_path, monkeypatch):
    monkeypatch.setattr(channels, "root", tmp_path)
    monkeypatch.setattr(channels, "dbfile", tmp_path / "test.sqlite")
    monkeypatch.setattr(channels, "execute", AsyncMock(return_value="audio\nvideo"))
    monkeypatch.setattr(
        channels, "fetch_streams", AsyncMock(side_effect=AssertionError)
    )
    base = tmp_path / "YouTube" / "creator"
    base.mkdir(parents=True)
    dest = base / (media.publication_prefix(1800000000) + "_movie" + ".mkv")
    with pytest.raises(InterruptedError):
        with media.partial_dir(base, "yt", "yt:abc", "video") as folder:
            file = folder / "clip.mkv"
            file.write_bytes(b"movie")
            os.link(file, dest)
            raise InterruptedError
    assert asyncio.run(
        channels.download("yt:abc", "creator", "video", "movie", 1800000000)
    ) == str(dest)
    assert list(base.iterdir()) == [dest]
    assert channels.library().skip("video")


def test_ignored_range_does_not_destroy_progress(tmp_path, monkeypatch):
    monkeypatch.setattr(douyin, "folder", tmp_path)
    path = tmp_path / "video.mp4.part"
    path.write_bytes(b"existing")
    receipt = path.with_suffix(".resume.json")
    receipt.write_text(json.dumps(dict(id="1", size=16, tag='"v1"')))

    def server(request):
        assert request.headers["range"] == "bytes=8-"
        return httpx.Response(200, headers={"Content-Length": "16"}, content=b"cut")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(server)) as client:
            return await douyin.transfer(
                client, "https://a.douyinvod.com/movie", path, "1", 1
            )

    assert not asyncio.run(run())
    assert path.read_bytes() == b"existing"
    assert json.loads(receipt.read_text())["tag"] == '"v1"'


def test_youtube_short_cache_never_published(tmp_path, monkeypatch):
    monkeypatch.setattr(channels, "root", tmp_path)
    monkeypatch.setattr(channels, "dbfile", tmp_path / "test.sqlite")
    monkeypatch.setattr(
        channels, "execute", AsyncMock(side_effect=["audio\nvideo", "4"])
    )
    base = tmp_path / "YouTube" / "creator"
    base.mkdir(parents=True)
    with pytest.raises(InterruptedError):
        with media.partial_dir(base, "yt", "yt:abc", "video") as folder:
            (folder / "clip.mkv").write_bytes(b"short")
            (folder / "duration").write_text("60")
            raise InterruptedError
    with pytest.raises(douyin.Problem):
        asyncio.run(
            channels.download("yt:abc", "creator", "video", "movie", 1800000000)
        )
    assert not list(base.rglob("*.mkv"))
    assert not channels.library().skip("video")


def test_ytdlp_retry_keyword(monkeypatch, tmp_path):
    import pytest
    import media

    def inspect_options(opts):
        for key in ("http", "fragment"):
            assert 12 <= opts["retry_sleep_functions"][key](n=0) <= 30
        raise RuntimeError("options checked")

    monkeypatch.setattr(media, "YoutubeDL", inspect_options)
    with pytest.raises(RuntimeError, match="options checked"):
        media.download("BVexample", 1, tmp_path / "test.mkv", tmp_path / "cookies", "avc")
