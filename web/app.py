#!/usr/bin/env python3
"""Local web UI for browsing MPs' and parties' speeches in mptracker.db.

Run:  .venv/bin/python web/app.py   then open http://127.0.0.1:5000
"""

from __future__ import annotations

import datetime
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
from pathlib import Path

from flask import Flask, abort, g, jsonify, render_template, url_for
from markupsafe import Markup, escape

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pipeline"))
from names import TITLES, display_name, strip_titles  # noqa: E402

DB_PATH = ROOT / "mptracker.db"
CLOUD_TERM_RE = re.compile(r"^[ก-๏A-Za-z][ก-๏A-Za-z0-9 .]*$")

app = Flask(__name__)
app.json.ensure_ascii = False  # Thai text as UTF-8, not \uXXXX (halves JSON size)
app.json.compact = True
_static_versions: dict[str, tuple[float, str]] = {}


@app.url_defaults
def static_version(endpoint: str, values: dict) -> None:
    """Add ?v=<content hash> to every static file URL, so browsers fetch a file again when it changes instead of
    pairing new pages with a cached old script (which broke the tabs after PR 9). The static site serves the same
    files; the query string is ignored there."""
    if endpoint != "static" or "filename" not in values:
        return
    path = Path(app.static_folder) / values["filename"]
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return
    cached = _static_versions.get(values["filename"])
    if not cached or cached[0] != mtime:
        cached = (mtime, hashlib.md5(path.read_bytes()).hexdigest()[:8])
        _static_versions[values["filename"]] = cached
    values["v"] = cached[1]
MP_CLOUD_MODES = ("distinctive", "tfidf", "frequent")
PARTY_CLOUD_MODES = ("distinctive", "distinctive-speech", "frequent")
MEETING_CLOUD_MODES = ("distinctive", "frequent")
TOP_WORDS = 5  # key words shown as tags per speaker / meeting


def db() -> sqlite3.Connection:
    if "db" not in g:
        g.db = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    if (conn := g.pop("db", None)) is not None:
        conn.close()


def load_word_stats() -> dict:
    """Corpus-wide word statistics for the word clouds, computed once at startup (<1 s):
    how many speakers use each term, each term's House-wide count excluding presiding officers, and how many
    speeches contain each term (document frequencies for the MP TF-IDF cloud) and how many meetings use it."""
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    spread = dict(conn.execute("SELECT term_id, COUNT(DISTINCT person_id) FROM member_terms GROUP BY term_id"))
    # baseline for party clouds: everything party members said, minus presiding officers
    # (in occurrences, and in speeches containing the term for the distinctive-speech mode)
    party_totals, party_speech_totals = {}, {}
    for term_id, n, sp in conn.execute(
        """SELECT mt.term_id, SUM(mt.count), SUM(mt.speeches) FROM member_terms mt JOIN terms t ON t.id = mt.term_id
           WHERE t.is_stopword = 0 AND mt.party_id IS NOT NULL
             AND mt.person_id NOT IN (SELECT id FROM persons WHERE is_presiding)
           GROUP BY mt.term_id"""):  # stopwords excluded on both sides, like the party's own counts
        party_totals[term_id], party_speech_totals[term_id] = n, sp
    n_people = conn.execute("SELECT COUNT(DISTINCT person_id) FROM member_terms").fetchone()[0]
    speech_df = dict(conn.execute("SELECT term_id, SUM(speeches) FROM member_terms GROUP BY term_id"))
    n_speeches = conn.execute("SELECT COUNT(*) FROM speeches WHERE person_id IS NOT NULL").fetchone()[0]
    meeting_df = dict(conn.execute("SELECT term_id, COUNT(*) FROM meeting_terms GROUP BY term_id"))
    n_meetings = conn.execute("SELECT COUNT(DISTINCT meeting_id) FROM meeting_terms").fetchone()[0]
    # words to keep out of party clouds: people's names (self-introductions, calling on members),
    # province names (constituency mentions) and party names
    name_words = {w for (n,) in conn.execute("SELECT name FROM persons") for w in strip_titles(n).split()}
    places = {p for (p,) in conn.execute("SELECT DISTINCT province FROM speeches WHERE province IS NOT NULL")}
    parties = {p for (p,) in conn.execute("SELECT name FROM parties")}
    # each speaker's top distinctive words (the first words of their default cloud), for the speaker list and profile
    rows_by_person: dict[int, list] = {}
    for r in conn.execute(
            """SELECT mt.person_id, t.id, t.term, SUM(mt.count), SUM(mt.speeches) FROM member_terms mt
               JOIN terms t ON t.id = mt.term_id WHERE t.is_stopword = 0 GROUP BY mt.person_id, t.id"""):
        rows_by_person.setdefault(r[0], []).append(r[1:])
    names = dict(conn.execute("SELECT id, name FROM persons"))
    stats = {"spread": spread, "n_people": n_people, "speech_df": speech_df, "n_speeches": n_speeches}
    top_words = {pid: [t for t, _, _ in mp_terms_scored(rows, names.get(pid, ""), "distinctive", stats)[:TOP_WORDS]]
                 for pid, rows in rows_by_person.items()}
    conn.close()
    return {"spread": spread, "top_words": top_words, "party_totals": party_totals, "party_grand_total": sum(party_totals.values()),
            "party_speech_totals": party_speech_totals, "party_speech_grand_total": sum(party_speech_totals.values()),
            "n_people": n_people, "speech_df": speech_df, "n_speeches": n_speeches,
            "meeting_df": meeting_df, "n_meetings": n_meetings,
            "name_words": name_words, "party_skip": name_words | places | {"พรรค" + p for p in parties}}


# ───────────────────────────────────────────────────────────── template helpers


def text_on(color: str | None) -> str | None:
    """Black or white, whichever contrasts more with a #RRGGBB background (None if the colour is unusable)."""
    if not color or not re.fullmatch(r"#[0-9A-Fa-f]{6}", color):
        return None
    r, g_, b = (int(color[i:i + 2], 16) / 255 for i in (1, 3, 5))
    lin = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in (r, g_, b)]
    lum = 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]
    return "#111111" if lum > 0.179 else "#ffffff"


def chip_style(color: str | None) -> str:
    """CSS vars for a party tag: party colour background, black/white text for contrast."""
    fg = text_on(color)
    return f"--pc: {color}; --pf: {fg}" if fg else ""


BUBBLE_TOP = 200


def bubble(label: str, words: int, color: str | None, url: str | None = None, **extra) -> dict:
    return {"label": label, "value": words or 0, "color": color if text_on(color) else None,
            "fg": text_on(color), "url": url, **extra}


@app.template_filter("num")
def fmt_num(n) -> str:
    return f"{n or 0:,}"


@app.template_filter("pct")
def fmt_pct(x) -> str:
    return f"{(x or 0) * 100:.1f}%"


@app.template_filter("mmss")
def fmt_mmss(sec) -> str:
    sec = int(sec or 0)
    return f"{sec // 60}:{sec % 60:02d}"


@app.template_filter("hm")
def fmt_hm(sec) -> str:
    """Seconds as a Thai duration: '9 ชม. 52 นาที', '45 นาที'."""
    minutes = round((sec or 0) / 60)
    h, m = divmod(minutes, 60)
    return f"{h} ชม. {m} นาที" if h else f"{m} นาที"


@app.template_filter("thaidate")
def fmt_thaidate(iso: str) -> str:
    months = ["ม.ค.", "ก.พ.", "มี.ค.", "เม.ย.", "พ.ค.", "มิ.ย.", "ก.ค.", "ส.ค.", "ก.ย.", "ต.ค.", "พ.ย.", "ธ.ค."]
    y, m, d = (int(x) for x in iso.split("-"))
    return f"{d} {months[m - 1]} {y + 543}"


def highlight(text: str, q: str | None) -> Markup:
    out = str(escape(text)).replace("\n", "<br>")
    if q:
        out = re.sub(re.escape(str(escape(q))), lambda m: f"<mark>{m.group(0)}</mark>", out)
    return Markup(out)


def _load_logos() -> dict[str, str]:
    """party name → file under static/logos/ (the "logo" field in pipeline/party_colors.json)."""
    try:
        parties = json.loads((ROOT / "pipeline" / "party_colors.json").read_text(encoding="utf-8"))["parties"]
    except (OSError, ValueError, KeyError):
        return {}
    return {name: p["logo"] for name, p in parties.items() if p.get("logo") and (LOGO_DIR / p["logo"]).exists()}


LOGO_DIR = ROOT / "web" / "static" / "logos"
LOGOS = _load_logos()


def party_logo(name: str | None) -> str | None:
    f = LOGOS.get(name or "")
    return url_for("static", filename=f"logos/{f}") if f else None


def party_icons() -> dict[int, dict]:
    """Every party's round icon for speeches.js (the party_icon macro's data): {id: {name, style, logo, url}}."""
    return {r["id"]: {"name": r["name"], "style": chip_style(r["color"]), "logo": party_logo(r["name"]),
                      "url": url_for("party", party_id=r["id"])}
            for r in db().execute("SELECT id, name, color FROM parties")}


BANGKOK = datetime.timezone(datetime.timedelta(hours=7))  # Thailand has no daylight saving


def data_updated_at() -> str | None:
    """When build_db last imported new data, in Bangkok time ("27 ธ.ค. 2569 23:34 น."). Databases that predate the
    meta table fall back to $DATA_UPDATED_AT (the Pages workflow sets it to the DB release asset's upload time)."""
    try:
        row = db().execute("SELECT value FROM meta WHERE key = 'data_updated_at'").fetchone()
    except sqlite3.OperationalError:  # no meta table yet
        row = None
    value = row[0] if row else os.environ.get("DATA_UPDATED_AT")
    if not value:
        return None
    t = datetime.datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(BANGKOK)
    return f"{fmt_thaidate(t.date().isoformat())} {t:%H:%M} น."


app.jinja_env.globals.update(data_updated_at=data_updated_at, chip_style=chip_style, highlight=highlight, TITLES=TITLES, party_logo=party_logo,
                             party_icons=party_icons)
app.add_template_filter(display_name, "dname")

# Each person's party/province from their most recent speech that has a party.
LATEST_PARTY_CTE = """
  latest AS (
    SELECT s.person_id, s.party_id, pa.name AS party, pa.color AS party_color, s.province,
           ROW_NUMBER() OVER (PARTITION BY s.person_id ORDER BY m.meeting_date DESC, s.ordinal DESC) AS rn
    FROM speeches s JOIN meetings m ON m.id = s.meeting_id JOIN parties pa ON pa.id = s.party_id)"""


# ───────────────────────────────────────────────────────────── pages


_person_totals: dict[int, tuple[int, int, int]] = {}


def person_ranks(conn: sqlite3.Connection, pid: int) -> dict[str, int]:
    """1-based rank of a person among all speakers by speeches / words / meetings (totals cached per process)."""
    if not _person_totals:
        _person_totals.update({r[0]: tuple(r[1:]) for r in conn.execute(
            """SELECT person_id, COUNT(*), SUM(word_count), COUNT(DISTINCT meeting_id)
               FROM speeches WHERE person_id IS NOT NULL GROUP BY person_id""")})
    mine = _person_totals.get(pid)
    if not mine:
        return {}
    return {k: 1 + sum(1 for t in _person_totals.values() if t[i] > mine[i])
            for i, k in enumerate(("speeches", "words", "meetings"))}


def person_roles(conn: sqlite3.Connection, pid: int) -> list[str]:
    """Roles a person was announced with in minute markers ("นาย… (รองนายกรัฐมนตรี…)  :"), most used first.
    Provinces/party-list, the generic "สมาชิกสภาผู้แทนราษฎร" and stage directions are left out;
    spellings that differ only in spacing are merged."""
    rows = conn.execute(
        """SELECT speaker_label, COUNT(*) AS n FROM speeches
           WHERE person_id = ? AND speaker_label IS NOT NULL
             AND speaker_label NOT IN (SELECT DISTINCT province FROM speeches WHERE province IS NOT NULL)
             AND speaker_label NOT IN ('แบบบัญชีรายชื่อ', 'สมาชิกสภาผู้แทนราษฎร')
             AND speaker_label NOT LIKE '%ได้ยืน%'
           GROUP BY speaker_label ORDER BY n DESC""", (pid,)).fetchall()
    roles: dict[str, str] = {}
    for label, _n in rows:
        roles.setdefault(re.sub(r"\s+", "", label), re.sub(r"\s+", " ", label).strip())
    return list(roles.values())


@app.route("/")
def index():
    rows = db().execute(
        f"""WITH stats AS (
              SELECT person_id, COUNT(*) AS speeches, SUM(word_count) AS words,
                     COUNT(DISTINCT meeting_id) AS meetings
              FROM speeches WHERE person_id IS NOT NULL GROUP BY person_id),
            {LATEST_PARTY_CTE}
            SELECT p.id, p.name, l.party_id, l.party, l.party_color, l.province, st.speeches, st.words, st.meetings
            FROM persons p JOIN stats st ON st.person_id = p.id
            LEFT JOIN latest l ON l.person_id = p.id AND l.rn = 1
            ORDER BY st.words DESC""").fetchall()
    parties = sorted({r["party"] for r in rows if r["party"]})
    meta = db().execute("SELECT MIN(meeting_date), MAX(meeting_date), COUNT(*) FROM meetings").fetchone()
    # Bubbles are grouped by (latest) party: the top people individually, everyone else as one "อื่นๆ" per party.
    def group(r) -> dict:
        return {"group": r["party"] or "ไม่ระบุพรรค", "group_color": r["party_color"] if text_on(r["party_color"]) else None,
                "group_url": url_for("party", party_id=r["party_id"]) if r["party_id"] else None}

    bubbles = [bubble(display_name(r["name"]), r["words"], r["party_color"], url_for("mp", pid=r["id"]), sub=f"{r['words']:,} คำ", **group(r))
               for r in rows[:BUBBLE_TOP]]
    rest: dict = {}
    for r in rows[BUBBLE_TOP:]:
        rest.setdefault(r["party_id"], []).append(r)
    for rs in rest.values():
        words = sum(r["words"] for r in rs)
        bubbles.append(bubble("อื่นๆ", words, None, sub=f"{words:,} คำ", **group(rs[0])))
    return render_template("index.html", people=rows, top_words=app.config["WORD_STATS"]["top_words"], parties=parties, meta=meta, bubbles=bubbles,
                           bubble_top=min(BUBBLE_TOP, len(rows)))


RING_MIN_SHARE = 0.02  # parties below this share of a day's words fold into "อื่น ๆ" on the calendar rings
DISC_MAX_SCALE = 1.5   # biggest day's calendar disc, relative to its cell (big days may overlap their neighbours)
DISC_MIN_SCALE = 0.6   # smallest disc, so short days stay readable
RING_GAP = 0.8  # gap between ring segments, in hundredths of the circumference (~1px at the drawn size)
OTHER_COLOR = "#7d7d86"  # "อื่น ๆ" and parties with no usable colour
THAI_WEEKDAYS = ["จันทร์", "อังคาร", "พุธ", "พฤหัสบดี", "ศุกร์", "เสาร์", "อาทิตย์"]  # datetime.weekday(): Monday = 0
THAI_MONTHS = ["มกราคม", "กุมภาพันธ์", "มีนาคม", "เมษายน", "พฤษภาคม", "มิถุนายน", "กรกฎาคม", "สิงหาคม",
               "กันยายน", "ตุลาคม", "พฤศจิกายน", "ธันวาคม"]


def ring_segments(parts: list[dict]) -> list[dict]:
    """Party shares -> SVG stroke-dasharray segments on a circle with pathLength=100, clockwise from the top,
    with a small gap between neighbours: [{"dash": "len rest", "offset": -start, "color": …}]."""
    total = sum(p["words"] for p in parts) or 1
    segs, start = [], 0.0
    for p in parts:
        share = p["words"] / total * 100
        length = share - (RING_GAP if len(parts) > 1 else 0)
        if length > 0.3:
            segs.append({"dash": f"{length:.2f} {100 - length:.2f}", "offset": f"{-start:.2f}", "color": p["color"],
                         "id": p.get("id"), "name": p.get("name", "อื่น ๆ"), "share": share / 100})
        start += share
    return segs


# Agenda headings whose items are routine business (questions, announcements, minutes, committee seats):
# left out of a meeting's "main business" summary, though the full agenda still lists them.
ROUTINE_AGENDA = ("กระทู้ถาม", "ข้อหารือ", "รับรอง", "เรื่องที่ประธานจะแจ้ง", "เรื่องอื่น")


# Outcome tags read from the clerk's result note (agenda_items.result): (pattern, label, tone, unless). Every rule that
# matches adds its tag, unless a label named in `unless` is already there. Tones: yes (passed/approved), no (rejected),
# next (sent on to a committee or the cabinet), note (procedure), wait (postponed). The notes' wording is fairly regular,
# but this reads free text: the full note stays one click away under "ผลการพิจารณา".
_LEAD = r"(?:มติ|ที่ประชุม)\s*:?\s*(?:ที่ประชุม)?\s*(?:มีมติ|ได้มีมติ)?\s*"
RESULT_RULES = [(re.compile(p, re.M), label, tone, unless) for p, label, tone, unless in [
    (r"วาระที่สาม[^\n]{0,3}\n?[^\n]{0,40}?(?<!ไม่)เห็นชอบ", "ผ่านวาระสาม", "yes", ()),
    (r"วาระที่สาม[^\n]{0,3}\n?[^\n]{0,40}?ไม่เห็นชอบ", "ไม่ผ่านวาระสาม", "no", ()),
    (r"เห็นชอบด้วยกับการแก้ไขเพิ่มเติมของวุฒิสภา|เห็นชอบ[^\n]{0,120}ที่วุฒิสภาแก้ไข", "เห็นชอบตามที่วุฒิสภาแก้ไข", "yes", ()),
    (_LEAD + r"รับหลัก?การ", "รับหลักการ", "yes", ()),
    (_LEAD + r"ไม่รับหลัก?การ", "ไม่รับหลักการ", "no", ()),
    (_LEAD + r"(?:เห็นชอบ|อนุมัติ)\s*(?:กับ|ด้วยกับ)?\s*(?:ร่าง|พระราชกำหนด|ความตกลง|พิธีสาร|กรอบ|สนธิสัญญา|อนุสัญญา)",
     "เห็นชอบ", "yes", ("ผ่านวาระสาม", "เห็นชอบตามที่วุฒิสภาแก้ไข")),
    (r"ได้รับเลือก|" + _LEAD + r"เห็นชอบให้\s*(?:นาย|นาง)", "เห็นชอบบุคคล", "yes", ()),
    (r"^\W*[๐-๙\d]*\.?\s*ไว้วางใจ\s", "ไว้วางใจ", "yes", ()),
    (r"^\W*[๐-๙\d]*\.?\s*ไม่ไว้วางใจ\s", "ไม่ไว้วางใจ", "no", ()),
    (_LEAD + r"ไม่(?:เห็นชอบ|อนุมัติ)", "ไม่เห็นชอบ", "no", ("ไม่ผ่านวาระสาม",)),
    (_LEAD + r"ไม่อนุญาต", "ไม่อนุญาต", "no", ()),
    (_LEAD + r"อนุญาต", "อนุญาต", "yes", ()),
    (r"ตั้ง(?:คณะ)?กรรมาธิการวิสามัญ", "ตั้ง กมธ. วิสามัญ", "next", ("รับหลักการ",)),
    (r"ส่ง[^\n]{0,40}คณะกรรมาธิการ", "ส่ง กมธ.", "next", ("ตั้ง กมธ. วิสามัญ",)),
    (r"ส่ง[^\n]{0,80}คณะรัฐมนตรี", "ส่ง ครม.", "next", ()),
    (r"แทนตำแหน่งที่ว่าง", "ตั้งแทนตำแหน่งที่ว่าง", "note", ()),
    (r"รับรองรายงานการประชุม", "รับรองรายงาน", "note", ()),
    (_LEAD + r"(?:รับ)?ทราบ", "รับทราบ", "note", ()),
    (r"ขยายเวลา", "ขยายเวลา กมธ.", "note", ()),
    (r"ให้ถอน", "ถอนออก", "note", ()),
    (r"\A\W*พิจารณารวมกับ", "พิจารณารวมกับเรื่องอื่น", "note", ()),
    (r"เลื่อนการตอบ", "เลื่อนตอบ", "wait", ()),
    (r"ขอเลื่อนการ", "เลื่อนออกไป", "wait", ("เลื่อนตอบ",)),
]]


@app.template_filter("result_tags")
def result_tags(result: str | None) -> list[dict]:
    """The outcome tags of an agenda item's result note: [{label, tone}], in RESULT_RULES order."""
    tags: list[dict] = []
    for pattern, label, tone, unless in RESULT_RULES if result else ():
        if pattern.search(result) and not any(t["label"] in unless for t in tags):
            tags.append({"label": label, "tone": tone})
    if any(t["tone"] in ("yes", "no") for t in tags):  # decided here: "taken with another item" adds nothing
        tags = [t for t in tags if t["label"] != "พิจารณารวมกับเรื่องอื่น"]
    return tags


def short_agenda_title(title: str) -> str:
    """Shorter bill names for lists: 'ร่างพระราชบัญญัติแรงงานทางทะเล (ฉบับที่ ..) พ.ศ. ....' -> 'ร่าง พ.ร.บ.แรงงานทางทะเล'."""
    t = title.replace("ร่างพระราชบัญญัติประกอบรัฐธรรมนูญ", "ร่าง พ.ร.ป.").replace("ร่างพระราชบัญญัติ", "ร่าง พ.ร.บ.")
    t = t.replace("ร่างพระราชกำหนด", "ร่าง พ.ร.ก.").replace("พระราชกำหนด", "พ.ร.ก.")
    t = re.sub(r"\s*\(ฉบับที่ \.\.\)", "", t)
    t = re.sub(r"\s*พ\.ศ\. \.{3,}", "", t)
    return t.strip()


AGENDA_CATEGORIES = [("bill", "ร่างกฎหมาย"), ("motion", "ญัตติ"), ("report", "รายงาน"), ("question", "กระทู้ถาม"),
                     ("consult", "ข้อหารือ"), ("other", "เรื่องอื่น ๆ")]


def has_table(conn: sqlite3.Connection, name: str) -> bool:
    """Whether the database has this table: the site is deployed with the database of the last data update, which
    may predate a table that the code already knows about."""
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None


def spoken_agenda(conn: sqlite3.Connection, where: str, args: tuple, with_people: bool = False) -> list[dict]:
    """The agenda items that the speeches matching `where` (over speeches s) were given under, grouped by kind
    (AGENDA_CATEGORIES): [{key, label, rows: [{id, date, title, short, speeches, words, people?}]}], newest first.
    with_people adds the speakers of each item (most words first), as for a party."""
    if not has_table(conn, "speech_agenda_items"):
        return []
    rows = conn.execute(
        f"""SELECT ai.id, ai.title, ai.category, ai.result, m.meeting_date AS date, COUNT(*) AS speeches, SUM(s.word_count) AS words
            FROM speech_agenda_items sai JOIN speeches s ON s.id = sai.speech_id
            JOIN agenda_items ai ON ai.id = sai.agenda_item_id JOIN meetings m ON m.id = s.meeting_id
            WHERE {where} GROUP BY ai.id ORDER BY m.meeting_date DESC, ai.ordinal""", args).fetchall()
    people: dict[int, list] = {}
    if with_people:
        for r in conn.execute(
                f"""SELECT sai.agenda_item_id AS iid, p.id, p.name, SUM(s.word_count) AS words
                    FROM speech_agenda_items sai JOIN speeches s ON s.id = sai.speech_id JOIN persons p ON p.id = s.person_id
                    WHERE {where} GROUP BY sai.agenda_item_id, p.id ORDER BY words DESC""", args):
            people.setdefault(r["iid"], []).append({"id": r["id"], "name": display_name(r["name"]), "words": r["words"]})
    groups = {k: {"key": k, "label": label, "rows": []} for k, label in AGENDA_CATEGORIES}
    seen: dict[tuple, dict] = {}
    for r in rows:
        # items taken together (several drafts of one bill) share the same speeches: list them once, keeping every
        # item id in `ids` so the page can find the speeches given under any of them
        dup = (r["date"], short_agenda_title(r["title"]), r["speeches"], r["words"])
        if dup in seen:
            seen[dup]["ids"].append(r["id"])
            continue
        it = {k: r[k] for k in ("id", "title", "date", "speeches", "words", "result")}
        it["ids"] = [r["id"]]
        seen[dup] = it
        it["short"] = short_agenda_title(r["title"])
        if with_people:
            it["people"] = people.get(r["id"], [])
        groups.get(r["category"] or "other", groups["other"])["rows"].append(it)
    return [g for g in groups.values() if g["rows"]]


def meeting_agendas(conn: sqlite3.Connection, meeting_id: int | None = None) -> dict[int, dict]:
    """meeting id → its official agenda: {url, title, days, main: [items of the main business taken up], items?}.
    With meeting_id, that meeting only, with the whole agenda tree as `items` (each with `children`)."""
    out: dict[int, dict] = {}
    if not has_table(conn, "agendas"):
        return out  # a database built before agendas existed: pages work, just without them
    where, args = ("WHERE a.meeting_id = ?", (meeting_id,)) if meeting_id else ("WHERE a.meeting_id IS NOT NULL", ())
    for a in conn.execute(f"SELECT * FROM agendas a {where}", args):
        days = (datetime.date.fromisoformat(a["last_date"]) - datetime.date.fromisoformat(a["first_date"])).days + 1
        out[a["meeting_id"]] = {"id": a["id"], "url": a["url"], "title": a["title"], "days": days, "main": [], "_by_id": {}}
    by_agenda = {v["id"]: v for v in out.values()}
    if not by_agenda:
        return out
    q = f"""SELECT i.* FROM agenda_items i JOIN agendas a ON a.id = i.agenda_id {where}
            {"" if meeting_id else "AND (i.taken_up OR i.level <= 2)"} ORDER BY i.agenda_id, i.ordinal"""
    for r in conn.execute(q, args):
        ag = by_agenda[r["agenda_id"]]
        it = {k: r[k] for k in ("id", "level", "bullet", "title", "time", "extra", "result")}
        it["taken_up"] = bool(r["taken_up"])
        it["short"] = short_agenda_title(r["title"])
        it["children"] = []
        ag["_by_id"][r["id"]] = it
        parent = ag["_by_id"].get(r["parent_id"])
        it["top"] = parent["top"] if parent else it
        if parent:
            parent["children"].append(it)
    for ag in by_agenda.values():
        items = ag.pop("_by_id").values()
        for it in items:
            routine = it["top"]["title"].startswith(ROUTINE_AGENDA)
            it["routine"] = routine
            # main business: a bill or motion under a heading (level 2), or a heading with nothing under it (เลือกประธาน…)
            if it["taken_up"] and not routine and (it["level"] == 2 or (it["level"] == 1 and not it["children"])):
                ag["main"].append(it)
        if meeting_id:
            ag["items"] = [it for it in items if it["level"] == 1]
            if has_table(conn, "speech_agenda_items"):  # who spoke under each item (presiding officers left out)
                by_item = {it["id"]: it for it in items}
                for r in conn.execute(
                        """SELECT sai.agenda_item_id AS iid, p.id, p.name, pa.color, pa.name AS party, SUM(s.word_count) AS words
                           FROM speech_agenda_items sai JOIN speeches s ON s.id = sai.speech_id
                           JOIN persons p ON p.id = s.person_id LEFT JOIN parties pa ON pa.id = s.party_id
                           JOIN agenda_items ai ON ai.id = sai.agenda_item_id
                           WHERE ai.agenda_id = ? AND NOT p.is_presiding
                           GROUP BY sai.agenda_item_id, p.id ORDER BY words DESC""", (ag["id"],)):
                    if r["iid"] in by_item:
                        by_item[r["iid"]].setdefault("speakers", []).append(
                            {"id": r["id"], "name": display_name(r["name"]), "color": r["color"], "party": r["party"],
                             "words": r["words"]})

            def mark(it: dict) -> bool:  # reached: it, or anything under it, was taken up or has a result noted
                it["reached"] = (any([mark(c) for c in it["children"]]) or it["taken_up"] or bool(it["result"])
                                 or bool(it.get("speakers")))
                return it["reached"]
            for it in ag["items"]:
                mark(it)
        for it in items:
            del it["top"]  # no cycles in what templates and JSON see
    return out


def meeting_days(conn: sqlite3.Connection) -> dict[str, dict]:
    """Every meeting by date ('YYYY-MM-DD', one meeting per day) with its parties' shares of the words spoken
    (presiding officers left out, as in the party clouds) and the ring segments drawn for them."""
    rows = conn.execute(
        """SELECT m.id, m.phase, m.meeting_id, m.meeting_date, m.title, m.episode, m.session_number,
                  s.party_id, pa.name AS party, pa.color, SUM(s.word_count) AS words,
                  COUNT(*) AS speeches, COUNT(DISTINCT s.person_id) AS people
           FROM meetings m
           JOIN speeches s ON s.meeting_id = m.id AND s.person_id IS NOT NULL
                          AND s.person_id NOT IN (SELECT id FROM persons WHERE is_presiding)
           LEFT JOIN parties pa ON pa.id = s.party_id
           GROUP BY m.id, s.party_id ORDER BY m.meeting_date, words DESC""").fetchall()
    days: dict[str, dict] = {}
    by_id: dict[int, dict] = {}
    for r in rows:
        d = days.setdefault(r["meeting_date"], {
            "id": r["id"], "date": r["meeting_date"], "title": r["title"], "episode": r["episode"], "session": r["session_number"],
            "video": f"https://asrs.parliament.go.th/video/{r['phase']}/{r['meeting_id']}/1",
            "parties": [], "no_party": 0, "words": 0, "speeches": 0})
        d["speeches"] += r["speeches"]
        if r["party_id"] is None:
            d["no_party"] += r["words"]
            continue
        d["words"] += r["words"]
        d["parties"].append({"id": r["party_id"], "name": r["party"], "words": r["words"],
                             "color": r["color"] if text_on(r["color"]) else OTHER_COLOR})
    # speakers per day across parties (a person counts once even if their party changed)
    for date, n in conn.execute(
            """SELECT m.meeting_date, COUNT(DISTINCT s.person_id) FROM meetings m JOIN speeches s ON s.meeting_id = m.id
               WHERE s.person_id IS NOT NULL AND s.person_id NOT IN (SELECT id FROM persons WHERE is_presiding)
               GROUP BY m.id"""):
        if date in days:
            days[date]["people"] = n
    # length of each meeting: the recorded clips added up (each ~5 min of wall clock), so breaks between the days
    # of a multi-day sitting don't count; a clip that runs past midnight wraps round
    for mid, secs, start, end in conn.execute(
            """SELECT meeting_id,
                      SUM((strftime('%s', '2000-01-01 ' || end_time) - strftime('%s', '2000-01-01 ' || start_time)
                           + 86400) % 86400),
                      (SELECT start_time FROM clips c2 WHERE c2.meeting_id = c.meeting_id ORDER BY seq LIMIT 1),
                      (SELECT end_time FROM clips c2 WHERE c2.meeting_id = c.meeting_id ORDER BY seq DESC LIMIT 1)
               FROM clips c WHERE start_time IS NOT NULL AND end_time IS NOT NULL GROUP BY meeting_id"""):
        by_id.setdefault(mid, {}).update(duration=secs or 0, start=(start or "")[:5], end=(end or "")[:5])
    agendas = meeting_agendas(conn)
    for d in days.values():
        d.update({"duration": 0, "start": None, "end": None}, **by_id.get(d["id"], {}))
        d["agenda"] = agendas.get(d["id"])
        d["days"] = d["agenda"]["days"] if d["agenda"] else 1
    for d in days.values():
        total = d["words"] or 1
        for p in d["parties"]:
            p["share"] = p["words"] / total
        big = [p for p in d["parties"] if p["share"] >= RING_MIN_SHARE]
        small = [p for p in d["parties"] if p["share"] < RING_MIN_SHARE]
        ring = big + ([{"words": sum(p["words"] for p in small), "color": OTHER_COLOR}] if small else [])
        d["ring"] = ring_segments(ring)
        y, m, dd = (int(x) for x in d["date"].split("-"))
        d["label"] = f"{dd} {THAI_MONTHS[m - 1]} {y + 543}"
        d["weekday"] = THAI_WEEKDAYS[datetime.date(y, m, dd).weekday()]
    return days


@app.route("/meetings/")
def meetings():
    """Calendar of meetings: one month per card, each meeting day ringed by the parties' shares of its words."""
    import calendar
    days = meeting_days(db())
    for d in days.values():  # for the list view: the day's top distinctive words, as on its own page
        d["top_words"] = [w for w, _, _ in meeting_terms_scored(d["id"], "distinctive")[:TOP_WORDS]]
    most = max((d["words"] for d in days.values()), default=0) or 1
    for d in days.values():  # calendar disc size: area in proportion to the day's words
        d["scale"] = max(DISC_MIN_SCALE, DISC_MAX_SCALE * math.sqrt(d["words"] / most))
    legend: dict[int, dict] = {}
    for d in days.values():
        for p in d["parties"]:
            lg = legend.setdefault(p["id"], {"id": p["id"], "name": p["name"], "color": p["color"], "words": 0})
            lg["words"] += p["words"]
    months = []
    cal = calendar.Calendar(firstweekday=6)  # weeks start on Sunday, as on Thai calendars
    for ym in sorted({d[:7] for d in days}, reverse=True):  # newest month first
        y, m = (int(x) for x in ym.split("-"))
        weeks = [[(day, days.get(f"{ym}-{day:02d}") if day else None) for day in week]
                 for week in cal.monthdayscalendar(y, m)]
        months.append({"name": f"{THAI_MONTHS[m - 1]} {y + 543}", "weeks": weeks,
                       "count": sum(1 for d in days if d.startswith(ym))})
    dates = sorted(days)
    return render_template("meetings.html", months=months, meetings=[days[d] for d in reversed(dates)],
                           legend=sorted(legend.values(), key=lambda x: -x["words"]),
                           first=dates[0] if dates else None, last=dates[-1] if dates else None,
                           other_color=OTHER_COLOR, min_share=RING_MIN_SHARE)


@app.route("/meeting/<date>/")
def meeting(date: str):
    """One day's meeting: its word cloud, the parties' shares of its words, and its transcripts."""
    days = meeting_days(db())
    if date not in days:
        abort(404)
    dates = sorted(days)
    i = dates.index(date)
    # one bubble per speaker (area = words that day), grouped by party; presiding officers left out, as in the pie
    rows = db().execute(
        """SELECT p.id, p.name, s.party_id, pa.name AS party, pa.color, SUM(s.word_count) AS words
           FROM speeches s JOIN meetings m ON m.id = s.meeting_id JOIN persons p ON p.id = s.person_id
           LEFT JOIN parties pa ON pa.id = s.party_id
           WHERE m.meeting_date = ? AND NOT p.is_presiding
           GROUP BY p.id, s.party_id ORDER BY words DESC""", (date,)).fetchall()
    bubbles = [bubble(display_name(r["name"]), r["words"], r["color"], url_for("mp", pid=r["id"]),
                      sub=f"{r['words']:,} คำ", group=r["party"] or "ไม่ระบุพรรค",
                      group_color=r["color"] if text_on(r["color"]) else None,
                      group_url=url_for("party", party_id=r["party_id"]) if r["party_id"] else None)
               for r in rows]
    # per-speaker key words that day: same term filters and TF-IDF (over meetings) as the meeting cloud
    ws = app.config["WORD_STATS"]
    terms: dict[int, list] = {}
    for r in db().execute(
            """SELECT s.person_id, t.id AS tid, t.term, SUM(st.count) AS n
               FROM speeches s JOIN speech_terms st ON st.speech_id = s.id JOIN terms t ON t.id = st.term_id
               WHERE s.meeting_id = ? AND t.is_stopword = 0 GROUP BY s.person_id, t.id""", (days[date]["id"],)):
        if r["n"] < 2 or r["term"] in ws["party_skip"] or not CLOUD_TERM_RE.match(r["term"]):
            continue
        w = r["n"] * math.log(ws["n_meetings"] / ws["meeting_df"].get(r["tid"], 1))
        if w > 0:
            terms.setdefault(r["person_id"], []).append((w, r["term"]))
    speakers = []
    for r in rows:
        top = sorted(terms.get(r["id"], []), reverse=True)[:TOP_WORDS]
        speakers.append({"id": r["id"], "name": display_name(r["name"]), "party": r["party"], "party_id": r["party_id"],
                         "color": r["color"], "words": r["words"], "keywords": [t for _, t in top]})
    m = days[date]
    m["agenda"] = meeting_agendas(db(), m["id"]).get(m["id"])  # with the whole agenda tree
    return render_template("meeting.html", m=m, other_color=OTHER_COLOR, min_share=RING_MIN_SHARE,
                           bubbles=bubbles, speakers=speakers,
                           prev=days[dates[i - 1]] if i > 0 else None,
                           next=days[dates[i + 1]] if i + 1 < len(dates) else None)


@app.route("/api/meeting/<date>/speeches.json")
def meeting_speeches(date: str):
    """Every speech of one day's meeting, in the order spoken; same fields as a party's speeches.json."""
    rows = db().execute(
        """SELECT m.meeting_date AS date, m.title, s.start_clock AS clock, s.word_count AS words,
                  s.first_clip_seq AS clip, s.first_start_sec AS start, m.phase, m.meeting_id AS meeting,
                  s.speaker_source AS source, s.speaker_label AS label, s.person_id AS pid, p.name AS name, s.party_id AS pt, s.text,
                  s.breaks AS b
           FROM speeches s JOIN meetings m ON m.id = s.meeting_id LEFT JOIN persons p ON p.id = s.person_id
           WHERE m.meeting_date = ? ORDER BY s.ordinal""", (date,)).fetchall()
    if not rows:
        abort(404)
    out = []
    for r in rows:
        item = {k: r[k] for k in r.keys() if r[k] is not None}
        if r["name"]:
            item["name"] = display_name(r["name"])
        out.append(item)
    return jsonify(out)


@app.route("/api/meeting/<date>/cloud-<mode>.json")
def meeting_cloud(date: str, mode: str):
    """mode=distinctive (default): words that set this day apart — count × log(N meetings / meetings using it);
    mode=frequent: raw counts. Presiding officers left out, and names of people, provinces and parties."""
    if mode not in MEETING_CLOUD_MODES:
        abort(404)
    mid = db().execute("SELECT id FROM meetings WHERE meeting_date = ?", (date,)).fetchone()
    if not mid:
        abort(404)
    return jsonify([list(x) for x in meeting_terms_scored(mid[0], mode)[:120]])


def meeting_terms_scored(meeting_id: int, mode: str) -> list[tuple[str, float, int]]:
    """(word, weight, count) for one meeting's cloud, best first (see meeting_cloud)."""
    rows = db().execute(
        """SELECT t.id, t.term, mt.count AS n FROM meeting_terms mt JOIN terms t ON t.id = mt.term_id
           WHERE mt.meeting_id = ? AND t.is_stopword = 0""", (meeting_id,)).fetchall()
    ws = app.config["WORD_STATS"]
    scored = []
    for r in rows:
        term = r["term"]
        if r["n"] < 2 or term in ws["party_skip"] or not CLOUD_TERM_RE.match(term):
            continue
        weight = (r["n"] * math.log(ws["n_meetings"] / ws["meeting_df"].get(r["id"], 1)) if mode == "distinctive"
                  else r["n"])
        if weight > 0:
            scored.append((term, round(weight, 2), r["n"]))
    scored.sort(key=lambda x: -x[1])
    return scored


@app.route("/mp/<int:pid>/")
def mp(pid: int):
    conn = db()
    person = conn.execute("SELECT id, name, is_presiding FROM persons WHERE id=?", (pid,)).fetchone()
    if not person:
        abort(404)
    roles = person_roles(conn, pid)
    stats = conn.execute(
        """SELECT COUNT(*) AS speeches, SUM(s.word_count) AS words, COUNT(DISTINCT s.meeting_id) AS meetings,
                  MIN(m.meeting_date) AS first, MAX(m.meeting_date) AS last
           FROM speeches s JOIN meetings m ON m.id = s.meeting_id WHERE s.person_id=?""", (pid,)).fetchone()
    parties = conn.execute(
        """SELECT pa.id, pa.name, pa.color, COUNT(*) AS n, MAX(m.meeting_date) AS last FROM speeches s
           JOIN parties pa ON pa.id = s.party_id JOIN meetings m ON m.id = s.meeting_id
           WHERE s.person_id=? GROUP BY pa.id ORDER BY last DESC""", (pid,)).fetchall()
    province = conn.execute(
        """SELECT province FROM speeches WHERE person_id=? AND province IS NOT NULL
           GROUP BY province ORDER BY COUNT(*) DESC LIMIT 1""", (pid,)).fetchone()

    total_meetings = conn.execute(
        "SELECT COUNT(DISTINCT meeting_id) FROM speeches WHERE person_id IS NOT NULL").fetchone()[0]
    return render_template("mp.html", person=person, roles=roles, stats=stats, parties=parties,
                           total_meetings=total_meetings,
                           ranks=person_ranks(conn, pid),
                           top_words=app.config["WORD_STATS"]["top_words"].get(pid, []),
                           agenda=spoken_agenda(conn, "s.person_id = ?", (pid,)),
                           province=province[0] if province else None)


def speech_agenda_join(conn: sqlite3.Connection) -> tuple[str, str]:
    """(column, join) that add `a`: the agenda item ids a speech was linked to, comma-separated (always NULL on a
    database built before speech_agenda_items existed)."""
    if not has_table(conn, "speech_agenda_items"):
        return "NULL AS a", ""
    return ("sa.ids AS a", "LEFT JOIN (SELECT speech_id, GROUP_CONCAT(agenda_item_id) AS ids FROM speech_agenda_items"
                           " GROUP BY speech_id) sa ON sa.speech_id = s.id")


def speech_json(r: sqlite3.Row) -> dict:
    """A speeches.json entry: non-null fields only, with `a` as a list of agenda item ids."""
    item = {k: r[k] for k in r.keys() if r[k] is not None}
    if "a" in item:
        item["a"] = [int(x) for x in item["a"].split(",")]
    return item


@app.route("/api/mp/<int:pid>/speeches.json")
def mp_speeches(pid: int):
    """All of a person's speeches, newest first — searched and paged in the browser (static/speeches.js).
    `b` holds the word boundaries of `text`, so the browser's search matches whole words; `a` the agenda items the
    speech was linked to (the "วาระที่อภิปราย" list expands to them, static/agenda-list.js)."""
    conn = db()
    col, join = speech_agenda_join(conn)
    rows = conn.execute(
        f"""SELECT m.meeting_date AS date, m.title, s.start_clock AS clock, s.word_count AS words,
                  s.first_clip_seq AS clip, s.first_start_sec AS start, m.phase, m.meeting_id AS meeting,
                  s.speaker_source AS source, s.speaker_label AS label, s.party_id AS pt, s.text, s.breaks AS b, {col}
           FROM speeches s JOIN meetings m ON m.id = s.meeting_id {join}
           WHERE s.person_id = ? ORDER BY m.meeting_date DESC, s.ordinal""", (pid,)).fetchall()
    if not rows and not conn.execute("SELECT 1 FROM persons WHERE id=?", (pid,)).fetchone():
        abort(404)
    return jsonify([speech_json(r) for r in rows])


@app.route("/api/party/<int:party_id>/speeches.json")
def party_speeches(party_id: int):
    """Every speech made under this party, newest first — all its members together; searched and paged in the browser
    (static/speeches.js). Same fields as an MP's speeches.json plus the speaker: `pid` (person id) and `name`."""
    conn = db()
    col, join = speech_agenda_join(conn)
    rows = conn.execute(
        f"""SELECT m.meeting_date AS date, m.title, s.start_clock AS clock, s.word_count AS words,
                  s.first_clip_seq AS clip, s.first_start_sec AS start, m.phase, m.meeting_id AS meeting,
                  s.speaker_source AS source, s.speaker_label AS label, s.person_id AS pid, p.name AS name, s.party_id AS pt, s.text,
                  s.breaks AS b, {col}
           FROM speeches s JOIN meetings m ON m.id = s.meeting_id JOIN persons p ON p.id = s.person_id {join}
           WHERE s.party_id = ? ORDER BY m.meeting_date DESC, s.ordinal""", (party_id,)).fetchall()
    if not rows and not conn.execute("SELECT 1 FROM parties WHERE id=?", (party_id,)).fetchone():
        abort(404)
    out = []
    for r in rows:
        item = speech_json(r)
        item["name"] = display_name(r["name"])
        out.append(item)
    return jsonify(out)


@app.route("/parties/")
def parties():
    conn = db()
    total_words = conn.execute("SELECT SUM(word_count) FROM speeches WHERE person_id IS NOT NULL").fetchone()[0]
    rows = conn.execute(
        """SELECT pa.id, pa.name, pa.color, COUNT(DISTINCT s.person_id) AS members, COUNT(*) AS speeches,
                  SUM(s.word_count) AS words, COUNT(DISTINCT s.meeting_id) AS meetings
           FROM parties pa JOIN speeches s ON s.party_id = pa.id
           GROUP BY pa.id ORDER BY words DESC""").fetchall()
    bubbles = [bubble(r["name"], r["words"], r["color"], url_for("party", party_id=r["id"]),
                      sub=f"{r['words']:,} คำ") for r in rows]
    return render_template("parties.html", parties=rows, total_words=total_words, bubbles=bubbles)


def party_ranks(conn: sqlite3.Connection, party_id: int) -> dict[str, dict[str, int]]:
    """Where a party stands among all parties on each stat shown on its page (same definitions as the page):
    {stat: {"rank": 1-based, parties with the same value share it, "of": number of parties,
            "tied": parties with this very value, itself included}}."""
    rows = conn.execute(
        """SELECT party_id, COUNT(*) AS speeches, SUM(word_count) AS words,
                  COUNT(DISTINCT meeting_id) AS meetings, COUNT(DISTINCT person_id) AS members
           FROM speeches WHERE party_id IS NOT NULL GROUP BY party_id""").fetchall()
    mine = next((r for r in rows if r["party_id"] == party_id), None)
    if mine is None:
        return {}
    stats = {"speeches": lambda r: r["speeches"], "words": lambda r: r["words"], "meetings": lambda r: r["meetings"],
             "words_per_member": lambda r: round(r["words"] / r["members"])}  # rounded as displayed, so ties match
    ranks = {}
    for name, value in stats.items():
        values, own = [value(r) for r in rows], value(mine)
        ranks[name] = {"rank": 1 + sum(v > own for v in values), "of": len(values), "tied": sum(v == own for v in values)}
    return ranks


@app.route("/party/<int:party_id>/")
def party(party_id: int):
    conn = db()
    p = conn.execute("SELECT id, name, color FROM parties WHERE id=?", (party_id,)).fetchone()
    if not p:
        abort(404)
    stats = conn.execute(
        """SELECT COUNT(DISTINCT s.person_id) AS members, COUNT(*) AS speeches, SUM(s.word_count) AS words,
                  COUNT(DISTINCT s.meeting_id) AS meetings, MIN(m.meeting_date) AS first, MAX(m.meeting_date) AS last
           FROM speeches s JOIN meetings m ON m.id = s.meeting_id WHERE s.party_id=?""", (party_id,)).fetchone()
    house = conn.execute(
        "SELECT COUNT(*) AS speeches, SUM(word_count) AS words, COUNT(DISTINCT meeting_id) AS meetings "
        "FROM speeches WHERE person_id IS NOT NULL").fetchone()
    members = conn.execute(
        f"""WITH {LATEST_PARTY_CTE.strip()},
            here AS (
              SELECT s.person_id, COUNT(*) AS speeches, SUM(s.word_count) AS words,
                     COUNT(DISTINCT s.meeting_id) AS meetings,
                     (SELECT province FROM speeches x WHERE x.person_id = s.person_id AND x.party_id = s.party_id
                        AND province IS NOT NULL GROUP BY province ORDER BY COUNT(*) DESC LIMIT 1) AS province
              FROM speeches s WHERE s.party_id = ? GROUP BY s.person_id)
            SELECT p.id, p.name, p.is_presiding, h.province, h.speeches, h.words, h.meetings,
                   CASE WHEN l.party_id <> ? THEN l.party END AS now_party,
                   CASE WHEN l.party_id <> ? THEN l.party_id END AS now_party_id,
                   CASE WHEN l.party_id <> ? THEN l.party_color END AS now_party_color
            FROM here h JOIN persons p ON p.id = h.person_id
            LEFT JOIN latest l ON l.person_id = h.person_id AND l.rn = 1
            ORDER BY h.words DESC""", (party_id, party_id, party_id, party_id)).fetchall()
    # one bubble per speaker, area = words spoken for this party, in the party's colour
    bubbles = [bubble(m["name"], m["words"], p["color"], url_for("mp", pid=m["id"]), sub=f"{m['words']:,} คำ")
               for m in members]
    agenda = spoken_agenda(conn, "s.party_id = ? AND s.person_id NOT IN (SELECT id FROM persons WHERE is_presiding)",
                           (party_id,), with_people=True)
    return render_template("party.html", party=p, stats=stats, house=house, ranks=party_ranks(conn, party_id), agenda=agenda,
                           members=members, bubbles=bubbles, top_words=app.config["WORD_STATS"]["top_words"])


# ───────────────────────────────────────────────────────────── word-cloud APIs


def _cloud_rows(where: str, arg: int) -> list[sqlite3.Row]:
    return db().execute(
        f"""SELECT t.id, t.term, SUM(mt.count) AS n, SUM(mt.speeches) AS sp FROM member_terms mt JOIN terms t ON t.id = mt.term_id
            WHERE {where} AND t.is_stopword = 0 GROUP BY t.id""", (arg,)).fetchall()


@app.route("/api/mp/<int:pid>/cloud-<mode>.json")
def mp_cloud(pid: int, mode: str):
    """[[word, weight, count], …] — mode=distinctive (default): count × log(N speakers / speakers using it);
    mode=tfidf: count is the number of the MP's speeches using the word (repeats within one speech count once),
    × log(N speeches / speeches using it); mode=frequent: raw counts."""
    if mode not in MP_CLOUD_MODES:
        abort(404)
    person = db().execute("SELECT name FROM persons WHERE id=?", (pid,)).fetchone()
    if not person:
        abort(404)
    rows = [(r["id"], r["term"], r["n"], r["sp"]) for r in _cloud_rows("mt.person_id = ?", pid)]
    scored = mp_terms_scored(rows, person["name"], mode, app.config["WORD_STATS"])
    return jsonify([list(x) for x in scored[:120]])


def mp_terms_scored(rows: list[tuple], name: str, mode: str, ws: dict) -> list[tuple[str, float, int]]:
    """(word, weight, count) for one person's cloud, best first (see mp_cloud).
    rows: (term_id, term, count, speeches) per term, stopwords already left out."""
    own_name = set(strip_titles(name).split())
    min_count = 2 if len(rows) > 300 else 1
    scored = []
    for tid, term, n, sp in rows:
        if n < min_count or term in own_name or not CLOUD_TERM_RE.match(term):
            continue
        if mode == "distinctive":
            weight = n * math.log(ws["n_people"] / ws["spread"].get(tid, 1))
        elif mode == "tfidf":
            if sp < min_count:
                continue
            weight = sp * math.log(ws["n_speeches"] / ws["speech_df"].get(tid, 1))
        else:
            weight = n
        if weight > 0:
            scored.append((term, round(weight, 2), sp if mode == "tfidf" else n))
    scored.sort(key=lambda x: -x[1])
    return scored


@app.route("/api/party/<int:party_id>/cloud-<mode>.json")
def party_cloud(party_id: int, mode: str):
    """mode=distinctive (default): words that set the party apart from other parties' MPs, scored by
    weighted log-odds with an informative Dirichlet prior (Monroe, Colaresi & Quinn 2008) — a z-score that
    balances how over-represented a word is against how much evidence there is; mode=tfidf: number of the party's
    mode=distinctive-speech: the same log-odds, but counting the speeches that use a word instead of its occurrences
    (repeats within one speech count once), on both sides; mode=frequent: raw counts.
    Presiding officers' speech (mostly procedure) is left out, as are names of people, provinces and parties."""
    if mode not in PARTY_CLOUD_MODES:
        abort(404)
    if not db().execute("SELECT 1 FROM parties WHERE id=?", (party_id,)).fetchone():
        abort(404)
    rows = _cloud_rows("mt.party_id = ? AND mt.person_id NOT IN (SELECT id FROM persons WHERE is_presiding)",
                       party_id)
    ws = app.config["WORD_STATS"]
    per_speech = mode == "distinctive-speech"
    totals, grand = ((ws["party_speech_totals"], ws["party_speech_grand_total"]) if per_speech
                     else (ws["party_totals"], ws["party_grand_total"]))
    col = "sp" if per_speech else "n"
    n_party = sum(r[col] for r in rows) or 1
    n_rest = max(grand - n_party, 1)
    a0 = 5000  # prior strength (pseudo-words)
    min_count = 5 if n_party > 50_000 else 2
    scored = []
    for r in rows:
        term, y_i = r["term"], r[col]
        if y_i < min_count or term in ws["party_skip"] or not CLOUD_TERM_RE.match(term):
            continue
        if mode != "frequent":
            total = totals.get(r["id"], y_i)
            y_j, a_w = total - y_i, a0 * total / grand
            delta = (math.log((y_i + a_w) / (n_party + a0 - y_i - a_w))
                     - math.log((y_j + a_w) / (n_rest + a0 - y_j - a_w)))
            weight = delta / math.sqrt(1 / (y_i + a_w) + 1 / (y_j + a_w))
        else:
            weight = y_i
        if weight > 0:
            scored.append((term, round(weight, 2), y_i))
    scored.sort(key=lambda x: -x[1])
    return jsonify([list(x) for x in scored[:120]])


RELOAD = "--no-reload" not in sys.argv  # hot reload: restarts on .py edits, templates re-read per request


def main() -> None:
    if not DB_PATH.exists():
        sys.exit(f"{DB_PATH} not found — run build_db.py first.")
    # The reloader re-runs this script in a child process; only the child serves, so only it loads the stats.
    if os.environ.get("WERKZEUG_RUN_MAIN") == "true" or not RELOAD:
        print("Loading word statistics ...", flush=True)
        app.config["WORD_STATS"] = load_word_stats()
    # Both: the env already exists (globals above), so the config key alone is ignored; without the key,
    # app.run(debug=False) resets the env's flag to False.
    app.config["TEMPLATES_AUTO_RELOAD"] = True
    app.jinja_env.auto_reload = True
    app.run(host="127.0.0.1", port=5000, debug=False, use_reloader=RELOAD)


if __name__ == "__main__":
    main()
