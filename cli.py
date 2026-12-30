import os
import sys

from werkzeug.security import generate_password_hash

import db


# ---------------------------------------------------------------------------
# CLI — one maintenance command for the person at the server's terminal.
#
#   python app.py reset-password <username>
#
# This is the ONLY "forgot password" recovery path: it runs where the
# owner runs (the machine the dev server lives on), so no web-facing
# reset, no email, no questions. It is deliberately usable even when the
# person is signed out and is the ONLY user — the exact case the web
# routes cannot help with.
# ---------------------------------------------------------------------------

def perform_password_reset(username, new_password):
    """Set a NEW password for one account. Returns (ok, message).

    Same rules the web forms enforce: trim the username, 8..128
    character passwords, uniform wording. Bumps password_version so all
    browsers sign out.
    """
    import app as _app_mod
    user = db.get_user_by_username((username or "").strip())
    if user is None:
        return False, "No account with that name on this server."
    if not _app_mod.PASSWORD_MIN <= len(new_password or "") <= _app_mod.PASSWORD_MAX:
        return False, "Passwords are 8 to 128 characters."
    outcome = db.set_password_and_bump(
        user["id"], generate_password_hash(new_password))
    if outcome == "missing":
        return False, "No account with that name on this server."
    _app_mod.app.logger.info(
        "event=password_reset user_id=%d username=%r",
        user["id"], user["username"],
    )
    return True, f"Password updated for {user['username']}."


def run_reset_password_command(username):
    """Terminal entry for reset-password: typed-twice hidden input."""
    import app as _app_mod
    first = _app_mod.getpass.getpass("New password: ")
    confirm = _app_mod.getpass.getpass("Confirm password: ")
    if first != confirm:
        print("Passwords do not match.", file=sys.stderr)
        return 1
    ok, message = perform_password_reset(username, first)
    print(message, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


def run_assign_owner_command(username):
    """Local-only recovery: promote ONE existing account to owner.

    Exit 0 assigned, 1 refused (owner exists or no such account), and 2
    invalid arguments. Never transfers ownership and never enables sign-up.
    """
    import app as _app_mod
    target = (username or "").strip()
    if not 1 <= len(target) <= _app_mod.USERNAME_MAX:
        print("Usage: python app.py assign-owner <username>",
              file=sys.stderr)
        return 2
    outcome = db.assign_owner(target)
    if outcome == "assigned":
        print(f"Owner assigned to {target}.")
        return 0
    if outcome == "owner-exists":
        print("This server already has an owner; ownership is not "
              "transferred.", file=sys.stderr)
        return 1
    print("No account with that name on this server.", file=sys.stderr)
    return 1


def run_rotate_session_secret_command():
    """Local-only recovery: replace the session signing key.

    Run this with the service STOPPED. The running process reads the secret
    at startup, so a restart is REQUIRED before the new key takes effect.
    All old cookies then require a new login.
    """
    db.rotate_session_secret()
    print("Session secret rotated. Restart the server for it to take "
          "effect; all existing sessions must sign in again.")
    return 0


def perform_fx_backfill(user_id):
    """Repair one user's USD rows that have no stored fx_rate.

    For every transaction whose currency is USD and whose fx_rate is NULL
    (pre-feature rows, or rows Yahoo could not answer for at save time),
    re-derive the USDCAD close on that row's OWN date with
    `get_fx_rate_on` and store it. HISTORICAL ONLY: there is deliberately
    NO live-rate fallback here, so a date with no bar stays NULL instead
    of freezing an approximation as a fact.

    Returns {"fixed": int, "unresolved": [{"ticker", "date",
    "reason"}, ...]}. Logs one INFO summary with counts and no amounts.
    """
    import app as _app_mod
    summary = {"fixed": 0, "unresolved": []}
    for portfolio in db.get_portfolios(user_id):
        for row in db.get_unrated_usd_transactions(portfolio["id"]):
            try:
                rate = _app_mod.get_fx_rate_on(
                    "USD", "CAD", row["transaction_date"])
            except Exception as exc:
                # Broad catch on purpose: a Yahoo gap raises ValueError,
                # but network/parse failures raise other types — all of
                # them mean "the historical fact is unavailable", which
                # is a NULL row, never a guess.
                summary["unresolved"].append({
                    "ticker": row["ticker"],
                    "date": row["transaction_date"],
                    "reason": str(exc),
                })
                continue
            db.set_fx_rate(row["id"], rate)
            summary["fixed"] += 1
    _app_mod.app.logger.info(
        "event=fx_backfill user_id=%d fixed=%d unresolved=%d",
        user_id, summary["fixed"], len(summary["unresolved"]),
    )
    return summary


def run_backfill_fx_command(target):
    """Terminal entry for backfill-fx: one named user, or --all users.

    Exit 0 when the command ran (unresolved rows are honest, not a
    failure); 1 only for an unknown user.
    """
    if target == "--all":
        users = db.get_users()
        if not users:
            print("No accounts on this server.")
            return 0
    else:
        user = db.get_user_by_username((target or "").strip())
        if user is None:
            print("No account with that name on this server.",
                  file=sys.stderr)
            return 1
        users = [user]

    unresolved_lines = []
    for user in users:
        summary = perform_fx_backfill(user["id"])
        print(
            f"Fixed {summary['fixed']} rate(s) for {user['username']}; "
            f"{len(summary['unresolved'])} could not be resolved."
        )
        for item in summary["unresolved"]:
            unresolved_lines.append(
                f"Could not resolve: {item['ticker']} {item['date']} "
                f"({item['reason']})"
            )
    for line in unresolved_lines:
        print(line)
    return 0


def main(argv=None):
    """The `python app.py` entry. argv=None means the REAL command line:
    zero arguments boots the dev server, anything else is dispatch. A
    LIST argument never boots the server — tests call main(["app.py",
    ...]) to exercise the dispatch without Flask. Returns an int exit
    status."""
    real = argv is None
    argv = list(argv if argv is not None else sys.argv)
    if len(argv) <= 1:
        if real:
            # Development launch is LOCAL ONLY. Debug is on only when the
            # environment says exactly "1"; production uses Gunicorn.
            import app as _app_mod
            _app_mod.app.run(debug=os.getenv("PORTFOLIARR_DEBUG") == "1",
                             host="127.0.0.1")
        return 0
    return _dispatch(argv)


def _dispatch(argv):
    args = argv[1:]
    command = args[0] if args else ""
    if command == "reset-password" and len(args) == 2:
        return run_reset_password_command(args[1])
    if command == "backfill-fx" and len(args) == 2:
        return run_backfill_fx_command(args[1])
    if command == "assign-owner":
        if len(args) != 2:
            print("usage: python app.py assign-owner <username>",
                  file=sys.stderr)
            return 2
        return run_assign_owner_command(args[1])
    if command == "rotate-session-secret":
        if len(args) != 1:
            print("usage: python app.py rotate-session-secret",
                  file=sys.stderr)
            return 2
        return run_rotate_session_secret_command()
    print("usage: python app.py reset-password <username>", file=sys.stderr)
    print("usage: python app.py backfill-fx <username|--all>", file=sys.stderr)
    print("usage: python app.py assign-owner <username>", file=sys.stderr)
    print("usage: python app.py rotate-session-secret", file=sys.stderr)
    return 1
