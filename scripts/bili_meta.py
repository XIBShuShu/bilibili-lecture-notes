#!/usr/bin/env python3
"""Resolve Bilibili links and probe official metadata / subtitle lists.

This script talks only to official endpoints. It does not log in, store
cookies, or try to bypass HTTP 412. When a page or API is blocked, it
reports that clearly and keeps whatever can still be read from redirects
or other official interfaces that remain available.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
REFERER = "https://www.bilibili.com"
BV_RE = re.compile(r"(BV[0-9A-Za-z]{10})")
AV_RE = re.compile(r"(?:av|AV)(\d+)")
HTTP_TIMEOUT = 20

VIEW_API = "https://api.bilibili.com/x/web-interface/view"
PAGELIST_API = "https://api.bilibili.com/x/player/pagelist"
PLAYER_V2_API = "https://api.bilibili.com/x/player/v2"
SEARCH_API = "https://api.bilibili.com/x/web-interface/search/all/v2"
CARD_API = "https://api.bilibili.com/x/web-interface/card"


class BiliError(Exception):
    """User-facing error with a clear message."""


@dataclass
class HttpResult:
    url: str
    status: int | None
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)
    error: str | None = None
    redirects: list[dict[str, Any]] = field(default_factory=list)

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    def json(self) -> Any:
        return json.loads(self.text)

    def is_blocked(self) -> bool:
        if self.status == 412:
            return True
        if self.status == 200:
            try:
                payload = self.json()
            except (json.JSONDecodeError, UnicodeError):
                return False
            if isinstance(payload, dict) and payload.get("code") in (-412, 412):
                return True
        return False


def format_hms(seconds: int | float | None) -> str:
    if seconds is None:
        return "?"
    total = int(round(float(seconds)))
    sign = "-" if total < 0 else ""
    total = abs(total)
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{sign}{h}:{m:02d}:{s:02d}"
    return f"{sign}{m}:{s:02d}"


def extract_bvid(text: str | None) -> str | None:
    if not text:
        return None
    match = BV_RE.search(text)
    return match.group(1) if match else None


# Short-link redirects often append tracking query params (buvid, share
# session, etc.). Keep them out of printed / saved reports.
_KEEP_QUERY = {"p"}


def sanitize_url(url: str | None) -> str | None:
    if not url:
        return url
    parsed = urllib.parse.urlparse(url)
    query = urllib.parse.parse_qs(parsed.query)
    kept = {k: v for k, v in query.items() if k in _KEEP_QUERY}
    # If the path already has the BV number, drop the rest of the query.
    new_query = urllib.parse.urlencode(kept, doseq=True)
    return urllib.parse.urlunparse(parsed._replace(query=new_query, fragment=""))


def _request(
    url: str,
    *,
    method: str = "GET",
    follow: bool = True,
    max_redirects: int = 10,
) -> HttpResult:
    class _CaptureRedirects(urllib.request.HTTPRedirectHandler):
        def __init__(self) -> None:
            super().__init__()
            self.chain: list[dict[str, Any]] = []

        def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
            location = headers.get("Location")
            self.chain.append(
                {
                    "status": code,
                    "from": req.full_url,
                    "to": urllib.parse.urljoin(req.full_url, location or newurl),
                }
            )
            if not follow:
                return None
            if len(self.chain) > max_redirects:
                return None
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json,text/html;q=0.9,*/*;q=0.8",
        "Referer": REFERER,
    }
    request = urllib.request.Request(url, headers=headers, method=method)
    interceptor = _CaptureRedirects()
    opener = urllib.request.build_opener(interceptor)
    try:
        with opener.open(request, timeout=HTTP_TIMEOUT) as resp:
            return HttpResult(
                url=resp.geturl(),
                status=getattr(resp, "status", resp.getcode()),
                body=resp.read(),
                headers={k: v for k, v in resp.headers.items()},
                redirects=interceptor.chain,
            )
    except urllib.error.HTTPError as exc:
        body = b""
        try:
            body = exc.read() or b""
        except Exception:
            body = b""
        location = exc.headers.get("Location") if exc.headers else None
        redirects = list(interceptor.chain)
        if location and not any(item.get("to") == urllib.parse.urljoin(url, location) for item in redirects):
            redirects.append(
                {
                    "status": exc.code,
                    "from": url,
                    "to": urllib.parse.urljoin(url, location),
                }
            )
        return HttpResult(
            url=exc.geturl() if hasattr(exc, "geturl") else url,
            status=exc.code,
            body=body,
            headers={k: v for k, v in (exc.headers.items() if exc.headers else [])},
            error=f"HTTP {exc.code}",
            redirects=redirects,
        )
    except urllib.error.URLError as exc:
        return HttpResult(url=url, status=None, error=f"网络错误: {exc.reason}")
    except TimeoutError:
        return HttpResult(url=url, status=None, error="请求超时")


def blocked_message(where: str, result: HttpResult) -> str:
    status = result.status if result.status is not None else "?"
    extra = ""
    try:
        payload = result.json()
        if isinstance(payload, dict) and payload.get("message"):
            extra = f"（{payload.get('code')}: {payload['message']}）"
    except (json.JSONDecodeError, UnicodeError):
        extra = ""
    return (
        f"{where} 返回 HTTP {status}{extra}。官方页面和部分接口在云端 IP 上"
        "经常会被拦（HTTP 412 / request was banned）。本脚本不会尝试绕过；"
        "请在能打开该视频的环境里重试，或改用下方已成功的接口结果。"
    )


def resolve_input(raw: str) -> dict[str, Any]:
    text = raw.strip()
    info: dict[str, Any] = {
        "input": text,
        "bvid": None,
        "avid": None,
        "page": None,
        "up_id": None,
        "resolved_url": None,
        "redirects": [],
        "warnings": [],
    }

    if not re.search(r"^https?://", text, re.I):
        bvid = extract_bvid(text)
        if bvid:
            info["bvid"] = bvid
            return info
        avid = AV_RE.fullmatch(text)
        if avid:
            info["avid"] = int(avid.group(1))
            return info
        raise BiliError(f"无法识别的输入（需要 BV 号、av 号或视频链接）: {text}")

    parsed = urllib.parse.urlparse(text)
    query = urllib.parse.parse_qs(parsed.query)
    if "p" in query:
        try:
            info["page"] = int(query["p"][0])
        except ValueError:
            pass
    if "up_id" in query:
        try:
            info["up_id"] = int(query["up_id"][0])
        except ValueError:
            pass
    info["bvid"] = extract_bvid(text)

    # Follow short links (and any other official URL) just far enough to
    # read the BV number from a redirect. The final www page may be 412.
    result = _request(text, follow=True)
    info["redirects"] = [
        {
            "status": item.get("status"),
            "from": sanitize_url(item.get("from")),
            "to": sanitize_url(item.get("to")),
        }
        for item in result.redirects
    ]
    info["resolved_url"] = sanitize_url(result.url)
    if result.status == 412:
        info["warnings"].append(blocked_message("视频页面", result))

    candidates = [text, result.url]
    candidates.extend(item.get("to", "") for item in result.redirects)
    if result.body:
        candidates.append(result.text)
    for item in candidates:
        if not info["bvid"]:
            info["bvid"] = extract_bvid(item)
        parsed_item = urllib.parse.urlparse(item)
        q = urllib.parse.parse_qs(parsed_item.query)
        if info["page"] is None and "p" in q:
            try:
                info["page"] = int(q["p"][0])
            except ValueError:
                pass
        if info["up_id"] is None and "up_id" in q:
            try:
                info["up_id"] = int(q["up_id"][0])
            except ValueError:
                pass

    if not info["bvid"] and not info["avid"]:
        if result.is_blocked() or result.status == 412:
            raise BiliError(
                blocked_message("该链接", result)
                + " 同时未能从重定向里解析出 BV 号。"
            )
        if result.error:
            raise BiliError(f"解析链接失败: {result.error}")
        raise BiliError("已请求该链接，但没有解析到 BV 号。")
    return info


def _api_json(url: str, label: str) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    meta = {
        "ok": False,
        "status": None,
        "code": None,
        "message": None,
        "blocked": False,
        "error": None,
        "url": url,
        "label": label,
    }
    result = _request(url)
    meta["status"] = result.status
    if result.error and result.status is None:
        meta["error"] = result.error
        return None, meta
    if result.is_blocked() or result.status == 412:
        meta["blocked"] = True
        meta["error"] = blocked_message(label, result)
        try:
            payload = result.json()
            if isinstance(payload, dict):
                meta["code"] = payload.get("code")
                meta["message"] = payload.get("message")
        except (json.JSONDecodeError, UnicodeError):
            pass
        return None, meta
    try:
        payload = result.json()
    except (json.JSONDecodeError, UnicodeError) as exc:
        meta["error"] = f"{label} 返回了无法解析的内容（HTTP {result.status}）: {exc}"
        return None, meta
    if not isinstance(payload, dict):
        meta["error"] = f"{label} 返回了非对象 JSON（HTTP {result.status}）"
        return None, meta
    meta["code"] = payload.get("code")
    meta["message"] = payload.get("message")
    if payload.get("code") not in (0, None) and "data" not in payload:
        meta["error"] = f"{label} 返回 code={payload.get('code')} {payload.get('message')}"
        return None, meta
    if payload.get("code") not in (0, None):
        meta["error"] = f"{label} 返回 code={payload.get('code')} {payload.get('message')}"
        return None, meta
    data = payload.get("data")
    if data is None:
        meta["error"] = f"{label} 没有 data 字段"
        return None, meta
    meta["ok"] = True
    if isinstance(data, dict):
        return data, meta
    return {"_list": data}, meta


def fetch_view(bvid: str | None, avid: int | None) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    query = {"bvid": bvid} if bvid else {"aid": avid}
    url = VIEW_API + "?" + urllib.parse.urlencode({k: v for k, v in query.items() if v})
    return _api_json(url, "web-interface/view")


def fetch_pagelist(bvid: str | None, avid: int | None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    query = {"bvid": bvid} if bvid else {"aid": avid}
    url = PAGELIST_API + "?" + urllib.parse.urlencode({k: v for k, v in query.items() if v})
    data, meta = _api_json(url, "player/pagelist")
    if not data:
        return [], meta
    pages = data.get("_list") if "_list" in data else data.get("data") or []
    if isinstance(data, dict) and "_list" not in data and "cid" in data:
        pages = [data]
    if not isinstance(pages, list):
        meta["ok"] = False
        meta["error"] = "player/pagelist 返回了非列表"
        return [], meta
    return pages, meta


def fetch_player_v2(bvid: str | None, cid: int) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    query: dict[str, Any] = {"cid": cid}
    if bvid:
        query["bvid"] = bvid
    url = PLAYER_V2_API + "?" + urllib.parse.urlencode(query)
    return _api_json(url, "player/v2")


def fetch_search(bvid: str) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    url = SEARCH_API + "?" + urllib.parse.urlencode({"keyword": bvid})
    data, meta = _api_json(url, "search/all/v2")
    if not data:
        return None, meta
    results = data.get("result") or []
    for block in results:
        if (block.get("result_type") or block.get("type")) != "video":
            continue
        for item in block.get("data") or []:
            if item.get("bvid") == bvid:
                return item, meta
        if block.get("data"):
            return block["data"][0], meta
    meta["ok"] = False
    meta["error"] = "搜索接口未返回该 BV 的视频条目"
    return None, meta


def fetch_card(mid: int) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    url = CARD_API + "?" + urllib.parse.urlencode({"mid": mid})
    data, meta = _api_json(url, "web-interface/card")
    if not data:
        return None, meta
    card = data.get("card") if isinstance(data, dict) else None
    return card if isinstance(card, dict) else None, meta


def classify_subtitles(player: dict[str, Any] | None, player_meta: dict[str, Any]) -> dict[str, Any]:
    info: dict[str, Any] = {
        "status": "unknown",
        "status_label": "未能判断字幕状态",
        "need_login_subtitle": None,
        "login_mid": None,
        "allow_submit": None,
        "items": [],
        "note": None,
    }
    if not player:
        if player_meta.get("blocked"):
            info["status"] = "blocked"
            info["status_label"] = "player/v2 被拦截，无法判断是未发布还是登录墙"
            info["note"] = player_meta.get("error")
        else:
            info["status"] = "unknown"
            info["status_label"] = "未能查询到字幕列表"
            info["note"] = player_meta.get("error")
        return info

    sub = player.get("subtitle") or {}
    items = sub.get("subtitles") or []
    cleaned = []
    for item in items:
        cleaned.append(
            {
                "id": item.get("id"),
                "lan": item.get("lan"),
                "lan_doc": item.get("lan_doc") or item.get("lan_doc_brief"),
                "is_lock": item.get("is_lock"),
                "subtitle_url": item.get("subtitle_url") or item.get("url"),
                "type": item.get("type"),
                "ai_type": item.get("ai_type"),
                "ai_status": item.get("ai_status"),
            }
        )
    info["items"] = cleaned
    info["need_login_subtitle"] = bool(player.get("need_login_subtitle"))
    info["login_mid"] = player.get("login_mid")
    info["allow_submit"] = sub.get("allow_submit")

    if cleaned:
        info["status"] = "published"
        kinds = "、".join(
            filter(
                None,
                ((item.get("lan_doc") or item.get("lan") or "字幕") for item in cleaned),
            )
        )
        info["status_label"] = f"已发布 {len(cleaned)} 条字幕（{kinds}）"
        return info

    # Empty list: distinguish "none published" from a login wall.
    if info["need_login_subtitle"] and not info["login_mid"]:
        info["status"] = "login_required"
        info["status_label"] = "字幕列表为空，且 need_login_subtitle=true（当前未登录，可能是登录墙）"
        info["note"] = (
            "player/v2 在未登录时返回了 need_login_subtitle。这不一定表示一定有字幕，"
            "但也不能据此断定「未发布」。请在已登录且能打开该视频的环境里再查一次。"
        )
        return info

    info["status"] = "none"
    info["status_label"] = "未发布字幕（不是登录墙）"
    info["note"] = (
        "player/v2 返回的 subtitle.subtitles 为空，且 need_login_subtitle="
        f"{str(info['need_login_subtitle']).lower()}。"
        "这表示该分 P 目前没有人工字幕或平台 AI 字幕，而不是被登录挡住。"
        "不要把弹幕当成字幕。"
    )
    return info


def parse_search_duration(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip()
    if text.isdigit():
        return int(text)
    parts = text.split(":")
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return None
    total = 0
    for num in nums:
        total = total * 60 + num
    return total


def strip_em_tags(text: str | None) -> str | None:
    if not text:
        return text
    return re.sub(r"</?em[^>]*>", "", text)


def collect_metadata(args: argparse.Namespace) -> dict[str, Any]:
    resolved = resolve_input(args.target)
    bvid = resolved["bvid"]
    avid = resolved["avid"]
    warnings: list[str] = list(resolved["warnings"])
    sources: dict[str, Any] = {
        "resolve": {
            "input": resolved["input"],
            "resolved_url": resolved["resolved_url"],
            "redirects": resolved["redirects"],
        }
    }

    view, view_meta = fetch_view(bvid, avid)
    sources["view"] = view_meta
    if view_meta.get("blocked"):
        warnings.append(view_meta["error"])
    elif view_meta.get("error"):
        warnings.append(view_meta["error"])

    pages, page_meta = fetch_pagelist(bvid, avid)
    sources["pagelist"] = page_meta
    if page_meta.get("blocked"):
        warnings.append(page_meta["error"])
    elif page_meta.get("error"):
        warnings.append(page_meta["error"])

    title = None
    owner_name = None
    owner_mid = resolved.get("up_id")
    aid = None
    desc = None
    duration = None
    field_source: dict[str, str] = {}

    if view:
        title = view.get("title") or title
        if title:
            field_source["title"] = "web-interface/view"
        owner = view.get("owner") or {}
        owner_name = owner.get("name") or owner_name
        owner_mid = owner.get("mid") or owner_mid
        if owner_name:
            field_source["owner"] = "web-interface/view"
        aid = view.get("aid") or aid
        desc = view.get("desc")
        duration = view.get("duration")
        if duration is not None:
            field_source["duration"] = "web-interface/view"
        if not bvid:
            bvid = view.get("bvid")
        view_pages = view.get("pages") or []
        if view_pages and not pages:
            pages = view_pages
        elif view_pages and pages:
            # Prefer pagelist for cid/duration, but fill missing part titles.
            by_cid = {p.get("cid"): p for p in view_pages}
            merged = []
            for page in pages:
                extra = by_cid.get(page.get("cid"), {})
                item = dict(page)
                if not item.get("part"):
                    item["part"] = extra.get("part")
                merged.append(item)
            pages = merged

    if duration is None and pages:
        if len(pages) == 1 and pages[0].get("duration") is not None:
            duration = pages[0].get("duration")
            field_source["duration"] = "player/pagelist"
        else:
            total = sum((p.get("duration") or 0) for p in pages)
            if total:
                duration = total
                field_source["duration"] = "player/pagelist（各 P 合计）"

    if (not title or not owner_name or duration is None) and bvid:
        search_item, search_meta = fetch_search(bvid)
        sources["search"] = search_meta
        if search_item:
            if not title:
                title = strip_em_tags(search_item.get("title"))
                if title:
                    field_source["title"] = "search/all/v2（因 view 不可用）"
            if not owner_name:
                owner_name = search_item.get("author")
                if owner_name:
                    field_source["owner"] = "search/all/v2（因 view 不可用）"
            if owner_mid is None:
                owner_mid = search_item.get("mid")
            if aid is None:
                owner_aid = search_item.get("aid")
                try:
                    aid = int(owner_aid) if owner_aid is not None else None
                except (TypeError, ValueError):
                    aid = aid
            if duration is None:
                duration = parse_search_duration(search_item.get("duration"))
                if duration is not None:
                    field_source["duration"] = "search/all/v2（因 view 不可用）"
        elif search_meta.get("blocked") or search_meta.get("error"):
            warnings.append(search_meta.get("error") or "搜索接口不可用")
    else:
        sources["search"] = {"ok": False, "skipped": True, "message": "view 已提供标题与 UP 主，未使用搜索回退"}

    if owner_name is None and owner_mid:
        card, card_meta = fetch_card(int(owner_mid))
        sources["card"] = card_meta
        if card and card.get("name"):
            owner_name = card.get("name")
            field_source["owner"] = "web-interface/card"
    elif "card" not in sources:
        sources["card"] = {"ok": False, "skipped": True}

    clean_pages = []
    for index, page in enumerate(pages or [], start=1):
        cid = page.get("cid")
        try:
            cid = int(cid) if cid is not None else None
        except (TypeError, ValueError):
            cid = None
        page_no = page.get("page") or index
        part_duration = page.get("duration")
        clean_pages.append(
            {
                "page": page_no,
                "cid": cid,
                "part": page.get("part") or page.get("part_title") or "",
                "duration": part_duration,
                "duration_hms": format_hms(part_duration) if part_duration is not None else None,
            }
        )
    if duration is None and len(clean_pages) == 1 and clean_pages[0]["duration"] is not None:
        duration = clean_pages[0]["duration"]
        field_source.setdefault("duration", "player/pagelist")
    elif duration is None and clean_pages:
        total = sum(p["duration"] or 0 for p in clean_pages)
        if total:
            duration = total
            field_source.setdefault("duration", "player/pagelist（各 P 合计）")

    if not title and len(clean_pages) == 1 and clean_pages[0]["part"]:
        title = clean_pages[0]["part"]
        field_source.setdefault("title", "player/pagelist.part（分 P 标题，未必等于稿件标题）")

    # Choose which page to probe for subtitles.
    selected_page = None
    if args.cid is not None:
        selected_page = next((p for p in clean_pages if p["cid"] == args.cid), None)
        if selected_page is None:
            selected_page = {"page": None, "cid": args.cid, "part": "", "duration": None, "duration_hms": None}
            warnings.append(f"指定的 cid={args.cid} 不在 pagelist 中，仍会直接查询 player/v2。")
    elif args.page is not None:
        selected_page = next((p for p in clean_pages if p["page"] == args.page), None)
        if selected_page is None:
            raise BiliError(f"没有第 {args.page} P。")
    elif resolved.get("page"):
        selected_page = next((p for p in clean_pages if p["page"] == resolved["page"]), None)
        if selected_page is None and clean_pages:
            warnings.append(f"链接中的 p={resolved['page']} 超出分 P 列表，改用第一 P。")
            selected_page = clean_pages[0]
    elif clean_pages:
        selected_page = clean_pages[0]

    subtitle_probes: list[dict[str, Any]] = []
    pages_to_probe: list[dict[str, Any]] = []
    if args.all_pages:
        pages_to_probe = [p for p in clean_pages if p.get("cid")]
        if selected_page and selected_page.get("cid") and selected_page not in pages_to_probe:
            pages_to_probe.insert(0, selected_page)
    elif selected_page and selected_page.get("cid"):
        pages_to_probe = [selected_page]
    elif args.cid is not None:
        pages_to_probe = [selected_page] if selected_page else []

    if not pages_to_probe:
        warnings.append("没有可用的 cid，无法查询 player/v2 字幕列表。")

    primary_subtitles = None
    for page in pages_to_probe:
        player, player_meta = fetch_player_v2(bvid, int(page["cid"]))
        sources.setdefault("player_v2", [])
        if isinstance(sources["player_v2"], list):
            sources["player_v2"].append({"cid": page["cid"], **player_meta})
        if player and aid is None:
            aid = player.get("aid")
        if player and not bvid:
            bvid = player.get("bvid")
        sub = classify_subtitles(player, player_meta)
        probe = {"page": page, "subtitles": sub, "player_ok": bool(player)}
        subtitle_probes.append(probe)
        if primary_subtitles is None:
            primary_subtitles = sub
        if player_meta.get("blocked"):
            warnings.append(player_meta["error"])
        elif player_meta.get("error"):
            warnings.append(player_meta["error"])

    if primary_subtitles is None:
        primary_subtitles = classify_subtitles(None, {"error": "未查询 player/v2"})

    return {
        "bvid": bvid,
        "aid": aid,
        "title": title,
        "owner": {"mid": owner_mid, "name": owner_name},
        "duration": duration,
        "duration_hms": format_hms(duration) if duration is not None else None,
        "description": desc,
        "pages": clean_pages,
        "selected_page": selected_page,
        "subtitles": primary_subtitles,
        "subtitle_probes": subtitle_probes,
        "field_source": field_source,
        "sources": sources,
        "warnings": warnings,
    }


def render_text(meta: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append(f"BV 号: {meta.get('bvid') or '（未知）'}")
    if meta.get("aid"):
        lines.append(f"AV 号: av{meta['aid']}")
    lines.append(f"标题: {meta.get('title') or '（未能获取）'}")
    owner = meta.get("owner") or {}
    owner_bits = owner.get("name") or "（未能获取）"
    if owner.get("mid"):
        owner_bits += f"  (mid: {owner['mid']})"
    lines.append(f"UP 主: {owner_bits}")
    if meta.get("duration_hms"):
        lines.append(f"时长: {meta['duration_hms']}（{meta.get('duration')} 秒）")
    else:
        lines.append("时长: （未能获取）")

    pages = meta.get("pages") or []
    if pages:
        lines.append(f"分 P: 共 {len(pages)} P")
        for page in pages:
            mark = ""
            selected = meta.get("selected_page") or {}
            if selected.get("cid") and page.get("cid") == selected.get("cid"):
                mark = "  ← 本次字幕探测"
            part = page.get("part") or ""
            dur = page.get("duration_hms") or "?"
            lines.append(f"  P{page.get('page')}  cid={page.get('cid')}  {dur}  {part}{mark}")
    else:
        lines.append("分 P: （未能获取）")

    lines.append("")
    lines.append("字幕:")
    sub = meta.get("subtitles") or {}
    lines.append(f"  状态: {sub.get('status_label')}")
    lines.append(f"  status: {sub.get('status')}")
    if sub.get("need_login_subtitle") is not None:
        lines.append(f"  need_login_subtitle: {sub.get('need_login_subtitle')}")
    if sub.get("login_mid") is not None:
        lines.append(f"  login_mid: {sub.get('login_mid')}")
    items = sub.get("items") or []
    if items:
        lines.append("  列表:")
        for item in items:
            url = item.get("subtitle_url") or ""
            lines.append(
                f"    - {item.get('lan_doc') or item.get('lan')}: {url}"
            )
    else:
        lines.append("  列表: （空）")
    if sub.get("note"):
        lines.append(f"  说明: {sub['note']}")

    probes = meta.get("subtitle_probes") or []
    if len(probes) > 1:
        lines.append("")
        lines.append("各 P 字幕:")
        for probe in probes:
            page = probe.get("page") or {}
            s = probe.get("subtitles") or {}
            lines.append(
                f"  P{page.get('page')} cid={page.get('cid')}: {s.get('status_label')}"
            )

    field_source = meta.get("field_source") or {}
    if field_source:
        lines.append("")
        lines.append("字段来源:")
        for key, value in field_source.items():
            lines.append(f"  {key}: {value}")

    warnings = meta.get("warnings") or []
    if warnings:
        lines.append("")
        lines.append("提示:")
        for warning in warnings:
            lines.append(f"  - {warning}")

    sources = meta.get("sources") or {}
    lines.append("")
    lines.append("接口情况:")

    def describe(name: str, entry: Any) -> str:
        if not isinstance(entry, dict):
            return f"  {name}: {entry}"
        if entry.get("skipped"):
            return f"  {name}: 已跳过（{entry.get('message') or '不需要'}）"
        if entry.get("blocked"):
            return f"  {name}: 被拦（HTTP {entry.get('status')}）"
        if entry.get("ok"):
            return f"  {name}: 成功（HTTP {entry.get('status')}）"
        if entry.get("error"):
            return f"  {name}: 失败（{entry['error']}）"
        return f"  {name}: HTTP {entry.get('status')}"

    if "view" in sources:
        lines.append(describe("web-interface/view", sources["view"]))
    if "pagelist" in sources:
        lines.append(describe("player/pagelist", sources["pagelist"]))
    player = sources.get("player_v2")
    if isinstance(player, list):
        for item in player:
            lines.append(describe(f"player/v2 cid={item.get('cid')}", item))
    if "search" in sources:
        lines.append(describe("search/all/v2", sources["search"]))
    if "card" in sources:
        lines.append(describe("web-interface/card", sources["card"]))
    resolve = sources.get("resolve") or {}
    redirects = resolve.get("redirects") or []
    if redirects:
        hops = " -> ".join(
            [resolve.get("input") or ""] + [item.get("to") or "" for item in redirects]
        )
        lines.append(f"  重定向: {hops}")
    return "\n".join(lines) + "\n"


def json_ready(meta: dict[str, Any]) -> dict[str, Any]:
    # Drop bulky raw payloads; keep structured fields only.
    out = dict(meta)
    return out


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="展开 B 站短链，查询稿件元数据与官方字幕列表。",
        epilog=(
            "说明: 官网页面和 web-interface/view 在部分网络（尤其云端 IP）会返回 "
            "HTTP 412。本脚本不会绕过该拦截。短链仍可从重定向得到 BV 号；"
            "player/pagelist 与 player/v2 若可用，会继续查询分 P 与字幕。"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("target", help="BV 号、av 号，或视频 / 短链 URL（如 https://b23.tv/...）")
    parser.add_argument("--cid", type=int, help="指定要探测字幕的 cid（默认用链接中的分 P 或第一 P）")
    parser.add_argument("--page", type=int, metavar="N", help="按分 P 序号探测字幕（从 1 开始）")
    parser.add_argument("--all-pages", action="store_true", help="对全部分 P 查询字幕列表")
    parser.add_argument("--json", metavar="PATH", help="把完整结果写入 JSON 文件（- 表示标准输出）")
    parser.add_argument("-q", "--quiet", action="store_true", help="不打印文本报告（需同时使用 --json）")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.quiet and not args.json:
        parser.error("使用 --quiet 时必须同时指定 --json")
    try:
        meta = collect_metadata(args)
    except BiliError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("已中断", file=sys.stderr)
        return 130

    if not args.quiet:
        sys.stdout.write(render_text(meta))
    if args.json:
        payload = json.dumps(json_ready(meta), ensure_ascii=False, indent=2)
        if args.json == "-":
            if not args.quiet:
                sys.stdout.write("\n")
            sys.stdout.write(payload + "\n")
        else:
            path_ok = args.json
            with open(path_ok, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.write("\n")
            if not args.quiet:
                print(f"已写入 JSON: {path_ok}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
