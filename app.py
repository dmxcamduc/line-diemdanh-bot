"""
Bot LINE điểm danh có deadline – đếm ai trễ / ai chưa điểm danh.

Lệnh trong nhóm:
  /diemdanh <tên việc> <HH:MM>            tạo điểm danh, hạn hôm nay (hoặc ngày mai nếu giờ đã qua)
  /diemdanh <tên việc> <dd/mm HH:MM>      hạn vào ngày cụ thể
  /ketqua                                 xem tình hình đợt điểm danh mới nhất
  /baocao [tuan|thang|tatca]              bảng xếp hạng số lần trễ / vắng
  /thanhvien                              danh sách thành viên bot đang theo dõi
  /xoatv <tên>                            bỏ một người khỏi danh sách theo dõi
  /huongdan                               xem hướng dẫn

Điểm danh: trả lời "có", "xong", "ok", "done", "+1", "đã nộp"... hoặc gửi ảnh.
Nếu có ANTHROPIC_API_KEY, AI sẽ hiểu cả câu tự nhiên như "em nộp rồi nha anh".
"""
import base64
import hashlib
import hmac
import json
import os
import re
import sqlite3
import threading
import time
import unicodedata
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests
from flask import Flask, abort, request

# ----------------------------------------------------------------- cấu hình
LINE_CHANNEL_SECRET = os.environ.get("LINE_CHANNEL_SECRET", "").strip()
LINE_CHANNEL_ACCESS_TOKEN = os.environ.get("LINE_CHANNEL_ACCESS_TOKEN", "").strip()
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "").strip()
AI_MODEL = os.environ.get("AI_MODEL", "claude-haiku-5-5")
VISION_MODEL = os.environ.get("VISION_MODEL", "claude-sonnet-5-5")   # đọc bảng số liệu trong ảnh (trả phí)
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()                 # Google Gemini – có gói miễn phí
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-flash-latest")
TZ = ZoneInfo(os.environ.get("TIMEZONE", "Asia/Ho_Chi_Minh"))
DB_PATH = os.environ.get("DB_PATH", "data/diemdanh.db").strip() or "data/diemdanh.db"  # bỏ khoảng trắng thừa

LINE_API = "https://api.line.me/v2/bot"

app = Flask(__name__)
_db_lock = threading.Lock()


# ----------------------------------------------------------------- database
def db():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with _db_lock, db() as c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS members (
                group_id TEXT, user_id TEXT, name TEXT,
                first_seen TEXT, active INTEGER DEFAULT 1,
                PRIMARY KEY (group_id, user_id));
            CREATE TABLE IF NOT EXISTS sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                group_id TEXT, title TEXT, created_by TEXT,
                created_at TEXT, deadline TEXT, announced INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS groups (
                group_id TEXT PRIMARY KEY, ks_enabled INTEGER DEFAULT 0,
                ks_time TEXT DEFAULT '07:30', ks_date TEXT, ks_user TEXT);
            CREATE TABLE IF NOT EXISTS managers (
                group_id TEXT, user_id TEXT, PRIMARY KEY (group_id, user_id));
            CREATE TABLE IF NOT EXISTS ks_history (
                group_id TEXT, user_id TEXT, date TEXT);
            CREATE TABLE IF NOT EXISTS schedules (
                id INTEGER PRIMARY KEY AUTOINCREMENT, group_id TEXT, hm TEXT, text TEXT,
                last_date TEXT, pending_date TEXT);
            CREATE TABLE IF NOT EXISTS notes (
                group_id TEXT, key TEXT, label TEXT, text TEXT, image TEXT, updated TEXT,
                PRIMARY KEY (group_id, key));
            CREATE TABLE IF NOT EXISTS reports (
                group_id TEXT PRIMARY KEY, data TEXT, at TEXT);
            CREATE TABLE IF NOT EXISTS checkins (
                session_id INTEGER, user_id TEXT, at TEXT, note TEXT,
                PRIMARY KEY (session_id, user_id));
            """
        )
        for tbl, col in (("sessions", "assignees TEXT"), ("sessions", "last_remind TEXT"),
                         ("groups", "img_off INTEGER DEFAULT 0"), ("groups", "push_final INTEGER DEFAULT 0")):
            try:
                c.execute(f"ALTER TABLE {tbl} ADD COLUMN {col}")
            except sqlite3.OperationalError:
                pass   # đã có cột


def now():
    return datetime.now(TZ)


def iso(dt):
    return dt.isoformat(timespec="seconds")


def parse_iso(s):
    return datetime.fromisoformat(s)


# ----------------------------------------------------------------- LINE API
def line_headers():
    return {"Authorization": f"Bearer {LINE_CHANNEL_ACCESS_TOKEN}",
            "Content-Type": "application/json"}


_ctx = threading.local()
PUSH_MODE = os.environ.get("PUSH_MODE", "0") == "1"   # 1 = tự gửi đúng giờ (tốn hạn mức tin LINE)


def _send_reply(token, messages):
    if messages:
        requests.post(f"{LINE_API}/message/reply", headers=line_headers(), timeout=10,
                      json={"replyToken": token, "messages": messages[:5]})


def reply(token, text):
    msgs = [{"type": "text", "text": text[:4900]}]
    if getattr(_ctx, "token", None) == token and not getattr(_ctx, "used", True):
        _ctx.used = True
        msgs += due_notices(_ctx.group_id)      # gửi kèm nhắc nhở đến hạn (miễn phí)
    _send_reply(token, msgs)


def mention_msg(template, user_ids):
    """Tin nhắn có tag thật (LINE textV2). template chứa {TAGS} (tag tất cả) hoặc {L0},{L1}... (từng người)."""
    if "{L0}" in template:
        safe = re.sub(r"\{L(\d+)\}", lambda m: "\x00" + m.group(1) + "\x01", template)
        safe = safe.replace("{", "(").replace("}", ")")
        text = re.sub("\x00(\\d+)\x01", lambda m: "{u" + m.group(1) + "}", safe)
        return {"type": "textV2", "text": text[:4900],
                "substitution": {f"u{i}": {"type": "mention", "mentionee": {"type": "user", "userId": u}}
                                 for i, u in enumerate(user_ids)}}
    keys = [f"u{i}" for i in range(len(user_ids))]
    safe = template.replace("{TAGS}", "\x00").replace("{", "(").replace("}", ")")   # textV2 dành {} cho tag
    text = safe.replace("\x00", " ".join("{" + k + "}" for k in keys))
    return {"type": "textV2", "text": text[:4900],
            "substitution": {k: {"type": "mention", "mentionee": {"type": "user", "userId": u}}
                             for k, u in zip(keys, user_ids)}}


def push(to, text):
    try:
        r = requests.post(f"{LINE_API}/message/push", headers=line_headers(), timeout=10,
                          json={"to": to, "messages": [{"type": "text", "text": text[:4900]}]})
        if getattr(r, "status_code", 200) >= 300:
            print("push failed:", r.status_code, getattr(r, "text", "")[:200])
            return False
        return True
    except requests.RequestException as e:
        print("push error:", e)
        return False


# Lịch mặc định cài sẵn (không cần gõ lệnh): (tên nhóm chứa..., giờ, nội dung)
DEFAULT_SCHEDULES = [
    ("282 Truong Chinh", "22:45", "Hết giờ làm việc chúc team ngủ ngon mai cố gắng đạt mục tiêu nhé"),
]
# Nhóm tự bật "báo đúng giờ hạn chót" (tag người chưa điểm danh) – chỉ những nhóm này
PUSH_FINAL_GROUPS = ["1616 DMCL"]
_checked_groups = set()


def group_name(group_id):
    try:
        r = requests.get(f"{LINE_API}/group/{group_id}/summary", headers=line_headers(), timeout=10)
        if getattr(r, "status_code", 200) < 300:
            return r.json().get("groupName", "")
    except Exception:
        pass
    return ""


def ensure_default_schedules():
    """Tự đặt lịch mặc định cho nhóm có tên khớp (chỉ 1 lịch, không trùng)."""
    with _db_lock, db() as c:
        gids = [r["group_id"] for r in c.execute("SELECT group_id FROM groups")]
    for gid in gids:
        if gid in _checked_groups:
            continue
        name = strip_accents(group_name(gid))
        if not name:
            continue                      # chưa lấy được tên, thử lại lần sau
        _checked_groups.add(gid)
        if any(strip_accents(k) in name for k in PUSH_FINAL_GROUPS):
            with _db_lock, db() as c:
                c.execute("UPDATE groups SET push_final=1 WHERE group_id=?", (gid,))
        for key, hm, text in DEFAULT_SCHEDULES:
            if strip_accents(key) not in name:
                continue
            with _db_lock, db() as c:
                if c.execute("SELECT 1 FROM schedules WHERE group_id=? AND hm=? AND text=?",
                             (gid, hm, text)).fetchone():
                    continue
                n = now()
                last = n.strftime("%Y-%m-%d") if n.strftime("%H:%M") > hm else None
                c.execute("INSERT INTO schedules (group_id,hm,text,last_date) VALUES (?,?,?,?)",
                          (gid, hm, text, last))
                print("default schedule added for", gid)


def run_final_pushes():
    """Nhóm bật /baodunggio: đúng giờ hạn chót bot tự gửi (tag người chưa điểm danh).
    Gửi lỗi (hết hạn mức) -> để nguyên, bot sẽ gửi kèm tin nhắn kế tiếp."""
    with _db_lock, db() as c:
        due = c.execute("SELECT s.* FROM sessions s JOIN groups g ON g.group_id=s.group_id "
                        "WHERE g.push_final=1 AND s.announced=0 AND s.deadline<=?", (iso(now()),)).fetchall()
    for s in due:
        if push_msgs(s["group_id"], [final_message(s)]):
            with _db_lock, db() as c:
                c.execute("UPDATE sessions SET announced=1 WHERE id=?", (s["id"],))


def run_schedules():
    """Tin nhắn hằng ngày đúng giờ (push). Nếu hết hạn mức tin -> gửi kèm tin nhắn kế tiếp trong ngày."""
    n = now()
    today, hm = n.strftime("%Y-%m-%d"), n.strftime("%H:%M")
    with _db_lock, db() as c:
        due = c.execute("SELECT * FROM schedules WHERE (last_date IS NULL OR last_date<>?) AND hm<=?",
                        (today, hm)).fetchall()
    for sc in due:
        h, m = map(int, sc["hm"].split(":"))
        late = (n - n.replace(hour=h, minute=m, second=0, microsecond=0)).total_seconds()
        with _db_lock, db() as c:
            c.execute("UPDATE schedules SET last_date=? WHERE id=?", (today, sc["id"]))
        if late > 3600:            # bot khởi động lại quá trễ -> bỏ qua hôm nay
            continue
        if not push(sc["group_id"], sc["text"]):
            with _db_lock, db() as c:
                c.execute("UPDATE schedules SET pending_date=? WHERE id=?", (today, sc["id"]))


def get_name(group_id, user_id):
    try:
        r = requests.get(f"{LINE_API}/group/{group_id}/member/{user_id}",
                         headers=line_headers(), timeout=10)
        if r.ok:
            return r.json().get("displayName") or user_id[-6:]
    except requests.RequestException:
        pass
    return "Thành viên " + user_id[-4:]


def verify_signature(body: bytes, signature: str) -> bool:
    mac = hmac.new(LINE_CHANNEL_SECRET.encode(), body, hashlib.sha256).digest()
    return hmac.compare_digest(base64.b64encode(mac).decode(), signature or "")


# ----------------------------------------------------------------- thành viên
def remember_member(group_id, user_id, refresh_name=False):
    with _db_lock, db() as c:
        row = c.execute("SELECT name, active FROM members WHERE group_id=? AND user_id=?",
                        (group_id, user_id)).fetchone()
    if row and not refresh_name:
        return row["name"]
    name = get_name(group_id, user_id)
    with _db_lock, db() as c:
        if row:
            c.execute("UPDATE members SET name=? WHERE group_id=? AND user_id=?",
                      (name, group_id, user_id))
        else:
            c.execute("INSERT INTO members VALUES (?,?,?,?,1)",
                      (group_id, user_id, name, iso(now())))
    return name


def member_name(group_id, user_id):
    with _db_lock, db() as c:
        r = c.execute("SELECT name FROM members WHERE group_id=? AND user_id=?", (group_id, user_id)).fetchone()
    return r["name"] if r else remember_member(group_id, user_id)


def active_members(group_id):
    with _db_lock, db() as c:
        return c.execute("SELECT * FROM members WHERE group_id=? AND active=1 ORDER BY name",
                         (group_id,)).fetchall()


# ----------------------------------------------------------------- phân tích lệnh
def strip_accents(s):
    s = unicodedata.normalize("NFD", s.lower()).replace("đ", "d")
    return "".join(ch for ch in s if unicodedata.category(ch) != "Mn").strip()


CHECKIN_WORDS = {"co", "xong", "ok", "oke", "okay", "done", "+1", "da xong", "xong roi",
                 "da nop", "nop roi", "da gui", "gui roi", "co mat", "diem danh", "dd",
                 "hoan thanh", "da hoan thanh", "roger", "yes", "x", "v"}


def is_simple_checkin(text):
    t = strip_accents(text).rstrip(".!ạa ").strip()
    t = re.sub(r"\s+", " ", t)
    return t in CHECKIN_WORDS or t.rstrip(" a") in CHECKIN_WORDS


def ai_is_checkin(text, title):
    """Hỏi AI xem tin nhắn có phải là xác nhận điểm danh/hoàn thành không."""
    if not ANTHROPIC_API_KEY or len(text) > 200:
        return False
    prompt = (
        f'Nhóm chat đang điểm danh cho việc: "{title}". Một thành viên nhắn: "{text}".\n'
        "Tin nhắn này có phải là người đó xác nhận đã điểm danh / đã có mặt / đã hoàn thành "
        "hoặc đã nộp việc đó không? Chỉ trả lời đúng một từ: YES hoặc NO."
    )
    try:
        r = requests.post(
            "https://api.anthropic.com/v1/messages", timeout=15,
            headers={"x-api-key": ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01",
                     "content-type": "application/json"},
            json={"model": AI_MODEL, "max_tokens": 5,
                  "messages": [{"role": "user", "content": prompt}]})
        r.raise_for_status()
        answer = "".join(b.get("text", "") for b in r.json().get("content", []))
        return answer.strip().upper().startswith("YES")
    except Exception as e:  # AI lỗi thì bỏ qua, không làm hỏng bot
        print("AI error:", e)
        return False


# --- Tự hiểu tin nhắn giao việc: "Leader push trc 9h", "nộp báo cáo trước 17h30", "hạn 8:00 sáng mai"
DEADLINE_RE = re.compile(
    r"\b(?:truoc|trc|tr|han|deadline|before|cham nhat)\s*(?:luc\s*)?"
    r"(\d{1,2})\s*(?:h|g|gio|:)\s*(\d{2})?",
)


def auto_deadline(text):
    """Trả về (title, deadline) nếu tin nhắn là giao việc có hạn chót, ngược lại (None, None)."""
    t = strip_accents(text)
    m = DEADLINE_RE.search(t)
    if not m:
        return ai_deadline(text)
    h, mi = int(m.group(1)), int(m.group(2) or 0)
    if ("chieu" in t or "toi" in t) and h < 12:
        h += 12
    if not (0 <= h <= 23 and 0 <= mi <= 59):
        return None, None
    n = now()
    dl = n.replace(hour=h, minute=mi, second=0, microsecond=0)
    if "mai" in t.split() or "ngay mai" in t:
        dl += timedelta(days=1)
    elif dl <= n:
        dl += timedelta(days=1)
    return clean_title(text), dl


def clean_title(text):
    text = re.sub(r"https?://\S+", "", text)                 # bỏ link
    lines = [l for l in text.splitlines() if DEADLINE_RE.search(strip_accents(l))]
    text = lines[0] if lines else text                      # lấy dòng có giờ hạn chót
    title = re.sub(r"@\S+", "", text)          # bỏ phần tag tên
    title = re.sub(r"\s+", " ", title).strip()
    return (title[:60] + "…") if len(title) > 60 else (title or "Điểm danh")


def ai_deadline(text):
    """Dùng AI cho câu khó (chỉ khi có API key và câu có dạng giờ)."""
    if not ANTHROPIC_API_KEY or len(text) > 300:
        return None, None
    if not re.search(r"\d{1,2}\s*(h|g|giờ|gio|:)", text.lower()):
        return None, None
    n = now()
    prompt = (
        f"Bây giờ là {n.strftime('%H:%M ngày %d/%m/%Y')}. Tin nhắn trong nhóm làm việc: \"{text}\"\n"
        "Nếu đây là tin GIAO VIỆC có hạn chót (yêu cầu mọi người làm/nộp/gửi trước một giờ nào đó), "
        'trả về JSON {"deadline":"YYYY-MM-DD HH:MM","title":"tóm tắt việc, tối đa 8 từ"}. '
        'Nếu không phải, trả về {"deadline":null}. Chỉ trả JSON.'
    )
    try:
        r = requests.post(
            "https://api.anthropic.com/v1/messages", timeout=15,
            headers={"x-api-key": ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01",
                     "content-type": "application/json"},
            json={"model": AI_MODEL, "max_tokens": 100,
                  "messages": [{"role": "user", "content": prompt}]})
        r.raise_for_status()
        raw = "".join(b.get("text", "") for b in r.json().get("content", []))
        data = json.loads(raw[raw.find("{"): raw.rfind("}") + 1])
        if not data.get("deadline"):
            return None, None
        dl = datetime.strptime(data["deadline"], "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
        if dl <= n:
            return None, None
        return (data.get("title") or clean_title(text))[:60], dl
    except Exception as e:
        print("AI deadline error:", e)
        return None, None


def create_session(group_id, user_id, title, dl, assignees=()):
    a = ",".join(assignees)
    with _db_lock, db() as c:
        # tránh tạo trùng: cùng hạn chót, cùng người được giao, còn đang mở
        dup = c.execute("SELECT id FROM sessions WHERE group_id=? AND deadline=? AND announced=0 "
                        "AND IFNULL(assignees,'')=?", (group_id, iso(dl), a)).fetchone()
        if dup:
            return False
        c.execute("INSERT INTO sessions (group_id,title,created_by,created_at,deadline,assignees,last_remind) "
                  "VALUES (?,?,?,?,?,?,?)", (group_id, title, user_id, iso(now()), iso(dl), a, iso(now())))
    return True


def resolve_mentions(group_id, text, mentionees):
    """Lấy userId của những người được @tag (bỏ qua bot và tag @All)."""
    ids = []
    for m in mentionees:
        uid = m.get("userId")
        if not uid and m.get("type", "user") == "user" and "index" in m:
            frag = text[m["index"]: m["index"] + m.get("length", 0)]
            uid = find_person(group_id, frag, [])
        if uid and uid not in ids:
            ids.append(uid)
            remember_member(group_id, uid)
    return ids


def final_tag_on(group_id):
    """Chỉ nhóm LLV (1616 DMCL) mới tự tạo điểm danh cả nhóm và tag người chưa điểm danh khi hết giờ."""
    with _db_lock, db() as c:
        r = c.execute("SELECT push_final FROM groups WHERE group_id=?", (group_id,)).fetchone()
    return bool(r and r["push_final"])


def due_notices(group_id):
    """Các thông báo đến hạn, gửi kèm vào câu trả lời tiếp theo (miễn phí)."""
    out, n = [], now()
    with _db_lock, db() as c:
        for sc in c.execute("SELECT * FROM schedules WHERE group_id=? AND pending_date=?",
                            (group_id, n.strftime("%Y-%m-%d"))).fetchall():
            out.append({"type": "text", "text": sc["text"]})
            c.execute("UPDATE schedules SET pending_date=NULL WHERE id=?", (sc["id"],))
        sess = c.execute("SELECT * FROM sessions WHERE group_id=? AND announced=0", (group_id,)).fetchall()
    for s in sess:
        dl = parse_iso(s["deadline"])
        if n >= dl:                                     # hết hạn -> báo kết quả (chỉ nhóm LLV)
            with _db_lock, db() as c:
                c.execute("UPDATE sessions SET announced=1 WHERE id=?", (s["id"],))
            if final_tag_on(group_id):
                out.append(final_message(s))
            continue
        assignees = [u for u in (s["assignees"] or "").split(",") if u]
        if not assignees:
            continue
        # nhắc đúng 1 lần, khi còn <= 30 phút tới hạn (giao sát giờ < 30 phút thì không nhắc)
        if s["last_remind"] == "T30" or n < dl - timedelta(minutes=30) \
                or parse_iso(s["created_at"]) >= dl - timedelta(minutes=30):
            continue
        with _db_lock, db() as c:
            done = {r["user_id"] for r in c.execute("SELECT user_id FROM checkins WHERE session_id=?", (s["id"],))}
            c.execute("UPDATE sessions SET last_remind='T30' WHERE id=?", (s["id"],))
        pending = [u for u in assignees if u not in done]
        if pending:
            left = max(int((dl - n).total_seconds() // 60), 1)
            out.append(mention_msg(f"⏰ {{TAGS}} còn {fmt_late(left)} nữa là hết hạn \"{s['title']}\" "
                                   f"({dl.strftime('%H:%M')}). Xong chưa nhé? Xong thì gửi ảnh hoặc nhắn \"xong\".",
                                   pending))
    return out[:4]


def parse_deadline(args):
    """Tách '<tên việc> [dd/mm] HH:MM' -> (title, deadline)."""
    m = re.search(r"(?:(\d{1,2})[/-](\d{1,2})(?:[/-](\d{2,4}))?\s+)?(\d{1,2})[:hgH](\d{2})?\s*$", args)
    if not m:
        return None, None
    d, mo, y, h, mi = m.groups()
    h, mi = int(h), int(mi or 0)
    if not (0 <= h <= 23 and 0 <= mi <= 59):
        return None, None
    n = now()
    if d:
        y = int(y) + 2000 if y and len(y) == 2 else int(y or n.year)
        dl = datetime(y, int(mo), int(d), h, mi, tzinfo=TZ)
    else:
        dl = n.replace(hour=h, minute=mi, second=0, microsecond=0)
        if dl <= n:
            dl += timedelta(days=1)
    title = args[: m.start()].strip() or "Điểm danh"
    return title, dl


def fmt_time(dt):
    return dt.strftime("%H:%M %d/%m")


def fmt_late(minutes):
    if minutes < 60:
        return f"{minutes} phút"
    h, m = divmod(minutes, 60)
    if h < 24:
        return f"{h} giờ {m} phút" if m else f"{h} giờ"
    d, h = divmod(h, 24)
    return f"{d} ngày {h} giờ"


# ----------------------------------------------------------------- điểm danh
def latest_session(group_id):
    with _db_lock, db() as c:
        return c.execute("SELECT * FROM sessions WHERE group_id=? ORDER BY id DESC LIMIT 1",
                         (group_id,)).fetchone()


def do_checkin(session, user_id, note):
    with _db_lock, db() as c:
        exists = c.execute("SELECT at FROM checkins WHERE session_id=? AND user_id=?",
                           (session["id"], user_id)).fetchone()
        if exists:
            return None, parse_iso(exists["at"])
        t = now()
        c.execute("INSERT INTO checkins VALUES (?,?,?,?)", (session["id"], user_id, iso(t), note[:200]))
        return t, None


def session_status(session):
    """Trả về (đúng giờ, trễ, chưa điểm danh) – mỗi phần là list."""
    gid = session["group_id"]
    dl = parse_iso(session["deadline"])
    with _db_lock, db() as c:
        rows = c.execute("SELECT * FROM checkins WHERE session_id=? ORDER BY at", (session["id"],)).fetchall()
        members = c.execute(
            "SELECT * FROM members WHERE group_id=? AND active=1 AND first_seen<=?",
            (gid, session["deadline"])).fetchall()
    assignees = [u for u in (session["assignees"] or "").split(",") if u]
    if assignees:
        members = [{"user_id": u, "name": member_name(gid, u)} for u in assignees]
    names = {m["user_id"]: m["name"] for m in members}
    with _db_lock, db() as c:
        for r in rows:
            if r["user_id"] not in names:
                m = c.execute("SELECT name FROM members WHERE group_id=? AND user_id=?",
                              (gid, r["user_id"])).fetchone()
                names[r["user_id"]] = m["name"] if m else r["user_id"][-6:]
    on_time, late, done_ids = [], [], set()
    for r in rows:
        t = parse_iso(r["at"])
        done_ids.add(r["user_id"])
        if t <= dl:
            on_time.append((names[r["user_id"]], t))
        else:
            late.append((names[r["user_id"]], t, int((t - dl).total_seconds() // 60)))
    if assignees:
        rows_ok = [r for r in rows if r["user_id"] in assignees]
        on_time = [x for x in on_time if x[0] in {names[r["user_id"]] for r in rows_ok}]
        late = [x for x in late if x[0] in {names[r["user_id"]] for r in rows_ok}]
        missing = sorted(names[u] for u in assignees if u not in done_ids)
        return on_time, late, missing
    missing = sorted(m["name"] for m in members
                     if m["user_id"] not in done_ids and m["user_id"] != session["created_by"]
                     and m["user_id"] not in managers(gid))
    return on_time, late, missing


def status_text(session, final=False):
    on_time, late, missing = session_status(session)
    dl = parse_iso(session["deadline"])
    head = "⏰ HẾT GIỜ ĐIỂM DANH" if final else "📋 Tình hình điểm danh"
    lines = [f"{head}: {session['title']}", f"Hạn: {fmt_time(dl)}", ""]
    lines.append(f"✅ Đúng giờ ({len(on_time)}):")
    lines += [f"  • {n} – {t.strftime('%H:%M')}" for n, t in on_time] or ["  (chưa có)"]
    if late:
        lines.append(f"\n⚠️ Trễ ({len(late)}):")
        lines += [f"  • {n} – trễ {fmt_late(m)}" for n, _, m in late]
    lines.append(f"\n❌ Chưa điểm danh ({len(missing)}):")
    lines += [f"  • {n}" for n in missing] or ["  (không ai)"]
    if final and missing:
        lines.append("\nNgười chưa điểm danh vẫn trả lời được, bot sẽ ghi là TRỄ.")
    ks = today_controller(session["group_id"])
    if final and ks:
        lines.append(f"👮 {ks} (kiểm soát hôm nay) nhắc các bạn còn thiếu giúp nhé.")
    return "\n".join(lines)


def missing_ids(session):
    """userId của những người chưa điểm danh (theo đúng quy tắc của session_status)."""
    gid = session["group_id"]
    with _db_lock, db() as c:
        done = {r["user_id"] for r in c.execute("SELECT user_id FROM checkins WHERE session_id=?", (session["id"],))}
        members = [r["user_id"] for r in c.execute(
            "SELECT user_id FROM members WHERE group_id=? AND active=1 AND first_seen<=? ORDER BY name",
            (gid, session["deadline"]))]
    assignees = [u for u in (session["assignees"] or "").split(",") if u]
    if assignees:
        return [u for u in assignees if u not in done]
    mg = managers(gid)
    return [u for u in members if u not in done and u != session["created_by"] and u not in mg]


def final_message(session):
    """Báo hết giờ: TAG thật những bạn chưa điểm danh."""
    on_time, late, _ = session_status(session)
    miss = missing_ids(session)
    dl = parse_iso(session["deadline"])
    lines = [f"⏰ HẾT GIỜ ĐIỂM DANH: {session['title']}", f"Hạn: {fmt_time(dl)}", "",
             f"✅ Đã điểm danh: {len(on_time)}" + (f" · ⚠️ trễ: {len(late)}" if late else "")]
    if miss:
        lines.append(f"\n❌ Chưa điểm danh ({len(miss)}):")
        lines += ["  • {L%d}" % i for i in range(len(miss))]
        lines.append("\nCác bạn bổ sung ngay nhé! (gửi sau giờ hạn bot ghi là TRỄ)")
    else:
        lines.append("\n🎉 Tất cả đã điểm danh đủ. Tuyệt vời!")
    ks = today_controller(session["group_id"])
    if ks and miss:
        lines.append(f"👮 {ks} (kiểm soát hôm nay) nhắc các bạn còn thiếu giúp nhé.")
    text = "\n".join(lines)
    return mention_msg(text, miss) if miss else {"type": "text", "text": text}


def push_msgs(to, messages):
    try:
        r = requests.post(f"{LINE_API}/message/push", headers=line_headers(), timeout=10,
                          json={"to": to, "messages": messages[:5]})
        if getattr(r, "status_code", 200) >= 300:
            print("push failed:", r.status_code, getattr(r, "text", "")[:200])
            return False
        return True
    except requests.RequestException as e:
        print("push error:", e)
        return False


def report_text(group_id, period):
    n = now()
    if period in ("thang", "month"):
        since, label = n - timedelta(days=30), "30 ngày qua"
    elif period in ("tatca", "all"):
        since, label = datetime(2000, 1, 1, tzinfo=TZ), "từ trước đến nay"
    else:
        since, label = n - timedelta(days=7), "7 ngày qua"
    with _db_lock, db() as c:
        sessions = c.execute(
            "SELECT * FROM sessions WHERE group_id=? AND deadline>=? AND deadline<=? ORDER BY id",
            (group_id, iso(since), iso(n))).fetchall()
    if not sessions:
        return f"Chưa có đợt điểm danh nào đã hết hạn trong {label}."
    stats = {}
    for s in sessions:
        _, late, missing = session_status(s)
        for name, _, mins in late:
            st = stats.setdefault(name, [0, 0, 0])
            st[0] += 1
            st[2] += mins
        for name in missing:
            stats.setdefault(name, [0, 0, 0])[1] += 1
    lines = [f"📊 BÁO CÁO TRỄ HẠN – {label}", f"Số đợt điểm danh: {len(sessions)}", ""]
    if not stats:
        lines.append("🎉 Không ai trễ hay vắng. Tuyệt vời!")
        return "\n".join(lines)
    ranked = sorted(stats.items(), key=lambda kv: (-(kv[1][0] + kv[1][1]), -kv[1][2]))
    for i, (name, (n_late, n_miss, mins)) in enumerate(ranked, 1):
        parts = []
        if n_late:
            parts.append(f"trễ {n_late} lần (tổng {fmt_late(mins)})")
        if n_miss:
            parts.append(f"không điểm danh {n_miss} lần")
        lines.append(f"{i}. {name}: " + ", ".join(parts))
    return "\n".join(lines)


# ----------------------------------------------------------------- người kiểm soát mỗi ngày
import random


def ensure_group(group_id):
    with _db_lock, db() as c:
        c.execute("INSERT OR IGNORE INTO groups (group_id) VALUES (?)", (group_id,))
        return c.execute("SELECT * FROM groups WHERE group_id=?", (group_id,)).fetchone()


def pick_controller(group_id, exclude=None):
    """Bốc thăm công bằng: ưu tiên người chưa được chọn trong vòng hiện tại."""
    ms = [m for m in active_members(group_id) if m["user_id"] != exclude]
    if not ms:
        return None
    with _db_lock, db() as c:
        counts = {r["user_id"]: r["n"] for r in c.execute(
            "SELECT user_id, COUNT(*) n FROM ks_history WHERE group_id=? GROUP BY user_id", (group_id,))}
    least = min(counts.get(m["user_id"], 0) for m in ms)
    fresh = [m for m in ms if counts.get(m["user_id"], 0) == least]   # ai ít lượt nhất được ưu tiên
    chosen = random.choice(fresh)
    today = now().strftime("%Y-%m-%d")
    with _db_lock, db() as c:
        c.execute("UPDATE groups SET ks_date=?, ks_user=? WHERE group_id=?", (today, chosen["user_id"], group_id))
        c.execute("INSERT INTO ks_history VALUES (?,?,?)", (group_id, chosen["user_id"], today))
    return chosen


def managers(group_id):
    with _db_lock, db() as c:
        return [r["user_id"] for r in c.execute("SELECT user_id FROM managers WHERE group_id=?", (group_id,))]


def is_manager(group_id, user_id):
    ms = managers(group_id)
    return not ms or user_id in ms      # chưa đăng ký quản lý nào thì ai cũng dùng được


def add_manager(group_id, user_id):
    with _db_lock, db() as c:
        c.execute("INSERT OR IGNORE INTO managers VALUES (?,?)", (group_id, user_id))


def set_controller(group_id, user_id):
    today = now().strftime("%Y-%m-%d")
    ensure_group(group_id)
    with _db_lock, db() as c:
        c.execute("UPDATE groups SET ks_date=?, ks_user=? WHERE group_id=?", (today, user_id, group_id))
        c.execute("INSERT INTO ks_history VALUES (?,?,?)", (group_id, user_id, today))
        m = c.execute("SELECT name FROM members WHERE group_id=? AND user_id=?", (group_id, user_id)).fetchone()
    return m["name"] if m else "?"


def find_person(group_id, text, mentionees):
    """Tìm người được nhắc tới: ưu tiên @tag của LINE, sau đó so tên."""
    ids = [m.get("userId") for m in mentionees if m.get("userId")]
    if len(ids) == 1:
        remember_member(group_id, ids[0])
        return ids[0]
    members = active_members(group_id)
    t = strip_accents(text)
    hits = [m for m in members if strip_accents(m["name"]) in t]          # tên đầy đủ xuất hiện
    if len(hits) != 1:
        words = [w for w in re.split(r"[\s@:,.-]+", t) if len(w) >= 3 and w not in
                 ("kiem", "soat", "hom", "nay", "ngay", "mai", "lam", "giao", "nguoi", "ban", "cho")]
        hits = [m for m in members if any(w in strip_accents(m["name"]).split() or
                                          w in re.split(r"[\s_\-0-9]+", strip_accents(m["name"])) for w in words)]
    return hits[0]["user_id"] if len(hits) == 1 else None


def today_controller(group_id):
    g = ensure_group(group_id)
    if g["ks_date"] != now().strftime("%Y-%m-%d") or not g["ks_user"]:
        return None
    with _db_lock, db() as c:
        m = c.execute("SELECT name FROM members WHERE group_id=? AND user_id=?",
                      (group_id, g["ks_user"])).fetchone()
    return m["name"] if m else None


def controller_text(name):
    return (f"👮 NGƯỜI KIỂM SOÁT HÔM NAY ({now().strftime('%d/%m')}): {name}\n\n"
            f"Nhiệm vụ: nhắc mọi người nộp đúng hạn và rà soát kết quả điểm danh.")


# ----------------------------------------------------------------- đọc file thi đua (Excel)
import io


def parse_thidua(xlsx_bytes):
    """Đọc sheet '20 nhóm - 11 nhân viên': NV xếp loại YẾU theo từng nhóm hàng."""
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), data_only=True, read_only=True)
    sheet = next((n for n in wb.sheetnames if "nhom" in strip_accents(n) and "nhan vien" in strip_accents(n)), None)
    if not sheet:
        return None
    ws = wb[sheet]
    rows = list(ws.iter_rows(values_only=True))
    date, d = None, None
    if len(rows) > 1 and isinstance(rows[1][1], (int, float)):
        d = datetime(1899, 12, 30) + timedelta(days=rows[1][1])
    elif len(rows) > 1 and isinstance(rows[1][1], datetime):
        d = rows[1][1]
    if d:
        date = d.strftime("%d/%m/%Y")
    d = d or now().replace(tzinfo=None)
    import calendar
    days_left = max(calendar.monthrange(d.year, d.month)[1] - d.day, 1)   # số ngày còn lại trong tháng
    groups, cur = [], None
    for r in rows:
        a = r[0]
        if isinstance(a, str) and strip_accents(a).startswith("nhom") and "ledger" in strip_accents(a):
            parts = [x.strip() for x in a.split("|")]
            ledger = parts[1].split(":", 1)[1].strip() if ":" in parts[1] else parts[1]
            cur = {"no": parts[0].replace("NHÓM", "").strip(), "ledger": ledger.title(),
                   "name": parts[2] if len(parts) > 2 else "", "weak": [], "staff": 0,
                   "no_target": "chua co target" in strip_accents(a)}
            groups.append(cur)
            continue
        if cur is None or not isinstance(a, (int, float)) or not isinstance(r[1], str):
            continue
        cur["staff"] += 1
        rank = str(r[6] or "").strip().upper()
        if rank == "YẾU" and not cur["no_target"]:
            cur["weak"].append([r[1].strip(), float(r[5] or 0), float(r[7] or 0),
                                float(r[2] or 0), float(r[3] or 0), float(r[4] or 0)])   # + làm được, target, nợ lại
    # sheet Doanh thu: mã NV ("Hiền - 193946"), xếp loại doanh thu, % dự kiến
    ids, dt, cols = {}, {}, {}
    if "Doanh thu" in wb.sheetnames:
        for r in wb["Doanh thu"].iter_rows(values_only=True):
            if str(r[0] or "").strip().lower() == "nhân viên":
                cols = {strip_accents(str(v or "")).replace("\n", " "): i for i, v in enumerate(r)}
                continue
            m = re.match(r"^\s*(.+?)\s*-\s*(\d{5,7})\s*$", str(r[0] or ""))
            if m:
                ids[m.group(1)] = m.group(2)
                ci_dk = next((i for k, i in cols.items() if k.startswith("dk ht")), None)
                ci_xl = next((i for k, i in cols.items() if k.startswith("xep loai")), None)
                ci_cl = next((i for k, i in cols.items() if k.startswith("con lai")), None)
                dt[m.group(1)] = {"dk": float(r[ci_dk] or 0) if ci_dk is not None else 0,
                                  "xl": str(r[ci_xl] or "").strip() if ci_xl is not None else "",
                                  "no": float(r[ci_cl] or 0) if ci_cl is not None else 0}
    return {"date": date, "groups": [g for g in groups if not g["no_target"]], "ids": ids,
            "dt": dt, "total_groups": len(groups), "days_left": days_left}


def staff_uid(group_id, short, ids):
    """Tìm LINE userId của nhân viên theo mã NV (ưu tiên) hoặc tên."""
    members = active_members(group_id)
    code = ids.get(short)
    if code:
        hit = [m for m in members if code in m["name"]]
        if len(hit) == 1:
            return hit[0]["user_id"]
    key = strip_accents(short)
    hit = [m for m in members if key in re.split(r"[\s_\-0-9]+", strip_accents(m["name"]))
           and m["user_id"] not in managers(group_id)]
    return hit[0]["user_id"] if len(hit) == 1 else None


def debt_txt(no, dk, days, unit=""):
    """Nợ lại / Dự kiến HT / Mỗi ngày (theo số ngày còn lại)."""
    per_day = no / days if days else no
    return f"nợ {fmt_num(round(no, 2))}{unit} · DK {pct(dk)} · mỗi ngày {fmt_num(round(per_day, 2))}{unit}"


def pct(x):
    return f"{x * 100:.0f}%"


def basic_messages(group_id, data):
    """Bản cơ bản: mỗi NV 1 dòng – doanh thu yếu? + số nhóm hàng yếu / 20."""
    total = data.get("total_groups") or len(data["groups"])
    staff = list(data.get("dt") or {})
    for g in data["groups"]:
        for w in g["weak"]:
            if w[0] not in staff:
                staff.append(w[0])
    rows = []
    for name in staff:
        n_weak = sum(1 for g in data["groups"] for w in g["weak"] if w[0] == name)
        d = (data.get("dt") or {}).get(name, {})
        dt_weak = "yeu" in strip_accents(d.get("xl", ""))
        rows.append((name, n_weak, dt_weak, d))
    rows.sort(key=lambda x: (-x[2], -x[1]))          # DT yếu trước, rồi nhiều nhóm yếu trước
    lines = ["📊 THI ĐUA CƠ BẢN" + (f" (chốt {data['date']})" if data.get("date") else "") +
             (f"\nCòn {data['days_left']} ngày · mỗi ngày = nợ lại ÷ ngày còn lại" if data.get("days_left") else ""), ""]
    tags = []
    for i, (name, n_weak, dt_weak, d) in enumerate(rows, 1):
        days = data.get("days_left")
        if d and dt_weak and "no" in d and days:
            dt_txt = "DT YẾU – " + debt_txt(d["no"], d["dk"], days, "tr")
        else:
            dt_txt = (f"DT YẾU ({pct(d['dk'])})" if dt_weak else f"DT {d.get('xl', '').replace('CS ', '').title() or 'đạt'} ({pct(d.get('dk', 0))})") if d else "DT –"
        uid = staff_uid(group_id, name, data["ids"])
        who = "{L%d}" % len(tags) if uid else name
        if uid:
            tags.append(uid)
        lines.append(f"{'🔴' if dt_weak else '🟢'} {who}: {dt_txt} · yếu {n_weak}/{total} nhóm hàng")
    n_dt = sum(1 for r in rows if r[2])
    lines += ["", f"Doanh thu yếu: {n_dt}/{len(rows)} bạn.",
              "Từng nhóm hàng: gõ đúng tên nhóm (vd ĐIỆN TỬ) · Từng bạn: /yeu Tên"]
    text = "\n".join(lines)
    return [mention_msg(text, tags) if tags else {"type": "text", "text": text}]


def weak_messages(group_id, data, who=None):
    """Tạo tin nhắn báo NV yếu. who=None: theo nhóm hàng (tag ledger); who=tên: các nhóm hàng của 1 NV."""
    head = f"📊 THI ĐUA – NV YẾU THEO NHÓM HÀNG" + (f" (chốt {data['date']})" if data.get("date") else "")
    if who:
        key = strip_accents(who)
        name = next((w[0] for g in data["groups"] for w in g["weak"] if strip_accents(w[0]) == key), None)
        if not name:
            return [{"type": "text", "text": f"Không thấy {who} yếu ở nhóm hàng nào 👍 (hoặc sai tên)."}]
        lines = [f"📊 {name.upper()} – CÁC NHÓM HÀNG YẾU" + (f" (chốt {data['date']})" if data.get('date') else "")]
        for g in data["groups"]:
            for w in g["weak"]:
                if w[0] == name:
                    days = data.get("days_left")
                    lines.append(f"• {g['name']}: " + (debt_txt(w[5], w[2], days) if len(w) >= 6 and days
                                                        else f"HT {pct(w[1])} · dự kiến {pct(w[2])}"))
        lines.append(f"\nTổng: {len(lines) - 1}/{len(data['groups'])} nhóm hàng yếu.")
        uid = staff_uid(group_id, name, data["ids"])
        if uid:
            return [mention_msg("{TAGS}\n" + "\n".join(lines), [uid])]
        return [{"type": "text", "text": "\n".join(lines)}]
    blocks, tags = [], []
    for g in data["groups"]:
        if not g["weak"]:
            blocks.append((f"✅ {g['no']}. {g['name']}: không ai yếu", None))
            continue
        names = ", ".join(f"{w[0]} {pct(w[2])}" for w in sorted(g["weak"], key=lambda w: w[2]))
        uid = staff_uid(group_id, g["ledger"], data["ids"])
        blocks.append((f"🔻 {g['no']}. {g['name']} – ledger {{TAGS}}\n   Yếu {len(g['weak'])} trong {g['staff']} bạn: {names}",
                       uid or g["ledger"]))
    # ghép thành các tin <= ~4500 ký tự, tối đa 4 tin
    msgs, buf, buf_tags = [], [head, "(% = dự kiến hoàn thành cuối tháng)"], []
    def flush():
        if buf:
            if buf_tags:
                msgs.append(mention_msg("\n".join(buf), buf_tags))
            else:
                msgs.append({"type": "text", "text": "\n".join(buf)[:4900]})
    for text, who_ in blocks:
        if who_ and not who_.startswith("U"):        # không tìm thấy userId -> ghi tên thường
            text, who_ = text.replace("{TAGS}", who_), None
        if sum(len(b) for b in buf) + len(text) > 4300:
            flush(); buf, buf_tags = [], []
        if who_:
            # mention_msg chỉ thay 1 {TAGS} mỗi tin -> dùng khóa riêng cho từng dòng
            text = text.replace("{TAGS}", "{L%d}" % len(buf_tags))
            buf_tags.append(who_)
        buf.append(text)
    flush()
    return msgs[:4]


def find_groups(data, arg):
    """Tìm nhóm hàng theo số (4, 04) hoặc tên (điện tử, laptop, smf...)."""
    norm = lambda x: re.sub(r"[^a-z0-9]+", " ", strip_accents(x)).strip()
    a = norm(arg)
    if not a:
        return []
    if a.isdigit():
        return [g for g in data["groups"] if g["no"].lstrip("0") == a.lstrip("0")]
    exact = [g for g in data["groups"] if norm(g["name"]) == a]
    if exact:
        return exact
    return [g for g in data["groups"] if a in norm(g["name"]) or
            all(w in norm(g["name"]).split() for w in a.split())]


def group_message(group_id, data, g):
    """Báo riêng 1 nhóm hàng: tag ledger + tag các bạn yếu."""
    tags, lines = [], []
    def tag(name):
        uid = staff_uid(group_id, name, data["ids"])
        if uid:
            tags.append(uid)
            return "{L%d}" % (len(tags) - 1)
        return name
    lines.append(f"📦 NHÓM {g['no']} – {g['name']}" + (f" (chốt {data['date']})" if data.get("date") else ""))
    lines.append(f"Ledger: {tag(g['ledger'])}")
    weak = sorted(g["weak"], key=lambda w: w[2])
    if not weak:
        lines.append("\n✅ Không bạn nào yếu nhóm này. Tuyệt vời!")
    else:
        days = data.get("days_left")
        lines.append(f"\n🔻 Yếu {len(weak)} trong {g['staff']} bạn" +
                     (f" (còn {days} ngày):" if days else ":"))
        for w in weak:
            if len(w) >= 6 and days:
                lines.append(f"• {tag(w[0])}: {debt_txt(w[5], w[2], days)}")
            else:
                lines.append(f"• {tag(w[0])}: HT {pct(w[1])} · DK {pct(w[2])}")
        lines.append("\nLedger đẩy giúp các bạn nhé 💪")
    text = "\n".join(lines)
    return mention_msg(text, tags) if tags else {"type": "text", "text": text}


def save_report(group_id, data):
    with _db_lock, db() as c:
        c.execute("INSERT OR REPLACE INTO reports VALUES (?,?,?)", (group_id, json.dumps(data), iso(now())))


def load_report(group_id):
    with _db_lock, db() as c:
        r = c.execute("SELECT data FROM reports WHERE group_id=?", (group_id,)).fetchone()
    return json.loads(r["data"]) if r else None


def download_content(message_id):
    r = requests.get(f"https://api-data.line.me/v2/bot/message/{message_id}/content",
                     headers={"Authorization": f"Bearer {LINE_CHANNEL_ACCESS_TOKEN}"}, timeout=30)
    r.raise_for_status()
    return r.content


# ----------------------------------------------------------------- sổ tay: lưu dữ liệu, gõ lệnh lấy ra
from flask import send_file

PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")
IMG_DIR = os.path.join(os.path.dirname(DB_PATH) or ".", "images")
_pending_img = {}        # (group_id, user_id) -> (key, label, hết hạn)


def note_key(x):
    return re.sub(r"[^a-z0-9]+", "", strip_accents(x))


def base_url():
    if PUBLIC_URL:
        return PUBLIC_URL
    try:
        return "https://" + request.host
    except RuntimeError:
        return ""


def save_note(group_id, label, text=None, image=None):
    key = note_key(label)
    with _db_lock, db() as c:
        old = c.execute("SELECT * FROM notes WHERE group_id=? AND key=?", (group_id, key)).fetchone()
        t = text if text is not None else (old["text"] if old else None)
        im = image if image is not None else (old["image"] if old else None)
        c.execute("INSERT OR REPLACE INTO notes VALUES (?,?,?,?,?,?)", (group_id, key, label, t, im, iso(now())))


def note_messages(group_id, label):
    with _db_lock, db() as c:
        r = c.execute("SELECT * FROM notes WHERE group_id=? AND key=?", (group_id, note_key(label))).fetchone()
        if not r:   # tìm gần đúng
            rows = c.execute("SELECT * FROM notes WHERE group_id=?", (group_id,)).fetchall()
            hits = [x for x in rows if note_key(label) and note_key(label) in x["key"]]
            r = hits[0] if len(hits) == 1 else None
    if not r:
        return None
    msgs = []
    if r["text"]:
        msgs.append({"type": "text", "text": f"📌 {r['label']}\n\n{r['text']}"[:4900]})
    if r["image"]:
        url = f"{base_url()}/img/{r['image']}"
        msgs.append({"type": "image", "originalContentUrl": url, "previewImageUrl": url})
    return msgs


def notes_list(group_id):
    with _db_lock, db() as c:
        rows = c.execute("SELECT * FROM notes WHERE group_id=? ORDER BY label", (group_id,)).fetchall()
    if not rows:
        return "Sổ tay trống. Quản lý lưu bằng: /luu Từ khóa Nội dung"
    return "📒 SỔ TAY (gõ /xem + từ khóa):\n" + "\n".join(
        f"• {r['label']}" + (" 🖼" if r["image"] else "") for r in rows)


@app.get("/img/<name>")
def serve_image(name):
    if not re.fullmatch(r"[A-Za-z0-9_\-]+\.jpg", name):
        abort(404)
    path = os.path.join(IMG_DIR, name)
    if not os.path.exists(path):
        abort(404)
    return send_file(path, mimetype="image/jpeg")


# ----------------------------------------------------------------- AI đọc ảnh bảng số liệu
VISION_PROMPT = """Ảnh là bảng số liệu bán hàng của siêu thị. Đọc CHÍNH XÁC từng con số, không đoán số bị mờ.
Trước hết xác định loại bảng theo DÒNG TIÊU ĐỀ CỘT:
- "chuong_trinh": có cột Chương trình (nhóm hàng), Target, Thực hiện, Còn thiếu, % hoàn thành, % dự kiến, Đánh giá (ĐẠT / CẬN ĐÍCH / CHƯA ĐẠT).
- "nhan_vien": có cột Nhân viên, Hệ số, Target ngày, Lũy kế, Còn lại, % HT, Dự kiến cuối ngày, ĐẠT HAY KHÔNG.
- "khac": mọi ảnh khác (ảnh chụp người, sản phẩm, tin nhắn, dashboard thẻ số, bảng có cột khác...). Không chắc chắn thì chọn "khac".
Trả về DUY NHẤT một JSON:
{"table": "chuong_trinh|nhan_vien|khac",
 "programs": [ {"name": "...", "target": số, "done": số, "missing": số, "pct": số, "forecast": số, "status": "ĐẠT|CẬN ĐÍCH|CHƯA ĐẠT"} ],
 "staff": [ {"name": "họ tên đầy đủ", "coef": số, "target": số, "lk": số, "remain": số, "pct": số, "forecast": số, "status": "ĐẠT|KHÔNG ĐẠT|OFF|OFF (có DT)"} ],
 "comment": "nhận xét ngắn 2-3 câu tiếng Việt về tình hình, nhấn vào nhóm thiếu nhiều nhất"}
- "programs": bảng theo Chương trình / nhóm hàng (cột Target ngày, Thực hiện hôm nay, Còn thiếu, % hoàn thành, % dự kiến cả ngày, Đánh giá). pct và forecast là số phần trăm (vd 92).
- "staff": bảng theo Nhân viên (Hệ số, Target ngày, Lũy kế, Còn lại, % HT, Dự kiến cuối ngày, Đạt hay không). pct là số phần trăm.
- Bảng nào không có trong ảnh thì để mảng rỗng. Nếu ảnh không phải bảng số liệu bán hàng thì trả {"programs": [], "staff": []}.
- Bỏ dòng TỔNG / TỔNG KẾT."""


def ai_read_table(img_bytes):
    if GEMINI_API_KEY:
        body = {"contents": [{"parts": [
                    {"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(img_bytes).decode()}},
                    {"text": VISION_PROMPT}]}],
                "generationConfig": {"responseMimeType": "application/json", "temperature": 0}}
        last_err = ""
        models = list(dict.fromkeys([GEMINI_MODEL, "gemini-flash-latest", "gemini-2.5-flash",
                                     "gemini-2.5-flash-lite", "gemini-2.0-flash", "gemini-flash-lite-latest"]))
        for attempt in range(3):                              # quá tải (503/429/500) -> đổi mẫu, chờ rồi thử lại
            if attempt:
                time.sleep(5 * attempt)
            for model in models:
                try:
                    r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                                      params={"key": GEMINI_API_KEY}, json=body, timeout=90)
                except requests.RequestException as e:
                    last_err = f"Gemini mạng lỗi: {e}"
                    continue
                code = getattr(r, "status_code", 200)
                if code == 404:                               # tên mẫu không còn -> thử mẫu khác
                    last_err = f"model {model} not found"
                    continue
                if code in (429, 500, 502, 503, 504):
                    last_err = f"Gemini {code}"
                    continue
                if code >= 300:
                    raise RuntimeError(f"Gemini {code}: {getattr(r, 'text', '')[:150]}")
                try:
                    raw = "".join(p.get("text", "") for p in r.json()["candidates"][0]["content"]["parts"])
                    return json.loads(raw[raw.find("{"): raw.rfind("}") + 1])
                except (KeyError, IndexError, ValueError) as e:
                    last_err = f"Gemini trả kết quả lạ: {e}"
                    continue
        raise RuntimeError(last_err)
    r = requests.post(
        "https://api.anthropic.com/v1/messages", timeout=90,
        headers={"x-api-key": ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01",
                 "content-type": "application/json"},
        json={"model": VISION_MODEL, "max_tokens": 3000, "messages": [{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                         "data": base64.b64encode(img_bytes).decode()}},
            {"type": "text", "text": VISION_PROMPT}]}]})
    r.raise_for_status()
    raw = "".join(b.get("text", "") for b in r.json().get("content", []))
    return json.loads(raw[raw.find("{"): raw.rfind("}") + 1])


def num(x):
    try:
        return float(str(x).replace(",", "").replace("%", "").strip())
    except (TypeError, ValueError):
        return 0.0


def fmt_num(x):
    x = num(x)
    return f"{x:.0f}" if abs(x - round(x)) < 0.005 else f"{x:.2f}".rstrip("0").rstrip(".")


def table_messages(group_id, data):
    """Từ dữ liệu AI đọc được -> tin nhắn: DT chưa đạt (tag, trừ OFF) + nhóm hàng chưa đạt."""
    msgs, ids = [], (load_report(group_id) or {}).get("ids", {})
    staff = data.get("staff") or []
    if staff:
        off = [x for x in staff if "OFF" in str(x.get("status", "")).upper() or num(x.get("coef", 1)) == 0]
        work = [x for x in staff if x not in off]
        fail = sorted([x for x in work if "KHONG" in strip_accents(str(x.get("status", ""))).upper()
                       or "KHÔNG" in str(x.get("status", "")).upper()], key=lambda x: -num(x.get("remain")))
        tags, lines = [], [f"💰 DOANH THU NHÂN VIÊN: đạt {len(work) - len(fail)}/{len(work)} bạn"]
        if fail:
            lines.append("\n🔴 Chưa đạt:")
            for x in fail:
                short = str(x.get("name", "")).split()[-1] if x.get("name") else "?"
                uid = staff_uid(group_id, short, ids)
                who = "{L%d}" % len(tags) if uid else x.get("name")
                if uid:
                    tags.append(uid)
                lines.append(f"• {who}: còn {fmt_num(x.get('remain'))}tr ({fmt_num(x.get('pct'))}% · "
                             f"dự kiến {fmt_num(x.get('forecast'))}/{fmt_num(x.get('target'))}tr)")
            lines.append("Cố lên các bạn ơi 💪")
        else:
            lines.append("\n🎉 Tất cả các bạn đi làm đều ĐẠT. Tuyệt vời!")
        if off:
            lines.append("\n(OFF: " + ", ".join(str(x.get("name", "")).split()[-1] for x in off) + ")")
        text = "\n".join(lines)
        msgs.append(mention_msg(text, tags) if tags else {"type": "text", "text": text})
    progs = data.get("programs") or []
    if progs:
        st = lambda x: strip_accents(str(x.get("status", "")))
        ok = [x for x in progs if st(x) == "dat"]
        near = [x for x in progs if "can" in st(x)]
        bad = sorted([x for x in progs if "chua" in st(x)], key=lambda x: (num(x.get("pct")), -num(x.get("missing"))))
        lines = [f"📦 NHÓM HÀNG HÔM NAY: ✅ Đạt {len(ok)} · 🟡 Cận đích {len(near)} · 🔴 Chưa đạt {len(bad)}"]
        if near:
            lines.append("\n🟡 Cận đích – đẩy thêm chút là đạt:")
            lines += [f"• {x['name']}: còn thiếu {fmt_num(x.get('missing'))} ({fmt_num(x.get('pct'))}%, "
                      f"dự kiến {fmt_num(x.get('forecast'))}%)" for x in near]
        if bad:
            zero = [x for x in bad if num(x.get("done")) == 0]
            some = [x for x in bad if num(x.get("done")) > 0]
            if some:
                lines.append("\n🔴 Chưa đạt – đã có số, cần tăng tốc:")
                lines += [f"• {x['name']}: {fmt_num(x.get('done'))}/{fmt_num(x.get('target'))}, còn thiếu "
                          f"{fmt_num(x.get('missing'))} (dự kiến {fmt_num(x.get('forecast'))}%)" for x in some]
            if zero:
                lines.append("\n⚪ Chưa phát sinh (0%):")
                lines += [f"• {x['name']}: còn thiếu {fmt_num(x.get('missing'))}" for x in zero]
        if data.get("comment"):
            lines.append("\n💬 Nhận xét: " + str(data["comment"]).strip())
        msgs.append({"type": "text", "text": "\n".join(lines)[:4900]})
    return msgs


def analyze_image_async(group_id, msg_id, token):
    """Chạy nền (AI đọc ảnh mất vài giây) rồi trả lời vào nhóm."""
    def work():
        try:
            data = ai_read_table(download_content(msg_id))
            kind = strip_accents(str(data.get("table", "khac")))
            if kind not in ("chuong trinh", "chuong_trinh", "nhan vien", "nhan_vien"):
                return                                # không đúng 2 mẫu bảng -> im lặng
            if "chuong" in kind:
                data["staff"] = []
            else:
                data["programs"] = []
            msgs = table_messages(group_id, data)
            if msgs:                                  # ảnh khác (không phải 2 bảng) -> im lặng, không spam
                _send_reply(token, msgs[:5])
        except Exception as e:
            print("vision error:", e)
            err = str(e)
            hint = ("Mã Gemini sai hoặc chưa bật" if "400" in err or "403" in err or "API key" in err else
                    "Gemini (miễn phí) đang quá tải, đã thử lại nhiều lần không được – gửi lại ảnh sau vài phút nhé"
                    if any(c in err for c in ("429", "500", "502", "503", "504")) else err[:150])
            _send_reply(token, [{"type": "text", "text": f"⚠️ Bot chưa đọc được ảnh: {hint}"}])
    threading.Thread(target=work, daemon=True).start()


HELP = """🤖 BOT ĐIỂM DANH – HƯỚNG DẪN

Tạo điểm danh:
/diemdanh Nộp báo cáo 17:00
/diemdanh Họp tuần 05/12 08:30

Hoặc nhắn bình thường, bot tự hiểu:
"Leader push trc 9h", "nộp báo cáo trước 17h30"

Mọi người trả lời: có / xong / ok / đã nộp ... (hoặc gửi ảnh)
/huy – hủy đợt điểm danh vừa tạo nhầm
Điểm danh bằng danh sách: mọi người điền "1. Thảo / 2. Uy…" – bot tự đọc tên
/baodunggio – đúng giờ hạn chót bot tự tag người chưa điểm danh · /baoke – gửi kèm miễn phí

Thi đua nhóm hàng:
Quản lý gửi file Excel thi đua vào nhóm → bot báo: doanh thu yếu + số nhóm hàng yếu /20 của từng bạn
/yeu – xem lại · /yeu nhom – tất cả nhóm hàng
Gõ đúng tên nhóm hàng (vd: ĐIỆN TỬ, LAPTOP, SMF - TAB ANDROID) – đọc riêng nhóm đó, tag ledger + các bạn yếu
(hoặc /yeu 01, /yeu smf)
/yeu Nguyên – các nhóm hàng Nguyên yếu

/ketqua – xem ai đúng giờ, trễ, chưa điểm danh
/baocao – xếp hạng trễ 7 ngày qua
/baocao thang – 30 ngày qua
/baocao tatca – từ trước đến nay
/themtv @A @B @C – quản lý tag để thêm người cần theo dõi
/thanhvien – danh sách đang theo dõi (không tính quản lý)

Quản lý:
/quanly – nhận quyền quản lý (người đầu tiên)
/themql @Tên · /xoaql @Tên · /dsql
Chỉ quản lý được giao việc, giao người kiểm soát, /huy, /xoatv và đổi cài đặt.

Ảnh số liệu ngày (cần GEMINI_API_KEY – miễn phí):
Quản lý gửi ảnh bảng Chương trình / bảng Nhân viên → bot đọc, tag bạn DT chưa đạt (trừ OFF), nhận xét nhóm hàng chưa đạt
Ảnh khác bot im lặng · /tatdocanh · /batdocanh

Sổ tay (lưu dữ liệu, gõ lệnh lấy ra):
/luu Từ khóa (xuống dòng) Nội dung – lưu chữ (quản lý)
/luu Từ khóa rồi gửi ảnh – lưu ảnh (quản lý)
/xem Từ khóa – bot đưa ra · /sotay – danh sách · /xoaluu Từ khóa

Lịch nhắc hằng ngày (đúng giờ):
/lichnhac 22:45 Nội dung · /dslich · /xoalich <số>

Người kiểm soát:
Quản lý nhắn "Hôm nay @Nguyên kiểm soát" (hoặc /kiemsoat @Nguyên)
/kiemsoat – xem người kiểm soát hôm nay
/bocthamks – bot bốc ngẫu nhiên 1 người
/batkiemsoat – tự bốc mỗi sáng nếu quản lý chưa giao (/tatkiemsoat để tắt)
/giokiemsoat 07:30 – đổi giờ tự bốc
/xoatv <tên> – bỏ một người khỏi danh sách

Lưu ý: bot tự ghi nhận người đã nhắn trong nhóm. Muốn thêm ngay không cần chờ nhắn: /themtv rồi @tag mọi người."""


# ----------------------------------------------------------------- xử lý sự kiện
def handle_command(group_id, user_id, text, token, mentionees=()):
    cmd, _, args = text.strip().partition(" ")
    cmd = strip_accents(cmd)
    args = args.strip()

    MANAGER_ONLY = {"/baodunggio", "/baoke", "/tatdocanh", "/batdocanh", "/diemdanh", "/dd", "/huy", "/xoatv", "/themtv", "/lichnhac", "/xoalich", "/luu", "/xoaluu", "/bocthamks", "/batkiemsoat",
                    "/tatkiemsoat", "/giokiemsoat", "/themql", "/xoaql"}
    if (cmd in MANAGER_ONLY or (cmd == "/kiemsoat" and args)) and not is_manager(group_id, user_id):
        return reply(token, "⛔ Chỉ quản lý mới dùng được lệnh này.")

    if cmd == "/quanly":
        ms = managers(group_id)
        if ms and user_id not in ms:
            names = ", ".join(member_name(group_id, u) for u in ms)
            return reply(token, f"Nhóm đã có quản lý: {names}.\nNhờ quản lý gõ /themql @Tên để thêm bạn.")
        add_manager(group_id, user_id)
        return reply(token, f"👑 {member_name(group_id, user_id)} là quản lý của bot trong nhóm này.\n"
                            "Từ giờ chỉ quản lý mới giao việc, giao người kiểm soát và đổi cài đặt.\n"
                            "Thêm quản lý: /themql @Tên · Xem: /dsql")

    if cmd in ("/themql", "/xoaql"):
        uid = find_person(group_id, args, mentionees)
        if not uid:
            return reply(token, "Hãy @tag đúng người, ví dụ: /themql @Hiền")
        if cmd == "/themql":
            add_manager(group_id, uid)
            return reply(token, f"👑 Đã thêm quản lý: {member_name(group_id, uid)}")
        if managers(group_id) == [uid]:
            return reply(token, "Không thể xóa quản lý cuối cùng.")
        with _db_lock, db() as c:
            c.execute("DELETE FROM managers WHERE group_id=? AND user_id=?", (group_id, uid))
        return reply(token, f"Đã bỏ quyền quản lý của {member_name(group_id, uid)}.")

    if cmd == "/themtv":
        ids = list(dict.fromkeys(m.get("userId") for m in mentionees if m.get("userId")))
        if not ids:
            return reply(token, "Gõ /themtv rồi @tag từng người cần theo dõi (tag được nhiều người trong 1 tin).\n"
                                "Ví dụ: /themtv @Nguyên @Thảo @Hưng")
        added = []
        for uid in ids:
            with _db_lock, db() as c:
                c.execute("UPDATE members SET active=1 WHERE group_id=? AND user_id=?", (group_id, uid))
            added.append(remember_member(group_id, uid, refresh_name=True))
        total = len([m for m in active_members(group_id) if m["user_id"] not in managers(group_id)])
        return reply(token, f"✅ Đã thêm {len(added)} người:\n" + "\n".join(f"• {n}" for n in added) +
                            f"\n\nĐang theo dõi {total} người (không tính quản lý).")

    if cmd in ("/baodunggio", "/baoke"):
        on = 1 if cmd == "/baodunggio" else 0
        ensure_group(group_id)
        with _db_lock, db() as c:
            c.execute("UPDATE groups SET push_final=? WHERE group_id=?", (on, group_id))
        return reply(token, "⏰ Đã bật: ĐÚNG GIỜ hạn chót bot tự tag người chưa điểm danh "
                            "(tốn hạn mức tin LINE, hết hạn mức thì gửi kèm tin nhắn kế tiếp)." if on else
                     "✅ Đã chuyển về gửi kèm miễn phí: bot báo khi có tin nhắn đầu tiên sau hạn chót.")

    if cmd in ("/tatdocanh", "/batdocanh"):
        off = 1 if cmd == "/tatdocanh" else 0
        ensure_group(group_id)
        with _db_lock, db() as c:
            c.execute("UPDATE groups SET img_off=? WHERE group_id=?", (off, group_id))
        return reply(token, "⏸ Đã TẮT đọc ảnh số liệu trong nhóm này." if off else
                     "✅ Đã BẬT đọc ảnh: quản lý gửi bảng Chương trình / bảng Nhân viên là bot đọc.")

    if cmd in ("/trangthai", "/kiemtra"):
        d = os.path.dirname(os.path.abspath(DB_PATH))
        with _db_lock, db() as c:
            cnt = lambda q: c.execute(q, (group_id,)).fetchone()[0]
            n_mem = cnt("SELECT COUNT(*) FROM members WHERE group_id=? AND active=1")
            n_mgr = cnt("SELECT COUNT(*) FROM managers WHERE group_id=?")
            n_sch = cnt("SELECT COUNT(*) FROM schedules WHERE group_id=?")
            first = c.execute("SELECT MIN(first_seen) FROM members").fetchone()[0]
        return reply(token, "🔧 TRẠNG THÁI BOT\n"
                            f"Ổ lưu dữ liệu: {'✅ có' if os.path.ismount(d) else '❌ KHÔNG – dữ liệu sẽ mất khi cập nhật'} ({d})\n"
                            f"Dữ liệu cũ nhất từ: {first[:16] if first else '-'}\n"
                            f"Thành viên: {n_mem} · Quản lý: {n_mgr} · Lịch nhắc: {n_sch}\n"
                            f"Đọc ảnh (Gemini): {'✅' if GEMINI_API_KEY else '❌'}"
                            f"{' (đang tắt ở nhóm này)' if ensure_group(group_id)['img_off'] else ''}")

    if cmd == "/dsql":
        ms = managers(group_id)
        if not ms:
            return reply(token, "Chưa có quản lý (ai cũng dùng được mọi lệnh).\nGõ /quanly để nhận quyền quản lý.")
        return reply(token, "👑 Quản lý:\n" + "\n".join(f"• {member_name(group_id, u)}" for u in ms))

    if cmd in ("/diemdanh", "/dd"):
        title, dl = parse_deadline(args)
        if not dl:
            return reply(token, "Sai cú pháp. Ví dụ:\n/diemdanh Nộp báo cáo 17:00\n/diemdanh Họp 05/12 08:30")
        if dl <= now():
            return reply(token, "Hạn chót phải ở tương lai.")
        create_session(group_id, user_id, title, dl)
        n = len(active_members(group_id))
        return reply(token, f"📢 ĐIỂM DANH: {title}\n⏰ Hạn chót: {fmt_time(dl)}\n\n"
                            f"Trả lời \"có\" hoặc \"xong\" để điểm danh.\n"
                            f"Bot đang theo dõi {n} người. Đến hạn bot sẽ báo ai chưa điểm danh.")

    if cmd == "/kiemsoat":
        if args:
            uid = find_person(group_id, args, mentionees)
            if not uid:
                return reply(token, "Không tìm thấy người này. Hãy @tag đúng người, ví dụ: /kiemsoat @Nguyên")
            return reply(token, controller_text(set_controller(group_id, uid)))
        name = today_controller(group_id)
        if not name:
            return reply(token, "Hôm nay chưa có người kiểm soát.\n"
                                "Quản lý nhắn: \"Hôm nay @Tên kiểm soát\" hoặc /kiemsoat @Tên\n"
                                "(Hoặc /bocthamks để bot bốc ngẫu nhiên)")
        return reply(token, controller_text(name))

    if cmd == "/bocthamks":
        m = pick_controller(group_id)
        return reply(token, controller_text(m["name"]) if m else "Chưa có thành viên nào.")

    if cmd == "/giokiemsoat":
        mt = re.match(r"^(\d{1,2})[:hg]?(\d{2})?$", args.replace(" ", ""))
        if not mt or int(mt.group(1)) > 23 or int(mt.group(2) or 0) > 59:
            return reply(token, "Ví dụ: /giokiemsoat 07:30")
        t = f"{int(mt.group(1)):02d}:{int(mt.group(2) or 0):02d}"
        ensure_group(group_id)
        with _db_lock, db() as c:
            c.execute("UPDATE groups SET ks_time=?, ks_enabled=1 WHERE group_id=?", (t, group_id))
        return reply(token, f"⏰ Mỗi ngày {t} bot sẽ bốc thăm người kiểm soát.")

    if cmd in ("/tatkiemsoat", "/batkiemsoat"):
        on = 1 if cmd == "/batkiemsoat" else 0
        ensure_group(group_id)
        with _db_lock, db() as c:
            c.execute("UPDATE groups SET ks_enabled=? WHERE group_id=?", (on, group_id))
        return reply(token, "✅ Đã bật: mỗi ngày bot tự bốc ngẫu nhiên nếu quản lý chưa chỉ định." if on
                     else "⏸ Đã tắt bốc thăm người kiểm soát.")

    if cmd == "/luu":
        # "/luu Từ khóa Nội dung" hoặc "/luu Từ khóa" (xuống dòng) "Nội dung"; không nội dung -> chờ ảnh
        first, _, rest = args.partition("\n")
        if not first.strip():
            return reply(token, "Cú pháp:\n/luu Từ khóa\nNội dung (xuống dòng)\n\n"
                                "Lưu ảnh: gõ /luu Từ khóa rồi gửi ảnh ngay sau đó.\nVí dụ:\n/luu Quy trình\nBước 1: ...")
        if rest.strip():                       # nhiều dòng: dòng đầu là từ khóa
            label, content = first.strip(), rest.strip()
        elif " " in first.strip():             # 1 dòng: từ đầu là từ khóa
            label, content = first.strip().split(" ", 1)
        else:
            label, content = first.strip(), ""
        if content:
            save_note(group_id, label, text=content)
            return reply(token, f"✅ Đã lưu \"{label}\". Gõ /xem {label} để xem.\n"
                                f"(Muốn kèm ảnh: gõ /luu {label} rồi gửi ảnh)")
        _pending_img[(group_id, user_id)] = (note_key(label), label, now() + timedelta(minutes=3))
        return reply(token, f"📷 Gửi ảnh cho \"{label}\" trong 3 phút tới.\n"
                            f"(Muốn lưu chữ: /luu {label} rồi xuống dòng ghi nội dung)")

    if cmd == "/xem":
        if not args:
            return reply(token, notes_list(group_id))
        msgs = note_messages(group_id, args)
        if not msgs:
            return reply(token, f"Không thấy \"{args}\".\n\n" + notes_list(group_id))
        return _send_reply_with_notices(token, msgs)

    if cmd in ("/sotay", "/ds"):
        return reply(token, notes_list(group_id))

    if cmd == "/xoaluu":
        with _db_lock, db() as c:
            n_del = c.execute("DELETE FROM notes WHERE group_id=? AND key=?", (group_id, note_key(args))).rowcount
        return reply(token, f"🗑 Đã xóa \"{args}\"." if n_del else "Không thấy từ khóa đó. Xem: /sotay")

    if cmd == "/lichnhac":
        mt = re.match(r"^(\d{1,2})\s*[:hg]\s*(\d{2})?\s+(.+)$", args, flags=re.S)
        if not mt or int(mt.group(1)) > 23 or int(mt.group(2) or 0) > 59:
            return reply(token, "Cú pháp: /lichnhac 22:45 Nội dung tin nhắn\n"
                                "Ví dụ: /lichnhac 22h45 Hết giờ làm việc chúc team ngủ ngon")
        hm = f"{int(mt.group(1)):02d}:{int(mt.group(2) or 0):02d}"
        text = mt.group(3).strip().strip('"“”')
        n = now()
        with _db_lock, db() as c:
            # đã qua giờ hôm nay -> bắt đầu từ ngày mai
            last = n.strftime("%Y-%m-%d") if n.strftime("%H:%M") >= hm else None
            c.execute("INSERT INTO schedules (group_id,hm,text,last_date) VALUES (?,?,?,?)",
                      (group_id, hm, text, last))
        return reply(token, f"⏰ Đã đặt lịch: đúng {hm} hằng ngày bot gửi:\n\"{text}\"\n\n"
                            f"Xem lịch: /dslich · Xóa: /xoalich <số>")

    if cmd == "/dslich":
        with _db_lock, db() as c:
            rows = c.execute("SELECT * FROM schedules WHERE group_id=? ORDER BY hm", (group_id,)).fetchall()
        if not rows:
            return reply(token, "Chưa có lịch nhắc nào. Đặt lịch: /lichnhac 22:45 Nội dung")
        return reply(token, "⏰ Lịch nhắc hằng ngày:\n" +
                     "\n".join(f"{r['id']}. {r['hm']} – {r['text'][:80]}" for r in rows))

    if cmd == "/xoalich":
        with _db_lock, db() as c:
            n_del = c.execute("DELETE FROM schedules WHERE group_id=? AND id=?",
                              (group_id, args.strip() or "-1")).rowcount
        return reply(token, "🗑 Đã xóa lịch." if n_del else "Không thấy lịch số đó. Xem số bằng /dslich")

    if cmd == "/yeu":
        data = load_report(group_id)
        if not data:
            return reply(token, "Chưa có file thi đua. Quản lý gửi file Excel (THI_DUA...xlsx) vào nhóm là bot tự đọc.")
        a = strip_accents(args)
        if not args:
            return _send_reply_with_notices(token, basic_messages(group_id, data))
        if a in ("nhom", "nhom hang", "chi tiet", "chitiet"):
            return _send_reply_with_notices(token, weak_messages(group_id, data))
        gs = find_groups(data, re.sub(r"^\s*nh[oó]m\s*", "", args, flags=re.I))
        if gs:                                            # tên/số nhóm hàng
            return _send_reply_with_notices(token, [group_message(group_id, data, g) for g in gs[:4]])
        out = weak_messages(group_id, data, who=args)     # tên nhân viên
        if "Không thấy" in out[0].get("text", ""):
            names = ", ".join(f"{g['no']} {g['name']}" for g in data["groups"])
            return reply(token, f"Không thấy nhóm hàng hay nhân viên \"{args}\".\nCác nhóm hàng: {names}")
        return _send_reply_with_notices(token, out)

    if cmd == "/huy":
        s = latest_session(group_id)
        if not s or s["announced"]:
            return reply(token, "Không có đợt điểm danh nào đang mở để hủy.")
        with _db_lock, db() as c:
            c.execute("DELETE FROM checkins WHERE session_id=?", (s["id"],))
            c.execute("DELETE FROM sessions WHERE id=?", (s["id"],))
        return reply(token, f"🗑 Đã hủy điểm danh: {s['title']}")

    if cmd == "/ketqua":
        s = latest_session(group_id)
        return reply(token, status_text(s) if s else "Nhóm chưa có đợt điểm danh nào.")

    if cmd == "/baocao":
        return reply(token, report_text(group_id, strip_accents(args)))

    if cmd == "/thanhvien":
        mgr = managers(group_id)
        ms = [m for m in active_members(group_id) if m["user_id"] not in mgr]
        body = "\n".join(f"{i}. {m['name']}" for i, m in enumerate(ms, 1)) or "(chưa có ai)"
        return reply(token, f"👥 Đang theo dõi {len(ms)} người:\n{body}")

    if cmd == "/xoatv":
        key = strip_accents(args.lstrip("@"))
        hits = [m for m in active_members(group_id) if key and key in strip_accents(m["name"])]
        if len(hits) != 1:
            return reply(token, "Không tìm thấy hoặc có nhiều người trùng tên. Gõ rõ hơn, ví dụ: /xoatv Lan Anh")
        with _db_lock, db() as c:
            c.execute("UPDATE members SET active=0 WHERE group_id=? AND user_id=?", (group_id, hits[0]["user_id"]))
        return reply(token, f"Đã bỏ {hits[0]['name']} khỏi danh sách theo dõi.")

    if cmd in ("/huongdan", "/help"):
        return reply(token, HELP)


def list_checkin(group_id, names):
    """Ghi nhận điểm danh cho các tên trong danh sách đánh số. None nếu không có đợt điểm danh."""
    with _db_lock, db() as c:
        s = c.execute("SELECT * FROM sessions WHERE group_id=? AND IFNULL(assignees,'')='' "
                      "ORDER BY id DESC LIMIT 1", (group_id,)).fetchone()
    if not s or now() > parse_iso(s["deadline"]) + timedelta(hours=24):
        return None
    marked = []
    for raw in names:
        nm = re.sub(r"[^\w\s]", " ", raw).split()
        if not nm:
            continue
        uid = staff_uid(group_id, " ".join(nm), {}) or staff_uid(group_id, nm[-1], {})
        if uid:
            t, before = do_checkin(s, uid, "[danh sách]")
            if t:
                marked.append(uid)
    return marked


def try_checkin(group_id, user_id, name, text, token, is_image=False):
    s = None
    with _db_lock, db() as c:
        for r in c.execute("SELECT * FROM sessions WHERE group_id=? AND assignees LIKE ? ORDER BY deadline",
                           (group_id, f"%{user_id}%")).fetchall():
            if user_id in r["assignees"].split(",") and not c.execute(
                    "SELECT 1 FROM checkins WHERE session_id=? AND user_id=?", (r["id"], user_id)).fetchone() \
                    and now() <= parse_iso(r["deadline"]) + timedelta(hours=24):
                s = r
                break
    if s is None:
        s = latest_session(group_id)
        if s and (s["assignees"] or "") and user_id not in s["assignees"].split(","):
            return                                   # việc giao riêng cho người khác
    if not s or now() > parse_iso(s["deadline"]) + timedelta(hours=24):
        return
    ok = is_image or is_simple_checkin(text) or ai_is_checkin(text, s["title"])
    if not ok:
        return
    t, before = do_checkin(s, user_id, "[ảnh]" if is_image else text)
    if before:
        return  # đã điểm danh rồi, im lặng cho đỡ spam
    dl = parse_iso(s["deadline"])
    if t <= dl:
        reply(token, f"✅ {name} đã điểm danh lúc {t.strftime('%H:%M')}")
    else:
        mins = int((t - dl).total_seconds() // 60)
        reply(token, f"⚠️ {name} điểm danh TRỄ {fmt_late(mins)} (hạn {fmt_time(dl)})")


def _send_reply_with_notices(token, msgs):
    if getattr(_ctx, "token", None) == token and not getattr(_ctx, "used", True):
        _ctx.used = True
        msgs = msgs + due_notices(_ctx.group_id)
    _send_reply(token, msgs)


def handle_event(ev):
    src = ev.get("source", {})
    group_id = src.get("groupId") or src.get("roomId")
    token = ev.get("replyToken")
    _ctx.token, _ctx.group_id, _ctx.used = token, group_id, not (group_id and token)
    try:
        _handle_event(ev)
    finally:
        if not _ctx.used:                               # không ai cần trả lời -> vẫn gửi nhắc ké nếu đến hạn
            _ctx.used = True
            _send_reply(token, due_notices(group_id))


def _handle_event(ev):
    src = ev.get("source", {})
    group_id = src.get("groupId") or src.get("roomId")
    token = ev.get("replyToken")
    etype = ev.get("type")

    if etype == "join" and group_id:
        return reply(token, "Xin chào! Gõ /huongdan để xem cách dùng.\n"
                            "👑 Quản lý gõ /quanly để nhận quyền quản lý.\n"
                            "Mọi người hãy nhắn \"có\" một lần để bot ghi nhận thành viên nhé.")
    if etype == "memberJoined" and group_id:
        for m in ev.get("joined", {}).get("members", []):
            if m.get("userId"):
                remember_member(group_id, m["userId"])
        return
    if etype == "memberLeft" and group_id:
        for m in ev.get("left", {}).get("members", []):
            with _db_lock, db() as c:
                c.execute("UPDATE members SET active=0 WHERE group_id=? AND user_id=?", (group_id, m.get("userId")))
        return
    if etype != "message":
        return
    if not group_id:
        return reply(token, "Hãy thêm bot vào một nhóm LINE để dùng tính năng điểm danh.")

    user_id = src.get("userId")
    if not user_id:
        return
    name = remember_member(group_id, user_id)
    ensure_group(group_id)
    msg = ev.get("message", {})
    if msg.get("type") == "text":
        text = msg.get("text", "").strip()
        mentionees = msg.get("mention", {}).get("mentionees", [])
        if text.startswith("/"):
            return handle_command(group_id, user_id, text, token, mentionees)
        # Quản lý giao người kiểm soát bằng câu bình thường: "Hôm nay @Nguyên kiểm soát"
        manager = is_manager(group_id, user_id)
        if manager and "kiem soat" in strip_accents(text) and not DEADLINE_RE.search(strip_accents(text)):
            uid = find_person(group_id, text, mentionees)
            if uid:
                return reply(token, controller_text(set_controller(group_id, uid)))
        plain = re.sub(r"@\S+", " ", text)              # bỏ tên được tag trước khi đọc giờ
        title, dl = auto_deadline(plain) if manager else (None, None)
        tagged = resolve_mentions(group_id, text, mentionees) if dl else []
        if dl and tagged:                                   # giao riêng cho leader được tag
            if create_session(group_id, user_id, title, dl, tagged):
                return _send_reply_with_notices(token, [mention_msg(
                    f"📌 Đã giao {{TAGS}}: \"{title}\"\n⏰ Hạn chót: {fmt_time(dl)}\n"
                    f"Bot sẽ nhắc trước hạn 30 phút. Xong thì gửi ảnh hoặc nhắn \"xong\".", tagged)])
            return
        if dl and final_tag_on(group_id):                   # điểm danh cả nhóm: chỉ nhóm LLV
            if create_session(group_id, user_id, title, dl):
                mg = managers(group_id)
                n = len([m for m in active_members(group_id) if m["user_id"] not in mg and m["user_id"] != user_id])
                return reply(token, f"📢 Bot đã tự tạo điểm danh:\n{title}\n⏰ Hạn chót: {fmt_time(dl)}\n\n"
                                    f"Điểm danh: điền tên vào danh sách, gửi ảnh hoặc nhắn \"xong\". Đang theo dõi {n} người.\n"
                                    f"(Nhầm thì gõ /huy để hủy)")
            return
        # Danh sách điểm danh kiểu "1. Thảo\n2. Uy\n3. Hiệp" -> ghi nhận từng tên
        listed = re.findall(r"(?m)^\s*\d{1,2}\s*[.)\-:]?\s*([^\W\d_][^\n]{0,30}?)\s*$", text)
        if len(listed) >= 1 and not text.startswith("/"):
            if list_checkin(group_id, listed):
                return
        # Gõ đúng tên nhóm hàng (vd "ĐIỆN TỬ", "smf tab android") -> đọc riêng nhóm đó
        if len(text) <= 40:
            data = load_report(group_id)
            if data:
                norm = lambda x: re.sub(r"[^a-z0-9]+", " ", strip_accents(x)).strip()
                key = norm(re.sub(r"^\s*nh[oó]m\s*", "", text, flags=re.I))
                gs = [g for g in data["groups"] if norm(g["name"]) == key]
                if gs:
                    return _send_reply_with_notices(token, [group_message(group_id, data, g) for g in gs])
        return try_checkin(group_id, user_id, name, text, token)
    if msg.get("type") == "image":
        pend = _pending_img.get((group_id, user_id))
        if pend and now() <= pend[2]:
            _pending_img.pop((group_id, user_id), None)
            try:
                os.makedirs(IMG_DIR, exist_ok=True)
                fname = f"{abs(hash(group_id)) % 10**8}_{pend[0]}_{int(time.time())}.jpg"
                with open(os.path.join(IMG_DIR, fname), "wb") as f:
                    f.write(download_content(msg["id"]))
                save_note(group_id, pend[1], image=fname)
                return reply(token, f"✅ Đã lưu ảnh cho \"{pend[1]}\". Gõ /xem {pend[1]} để xem.")
            except Exception as e:
                print("save image error:", e)
                return reply(token, "Không lưu được ảnh, thử lại nhé.")
        if (GEMINI_API_KEY or ANTHROPIC_API_KEY) and managers(group_id) and is_manager(group_id, user_id) \
                and not ensure_group(group_id)["img_off"]:
            _ctx.used = True                       # trả lời sau khi AI đọc xong
            return analyze_image_async(group_id, msg["id"], token)

        return try_checkin(group_id, user_id, name, "", token, is_image=True)
    if msg.get("type") == "file" and msg.get("fileName", "").lower().endswith((".xlsx", ".xlsm")):
        if not is_manager(group_id, user_id):
            return
        try:
            data = parse_thidua(download_content(msg["id"]))
        except Exception as e:
            print("xlsx error:", e)
            return reply(token, "Không đọc được file này. Hãy gửi đúng file thi đua dạng .xlsx nhé.")
        if not data or not data["groups"]:
            return reply(token, "File không có sheet '20 nhóm - 11 nhân viên' nên bot không đọc được.")
        save_report(group_id, data)
        return _send_reply_with_notices(token, basic_messages(group_id, data))


@app.post("/callback")
def callback():
    body = request.get_data()
    if not verify_signature(body, request.headers.get("X-Line-Signature")):
        abort(400)
    for ev in json.loads(body).get("events", []):
        try:
            handle_event(ev)
        except Exception as e:
            print("Event error:", e)
    return "OK"


@app.get("/")
def health():
    return "Bot điểm danh đang chạy ✅"


# ----------------------------------------------------------------- báo khi hết hạn
def deadline_watcher():
    while True:
        try:
            ensure_default_schedules()
            run_schedules()        # tin nhắn hằng ngày luôn gửi đúng giờ
            run_final_pushes()     # báo hết hạn đúng giờ (nhóm đã bật /baodunggio)
        except Exception as e:
            print("Schedule error:", e)
        if not PUSH_MODE:          # chế độ miễn phí: các thông báo khác gửi kèm ("nhắc ké")
            time.sleep(20)
            continue
        try:
            with _db_lock, db() as c:
                due = c.execute("SELECT * FROM sessions WHERE announced=0 AND deadline<=?",
                                (iso(now()),)).fetchall()
            for s in due:
                with _db_lock, db() as c:
                    c.execute("UPDATE sessions SET announced=1 WHERE id=?", (s["id"],))
                push(s["group_id"], status_text(s, final=True))
            n = now()
            today, hm = n.strftime("%Y-%m-%d"), n.strftime("%H:%M")
            with _db_lock, db() as c:
                groups = c.execute(
                    "SELECT * FROM groups WHERE ks_enabled=1 AND (ks_date IS NULL OR ks_date<>?) AND ks_time<=?",
                    (today, hm)).fetchall()
            for g in groups:
                m = pick_controller(g["group_id"])
                if m:
                    push(g["group_id"], controller_text(m["name"]))
        except Exception as e:
            print("Watcher error:", e)
        time.sleep(30)


init_db()
threading.Thread(target=deadline_watcher, daemon=True).start()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))
