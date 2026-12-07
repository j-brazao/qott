import hashlib
import hmac
import io
import os
import secrets
import sqlite3
import threading
import time
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import qrcode
from email_validator import EmailNotValidError, validate_email
from flask import Flask, abort, g, jsonify, render_template, request, send_file, url_for
from itsdangerous import BadData, URLSafeTimedSerializer
from qrcode.image.pure import PyPNGImage
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

from i18n import CLIENT_PT, translate
from mailer import MailError, Resend
from spotify import Spotify, SpotifyError


ROOT = Path(__file__).parent
COOLDOWN = 600
MAX_QUEUED_REQUESTS = 100
DJ_MAX_AGE = 12 * 60 * 60
GUEST_MAX_AGE = 30 * 24 * 60 * 60
MODES = ("open", "readonly", "closed")


def email_address(value):
    if not isinstance(value, str) or len(value) > 254:
        return None
    try:
        return validate_email(value.strip(), check_deliverability=False, allow_smtputf8=False).normalized.lower()
    except EmailNotValidError:
        return None


def valid_password(value):
    return isinstance(value, str) and 6 <= len(value) <= 128 and not any(
        0xD800 <= ord(char) <= 0xDFFF for char in value
    )


class Budget:
    def __init__(self, maximum, window):
        self.maximum = maximum
        self.window = window
        self.events = deque()
        self.lock = threading.Lock()

    def take(self):
        with self.lock:
            now = time.monotonic()
            while self.events and self.events[0] + self.window <= now:
                self.events.popleft()
            if len(self.events) >= self.maximum:
                return int(self.events[0] + self.window - now) + 1
            self.events.append(now)
            return 0


class KeyedBudget:
    def __init__(self, maximum, window, max_keys=4096):
        self.maximum = maximum
        self.window = window
        self.max_keys = max_keys
        self.buckets = OrderedDict()
        self.lock = threading.Lock()

    def take(self, key):
        with self.lock:
            now = time.monotonic()
            events = self.buckets.get(key)
            if events is None:
                events = deque()
                self.buckets[key] = events
            else:
                self.buckets.move_to_end(key)
            while events and events[0] + self.window <= now:
                events.popleft()
            if len(events) >= self.maximum:
                return int(events[0] + self.window - now) + 1
            events.append(now)
            while len(self.buckets) > self.max_keys:
                self.buckets.popitem(last=False)
            return 0

    def clear(self, key):
        with self.lock:
            self.buckets.pop(key, None)


def rate_limit(name, default):
    value = int(os.environ.get(name, default))
    if value < 1:
        raise ValueError(f"{name} must be a positive integer")
    return value


def create_app():
    app = Flask(__name__)
    trusted_proxies = int(os.environ.get("QOTT_TRUSTED_PROXIES", "0"))
    if trusted_proxies > 0:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=trusted_proxies, x_proto=0)
    stylesheet_version = hashlib.sha256((ROOT / "static/style.css").read_bytes()).hexdigest()[:12]
    app.config["MAX_CONTENT_LENGTH"] = 32768
    origin = os.environ.get("QOTT_ORIGIN", "http://127.0.0.1:8080").rstrip("/")
    origin_parts = urlsplit(origin)
    if origin_parts.scheme not in ("http", "https") or not origin_parts.netloc or origin_parts.path:
        raise ValueError("QOTT_ORIGIN must be the public origin")
    secure = origin_parts.scheme == "https"
    secret = os.environ["QOTT_SECRET_KEY"]
    if len(secret) < 32:
        raise ValueError("Configure a secret key of at least 32 characters")
    database = Path(os.environ.get("QOTT_DATABASE", ROOT / "data/qott.sqlite3"))
    database.parent.mkdir(parents=True, exist_ok=True)
    guest_signer = URLSafeTimedSerializer(secret, salt="guest")
    dj_signer = URLSafeTimedSerializer(secret, salt="dj-account")
    track_signer = URLSafeTimedSerializer(secret, salt="track")
    spotify = Spotify()
    mail = Resend()
    missing_user_hash = generate_password_hash(secrets.token_urlsafe(24))
    search_budget = Budget(rate_limit("QOTT_SEARCHES_PER_MINUTE", 90), 60)
    search_ip_budget = KeyedBudget(rate_limit("QOTT_SEARCHES_PER_IP_MINUTE", 60), 60)
    search_guest_budget = KeyedBudget(15, 60)
    auth_budget = Budget(30, 60)
    auth_ip_budget = KeyedBudget(10, 60)
    login_email_budget = KeyedBudget(10, 300)
    auth_slots = threading.BoundedSemaphore(2)
    reset_budget = Budget(12, 60)
    reset_ip_budget = KeyedBudget(5, 60)
    reset_complete_ip_budget = KeyedBudget(10, 60)
    reset_mail = ThreadPoolExecutor(max_workers=2)
    contact_budget = Budget(8, 60)
    contact_ip_budget = KeyedBudget(3, 60)
    request_ip_budget = KeyedBudget(rate_limit("QOTT_REQUESTS_PER_IP_COOLDOWN", 60), COOLDOWN)
    vote_ip_budget = KeyedBudget(rate_limit("QOTT_VOTES_PER_IP_MINUTE", 300), 60)
    vote_guest_budget = KeyedBudget(30, 60)

    def db():
        if "db" not in g:
            g.db = sqlite3.connect(database, isolation_level=None, timeout=5)
            g.db.row_factory = sqlite3.Row
            g.db.execute("PRAGMA foreign_keys = ON")
        return g.db

    @app.teardown_appcontext
    def close_db(_error):
        connection = g.pop("db", None)
        if connection is not None:
            connection.close()

    @contextmanager
    def read():
        connection = db()
        connection.execute("BEGIN")
        try:
            yield connection
        finally:
            if connection.in_transaction:
                connection.rollback()

    @contextmanager
    def write():
        connection = db()
        connection.execute("BEGIN IMMEDIATE")
        try:
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise

    with app.app_context():
        db().execute("PRAGMA journal_mode = WAL")
        db().executescript((ROOT / "schema.sql").read_text())
        with write() as connection:
            columns = connection.execute("PRAGMA table_info(sets)").fetchall()
            if not any(column["name"] == "owner_id" for column in columns):
                connection.execute("ALTER TABLE sets ADD COLUMN owner_id INTEGER REFERENCES users(id)")
            connection.execute("CREATE INDEX IF NOT EXISTS sets_by_owner ON sets(owner_id)")
            connection.execute(
                """CREATE UNIQUE INDEX IF NOT EXISTS one_open_set_per_dj ON sets(owner_id)
                   WHERE owner_id IS NOT NULL AND mode = 'open'"""
            )

    def read_cookie(name, signer, max_age):
        try:
            return signer.loads(request.cookies.get(name, ""), max_age=max_age)
        except BadData:
            return None

    def guest():
        if "guest" not in g:
            identity = read_cookie("qott_guest", guest_signer, GUEST_MAX_AGE)
            if not isinstance(identity, str):
                identity = g.new_guest = secrets.token_urlsafe(24)
            g.guest = hmac.new(secret.encode(), identity.encode(), hashlib.sha256).hexdigest()
        return g.guest

    def set_cookie(response, name, value, max_age, same_site="Strict"):
        response.set_cookie(name, value, max_age=max_age, secure=secure, httponly=True, samesite=same_site)
        return response

    @app.before_request
    def select_language():
        preferred = request.args.get("lang")
        stored = request.cookies.get("qott_language")
        if preferred in ("pt", "en"):
            g.language = preferred
            if request.endpoint in ("landing_page", "audience_page", "booth_page", "form_page") and preferred != stored:
                g.save_language = preferred
        elif stored in ("pt", "en"):
            g.language = stored
        else:
            browser_languages = (tag.lower().split("-", 1)[0] for tag, quality in request.accept_languages if quality > 0)
            g.language = next((language for language in browser_languages if language in ("pt", "en")), "en")

    def localize(message, **values):
        return translate(g.language, message, **values)

    @app.context_processor
    def language_context():
        return {
            "t": localize,
            "language": g.language,
            "html_language": "pt-PT" if g.language == "pt" else "en",
            "client_messages": CLIENT_PT if g.language == "pt" else {},
            "stylesheet_url": url_for("static", filename="style.css", v=stylesheet_version),
        }

    @app.before_request
    def protect_writes():
        if request.method == "POST":
            request_origin = request.headers.get("Origin")
            fetch_site = request.headers.get("Sec-Fetch-Site")
            if fetch_site == "cross-site":
                abort(403, "Open qott directly to continue.")
            if request_origin is not None:
                if request_origin != origin:
                    abort(403, "Open qott directly to continue.")
            elif fetch_site != "same-origin":
                abort(403, "Open qott directly to continue.")
            if not request.is_json:
                abort(415, "Send a JSON request.")

    @app.after_request
    def response_headers(response):
        if "new_guest" in g:
            set_cookie(response, "qott_guest", guest_signer.dumps(g.new_guest), GUEST_MAX_AGE, "Lax")
        if "save_language" in g:
            set_cookie(response, "qott_language", g.save_language, 365 * 24 * 60 * 60, "Lax")
        if request.endpoint != "static":
            response.headers["Cache-Control"] = "no-store"
            response.headers["Content-Language"] = "pt-PT" if g.language == "pt" else "en"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' https://i.scdn.co; "
            "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
        if secure:
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        return response

    @app.errorhandler(HTTPException)
    def http_error(error):
        if request.path.startswith("/api/"):
            message = error.description
            if message == type(error).description:
                message = {
                    400: "Invalid request.",
                    404: "Page not found.",
                    405: "This action is unavailable.",
                    413: "The request is too large.",
                }.get(error.code, "qott is temporarily unavailable.")
            return jsonify(error=localize(message)), error.code
        return error

    @app.errorhandler(SpotifyError)
    def spotify_error(error):
        response = jsonify(error=localize(str(error)))
        if error.retry_after:
            response.headers["Retry-After"] = str(error.retry_after)
        return response, error.status

    def json_body():
        payload = request.get_json()
        if not isinstance(payload, dict):
            abort(400, "Expected a JSON object.")
        return payload

    def current():
        return db().execute("SELECT * FROM sets ORDER BY rowid DESC LIMIT 1").fetchone()

    def dj_sets(user_id):
        return db().execute(
            "SELECT id, title, mode FROM sets WHERE owner_id = ? ORDER BY rowid DESC", (user_id,)
        ).fetchall()

    def pause_open_set(connection, owner_id, set_id):
        connection.execute(
            "UPDATE sets SET mode = 'readonly' WHERE owner_id = ? AND mode = 'open' AND id != ?",
            (owner_id, set_id),
        )

    def find_set(set_id):
        row = db().execute("SELECT * FROM sets WHERE id = ?", (set_id,)).fetchone()
        if row is None:
            abort(404, "This set could not be found.")
        return row

    def open_set(set_id):
        if find_set(set_id)["mode"] != "open":
            abort(409, "This set is no longer accepting requests or votes.")

    def next_request(set_id, identity):
        next_at = db().execute(
            "SELECT next_at FROM cooldowns WHERE set_id = ? AND guest = ?", (set_id, identity)
        ).fetchone()
        return next_at[0] if next_at else 0

    def list_requests(set_id, identity=None):
        results = db().execute(
            """SELECT r.id, r.spotify_id, r.title, r.artists, r.art, r.status,
                      r.guest IS ? AS own,
                      COALESCE(SUM(v.value = 1), 0) AS up,
                      COALESCE(SUM(v.value = -1), 0) AS down,
                      COALESCE(MAX(CASE WHEN v.guest = ? THEN v.value END), 0) AS my_vote
               FROM requests r LEFT JOIN votes v ON r.id = v.request_id
               WHERE r.set_id = ? AND r.status != 'withdrawn'
                 AND (? IS NULL OR r.status IN ('queued', 'played'))
               GROUP BY r.id
               ORDER BY CASE r.status WHEN 'queued' THEN 0 WHEN 'played' THEN 1 ELSE 2 END,
                        up - down DESC, r.id""",
            (identity, identity, set_id, identity),
        ).fetchall()
        return [dict(row) for row in results]

    def dj_session():
        claim = read_cookie("qott_dj", dj_signer, DJ_MAX_AGE)
        if isinstance(claim, list) and len(claim) in (2, 3):
            token = request.cookies["qott_dj"]
            return claim[0], claim[1], hashlib.sha256(token.encode()).hexdigest()
        return None

    def require_dj():
        session = dj_session()
        if session:
            user = db().execute(
                """SELECT id, name FROM users WHERE id = ? AND auth_version = ?
                   AND NOT EXISTS (SELECT 1 FROM revoked_dj_sessions WHERE token_hash = ?)""",
                session,
            ).fetchone()
            if user:
                return user
        abort(401, "Sign in to the DJ booth.")

    def owned_set(set_id, user):
        row = find_set(set_id)
        if row["owner_id"] != user["id"]:
            abort(404, "This set could not be found.")
        return {key: row[key] for key in ("id", "title", "mode")}

    def sign_in(user_id, version):
        claim = dj_signer.dumps([user_id, version, secrets.token_urlsafe(24)])
        return set_cookie(jsonify(ok=True), "qott_dj", claim, DJ_MAX_AGE)

    def password_operation(operation, *args):
        if not auth_slots.acquire(blocking=False):
            abort(429, "Account requests are busy. Try again shortly.")
        try:
            return operation(*args)
        finally:
            auth_slots.release()

    def client_ip():
        return request.remote_addr or "unknown"

    def throttle(budget, message):
        retry = budget.take()
        if retry:
            return jsonify(error=localize(message)), 429, {"Retry-After": str(retry)}
        return None

    def throttle_key(budget, key, message):
        retry = budget.take(key)
        if retry:
            return jsonify(error=localize(message)), 429, {"Retry-After": str(retry)}
        return None

    @app.get("/")
    def landing_page():
        return render_template("landing.html", landing=True)

    @app.get("/s/<set_id>")
    def audience_page(set_id):
        guest()
        return render_template("index.html", booth=False, set_id=set_id)

    @app.get("/dj")
    def booth_page():
        return render_template("index.html", booth=True, set_id="")

    @app.get("/register")
    @app.get("/forgot-password")
    @app.get("/reset-password")
    @app.get("/contact")
    def form_page():
        return render_template("form.html", page=request.path[1:])

    @app.get("/api/health")
    def health():
        current()
        return jsonify(status="ok")

    @app.get("/api/state")
    def audience_state():
        set_id = request.args.get("set", "")
        if not set_id:
            abort(404, "This set could not be found.")
        with read():
            row = find_set(set_id)
            identity = guest()
            state = {key: row[key] for key in ("id", "title", "mode")}
            visible = row["mode"] != "closed"
            return jsonify(session=state, guest=identity[:12].upper(),
                           requests=list_requests(row["id"], identity) if visible else [],
                           next_at=next_request(row["id"], identity) if visible else 0,
                           now=int(time.time()))

    @app.get("/api/sets/<set_id>/search")
    def search(set_id):
        open_set(set_id)
        identity = guest()
        if next_request(set_id, identity) > time.time():
            abort(429, "Your next request is on cooldown.")
        query = " ".join(request.args.get("q", "").split())
        if not 2 <= len(query) <= 120:
            abort(400, "Enter between 2 and 120 characters.")
        message = "Search is busy. Please try again shortly."
        limit = throttle_key(search_guest_budget, identity, message) or throttle_key(
            search_ip_budget, client_ip(), message
        ) or throttle(search_budget, message)
        if limit:
            return limit
        tracks = spotify.search(query)
        return jsonify(tracks=[dict(track, selection=track_signer.dumps([set_id, track])) for track in tracks])

    @app.post("/api/sets/<set_id>/requests")
    def submit(set_id):
        selection = json_body().get("selection")
        try:
            signed_set, track = track_signer.loads(selection, max_age=900) if isinstance(selection, str) else (None, None)
        except BadData:
            abort(400, "Search again to refresh this track selection.")
        if signed_set != set_id:
            abort(400, "Choose a track from this set’s search results.")
        identity = guest()
        with write() as connection:
            open_set(set_id)
            now = int(time.time())
            next_at = next_request(set_id, identity)
            if next_at > now:
                return jsonify(error=localize("Your next request is on cooldown."), next_at=next_at), 429, {
                    "Retry-After": str(next_at - now)
                }
            if connection.execute(
                "SELECT 1 FROM requests WHERE set_id = ? AND spotify_id = ? AND status = 'queued'",
                (set_id, track["spotify_id"]),
            ).fetchone():
                abort(409, "That track is already in the queue. Give it a thumbs up.")
            queued_count = connection.execute(
                "SELECT COUNT(*) FROM requests WHERE set_id = ? AND status = 'queued'",
                (set_id,),
            ).fetchone()[0]
            if queued_count >= MAX_QUEUED_REQUESTS:
                abort(409, "This queue is full right now.")
            limit = throttle_key(
                request_ip_budget, (client_ip(), set_id), "Too many requests from this connection. Try again shortly."
            )
            if limit:
                return limit
            connection.execute(
                """INSERT INTO requests(set_id, guest, created, spotify_id, title, artists, art)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (set_id, identity, now, track["spotify_id"], track["title"], track["artists"], track["art"]),
            )
            connection.execute(
                """INSERT INTO cooldowns VALUES (?, ?, ?)
                   ON CONFLICT(set_id, guest) DO UPDATE SET next_at = excluded.next_at""",
                (set_id, identity, now + COOLDOWN),
            )
        return jsonify(ok=True), 201

    def queued_request(set_id, request_id):
        row = db().execute(
            "SELECT guest FROM requests WHERE id = ? AND set_id = ? AND status = 'queued'",
            (request_id, set_id),
        ).fetchone()
        if row is None:
            abort(404, "This request is no longer in the queue.")
        return row

    @app.post("/api/sets/<set_id>/requests/<int:request_id>/withdraw")
    def withdraw(set_id, request_id):
        with write() as connection:
            open_set(set_id)
            if queued_request(set_id, request_id)["guest"] != guest():
                abort(403, "You can only remove your own request.")
            connection.execute("UPDATE requests SET status = 'withdrawn' WHERE id = ?", (request_id,))
        return jsonify(ok=True)

    @app.post("/api/sets/<set_id>/requests/<int:request_id>/vote")
    def vote(set_id, request_id):
        value = json_body().get("value")
        if type(value) is not int or value not in (-1, 0, 1):
            abort(400, "Choose thumbs up or thumbs down.")
        identity = guest()
        with write() as connection:
            open_set(set_id)
            if queued_request(set_id, request_id)["guest"] == identity:
                abort(403, "You can only vote on other guests’ requests.")
            limit = throttle_key(
                vote_guest_budget, (identity, set_id), "Too many votes. Try again shortly."
            ) or throttle_key(
                vote_ip_budget, (client_ip(), set_id), "Too many votes from this connection. Try again shortly."
            )
            if limit:
                return limit
            if value:
                connection.execute(
                    """INSERT INTO votes VALUES (?, ?, ?)
                       ON CONFLICT(request_id, guest) DO UPDATE SET value = excluded.value""",
                    (request_id, identity, value),
                )
            else:
                connection.execute("DELETE FROM votes WHERE request_id = ? AND guest = ?", (request_id, identity))
        return jsonify(ok=True)

    @app.post("/api/dj/login")
    def login():
        payload = json_body()
        email = email_address(payload.get("email"))
        password = payload.get("password")
        message = "Too many sign-in attempts. Try again shortly."
        limit = throttle_key(auth_ip_budget, client_ip(), message)
        if not limit and email:
            limit = throttle_key(
                login_email_budget, email, "Too many sign-in attempts. Try again shortly or reset your password."
            )
        limit = limit or throttle(auth_budget, message)
        if limit:
            return limit
        user = db().execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        if valid_password(password):
            stored_hash = user["password_hash"] if user else missing_user_hash
            if password_operation(check_password_hash, stored_hash, password) and user:
                login_email_budget.clear(email)
                return sign_in(user["id"], user["auth_version"])
        return jsonify(error=localize("That email and password didn’t match.")), 401

    @app.post("/api/dj/register")
    def register():
        limit = throttle_key(auth_ip_budget, client_ip(), "Too many account requests. Try again shortly.") or throttle(
            auth_budget, "Too many account requests. Try again shortly."
        )
        if limit:
            return limit
        payload = json_body()
        name, email, password = payload.get("name"), email_address(payload.get("email")), payload.get("password")
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80 or not email:
            abort(400, "Enter your name and a valid email address.")
        if not valid_password(password):
            abort(400, "Enter a password between 6 and 128 characters.")
        password_hash = password_operation(generate_password_hash, password)
        with write() as connection:
            result = connection.execute(
                "INSERT INTO users(name, email, password_hash) VALUES (?, ?, ?) ON CONFLICT(email) DO NOTHING",
                (name.strip(), email, password_hash),
            )
            if not result.rowcount:
                abort(409, "An account already uses this email. Sign in or reset your password.")
        return sign_in(result.lastrowid, 0), 201

    def send_reset(email, subject, body):
        try:
            mail.send(email, subject, body)
        except MailError as error:
            app.logger.warning("Password reset email failed: %s", error)

    @app.post("/api/dj/forgot-password")
    def forgot_password():
        email = email_address(json_body().get("email"))
        if not email:
            abort(400, "Enter a valid email address.")
        if not mail.configured:
            abort(503, "Password reset email is temporarily unavailable.")
        limit = throttle_key(reset_ip_budget, client_ip(), "Too many reset requests. Try again shortly.") or throttle(
            reset_budget, "Too many reset requests. Try again shortly."
        )
        if limit:
            return limit
        token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        with write() as connection:
            now = int(time.time())
            result = connection.execute(
                """INSERT INTO password_resets(user_id, token_hash, issued, expires)
                   SELECT id, ?, ?, ? FROM users WHERE email = ?
                   ON CONFLICT(user_id) DO UPDATE SET token_hash = excluded.token_hash,
                       issued = excluded.issued, expires = excluded.expires
                   WHERE password_resets.issued <= excluded.issued - 60""",
                (token_hash, now, now + 1800, email),
            )
        if result.rowcount:
            link = f"{origin}/reset-password?lang={g.language}#{token}"
            body = "\n\n".join((
                localize("Open this link to reset your qott password. It expires in 30 minutes."),
                link,
                localize("If you did not ask for a reset, you can ignore this message."),
            ))
            reset_mail.submit(send_reset, email, localize("Reset your qott password"), body)
        return jsonify(ok=True)

    @app.post("/api/dj/reset-password")
    def reset_password():
        limit = throttle_key(
            reset_complete_ip_budget, client_ip(), "Too many reset requests. Try again shortly."
        )
        if limit:
            return limit
        payload = json_body()
        token, password = payload.get("token"), payload.get("password")
        if not isinstance(token, str) or len(token) != 43 or not token.isascii():
            abort(400, "This reset link is invalid or expired.")
        if not valid_password(password):
            abort(400, "Enter a password between 6 and 128 characters.")
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        lookup = """SELECT users.id, users.email, users.auth_version
                    FROM password_resets JOIN users ON users.id = password_resets.user_id
                    WHERE token_hash = ? AND expires > ?"""
        if not db().execute(lookup, (token_hash, int(time.time()))).fetchone():
            abort(400, "This reset link is invalid or expired.")
        password_hash = password_operation(generate_password_hash, password)
        with write() as connection:
            user = connection.execute(lookup, (token_hash, int(time.time()))).fetchone()
            if not user:
                abort(400, "This reset link is invalid or expired.")
            connection.execute(
                "UPDATE users SET password_hash = ?, auth_version = auth_version + 1 WHERE id = ?",
                (password_hash, user["id"]),
            )
            connection.execute("DELETE FROM password_resets WHERE user_id = ?", (user["id"],))
        login_email_budget.clear(user["email"])
        return sign_in(user["id"], user["auth_version"] + 1)

    @app.post("/api/contact")
    def contact():
        payload = json_body()
        if payload.get("website"):
            return jsonify(ok=True)
        name, email, message = payload.get("name"), email_address(payload.get("email")), payload.get("message")
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80 or not email:
            abort(400, "Enter your name and a valid email address.")
        if not isinstance(message, str) or not 1 <= len(message.strip()) <= 3000:
            abort(400, "Write a message up to 3,000 characters.")
        limit = throttle_key(contact_ip_budget, client_ip(), "Too many messages. Try again shortly.") or throttle(
            contact_budget, "Too many messages. Try again shortly."
        )
        if limit:
            return limit
        try:
            sender = localize("From: {name} <{email}>", name=name.strip(), email=email)
            mail.send(mail.contact_recipient, localize("qott contact form"),
                      f"{sender}\n\n{message.strip()}", reply_to=email)
        except MailError as error:
            app.logger.warning("Contact message failed: %s", error)
            abort(503, "Your message could not be sent. Please try again later.")
        return jsonify(ok=True)

    @app.post("/api/dj/logout")
    def logout():
        session = dj_session()
        if session:
            now = int(time.time())
            with write() as connection:
                connection.execute("DELETE FROM revoked_dj_sessions WHERE expires <= ?", (now,))
                connection.execute(
                    """INSERT INTO revoked_dj_sessions(token_hash, expires) VALUES (?, ?)
                       ON CONFLICT(token_hash) DO NOTHING""",
                    (session[2], now + DJ_MAX_AGE),
                )
        return set_cookie(jsonify(ok=True), "qott_dj", "", 0)

    @app.get("/api/dj/state")
    def booth_state():
        user = require_dj()
        with read():
            past = dj_sets(user["id"])
            selected = request.args.get("set")
            if selected:
                row = owned_set(selected, user)
            else:
                active = next((item for item in past if item["mode"] == "open"), past[0] if past else None)
                row = dict(active) if active else None
            return jsonify(name=user["name"], session=row, sets=[dict(item) for item in past],
                           requests=list_requests(row["id"]) if row else [],
                           join_url=f"{origin}/s/{row['id']}" if row else None)

    @app.post("/api/dj/sets")
    def create_set():
        user = require_dj()
        title = json_body().get("title")
        if not isinstance(title, str) or not 1 <= len(title.strip()) <= 80:
            abort(400, "Enter a set name up to 80 characters.")
        set_id = secrets.token_hex(8)
        with write() as connection:
            pause_open_set(connection, user["id"], set_id)
            connection.execute(
                "INSERT INTO sets(id, title, mode, owner_id) VALUES (?, ?, 'open', ?)",
                (set_id, title.strip(), user["id"]),
            )
        return jsonify(id=set_id), 201

    @app.post("/api/dj/sets/<set_id>/mode")
    def set_mode(set_id):
        user = require_dj()
        mode = json_body().get("mode")
        if mode not in MODES:
            abort(400, "Choose a valid session mode.")
        with write() as connection:
            owned_set(set_id, user)
            if mode == "open":
                pause_open_set(connection, user["id"], set_id)
            connection.execute("UPDATE sets SET mode = ? WHERE id = ?", (mode, set_id))
        return jsonify(ok=True)

    @app.post("/api/dj/sets/<set_id>/requests/<int:request_id>")
    def moderate(set_id, request_id):
        user = require_dj()
        status = json_body().get("status")
        if status not in ("queued", "played", "dismissed"):
            abort(400, "Choose a valid request status.")
        with write() as connection:
            owned_set(set_id, user)
            try:
                result = connection.execute(
                    "UPDATE requests SET status = ? WHERE id = ? AND set_id = ? AND status != 'withdrawn'",
                    (status, request_id, set_id),
                )
            except sqlite3.IntegrityError:
                abort(409, "That track is already in this queue.")
            if not result.rowcount:
                abort(404, "This request is no longer available.")
        return jsonify(ok=True)

    @app.get("/api/dj/sets/<set_id>/qr.png")
    def qr(set_id):
        owned_set(set_id, require_dj())
        output = io.BytesIO()
        qrcode.make(f"{origin}/s/{set_id}", box_size=10, image_factory=PyPNGImage).save(output)
        output.seek(0)
        return send_file(output, mimetype="image/png", download_name=f"qott-{set_id}.png")

    return app


if __name__ == "__main__":
    create_app().run(port=8080)
