"""Lossless concatenation of complete, short multipart submissions."""

import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from xml.etree import ElementTree as ET

from media import convert

LIMIT = Decimal(3600)


def inspect_media(path):
    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration:stream=codec_type,codec_name,sample_rate,channels,width,height",
            "-of",
            "json",
            str(path),
        ],
        check=True,
        capture_output=True,
    )
    info = json.loads(result.stdout)
    streams = {s["codec_type"]: s for s in info["streams"]}
    v, a = streams["video"], streams["audio"]
    duration = Decimal(info["format"]["duration"])
    if not duration.is_finite() or duration <= 0:
        raise ValueError("无效时长")
    return (
        duration,
        (v["codec_name"], a["codec_name"], a["sample_rate"], a["channels"]),
        (v["width"], v["height"]),
    )


def xml_timeline(raw_parts, segments):
    if not segments or len(raw_parts) != len(segments):
        raise ValueError("缺少分 P 弹幕")
    combined = None
    for raw, segment in zip(raw_parts, segments):
        tree = ET.fromstring(raw)
        cid = str(segment["cid"])
        if tree.tag != "i" or tree.findtext("chatid", cid) != cid:
            raise ValueError("XML 或 CID 不匹配")
        if combined is None:
            combined = tree
            continue
        for d in tree.findall("d"):
            stamp, sep, rest = d.attrib["p"].partition(",")
            if not sep:
                raise ValueError("弹幕时间无效")
            d.set(
                "p",
                format(Decimal(stamp) + Decimal(segment["offset"]), "f") + "," + rest,
            )
            combined.append(d)
    return ET.tostring(combined, encoding="utf-8", xml_declaration=True)


def ffmpeg(*args):
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-xerror", *map(str, args)],
        check=True,
        capture_output=True,
    )


def concatenate(paths, probes, out):
    codec = probes[0][1]
    if any(x[1] != codec for x in probes):
        raise ValueError("分 P 编码或音轨参数不兼容")
    # Keep parameter sets at segment boundaries, including portrait/landscape changes.
    transport = codec[0] in ("hevc", "h264") and codec[1] == "aac"
    mixed = len({p[2] for p in probes}) > 1
    if mixed and not transport:
        raise ValueError("无法无损合并不同分辨率")
    lines = []
    for idx, (path, probe) in enumerate(zip(paths, probes)):
        src = out.parent / (str(idx) + (".ts" if transport else path.suffix))
        if transport:
            ffmpeg(
                "-i",
                path,
                "-map",
                "0:v:0",
                "-map",
                "0:a:0",
                "-c",
                "copy",
                "-bsf:v",
                codec[0] + "_mp4toannexb",
                "-muxdelay",
                0,
                "-muxpreload",
                0,
                src,
            )
        else:
            try:
                os.link(path, src)
            except OSError:
                shutil.copyfile(path, src)
        lines.append(f"file {src.name}\nduration {probe[0]}\n")
    listing = out.parent / "parts.txt"
    listing.write_text("".join(lines), encoding="ascii")
    filters = ["-bsf:a", "aac_adtstoasc"] if transport else []
    ffmpeg(
        "-f",
        "concat",
        "-i",
        listing,
        "-map",
        "0:v:0",
        "-map",
        "0:a:0",
        "-c",
        "copy",
        *filters,
        "-strict",
        "-2",
        out,
    )
    actual = inspect_media(out)
    if actual[1] != codec or abs(actual[0] - sum(p[0] for p in probes)) > Decimal(
        "0.5"
    ):
        raise ValueError("合并结果校验失败")
    # Verify every frame before retiring the original parts.
    ffmpeg("-i", out, "-f", "null", "-")


def merge_short(dbpath, root, base, bv, pages, cfg):
    with closing(sqlite3.connect(dbpath, timeout=30)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute(
            "select * from parts where bvid=? order by page", (bv,)
        ).fetchall()
        if len(pages) < 2 or [(r["page"], r["cid"]) for r in rows] != [
            (p["page"], p["cid"]) for p in pages
        ]:
            return "分 P 尚未齐全"
        if any(r["error"] or not r["video"] or not r["xml"] for r in rows):
            return "等待分 P 补齐"
        paths = [Path(r["path"]) for r in rows]
        if (
            not base.resolve().is_relative_to(root)
            or base.is_symlink()
            or any(p.parent != base or p.is_symlink() for p in paths)
        ):
            raise ValueError("分 P 路径异常")
        probes = [inspect_media(p) for p in paths]
        elapsed = Decimal(0)
        segments = []
        for r, probe in zip(rows, probes):
            segments.append(
                dict(
                    cid=r["cid"],
                    page=r["page"],
                    title=r["part_title"],
                    offset=str(elapsed),
                )
            )
            elapsed += probe[0]
        if elapsed >= LIMIT:
            return "总时长达到 60 分钟，保留分 P"
        dest = (base.parent if cfg.layout == "flat" else base) / (
            base.name + paths[0].suffix
        )
        managed = [
            p.with_suffix(ext)
            for p in paths
            for ext in (p.suffix, ".xml", ".ass", ".jpg")
        ]
        if any(f.is_symlink() for f in managed):
            raise ValueError("配套文件路径异常")
        with tempfile.TemporaryDirectory(dir=base.parent, prefix=".merge-") as tmp:
            out = Path(tmp) / ("merged" + dest.suffix)
            xml = out.with_suffix(".xml")
            xml.write_bytes(
                xml_timeline(
                    [p.with_suffix(".xml").read_bytes() for p in paths], segments
                )
            )
            ass = cfg.ass or any(p.with_suffix(".ass").is_file() for p in paths)
            if ass:
                convert(xml, out.with_suffix(".ass"), cfg.merge_comments)
            cover = next(
                (
                    p.with_suffix(".jpg")
                    for p in paths
                    if p.with_suffix(".jpg").is_file()
                ),
                None,
            )
            if cover:
                shutil.copyfile(cover, out.with_suffix(".jpg"))
            concatenate(paths, probes, out)
            outputs = [out, xml]
            if ass:
                outputs.append(out.with_suffix(".ass"))
            if cover:
                outputs.append(out.with_suffix(".jpg"))
            if any(
                not f.stat().st_size
                or dest.with_suffix(f.suffix).exists()
                or dest.with_suffix(f.suffix).is_symlink()
                for f in outputs
            ):
                raise FileExistsError("合并输出为空或目标重名")
            moves = []
            try:
                db.execute("begin immediate")
                for f in outputs:
                    target = dest.with_suffix(f.suffix)
                    f.rename(target)
                    moves.append((f, target))
                for i, f in enumerate(managed):
                    if f.is_file():
                        target = Path(tmp) / f"original-{i}"
                        f.rename(target)
                        moves.append((f, target))
                db.execute("delete from parts where bvid=? and page<>1", (bv,))
                cur = db.execute(
                    """update parts set path=?,part_title='',segments=?,downloaded=?,refreshed=?,ass=?,cover=?
                    where bvid=? and page=1""",
                    (
                        str(dest),
                        json.dumps(segments, ensure_ascii=False),
                        max(r["downloaded"] for r in rows),
                        rows[0]["refreshed"],
                        int(ass),
                        int(bool(cover)),
                        bv,
                    ),
                )
                if cur.rowcount != 1:
                    raise ValueError("缺少 P01")
                db.commit()
            except Exception:
                for src, target in reversed(moves):
                    target.rename(src)
                raise
        if base != dest.parent and not any(base.iterdir()):
            base.rmdir()
        return f"已无损合并 {len(rows)} P · {elapsed:.2f} 秒"
