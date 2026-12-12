"""The Accounts panel lists every sign-up with its signed-in activity, however
old. A 31-minute visit from August was in the database but unreachable from
the dashboard: the default window is 30 days and Recent visits stops at the
newest 100, so it fell off both."""
from werkzeug.security import generate_password_hash

OLD = "2025-01-15T10:00:00+00:00"


def test_accounts_include_visits_outside_any_window(app_module):
    import analytics
    import db
    from db import get_conn
    with get_conn() as conn:
        uid = db.create_user(conn, "zz_acct@example.com",
                             generate_password_hash("x" * 10), name="AcctQA")
        conn.execute(
            "INSERT INTO sessions (id, visitor, started_at, ended_at, duration_s, "
            "pages, signed_in, user_id, is_bot) VALUES (?,?,?,?,?,?,?,?,0)",
            ("zz-acct-long", "zz-v", OLD, OLD, 1867, 21, 1, uid))
        conn.execute(
            "INSERT INTO sessions (id, visitor, started_at, ended_at, duration_s, "
            "pages, signed_in, user_id, is_bot) VALUES (?,?,?,?,?,?,?,?,0)",
            ("zz-acct-short", "zz-v", OLD, OLD, 5, 2, 1, uid))
    try:
        with get_conn() as conn:
            row = next(a for a in analytics.accounts(conn) if a["id"] == uid)
        assert row["visits"] == 2 and row["pages"] == 23 and row["seconds"] == 1872
        assert row["longest_id"] == "zz-acct-long"
        assert row["watching"] == 0 and row["holdings"] == 0
    finally:
        with get_conn() as conn:
            conn.execute("DELETE FROM sessions WHERE id LIKE 'zz-acct-%'")
            conn.execute("DELETE FROM users WHERE id=?", (uid,))


def test_account_with_no_visits_still_listed(app_module):
    import analytics
    import db
    from db import get_conn
    with get_conn() as conn:
        uid = db.create_user(conn, "zz_acct2@example.com",
                             generate_password_hash("x" * 10))
    try:
        with get_conn() as conn:
            row = next(a for a in analytics.accounts(conn) if a["id"] == uid)
        assert row["visits"] == 0 and row["last_seen"] is None and row["longest_id"] is None
    finally:
        with get_conn() as conn:
            conn.execute("DELETE FROM users WHERE id=?", (uid,))


def test_dashboard_renders_accounts_panel(app_module, client, monkeypatch):
    import db
    from db import get_conn
    monkeypatch.setattr(app_module, "ADMIN_KEY", "zz-key")
    with get_conn() as conn:
        uid = db.create_user(conn, "zz_acct3@example.com",
                             generate_password_hash("x" * 10))
    try:
        r = client.get("/admin/analytics?key=zz-key")
        assert r.status_code == 200
        html = r.get_data(as_text=True)
        assert "<h2>Accounts" in html and "zz_acct3@example.com" in html
    finally:
        with get_conn() as conn:
            conn.execute("DELETE FROM users WHERE id=?", (uid,))
