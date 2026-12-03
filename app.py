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
LINE_CHANNEL_SECRET = os.environ.get("LINE_CHANNEL_SECRET", "")
LINE_CHANNEL_ACCESS_TOKEN = os.environ.get("LINE_CHANNEL_ACCESS_TOKEN", "")
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
AI_MODEL = os.environ.get("AI_MODEL", "claude-haiku-5-5")
TZ = ZoneInfo(os.environ.get("TIMEZONE", "Asia/Ho_Chi_Minh"))
DB_PATH = os.environ.get("DB_PATH", "data/diemdanh.db")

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
            CREATE TABLE IF NOT EXISTS checkins (
                session_id INTEGER, user_id TEXT, at TEXT, note TEXT,
                PRIMARY KEY (session_id, user_id));
            """
        )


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


def reply(token, text):
    requests.post(f"{LINE_API}/message/reply", headers=line_headers(), timeout=10,
                  json={"replyToken": token, "messages": [{"type": "text", "text": text[:4900]}]})


def push(to, text):
    requests.post(f"{LINE_API}/message/push", headers=line_headers(), timeout=10,
                  json={"to": to, "messages": [{"type": "text", "text": text[:4900]}]})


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
    missing = sorted(m["name"] for m in members if m["user_id"] not in done_ids)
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
    return "\n".join(lines)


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


HELP = """🤖 BOT ĐIỂM DANH – HƯỚNG DẪN

Tạo điểm danh:
/diemdanh Nộp báo cáo 17:00
/diemdanh Họp tuần 05/12 08:30

Mọi người trả lời: có / xong / ok / đã nộp ... (hoặc gửi ảnh)

/ketqua – xem ai đúng giờ, trễ, chưa điểm danh
/baocao – xếp hạng trễ 7 ngày qua
/baocao thang – 30 ngày qua
/baocao tatca – từ trước đến nay
/thanhvien – danh sách đang theo dõi
/xoatv <tên> – bỏ một người khỏi danh sách

Lưu ý: bot chỉ biết những ai đã từng nhắn trong nhóm. Mời mọi người nhắn "có" một lần để bot ghi nhận."""


# ----------------------------------------------------------------- xử lý sự kiện
def handle_command(group_id, user_id, text, token):
    cmd, _, args = text.strip().partition(" ")
    cmd = strip_accents(cmd)
    args = args.strip()

    if cmd in ("/diemdanh", "/dd"):
        title, dl = parse_deadline(args)
        if not dl:
            return reply(token, "Sai cú pháp. Ví dụ:\n/diemdanh Nộp báo cáo 17:00\n/diemdanh Họp 05/12 08:30")
        if dl <= now():
            return reply(token, "Hạn chót phải ở tương lai.")
        with _db_lock, db() as c:
            c.execute("INSERT INTO sessions (group_id,title,created_by,created_at,deadline) VALUES (?,?,?,?,?)",
                      (group_id, title, user_id, iso(now()), iso(dl)))
        n = len(active_members(group_id))
        return reply(token, f"📢 ĐIỂM DANH: {title}\n⏰ Hạn chót: {fmt_time(dl)}\n\n"
                            f"Trả lời \"có\" hoặc \"xong\" để điểm danh.\n"
                            f"Bot đang theo dõi {n} người. Đến hạn bot sẽ báo ai chưa điểm danh.")

    if cmd == "/ketqua":
        s = latest_session(group_id)
        return reply(token, status_text(s) if s else "Nhóm chưa có đợt điểm danh nào.")

    if cmd == "/baocao":
        return reply(token, report_text(group_id, strip_accents(args)))

    if cmd == "/thanhvien":
        ms = active_members(group_id)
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


def try_checkin(group_id, user_id, name, text, token, is_image=False):
    s = latest_session(group_id)
    if not s:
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


def handle_event(ev):
    src = ev.get("source", {})
    group_id = src.get("groupId") or src.get("roomId")
    token = ev.get("replyToken")
    etype = ev.get("type")

    if etype == "join" and group_id:
        return reply(token, "Xin chào! Gõ /huongdan để xem cách dùng.\n"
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
    msg = ev.get("message", {})
    if msg.get("type") == "text":
        text = msg.get("text", "").strip()
        if text.startswith("/"):
            return handle_command(group_id, user_id, text, token)
        return try_checkin(group_id, user_id, name, text, token)
    if msg.get("type") == "image":
        return try_checkin(group_id, user_id, name, "", token, is_image=True)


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
            with _db_lock, db() as c:
                due = c.execute("SELECT * FROM sessions WHERE announced=0 AND deadline<=?",
                                (iso(now()),)).fetchall()
            for s in due:
                with _db_lock, db() as c:
                    c.execute("UPDATE sessions SET announced=1 WHERE id=?", (s["id"],))
                push(s["group_id"], status_text(s, final=True))
        except Exception as e:
            print("Watcher error:", e)
        time.sleep(30)


init_db()
threading.Thread(target=deadline_watcher, daemon=True).start()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))
