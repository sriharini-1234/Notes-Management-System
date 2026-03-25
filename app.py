# app.py — NoteVault Flask Application
from flask import Flask, render_template, request, redirect, session, flash, url_for, jsonify
import mysql.connector
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from itsdangerous import URLSafeTimedSerializer, SignatureExpired, BadSignature
from flask_mail import Mail, Message
import os

# --------------------
# App Initialization
# --------------------
app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "change-this-in-production")

# --------------------
# Mail Configuration
# --------------------
app.config['MAIL_SERVER']         = 'smtp.gmail.com'
app.config['MAIL_PORT']           = 587
app.config['MAIL_USE_TLS']        = True
app.config['MAIL_USERNAME']       = os.environ.get('MAIL_USERNAME', '')
app.config['MAIL_PASSWORD']       = os.environ.get('MAIL_PASSWORD', '')
app.config['MAIL_DEFAULT_SENDER'] = os.environ.get('MAIL_USERNAME', 'noreply@notevault.com')
mail = Mail(app)

# --------------------
# Upload Configuration
# --------------------
UPLOAD_FOLDER = os.path.join('static', 'uploads', 'profile_pics')
ALLOWED_EXT   = {'png', 'jpg', 'jpeg', 'gif', 'webp'}
app.config['UPLOAD_FOLDER']      = UPLOAD_FOLDER
app.config['MAX_CONTENT_LENGTH'] = 5 * 1024 * 1024
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXT

# --------------------
# Tag Color Palette
# --------------------
TAG_COLORS = [
    '#2563eb',  # blue
    '#10b981',  # emerald
    '#f59e0b',  # amber
    '#ef4444',  # red
    '#8b5cf6',  # violet
    '#ec4899',  # pink
    '#06b6d4',  # cyan
    '#f97316',  # orange
]

# --------------------
# Token Helper
# --------------------
def get_serializer():
    return URLSafeTimedSerializer(app.secret_key)

# --------------------
# Database Connection
# --------------------
def get_db_connection():
    return mysql.connector.connect(
        host     = "localhost",
        user     = "root",
        password = "root",        # ← change to your MySQL password
        database = "notesdb"
    )

# --------------------
# Self-Healing DB Schema
# Creates profile_pic column, tags table, note_tags table if missing.
# Works on MySQL 5.7+ (avoids ADD COLUMN IF NOT EXISTS which needs 8.0.3+)
# --------------------
def ensure_db_schema():
    try:
        conn = get_db_connection()
        cur  = conn.cursor(buffered=True)

        # profile_pic column on users
        cur.execute("SHOW COLUMNS FROM users LIKE 'profile_pic'")
        if cur.fetchone() is None:
            cur.execute("ALTER TABLE users ADD COLUMN profile_pic VARCHAR(255) DEFAULT NULL")

        # tags table
        cur.execute("SHOW TABLES LIKE 'tags'")
        if cur.fetchone() is None:
            cur.execute("""
                CREATE TABLE tags (
                    id      INT AUTO_INCREMENT PRIMARY KEY,
                    name    VARCHAR(50)  NOT NULL,
                    color   VARCHAR(7)   NOT NULL DEFAULT '#2563eb',
                    user_id INT          NOT NULL,
                    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                    UNIQUE KEY uq_user_tag (user_id, name)
                )
            """)

        # note_tags junction table
        cur.execute("SHOW TABLES LIKE 'note_tags'")
        if cur.fetchone() is None:
            cur.execute("""
                CREATE TABLE note_tags (
                    note_id INT NOT NULL,
                    tag_id  INT NOT NULL,
                    PRIMARY KEY (note_id, tag_id),
                    FOREIGN KEY (note_id) REFERENCES notes(id)  ON DELETE CASCADE,
                    FOREIGN KEY (tag_id)  REFERENCES tags(id)   ON DELETE CASCADE
                )
            """)

        conn.commit()
        cur.close(); conn.close()
    except Exception:
        pass

ensure_db_schema()

# --------------------
# Context Processor
# --------------------
@app.context_processor
def inject_globals():
    return dict(
        current_user_pic = session.get('profile_pic'),
        tag_colors       = TAG_COLORS,
    )

# ====================
# TAG HELPERS
# ====================

def get_user_tags(user_id, conn):
    """Return all tags for a user with note counts."""
    cur = conn.cursor(dictionary=True, buffered=True)
    cur.execute("""
        SELECT t.id, t.name, t.color,
               COUNT(nt.note_id) AS note_count
        FROM tags t
        LEFT JOIN note_tags nt ON t.id = nt.tag_id
        WHERE t.user_id = %s
        GROUP BY t.id, t.name, t.color
        ORDER BY t.name ASC
    """, (user_id,))
    tags = cur.fetchall()
    cur.close()
    return tags


def attach_tags_to_notes(notes, conn):
    """Attach a 'tags' list to each note dict using a single query."""
    if not notes:
        return notes
    note_ids     = [n['id'] for n in notes]
    placeholders = ','.join(['%s'] * len(note_ids))
    cur = conn.cursor(dictionary=True, buffered=True)
    cur.execute(f"""
        SELECT nt.note_id, t.id, t.name, t.color
        FROM note_tags nt
        JOIN tags t ON nt.tag_id = t.id
        WHERE nt.note_id IN ({placeholders})
        ORDER BY t.name
    """, note_ids)
    rows = cur.fetchall()
    cur.close()

    tag_map = {}
    for row in rows:
        tag_map.setdefault(row['note_id'], []).append(
            {'id': row['id'], 'name': row['name'], 'color': row['color']}
        )
    for note in notes:
        note['tags'] = tag_map.get(note['id'], [])
    return notes


def get_note_tag_ids(note_id, conn):
    """Return a set of tag IDs currently assigned to a note."""
    cur = conn.cursor(buffered=True)
    cur.execute("SELECT tag_id FROM note_tags WHERE note_id = %s", (note_id,))
    ids = {row[0] for row in cur.fetchall()}
    cur.close()
    return ids


def save_note_tags(note_id, tag_ids, conn):
    """Replace all tags for a note (delete-then-insert)."""
    cur = conn.cursor(buffered=True)
    cur.execute("DELETE FROM note_tags WHERE note_id = %s", (note_id,))
    for tid in tag_ids:
        try:
            cur.execute(
                "INSERT INTO note_tags (note_id, tag_id) VALUES (%s, %s)",
                (note_id, int(tid))
            )
        except Exception:
            pass
    cur.close()

# ====================
# TAG ROUTES
# ====================

@app.route('/create_tag', methods=['POST'])
def create_tag():
    """AJAX endpoint — create a tag and return JSON {id, name, color}."""
    if 'user_id' not in session:
        return jsonify({'error': 'Not logged in'}), 401

    data    = request.get_json(silent=True) or {}
    name    = (data.get('name') or '').strip()[:50]
    color   = data.get('color', TAG_COLORS[0])
    user_id = session['user_id']

    if not name:
        return jsonify({'error': 'Tag name is required'}), 400

    if color not in TAG_COLORS:
        color = TAG_COLORS[0]

    conn = get_db_connection()
    cur  = conn.cursor(dictionary=True, buffered=True)

    # Return existing tag silently if name already taken by this user
    cur.execute(
        "SELECT id, name, color FROM tags WHERE user_id = %s AND name = %s",
        (user_id, name)
    )
    existing = cur.fetchone()
    if existing:
        cur.close(); conn.close()
        return jsonify(existing)

    cur.execute(
        "INSERT INTO tags (name, color, user_id) VALUES (%s, %s, %s)",
        (name, color, user_id)
    )
    conn.commit()
    tag_id = cur.lastrowid
    cur.close(); conn.close()

    return jsonify({'id': tag_id, 'name': name, 'color': color})


@app.route('/delete_tag/<int:tag_id>', methods=['POST'])
def delete_tag(tag_id):
    if 'user_id' not in session:
        return redirect('/login')

    user_id = session['user_id']
    conn = get_db_connection()
    cur  = conn.cursor(buffered=True)
    cur.execute(
        "DELETE FROM tags WHERE id = %s AND user_id = %s",
        (tag_id, user_id)
    )
    conn.commit()
    cur.close(); conn.close()

    flash("Tag deleted.", "info")
    return redirect(url_for('viewall'))

# ====================
# CORE ROUTES
# ====================

@app.route('/')
def home():
    if 'user_id' in session:
        return redirect('/viewall')
    return redirect('/login')


@app.route('/register', methods=['GET', 'POST'])
def register():
    if request.method == 'POST':
        username = request.form['username'].strip()
        email    = request.form['email'].strip()
        password = request.form['password']

        if not username or not email or not password:
            flash("Please fill all fields.", "danger")
            return redirect('/register')

        hashed_pw = generate_password_hash(password)
        conn = get_db_connection()
        cur  = conn.cursor(buffered=True)

        cur.execute("SELECT id FROM users WHERE username = %s", (username,))
        if cur.fetchone():
            cur.close(); conn.close()
            flash("Username already taken.", "danger")
            return redirect('/register')

        cur.execute(
            "INSERT INTO users (username, email, password) VALUES (%s, %s, %s)",
            (username, email, hashed_pw)
        )
        conn.commit()
        cur.close(); conn.close()

        flash("Registration successful! You can now log in.", "success")
        return redirect('/login')

    return render_template('register.html')


@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        username = request.form['username'].strip()
        password = request.form['password']

        if not username or not password:
            flash("Please enter username and password.", "danger")
            return redirect('/login')

        conn = get_db_connection()
        cur  = conn.cursor(dictionary=True, buffered=True)
        cur.execute("SELECT * FROM users WHERE username = %s", (username,))
        user = cur.fetchone()
        cur.close(); conn.close()

        if user and check_password_hash(user['password'], password):
            session['user_id']     = user['id']
            session['username']    = user['username']
            session['profile_pic'] = user.get('profile_pic')
            flash(f"Welcome back, {user['username']}!", "success")
            return redirect('/viewall')
        else:
            flash("Invalid username or password.", "danger")
            return redirect('/login')

    return render_template('login.html')


@app.route('/logout')
def logout():
    session.clear()
    flash("You have been logged out.", "info")
    return redirect('/login')


# --------------------
# Add Note
# --------------------
@app.route('/addnote', methods=['GET', 'POST'])
def addnote():
    if 'user_id' not in session:
        flash("Please login first.", "warning")
        return redirect('/login')

    user_id = session['user_id']

    if request.method == 'POST':
        title   = request.form['title'].strip()
        content = request.form['content'].strip()
        tag_ids = request.form.getlist('tag_ids')

        if not title or not content:
            flash("Title and content cannot be empty.", "danger")
            conn = get_db_connection()
            user_tags = get_user_tags(user_id, conn)
            conn.close()
            return render_template('addnote.html', user_tags=user_tags)

        conn = get_db_connection()
        cur  = conn.cursor(buffered=True)
        cur.execute(
            "INSERT INTO notes (title, content, user_id) VALUES (%s, %s, %s)",
            (title, content, user_id)
        )
        conn.commit()
        note_id = cur.lastrowid
        cur.close()

        if tag_ids:
            save_note_tags(note_id, tag_ids, conn)
            conn.commit()

        conn.close()
        flash("Note added successfully.", "success")
        return redirect('/viewall')

    conn = get_db_connection()
    user_tags = get_user_tags(user_id, conn)
    conn.close()
    return render_template('addnote.html', user_tags=user_tags)


# --------------------
# View All Notes  (supports ?tag=<id> filter)
# --------------------
@app.route('/viewall')
def viewall():
    if 'user_id' not in session:
        return redirect('/login')

    user_id    = session['user_id']
    tag_filter = request.args.get('tag', type=int)

    conn = get_db_connection()
    cur  = conn.cursor(dictionary=True, buffered=True)

    if tag_filter:
        cur.execute("""
            SELECT DISTINCT n.id, n.title, n.content, n.created_at
            FROM notes n
            JOIN note_tags nt ON n.id = nt.note_id
            WHERE n.user_id = %s AND nt.tag_id = %s
            ORDER BY n.created_at DESC
        """, (user_id, tag_filter))
    else:
        cur.execute(
            "SELECT id, title, content, created_at FROM notes WHERE user_id = %s ORDER BY created_at DESC",
            (user_id,)
        )

    notes     = cur.fetchall()
    cur.close()
    user_tags = get_user_tags(user_id, conn)
    notes     = attach_tags_to_notes(notes, conn)
    conn.close()

    return render_template(
        'viewnotes.html',
        notes      = notes,
        user_tags  = user_tags,
        active_tag = tag_filter,
    )


# --------------------
# View Single Note
# --------------------
@app.route('/viewnotes/<int:note_id>')
def viewnotes(note_id):
    if 'user_id' not in session:
        return redirect('/login')

    user_id = session['user_id']
    conn = get_db_connection()
    cur  = conn.cursor(dictionary=True, buffered=True)
    cur.execute(
        "SELECT id, title, content, created_at FROM notes WHERE id = %s AND user_id = %s",
        (note_id, user_id)
    )
    note = cur.fetchone()
    cur.close()

    if not note:
        conn.close()
        flash("You don't have access to this note.", "danger")
        return redirect('/viewall')

    # Attach tags
    notes_list = attach_tags_to_notes([note], conn)
    note = notes_list[0]
    conn.close()

    return render_template('singlenote.html', note=note)


# --------------------
# Update Note
# --------------------
@app.route('/updatenote/<int:note_id>', methods=['GET', 'POST'])
def updatenote(note_id):
    if 'user_id' not in session:
        return redirect('/login')

    user_id = session['user_id']
    conn = get_db_connection()
    cur  = conn.cursor(dictionary=True, buffered=True)
    cur.execute(
        "SELECT id, title, content FROM notes WHERE id = %s AND user_id = %s",
        (note_id, user_id)
    )
    note = cur.fetchone()
    cur.close()

    if not note:
        conn.close()
        flash("You are not authorized to edit this note.", "danger")
        return redirect('/viewall')

    if request.method == 'POST':
        title   = request.form['title'].strip()
        content = request.form['content'].strip()
        tag_ids = request.form.getlist('tag_ids')

        if not title or not content:
            flash("Title and content cannot be empty.", "danger")
            user_tags    = get_user_tags(user_id, conn)
            note_tag_ids = get_note_tag_ids(note_id, conn)
            conn.close()
            return render_template('updatenote.html', note=note,
                                   user_tags=user_tags, note_tag_ids=note_tag_ids)

        cur2 = conn.cursor(buffered=True)
        cur2.execute(
            "UPDATE notes SET title = %s, content = %s WHERE id = %s AND user_id = %s",
            (title, content, note_id, user_id)
        )
        conn.commit()
        cur2.close()

        save_note_tags(note_id, tag_ids, conn)
        conn.commit()
        conn.close()

        flash("Note updated successfully.", "success")
        return redirect('/viewall')

    user_tags    = get_user_tags(user_id, conn)
    note_tag_ids = get_note_tag_ids(note_id, conn)
    conn.close()

    return render_template('updatenote.html', note=note,
                           user_tags=user_tags, note_tag_ids=note_tag_ids)


# --------------------
# Delete Note
# --------------------
@app.route('/deletenote/<int:note_id>', methods=['POST'])
def deletenote(note_id):
    if 'user_id' not in session:
        return redirect('/login')

    user_id = session['user_id']
    conn = get_db_connection()
    cur  = conn.cursor(buffered=True)
    cur.execute(
        "DELETE FROM notes WHERE id = %s AND user_id = %s",
        (note_id, user_id)
    )
    conn.commit()
    cur.close(); conn.close()

    flash("Note deleted.", "info")
    return redirect('/viewall')


# --------------------
# Search Notes
# --------------------
@app.route('/search_notes')
def search_notes():
    if 'user_id' not in session:
        return redirect('/login')

    query   = request.args.get('query', '').strip()
    user_id = session['user_id']
    like_q  = f"%{query}%"

    conn = get_db_connection()
    cur  = conn.cursor(dictionary=True, buffered=True)
    cur.execute("""
        SELECT id, title, content, created_at
        FROM notes
        WHERE user_id = %s AND (title LIKE %s OR content LIKE %s)
        ORDER BY created_at DESC
    """, (user_id, like_q, like_q))
    notes = cur.fetchall()
    cur.close()

    user_tags = get_user_tags(user_id, conn)
    notes     = attach_tags_to_notes(notes, conn)
    conn.close()

    return render_template('viewnotes.html', notes=notes,
                           user_tags=user_tags, active_tag=None)


# ====================
# PROFILE ROUTES
# ====================

@app.route('/profile', methods=['GET', 'POST'])
def profile():
    if 'user_id' not in session:
        return redirect('/login')

    user_id = session['user_id']
    conn = get_db_connection()
    cur  = conn.cursor(dictionary=True, buffered=True)

    if request.method == 'GET':
        cur.execute("SELECT username, email, profile_pic FROM users WHERE id = %s", (user_id,))
        user = cur.fetchone()
        cur.close(); conn.close()
        return render_template('profile.html', user=user)

    username = request.form['username'].strip()
    email    = request.form['email'].strip()

    if not username or not email:
        flash("All fields are required.", "danger")
        return redirect('/profile')

    cur.execute("SELECT id FROM users WHERE username = %s AND id != %s", (username, user_id))
    if cur.fetchone():
        cur.close(); conn.close()
        flash("Username already taken.", "danger")
        return redirect('/profile')

    cur.execute(
        "UPDATE users SET username = %s, email = %s WHERE id = %s",
        (username, email, user_id)
    )
    conn.commit()
    cur.close(); conn.close()

    session['username'] = username
    flash("Profile updated successfully!", "success")
    return redirect('/profile')


@app.route('/upload_photo', methods=['POST'])
def upload_photo():
    if 'user_id' not in session:
        return redirect('/login')

    if 'photo' not in request.files:
        flash("No file selected.", "danger")
        return redirect('/profile')

    file = request.files['photo']
    if file.filename == '':
        flash("No file selected.", "danger")
        return redirect('/profile')

    if not allowed_file(file.filename):
        flash("Only PNG, JPG, JPEG, GIF, WEBP files are allowed.", "danger")
        return redirect('/profile')

    user_id  = session['user_id']
    ext      = file.filename.rsplit('.', 1)[1].lower()
    filename = secure_filename(f"user_{user_id}.{ext}")
    savepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)

    for old_ext in ALLOWED_EXT:
        old_path = os.path.join(app.config['UPLOAD_FOLDER'], f"user_{user_id}.{old_ext}")
        if os.path.exists(old_path) and old_path != savepath:
            os.remove(old_path)

    file.save(savepath)
    pic_url = f"uploads/profile_pics/{filename}"

    conn = get_db_connection()
    cur  = conn.cursor(buffered=True)
    cur.execute("UPDATE users SET profile_pic = %s WHERE id = %s", (pic_url, user_id))
    conn.commit()
    cur.close(); conn.close()

    session['profile_pic'] = pic_url
    flash("Profile photo updated!", "success")
    return redirect('/profile')


@app.route('/remove_photo', methods=['POST'])
def remove_photo():
    if 'user_id' not in session:
        return redirect('/login')

    user_id = session['user_id']
    pic     = session.get('profile_pic')

    if pic:
        full_path = os.path.join('static', pic)
        if os.path.exists(full_path):
            os.remove(full_path)

    conn = get_db_connection()
    cur  = conn.cursor(buffered=True)
    cur.execute("UPDATE users SET profile_pic = NULL WHERE id = %s", (user_id,))
    conn.commit()
    cur.close(); conn.close()

    session['profile_pic'] = None
    flash("Profile photo removed.", "info")
    return redirect('/profile')


@app.route('/change_password', methods=['POST'])
def change_password():
    if 'user_id' not in session:
        return redirect('/login')

    user_id          = session['user_id']
    current_password = request.form['current_password']
    new_password     = request.form['new_password']
    confirm_password = request.form['confirm_password']

    if not current_password or not new_password or not confirm_password:
        flash("All password fields are required.", "danger")
        return redirect('/profile')

    if new_password != confirm_password:
        flash("New passwords do not match.", "danger")
        return redirect('/profile')

    if len(new_password) < 6:
        flash("New password must be at least 6 characters.", "warning")
        return redirect('/profile')

    conn = get_db_connection()
    cur  = conn.cursor(dictionary=True, buffered=True)
    cur.execute("SELECT password FROM users WHERE id = %s", (user_id,))
    user = cur.fetchone()

    if not user or not check_password_hash(user['password'], current_password):
        cur.close(); conn.close()
        flash("Current password is incorrect.", "danger")
        return redirect('/profile')

    new_hashed = generate_password_hash(new_password)
    cur.execute("UPDATE users SET password = %s WHERE id = %s", (new_hashed, user_id))
    conn.commit()
    cur.close(); conn.close()

    flash("Password updated successfully!", "success")
    return redirect('/profile')


@app.route('/forgot_password', methods=['GET', 'POST'])
def forgot_password():
    if request.method == 'POST':
        email = request.form['email'].strip()

        if not email:
            flash("Please enter your email address.", "danger")
            return redirect('/forgot_password')

        conn = get_db_connection()
        cur  = conn.cursor(dictionary=True, buffered=True)
        cur.execute("SELECT id, username FROM users WHERE email = %s", (email,))
        user = cur.fetchone()
        cur.close(); conn.close()

        if user:
            s         = get_serializer()
            token     = s.dumps(email, salt='password-reset-salt')
            reset_url = url_for('reset_password', token=token, _external=True)

            try:
                msg = Message(subject="Reset Your NoteVault Password", recipients=[email])
                msg.html = f"""
                <div style="font-family:sans-serif;max-width:480px;margin:0 auto;padding:32px;">
                  <h2 style="color:#2563eb;">🔑 Password Reset</h2>
                  <p>Hi <strong>{user['username']}</strong>,</p>
                  <p>Click the button below to reset your NoteVault password:</p>
                  <a href="{reset_url}" style="display:inline-block;background:#2563eb;color:white;
                     padding:12px 28px;border-radius:8px;text-decoration:none;font-weight:700;margin:16px 0;">
                    Reset My Password →
                  </a>
                  <p style="color:#888;font-size:0.85rem;">
                    Expires in 30 minutes. If you didn't request this, ignore this email.
                  </p>
                </div>"""
                mail.send(msg)
            except Exception:
                flash("Could not send email. Check mail server configuration.", "danger")
                return redirect('/forgot_password')

        flash("If that email is registered, a reset link has been sent.", "info")
        return redirect('/login')

    return render_template('forgot_password.html')


@app.route('/reset_password/<token>', methods=['GET', 'POST'])
def reset_password(token):
    s = get_serializer()
    try:
        email = s.loads(token, salt='password-reset-salt', max_age=1800)
    except SignatureExpired:
        flash("Reset link has expired.", "danger")
        return redirect('/forgot_password')
    except BadSignature:
        flash("Invalid reset link.", "danger")
        return redirect('/forgot_password')

    if request.method == 'POST':
        new_password     = request.form['new_password']
        confirm_password = request.form['confirm_password']

        if not new_password or not confirm_password:
            flash("Both fields are required.", "danger")
            return redirect(url_for('reset_password', token=token))

        if new_password != confirm_password:
            flash("Passwords do not match.", "danger")
            return redirect(url_for('reset_password', token=token))

        if len(new_password) < 6:
            flash("Password must be at least 6 characters.", "warning")
            return redirect(url_for('reset_password', token=token))

        hashed = generate_password_hash(new_password)
        conn   = get_db_connection()
        cur    = conn.cursor(buffered=True)
        cur.execute("UPDATE users SET password = %s WHERE email = %s", (hashed, email))
        conn.commit()
        cur.close(); conn.close()

        flash("Password reset successfully! Please log in.", "success")
        return redirect('/login')

    return render_template('reset_password.html', token=token)


# --------------------
# Run App
# --------------------
if __name__ == '__main__':
    app.run(debug=True)