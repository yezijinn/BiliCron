from pathlib import Path
from fastapi.testclient import TestClient
import main
import archive


def test_pending_reject_and_number(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main, "root", tmp_path / "downloads")
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    with TestClient(main.app) as client:
        client.headers.update({"X-BiliCron": "1"})
        warnings = {
            k: dict(token=k, title=k, count=2, line=None) for k in ("BVtest", "BVempty")
        }
        main.put("warnings", warnings)
        for i in range(12):
            key = "BVtest" if i < 2 else f"BV{i}"
            m = main.root / f"40101_t{i}.mkv"
            m.write_bytes(b"movie")
            m.with_suffix(".xml").write_bytes(b"xml")
            main.put("published:" + key, 1704067200 + 12 - i)
            main.sql(
                "insert or ignore into archives values(?,?,?)",
                (key, "sub", str(m.with_suffix(""))),
            )
            main.sql(
                "insert into parts(bvid,cid,page,path,video,xml,segments) values(?,?,?,?,1,1,'')",
                (key, i, i + 1, str(m)),
            )
        args = (
            main.data,
            main.root,
            (tmp_path / "no", main.root),
            (tmp_path / "no", main.root),
        )
        assert archive.number_files(*args) == 24
        assert archive.number_files(*args) == 0
        assert (main.root / "4010101_t11.mkv").is_file()
        assert (main.root / "4010110_t2.xml").is_file()
        for k, count in (("BVtest", 4), ("BVempty", 0)):
            url = "/reject-video/" + k
            main.put("transfer:" + k, {"uid": 1})
            plan = client.post(url, json={"token": k}).json()
            assert plan["count"] == count
            assert not main.blocked(k)
            assert (
                client.post(url, json={"token": k, "preview": "wrong"}).status_code
                == 409
            )
            assert client.post(
                url, json={"token": k, "preview": plan["preview"]}
            ).is_success
            assert main.blocked(k) and not main.get("transfer:" + k)
            assert k not in main.get("warnings")
        assert len(list(main.root.glob("*.mkv"))) == 10
        assert len(list(main.root.glob("*.xml"))) == 10
        assert not main.blocked("BV2")
