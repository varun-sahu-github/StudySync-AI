import os
import io
import sqlite3
import tempfile
import random
import string
from pathlib import Path
from functools import wraps

import pytesseract
from PIL import Image
from pdf2image import convert_from_bytes
from flask import Flask, render_template, request, redirect, url_for, flash, g, session
from werkzeug.security import generate_password_hash, check_password_hash
from groq import Groq

GROQ_API_KEY = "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"

# Poppler binaries bundled in the project folder (Windows).
# Falls back to None so pdf2image uses PATH on Linux/macOS.
_POPPLER_PATH = None
_local = Path(__file__).parent / "poppler"
if _local.exists():
    bins = sorted(_local.rglob("pdfinfo.exe"))
    if bins:
        _POPPLER_PATH = str(bins[0].parent)

# Tesseract executable — probe common Windows install locations then fall
# back to letting pytesseract find it via PATH (Linux/macOS).
_TESS_CANDIDATES = [
    r"C:\Program Files\Tesseract-OCR\tesseract.exe",
    r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
    r"C:\Tesseract-OCR\tesseract.exe",
]
for _t in _TESS_CANDIDATES:
    if Path(_t).exists():
        pytesseract.pytesseract.tesseract_cmd = _t
        break

app = Flask(__name__)
app.secret_key = "studysync-dev-secret"

DATABASE = "studysync.db"


# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------

def get_db():
    db = getattr(g, "_database", None)
    if db is None:
        db = g._database = sqlite3.connect(DATABASE)
        db.row_factory = sqlite3.Row
    return db


@app.teardown_appcontext
def close_db(exc):
    db = getattr(g, "_database", None)
    if db is not None:
        db.close()


def _generate_join_code(db):
    """Generate a unique 8-char join code like MATH-7K2P."""
    chars = string.ascii_uppercase + string.digits
    while True:
        part1 = "".join(random.choices(string.ascii_uppercase, k=4))
        part2 = "".join(random.choices(chars, k=4))
        code  = f"{part1}-{part2}"
        if not db.execute("SELECT 1 FROM classrooms WHERE join_code = ?", (code,)).fetchone():
            return code


def init_db():
    db = sqlite3.connect(DATABASE)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            username      TEXT    NOT NULL UNIQUE,
            email         TEXT    NOT NULL UNIQUE,
            password_hash TEXT    NOT NULL,
            role          TEXT    NOT NULL DEFAULT 'student'
                              CHECK(role IN ('student','teacher')),
            created_at    DATETIME DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS uploads (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            filename    TEXT    NOT NULL,
            notes       TEXT,
            uploaded_at DATETIME DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS notes (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id        INTEGER,
            subject        TEXT,
            filename       TEXT    NOT NULL,
            extracted_text TEXT,
            ai_summary     TEXT,
            created_at     DATETIME DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS tasks (
            id       INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id  INTEGER,
            subject  TEXT,
            title    TEXT    NOT NULL,
            type     TEXT    CHECK(type IN ('exam', 'assignment')),
            due_date TEXT
        );

        CREATE TABLE IF NOT EXISTS messages (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            role       TEXT NOT NULL,
            content    TEXT NOT NULL,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS classrooms (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            name       TEXT    NOT NULL,
            subject    TEXT,
            join_code  TEXT    NOT NULL UNIQUE,
            teacher_id INTEGER NOT NULL,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS memberships (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            classroom_id INTEGER NOT NULL,
            student_id   INTEGER NOT NULL,
            status       TEXT    NOT NULL DEFAULT 'pending'
                             CHECK(status IN ('pending','approved','rejected')),
            created_at   DATETIME DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(classroom_id, student_id)
        );

        CREATE TABLE IF NOT EXISTS class_notes (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            classroom_id INTEGER NOT NULL,
            title        TEXT    NOT NULL,
            filename     TEXT    NOT NULL,
            file_data    BLOB    NOT NULL,
            uploaded_at  DATETIME DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS announcements (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            classroom_id INTEGER NOT NULL,
            message      TEXT    NOT NULL,
            created_at   DATETIME DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS assignments (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            classroom_id INTEGER NOT NULL,
            title        TEXT    NOT NULL,
            description  TEXT,
            due_date     TEXT,
            max_marks    INTEGER NOT NULL DEFAULT 100,
            created_at   DATETIME DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS submissions (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            assignment_id INTEGER NOT NULL,
            student_id    INTEGER NOT NULL,
            text_answer   TEXT,
            filename      TEXT,
            file_data     BLOB,
            submitted_at  DATETIME DEFAULT CURRENT_TIMESTAMP,
            marks         INTEGER,
            feedback      TEXT,
            UNIQUE(assignment_id, student_id)
        );
    """)
    # Safe migrations for previously existing databases
    cols = [r[1] for r in db.execute("PRAGMA table_info(users)").fetchall()]
    if "role" not in cols:
        db.execute("ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'student'")
    db.commit()
    db.close()


# ---------------------------------------------------------------------------
# Auth helpers
# ---------------------------------------------------------------------------

def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if "user_id" not in session:
            flash("Please log in to access that page.", "error")
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return decorated


def teacher_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if "user_id" not in session:
            flash("Please log in.", "error")
            return redirect(url_for("login"))
        if session.get("role") != "teacher":
            flash("This page is for teachers only.", "error")
            return redirect(url_for("dashboard"))
        return f(*args, **kwargs)
    return decorated


def student_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if "user_id" not in session:
            flash("Please log in.", "error")
            return redirect(url_for("login"))
        if session.get("role") != "student":
            flash("This page is for students only.", "error")
            return redirect(url_for("teacher_dashboard"))
        return f(*args, **kwargs)
    return decorated


@app.route("/register", methods=["GET", "POST"])
def register():
    if "user_id" in session:
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        email    = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        confirm  = request.form.get("confirm", "")
        role     = request.form.get("role", "student")
        if role not in ("student", "teacher"):
            role = "student"

        error = None
        if not username or not email or not password:
            error = "All fields are required."
        elif len(username) < 3:
            error = "Username must be at least 3 characters."
        elif len(password) < 6:
            error = "Password must be at least 6 characters."
        elif password != confirm:
            error = "Passwords do not match."
        else:
            db = get_db()
            if db.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone():
                error = "That username is already taken."
            elif db.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone():
                error = "An account with that email already exists."

        if error:
            flash(error, "error")
        else:
            db = get_db()
            db.execute(
                "INSERT INTO users (username, email, password_hash, role) VALUES (?, ?, ?, ?)",
                (username, email, generate_password_hash(password), role),
            )
            db.commit()
            flash("Account created! You can now log in.", "success")
            return redirect(url_for("login"))

    return render_template("register.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if "user_id" in session:
        role = session.get("role", "student")
        return redirect(url_for("teacher_dashboard") if role == "teacher" else url_for("dashboard"))
    if request.method == "POST":
        identifier = request.form.get("identifier", "").strip()
        password   = request.form.get("password", "")

        db   = get_db()
        user = db.execute(
            "SELECT * FROM users WHERE username = ? OR email = ?",
            (identifier, identifier.lower()),
        ).fetchone()

        if user is None or not check_password_hash(user["password_hash"], password):
            flash("Invalid username/email or password.", "error")
        else:
            session.clear()
            session["user_id"]  = user["id"]
            session["username"] = user["username"]
            session["role"]     = user["role"]
            if user["role"] == "teacher":
                return redirect(url_for("teacher_dashboard"))
            return redirect(url_for("dashboard"))

    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    flash("You have been logged out.", "success")
    return redirect(url_for("login"))


# ---------------------------------------------------------------------------
# Routes — student dashboard (existing)
# ---------------------------------------------------------------------------

@app.route("/")
@login_required
def dashboard():
    # Teachers who land on / get redirected to their own dashboard
    if session.get("role") == "teacher":
        return redirect(url_for("teacher_dashboard"))
    from datetime import date
    db = get_db()
    user_id = session["user_id"]
    # Notes grouped by subject, sorted by count descending
    notes_by_subject = db.execute("""
        SELECT COALESCE(subject, 'Uncategorised') AS subject,
               COUNT(*) AS note_count
        FROM   notes
        WHERE  user_id = ?
        GROUP  BY subject
        ORDER  BY note_count DESC
    """, (user_id,)).fetchall()
    # Total note count for the stat tile
    total_notes = sum(r["note_count"] for r in notes_by_subject)
    # 3 nearest upcoming tasks (due_date >= today, NULLs excluded)
    today = date.today().isoformat()
    upcoming_tasks = db.execute("""
        SELECT * FROM tasks
        WHERE  user_id = ?
          AND  due_date IS NOT NULL
          AND  due_date >= ?
        ORDER  BY due_date ASC
        LIMIT  3
    """, (user_id, today)).fetchall()
    return render_template(
        "index.html",
        notes_by_subject=notes_by_subject,
        total_notes=total_notes,
        upcoming_tasks=upcoming_tasks,
        today=today,
    )


ALLOWED_EXTENSIONS = {"pdf", "png", "jpg", "jpeg", "tiff", "bmp", "gif", "webp"}

def _allowed(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS

def _extract_text(file_bytes, filename):
    """Return OCR text for a PDF or image upload."""
    import io
    ext = filename.rsplit(".", 1)[1].lower()
    if ext == "pdf":
        pages = convert_from_bytes(file_bytes, poppler_path=_POPPLER_PATH)
        return "\n\n".join(pytesseract.image_to_string(p) for p in pages)
    else:
        img = Image.open(io.BytesIO(file_bytes))
        return pytesseract.image_to_string(img)


def _summarize(text):
    """Send OCR text to Groq and return a summary + flashcards string."""
    client = Groq(api_key=GROQ_API_KEY)
    prompt = (
        "You are a study assistant. Given the following extracted text from a study document, "
        "produce TWO sections:\n\n"
        "1. **Summary** – a concise paragraph (3-5 sentences) capturing the key ideas.\n\n"
        "2. **Flashcards** – exactly 3 to 5 Q&A pairs in this format:\n"
        "   Q: <question>\n"
        "   A: <answer>\n\n"
        "Return only these two sections, no extra commentary.\n\n"
        "--- DOCUMENT TEXT ---\n"
        + text[:8000]   # stay well within context limits
    )
    response = client.chat.completions.create(
        model="qwen/qwen3.8-27b",
        messages=[{"role": "user", "content": prompt}],
        temperature=0.3,
    )
    return response.choices[0].message.content.strip()


@app.route("/upload", methods=["GET", "POST"])
@login_required
def upload():
    extracted_text = None
    ai_summary = None
    user_id = session["user_id"]
    if request.method == "POST":
        file    = request.files.get("file")
        subject = request.form.get("subject", "").strip() or None

        if not file or file.filename == "":
            flash("Please choose a file to upload.", "error")
        elif not _allowed(file.filename):
            flash("Unsupported file type. Upload a PDF or image.", "error")
        else:
            file_bytes = file.read()
            try:
                extracted_text = _extract_text(file_bytes, file.filename)
            except Exception as e:
                flash(f"Text extraction failed: {e}", "error")
                extracted_text = None

            if extracted_text:
                try:
                    ai_summary = _summarize(extracted_text)
                except Exception as e:
                    flash(f"AI summary failed: {e}", "error")

            db = get_db()
            db.execute(
                "INSERT INTO notes (user_id, subject, filename, extracted_text, ai_summary) VALUES (?, ?, ?, ?, ?)",
                (user_id, subject, file.filename, extracted_text, ai_summary),
            )
            db.commit()
            flash(f"'{file.filename}' uploaded and processed.", "success")

    notes = get_db().execute(
        "SELECT id, subject, filename, created_at, "
        "SUBSTR(extracted_text, 1, 120) AS preview FROM notes WHERE user_id = ? ORDER BY created_at DESC",
        (user_id,),
    ).fetchall()
    return render_template(
        "upload.html",
        notes=notes,
        extracted_text=extracted_text,
        ai_summary=ai_summary,
    )


@app.route("/tracker", methods=["GET", "POST"])
@login_required
def tracker():
    from datetime import date
    db = get_db()
    user_id = session["user_id"]
    if request.method == "POST":
        action = request.form.get("action")
        if action == "add":
            title     = request.form.get("title", "").strip()
            subject   = request.form.get("subject", "").strip() or None
            task_type = request.form.get("type", "").strip() or None
            due_date  = request.form.get("due_date", "").strip() or None
            if title:
                db.execute(
                    "INSERT INTO tasks (user_id, subject, title, type, due_date) VALUES (?, ?, ?, ?, ?)",
                    (user_id, subject, title, task_type, due_date),
                )
                db.commit()
        elif action == "delete":
            task_id = request.form.get("task_id")
            db.execute("DELETE FROM tasks WHERE id = ? AND user_id = ?", (task_id, user_id))
            db.commit()
        return redirect(url_for("tracker"))
    # NULL due_dates sorted last so dated tasks always appear first
    tasks = db.execute(
        "SELECT * FROM tasks WHERE user_id = ? ORDER BY due_date IS NULL ASC, due_date ASC",
        (user_id,),
    ).fetchall()
    return render_template("tracker.html", tasks=tasks, today=date.today().isoformat())


@app.route("/notes")
@login_required
def notes_library():
    db = get_db()
    user_id = session["user_id"]
    # Fetch all notes, ordered by subject then filename
    rows = db.execute(
        "SELECT id, subject, filename, created_at, "
        "SUBSTR(ai_summary, 1, 160) AS summary_preview "
        "FROM notes WHERE user_id = ? ORDER BY subject ASC, filename ASC",
        (user_id,),
    ).fetchall()

    # Group into {subject_label: [note, ...]}
    from collections import OrderedDict
    subjects = OrderedDict()
    for r in rows:
        label = r["subject"] if r["subject"] else "Uncategorised"
        subjects.setdefault(label, []).append(r)

    return render_template("notes_library.html", subjects=subjects)


@app.route("/notes/<int:note_id>", methods=["GET", "POST"])
@login_required
def note_view(note_id):
    db = get_db()
    user_id = session["user_id"]

    note = db.execute(
        "SELECT * FROM notes WHERE id = ? AND user_id = ?",
        (note_id, user_id),
    ).fetchone()
    if note is None:
        flash("Note not found.", "error")
        return redirect(url_for("notes_library"))

    # Per-note chat history stored in session keyed by note id
    hist_key = f"note_chat_{note_id}"
    if hist_key not in session:
        session[hist_key] = []

    if request.method == "POST":
        if request.form.get("action") == "clear":
            session[hist_key] = []
            session.modified = True
            return redirect(url_for("note_view", note_id=note_id))

        question = request.form.get("message", "").strip()
        if question:
            # Build context from this single note
            context_parts = []
            if note["extracted_text"]:
                context_parts.append(
                    f"--- {note['filename']} | OCR TEXT ---\n{note['extracted_text'].strip()}"
                )
            if note["ai_summary"]:
                context_parts.append(
                    f"--- {note['filename']} | AI SUMMARY ---\n{note['ai_summary'].strip()}"
                )
            context = "\n\n".join(context_parts)

            first_user_content = (
                f"{question}\n\n--- CONTEXT ---\n{context}" if context else question
            )

            recent = session[hist_key][-6:]
            groq_messages = [
                {
                    "role": "system",
                    "content": (
                        "You are a study assistant. Answer the student's question "
                        "using only the provided document context. "
                        "If the answer is not in the context, say so clearly."
                    ),
                }
            ]
            groq_messages.extend(recent)
            groq_messages.append({"role": "user", "content": first_user_content})

            try:
                client = Groq(api_key=GROQ_API_KEY)
                response = client.chat.completions.create(
                    model="qwen/qwen3.8-27b",
                    messages=groq_messages,
                    temperature=0.2,
                )
                reply = response.choices[0].message.content.strip()
            except Exception as e:
                reply = f"Error contacting AI: {e}"

            session[hist_key].append({"role": "user", "content": question})
            session[hist_key].append({"role": "assistant", "content": reply})
            session.modified = True

        return redirect(url_for("note_view", note_id=note_id))

    # Fetch all notes for the same subject for the sidebar list
    subject_notes = db.execute(
        "SELECT id, filename, subject FROM notes "
        "WHERE user_id = ? AND (subject = ? OR (subject IS NULL AND ? IS NULL)) "
        "ORDER BY filename ASC",
        (user_id, note["subject"], note["subject"]),
    ).fetchall()

    return render_template(
        "note_view.html",
        note=note,
        subject_notes=subject_notes,
        chat_history=session[hist_key],
    )


def _build_context(db, user_id, subject_filter=None):
    """Concatenate notes' extracted_text and ai_summary into a labeled string.

    If subject_filter is given, only notes whose subject matches are included.
    Notes with a NULL subject are included when subject_filter is None or '__none__'.
    """
    if subject_filter and subject_filter != "__all__":
        if subject_filter == "__none__":
            rows = db.execute(
                "SELECT filename, subject, extracted_text, ai_summary FROM notes"
                " WHERE user_id = ? AND subject IS NULL",
                (user_id,),
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT filename, subject, extracted_text, ai_summary FROM notes"
                " WHERE user_id = ? AND subject = ?",
                (user_id, subject_filter),
            ).fetchall()
    else:
        rows = db.execute(
            "SELECT filename, subject, extracted_text, ai_summary FROM notes"
            " WHERE user_id = ?",
            (user_id,),
        ).fetchall()
    if not rows:
        return ""
    parts = []
    for r in rows:
        label = r["filename"]
        if r["subject"]:
            label += f" ({r['subject']})"
        if r["extracted_text"]:
            parts.append(f"--- {label} | OCR TEXT ---\n{r['extracted_text'].strip()}")
        if r["ai_summary"]:
            parts.append(f"--- {label} | AI SUMMARY ---\n{r['ai_summary'].strip()}")
    return "\n\n".join(parts)


@app.route("/chat", methods=["GET", "POST"])
@login_required
def chat():
    db = get_db()
    user_id = session["user_id"]

    # Initialise session history on first visit
    if "chat_history" not in session:
        session["chat_history"] = []

    if request.method == "POST":
        # ── Clear conversation ──────────────────────────────────────────
        if request.form.get("action") == "clear":
            session["chat_history"] = []
            session.modified = True
            return redirect(url_for("chat",
                                    subject_filter=request.form.get("subject_filter", "__all__")))

        question       = request.form.get("message", "").strip()
        subject_filter = request.form.get("subject_filter", "__all__").strip()

        if question:
            # Build the notes context string
            context = _build_context(db, user_id, subject_filter)

            # Attach context only to the first user message in the payload
            if context:
                first_user_content = f"{question}\n\n--- CONTEXT ---\n{context}"
            else:
                first_user_content = question

            # Last 3 exchanges = up to 6 messages (user + assistant pairs)
            recent = session["chat_history"][-6:]

            # Construct the full message list sent to Groq
            groq_messages = [
                {
                    "role": "system",
                    "content": (
                        "Answer the student's question using only the context below. "
                        "If the answer isn't in the context, say so."
                    ),
                }
            ]
            # Replay recent history verbatim (no context re-appended)
            groq_messages.extend(recent)
            # Append the new question (with context on the very first turn too)
            groq_messages.append({"role": "user", "content": first_user_content})

            try:
                client = Groq(api_key=GROQ_API_KEY)
                response = client.chat.completions.create(
                    model="qwen/qwen3.8-27b",
                    messages=groq_messages,
                    temperature=0.2,
                )
                reply = response.choices[0].message.content.strip()
            except Exception as e:
                reply = f"Error contacting AI: {e}"

            # Store the bare question (not the context-annotated one) for display
            session["chat_history"].append({"role": "user",      "content": question})
            session["chat_history"].append({"role": "assistant",  "content": reply})
            session.modified = True

        return redirect(url_for("chat", subject_filter=subject_filter))

    subject_filter = request.args.get("subject_filter", "__all__")
    # Distinct subjects for the dropdown (NULLs represented as __none__)
    subject_rows = db.execute(
        "SELECT DISTINCT subject FROM notes WHERE user_id = ? ORDER BY subject ASC",
        (user_id,),
    ).fetchall()
    subjects = []
    for row in subject_rows:
        if row["subject"]:
            subjects.append(row["subject"])
        else:
            subjects.append(None)   # will render as "Uncategorised"

    no_notes = not db.execute("SELECT 1 FROM notes WHERE user_id = ? LIMIT 1", (user_id,)).fetchone()
    return render_template(
        "chat.html",
        messages=session["chat_history"],
        no_notes=no_notes,
        subjects=subjects,
        subject_filter=subject_filter,
    )


# ---------------------------------------------------------------------------
# Teacher routes
# ---------------------------------------------------------------------------

@app.route("/teacher/dashboard")
@teacher_required
def teacher_dashboard():
    db = get_db()
    user_id = session["user_id"]
    classrooms = db.execute(
        "SELECT c.*, "
        "(SELECT COUNT(*) FROM memberships m WHERE m.classroom_id=c.id AND m.status='approved') AS member_count, "
        "(SELECT COUNT(*) FROM memberships m WHERE m.classroom_id=c.id AND m.status='pending')  AS pending_count "
        "FROM classrooms c WHERE c.teacher_id = ? ORDER BY c.created_at DESC",
        (user_id,),
    ).fetchall()
    return render_template("teacher_dashboard.html", classrooms=classrooms)


@app.route("/teacher/classrooms/create", methods=["GET", "POST"])
@teacher_required
def create_classroom():
    if request.method == "POST":
        name    = request.form.get("name", "").strip()
        subject = request.form.get("subject", "").strip() or None
        if not name:
            flash("Classroom name is required.", "error")
        else:
            db = get_db()
            code = _generate_join_code(db)
            db.execute(
                "INSERT INTO classrooms (name, subject, join_code, teacher_id) VALUES (?, ?, ?, ?)",
                (name, subject, code, session["user_id"]),
            )
            db.commit()
            flash(f"Classroom '{name}' created! Join code: {code}", "success")
            return redirect(url_for("teacher_dashboard"))
    return render_template("create_classroom.html")


@app.route("/teacher/classrooms/<int:classroom_id>", methods=["GET", "POST"])
@teacher_required
def teacher_classroom(classroom_id):
    db = get_db()
    user_id = session["user_id"]
    classroom = db.execute(
        "SELECT * FROM classrooms WHERE id = ? AND teacher_id = ?",
        (classroom_id, user_id),
    ).fetchone()
    if classroom is None:
        flash("Classroom not found.", "error")
        return redirect(url_for("teacher_dashboard"))

    if request.method == "POST":
        action = request.form.get("action")

        if action == "accept":
            m_id = request.form.get("membership_id")
            db.execute(
                "UPDATE memberships SET status='approved' WHERE id=? AND classroom_id=?",
                (m_id, classroom_id),
            )
            db.commit()
            flash("Student approved.", "success")

        elif action == "reject":
            m_id = request.form.get("membership_id")
            db.execute(
                "UPDATE memberships SET status='rejected' WHERE id=? AND classroom_id=?",
                (m_id, classroom_id),
            )
            db.commit()
            flash("Request rejected.", "success")

        elif action == "remove":
            student_id = request.form.get("student_id")
            db.execute(
                "DELETE FROM memberships WHERE classroom_id=? AND student_id=?",
                (classroom_id, student_id),
            )
            db.commit()
            flash("Student removed.", "success")

        elif action == "post_announcement":
            message = request.form.get("message", "").strip()
            if message:
                db.execute(
                    "INSERT INTO announcements (classroom_id, message) VALUES (?, ?)",
                    (classroom_id, message),
                )
                db.commit()
                flash("Announcement posted.", "success")

        elif action == "delete_announcement":
            ann_id = request.form.get("announcement_id")
            db.execute(
                "DELETE FROM announcements WHERE id=? AND classroom_id=?",
                (ann_id, classroom_id),
            )
            db.commit()
            flash("Announcement deleted.", "success")

        elif action == "upload_class_note":
            file  = request.files.get("file")
            title = request.form.get("title", "").strip()
            if not file or file.filename == "":
                flash("Please choose a file.", "error")
            elif not _allowed(file.filename):
                flash("Unsupported file type.", "error")
            elif not title:
                flash("Please give the note a title.", "error")
            else:
                file_data = file.read()
                db.execute(
                    "INSERT INTO class_notes (classroom_id, title, filename, file_data)"
                    " VALUES (?, ?, ?, ?)",
                    (classroom_id, title, file.filename, file_data),
                )
                db.commit()
                flash(f"'{title}' uploaded to classroom.", "success")

        elif action == "delete_class_note":
            cn_id = request.form.get("class_note_id")
            db.execute(
                "DELETE FROM class_notes WHERE id=? AND classroom_id=?",
                (cn_id, classroom_id),
            )
            db.commit()
            flash("Note deleted.", "success")

        elif action == "create_assignment":
            title       = request.form.get("a_title", "").strip()
            description = request.form.get("a_description", "").strip() or None
            due_date    = request.form.get("a_due_date", "").strip() or None
            max_marks   = request.form.get("a_max_marks", "100").strip()
            try:
                max_marks = int(max_marks)
                if max_marks < 1:
                    max_marks = 100
            except ValueError:
                max_marks = 100
            if not title:
                flash("Assignment title is required.", "error")
            else:
                db.execute(
                    "INSERT INTO assignments (classroom_id, title, description, due_date, max_marks)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (classroom_id, title, description, due_date, max_marks),
                )
                db.commit()
                flash(f"Assignment '{title}' created.", "success")

        elif action == "delete_assignment":
            a_id = request.form.get("assignment_id")
            db.execute("DELETE FROM submissions WHERE assignment_id=?", (a_id,))
            db.execute(
                "DELETE FROM assignments WHERE id=? AND classroom_id=?",
                (a_id, classroom_id),
            )
            db.commit()
            flash("Assignment deleted.", "success")

        elif action == "delete_classroom":
            # cascade: submissions → assignments → class_notes → memberships → announcements → classroom
            for row in db.execute(
                "SELECT id FROM assignments WHERE classroom_id=?", (classroom_id,)
            ).fetchall():
                db.execute("DELETE FROM submissions WHERE assignment_id=?", (row["id"],))
            db.execute("DELETE FROM assignments   WHERE classroom_id=?", (classroom_id,))
            db.execute("DELETE FROM memberships   WHERE classroom_id=?", (classroom_id,))
            db.execute("DELETE FROM class_notes   WHERE classroom_id=?", (classroom_id,))
            db.execute("DELETE FROM announcements WHERE classroom_id=?", (classroom_id,))
            db.execute("DELETE FROM classrooms    WHERE id=? AND teacher_id=?", (classroom_id, user_id))
            db.commit()
            flash("Classroom deleted.", "success")
            return redirect(url_for("teacher_dashboard"))

        return redirect(url_for("teacher_classroom", classroom_id=classroom_id))

    assignments_raw = db.execute(
        "SELECT a.*, "
        "(SELECT COUNT(*) FROM submissions s WHERE s.assignment_id=a.id) AS sub_count "
        "FROM assignments a WHERE a.classroom_id=? ORDER BY a.created_at DESC",
        (classroom_id,),
    ).fetchall()
    pending  = db.execute(
        "SELECT m.id AS membership_id, u.username, u.email, m.created_at "
        "FROM memberships m JOIN users u ON u.id=m.student_id "
        "WHERE m.classroom_id=? AND m.status='pending' ORDER BY m.created_at ASC",
        (classroom_id,),
    ).fetchall()
    approved = db.execute(
        "SELECT m.id AS membership_id, u.id AS student_id, u.username, u.email, m.created_at "
        "FROM memberships m JOIN users u ON u.id=m.student_id "
        "WHERE m.classroom_id=? AND m.status='approved' ORDER BY u.username ASC",
        (classroom_id,),
    ).fetchall()
    class_notes   = db.execute(
        "SELECT id, title, filename, uploaded_at FROM class_notes"
        " WHERE classroom_id=? ORDER BY uploaded_at DESC",
        (classroom_id,),
    ).fetchall()
    announcements = db.execute(
        "SELECT id, message, created_at FROM announcements"
        " WHERE classroom_id=? ORDER BY created_at DESC",
        (classroom_id,),
    ).fetchall()
    return render_template(
        "classroom_detail.html",
        classroom=classroom,
        pending=pending,
        approved=approved,
        class_notes=class_notes,
        announcements=announcements,
        assignments=assignments_raw,
        role="teacher",
    )


# ---------------------------------------------------------------------------
# Student classroom routes
# ---------------------------------------------------------------------------

@app.route("/classrooms", methods=["GET", "POST"])
@student_required
def classrooms():
    db = get_db()
    user_id = session["user_id"]

    if request.method == "POST":
        action = request.form.get("action")

        if action == "join":
            code = request.form.get("join_code", "").strip().upper()
            if not code:
                flash("Please enter a join code.", "error")
            else:
                classroom = db.execute(
                    "SELECT * FROM classrooms WHERE join_code = ?", (code,)
                ).fetchone()
                if classroom is None:
                    flash("Invalid join code. Check it and try again.", "error")
                else:
                    existing = db.execute(
                        "SELECT status FROM memberships WHERE classroom_id=? AND student_id=?",
                        (classroom["id"], user_id),
                    ).fetchone()
                    if existing:
                        flash(
                            f"You already have a {existing['status']} request for that classroom.",
                            "error",
                        )
                    else:
                        db.execute(
                            "INSERT INTO memberships (classroom_id, student_id) VALUES (?, ?)",
                            (classroom["id"], user_id),
                        )
                        db.commit()
                        flash(
                            f"Join request sent to '{classroom['name']}'. "
                            "Wait for the teacher to approve.", "success",
                        )

        return redirect(url_for("classrooms"))

    my_memberships = db.execute(
        "SELECT c.id, c.name, c.subject, c.join_code, m.status, m.created_at "
        "FROM memberships m JOIN classrooms c ON c.id=m.classroom_id "
        "WHERE m.student_id=? ORDER BY m.created_at DESC",
        (user_id,),
    ).fetchall()
    return render_template("classrooms.html", memberships=my_memberships)


@app.route("/classrooms/<int:classroom_id>", methods=["GET", "POST"])
@login_required
def student_classroom(classroom_id):
    db = get_db()
    user_id = session["user_id"]

    classroom = db.execute(
        "SELECT * FROM classrooms WHERE id=?", (classroom_id,)
    ).fetchone()
    if classroom is None:
        flash("Classroom not found.", "error")
        return redirect(url_for("classrooms"))

    # Teachers are redirected to their own view
    if session.get("role") == "teacher":
        if classroom["teacher_id"] == user_id:
            return redirect(url_for("teacher_classroom", classroom_id=classroom_id))
        flash("You are not the teacher of this classroom.", "error")
        return redirect(url_for("teacher_dashboard"))

    # Must be an approved student
    membership = db.execute(
        "SELECT * FROM memberships WHERE classroom_id=? AND student_id=?",
        (classroom_id, user_id),
    ).fetchone()
    if membership is None or membership["status"] != "approved":
        flash("You are not an approved member of this classroom.", "error")
        return redirect(url_for("classrooms"))

    if request.method == "POST":
        action = request.form.get("action")
        if action == "leave":
            db.execute(
                "DELETE FROM memberships WHERE classroom_id=? AND student_id=?",
                (classroom_id, user_id),
            )
            db.commit()
            flash(f"You have left '{classroom['name']}'.", "success")
            return redirect(url_for("classrooms"))

        elif action == "submit_assignment":
            from datetime import date
            a_id        = request.form.get("assignment_id")
            text_answer = request.form.get("text_answer", "").strip() or None
            file        = request.files.get("sub_file")
            file_data   = None
            filename    = None

            # Verify the assignment actually belongs to this classroom (prevents
            # a student in classroom A submitting to an assignment in classroom B
            # by crafting the form field).
            valid_assignment = db.execute(
                "SELECT id FROM assignments WHERE id=? AND classroom_id=?",
                (a_id, classroom_id),
            ).fetchone()
            if valid_assignment is None:
                flash("Invalid assignment.", "error")
                return redirect(url_for("student_classroom", classroom_id=classroom_id))

            if file and file.filename:
                if _allowed(file.filename):
                    file_data = file.read()
                    filename  = file.filename
                else:
                    flash("Unsupported file type for submission.", "error")
                    return redirect(url_for("student_classroom", classroom_id=classroom_id))

            if not text_answer and not file_data:
                flash("Please write an answer or attach a file.", "error")
                return redirect(url_for("student_classroom", classroom_id=classroom_id))

            # Upsert — one submission per (assignment, student)
            existing = db.execute(
                "SELECT id FROM submissions WHERE assignment_id=? AND student_id=?",
                (a_id, user_id),
            ).fetchone()
            if existing:
                db.execute(
                    "UPDATE submissions SET text_answer=?, filename=?, file_data=?, submitted_at=CURRENT_TIMESTAMP"
                    " WHERE assignment_id=? AND student_id=?",
                    (text_answer, filename, file_data, a_id, user_id),
                )
            else:
                db.execute(
                    "INSERT INTO submissions (assignment_id, student_id, text_answer, filename, file_data)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (a_id, user_id, text_answer, filename, file_data),
                )
            db.commit()
            flash("Submission saved.", "success")
            return redirect(url_for("student_classroom", classroom_id=classroom_id))

    approved = db.execute(
        "SELECT u.username, u.email "
        "FROM memberships m JOIN users u ON u.id=m.student_id "
        "WHERE m.classroom_id=? AND m.status='approved' ORDER BY u.username ASC",
        (classroom_id,),
    ).fetchall()
    teacher = db.execute(
        "SELECT username FROM users WHERE id=?", (classroom["teacher_id"],)
    ).fetchone()
    class_notes = db.execute(
        "SELECT id, title, filename, uploaded_at FROM class_notes"
        " WHERE classroom_id=? ORDER BY uploaded_at DESC",
        (classroom_id,),
    ).fetchall()
    announcements = db.execute(
        "SELECT id, message, created_at FROM announcements"
        " WHERE classroom_id=? ORDER BY created_at DESC",
        (classroom_id,),
    ).fetchall()

    from datetime import date
    today = date.today().isoformat()
    # For each assignment, attach this student's submission (if any)
    assignments_raw = db.execute(
        "SELECT * FROM assignments WHERE classroom_id=? ORDER BY created_at DESC",
        (classroom_id,),
    ).fetchall()
    # Build list of dicts so we can attach per-student submission + status
    assignments = []
    for a in assignments_raw:
        sub = db.execute(
            "SELECT * FROM submissions WHERE assignment_id=? AND student_id=?",
            (a["id"], user_id),
        ).fetchone()
        # Determine status
        if sub:
            if a["due_date"] and sub["submitted_at"][:10] > a["due_date"]:
                status = "Late"
            else:
                status = "Submitted"
        else:
            status = "Pending"
        assignments.append({"assignment": a, "submission": sub, "status": status})

    return render_template(
        "classroom_detail.html",
        classroom=classroom,
        approved=approved,
        pending=[],
        role="student",
        teacher=teacher,
        class_notes=class_notes,
        announcements=announcements,
        assignments=assignments,
        today=today,
    )


# ---------------------------------------------------------------------------
# Class note download + student "save to my notes"
# ---------------------------------------------------------------------------

@app.route("/class_notes/<int:note_id>/download")
@login_required
def download_class_note(note_id):
    """Serve the raw file for browser download/view."""
    db = get_db()
    user_id = session["user_id"]
    cn = db.execute("SELECT * FROM class_notes WHERE id=?", (note_id,)).fetchone()
    if cn is None:
        flash("Note not found.", "error")
        return redirect(url_for("dashboard"))

    # Verify access: teacher of the classroom OR approved student
    classroom = db.execute(
        "SELECT * FROM classrooms WHERE id=?", (cn["classroom_id"],)
    ).fetchone()
    if session.get("role") == "teacher":
        if classroom["teacher_id"] != user_id:
            flash("Access denied.", "error")
            return redirect(url_for("teacher_dashboard"))
    else:
        mem = db.execute(
            "SELECT status FROM memberships WHERE classroom_id=? AND student_id=?",
            (cn["classroom_id"], user_id),
        ).fetchone()
        if mem is None or mem["status"] != "approved":
            flash("Access denied.", "error")
            return redirect(url_for("classrooms"))

    from flask import send_file
    return send_file(
        io.BytesIO(cn["file_data"]),
        download_name=cn["filename"],
        as_attachment=True,
    )


@app.route("/class_notes/<int:note_id>/save", methods=["POST"])
@student_required
def save_class_note(note_id):
    """Copy a class note into the student's personal notes with OCR + AI summary."""
    db = get_db()
    user_id = session["user_id"]
    cn = db.execute("SELECT * FROM class_notes WHERE id=?", (note_id,)).fetchone()
    if cn is None:
        flash("Note not found.", "error")
        return redirect(url_for("classrooms"))

    # Must be an approved member
    mem = db.execute(
        "SELECT status FROM memberships WHERE classroom_id=? AND student_id=?",
        (cn["classroom_id"], user_id),
    ).fetchone()
    if mem is None or mem["status"] != "approved":
        flash("Access denied.", "error")
        return redirect(url_for("classrooms"))

    subject = request.form.get("subject", "").strip() or None

    # OCR
    extracted_text = None
    try:
        extracted_text = _extract_text(bytes(cn["file_data"]), cn["filename"])
    except Exception as e:
        flash(f"OCR failed: {e}", "error")

    # AI summary
    ai_summary = None
    if extracted_text:
        try:
            ai_summary = _summarize(extracted_text)
        except Exception as e:
            flash(f"AI summary failed: {e}", "error")

    db.execute(
        "INSERT INTO notes (user_id, subject, filename, extracted_text, ai_summary)"
        " VALUES (?, ?, ?, ?, ?)",
        (user_id, subject, cn["filename"], extracted_text, ai_summary),
    )
    db.commit()
    flash(
        f"'{cn['title']}' saved to your Notes"
        + (f" under '{subject}'" if subject else "") + ".",
        "success",
    )
    # Redirect back to the classroom page
    return redirect(url_for("student_classroom", classroom_id=cn["classroom_id"]))


# ---------------------------------------------------------------------------
# Assignment review (teacher)  +  submission download
# ---------------------------------------------------------------------------

@app.route("/teacher/assignments/<int:assignment_id>/review", methods=["GET", "POST"])
@teacher_required
def assignment_review(assignment_id):
    db = get_db()
    user_id = session["user_id"]

    # Verify the assignment belongs to a classroom owned by this teacher
    assignment = db.execute(
        "SELECT a.*, c.name AS classroom_name, c.id AS classroom_id "
        "FROM assignments a JOIN classrooms c ON c.id=a.classroom_id "
        "WHERE a.id=? AND c.teacher_id=?",
        (assignment_id, user_id),
    ).fetchone()
    if assignment is None:
        flash("Assignment not found.", "error")
        return redirect(url_for("teacher_dashboard"))

    if request.method == "POST":
        student_ids = request.form.getlist("student_id")
        for sid in student_ids:
            marks    = request.form.get(f"marks_{sid}", "").strip()
            feedback = request.form.get(f"feedback_{sid}", "").strip() or None
            try:
                marks_val = int(marks) if marks else None
                if marks_val is not None:
                    marks_val = min(max(marks_val, 0), assignment["max_marks"])
            except ValueError:
                marks_val = None
            db.execute(
                "UPDATE submissions SET marks=?, feedback=? "
                "WHERE assignment_id=? AND student_id=?",
                (marks_val, feedback, assignment_id, int(sid)),
            )
        db.commit()
        flash("Marks and feedback saved.", "success")
        return redirect(url_for("assignment_review", assignment_id=assignment_id))

    # All approved students — left-join their submission
    rows = db.execute(
        "SELECT u.id AS student_id, u.username, "
        "s.id AS sub_id, s.text_answer, s.filename, s.submitted_at, s.marks, s.feedback "
        "FROM memberships m "
        "JOIN users u ON u.id=m.student_id "
        "LEFT JOIN submissions s ON s.assignment_id=? AND s.student_id=u.id "
        "WHERE m.classroom_id=? AND m.status='approved' "
        "ORDER BY u.username ASC",
        (assignment_id, assignment["classroom_id"]),
    ).fetchall()

    return render_template(
        "assignment_review.html",
        assignment=assignment,
        rows=rows,
    )


@app.route("/submissions/<int:sub_id>/download")
@login_required
def download_submission(sub_id):
    """Serve the file attached to a submission (teacher of the classroom OR the submitting student)."""
    db = get_db()
    user_id = session["user_id"]

    sub = db.execute("SELECT * FROM submissions WHERE id=?", (sub_id,)).fetchone()
    if sub is None or not sub["file_data"]:
        flash("File not found.", "error")
        # Redirect to the correct home page for each role
        if session.get("role") == "teacher":
            return redirect(url_for("teacher_dashboard"))
        return redirect(url_for("classrooms"))

    assignment = db.execute(
        "SELECT classroom_id FROM assignments WHERE id=?",
        (sub["assignment_id"],),
    ).fetchone()
    classroom = db.execute(
        "SELECT teacher_id FROM classrooms WHERE id=?",
        (assignment["classroom_id"],),
    ).fetchone()

    if session.get("role") == "teacher":
        if classroom["teacher_id"] != user_id:
            flash("Access denied.", "error")
            return redirect(url_for("teacher_dashboard"))
    else:
        if sub["student_id"] != user_id:
            flash("Access denied.", "error")
            return redirect(url_for("classrooms"))

    from flask import send_file
    return send_file(
        io.BytesIO(bytes(sub["file_data"])),
        download_name=sub["filename"],
        as_attachment=True,
    )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    init_db()
    app.run(debug=True)
