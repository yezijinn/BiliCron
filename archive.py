import re
import sqlite3
from contextlib import closing
from pathlib import Path
from shutil import move

BOARD_NAMES = {"ranking": "全站排行榜", "weekly": "每周必看", "popular": "综合热门"}
SOURCE_NAMES = {"favorite": "收藏", "like": "点赞", **BOARD_NAMES, "direct": "独立下载"}
PRIORITY = {key: i for i, key in enumerate(["sub", *SOURCE_NAMES, "series"])}


def winners(snapshots):
    picked = {}
    for source in BOARD_NAMES:
        for x in snapshots.get(source, []):
            picked.setdefault(x["bvid"], source)
    return picked


def move_plan(parts, parent, old=None, new=None):
    moves = {}
    for _, name in parts:
        path = Path(name)
        for ext in (path.suffix, ".xml", ".ass", ".jpg", ".png"):
            f = path.with_suffix(ext)
            dest = parent / (f.name.replace(old.name, new.name, 1) if old else f.name)
            if f.is_symlink() or dest.is_symlink() or (f.exists() and dest.exists()):
                raise FileExistsError(str(dest))
            if f.is_file():
                moves[f] = dest
    return moves


def transfer_single(parts, parent):
    for f, dest in move_plan(parts, parent).items():
        move(str(f), str(dest))


def flatten_singles(dbpath, root, flat=True):
    """Switch single-page archives between flat and nested layouts. P01 stays nested."""
    moves = {}
    updates = []
    cleanup = set()
    with closing(sqlite3.connect(dbpath, timeout=30)) as db:
        db.execute("begin immediate")
        for bv, folder in db.execute(
            "select bvid,folder from archives where source!='series'"
        ):
            base = Path(folder)
            if (
                base.is_symlink()
                or not base.resolve().is_relative_to(root)
                or not valid_base(base, bv)
            ):
                raise ValueError("归档路径异常")
            src, dst = (base, base.parent) if flat else (base.parent, base)
            parts = db.execute(
                "select rowid,path from parts where bvid=?", (bv,)
            ).fetchall()
            if not parts or not all(
                Path(f).parent == src
                and split_stamp(Path(f).stem)[0].startswith(split_stamp(base.name)[0])
                for _, f in parts
            ):
                continue
            moves.update(move_plan(parts, dst))
            updates.extend((str(dst / Path(f).name), rid) for rid, f in parts)
            if flat:
                cleanup.add(src)
        completed = []
        try:
            for f, dest in moves.items():
                dest.parent.mkdir(exist_ok=True, parents=True)
                f.rename(dest)
                completed.append((f, dest))
            db.executemany("update parts set path=? where rowid=?", updates)
            db.commit()
        except Exception:
            for f, dest in reversed(completed):
                dest.rename(f)
            raise
        for folder in cleanup:
            if folder.is_dir() and not any(folder.iterdir()):
                folder.rmdir()
    return len(updates)


def relocate(dbpath, root, bv, source, parent):
    """Keep the highest-priority assignment ever seen for a BV and all its parts."""
    with closing(sqlite3.connect(dbpath, timeout=20)) as db:
        db.execute("begin immediate")
        row = db.execute(
            "select source,folder from archives where bvid=?", (bv,)
        ).fetchone()
        parts = db.execute(
            "select rowid,path from parts where bvid=?", (bv,)
        ).fetchall()
        old = Path(row[1]) if row else Path(parts[0][1]).parent if parts else None
        if old and not old.resolve().is_relative_to(root):
            raise ValueError("无效的旧目录")
        if row and (row[0] == "series" or PRIORITY[row[0]] <= PRIORITY[source]):
            return old
        if old is None:
            return None
        flat = bool(parts) and all(
            Path(f).parent == old.parent
            and split_stamp(Path(f).stem)[0].startswith(split_stamp(old.name)[0])
            for _, f in parts
        )
        if (
            not valid_base(old, bv)
            or not flat
            and any(Path(path).parent != old for _, path in parts)
        ):
            raise ValueError("归档记录冲突")
        new = available_base(db, parent / old.name) if old.parent != parent else old
        if not new.resolve().is_relative_to(root):
            raise ValueError("无效的目标目录")
        if old != new:
            new.parent.mkdir(exist_ok=True, parents=True)
            if flat:
                for f, dest in move_plan(parts, new.parent, old, new).items():
                    move(str(f), str(dest))
            elif old.exists():
                if new.exists() or new.is_symlink():
                    raise FileExistsError(str(new))
                move(str(old), str(new))
                if new.name != old.name:
                    for _, name in parts:
                        src = new / Path(name).name
                        if src.stem.startswith(old.name):
                            for f, dest in move_plan(
                                [(0, str(src))], new, old, new
                            ).items():
                                move(str(f), str(dest))
            db.executemany(
                "update parts set path=? where rowid=?",
                [
                    (
                        str(
                            (new.parent if flat else new)
                            / Path(path).name.replace(old.name, new.name, 1)
                        ),
                        rid,
                    )
                    for rid, path in parts
                ],
            )
        db.execute(
            "insert or replace into archives values(?,?,?)", (bv, source, str(new))
        )
        db.commit()
        if (
            not row
            and old != new
            and old.parent != root
            and old.parent.name not in BOARD_NAMES.values()
        ):
            try:
                old.parent.rmdir()
            except OSError:
                pass
        return new


def migrate_names(dbpath, root):
    """Normalize managed paths only. Never overwrite unrelated files."""
    import re
    from shutil import copyfile

    with closing(sqlite3.connect(dbpath)) as db:
        for bv, folder in db.execute("select bvid,folder from archives").fetchall():
            old = Path(folder)
            if (
                not old.resolve().is_relative_to(root)
                or not valid_base(old, bv)
                or old.is_symlink()
            ):
                raise ValueError("归档路径异常")
            new = old.with_name(
                re.sub(r"^(\d{4})-(\d\d)-(\d\d)_", r"\1\2\3_", old.name)
            )
            rows = db.execute(
                "select rowid,path from parts where bvid=?", (bv,)
            ).fetchall()
            updates = []
            for rid, name in rows:
                p = Path(name)
                if p.parent not in (old, old.parent) or p.is_symlink():
                    raise ValueError("文件路径异常")
                dest = (new if p.parent == old else new.parent) / p.name.replace(
                    old.name, new.name, 1
                )
                updates.append((str(dest), rid))
            if old != new and old.is_dir():
                if new.exists() or new.is_symlink():
                    raise FileExistsError(str(new))
                old.rename(new)
            for (rid, name), (dest, _) in zip(rows, updates):
                p = Path(name)
                dest = Path(dest)
                for ext in (p.suffix, ".xml", ".ass", ".jpg", ".png"):
                    src = dest.parent / p.with_suffix(ext).name
                    target = dest.with_suffix(ext)
                    if src != target and src.exists():
                        if target.exists() or target.is_symlink():
                            raise FileExistsError(str(target))
                        src.rename(target)
            poster = new / "poster.jpg"
            if poster.is_file() and not poster.is_symlink() and updates:
                for dest, _ in updates:
                    jpg = Path(dest).with_suffix(".jpg")
                    if jpg.is_symlink():
                        raise ValueError("封面路径异常")
                    if not jpg.exists():
                        tmp = jpg.with_suffix(".jpg.tmp")
                        copyfile(poster, tmp)
                        tmp.replace(jpg)
                if all(Path(d).with_suffix(".jpg").stat().st_size for d, _ in updates):
                    poster.unlink()
            db.executemany("update parts set path=? where rowid=?", updates)
            db.execute("update archives set folder=? where bvid=?", (str(new), bv))
            db.commit()


def valid_base(path, bv):
    return path.name.endswith("_" + bv) or bool(split_stamp(path.name)[1])


def available_base(db, base):
    """Reserve names across layouts, even for an archive that has no files yet."""
    candidate = base
    title, date = split_stamp(base.name)
    n = 1
    while db.execute(
        "select 1 from archives where folder=?", (str(candidate),)
    ).fetchone() or any(
        f.exists() or f.is_symlink()
        for f in [
            candidate,
            *[
                Path(str(candidate) + ext)
                for ext in (".mkv", ".mp4", ".jpg", ".png", ".ass", ".xml")
            ],
        ]
    ):
        n += 1
        candidate = base.with_name(
            f"{title}_{n}_{date}"
            if not base.name.startswith(date + "_")
            and re.search(r"_\d{8}(?:_\d{4})?$", base.name)
            else f"{base.name}-{n}"
        )
    return candidate


def migrate_titles(dbpath, root, known):
    """Rename each managed BV as a unit, including existing XML, ASS and covers."""
    from media import clean

    with closing(sqlite3.connect(dbpath)) as db:
        for bv, folder in db.execute("select bvid,folder from archives").fetchall():
            old = Path(folder)
            if not old.resolve().is_relative_to(root) or old.is_symlink():
                raise ValueError("归档路径异常")
            match = re.fullmatch(r"(\d{8})_(.+)_" + re.escape(bv), old.name)
            if not match:
                continue
            stamp, fallback = match.groups()
            rows = db.execute(
                "select rowid,path,title,part_title,page from parts where bvid=?", (bv,)
            ).fetchall()
            title = (
                next((x[2] for x in rows if x[2]), None) or known.get(bv) or fallback
            )
            db.execute("begin immediate")
            new = available_base(db, old.with_name(f"{clean(title)}_{stamp}"))
            moves = {}
            updates = []
            for rid, name, _, part_title, page in rows:
                file = Path(name)
                if file.parent not in (old, old.parent) or file.is_symlink():
                    raise ValueError("文件路径异常")
                cut = re.search(r"(_cid\d+)$", file.stem)
                extra = cut.group(1) if cut else ""
                if file.stem.startswith(old.name):
                    stem = new.name[:-9] + extra + "_" + stamp
                else:
                    part_title = part_title or re.sub(
                        r"^P\d+_", "", file.stem.removesuffix(extra)
                    )
                    stem = f"{clean(part_title)}_P{page:02}{extra}_{stamp}"
                dest = (new if file.parent == old else new.parent) / (
                    stem + file.suffix
                )
                for ext in (file.suffix, ".xml", ".ass", ".jpg", ".png"):
                    src = file.with_suffix(ext)
                    dst = dest.with_suffix(ext)
                    if src.is_symlink() or dst.is_symlink():
                        raise ValueError("文件路径异常")
                    if src.is_file():
                        if dst.exists() or dst in moves.values():
                            raise FileExistsError(str(dst))
                        moves[src] = dst
                updates.append((str(dest), title, part_title, rid))
            completed = []
            try:
                for src, dst in moves.items():
                    dst.parent.mkdir(exist_ok=True, parents=True)
                    src.rename(dst)
                    completed.append((src, dst))
                db.executemany(
                    "update parts set path=?,title=?,part_title=? where rowid=?",
                    updates,
                )
                db.execute("update archives set folder=? where bvid=?", (str(new), bv))
                db.commit()
            except Exception:
                for src, dst in reversed(completed):
                    dst.rename(src)
                raise
            if old.is_dir() and not any(old.iterdir()):
                old.rmdir()


def split_stamp(name):
    if re.match(r"^[0-9]{5}(?:[0-9]{2,})?_.", name, re.S):
        stamp, _, title = name.partition("_")
        return title, stamp
    m = re.fullmatch(r"(.+)_(\d{8}(?:_\d{4})?)", name, re.S)
    return m.groups() if m else (name, "")


def migrate_time(dbpath, root, bv, ts):
    """Only move tracked files. Roll back the whole post on conflict."""
    from media import publication_prefix, stamp_media

    stamp = publication_prefix(ts)
    with closing(sqlite3.connect(dbpath, timeout=30)) as db:
        db.execute("begin immediate")
        row = db.execute(
            "select folder from archives where bvid=? and source!='series'", (bv,)
        ).fetchone()
        if not row:
            return
        old = Path(row[0])
        title, previous = split_stamp(old.name)
        if not previous or old.resolve() != old or not old.is_relative_to(root):
            raise ValueError("归档路径异常")
        if previous[:5] == stamp[:5] and len(previous) >= 7:
            stamp = previous
            new = old
        else:
            new = available_base(db, old.with_name(f"{stamp}_{title}"))
        moves = {}
        updates = []
        for rid, name in db.execute("select rowid,path from parts where bvid=?", (bv,)):
            movie = Path(name)
            if movie.parent not in (old, old.parent) or movie.resolve() != movie:
                raise ValueError("文件路径异常")
            stem, tail = split_stamp(movie.stem)
            if not tail:
                raise ValueError("无法识别日期")
            target = new.name if movie.stem == old.name else f"{stamp}_{stem}"
            dest = (new if movie.parent == old else new.parent) / (
                target + movie.suffix
            )
            updates.append((str(dest), rid))
            if dest == movie:
                continue
            for ext in (movie.suffix, ".xml", ".ass", ".jpg", ".png"):
                src = movie.with_suffix(ext)
                dst = dest.with_suffix(ext)
                if (
                    src.is_symlink()
                    or dst.is_symlink()
                    or dst.exists()
                    or dst in moves.values()
                ):
                    raise FileExistsError(str(dst))
                if src.is_file():
                    moves[src] = dst
        done = []
        try:
            for src, dst in moves.items():
                dst.parent.mkdir(exist_ok=True, parents=True)
                src.rename(dst)
                done.append((src, dst))
            db.executemany("update parts set path=? where rowid=?", updates)
            db.execute("update archives set folder=? where bvid=?", (str(new), bv))
            db.execute(
                "insert or replace into kv values(?,?)",
                ("published:" + bv, str(int(ts))),
            )
            db.commit()
        except Exception:
            for src, dst in reversed(done):
                dst.rename(src)
            raise
        if old != new and old.is_dir() and not any(old.iterdir()):
            old.rmdir()
        for path, _ in updates:
            stamp_media(Path(path), ts)
        return new


def number_files(data, root, dy, yt, preview=False):
    """Run while all three workers are idle. Match shared mounts by directory inode."""
    from collections import defaultdict
    from media import publication_prefix
    import secrets

    buckets = defaultdict(list)
    moves, updates = {}, []
    with closing(sqlite3.connect(data / "state.db", timeout=3)) as db:
        sources = [
            (
                "parts",
                root,
                """select distinct p.path,cast(k.value as integer),p.bvid,a.folder,p.page
            from parts p join archives a on a.bvid=p.bvid join kv k on k.key='published:'||p.bvid
            where a.source!='series'""",
            )
        ]
        for alias, (path, base), table in (("dy", dy, "videos"), ("yt", yt, "entries")):
            if not path.is_file() or not base.is_dir():
                continue
            db.execute(f"attach database ? as {alias}", (str(path),))
            if db.execute(
                f"select 1 from {alias}.sqlite_master where name='managed'"
            ).fetchone():
                sources.append(
                    (
                        alias + "." + table,
                        base,
                        f"select path,ts,id,null,0 from {alias}.managed where status='完成'",
                    )
                )
        db.execute("begin immediate")
        for table, base, query in sources:
            for name, ts, key, folder, page in db.execute(query):
                p = Path(name)
                match = re.fullmatch(r"[0-9]{5}(?:[0-9]{2,})?_(.+)", p.stem, re.S)
                if (
                    not match
                    or not ts
                    or p.suffix not in (".mkv", ".mp4")
                    or not p.parent.is_dir()
                    or (
                        not p.is_file()
                        and not any(
                            p.with_suffix(ext).is_file()
                            for ext in (".xml", ".jpg", ".ass")
                        )
                    )
                ):
                    continue
                if p.resolve() != p or not p.is_relative_to(base):
                    raise ValueError("编号路径异常")
                st = p.parent.stat()
                day = publication_prefix(ts)[:5]
                buckets[st.st_dev, st.st_ino, day].append(
                    (ts, str(key), page, p, table, folder, match[1])
                )
        claimed = set()
        for (_, _, day), rows in buckets.items():
            for n, (_, key, page, p, table, folder, title) in enumerate(
                sorted(rows, key=lambda r: (not r[3].is_file(), r)), 1
            ):
                dst = p.with_name(f"{day}{n:02d}_{title}{p.suffix}")
                if p == dst:
                    continue
                if (
                    folder
                    and Path(folder).name == p.stem
                    and p.parent == Path(folder).parent
                ):
                    updates.append(
                        (
                            "update archives set folder=? where bvid=?",
                            (str(dst.with_suffix("")), key),
                        )
                    )
                updates.append(
                    (f"update {table} set path=? where path=?", (str(dst), str(p)))
                )
                if not folder:
                    updates.append(
                        (
                            f"update {table[:2]}.managed set path=? where path=? and status='完成'",
                            (str(dst), str(p)),
                        )
                    )
                for ext in (
                    p.suffix,
                    ".xml",
                    ".ass",
                    ".jpg",
                    ".png",
                    ".srt",
                    ".vtt",
                    ".m4a",
                    ".flac",
                ):
                    src = p.with_suffix(ext)
                    target = dst.with_suffix(ext)
                    if src.is_symlink() or target.is_symlink():
                        raise ValueError("编号路径包含链接")
                    if not src.is_file():
                        if target.exists():
                            raise FileExistsError("目标已有同名附件")
                        continue
                    if target in claimed or src in moves:
                        raise FileExistsError("重复路径")
                    claimed.add(target)
                    moves[src] = target
        for dst in claimed:
            if dst.exists() and dst not in moves:
                raise FileExistsError("已有未登记的同名文件")
        if preview or not moves:
            return len(moves)
        staged = {}
        done = {}
        try:
            for src in moves:
                tmp = src.with_name(".bilicron-order-" + secrets.token_hex(16))
                src.rename(tmp)
                staged[src] = tmp
            for src, dst in moves.items():
                if dst.exists() or dst.is_symlink():
                    raise FileExistsError("编号冲突")
                staged[src].rename(dst)
                done[src] = dst
            for sql, args in updates:
                db.execute(sql, args)
            db.commit()
        except BaseException:
            for src, dst in done.items():
                dst.rename(staged[src])
            for src, tmp in staged.items():
                tmp.rename(src)
            raise
        return len(moves)
