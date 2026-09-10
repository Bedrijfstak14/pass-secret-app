from flask import Flask, request, redirect, render_template, send_from_directory, Response
from models import db, Secret
from utils import encrypt, decrypt
from dotenv import load_dotenv
import os
import uuid
from datetime import datetime, timedelta, timezone
import sqlite3
from functools import wraps
import requests
import hashlib
import hmac
import qrcode
import io
import base64
from sqlalchemy import event, update
from sqlalchemy.engine import Engine


load_dotenv()

app = Flask(__name__)
# Raw sqlite3 connections (log_event, admin_stats) share this same file, so
# both must point at one path instead of each hardcoding 'secrets.db'.
DB_PATH = os.getenv("DATABASE_PATH", "secrets.db")
app.config['SQLALCHEMY_DATABASE_URI'] = f'sqlite:///{DB_PATH}'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
db.init_app(app)

@event.listens_for(Engine, "connect")
def _set_sqlite_pragma(dbapi_connection, connection_record):
    # Gunicorn runs multiple worker processes against the same SQLite file;
    # WAL mode lets readers and writers proceed concurrently instead of
    # failing with "database is locked".
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.close()

WEBHOOK_URL = os.getenv("WEBHOOK_URL")
WEBHOOK_ENABLED = os.getenv("WEBHOOK_ENABLED", "false").lower() == "true"

BACKGROUND_COLOR = os.getenv("BACKGROUND_COLOR", "#ffffff")
BUTTON_COLOR = os.getenv("BUTTON_COLOR", "#007bff")

ADMIN_USER = os.getenv("ADMIN_USERNAME")
ADMIN_PASS = os.getenv("ADMIN_PASSWORD")
if not ADMIN_USER or not ADMIN_PASS:
    print("⚠️ ADMIN_USERNAME/ADMIN_PASSWORD zijn niet ingesteld — /admin/stats is niet bereikbaar.")

@app.context_processor
def inject_theme_colors():
    return {
        "background_color": BACKGROUND_COLOR,
        "button_color": BUTTON_COLOR
    }

def log_event(secret_id, event_type):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            secret_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    c.execute(
        "INSERT INTO events (secret_id, event_type) VALUES (?, ?)",
        (secret_id, event_type)
    )
    conn.commit()
    conn.close()

def send_webhook_event(event_type, secret_id):
    if not WEBHOOK_ENABLED or not WEBHOOK_URL:
        return

    def safe_hash(value):
        return hashlib.sha256(value.encode()).hexdigest()[:12]

    payload = {
        "event": event_type,
        "reference": safe_hash(secret_id),
        "timestamp": datetime.now(timezone.utc).isoformat()
    }

    try:
        requests.post(WEBHOOK_URL, json=payload, timeout=3)
        print(f"📡 Webhook verzonden: {event_type} – {payload['reference']}")
    except Exception as e:
        print(f"⚠️ Webhook-mislukt: {e}")

@app.route('/qr/<secret_id>.png')
def qr_image(secret_id):
    host = request.host_url.replace("http://", "https://")
    link = host + secret_id

    qr = qrcode.make(link)
    buffer = io.BytesIO()
    qr.save(buffer, format="PNG")
    buffer.seek(0)

    return Response(buffer.read(), mimetype='image/png', headers={
        "Content-Disposition": f"attachment; filename=qr_{secret_id}.png"
    })


def check_auth(username, password):
    if not ADMIN_USER or not ADMIN_PASS:
        return False
    # Use constant-time comparison so response timing can't leak how many
    # leading characters of the credentials were guessed correctly.
    return (
        hmac.compare_digest(username, ADMIN_USER)
        and hmac.compare_digest(password, ADMIN_PASS)
    )

def authenticate():
    return Response('Toegang geweigerd', 401, {'WWW-Authenticate': 'Basic realm="Beheer"'})

def requires_auth(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        auth = request.authorization
        if not auth or not check_auth(auth.username, auth.password):
            return authenticate()
        return f(*args, **kwargs)
    return decorated

@app.route('/static/style.css')
def dynamic_css():
    return render_template("style.css.j2"), 200, {'Content-Type': 'text/css'}

@app.route('/favicon.ico')
def favicon():
    return send_from_directory(
        os.path.join(app.root_path, 'static'),
        'favicon.ico',
        mimetype='image/vnd.microsoft.icon'
    )

def generate_qr_code(link: str) -> str:
    qr = qrcode.make(link)
    buffer = io.BytesIO()
    qr.save(buffer, format="PNG")
    buffer.seek(0)
    return base64.b64encode(buffer.read()).decode('utf-8')

@app.route('/', methods=['GET', 'POST'])
def index():
    if request.method == 'POST':
        text = request.form.get('secret', '').strip()
        if not text:
            return render_template('index.html', error='Vul een geheime boodschap in.'), 400

        try:
            views = int(request.form['views'])
        except (KeyError, ValueError):
            return render_template('index.html', error='Ongeldig aantal keer zichtbaar.'), 400
        if views < 1:
            return render_template('index.html', error='Het aantal keer zichtbaar moet minstens 1 zijn.'), 400

        expire_minutes = request.form.get('expire_minutes')

        expire_at = None
        if expire_minutes:
            try:
                expire_at = datetime.now(timezone.utc) + timedelta(minutes=int(expire_minutes))
            except ValueError:
                app.logger.warning(f"Invalid expire_minutes value: {expire_minutes}. Defaulting expire_at to None.")

        data, nonce = encrypt(text.encode())
        unique_id = uuid.uuid4().hex
        secret = Secret(
            id=unique_id,
            data=data,
            nonce=nonce,
            views_left=views,
            expire_at=expire_at
        )
        db.session.add(secret)
        db.session.commit()
        log_event(unique_id, 'created')
        send_webhook_event('created', unique_id)

        host = request.host_url.replace("http://", "https://")
        link = host + unique_id
        qr_code = generate_qr_code(link)

        return render_template(
            'confirm.html',
            link=link,
            views=views - 1,
            expire_at=expire_at.strftime("%Y-%m-%d %H:%M UTC") if expire_at else None,
            qr_code=qr_code
        )

    return render_template('index.html')

@app.route('/<secret_id>', methods=['GET', 'POST'])
def view(secret_id):
    secret = Secret.query.get_or_404(secret_id)

    if secret.expire_at and datetime.now(timezone.utc) > secret.expire_at:
        db.session.delete(secret)
        db.session.commit()
        log_event(secret_id, 'deleted')
        send_webhook_event('deleted', secret_id)
        return render_template('view.html', secret=None, expired=True)

    if request.method == 'GET':
        # Read-only: don't consume a view yet. Chat apps and messengers
        # (Slack, Discord, Teams, WhatsApp, ...) fetch links to generate a
        # preview, which would otherwise burn the recipient's one-time view
        # before they ever open it. The secret is only revealed once the
        # visitor explicitly confirms via the button below (a POST).
        if secret.views_left <= 0:
            return render_template('view.html', secret=None, expired=True)
        return render_template('view.html', secret=None, expired=False, pending=True)

    # POST: atomically claim one view: only one concurrent request can win
    # this UPDATE, since it only matches rows that still have views left.
    result = db.session.execute(
        update(Secret)
        .where(Secret.id == secret_id, Secret.views_left > 0)
        .values(views_left=Secret.views_left - 1)
    )
    db.session.commit()

    if result.rowcount == 0:
        # Either already exhausted, or another request just claimed the
        # last view. Make sure it's cleaned up and report it as gone.
        stale = db.session.get(Secret, secret_id)
        if stale is not None:
            db.session.delete(stale)
            db.session.commit()
            log_event(secret_id, 'deleted')
            send_webhook_event('deleted', secret_id)
        return render_template('view.html', secret=None, expired=True)

    db.session.refresh(secret)
    text = decrypt(secret.data, secret.nonce)

    if secret.views_left <= 0:
        db.session.delete(secret)
        log_event(secret_id, 'deleted')
        send_webhook_event('deleted', secret_id)
    else:
        db.session.add(secret)

    db.session.commit()
    log_event(secret_id, 'viewed')
    send_webhook_event('viewed', secret_id)

    return render_template(
        'view.html',
        secret=text.decode(),
        expired=False,
        expire_at=secret.expire_at.strftime("%Y-%m-%d %H:%M UTC") if secret.expire_at else None,
        views_left=secret.views_left
    )


@app.route('/cleanup')
def cleanup():
    now = datetime.now(timezone.utc)
    expired = Secret.query.filter(
        (Secret.views_left <= 0) |
        ((Secret.expire_at != None) & (Secret.expire_at < now))
    ).all()

    count = len(expired)
    for s in expired:
        log_event(s.id, 'deleted')
        send_webhook_event('deleted', s.id)
        db.session.delete(s)

    db.session.commit()

    return f"✅ Cleaned {count} expired secrets."

@app.route('/admin/stats')
@requires_auth
def admin_stats():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()

    c.execute("""
        SELECT DATE(timestamp), COUNT(*) FROM events
        WHERE event_type = 'created'
        GROUP BY DATE(timestamp)
        ORDER BY DATE(timestamp) DESC
        LIMIT 7
    """)
    created_per_day = c.fetchall()

    c.execute("SELECT COUNT(*) FROM events WHERE event_type = 'viewed'")
    total_views = c.fetchone()[0]

    c.execute("SELECT COUNT(*) FROM events WHERE event_type = 'created'")
    total_created = c.fetchone()[0]

    average_views = round(total_views / total_created, 2) if total_created > 0 else 0

    c.execute("SELECT COUNT(DISTINCT secret_id) FROM events WHERE event_type = 'created'")
    created_ids = c.fetchone()[0]
    c.execute("SELECT COUNT(DISTINCT secret_id) FROM events WHERE event_type = 'deleted'")
    deleted_ids = c.fetchone()[0]
    active_secrets = created_ids - deleted_ids

    conn.close()

    return render_template("stats.html",
        created_per_day=created_per_day,
        total_views=total_views,
        total_created=total_created,
        average_views=average_views,
        active_secrets=active_secrets
    )

@app.errorhandler(404)
def not_found(e):
    return render_template("404.html"), 404

def create_app():
    with app.app_context():
        db.create_all()

        # Extra: events-tabel aanmaken
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute('''
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                secret_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        conn.commit()
        conn.close()

    return app

if __name__ == '__main__':
    create_app()
    app.run(host="0.0.0.0", port=5000)
