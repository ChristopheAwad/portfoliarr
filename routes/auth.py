"""Authentication, sign-up, and People API routes."""

import sqlite3
import time

from flask import g, jsonify, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

import db


def _login_throttled(ip):
    import app as _app_mod
    now = time.perf_counter()
    window = _app_mod._LOGIN_WINDOW_S
    # perf_counter is monotonic; store perf_counter stamps, not wall time.
    recent = [t for t in _app_mod._LOGIN_FAILS.get(ip, [])
              if now - t < window]
    _app_mod._LOGIN_FAILS[ip] = recent
    return len(recent) >= _app_mod._LOGIN_MAX_FAILS


def _login_failed(ip):
    import app as _app_mod
    _app_mod._LOGIN_FAILS.setdefault(ip, []).append(time.perf_counter())


def _login_ok(ip):
    import app as _app_mod
    _app_mod._LOGIN_FAILS.pop(ip, None)


def _safe_next(next_value):
    """The login redirect target — ONLY when it is a local path.

    A ?next= from an attacker could otherwise send the freshly-registered
    session somewhere hostile. The rule: a string that starts with "/"
    and not "//" (protocol-relative URLs are NOT local). Everything else
    — None, whitespace, "http://evil.com" — lands safely on the dashboard.
    """
    if isinstance(next_value, str) and next_value.startswith("/") \
            and not next_value.startswith("//"):
        return next_value
    return "/"


def _require_owner():
    """Return a JSON error response when the caller is not the owner.

    The role is read from g.user, which the gate filled from SQLite — never
    from the cookie. Call this BEFORE parsing a body or looking anything up.
    """
    if g.user is None:
        return jsonify({"error": "authentication required"}), 401
    if g.user.get("role") != "owner":
        return jsonify({"error": "owner access required"}), 403
    return None


def _stamp_session(user_id, password_version):
    """Install a fresh signed-in session from an ALREADY-VERIFIED row.

    The caller passes the password_version it just read/committed, so this
    never re-reads the database (a reread could stamp a version different
    from the one the login actually verified). session.clear() FIRST: an
    attacker-supplied cookie's other keys never survive a privilege change.
    permanent=True extends the cookie's own expiry (30 days).
    """
    session.clear()
    session.permanent = True
    session["user_id"] = user_id
    session["pv"] = password_version


def signup_allowed():
    """The EFFECTIVE state: an owner exists AND opted in. Anything but the
    stored string "true" is off — absence, None, or a tampered value all
    read as disabled, and an ownerless recovery state is always off."""
    return db.signup_enabled()


def auth_setup():
    """First-run page: create the server's first account.

    Reachable only while the users table is EMPTY — signed-in or once
    someone exists, the gate redirects a GET to login, and this route
    adds its own re-check so a directly-forged POST is answered 409.

    Success does THREE things in ONE transaction (db.create_first_user):
    rechecks the empty users table, creates the single OWNER, and claims
    every owner-less legacy row (seeding Main itself when nothing
    legitimately owned exists). The committed (id, password_version) is
    stamped into the session — the person who installs the server is
    signed in at the dashboard immediately. A competing setup POST gets
    409, and any persistence failure rolls back to a generic 500.
    """
    import app as _app_mod
    if db.count_users() != 0:
        if request.method == "POST":
            return jsonify({"error": "setup already complete"}), 409
        return redirect(url_for("auth_login"))

    error = None
    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        confirm = request.form.get("confirm_password") or ""
        if not 1 <= len(username) <= _app_mod.USERNAME_MAX:
            error = "Usernames are 1 to 30 characters."
        elif not _app_mod.PASSWORD_MIN <= len(password) <= \
                _app_mod.PASSWORD_MAX:
            error = "Passwords are 8 to 128 characters."
        elif password != confirm:
            error = "Passwords do not match."
        else:
            try:
                created = db.create_first_user(
                    username, generate_password_hash(password))
            except Exception:
                _app_mod.app.logger.error(
                    "event=setup_failed request_id=%s", g.request_id,
                    exc_info=True)
                return jsonify({"error": "internal server error"}), 500
            if created is None:
                # Another setup request committed between our check and
                # this one's BEGIN IMMEDIATE.
                return jsonify({"error": "setup already complete"}), 409
            user_id, password_version = created
            _stamp_session(user_id, password_version)
            _app_mod.app.logger.info(
                "event=user_created request_id=%s user_id=%d username=%r",
                g.request_id, user_id, username,
            )
            return redirect(_safe_next(url_for("index")))
    return render_template("setup.html", error=error), (400 if error else 200)


def auth_login():
    """The login page (plain form; zero JavaScript required).

    zero users → setup exists FIRST, so this page redirects there (both
    verbs). A signed-IN user has no business on this page either — to the
    dashboard. Failure is DELIBERATELY UNIFORM ("Wrong username or
    password.", 400): whether the username or the password was wrong is
    information the retrying user already knows and an attacker does not.
    Success redirects to ?next= when that is safe, otherwise the
    dashboard.
    """
    import app as _app_mod
    if db.count_users() == 0:
        return redirect(url_for("auth_setup"))
    if request.method == "GET" and g.user is not None:
        return redirect(_safe_next(url_for("index")))

    error = None
    if request.method == "POST":
        ip = request.remote_addr or "unknown"
        if _login_throttled(ip):
            _app_mod.app.logger.warning(
                "event=login_throttled request_id=%s ip=%r",
                g.request_id, ip,
            )
            error = "Too many tries. Wait 10 minutes."
            return render_template("login.html", error=error,
                                   signup_allowed=signup_allowed()), 429
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        user = db.get_user_by_username(username)
        if user is None or not check_password_hash(
                user["password_hash"], password):
            _login_failed(ip)
            _app_mod.app.logger.warning(
                "event=login_failed request_id=%s username=%r",
                g.request_id, username,
            )
            error = "Wrong username or password."
        else:
            _login_ok(ip)
            _stamp_session(user["id"], user.get("password_version", 1))
            _app_mod.app.logger.info(
                "event=login_success request_id=%s user_id=%d username=%r",
                g.request_id, user["id"], username,
            )
            return redirect(_safe_next(request.args.get("next")))
    return render_template("login.html", error=error,
                           signup_allowed=signup_allowed()), (
        400 if error else 200)


def auth_signup():
    """Self-serve account creation, reachable ONLY while BOTH hold: some
    user already exists (setup mode wins otherwise) and the owner's
    toggle is on. The page re-checks what the gate cannot know — the
    exempt-list inclusion only lets signed-out requests REACH the
    decision. Success creates the person WITH their Main portfolio
    (there is no legacy data to claim)
    and signs the new session in, exactly like setup does.
    """
    import app as _app_mod
    if db.count_users() == 0:
        return redirect(url_for("auth_setup"))
    if request.method == "GET" and g.user is not None:
        return redirect(_safe_next(url_for("index")))
    if not signup_allowed():
        if request.method == "POST":
            return jsonify({"error": "sign-up is disabled"}), 409
        return redirect(url_for("auth_login"))

    error = None
    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        confirm = request.form.get("confirm_password") or ""
        if not 1 <= len(username) <= _app_mod.USERNAME_MAX:
            error = "Usernames are 1 to 30 characters."
        elif not _app_mod.PASSWORD_MIN <= len(password) <= \
                _app_mod.PASSWORD_MAX:
            error = "Passwords are 8 to 128 characters."
        elif password != confirm:
            error = "Passwords do not match."
        else:
            try:
                created = db.create_signup_user_if_allowed(
                    username, generate_password_hash(password))
            except sqlite3.IntegrityError:
                error = "That username is taken."
            else:
                if created is None:
                    # The owner just turned sign-up off (or the owner row
                    # vanished) before this write transaction began.
                    return jsonify({"error": "sign-up is disabled"}), 409
                user_id, password_version = created
                _stamp_session(user_id, password_version)
                _app_mod.app.logger.info(
                    "event=user_created source=signup request_id=%s "
                    "user_id=%d username=%r", g.request_id, user_id,
                    username,
                )
                return redirect(_safe_next(url_for("index")))
    return render_template("signup.html", error=error), (
        400 if error else 200)


def signup_toggle_api():
    """Read/flip the open sign-up switch.

    GET is a shared read (every signed-in account may see the effective
    state). POST is OWNER ONLY, checked before the body is parsed. The
    switch is stored in app_settings (SQLite) and survives restarts.
    """
    import app as _app_mod
    if request.method == "GET":
        return jsonify({"allow": signup_allowed()})
    denied = _require_owner()
    if denied is not None:
        return denied
    body = request.get_json(silent=True)
    if not (isinstance(body, dict) and isinstance(body.get("allow"), bool)):
        return jsonify(
            {"error": "body must carry a boolean 'allow'"}), 400
    db.set_setting(_app_mod.SIGNUP_KEY,
                   "true" if body["allow"] else "false")
    _app_mod.app.logger.info(
        "event=signup_toggled allow=%r user_id=%d",
        body["allow"], g.user["id"])
    return "", 204


def auth_logout():
    """End the server's opinion of this browser: forget the session. A
    POST (not a GET link) so no prefetch/web accelerator can log someone
    out by following a URL. The cookie stays in the browser's jar but its
    contents are cleared, so the next request hits the gate's redirect."""
    import app as _app_mod
    _app_mod.app.logger.info(
        "event=logout request_id=%s user_id=%d", g.request_id, g.user["id"]
    )
    session.clear()
    return redirect(url_for("auth_login"))


def list_users_api():
    """People list for the Preferences card — id + username ONLY (never
    a password hash, enforced at the db boundary by get_users itself).
    OWNER ONLY, including HEAD (Flask serves HEAD through GET)."""
    denied = _require_owner()
    if denied is not None:
        return denied
    return jsonify(db.get_users())


def create_user_api():
    """Create another regular person (Preferences People card). OWNER ONLY,
    checked before the body is parsed: regular accounts read the People
    list, but only the owner adds or removes people."""
    import app as _app_mod
    denied = _require_owner()
    if denied is not None:
        return denied
    body = request.get_json(silent=True)
    if not (isinstance(body, dict)
            and isinstance(body.get("username"), str)
            and isinstance(body.get("password"), str)):
        return jsonify(
            {"error": "expected JSON body with username and password"}), 400
    username = body["username"].strip()
    password = body["password"]
    if not 1 <= len(username) <= _app_mod.USERNAME_MAX:
        return jsonify(
            {"error": "username must contain 1 to 30 characters"}), 400
    if not _app_mod.PASSWORD_MIN <= len(password) <= \
            _app_mod.PASSWORD_MAX:
        return jsonify(
            {"error": "password must contain 8 to 128 characters"}), 400
    try:
        user_id = db.create_user(username, generate_password_hash(password))
    except sqlite3.IntegrityError:
        # The case-insensitive UNIQUE constraint: "TESTER" vs "tester".
        return jsonify({"error": "username is already taken"}), 409
    _app_mod.app.logger.info(
        "event=user_created request_id=%s new_user_id=%d username=%r",
        g.request_id, user_id, username,
    )
    return jsonify({"id": user_id, "username": username}), 201


def delete_user_api(user_id):
    """Delete ANOTHER person and all their data (one transaction). The
    rules enforced here and in db.delete_user:

      * OWNER ONLY, checked before the body is parsed;
      * self-delete is 400 — the session its own boot relies on must not
        vanish under it (the db layer can't know the session);
      * typed-username confirmation, EXACT match, like portfolio delete;
      * the owner and the last user are refused (each 409).
    """
    import app as _app_mod
    denied = _require_owner()
    if denied is not None:
        return denied
    if user_id == g.user["id"]:
        return jsonify(
            {"error": "you cannot delete the account you are signed in as"}
        ), 400
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get("username"), str):
        return jsonify({"error": "type the username to confirm"}), 400
    # The username comes from BEFORE the delete: after the cascade the
    # row is gone, and the audit line must still name who left.
    deleted_user = db.get_user(user_id)
    outcome = db.delete_user(user_id, body["username"])
    if outcome == "missing":
        return jsonify({"error": "user not found"}), 404
    if outcome == "mismatch":
        return jsonify({"error": "typed username does not match"}), 409
    if outcome == "owner":
        return jsonify({"error": "cannot delete the owner account"}), 409
    if outcome == "last":
        return jsonify({"error": "cannot delete the last user"}), 409
    _app_mod.app.logger.info(
        "event=user_deleted request_id=%s deleted_user_id=%d username=%r",
        g.request_id, user_id,
        deleted_user["username"] if deleted_user else None,
    )
    return "", 204


def change_own_password_api():
    """Change the SIGNED-IN user's password, only theirs.

    Verifying the CURRENT password is required even on a home server:
    a bystander at an unlocked desk shouldn't own the account in two
    keystrokes. Other sessions of the same user ARE invalidated via
    password_version; the calling session is re-stamped so it stays in.
    """
    import app as _app_mod
    body = request.get_json(silent=True)
    if not (isinstance(body, dict)
            and isinstance(body.get("current_password"), str)
            and isinstance(body.get("new_password"), str)):
        return jsonify(
            {"error": "expected JSON body with current_password and"
                      " new_password"}), 400
    current = body["current_password"]
    new_password = body["new_password"]
    if not check_password_hash(g.user["password_hash"], current):
        _app_mod.app.logger.info(
            "event=password_change_failed request_id=%s user_id=%d",
            g.request_id, g.user["id"],
        )
        return jsonify({"error": "current password does not match"}), 400
    if not _app_mod.PASSWORD_MIN <= len(new_password) <= \
            _app_mod.PASSWORD_MAX:
        return jsonify(
            {"error": "password must contain 8 to 128 characters"}), 400
    outcome = db.set_password_and_bump(
        g.user["id"], generate_password_hash(new_password),
        g.user["password_version"])
    if outcome != "ok":
        # Another change or a deletion won the race: this cookie is
        # no longer authoritative, so answer like a stale session.
        session.clear()
        return jsonify({"error": "session expired"}), 401
    _stamp_session(g.user["id"], g.user["password_version"] + 1)
    _app_mod.app.logger.info(
        "event=password_changed request_id=%s user_id=%d",
        g.request_id, g.user["id"],
    )
    return "", 204


def register_routes(flask_app) -> None:
    flask_app.add_url_rule(
        "/auth/setup", "auth_setup", auth_setup, methods=["GET", "POST"])
    flask_app.add_url_rule(
        "/auth/login", "auth_login", auth_login, methods=["GET", "POST"])
    flask_app.add_url_rule(
        "/auth/signup", "auth_signup", auth_signup, methods=["GET", "POST"])
    flask_app.add_url_rule(
        "/api/auth/signup-toggle", "signup_toggle_api", signup_toggle_api,
        methods=["GET", "POST"])
    flask_app.add_url_rule(
        "/auth/logout", "auth_logout", auth_logout, methods=["POST"])
    flask_app.add_url_rule(
        "/api/users", "list_users_api", list_users_api, methods=["GET"])
    flask_app.add_url_rule(
        "/api/users", "create_user_api", create_user_api, methods=["POST"])
    flask_app.add_url_rule(
        "/api/users/<int:user_id>", "delete_user_api", delete_user_api,
        methods=["DELETE"])
    flask_app.add_url_rule(
        "/api/auth/password", "change_own_password_api",
        change_own_password_api, methods=["POST"])
