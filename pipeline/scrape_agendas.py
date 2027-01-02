#!/usr/bin/env python3
"""Scrape the official agendas (ระเบียบวาระการประชุม) of House and joint sittings.

The House website lists every sitting's agenda on two CMS pages, one for House sittings and one
for joint sittings of Parliament (ประชุมร่วมกันของรัฐสภา). Each entry links to the agenda in the
Secretariat's PIS system, whose page embeds the agenda tree as JSON in `data-data` attributes:
one node per agenda item, with its bullet, title, level, whether it was taken up (agendaStatus 2)
and when (agendaRecTime), and the minute clerk's note of what happened (followMeeting).

  GET  web.parliament.go.th/view/<portal>/<page>/TH-TH   -> list settings (catid, style, …) in inline JS
  POST web.parliament.go.th/news_module/loadAllData      -> every agenda of the current House term
  GET  pis.parliament.go.th/PARWeb/doc/meeting-agenda/MeetingAgendaDetailForQRCode?meetingId=…

Output: data/agendas/<kind>_<meetId>.json, one file per sitting (kind = house | joint).
An agenda is re-fetched while it is fresh (results are typed in during and after the sitting), so
by default files whose sitting was within --refresh-days of their last fetch are fetched again.

Examples:
  python pipeline/scrape_agendas.py
  python pipeline/scrape_agendas.py --force       # re-fetch everything
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import requests

WEB = "https://web.parliament.go.th"
UA = "Mozilla/5.0 (X11; Linux x86_64) mptracker-agenda-scraper"
LISTS = {
    "house": "/view/1/representative_agenda_cms/TH-TH",
    "joint": "/view/7/parliament_agenda_cms/TH-TH",
}
THAI_DIGITS = str.maketrans("๐๑๒๓๔๕๖๗๘๙", "0123456789")
THAI_MONTHS = ["มกราคม", "กุมภาพันธ์", "มีนาคม", "เมษายน", "พฤษภาคม", "มิถุนายน", "กรกฎาคม",
               "สิงหาคม", "กันยายน", "ตุลาคม", "พฤศจิกายน", "ธันวาคม"]


class Client:
    def __init__(self, delay: float = 0.5, retries: int = 5):
        self.s = requests.Session()
        self.s.headers["User-Agent"] = UA
        self.delay, self.retries = delay, retries

    def request(self, method: str, url: str, **kw) -> requests.Response:
        last = None
        for attempt in range(self.retries):
            try:
                time.sleep(self.delay)
                r = self.s.request(method, url, timeout=60, **kw)
                if r.status_code < 500:
                    r.raise_for_status()
                    return r
                last = f"HTTP {r.status_code}"
            except requests.RequestException as e:  # the site returns 502s and stalls now and then
                last = e
            time.sleep(2 ** attempt)
        raise RuntimeError(f"{method} {url} failed after {self.retries} attempts: {last}")


def list_settings(page_html: str) -> dict:
    """The list widget's settings, read from its inline JS (`let catid5411 = '136';` …)."""
    want = ["langid", "catid", "stylenews", "pagenews", "portal", "yearNO", "meetType"]
    out = {}
    for k in want:
        m = re.search(rf"let\s+{k}\d+\s*=\s*'?([^';\s]*)'?\s*;", page_html)
        if not m:
            raise RuntimeError(f"agenda list settings: {k} not found (page layout changed?)")
        out[k] = m.group(1)
    return out


def list_agendas(client: Client, kind: str) -> list[dict]:
    page = client.request("GET", WEB + LISTS[kind]).text
    st = list_settings(page)
    r = client.request("POST", WEB + "/news_module/loadAllData?page=1", data={
        "langid": st["langid"], "catid": st["catid"], "tag": "", "pub_date": "", "pagesize": 10,
        "pagenews": st["pagenews"], "stylenews": st["stylenews"], "langcode": "TH-TH",
        "portal": st["portal"], "showpage": 1, "yearno": st["yearNO"], "meettype": st["meetType"],
        "startdate_news": "",
    })
    out = []
    for item in r.json().get("arrdata") or []:
        link = item.get("Link") or ""
        if "MeetingAgendaDetail" not in link:
            continue  # e.g. "งดการประชุม…" notices, which link a PDF
        q = parse_qs(urlparse(link).query)
        key = (q.get("meetId") or q.get("meetingId"))[0]
        out.append({"kind": kind, "key": key, "list_title": item.get("Title", "").strip(), "url": link})
    return out


def thai_date(text: str) -> str | None:
    """'วันจันทร์ที่ ๑๔ ธันวาคม พ.ศ. ๒๕๖๙' -> '2026-12-14' (first date in the text)."""
    t = text.translate(THAI_DIGITS)
    m = re.search(r"(\d{1,2})\s*(" + "|".join(THAI_MONTHS) + r")\s*(?:พ\.ศ\.\s*)?(\d{4})", t)
    if not m:
        return None
    return dt.date(int(m.group(3)) - 543, THAI_MONTHS.index(m.group(2)) + 1, int(m.group(1))).isoformat()


def all_dates(text: str) -> list[str]:
    """Every date of a sitting heading: 'วันจันทร์ที่ ๗ ธันวาคม พ.ศ. ๒๕๖๙ ถึง วันพฤหัสบดีที่ ๑๐ ธันวาคม พ.ศ. ๒๕๖๙'
    or 'วันจันทร์ที่ 7 - วันพฤหัสบดีที่ 10 ธันวาคม 2569' -> each day from the first to the last."""
    t = text.translate(THAI_DIGITS)
    t = t[t.find("วัน"):] if "วัน" in t else t  # skip 'ครั้งที่ 25 …' before the weekday
    months = "|".join(THAI_MONTHS)
    parts = re.findall(r"ที่\s*(\d{1,2})\s*(" + months + r")?\s*(?:พ\.ศ\.\s*)?(\d{4})?", t)
    if not parts or not parts[-1][1] or not parts[-1][2]:
        d = thai_date(text)
        return [d] if d else []
    (d1, m1, y1), (d2, m2, y2) = parts[0], parts[-1]
    last = dt.date(int(y2) - 543, THAI_MONTHS.index(m2) + 1, int(d2))
    first = dt.date(int(y1 or y2) - 543, THAI_MONTHS.index(m1 or m2) + 1, int(d1))
    if not first <= last <= first + dt.timedelta(days=14):
        return [last.isoformat()]
    return [(first + dt.timedelta(days=i)).isoformat() for i in range((last - first).days + 1)]


def clean_html(raw: str | None) -> str:
    text = html.unescape(raw or "")
    text = re.sub(r"<br\s*/?>|</p>|</li>|</div>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = text.replace("\xa0", " ")
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.split("\n")]
    return "\n".join(ln for ln in lines if ln)


def parse_agenda(page_html: str) -> dict:
    headings = [html.unescape(h).strip() for h in re.findall(r'class="ann-text-hd[^"]*">([^<]*)<', page_html)]
    raw = [json.loads(html.unescape(m))
           for m in re.findall(r'class="sm-org-tree__node"[^>]*data-data="([^"]*)"', page_html)]
    items, stack = [], []  # nodes come in document (depth-first) order; rebuild parents from levels
    for n in raw:
        level = int(n.get("level") or 1)
        while stack and stack[-1][0] >= level:
            stack.pop()
        parent = stack[-1][1] if stack else None
        iid = int(n["meetingAgendaId"])
        stack.append((level, iid))
        items.append({
            "id": iid,
            "parent": parent,
            "level": level,
            "bullet": (n.get("bullet") or "").strip() or None,
            "title": re.sub(r"\s+", " ", n.get("displayAgendaTitle") or n.get("agendaTitle") or "").strip(),
            "type": n.get("agendaTypeName"),
            "taken_up": n.get("agendaStatus") == "2",
            "time": (n.get("agendaRecTimeFull") or "")[:5] or None,
            "extra": n.get("agendaExtraWord"),
            "result": clean_html(n.get("followMeeting")) or None,
        })
    return {"headings": headings, "items": items}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", type=Path, default=Path(__file__).resolve().parent.parent / "data" / "agendas")
    ap.add_argument("--force", action="store_true", help="re-fetch every agenda")
    ap.add_argument("--since", type=dt.date.fromisoformat, default=dt.date(2026, 3, 1),
                    help="skip sittings before this date (default: start of the 27th House)")
    ap.add_argument("--refresh-days", type=int, default=21,
                    help="re-fetch agendas fetched less than this many days after their sitting")
    args = ap.parse_args()

    client = Client()
    args.out.mkdir(parents=True, exist_ok=True)
    n_new = n_skip = n_fail = 0
    for kind in LISTS:
        entries = list_agendas(client, kind)
        print(f"{kind}: {len(entries)} agendas listed")
        for e in entries:
            listed = all_dates(e["list_title"])
            if listed and max(listed) < args.since.isoformat():
                continue
            path = args.out / f"{kind}_{e['key']}.json"
            if path.exists() and not args.force:
                old = json.loads(path.read_text(encoding="utf-8"))
                last = max(old.get("dates") or ["0000-01-01"])
                fetched = old.get("fetched_at", "")[:10]
                if fetched and (dt.date.fromisoformat(fetched) - dt.date.fromisoformat(last)).days >= args.refresh_days:
                    n_skip += 1
                    continue
            try:
                page = client.request("GET", e["url"]).text
                ag = parse_agenda(page)
            except Exception as ex:  # keep going; a later run picks it up
                print(f"  {e['list_title'][:60]}: FAILED {ex}", file=sys.stderr)
                n_fail += 1
                continue
            if not ag["items"]:
                print(f"  {e['list_title'][:60]}: no agenda items yet")
                continue
            heading = " ".join(ag["headings"])
            dates = all_dates(" ".join(ag["headings"][2:3]) or e["list_title"]) or all_dates(e["list_title"])
            session = re.search(r"ครั้งที่\s*(\S+)", heading.translate(THAI_DIGITS))
            record = {
                "kind": kind,
                "key": e["key"],
                "url": e["url"],
                "list_title": e["list_title"],
                "headings": ag["headings"],
                "dates": dates,
                "session_number": int(session.group(1)) if session and session.group(1).isdigit() else None,
                "special": "เป็นพิเศษ" in heading,
                "episode": (re.search(r"\((สมัย[^)]*)\)", heading) or [None, None])[1],
                "items": ag["items"],
                "fetched_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            }
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(path)
            n_new += 1
            print(f"  {kind} {dates[0] if dates else '?'} ครั้งที่ {record['session_number']}: "
                  f"{len(ag['items'])} items, {sum(i['taken_up'] for i in ag['items'])} taken up")
    print(f"done: {n_new} fetched, {n_skip} up to date, {n_fail} failed")
    if n_fail and not n_new:
        sys.exit(1)


if __name__ == "__main__":
    main()
