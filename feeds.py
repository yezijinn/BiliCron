"""Read account activity and resolve user-supplied public video references."""

import re
from urllib.parse import urlsplit

import httpx
from bilibili_api import aid2bvid, favorite_list
from bilibili_api.utils.network import Api

BV = re.compile(r"(?i:bv)1[0-9A-Za-z]{9}")
SHORT = {"b23.tv", "www.b23.tv", "bili2233.cn"}
HOSTS = {"bilibili.com", "www.bilibili.com", "m.bilibili.com"}


def video_id(token):
    if BV.fullmatch(token):
        return "BV" + token[2:]
    if re.fullmatch(r"av[1-9][0-9]{0,15}", token, re.I) and int(token[2:]) < 2**51:
        return aid2bvid(int(token[2:]))
    raise ValueError("无效 BV 或 av 号")


async def parse_video(text):
    text = text.strip()
    links = re.findall(r'https?://[^\s<>"【】]+', text, re.I)
    if len(links) > 1:
        raise ValueError("每次只提交一个链接")
    if not links and not re.match(
        r"^(?:www\.|m\.)?(?:bilibili\.com|b23\.tv|bili2233\.cn)/", text, re.I
    ):
        return video_id(text)
    url = links[0] if links else "https://" + text
    for _ in range(3):
        u = urlsplit(url.rstrip("。，！、）】)"))
        host = u.netloc.lower()
        if u.scheme not in ("https", "http"):
            break
        if host in HOSTS:
            m = re.fullmatch(r"/(?:video|festival/[^/]+/video)/([^/]+)/?", u.path)
            if m:
                return video_id(m[1])
            break
        if host not in SHORT or not re.fullmatch(r"/[A-Za-z0-9_-]{1,64}/?", u.path):
            break
        # No credentials or redirects to arbitrary hosts, including on b23.tv.
        async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
            async with client.stream("GET", "https://" + host + u.path) as res:
                if not res.is_redirect:
                    break
                url = res.headers["location"]
    raise ValueError("请粘贴一个 B 站普通视频播放链接或 BV 号")


def valid_video(item):
    return BV.fullmatch(item.get("bvid") or "") and not (
        item.get("ogv") or item.get("redirect_url") or item.get("state", 0) < 0
    )


async def likes(uid, c, pause):
    await pause()
    data = (
        await Api(
            url="https://api.bilibili.com/x/space/like/video",
            method="GET",
            credential=c,
        )
        .update_params(vmid=uid)
        .result
    )
    rows = data["list"] if isinstance(data, dict) else data
    if not isinstance(rows, list):
        raise ValueError("点赞列表不可用")
    return list(dict.fromkeys(r["bvid"] for r in rows if valid_video(r)))


async def favorites(uid, c, pause, since=None):
    await pause()
    folders = await favorite_list.get_video_favorite_list(uid, credential=c)
    items = {}
    for f in folders.get("list") or []:
        if not f.get("media_count"):
            continue
        page = 1
        while True:
            await pause()
            data = await favorite_list.get_video_favorite_list_content(
                f["id"], page=page, credential=c
            )
            rows = data.get("medias") or []
            for r in rows:
                if r.get("type") == 2 and valid_video(r) and not (r.get("attr", 0) & 1):
                    bv = r["bvid"]
                    items[bv] = max(items.get(bv, 0), int(r["fav_time"]))
            if not data.get("has_more") or not rows:
                break
            # MTIME is newest first. Keep paging through ties at the cutoff.
            if (
                since is None
                and len(items) >= 10
                and rows[-1]["fav_time"] < sorted(items.values(), reverse=True)[9]
            ):
                break
            if since is not None and rows[-1]["fav_time"] < since:
                break
            page += 1
            if page > 1 + int(f["media_count"]):
                raise ValueError("收藏分页异常")
    return dict(sorted(items.items(), key=lambda x: -x[1]))


def advance(source, old, items):
    """Retain failed work, but never drain older history on later polls."""
    pending = old.get("pending", [])
    if source == "favorite":
        stamp = old.get("stamp", 0)
        added = [
            bv
            for bv, t in items.items()
            if t > stamp or (t == stamp and bv not in old.get("edge", []))
        ]
        latest = max([stamp, *items.values()])
        edge = [bv for bv, t in items.items() if t == latest]
        if latest == stamp:
            edge = list(dict.fromkeys(edge + old.get("edge", [])))
        state = dict(stamp=latest, edge=edge)
    else:
        previous = set(old.get("window", []))
        added = []
        for bv in items:
            if bv in previous:
                break
            if bv not in old.get("seen", []):
                added.append(bv)
        state = dict(
            window=items, seen=list(dict.fromkeys(items + old.get("seen", [])))[:200]
        )
    if not old:
        added = added[:10]
    return dict(**state, pending=list(dict.fromkeys(pending + added)))
