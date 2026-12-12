"""InvestRight — Phase 1: watchlist + price snapshot table (yfinance only).
Run: .venv/bin/python app.py  →  http://localhost:8700
"""
import hmac
import json
import os
import re
import secrets
import time
import uuid
from datetime import date, datetime, timedelta
from urllib.parse import unquote

from flask import (Flask, abort, flash, g, jsonify, make_response, redirect,
                   render_template, request, session, url_for)

import analytics
import digest
import event_snapshot
import fetch
import logos
import mailer
import metrics
import portfolio_import
import refresh as refresh_job   # aliased: the /refresh view below owns the name `refresh`
import strategies as strategies_content   # aliased: /strategies view owns the short name
import strategy_screen
from auth import TERMS_VERSION, bp as auth_bp, client_ip, current_user, login_required
from db import (LOGIN_MAX_PER_EMAIL, LOGIN_MAX_PER_IP, LOGIN_WINDOW_MIN,
                add_user_peer, add_user_watch, get_conn, get_user_note, init_db,
                is_admin as db_is_admin,   # aliased: _require_admin owns the short name
                log_event, recent_login_failures, remove_user_peer,
                remove_holding, remove_user_watch, save_price_history,
                top_movers, topic_news,
                save_snapshot, save_user_note, upsert_holding, user_peers_for,
                user_watches)

app = Flask(__name__)
# Session signing key from .env (§10.0) — refresh→digest's loader put it in the
# environment at import. Falls back to a dev-only constant if unset so local
# runs still work; production MUST set SECRET_KEY in the VM .env.
app.secret_key = mailer.secret_key()
# Session cookie hardening (§10.0). Secure defaults ON (prod is HTTPS via Caddy);
# the __main__ dev server flips it off so login works over http://localhost.
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=(os.environ.get("SESSION_COOKIE_SECURE", "1") == "1"),
    PERMANENT_SESSION_LIFETIME=timedelta(days=30),
)
app.register_blueprint(auth_bp)

# Ensure the SQLite schema exists at import time, not just under the dev server's
# __main__ block — gunicorn imports this module without running __main__, so
# newly-added tables (Phase 6c's `events`, Phase 8's users/user_watchlist/
# user_notes) would otherwise be missing in production until the nightly
# refresh's init_db() ran. Idempotent (CREATE IF NOT EXISTS + additive migrations).
init_db()

# Plain-English graph explainers for the deep-dive 💡 bulbs (Phase 7). Exposed
# to every template so _explain.html's macro can look them up by key.
app.jinja_env.globals["EXPLAIN"] = metrics.GRAPH_EXPLAINERS

# Secret gating the /admin activity log. Loaded from .env (via refresh→digest's
# tiny loader at import). Unset ⇒ /admin is disabled (404), never wide open.
ADMIN_KEY = os.environ.get("ADMIN_KEY")
# How long raw visit rows are kept before the nightly job deletes them. Keeping
# them forever contradicts the privacy page and GDPR's storage-limitation
# principle; 13 months still allows a full year-over-year comparison.
EVENT_RETENTION_DAYS = 400

# Canonical public origin — used to build absolute URLs for social/OG meta tags
# (crawlers need absolute image + page URLs). Overridable via .env for staging.
SITE_URL = (os.environ.get("SITE_URL") or "https://investright.us").rstrip("/")


@app.context_processor
def inject_site_url():
    return {"SITE_URL": SITE_URL}


@app.before_request
def _ensure_visitor():
    """Anonymous per-browser id for the activity log (Phase 6c) — no accounts
    yet, so this cookie UUID is the only stable handle on a visitor."""
    g.vid = request.cookies.get("vid") or uuid.uuid4().hex


@app.after_request
def _persist_visitor(resp):
    if request.cookies.get("vid") != getattr(g, "vid", None):
        resp.set_cookie("vid", g.vid, max_age=365 * 24 * 3600, samesite="Lax")
    return resp


@app.before_request
def _csrf_protect():
    """Reject cross-site POSTs (§10.0). Every POST form carries a hidden `csrf`
    input matching the per-session token; SameSite=Lax is the first line of
    defence, this token is belt-and-braces."""
    if request.method == "POST":
        token = session.get("csrf")
        if not token or not hmac.compare_digest(request.form.get("csrf", ""), token):
            abort(400)


@app.context_processor
def inject_flash_state():
    """Shared scratch dict for one render, so _flashes.html can tell base.html
    that it already displayed the messages.

    get_flashed_messages() does NOT drain per call — it pops the session once
    and then caches on the request context, returning the same list to every
    caller. So the obvious trick of letting base.html call it last and render
    whatever is left renders everything twice instead. A flag is the honest
    mechanism; the dict is mutable so an {% include %} can write to it."""
    return {"flash_state": {}}


@app.context_processor
def inject_csrf():
    """Per-session CSRF token, minted lazily on the first render and exposed to
    every POST form as `csrf_token`."""
    token = session.get("csrf")
    if not token:
        token = session["csrf"] = secrets.token_urlsafe(32)
    return {"csrf_token": token}


def _require_admin():
    """Gate the /admin pages. Two ways in, both fine:
      • signed in with an admin grant (the `admins` table) — reachable from the
        UI, nothing secret in the URL; or
      • ?key=<ADMIN_KEY>, the original break-glass path that works logged out.
    404 (never 403) so the pages stay invisible to everyone else. Returns the
    key to echo into template links — empty for the admin-account path, which
    is exactly right: those links shouldn't carry a secret."""
    key = request.args.get("key", "")
    if ADMIN_KEY and hmac.compare_digest(key, ADMIN_KEY):
        return key
    user = current_user()
    if user:
        with get_conn() as conn:
            if db_is_admin(conn, user["id"]):
                return ""
    abort(404)


def _analytics_window():
    """Read the reporting range off the query string, shared by the dashboard
    and its exports so a download always matches the view. An explicit
    from/to pair (datetime-local, local wall-clock) wins over the preset.
    Returns (Window, raw_from, raw_to, period) — the raw strings go straight
    back into the inputs so the picker keeps showing what was chosen."""
    period = request.args.get("period")
    if period not in analytics.PERIODS:
        period = analytics.DEFAULT_PERIOD
    raw_from = request.args.get("from") or ""
    raw_to = request.args.get("to") or ""
    win = analytics.Window(period, analytics.to_utc(raw_from), analytics.to_utc(raw_to))
    return win, raw_from, raw_to, period


def _log(action, ticker=None):
    """Record one activity event. name/market are self-reported values the
    browser mirrors from localStorage into cookies (see base.html); IP prefers
    Caddy's X-Forwarded-For. Best-effort: never let logging break a request.

    Honours the `ir_dnt` opt-out cookie: if the visitor has asked not to be
    counted, nothing is written at all — no IP, no path, no row. The opt-out has
    to bite here rather than at read time, or the data would still exist."""
    try:
        if request.cookies.get("ir_dnt") == "1":
            return
        ip = client_ip()
        # name/market cookies are percent-encoded client-side (names may hold
        # spaces/unicode); Werkzeug doesn't unquote them, so do it here.
        name = unquote(request.cookies.get("ir_name") or "") or None
        market = unquote(request.cookies.get("ir_market") or "") or None
        user = current_user()
        with get_conn() as conn:
            log_event(
                conn, action, visitor=getattr(g, "vid", None),
                name=name, market=market, ticker=ticker, path=request.path,
                ua=request.headers.get("User-Agent"), ip=ip,
                user_id=user["id"] if user else None)
    except Exception:
        pass


@app.context_processor
def inject_wl_count():
    """Topbar badge: how many stocks the signed-in visitor watches. The list
    itself moved to /watchlist, so every page needs the count, not the rows."""
    try:
        user = current_user()
        if not user:
            return {"wl_count": 0}
        with get_conn() as conn:
            n = conn.execute("SELECT COUNT(*) c FROM user_watchlist WHERE user_id=?",
                             (user["id"],)).fetchone()["c"]
        return {"wl_count": n}
    except Exception:
        return {"wl_count": 0}


@app.context_processor
def inject_year():
    """Current year for the footer's copyright line — computed, so it never
    goes stale on 1 January."""
    return {"year": date.today().year}


@app.context_processor
def inject_admin():
    """`is_admin` for every template — the gear shows the admin links only to
    an account holding a grant. Never raises: a failure here would break every
    page, and the routes re-check the grant themselves anyway."""
    try:
        user = current_user()
        if not user:
            return {"is_admin": False}
        with get_conn() as conn:
            return {"is_admin": db_is_admin(conn, user["id"])}
    except Exception:
        return {"is_admin": False}


@app.context_processor
def inject_tape():
    """Topbar ticker tape: the day's biggest tracked movers (top gainers +
    losers by day change, ranked by |move|), on every page. Reads the same
    nightly snapshots /today ranks — native-currency prices, no FX math, and a
    cheap indexed query; an empty DB simply renders no tape."""
    try:
        with get_conn() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT s.ticker, s.currency, n.price, n.change_pct "
                "FROM snapshots n JOIN stocks s ON s.ticker = n.ticker "
                "WHERE n.change_pct IS NOT NULL AND s.exchange != 'INDEX' "
                "ORDER BY ABS(n.change_pct) DESC LIMIT 10")]
        return {"tape_items": rows}
    except Exception:
        return {"tape_items": []}


@app.context_processor
def inject_fx():
    """Currency seg + today's $→₹ rate belong in the gear on EVERY page — they
    used to render only where the view passed show_fx (home/watchlist), so the
    settings panel looked gutted elsewhere. Views that convert prices still
    call _fx_ctx() themselves; identical values, render kwargs just shadow."""
    try:
        return _fx_ctx()
    except Exception:
        return {"show_fx": False}


@app.after_request
def persist_ccy(resp):
    """?ccy= works from any page now (the gear's links stay on the current
    path), so the cookie must persist globally — same pattern as ?theme=."""
    c = request.args.get("ccy")
    if c in ("USD", "INR"):
        resp.set_cookie("ccy", c, max_age=180 * 24 * 3600, samesite="Lax")
    return resp


@app.context_processor
def inject_theme():
    """Make the chosen theme available to every template (§5 toggle).

    Light-first (Menlo pass, 2026-07-19): a visitor with NO stored choice gets
    the warm light theme — the editorial default — rather than following the
    OS. "System" is now an explicit stored choice (cookie value "system"),
    rendered as no data-theme attribute so the prefers-color-scheme media
    query decides. `theme` drives the attribute; `theme_choice` drives the
    gear's active state (they differ only for system)."""
    choice = request.args.get("theme") or request.cookies.get("theme")
    if choice not in ("dark", "light", "system"):
        choice = "light"                       # light-first default
    return {"theme": None if choice == "system" else choice,
            "theme_choice": choice}


@app.after_request
def persist_theme(resp):
    """Mirror the USD/INR cookie pattern: a ?theme= link persists the choice.
    (The header toggle sets the cookie client-side too, for an instant,
    reload-free switch; this covers the no-JS fallback.)"""
    t = request.args.get("theme")
    if t in ("dark", "light", "system"):     # system is a stored choice now —
        # an absent cookie means "never chose" ⇒ the light-first default.
        resp.set_cookie("theme", t, max_age=180 * 24 * 3600, samesite="Lax")
    return resp


def get_usdinr():
    """(rate, fetched_on) — one Yahoo fetch per day, last-good on failure."""
    today = date.today().isoformat()
    with get_conn() as conn:
        row = conn.execute("SELECT rate, fetched_on FROM fx_rates WHERE pair='USDINR'").fetchone()
    if row and row["fetched_on"] == today:
        return row["rate"], row["fetched_on"]
    rate = fetch.fx_rate("USDINR=X")
    if rate:
        with get_conn() as conn:
            conn.execute("INSERT OR REPLACE INTO fx_rates (pair, rate, fetched_on) "
                         "VALUES ('USDINR', ?, ?)", (rate, today))
        return rate, today
    return (row["rate"], row["fetched_on"]) if row else (None, None)


def convert_row(r, ccy, rate):
    """Re-express a row's money fields in the display currency; ratios untouched."""
    native = r["currency"]
    if not rate or native == ccy or native not in ("USD", "INR"):
        return r
    factor = rate if native == "USD" else 1 / rate
    for k in ("price", "prev_close", "market_cap", "wk52_low", "wk52_high",
              "buy_price"):   # buy_price is native money too (spec 11 holdings)
        if r.get(k):
            r[k] = r[k] * factor
    r["currency"] = ccy
    return r


# Money columns on the deep-dive, by table. Ratios (pe/pb/ps/change_pct/
# div_yield/rec_mean), counts (analyst_n), share counts and years are NOT money
# and must never be scaled by the FX factor.
_SNAP_MONEY = ("price", "prev_close", "market_cap", "wk52_low", "wk52_high",
               "eps", "target_mean")
_FUND_MONEY = ("revenue", "net_income", "fcf", "total_assets", "total_liab",
               "current_assets", "current_liab", "long_term_debt", "equity",
               "ebit", "op_cash_flow", "dividends_paid")


def _fx_factor(native, display, rate):
    """(factor, label_ccy): multiply a `native`-currency amount by `factor` to
    express it in `display`. Falls back to (1.0, native) when conversion isn't
    possible (unknown currency, no rate) so callers can always multiply safely."""
    if (native == display or not rate
            or native not in ("USD", "INR") or display not in ("USD", "INR")):
        return 1.0, native
    return (rate if native == "USD" else 1.0 / rate), display


def greeting():
    h = datetime.now().hour
    return "Good morning" if h < 12 else "Good afternoon" if h < 17 else "Good evening"


def _fx_ctx():
    """Shared currency context: chosen display currency + the dated $→₹ rate
    (fresh or stale) for the gear and for ₹ conversion labels (§11.3)."""
    ccy = request.args.get("ccy") or request.cookies.get("ccy") or "USD"
    if ccy not in ("USD", "INR"):
        ccy = "USD"
    fx, fx_on = get_usdinr()
    fx_stale = (datetime.fromisoformat(fx_on).strftime("%-d %b")
                if fx_on and fx_on != date.today().isoformat() else None)
    fx_on_label = datetime.fromisoformat(fx_on).strftime("%-d %b") if fx_on else None
    return dict(ccy=ccy, fx=fx, fx_stale=fx_stale, fx_on_label=fx_on_label, show_fx=True)


# The portfolio plate on the landing page is an illustration, labelled as one:
# a guest has no book of their own, and inventing someone's would be dishonest.
_EXAMPLE_BOOK = [("Index fund", 40), ("Large caps", 26), ("India", 16),
                 ("Bonds", 12), ("Cash", 6)]


def _peer_candidates(conn, ticker, industry):
    """Competitors of `ticker` (§4.9) as (peer, source, added_by): the curated
    map ∪ community-added ∪ a same-industry fill from companies already
    tracked. Source tags let the deep-dive make user-added ones deletable."""
    curated = list(metrics.PEERS.get(ticker, []))
    cand = [(p, "curated", None) for p in curated]
    for r in user_peers_for(conn, ticker):
        if r["peer"] not in curated and r["peer"] != ticker:
            cand.append((r["peer"], "user", r["added_by"]))
    listed = {p for p, _, _ in cand} | {ticker}
    if industry:   # companies we already track in the same industry
        ph = ",".join("?" * len(listed))
        for r in conn.execute(
                f"SELECT ticker FROM stocks WHERE industry=? AND exchange != 'INDEX' "
                f"AND ticker NOT IN ({ph}) "
                "ORDER BY ticker LIMIT 4", (industry, *listed)):
            cand.append((r["ticker"], "industry", None))
    return cand


def _home_snapshot(conn, featured, ctx):
    """The landing page's first section: the event snapshot of the same
    featured company the analysis plates below are drawn from, so the page
    threads one company through. The template shows only its headline figure
    and range — the full card lives on the deep-dive. Stored rows only; None
    when there is nothing to show."""
    if not featured:
        return None
    try:
        t = featured["ticker"]
        s = conn.execute("SELECT * FROM stocks WHERE ticker=?", (t,)).fetchone()
        snap = conn.execute("SELECT * FROM snapshots WHERE ticker=?", (t,)).fetchone()
        dcf = conn.execute("SELECT * FROM dcf WHERE ticker=?", (t,)).fetchone()
        if not s or not snap:
            return None
        factor, ccy = _fx_factor(s["currency"], ctx["ccy"], ctx["fx"])
        snap, dcf = dict(snap), dict(dcf) if dcf else None
        for k in _SNAP_MONEY:
            if snap.get(k) is not None:
                snap[k] *= factor
        if dcf and dcf.get("fair_value"):
            dcf["fair_value"] *= factor
        raw = event_snapshot.load(
            conn, t, [p for p, _, _ in _peer_candidates(conn, t, s["industry"])])
        card = event_snapshot.view(t, raw, snap, s["next_earnings"], dcf, factor, ccy)
        if not card or not card.get("weighted"):
            return None                  # the showcase needs the full range
        return {"card": card, "stock": {"ticker": t, "name": s["name"]}}
    except Exception:
        return None                      # never let the lead widget 500 the home page


def _note_sections(*texts, limit=4):
    """weekly.py's plain-text layers ("Title:\n  line\n  line") → the
    [{'title','lines'}] the landing page's sample email renders."""
    out = []
    for text in texts:
        if not text:
            continue
        head, *lines = text.split("\n")
        lines = [ln.strip() for ln in lines if ln.strip()]
        if lines:
            out.append({"title": head.rstrip(":"), "lines": lines[:limit],
                        "more": max(len(lines) - limit, 0)})
    return out


def _home_weekly_sample(conn, user):
    """What Sunday's email would say, for the landing page's last section —
    built by the same functions that build the real one (weekly.py), from
    tonight's saved rows. A signed-in visitor with stocks sees their own; a
    guest sees the stocks tracked here. No AI call and no write on this GET."""
    try:
        import weekly
        rate = weekly._usdinr(conn)
        if user:
            port, held = weekly._portfolio_section(conn, user["id"], rate)
            watch, watched = weekly._watchlist_section(conn, user["id"], held)
            if held or watched:
                return {"personal": True, "sections": _note_sections(
                    port, watch, weekly._earnings_section(conn, held | watched),
                    weekly._movers_section(conn))}
        rows = conn.execute(
            "SELECT s.ticker, s.name, s.currency, n.price FROM watchlist w "
            "JOIN stocks s ON s.ticker = w.ticker "
            "JOIN snapshots n ON n.ticker = w.ticker "
            "WHERE n.price IS NOT NULL ORDER BY n.market_cap DESC LIMIT 4").fetchall()
        lines = []
        for r in rows:
            wk = weekly._week_move(conn, r["ticker"], r["price"])
            if wk is not None:
                lines.append(f"  {r['ticker']} {r['name']}: {r['price']:,.2f} "
                             f"{r['currency']}, week {wk:+.1f}%")
        watch = "Your watchlist's week:\n" + "\n".join(lines) if lines else ""
        tickers = {r["ticker"] for r in conn.execute("SELECT ticker FROM watchlist")}
        sections = _note_sections(watch, weekly._earnings_section(conn, tickers),
                                  weekly._movers_section(conn))
        return {"personal": False, "sections": sections} if sections else None
    except Exception:
        return None                      # the section falls back to copy alone


def _home_featured(conn):
    """One tracked company the landing page's analysis plates are drawn from:
    the most-viewed of the last fortnight that has a stored DCF and scored
    health checks, else the largest that does. None on an empty database —
    the plates then fall back to plain copy rather than fake numbers."""
    row = conn.execute(
        "SELECT s.ticker, s.name, s.currency, n.price, d.fair_value, d.upside_pct, "
        "COALESCE(v.c, 0) AS views "
        "FROM stocks s JOIN dcf d ON d.ticker = s.ticker "
        "LEFT JOIN snapshots n ON n.ticker = s.ticker "
        "LEFT JOIN (SELECT ticker, COUNT(*) AS c FROM events WHERE action = 'view' "
        "           AND ts >= datetime('now', '-14 days') GROUP BY ticker) v "
        "       ON v.ticker = s.ticker "
        "WHERE d.fair_value IS NOT NULL AND n.price IS NOT NULL "
        "AND EXISTS (SELECT 1 FROM health_checks h WHERE h.ticker = s.ticker) "
        "ORDER BY COALESCE(v.c, 0) DESC, n.market_cap DESC LIMIT 1").fetchone()
    if not row:
        return None
    f = dict(row)
    checks = [dict(r) for r in conn.execute(
        "SELECT axis, passed FROM health_checks WHERE ticker=?", (f["ticker"],))]
    scores = metrics.axis_scores(checks)
    f["snowflake"] = (metrics.snowflake(scores)
                      if any(v is not None for v in scores.values()) else None)
    closes = [r["close"] for r in conn.execute(
        "SELECT close FROM price_history WHERE ticker=? ORDER BY d DESC LIMIT 90",
        (f["ticker"],))][::-1]
    f["spark"] = metrics.sparkline(closes, width=520, height=140, pad=6)
    f["spark_chg"] = (round((closes[-1] / closes[0] - 1) * 100, 1)
                      if len(closes) > 1 and closes[0] else None)
    # Price and fair value on one scale, so the plate can draw both bars.
    top = max(f["price"], f["fair_value"]) or 1
    f["price_w"], f["fair_w"] = round(f["price"] / top, 3), round(f["fair_value"] / top, 3)
    return f


@app.route("/")
def home():
    """The landing page: a tiled board rather than a search box.

    Google-calm got us a page that said nothing about what the product does,
    so the tiles now carry both jobs — live market data worth returning for,
    and a tour of every feature by showing it rather than describing it.

    Everything here is a read of what the nightly already stores (§3), and
    nothing is per-user except the "your stocks" news tab, so the whole board
    renders for guests."""
    ctx = _fx_ctx()
    user = current_user()
    market = (request.args.get("market") or request.cookies.get("ir_market") or "BOTH").upper()
    if market not in ("US", "IN", "BOTH"):
        market = "BOTH"
    mkt = None if market == "BOTH" else market

    with get_conn() as conn:
        movers = {kind: top_movers(conn, kind, market=mkt, limit=5)
                  for kind in ("gainers", "losers", "actives")}
        as_of = conn.execute("SELECT MAX(fetched_at) FROM movers").fetchone()[0]

        # News carousel: the four general topics, plus a tab drawn from the
        # stocks this visitor actually follows (their own list when signed in,
        # the tracked union otherwise — a guest still sees real headlines).
        news_tabs = [{"key": k, "label": fetch.NEWS_TOPICS[k][0],
                      "items": topic_news(conn, k, limit=8)}
                     for k in fetch.NEWS_TOPICS]
        if user:
            mine = [r["ticker"] for r in conn.execute(
                "SELECT ticker FROM user_watchlist WHERE user_id=? "
                "UNION SELECT ticker FROM holdings WHERE user_id=?",
                (user["id"], user["id"]))]
        else:
            mine = [r["ticker"] for r in conn.execute("SELECT ticker FROM watchlist")]
        yours = []
        if mine:
            ph = ",".join("?" * len(mine))
            yours = [dict(r) for r in conn.execute(
                f"SELECT n.*, s.name FROM news n JOIN stocks s ON s.ticker = n.ticker "
                f"WHERE n.ticker IN ({ph}) ORDER BY n.published_at DESC LIMIT 8", mine)]
        if yours:
            news_tabs.insert(0, {"key": "yours",
                                 "label": "Your stocks" if user else "Tracked here",
                                 "items": yours})

        # Earnings inside the next month, soonest first.
        earnings = [dict(r) for r in conn.execute(
            "SELECT s.ticker, s.name, s.next_earnings, n.price, n.change_pct, s.currency "
            "FROM stocks s LEFT JOIN snapshots n ON n.ticker = s.ticker "
            "WHERE s.next_earnings >= date('now') AND s.next_earnings <= date('now','+30 days') "
            "ORDER BY s.next_earnings LIMIT 6")]

    for e in earnings:
        try:
            e["days"] = (date.fromisoformat(e["next_earnings"]) - date.today()).days
        except (TypeError, ValueError):
            e["days"] = None
    # Movers get a bar scaled to the biggest move in their own list, so the
    # plate can draw them in on hover without inventing a scale.
    for kind, rows in movers.items():
        key = "volume" if kind == "actives" else "change_pct"
        top = max((abs(m[key] or 0) for m in rows), default=0) or 1
        movers[kind] = [dict(m, bar=round(abs(m[key] or 0) / top, 3)) for m in rows]

    with get_conn() as conn:
        featured = _home_featured(conn)
        home_snapshot = _home_snapshot(conn, featured, ctx)
        weekly_sample = _home_weekly_sample(conn, user)
        tracked = conn.execute("SELECT COUNT(*) FROM stocks").fetchone()[0]
        picks = [dict(r) for r in conn.execute(
            "SELECT strategy, ticker, name, why FROM strategy_picks "
            "WHERE batch_date = (SELECT MAX(batch_date) FROM strategy_picks) "
            "AND rank = 1 ORDER BY strategy LIMIT 3")]
    movers_as_of = (datetime.fromisoformat(as_of).astimezone().strftime("%-d %b, %-I:%M %p")
                    if as_of else None)

    resp = make_response(render_template(
        "home.html", greeting=greeting(), movers=movers, news_tabs=news_tabs,
        earnings=earnings, movers_as_of=movers_as_of, market=market,
        featured=featured, home_snapshot=home_snapshot, weekly_sample=weekly_sample,
        tracked=tracked, picks=picks,
        strategy_names={x["id"]: x["name"] for x in
                        strategies_content.STRATEGIES + strategies_content.FRAMEWORKS},
        example_donut=metrics.allocation_donut(_EXAMPLE_BOOK, size=140, thickness=18),
        **ctx))
    if request.args.get("ccy"):
        resp.set_cookie("ccy", ctx["ccy"], max_age=180 * 24 * 3600)
    if request.args.get("market"):
        resp.set_cookie("ir_market", market, max_age=60 * 60 * 24 * 365, samesite="Lax")
    _log("view")
    return resp


@app.route("/watchlist")
def watchlist_page():
    """The watchlist's own page. Logged-in shows the user's list; logged-out
    shows the sign-in CTA (search / analyze / Today stay open to guests)."""
    ctx = _fx_ctx()
    user = current_user()
    # Market filter (US / India / Both), same shape as /today — the toggle is a
    # plain link persisting to the shared ir_market cookie.
    market = (request.args.get("market") or request.cookies.get("ir_market") or "BOTH").upper()
    if market not in ("US", "IN", "BOTH"):
        market = "BOTH"
    rows = []
    if user:
        with get_conn() as conn:
            rows = conn.execute("""
                SELECT s.*,
                       n.fetched_at, n.price, n.prev_close, n.change_pct,
                       n.market_cap, n.pe, n.div_yield, n.wk52_low, n.wk52_high
                FROM user_watchlist w
                JOIN stocks s ON s.ticker = w.ticker
                LEFT JOIN snapshots n ON n.ticker = w.ticker
                WHERE w.user_id = ?
                ORDER BY w.added_at""", (user["id"],)).fetchall()
    total = len(rows)

    def _in_market(tk):
        india = tk.endswith(".NS") or tk.endswith(".BO")
        return True if market == "BOTH" else (india if market == "IN" else not india)
    if market != "BOTH":
        rows = [r for r in rows if _in_market(r["ticker"])]

    conv = []
    for r in rows:
        r = dict(r)
        r = convert_row(r, ctx["ccy"], ctx["fx"])
        conv.append(r)
    rows = conv
    # A 30-session sparkline per row (last-good closes from price_history — the
    # same table the deep-dive trend uses). Read-only, so no cron rule broken.
    if rows:
        with get_conn() as conn:
            for r in rows:
                closes = [x["close"] for x in conn.execute(
                    "SELECT close FROM price_history WHERE ticker=? "
                    "ORDER BY d DESC LIMIT 30", (r["ticker"],))][::-1]
                r["spark"] = metrics.sparkline(closes)
    as_of = max((r["fetched_at"] for r in rows if r["fetched_at"]), default=None)
    if as_of:
        as_of = datetime.fromisoformat(as_of).astimezone().strftime("%-d %b, %-I:%M %p")

    # Guests see three real demo scores (not a bare sign-in wall) — read-only,
    # skips any demo ticker we don't actually have locally (never fake data).
    demo = []
    if not user:
        with get_conn() as conn:
            for tk in ("AAPL", "RELIANCE.NS", "MSFT"):
                s = conn.execute(
                    "SELECT s.*, n.price, n.change_pct FROM stocks s "
                    "LEFT JOIN snapshots n ON n.ticker = s.ticker "
                    "WHERE s.ticker = ?", (tk,)).fetchone()
                if not s:
                    continue
                d = convert_row(dict(s), ctx["ccy"], ctx["fx"])
                checks = [dict(r) for r in conn.execute(
                    "SELECT axis, passed FROM health_checks WHERE ticker=?", (tk,))]
                sc = metrics.axis_scores(checks)
                # Mini geometry: the template draws into a 60×60 viewBox, like
                # every other peer-snow; the 200-unit default rendered a sliver.
                d["snowflake"] = (metrics.snowflake(sc, cx=30, cy=30, R=25)
                                  if any(v is not None for v in sc.values()) else None)
                demo.append(d)

    resp = make_response(render_template(
        "watchlist.html", rows=rows, as_of=as_of, market=market, total=total,
        demo=demo, **ctx))
    if request.args.get("ccy"):
        resp.set_cookie("ccy", ctx["ccy"], max_age=180 * 24 * 3600)
    if request.args.get("market"):
        resp.set_cookie("ir_market", market, max_age=60 * 60 * 24 * 365, samesite="Lax")
    _log("view")
    return resp


def _register_stock_minimal(symbol):
    """Persist just enough of a stock for something to reference it — the row in
    `stocks`, nothing else. Returns the meta dict, or None if Yahoo doesn't
    recognise the symbol.

    For bulk paths (a 40-line portfolio import) where a full _ingest_stock per
    ticker would take minutes and time the request out. Snapshots, fundamentals,
    price history and the logo arrive with the next nightly refresh, which
    already sweeps tickers that are held but unwatched."""
    symbol = (symbol or "").upper().strip()
    if not symbol:
        return None
    meta = fetch.lookup(symbol)
    if not meta:
        # Yahoo throttles a burst of forty lookups, and a throttled call is
        # indistinguishable from an unknown symbol. Retry once, briefly, before
        # concluding the ticker is bad — losing a real holding to rate limiting
        # is far worse than the pause.
        time.sleep(1.5)
        meta = fetch.lookup(symbol)
    if not meta:
        # Still nothing. The user explicitly confirmed this ticker on the
        # previous screen, so record it rather than discarding their holding;
        # tonight's refresh fills in the real name and prices, and a genuinely
        # bogus symbol simply stays empty and visible as such.
        meta = {"ticker": symbol, "name": symbol, "exchange": "", "sector": "",
                "industry": "", "currency": "INR" if symbol.endswith((".NS", ".BO")) else "USD",
                "website": ""}
    try:
        with get_conn() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO stocks (ticker, name, exchange, sector, "
                "industry, currency, added_at) VALUES (?,?,?,?,?,?,?)",
                (meta["ticker"], meta["name"], meta.get("exchange", "") or "",
                 meta.get("sector", "") or "", meta.get("industry", "") or "",
                 meta.get("currency", "USD") or "USD",
                 datetime.now().isoformat(timespec="seconds")))
    except Exception:
        return None
    return meta


def _ingest_stock(symbol):
    """Fetch a symbol from Yahoo and persist its stock row + snapshot + peers +
    deep data (checks/DCF/news) — WITHOUT touching the watchlist. Returns the
    meta dict, or None if Yahoo can't find the symbol. Shared by /add (which also
    watchlists it) and /analyze (which just opens the deep-dive)."""
    meta = fetch.lookup(symbol)
    if not meta:
        return None
    try:  # cache the company logo now so the deep-dive shows it immediately
        logos.ensure(meta["ticker"], meta.get("website"), meta.get("name"))
    except Exception:
        pass
    snap = fetch.snapshot(symbol)
    now = datetime.now().isoformat(timespec="seconds")
    with get_conn() as conn:
        conn.execute("INSERT OR REPLACE INTO stocks (ticker,name,exchange,sector,industry,currency,added_at) "
                     "VALUES (?,?,?,?,?,?,?)",
                     (meta["ticker"], meta["name"], meta["exchange"], meta["sector"],
                      meta.get("industry") or "", meta["currency"], now))
        if snap:
            save_snapshot(conn, snap)
        # peers first (stocks row + price only) so save_deep's peer-average P/E
        # check has prices; their deep data lands on the next refresh (Tier C)
        for p in metrics.PEERS.get(meta["ticker"], []):
            try:
                if refresh_job.ensure_stock(conn, p):
                    psnap = fetch.snapshot(p)
                    if psnap:
                        save_snapshot(conn, psnap)
            except Exception:
                pass
        try:  # deep data so the /stock page works immediately, not only post-cron
            refresh_job.save_deep(conn, meta["ticker"])
        except Exception:
            pass
        try:  # full price history so the trend chart works immediately too
            # resilient: BSE (.BO) history is often empty on Yahoo — fall back
            # to the NSE twin so a first-time search always gets a real chart.
            rows = fetch.price_history_resilient(meta["ticker"], "max")
            if rows:
                save_price_history(conn, meta["ticker"], rows)
        except Exception:
            pass
    return meta


_NOT_FOUND = ("Otto couldn't find “{}” on Yahoo — check the symbol? "
              "Indian tickers need .NS or .BO (e.g. RELIANCE.NS).")


@app.post("/add")
@login_required
def add():
    user = current_user()
    raw = request.form.get("symbol", "").strip()
    symbol = raw.upper()
    if not symbol:
        return redirect(url_for("home"))
    with get_conn() as conn:
        if user_watches(conn, user["id"], symbol):
            flash(f"{symbol} is already on your watchlist.", "info")
            return redirect(url_for("watchlist_page"))
    meta = _ingest_stock(symbol)
    if not meta:                         # free-text → nearest symbol (see /analyze)
        resolved = fetch.search(raw)
        meta = _ingest_stock(resolved) if resolved else None
    if not meta:
        flash(_NOT_FOUND.format(raw), "error")
        return redirect(url_for("home"))
    with get_conn() as conn:
        add_user_watch(conn, user["id"], meta["ticker"])   # per-user + global union
        try:  # fold the newcomer into /today's ranking (DB-only, instant)
            refresh_job.run_screener(conn)
        except Exception:
            pass
    _log("add", meta["ticker"])
    flash(f"Added {meta['name']} to your watchlist.", "ok")
    return redirect(url_for("watchlist_page"))


@app.post("/analyze")
def analyze():
    """The search bar's primary action: open a ticker's deep-dive WITHOUT adding
    it to the watchlist. Fetches + persists the first time we see a symbol (the
    /stock page itself stays DB-only reads, §3), then redirects. Add-to-watchlist
    is a separate button — in the search bar and the ☆ on the deep-dive header."""
    raw = request.form.get("symbol", "").strip()
    symbol = raw.upper()
    if not symbol:
        return redirect(url_for("home"))
    with get_conn() as conn:
        known = conn.execute("SELECT 1 FROM stocks WHERE ticker=?", (symbol,)).fetchone()
    if not known:                        # only hit Yahoo the first time
        meta = _ingest_stock(symbol)
        if not meta:
            # Not a literal ticker — resolve the free text (company name, typo,
            # "Indian railways") to the nearest symbol via Yahoo search.
            resolved = fetch.search(raw)
            meta = _ingest_stock(resolved) if resolved else None
            if not meta:
                flash(_NOT_FOUND.format(raw), "error")
                return redirect(url_for("home"))
        symbol = meta["ticker"]
    _log("analyze", symbol)
    return redirect(url_for("stock", ticker=symbol))


@app.post("/remove")
@login_required
def remove():
    user = current_user()
    ticker = request.form.get("ticker", "")
    _log("remove", ticker)
    # Only drop the ticker from THIS user's list. Shared reference data (stocks /
    # snapshots) and the global union stay — other users, peers, and /today may
    # still need them, and the nightly refresh keeps covering the union.
    with get_conn() as conn:
        remove_user_watch(conn, user["id"], ticker)
    return redirect(url_for("watchlist_page"))


@app.route("/portfolio")
def portfolio_page():
    """The portfolio dashboard (spec 14) — standalone from the watchlist, backed
    by the `holdings` table. Per-row P&L, a totals strip, an allocation donut and
    a sector-mix line, all in the chosen display currency. Read-only (§3).

    Open to guests: they see what the page offers plus a sign-in CTA (like
    /watchlist), so the nav link works for everyone; only the write actions
    (add/import/delete) stay @login_required."""
    ctx = _fx_ctx()
    user = current_user()
    # Market filter (US / India / Both) — same shape + shared cookie as /today
    # and /watchlist, so the choice follows you across the list pages.
    market = (request.args.get("market") or request.cookies.get("ir_market") or "BOTH").upper()
    if market not in ("US", "IN", "BOTH"):
        market = "BOTH"
    if not user:
        _log("view")
        return render_template(
            "portfolio.html", guest=True, rows=[], as_of=None, totals=None,
            donut=None, sectors=None, concentration=None, flagged=[],
            market=market, total=0, market_mix=None, **ctx)
    with get_conn() as conn:
        raw = conn.execute("""
            SELECT s.*, h.qty, h.avg_price, h.updated_at AS hold_updated,
                   n.fetched_at, n.price, n.change_pct, n.market_cap,
                   n.pe, n.div_yield
            FROM holdings h
            JOIN stocks s ON s.ticker = h.ticker
            LEFT JOIN snapshots n ON n.ticker = h.ticker
            WHERE h.user_id = ?
            ORDER BY h.added_at""", (user["id"],)).fetchall()

    rows = []
    for r in raw:
        r = dict(r)
        # avg_price is native money like spec 11's buy_price — stash the native
        # value for the edit form, then let convert_row rewrite money to display.
        r["avg_price_native"] = r.get("avg_price")
        r["currency_native"] = r["currency"]
        r["avg_price"] = r.get("avg_price")   # convert_row only scales known keys
        r = convert_row(r, ctx["ccy"], ctx["fx"])
        # convert_row scales price/market_cap but not avg_price — apply the same
        # factor by hand so P&L subtracts like-for-like (both in display ccy).
        factor, _ = _fx_factor(r["currency_native"], ctx["ccy"], ctx["fx"])
        r["avg_price"] = r["avg_price_native"] * factor if r["avg_price_native"] else None
        r["mkt_value"] = r["pnl"] = r["pnl_pct"] = None
        if r.get("price") is not None and r.get("avg_price"):
            r["mkt_value"] = r["price"] * r["qty"]
            r["pnl"] = (r["price"] - r["avg_price"]) * r["qty"]
            r["pnl_pct"] = (r["price"] / r["avg_price"] - 1) * 100
        rows.append(r)

    as_of = max((r["fetched_at"] for r in rows if r["fetched_at"]), default=None)
    if as_of:
        as_of = datetime.fromisoformat(as_of).astimezone().strftime("%-d %b, %-I:%M %p")

    # Whole-book numbers FIRST (before the market filter): the review signals'
    # concentration % and the per-row "of your book" bars stay honest against
    # the full portfolio no matter which market is on screen, and the hero's
    # US-vs-India mix bar needs both sides.
    def _is_india(tk):
        return tk.endswith(".NS") or tk.endswith(".BO")

    all_held = [r for r in rows if r.get("mkt_value") is not None]
    book_value = sum(r["mkt_value"] for r in all_held)
    us_val = sum(r["mkt_value"] for r in all_held if not _is_india(r["ticker"]))
    in_val = sum(r["mkt_value"] for r in all_held if _is_india(r["ticker"]))
    market_mix = None
    if market == "BOTH" and us_val and in_val:
        # Fills mirror metrics._DONUT_FILLS' brand-green ramp.
        market_mix = [
            {"label": "US", "flag": "US", "pct": round(us_val / book_value * 100, 1),
             "fill": "rgba(29,158,117,.9)"},
            {"label": "India", "flag": "IN", "pct": round(in_val / book_value * 100, 1),
             "fill": "rgba(29,158,117,.45)"},
        ]

    # Review signals (spec 16) — "worth a look" flags derived at request time
    # from already-saved rows (health checks, DCF, earnings date, allocation).
    # No DB writes (§3), same as the deep-dive's snowflake/DCF.
    for r in rows:
        r["signals"] = []
    if all_held:
        with get_conn() as conn:
            for r in all_held:
                checks = [dict(c) for c in conn.execute(
                    "SELECT axis, passed FROM health_checks WHERE ticker=?", (r["ticker"],))]
                dcf_row = conn.execute(
                    "SELECT fair_value FROM dcf WHERE ticker=?", (r["ticker"],)).fetchone()
                dcf = None
                if dcf_row and dcf_row["fair_value"]:   # native FV → display ccy
                    factor, _ = _fx_factor(r["currency_native"], ctx["ccy"], ctx["fx"])
                    dcf = {"fair_value": dcf_row["fair_value"] * factor}
                alloc_pct = (r["mkt_value"] / book_value * 100) if book_value else None
                edays = None
                if r.get("next_earnings"):
                    try:
                        d = (date.fromisoformat(r["next_earnings"]) - date.today()).days
                        edays = d if 0 <= d <= 60 else None
                    except (ValueError, TypeError):
                        pass
                r["signals"] = metrics.review_signals(
                    {"avg_price": r.get("avg_price"), "qty": r.get("qty")},
                    {"price": r.get("price")}, checks, dcf, alloc_pct, edays)

    # NOW apply the market filter: totals, ring, sector mix and the position
    # list all reflect the chosen market; `total` keeps the unfiltered count so
    # the empty state can say "switch the market" instead of "empty portfolio".
    total = len(rows)
    if market != "BOTH":
        rows = [r for r in rows if _is_india(r["ticker"]) == (market == "IN")]
    held = [r for r in rows if r.get("mkt_value") is not None]

    # Totals + allocation donut + sector mix over the VISIBLE priced rows.
    totals = donut = sectors = concentration = None
    if held:
        invested = sum(r["avg_price"] * r["qty"] for r in held)
        value = sum(r["mkt_value"] for r in held)
        pnl = value - invested
        totals = {"invested": invested, "value": value, "pnl": pnl,
                  "pnl_pct": (pnl / invested * 100) if invested else None}
        donut = metrics.allocation_donut([(r["ticker"], r["mkt_value"]) for r in held])
        # Sector mix: summed market value per sector (honest text when unknown).
        by_sector = {}
        for r in held:
            by_sector[r.get("sector") or "—"] = by_sector.get(r.get("sector") or "—", 0) + r["mkt_value"]
        sectors = metrics.allocation_donut(list(by_sector.items()))
        # Concentration note — only when the top position tops 25% of the view.
        if donut and donut[0]["pct"] > 25:
            concentration = f"Largest position: {donut[0]['label']} {donut[0]['pct']:.0f}%"

    # Summary: flagged VISIBLE holdings, most-flagged first (risk > info).
    flagged = sorted(
        (r for r in rows if r.get("signals")),
        key=lambda r: (sum(1 for s in r["signals"] if s["kind"] == "risk"),
                       len(r["signals"])), reverse=True)

    # Row dressing: company logo (cached at ingest, same as the deep-dive
    # header), a 30-session sparkline (same read the watchlist does), and each
    # position's share of the WHOLE book for the "of your book" mini-bar.
    if rows:
        with get_conn() as conn:
            for r in rows:
                r["logo"] = logos.find(r["ticker"])
                closes = [x["close"] for x in conn.execute(
                    "SELECT close FROM price_history WHERE ticker=? "
                    "ORDER BY d DESC LIMIT 30", (r["ticker"],))][::-1]
                r["spark"] = metrics.sparkline(closes)
                r["alloc_pct"] = (r["mkt_value"] / book_value * 100
                                  if book_value and r.get("mkt_value") is not None else None)

    resp = make_response(render_template(
        "portfolio.html", rows=rows, as_of=as_of, totals=totals, donut=donut,
        sectors=sectors, concentration=concentration, flagged=flagged,
        market=market, total=total, market_mix=market_mix, **ctx))
    if request.args.get("ccy"):
        resp.set_cookie("ccy", ctx["ccy"], max_age=180 * 24 * 3600)
    if request.args.get("market"):
        resp.set_cookie("ir_market", market, max_age=60 * 60 * 24 * 365, samesite="Lax")
    _log("view")
    return resp


@app.post("/portfolio/add")
@login_required
def portfolio_add():
    """Add or replace a single-lot holding (spec 14). Ingests an unknown ticker
    first (POST path — writes allowed). Adding a held ticker replaces qty/avg."""
    user = current_user()
    raw = request.form.get("symbol", "").strip()
    symbol = raw.upper()
    dest = redirect(url_for("portfolio_page"))
    if not symbol:
        return dest
    try:
        qty = float((request.form.get("qty") or "").strip())
        avg_price = float((request.form.get("avg_price") or "").strip())
    except (TypeError, ValueError):
        flash("Enter a quantity and average buy price (numbers).", "error")
        return dest
    if qty <= 0 or avg_price <= 0:
        flash("Quantity and average buy price must both be above zero.", "error")
        return dest
    with get_conn() as conn:
        known = conn.execute("SELECT 1 FROM stocks WHERE ticker=?", (symbol,)).fetchone()
    if not known:                        # ingest first, resolving free text
        meta = _ingest_stock(symbol)
        if not meta:
            resolved = fetch.search(raw)
            meta = _ingest_stock(resolved) if resolved else None
        if not meta:
            flash(_NOT_FOUND.format(raw), "error")
            return dest
        symbol = meta["ticker"]
    with get_conn() as conn:
        upsert_holding(conn, user["id"], symbol, qty, avg_price)
    _log("hold_add", symbol)
    flash(f"Saved your {symbol} holding.", "ok")
    return dest


@app.post("/portfolio/<ticker>/delete")
@login_required
def portfolio_delete(ticker):
    """Remove one ticker from the caller's portfolio only (spec 14)."""
    user = current_user()
    ticker = ticker.upper()
    with get_conn() as conn:
        remove_holding(conn, user["id"], ticker)
    _log("hold_remove", ticker)
    return redirect(url_for("portfolio_page"))


@app.get("/portfolio/<ticker>/detail")
@login_required
def portfolio_detail(ticker):
    """Depth for one holding: the same rule-based read, score radar, fair-value
    gap and headlines the deep-dive carries, cut to what fits under a portfolio
    row. Fetched on expand rather than rendered with the page — forty of these
    inline would multiply /portfolio's HTML for panels most visits never open.
    Reads only (§3), and only for a ticker the caller actually holds."""
    ticker = ticker.upper()
    user = current_user()
    ctx = _fx_ctx()
    with get_conn() as conn:
        row = conn.execute("""
            SELECT s.*, h.qty, h.avg_price,
                   n.price, n.market_cap, n.pe, n.div_yield
            FROM holdings h
            JOIN stocks s ON s.ticker = h.ticker
            LEFT JOIN snapshots n ON n.ticker = h.ticker
            WHERE h.user_id = ? AND h.ticker = ?""",
            (user["id"], ticker)).fetchone()
        if not row:
            abort(404)          # not a ticker this caller holds
        checks = [dict(c) for c in conn.execute(
            "SELECT * FROM health_checks WHERE ticker=?", (ticker,))]
        dcf_row = conn.execute("SELECT * FROM dcf WHERE ticker=?", (ticker,)).fetchone()
        news = [dict(n) for n in conn.execute(
            "SELECT * FROM news WHERE ticker=? ORDER BY published_at DESC LIMIT 5",
            (ticker,))]

    r = convert_row(dict(row), ctx["ccy"], ctx["fx"])
    factor, _ = _fx_factor(row["currency"], ctx["ccy"], ctx["fx"])
    # Fair value is per-share money stored natively; upside_pct is a ratio, so
    # it survives the currency change untouched.
    dcf = dict(dcf_row) if dcf_row else None
    if dcf and dcf.get("fair_value"):
        dcf["fair_value"] *= factor

    scores = metrics.axis_scores(checks)
    scored = any(v is not None for v in scores.values())
    # Same geometry as the /today and bento mini-radars — a 0..60 viewBox.
    snow = metrics.snowflake(scores, cx=30, cy=30, R=25) if scored else None

    # Next earnings, only when it's genuinely ahead of us.
    earnings_days = None
    if row["next_earnings"]:
        try:
            d = (date.fromisoformat(row["next_earnings"]) - date.today()).days
            earnings_days = d if 0 <= d <= 120 else None
        except (ValueError, TypeError):
            pass

    return render_template(
        "_holding_detail.html", r=r, dcf=dcf, news=news, snow=snow,
        scores=scores, axis_detail=metrics.axis_detail(checks),
        axis_names=dict(metrics.AXES), scored=scored,
        earnings_days=earnings_days,
        takeaway=metrics.takeaway(row["name"], dcf, scores) if scored or dcf else None,
        **ctx)



def _close(a, b):
    """Whether two imported numbers mean the same holding. Brokers round to two
    or three places, so an exact != would report every row as changed on a
    re-import of an unchanged book."""
    if a is None or b is None:
        return a == b
    return abs(a - b) <= max(abs(a), abs(b)) * 1e-4


_IMPORT_MAX_BYTES = 1_000_000            # ~1 MB cap on uploads (honest reject)
_IMPORT_MAX_ROWS = 500                   # sanity cap so one paste can't blow up


def _resolve_import_symbol(raw_symbol, isin=""):
    """(suggested_ticker, matched?) for a parsed import row.

    Tries, in order: a ticker we already track, an exchange suffix implied by
    the row's ISIN, then Yahoo's fuzzy search. The ISIN step matters — Indian
    brokers export bare NSE symbols, and fuzzy search resolved "BEL" (Bharat
    Electronics) to an unrelated US listing and several others to their thin
    .BO twins. An ISIN beginning INE says "listed in India", which makes
    <symbol>.NS a fact to verify rather than a guess."""
    up = (raw_symbol or "").upper().strip()
    if not up:
        return "", False
    with get_conn() as conn:
        if conn.execute("SELECT 1 FROM stocks WHERE ticker=?", (up,)).fetchone():
            return up, True

    # ISIN-implied suffixes, NSE before BSE: both list most Indian companies,
    # but Yahoo's NSE data is far more complete.
    # "IN" is the country code — INE is an equity, INF an ETF or mutual fund.
    # Matching only INE silently skipped every Indian ETF.
    if (isin or "").upper().startswith("IN") and "." not in up:
        # NSE appends a trading-series code that Yahoo doesn't use —
        # LIQUIDBEES-F, SRSLTD-BZ. Left on, the lookup fails and fuzzy search
        # takes over, which is how a holding once became the JPYBZD=X currency
        # pair. Try the symbol as given, then without the series.
        bases = [up]
        stripped = re.sub(r"-[A-Z0-9]{1,2}$", "", up)
        if stripped != up and len(stripped) > 1:
            bases.append(stripped)
        for base in bases:
            for suffix in (".NS", ".BO"):
                try:
                    if fetch.lookup(base + suffix):
                        return base + suffix, True
                except Exception:
                    pass

    try:
        cand = fetch.search(raw_symbol)
    except Exception:
        cand = None
    if cand and cand.upper() == up:      # raw was already a valid ticker
        return up, True
    return (cand.upper() if cand else up), False


@app.post("/portfolio/import")
@login_required
def portfolio_import_preview():
    """Parse a paste / CSV / broker export, resolve each symbol, and render the
    confirm screen (spec 15). NO DB writes here — the confirm POST does that."""
    dest = redirect(url_for("portfolio_page"))
    broker = (request.form.get("broker") or "generic").strip().lower()
    paste = (request.form.get("paste") or "").strip()
    upload = request.files.get("file")

    if upload and upload.filename:
        data = upload.read(_IMPORT_MAX_BYTES + 1)
        if len(data) > _IMPORT_MAX_BYTES:
            flash("That file is over 1 MB — trim it and try again.", "error")
            return dest
        kind = broker if broker in portfolio_import.BROKER_COLS else "generic"
        rows = portfolio_import.parse_rows(data, kind)
    elif paste:
        rows = portfolio_import.parse_rows(paste, "paste")
    else:
        flash("Paste some holdings or choose a file to import.", "error")
        return dest

    if not rows:
        flash("Couldn't find any holdings in that — check the format?", "error")
        return dest
    rows = rows[:_IMPORT_MAX_ROWS]

    # What's already in the book, so the confirm screen can say which rows are
    # new, which ones move, and — the bit that let four US holdings sit
    # unnoticed beside the Indian book — which holdings this file doesn't mention.
    user = current_user()
    with get_conn() as conn:
        held = {r["ticker"]: dict(r) for r in conn.execute(
            "SELECT h.ticker, h.qty, h.avg_price, s.name, s.currency "
            "FROM holdings h JOIN stocks s ON s.ticker = h.ticker "
            "WHERE h.user_id=?", (user["id"],))}

    resolved = []
    for r in rows:
        ticker, matched = _resolve_import_symbol(r["raw_symbol"], r.get("isin", ""))
        bad = not (r.get("qty") and r.get("qty") > 0
                   and r.get("avg_price") and r.get("avg_price") > 0)
        prev = held.get(ticker)
        # "same" vs "update" is compared loosely: brokers round, and re-importing
        # an unchanged book shouldn't light up every row as a change.
        if prev is None:
            change = "add"
        elif (_close(prev["qty"], r.get("qty"))
              and _close(prev["avg_price"], r.get("avg_price"))):
            change = "same"
        else:
            change = "update"
        resolved.append({"raw_symbol": r["raw_symbol"], "ticker": ticker,
                         "qty": r.get("qty"), "avg_price": r.get("avg_price"),
                         "derived_avg": r.get("derived_avg"),
                         "matched": matched, "bad": bad, "change": change,
                         "prev": prev})
    ok = sum(1 for r in resolved if r["matched"] and not r["bad"])
    seen = {r["ticker"] for r in resolved}
    missing = [v for k, v in held.items() if k not in seen]
    _log("hold_import_preview")
    return render_template("portfolio_import_confirm.html",
                           rows=resolved, ok=ok, missing=missing,
                           adds=sum(1 for r in resolved if r["change"] == "add"),
                           updates=sum(1 for r in resolved if r["change"] == "update"),
                           **_fx_ctx())


@app.post("/portfolio/import/confirm")
@login_required
def portfolio_import_confirm():
    """Write the confirmed (and possibly hand-edited) import rows into holdings.
    Ingests any unknown ticker first (POST path). Honest added/skipped counts."""
    user = current_user()
    tickers = request.form.getlist("ticker")
    qtys = request.form.getlist("qty")
    prices = request.form.getlist("avg_price")
    added = skipped = 0
    for i, raw_tk in enumerate(tickers):
        tk = (raw_tk or "").upper().strip()
        try:
            qty = float((qtys[i] if i < len(qtys) else "") or "")
            avg = float((prices[i] if i < len(prices) else "") or "")
        except (TypeError, ValueError):
            skipped += 1
            continue
        if not tk or qty <= 0 or avg <= 0:
            skipped += 1
            continue
        with get_conn() as conn:
            known = conn.execute("SELECT 1 FROM stocks WHERE ticker=?", (tk,)).fetchone()
        # Register unknown tickers CHEAPLY. _ingest_stock() also pulls
        # fundamentals, full price history and a logo — seconds each, so a
        # 40-line broker export blew past gunicorn's 120s timeout and the save
        # silently died mid-way. A holding only needs the stock to exist; the
        # nightly refresh already covers held-but-unwatched tickers and fills
        # in the rest by morning.
        if not known and not _register_stock_minimal(tk):
            skipped += 1
            continue
        with get_conn() as conn:
            upsert_holding(conn, user["id"], tk, qty, avg)
        added += 1
    # Holdings the file didn't mention, ticked on the confirm screen. Opt-in:
    # a partial export (one account of several) must never silently empty the
    # rest of the book, so nothing is dropped unless it was ticked.
    dropped = 0
    for tk in {(t or "").upper().strip() for t in request.form.getlist("drop")}:
        if not tk:
            continue
        with get_conn() as conn:
            remove_holding(conn, user["id"], tk)
        dropped += 1

    _log("hold_import")
    if added or dropped:
        bits = []
        if added:
            bits.append(f"Saved {added} holding{'s' if added != 1 else ''}")
        if dropped:
            bits.append(f"removed {dropped} no longer in the file")
        if skipped:
            bits.append(f"{skipped} skipped")
        flash(", ".join(bits) + ".", "ok")
    else:
        flash("Nothing imported — every row was missing a ticker or numbers.", "error")
    return redirect(url_for("portfolio_page"))


@app.post("/refresh")
def refresh():
    # List pages refresh PRICES, fast: snapshot_many is threaded (~seconds for
    # dozens of tickers), then re-rank. Deep data (checks/DCF/news/EDGAR) is
    # heavy — minutes for a full list — changes ~quarterly, and has its own
    # nightly cron + the per-stock ↻ on the deep dive. Keeping it out of the
    # list-page button is what makes that button feel instant.
    with get_conn() as conn:
        symbols = [r["ticker"] for r in conn.execute("SELECT ticker FROM watchlist")]
        peers = [p for p in refresh_job.peer_symbols(symbols)
                 if refresh_job.ensure_stock(conn, p)]
    snaps = fetch.snapshot_many(symbols + peers)
    with get_conn() as conn:
        for snap in snaps:
            save_snapshot(conn, snap)
        try:  # re-rank /today with the fresh prices; digest stays nightly (cron)
            refresh_job.run_screener(conn)
        except Exception:
            pass
    if symbols and not snaps:
        flash("Yahoo isn't answering right now — showing your last saved prices.", "error")
    elif snaps:
        flash(f"Refreshed the latest prices for {len(snaps)} stocks.", "ok")
    # Return to whichever page fired the refresh (watchlist / today). Only
    # same-site relative paths — never an off-site redirect.
    nxt = request.form.get("next", "")
    if nxt.startswith("/") and not nxt.startswith("//"):
        return redirect(nxt)
    return redirect(url_for("watchlist_page"))


@app.post("/strategies/refresh")
def refresh_strategies():
    """Pull the latest prices for the stocks shown on /strategies (the current
    market's rule-based picks) — fast, snapshot-only like the other list pages.
    The monthly *membership* re-sweeps every 30 days by design (it measures
    ~100 tickers with 5y history — far too slow for a click)."""
    market = "IN" if request.args.get("market") == "IN" else "US"
    with get_conn() as conn:
        tickers = [r["ticker"] for r in conn.execute(
            "SELECT DISTINCT ticker FROM strategy_picks WHERE market=?", (market,))]
        tickers = [t for t in tickers if refresh_job.ensure_stock(conn, t)]
    snaps = fetch.snapshot_many(tickers) if tickers else []
    with get_conn() as conn:
        for snap in snaps:
            save_snapshot(conn, snap)
    if tickers and not snaps:
        flash("Yahoo isn't answering right now — showing the last saved data.", "error")
    elif snaps:
        flash(f"Refreshed the latest prices for {len(snaps)} stocks on this page.", "ok")
    return redirect(url_for("strategies_page", market=market))


@app.post("/stock/<ticker>/refresh")
def refresh_stock(ticker):
    """Refresh just this ticker — re-fetch its snapshot + deep data on demand,
    then back to the deep dive. The one user-triggered write on this page (§3)."""
    ticker = ticker.upper()
    with get_conn() as conn:
        if not conn.execute("SELECT 1 FROM stocks WHERE ticker=?", (ticker,)).fetchone():
            abort(404)
    snap = fetch.snapshot(ticker)
    with get_conn() as conn:
        if snap:
            save_snapshot(conn, snap)
        try:
            refresh_job.save_deep(conn, ticker)     # checks / DCF / news / history
        except Exception:
            pass
    if not snap:
        flash("Yahoo isn't answering right now — showing the last saved data.", "error")
    else:
        flash(f"Refreshed {ticker}.", "ok")
    return redirect(url_for("stock", ticker=ticker))


@app.route("/team")
def team():
    """Meet Our Team (§4-style static page). No DB — content lives in the template."""
    _log("view")
    return render_template("team.html")


@app.route("/terms")
def terms():
    """Terms of Use. Static, like /privacy, and not logged for the same reason."""
    return render_template("terms.html", version=TERMS_VERSION)


@app.route("/privacy")
def privacy():
    """What we collect and why, in plain English. Static — content lives in the
    template. Deliberately NOT logged: someone reading the privacy page
    shouldn't have that visit recorded to make the point."""
    return render_template("privacy.html",
                           opted_out=request.cookies.get("ir_dnt") == "1",
                           retention_days=EVENT_RETENTION_DAYS)


@app.post("/privacy/tracking")
def privacy_tracking():
    """Turn analytics off (or back on) for this browser. A POST because it
    changes stored state; the cookie is the whole mechanism, so it works for
    guests and signed-in visitors alike and needs no account."""
    off = request.form.get("off") == "1"
    resp = redirect(url_for("privacy"))
    if off:
        resp.set_cookie("ir_dnt", "1", max_age=5 * 365 * 24 * 3600, samesite="Lax")
        flash("Analytics off — this browser's visits are no longer recorded.", "ok")
    else:
        resp.delete_cookie("ir_dnt")
        flash("Analytics back on. Thanks — it's what tells me what's worth building.", "ok")
    return resp


@app.route("/strategies")
def strategies_page():
    """Models & Strategies — a hand-curated field guide (strategies.py) on how
    the leading playbooks behaved recently, US vs India. Editorial content, not
    screener output; every stock chip drops into the normal deep-dive flow.
    Market comes from ?market= (the on-page toggle) else the ir_market cookie."""
    market = request.args.get("market") or request.cookies.get("ir_market") or "US"
    market = "IN" if market == "IN" else "US"
    with get_conn() as conn:
        known = {r["ticker"] for r in conn.execute("SELECT ticker FROM stocks")}
        # Otto's current matches — the latest monthly rule-based batch
        # (strategy_screen.py). {(strategy, market): [row…]}; empty until the
        # first sweep runs, and the template then keeps the hand-picked lists.
        picks, picks_date = {}, None
        for r in conn.execute(
                "SELECT batch_date, strategy, market, rank, ticker, name, why "
                "FROM strategy_picks WHERE market=? ORDER BY strategy, rank", (market,)):
            picks_date = r["batch_date"]
            picks.setdefault(r["strategy"], []).append(dict(r))
    # Founder portraits are optional uploads (static/founders/<img>.png) — the
    # template falls back to a monogram medallion for any that are missing.
    founders_dir = os.path.join(app.static_folder, "founders")
    portraits = set(os.listdir(founders_dir)) if os.path.isdir(founders_dir) else set()
    _log("view")
    return render_template(
        "strategies.html", market=market, known=known, portraits=portraits,
        picks=picks, picks_date=picks_date, methods=strategy_screen.METHODS,
        strategies=strategies_content.STRATEGIES, frameworks=strategies_content.FRAMEWORKS,
        icons=strategies_content.ICONS, bottom_line=strategies_content.BOTTOM_LINE[market])


@app.post("/strategies/ask")
def ask_strategies():
    """Ask-Otto for the strategies page — same degrade-friendly shape as the
    per-stock route, grounded in the page's own editorial content."""
    question = (request.form.get("question") or "").strip()[:500]
    if not question:
        return jsonify(error="Ask Otto about a strategy first."), 400
    market = "IN" if request.args.get("market") == "IN" else "US"
    _log("ask")
    with get_conn() as conn:
        pick_rows = [dict(r) for r in conn.execute(
            "SELECT strategy, rank, ticker, name, why FROM strategy_picks "
            "WHERE market=? ORDER BY strategy, rank", (market,))]
    try:
        answer = digest.ask(strategies_content.ask_context(market, pick_rows), question)
        return jsonify(answer=answer)
    except Exception:
        return jsonify(answer="Otto can't reach his brain right now — the free AI "
                       "service is unset or busy. The strategy notes on this page "
                       "still tell the story. (Not investment advice.)"), 200


@app.route("/admin")
def admin():
    """Secret-gated activity log (Phase 6c). Visit /admin?key=<ADMIN_KEY>.
    Honest limits: pre-accounts there's no verified identity — `visitor` is an
    anonymous cookie UUID, and name/market are self-reported. Disabled entirely
    (404) unless ADMIN_KEY is set in .env, and the key never appears in a link
    on the site, so it stays out of logs/history unless you type it."""
    key = _require_admin()
    with get_conn() as conn:
        # geo_cache covers every IP ever seen, so joining it back onto the log
        # gives historical rows a location too — no backfill of `events` needed.
        events = [dict(r) for r in conn.execute(
            "SELECT e.*, u.email AS account, "
            "       g.city, g.country, g.country_code, g.is_bot, g.bot_reason "
            "FROM events e "
            "LEFT JOIN users u ON u.id = e.user_id "
            "LEFT JOIN geo_cache g ON g.ip = e.ip "
            "ORDER BY e.id DESC LIMIT 500")]
        total = conn.execute("SELECT COUNT(*) c FROM events").fetchone()["c"]
        visitors = conn.execute(
            "SELECT COUNT(DISTINCT visitor) c FROM events").fetchone()["c"]
        top = [dict(r) for r in conn.execute(
            "SELECT ticker, COUNT(*) n FROM events "
            "WHERE ticker IS NOT NULL AND ticker != '' "
            "GROUP BY ticker ORDER BY n DESC LIMIT 10")]
        failures = recent_login_failures(conn)
    # UTC timestamps → the server's local clock for readability.
    for e in events + failures:
        try:
            e["ts_local"] = (datetime.fromisoformat(e["ts"])
                             .astimezone().strftime("%-d %b %H:%M"))
        except Exception:
            e["ts_local"] = e["ts"]
    return render_template("admin.html", events=events, total=total,
                           visitors=visitors, top=top, key=key,
                           failures=failures, login_window=LOGIN_WINDOW_MIN,
                           max_email=LOGIN_MAX_PER_EMAIL, max_ip=LOGIN_MAX_PER_IP)


@app.route("/admin/analytics")
def admin_analytics():
    """Visitor analytics dashboard (same ADMIN_KEY gate as /admin, 404 otherwise).
    Reads only the nightly-built caches (geo_cache, sessions) — no request-time
    geolocation or session math. `bots=1` includes crawler/datacenter traffic;
    the default is humans-only. `s=<id>` drills into one visit's journey."""
    key = _require_admin()
    include_bots = request.args.get("bots") == "1"
    win, raw_from, raw_to, period = _analytics_window()
    printing = request.args.get("print") == "1"
    sid = request.args.get("s")
    with get_conn() as conn:
        built = conn.execute("SELECT COUNT(*) c FROM sessions").fetchone()["c"]
        kpis = analytics.overview(conn, include_bots, win)
        steps_of = geo = pages = funnel = sessions = journey_meta = accounts = None
        chart = ""
        if sid:
            journey_meta, steps_of = analytics.session_journey(conn, sid)
        else:
            funnel = analytics.funnel(conn, include_bots, win)
            accounts = analytics.accounts(conn)
            sessions = analytics.recent_sessions(conn, include_bots, win, limit=120)
            geo = analytics.geo_breakdown(conn, include_bots, win, by="city", limit=30)
            pages = analytics.top_pages(conn, include_bots, win, limit=15)
            chart = analytics.traffic_chart(
                analytics.daily_series(conn, include_bots, win))

    def _local(ts):
        try:
            return datetime.fromisoformat(ts).astimezone().strftime("%-d %b %H:%M")
        except Exception:
            return ts
    for s in (sessions or []):
        s["start_local"] = _local(s["started_at"])
    for a in (accounts or []):
        a["created_local"] = _local(a["created_at"])
        a["last_local"] = _local(a["last_seen"]) if a["last_seen"] else None
    for st in (steps_of or []):
        st["ts_local"] = _local(st["ts"])
    return render_template(
        "analytics.html", key=key, include_bots=include_bots, built=built,
        kpis=kpis, funnel=funnel, sessions=sessions, geo=geo, pages=pages,
        accounts=accounts,
        journey_meta=journey_meta, steps=steps_of,
        period=period, periods=analytics.PERIODS, win=win,
        dt_from=raw_from, dt_to=raw_to, chart=chart,
        printing=printing)


@app.route("/admin/analytics/export.<fmt>")
def admin_analytics_export(fmt):
    """Download the current view as .xlsx (multi-sheet) or .csv. Honours the
    same window + bot filter as the page, so the file matches what you're
    looking at. PDF isn't served here — the dashboard's Print button renders
    the page itself through the browser, which keeps the charts and needs no
    system PDF libraries on the VM."""
    _require_admin()
    if fmt not in ("xlsx", "csv"):
        abort(404)
    include_bots = request.args.get("bots") == "1"
    win, _f, _t, _p = _analytics_window()
    with get_conn() as conn:
        tables = analytics.export_tables(conn, include_bots, win)
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    if fmt == "xlsx":
        body = analytics.to_xlsx(tables)
        mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    else:
        body = analytics.to_csv(tables)
        mime = "text/csv; charset=utf-8"
    resp = make_response(body)
    resp.headers["Content-Type"] = mime
    resp.headers["Content-Disposition"] = \
        f'attachment; filename="investright-analytics-{stamp}.{fmt}"'
    return resp


@app.route("/today")
def today():
    """The Finimize layer (§4 "Today") — screener ranking + nightly AI digest.
    Reads DB only: cron computed everything here overnight (§3, §8.0)."""
    # Filter the screen to the visitor's chosen market (Phase 7). Market is a
    # per-browser preference mirrored into the ir_market cookie; India tickers
    # carry a .NS/.BO suffix. Ranks are renumbered after filtering so the top of
    # the shown list still gets the #1 hero treatment. A ?market= querystring
    # (the visible US/India/Both toggle) wins over the cookie and persists it,
    # same pattern as /strategies and the scope toggle below — plain links, no JS.
    market = (request.args.get("market") or request.cookies.get("ir_market") or "BOTH").upper()
    if market not in ("US", "IN", "BOTH"):
        market = "BOTH"

    # Scope: the whole tracked universe, or only this account's watchlist. The
    # querystring wins over the cookie so the toggle is a plain link (no JS),
    # and a logged-out visitor always collapses back to "all" — ?scope=mine
    # means nothing without an account to own the list.
    user = current_user()
    scope = (request.args.get("scope")
             or request.cookies.get("ir_today_scope") or "all").lower()
    if scope != "mine" or not user:
        scope = "all"

    def _in_market(tk):
        india = tk.endswith(".NS") or tk.endswith(".BO")
        return True if market == "BOTH" else (india if market == "IN" else not india)

    with get_conn() as conn:
        rows = [dict(r) for r in conn.execute("""
            SELECT sc.*, s.name, s.currency, s.exchange, n.price, n.change_pct
            FROM screener sc
            JOIN stocks s ON s.ticker = sc.ticker
            LEFT JOIN snapshots n ON n.ticker = sc.ticker
            ORDER BY sc.rank""")]
        # Membership comes from user_watchlist, not screener.is_watchlist — that
        # column tracks the *global* union and only refreshes overnight, so a
        # ticker starred today would otherwise miss its own screen.
        mine = {r["ticker"] for r in conn.execute(
            "SELECT ticker FROM user_watchlist WHERE user_id=?", (user["id"],))} \
            if user else set()

        picks = [p for p in rows if _in_market(p["ticker"])]
        if scope == "mine":
            picks = [p for p in picks if p["ticker"] in mine]
        for i, p in enumerate(picks, 1):
            p["rank"] = i
        for p in picks:
            # `screener.is_watchlist` is the *global* union — it says the ticker is
            # tracked by someone, not by you. The ★ means yours.
            p["mine"] = p["ticker"] in mine
            p["reasons"] = json.loads(p["reasons_json"] or "[]")
            p["components"] = json.loads(p["components_json"] or "{}")
            checks = [{"axis": c["axis"],
                       "passed": None if c["passed"] is None else bool(c["passed"])}
                      for c in conn.execute(
                          "SELECT axis, passed FROM health_checks WHERE ticker=?",
                          (p["ticker"],))]
            scores = metrics.axis_scores(checks) if checks else None
            p["snowflake"] = (metrics.snowflake(scores, cx=30, cy=30, R=25)
                              if scores else None)
        # ?note=YYYY-MM-DD browses a specific past night; garbage/unknown falls
        # back to the latest. read-only — no writes on this GET.
        want = request.args.get("note")
        drow = None
        if want:
            drow = conn.execute("SELECT * FROM digest WHERE digest_date=?",
                                (want,)).fetchone()
        if drow is None:
            drow = conn.execute(
                "SELECT * FROM digest ORDER BY digest_date DESC LIMIT 1").fetchone()
        older = newer = None
        if drow:
            older = conn.execute(
                "SELECT digest_date FROM digest WHERE digest_date < ? "
                "ORDER BY digest_date DESC LIMIT 1", (drow["digest_date"],)).fetchone()
            newer = conn.execute(
                "SELECT digest_date FROM digest WHERE digest_date > ? "
                "ORDER BY digest_date ASC LIMIT 1", (drow["digest_date"],)).fetchone()

        # Earnings ahead (spec 13): tracked stocks reporting in the next 14 days.
        today_iso = date.today().isoformat()
        horizon_iso = (date.today() + timedelta(days=14)).isoformat()
        earnings_ahead = []
        for r in conn.execute(
                "SELECT ticker, name, next_earnings FROM stocks "
                "WHERE exchange != 'INDEX' AND next_earnings IS NOT NULL "
                "AND next_earnings >= ? AND next_earnings <= ? "
                "ORDER BY next_earnings, ticker", (today_iso, horizon_iso)):
            ed = date.fromisoformat(r["next_earnings"])
            earnings_ahead.append({
                "ticker": r["ticker"], "name": r["name"],
                "days": (ed - date.today()).days,
                "date_label": ed.strftime("%b %-d")})

    dig = dict(drow) if drow else None
    older = older["digest_date"] if older else None
    newer = newer["digest_date"] if newer else None
    if dig:
        d = date.fromisoformat(dig["digest_date"])
        dig["date_label"] = d.strftime("%-d %b")
        # cron writes at night, so "yesterday" is current; older means the API
        # has been failing and we're showing last-good (§8.0) — say so.
        dig["stale"] = (date.today() - d).days > 1

    # From the unfiltered rows: when a filter empties the list, the screener
    # still ran, and saying so beats implying the cron never fired.
    as_of = None
    if rows and rows[0]["computed_at"]:
        as_of = (datetime.fromisoformat(rows[0]["computed_at"])
                 .astimezone().strftime("%-d %b, %-I:%M %p"))

    top_score = picks[0]["score"] if picks else None
    mood = ("sleepy" if not picks
            else "happy" if top_score >= 55 else "neutral")
    # Otto's read for the chosen market — deterministic from the filtered picks,
    # so it changes with the US/India/Both toggle (the AI digest below covers
    # the whole screen and is dated).
    market_read = metrics.today_market_read(picks, market)
    # /today was the one main page never logging a view, so analytics
    # under-counted one of the busiest routes on the site.
    _log("view")
    resp = make_response(render_template(
        "today.html", picks=picks, digest=dig, as_of=as_of, mood=mood,
        earnings_ahead=earnings_ahead,
        market_read=market_read, note_older=older, note_newer=newer,
        takeaway=metrics.today_takeaway(picks), market=market,
        date_label=date.today().strftime("%A, %-d %B"),
        weights=metrics.SCREEN_WEIGHTS, upside_cap=metrics.UPSIDE_CAP,
        scope=scope, mine_count=len(mine), screened=len(rows)))
    if request.args.get("scope"):
        resp.set_cookie("ir_today_scope", scope, max_age=60 * 60 * 24 * 365,
                        samesite="Lax")
    if request.args.get("market"):        # toggle persists like the gear's market
        resp.set_cookie("ir_market", market, max_age=60 * 60 * 24 * 365,
                        samesite="Lax")
    return resp


def _float_arg(name):
    """A percent querystring value (e.g. ?growth=8) → fraction 0.08, or None."""
    raw = request.args.get(name)
    if raw in (None, ""):
        return None
    try:
        return float(raw) / 100
    except ValueError:
        return None


@app.route("/stock/<ticker>")
def stock(ticker):
    """Deep-dive — reads DB only (§8.1). Yahoo can be down and this still renders."""
    ticker = ticker.upper()
    user = current_user()
    with get_conn() as conn:
        s = conn.execute("SELECT * FROM stocks WHERE ticker=?", (ticker,)).fetchone()
        if not s or s["exchange"] == "INDEX":       # indices are benchmark data, not deep-dives
            abort(404)
        snap = conn.execute("SELECT * FROM snapshots WHERE ticker=?", (ticker,)).fetchone()
        funds = [dict(r) for r in conn.execute(
            "SELECT * FROM fundamentals WHERE ticker=? ORDER BY fiscal_year", (ticker,))]
        checks = [dict(r) for r in conn.execute(
            "SELECT * FROM health_checks WHERE ticker=?", (ticker,))]
        dcf_row = conn.execute("SELECT * FROM dcf WHERE ticker=?", (ticker,)).fetchone()
        news = [dict(r) for r in conn.execute(
            "SELECT * FROM news WHERE ticker=? ORDER BY published_at DESC LIMIT 8", (ticker,))]
        note = get_user_note(conn, user["id"], ticker) if user else None
        on_watch = bool(user) and conn.execute(
            "SELECT 1 FROM user_watchlist WHERE user_id=? AND ticker=?",
            (user["id"], ticker)).fetchone() is not None
        alerts = [dict(r) for r in conn.execute(
            "SELECT * FROM user_alerts WHERE user_id=? AND ticker=? "
            "ORDER BY triggered_at IS NOT NULL, id", (user["id"], ticker))] if user else []

        cand = _peer_candidates(conn, ticker, s["industry"])
        peers = []
        for p, src, added_by in cand:
            prow = conn.execute(
                "SELECT s.ticker, s.name, s.currency, n.price, n.change_pct "
                "FROM stocks s LEFT JOIN snapshots n ON n.ticker = s.ticker "
                "WHERE s.ticker=?", (p,)).fetchone()
            if not prow:
                peers.append({"ticker": p, "missing": True, "src": src, "added_by": added_by})
                continue
            pchecks = [{"axis": r["axis"],
                        "passed": None if r["passed"] is None else bool(r["passed"])}
                       for r in conn.execute(
                           "SELECT axis, passed FROM health_checks WHERE ticker=?", (p,))]
            pscores = metrics.axis_scores(pchecks) if pchecks else None
            peers.append({**dict(prow), "missing": False, "src": src, "added_by": added_by,
                          "snowflake": metrics.snowflake(pscores, cx=30, cy=30, R=25)
                          if pscores else None})

        insiders = [dict(r) for r in conn.execute(
            "SELECT * FROM insider_tx WHERE ticker=? ORDER BY filed_at DESC LIMIT 10",
            (ticker,))]

        # Event snapshot (lead widget): saved forward consensus for this stock
        # and its first few peers, plus the cron's read of the latest event.
        snapshot_raw = event_snapshot.load(conn, ticker, [p for p, _, _ in cand])

        # Trend widget: saved daily closes, windowed by ?range= (1D is a live
        # JSON fetch client-side — see /stock/<t>/spark.json).
        hist = conn.execute(
            "SELECT d, close FROM price_history WHERE ticker=? ORDER BY d",
            (ticker,)).fetchall()

        # Income breakdowns (every saved period) for the Revenue & Expenses
        # widget — annual years + recent quarters, newest first.
        flow_rows = [dict(r) for r in conn.execute(
            "SELECT * FROM income_flow WHERE ticker=? ORDER BY end_date DESC",
            (ticker,))]

        # Leadership grid (Yahoo officers + nightly Wikidata enrichment).
        execs = [dict(r) for r in conn.execute(
            "SELECT * FROM executives WHERE ticker=? ORDER BY rank", (ticker,))]

        # Sentiment widget: this site's own reader signals.
        watchers = conn.execute(
            "SELECT COUNT(*) c FROM user_watchlist WHERE ticker=?",
            (ticker,)).fetchone()["c"]
        views30 = conn.execute(
            "SELECT COUNT(*) c FROM events WHERE ticker=? AND "
            "action IN ('view','analyze','ask') AND ts >= datetime('now','-30 days')",
            (ticker,)).fetchone()["c"]

    # First view of a brand-new / peer-added stock: rather than telling the
    # visitor to come back after the nightly refresh, pull what's missing live
    # and render it now. In-memory only — GET routes never write the DB; the
    # ingest / cron paths persist these on their next pass.
    if not snap:
        snap = fetch.snapshot(ticker)
    # Native price (before the display-ccy conversion below) — alerts are set in
    # the stock's native currency, so the widget's placeholder must be native.
    native_price = snap["price"] if snap else None
    if not hist:
        hist = [{"d": d, "close": c}
                for d, c in fetch.price_history_resilient(ticker, "max")]

    # SQLite stores passed as 1/0/NULL → back to bool/None for the template.
    for c in checks:
        c["passed"] = None if c["passed"] is None else bool(c["passed"])

    # --- Display currency (gear $/₹ toggle) -------------------------------
    # Re-express EVERY money figure on the page in the reader's chosen currency,
    # from the stock's native reporting currency. Ratios / % / share counts are
    # left alone. Done at the source (snap, funds, price, peers, insiders, trend)
    # so the charts/DCF/projection built below inherit it automatically; the
    # trend.json / spark.json endpoints apply the same factor for range tabs.
    display_ccy = request.args.get("ccy") or request.cookies.get("ccy") or "USD"
    if display_ccy not in ("USD", "INR"):
        display_ccy = "USD"
    rate, _ = get_usdinr()
    factor, ccy = _fx_factor(s["currency"], display_ccy, rate)
    snap = dict(snap) if snap else None
    if snap:
        for k in _SNAP_MONEY:
            if snap.get(k) is not None:
                snap[k] *= factor
    for f in funds:
        for k in _FUND_MONEY:
            if f.get(k) is not None:
                f[k] *= factor
    hist = [(r["d"], r["close"] * factor) for r in hist]   # trend closes → display ccy
    for p in peers:                                        # each peer may be a different native ccy
        if not p.get("missing") and p.get("price") is not None:
            pf, pccy = _fx_factor(p.get("currency"), display_ccy, rate)
            p["price"] *= pf
            p["currency"] = pccy
    ins_factor, _ = _fx_factor("USD", display_ccy, rate)   # EDGAR insider values are USD
    for i in insiders:
        if i.get("value") is not None:
            i["value"] *= ins_factor
    for fr in flow_rows:                                   # income breakdowns → display ccy
        for k in ("revenue", "cost_of_rev", "gross_profit", "rd", "sga",
                  "operating_inc", "net_income", "tax"):
            if fr.get(k) is not None:
                fr[k] *= factor
    for e in execs:                                        # exec pay → display ccy
        if e.get("pay") is not None:
            e["pay"] *= factor
        e["initials"] = metrics.initials(e["name"])

    # Fair value: cron's stored row, unless the reader overrode assumptions in the URL.
    g, d, tg = _float_arg("growth"), _float_arg("discount"), _float_arg("terminal")
    overridden = any(x is not None for x in (g, d, tg))
    dcf = dict(dcf_row) if dcf_row else None
    dcf_is_native = dcf is not None      # stored cron row is in the native currency
    price = snap["price"] if snap else None
    if funds and (overridden or dcf is None):
        shares = next((f["shares"] for f in reversed(funds) if f.get("shares")), None)
        base = dcf or {}
        recomputed = metrics.compute_dcf(
            funds, price, shares,
            growth=g if g is not None else (base.get("growth_used")),
            discount=d if d is not None else (base.get("discount_rate")),
            terminal=tg if tg is not None else (base.get("terminal_growth")))
        if recomputed:
            dcf = recomputed
            dcf_is_native = False        # built from already-converted funds + price
    # A stored DCF is per-share money in the native currency → scale to display.
    # upside_pct is a ratio (fair/price), so it's currency-invariant either way.
    if dcf and dcf_is_native and factor != 1.0:
        dcf["fair_value"] *= factor
    if dcf and dcf.get("assumptions_json") and "basis" not in dcf:
        dcf["basis"] = json.loads(dcf["assumptions_json"]).get("basis")

    scores = metrics.axis_scores(checks)
    snowflake = metrics.snowflake(scores)
    overall = metrics.overall_score(scores)
    charts = metrics.performance_charts(funds)
    # Revenue & Expenses widget: pick the period (?flow=FY2025 / ?flow=2026Q1;
    # default = latest annual), find the comparable one year earlier for Y/Y.
    flow_map = {r["period"]: r for r in flow_rows}
    annual_periods = [r["period"] for r in flow_rows if r["ptype"] == "A"]
    quarter_periods = [r["period"] for r in flow_rows if r["ptype"] == "Q"]
    cur_flow = flow_map.get(request.args.get("flow"))
    if cur_flow is None and flow_rows:
        cur_flow = (flow_map[annual_periods[0]] if annual_periods
                    else flow_rows[0])
    prior_flow = None
    if cur_flow:
        try:
            end = date.fromisoformat(cur_flow["end_date"])
            best = None
            for r in flow_rows:
                if r["ptype"] != cur_flow["ptype"] or r["period"] == cur_flow["period"]:
                    continue
                off = abs((end - date.fromisoformat(r["end_date"])).days - 365)
                if off <= 60 and (best is None or off < best[0]):
                    best = (off, r)
            prior_flow = best[1] if best else None
        except (ValueError, TypeError):
            pass
    income = metrics.income_flow_view(cur_flow, prior_flow)
    income_sankey = metrics.income_sankey(income)
    # Data view is a multi-period matrix (one column per period of the current
    # cadence), so it doesn't need the single-period dropdown. Built only when
    # the reader is on Data, to keep the common Chart path lean.
    flow_matrix = None
    # Chart | Data are exclusive views (SWS-style) — ?flowview=data shows the
    # table, default shows the Sankey. No sankey geometry ⇒ table regardless.
    flow_view = "data" if (request.args.get("flowview") == "data"
                           or not income_sankey) else "chart"
    if flow_view == "data" and cur_flow:
        same_cadence = [r for r in flow_rows if r["ptype"] == cur_flow["ptype"]]
        flow_matrix = metrics.income_flow_matrix(same_cadence)
    fund_source = funds[-1]["source"] if funds else None
    axis_detail = metrics.axis_detail(checks)
    checks_by_axis = {key: [c for c in checks if c["axis"] == key]
                      for key, _ in metrics.AXES}
    # Top 6 for the collapsed view: surface failures first, then passes (§4.4).
    applicable = [c for c in checks if c["passed"] is not None]
    top6 = sorted(applicable, key=lambda c: 0 if c["passed"] is False else 1)[:6]

    as_of = None
    if snap and snap["fetched_at"]:
        as_of = datetime.fromisoformat(snap["fetched_at"]).astimezone().strftime("%-d %b, %-I:%M %p")

    # Trend window (trading days ≈ 21/month). "max" = every close we have.
    rng = request.args.get("range", "1y")
    spans = {"1m": 21, "6m": 126, "1y": 252, "5y": 1260, "max": None}
    if rng not in spans:
        rng = "1y"
    sel = hist if spans[rng] is None else hist[-spans[rng]:]   # hist already (date, close-in-display-ccy) tuples
    # Benchmark overlay (spec 07): S&P 500 for US, NIFTY 50 for India. Raw index
    # closes over the same window — trend_chart normalises them to %, so no
    # currency conversion needed. Missing history ⇒ no overlay, page unchanged.
    bench_sym = "^NSEI" if ticker.endswith((".NS", ".BO")) else "^GSPC"
    bench_name = "NIFTY 50" if bench_sym == "^NSEI" else "S&P 500"
    bench_rows = []
    if sel:
        with get_conn() as conn:
            bench_rows = [(r["d"], r["close"]) for r in conn.execute(
                "SELECT d, close FROM price_history WHERE ticker=? AND d >= ? ORDER BY d",
                (bench_sym, str(sel[0][0])[:10]))]
    trend = metrics.trend_chart(list(sel), bench=bench_rows or None)
    rng_label = {"1m": "the last month", "6m": "six months", "1y": "one year",
                 "5y": "five years", "max": "all saved history"}[rng]

    # Sentiment: Yahoo's analyst consensus (nightly snapshot) + our readers.
    sd = dict(snap) if snap else {}
    senti = {
        "rec_key": (sd.get("rec_key") or "").replace("_", " "),
        "rec_mean": sd.get("rec_mean"),
        "analyst_n": sd.get("analyst_n"),
        "target_mean": sd.get("target_mean"),
        "target_pct": (round(100 * (sd["target_mean"] / price - 1), 1)
                       if sd.get("target_mean") and price else None),
        "gauge_pct": (round(100 * (sd["rec_mean"] - 1) / 4, 1)
                      if sd.get("rec_mean") else None),
        "watchers": watchers, "views30": views30,
    }

    # Next-earnings chip (spec 13): only a future date within 60 days.
    earnings_days = None
    if s["next_earnings"]:
        try:
            delta = (date.fromisoformat(s["next_earnings"]) - date.today()).days
            if 0 <= delta <= 60:
                earnings_days = delta
        except ValueError:
            pass

    # Otto's verdict (long-scroll fix): the page's payoff compressed to ≤6
    # anchored one-liners, computed from the same card data rendered below.
    projection = metrics.future_projection(funds)
    dividend = metrics.dividend_card(funds, snap["div_yield"] if snap else None)
    ins_buys = sum(1 for i in insiders if i["action"] == "buy")
    ins_sells = sum(1 for i in insiders if i["action"] == "sell")
    is_us = "." not in ticker
    verdict = metrics.verdict_lines(
        dcf, axis_detail, senti=senti, projection=projection, dividend=dividend,
        div_yield=snap["div_yield"] if snap else None,
        is_us=is_us, ins_buys=ins_buys, ins_sells=ins_sells) if applicable else []
    # A compact radar for the bento "at a glance" tile (same geometry as the
    # /today mini-snowflakes: cx/cy=30, R=25 → a 0..60 viewBox).
    bento_snow = (metrics.snowflake(scores, cx=30, cy=30, R=25)
                  if scores and any(v is not None for v in scores.values()) else None)

    # Event snapshot (lead widget) — built on the SAME dcf dict the Fair value
    # card renders, so its Base scenario is that card's number by construction
    # (stored row, on-the-fly recompute, or the reader's ?growth= overrides).
    # Derived from saved rows; nothing is written on this GET (§3).
    try:
        event_card = event_snapshot.view(
            ticker, snapshot_raw, snap, s["next_earnings"], dcf, factor, ccy,
            selected=request.args.get("event"))
        if event_card:                   # chips are plain links; keep ?ccy= etc.
            keep = {k: v for k, v in request.args.items() if k != "event"}
            for e in event_card["events"]:
                e["href"] = url_for("stock", ticker=ticker, **keep,
                                    **({} if e["latest"] else {"event": e["kind"]})
                                    ) + "#snapshot"
    except Exception:
        event_card = None                # a lead widget must never 500 the page

    _log("view", ticker)
    return render_template(
        "stock.html", s=dict(s), snap=dict(snap) if snap else None,
        event_card=event_card,
        earnings_days=earnings_days, bento_snow=bento_snow,
        logo=logos.find(ticker),
        ccy=ccy, native_ccy=s["currency"], dcf=dcf, price=price, overridden=overridden,
        checks_by_axis=checks_by_axis, axis_names=dict(metrics.AXES),
        axis_detail=axis_detail, top6=top6, applicable_n=len(applicable),
        scores=scores, snowflake=snowflake, overall=overall,
        mood=metrics.mood_for(overall),
        takeaway=metrics.takeaway(s["name"], dcf, scores, senti),
        charts=charts, fund_source=fund_source, market_growth_pct=round(metrics.MARKET_GROWTH * 100),
        income=income, income_sankey=income_sankey, flow_view=flow_view,
        flow_matrix=flow_matrix,
        flow_annual=annual_periods, flow_quarters=quarter_periods,
        flow_current=cur_flow["period"] if cur_flow else None,
        exec_tiers=metrics.exec_tiers(execs),
        projection=projection, dividend=dividend,
        peers=peers, insiders=insiders,
        ins_buys=ins_buys, ins_sells=ins_sells,
        is_us=is_us, verdict=verdict,
        trend=trend, rng=rng, rng_label=rng_label, bench_name=bench_name, senti=senti,
        news=news, note=dict(note) if note else None, on_watch=on_watch,
        alerts=alerts, mailer_enabled=mailer.enabled(), native_price=native_price,
        as_of=as_of)


@app.route("/stock/<ticker>/spark.json")
def spark_json(ticker):
    """Live intraday closes for the 1D trend tab. The one live fetch on the
    deep-dive — read-only (no DB write on a GET, §3), and any failure returns
    a friendly error instead of a 500."""
    ticker = ticker.upper()
    with get_conn() as conn:
        s = conn.execute("SELECT currency FROM stocks WHERE ticker=?", (ticker,)).fetchone()
        if not s:
            abort(404)
    points = fetch.intraday(ticker)
    if len(points) < 2:
        return jsonify(error="No intraday prices right now — the market may be closed.")
    # Convert to the display currency so the 1D tab reads out the same units as
    # the rest of the page (matches the main route + trend.json).
    ccy = request.args.get("ccy") or request.cookies.get("ccy") or "USD"
    if ccy not in ("USD", "INR"):
        ccy = "USD"
    factor, _ = _fx_factor(s["currency"], ccy, get_usdinr()[0])
    chart = metrics.trend_chart([(t, c * factor) for t, c in points])
    return jsonify(points=chart["points"], area=chart["area"],
                   width=chart["width"], height=chart["height"],
                   dir=chart["dir"], change_pct=chart["change_pct"],
                   first=chart["first"], last=chart["last"],
                   series=chart["series"], ticks=chart["ticks"])


@app.route("/stock/<ticker>/trend.json")
def trend_json(ticker):
    """Saved daily closes for a range (1M…Max), as JSON — lets the range tabs
    redraw client-side instead of navigating (which used to scroll-jump to the
    #trend anchor). Read-only GET (§3). Money values are converted to the
    display currency so the crosshair reads out the same units as the page."""
    ticker = ticker.upper()
    rng = request.args.get("range", "1y")
    spans = {"1m": 21, "6m": 126, "1y": 252, "5y": 1260, "max": None}
    if rng not in spans:
        rng = "1y"
    ccy = request.args.get("ccy") or request.cookies.get("ccy") or "USD"
    if ccy not in ("USD", "INR"):
        ccy = "USD"
    with get_conn() as conn:
        s = conn.execute("SELECT currency FROM stocks WHERE ticker=?", (ticker,)).fetchone()
        if not s:
            abort(404)
        hist = conn.execute(
            "SELECT d, close FROM price_history WHERE ticker=? ORDER BY d",
            (ticker,)).fetchall()
    sel = hist if spans[rng] is None else hist[-spans[rng]:]
    factor, _ = _fx_factor(s["currency"], ccy, get_usdinr()[0])
    bench_sym = "^NSEI" if ticker.endswith((".NS", ".BO")) else "^GSPC"
    bench_rows = []
    if sel:
        with get_conn() as conn:
            bench_rows = [(r["d"], r["close"]) for r in conn.execute(
                "SELECT d, close FROM price_history WHERE ticker=? AND d >= ? ORDER BY d",
                (bench_sym, str(sel[0]["d"])[:10]))]
    chart = metrics.trend_chart([(r["d"], r["close"] * factor) for r in sel],
                                bench=bench_rows or None)
    if not chart:
        return jsonify(error="No saved history for this range yet.")
    return jsonify(points=chart["points"], area=chart["area"],
                   width=chart["width"], height=chart["height"],
                   dir=chart["dir"], change_pct=chart["change_pct"],
                   first=chart["first"], last=chart["last"],
                   series=chart["series"], ticks=chart["ticks"], ccy=ccy,
                   bench_points=chart["bench_points"],
                   bench_change_pct=chart["bench_change_pct"])


@app.route("/compare")
def compare():
    """Side-by-side comparison of 2-4 tracked tickers (snowflake + key metrics).
    Read-only, guest-friendly. ?t=AAPL,MSFT,NVDA"""
    ctx = _fx_ctx()
    syms, seen = [], set()
    for s in (request.args.get("t") or "").split(","):
        tk = s.strip().upper()
        if tk and tk not in seen:
            seen.add(tk)
            syms.append(tk)
    syms = syms[:4]
    cols = []
    with get_conn() as conn:
        for tk in syms:
            s = conn.execute("SELECT * FROM stocks WHERE ticker=?", (tk,)).fetchone()
            if not s or s["exchange"] == "INDEX":
                continue
            snap = conn.execute("SELECT * FROM snapshots WHERE ticker=?", (tk,)).fetchone()
            checks = [dict(r) for r in conn.execute(
                "SELECT axis, passed FROM health_checks WHERE ticker=?", (tk,))]
            dcf = conn.execute("SELECT upside_pct FROM dcf WHERE ticker=?", (tk,)).fetchone()
            sc = metrics.axis_scores(checks)
            row = dict(s)                              # has currency/name/exchange
            if snap:
                sd = dict(snap)
                row.update({k: sd.get(k) for k in (
                    "price", "prev_close", "change_pct", "market_cap",
                    "pe", "pb", "ps", "div_yield", "wk52_low", "wk52_high")})
            row = convert_row(row, ctx["ccy"], ctx["fx"])   # scales money, sets currency
            cols.append({
                **row, "logo": logos.find(tk),
                "scores": sc, "overall": metrics.overall_score(sc),
                # cx/cy=30, R=25 to match the template's 0 0 60 60 viewBox —
                # the default geometry is 200x200 (cx=cy=100, R=78), so leaving
                # it drew a radar 3x too large and the cell showed only its
                # top-left corner as a stray sliver.
                "snowflake": (metrics.snowflake(sc, cx=30, cy=30, R=25)
                              if any(v is not None for v in sc.values()) else None),
                "upside": dcf["upside_pct"] if dcf else None,
                "initials": metrics.initials(s["name"]),
            })
    if len(cols) < 2:
        flash("Pick at least two tracked stocks to compare.", "error")
        return redirect(url_for("home"))
    _log("compare")
    return render_template("compare.html", cols=cols, max_cols=4, **ctx)


@app.post("/compare/add")
def compare_add():
    """Add a company to a comparison. A POST, not a GET, precisely because an
    unrecognised symbol gets ingested here — the read-only /compare view must
    stay free of DB writes (§3). Open to guests: the comparison lives in the
    ?t= URL, so there's nothing account-specific to protect."""
    current = [t.strip().upper() for t in (request.form.get("t") or "").split(",") if t.strip()]
    raw = (request.form.get("symbol") or "").strip()
    back = redirect(url_for("compare", t=",".join(current)))
    if not raw:
        return back
    symbol = raw.upper()
    with get_conn() as conn:
        known = {r["ticker"] for r in conn.execute("SELECT ticker FROM stocks")}
    if symbol not in known:
        meta = _ingest_stock(symbol)
        if not meta:                        # free text → nearest symbol, as /analyze does
            resolved = fetch.search(raw)
            meta = _ingest_stock(resolved) if resolved else None
        if not meta:
            flash(f"Couldn't find “{raw}” on Yahoo — check the name or ticker.", "error")
            return back
        symbol = meta["ticker"]
    if symbol in current:
        flash(f"{symbol} is already in this comparison.", "info")
        return back
    if len(current) >= 4:
        flash("Compare fits four companies — remove one first.", "error")
        return back
    return redirect(url_for("compare", t=",".join(current + [symbol])))


@app.route("/notes.csv")
@login_required
def notes_csv():
    """Download all of the signed-in user's notes as CSV. A GET that only reads
    (§8.1 allows read GETs) — no DB writes here."""
    import csv
    import io
    user = current_user()
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["ticker", "company", "updated_at", "note"])
    with get_conn() as conn:
        for r in conn.execute(
                "SELECT n.ticker, s.name, n.updated_at, n.body FROM user_notes n "
                "JOIN stocks s ON s.ticker=n.ticker WHERE n.user_id=? AND n.body != '' "
                "ORDER BY n.updated_at DESC", (user["id"],)):
            w.writerow([r["ticker"], r["name"], r["updated_at"], r["body"]])
    resp = make_response(out.getvalue())
    resp.headers["Content-Type"] = "text/csv; charset=utf-8"
    resp.headers["Content-Disposition"] = "attachment; filename=investright-notes.csv"
    return resp


@app.post("/stock/<ticker>/note")
@login_required
def save_stock_note(ticker):
    user = current_user()
    ticker = ticker.upper()
    with get_conn() as conn:
        if conn.execute("SELECT 1 FROM stocks WHERE ticker=?", (ticker,)).fetchone():
            save_user_note(conn, user["id"], ticker, request.form.get("body", "").strip())
    flash("Saved your note.", "ok")
    return redirect(url_for("stock", ticker=ticker))


def _stock_context(conn, ticker):
    """A compact text digest of everything we've saved on `ticker`, fed to Otto
    (the free LLM) as grounding for a user's question. DB-only, no fetching."""
    s = conn.execute("SELECT * FROM stocks WHERE ticker=?", (ticker,)).fetchone()
    if not s:
        return None
    snap = conn.execute("SELECT * FROM snapshots WHERE ticker=?", (ticker,)).fetchone()
    checks = [dict(r) for r in conn.execute(
        "SELECT axis, label, passed, detail FROM health_checks WHERE ticker=?", (ticker,))]
    for c in checks:
        c["passed"] = None if c["passed"] is None else bool(c["passed"])
    dcf = conn.execute("SELECT * FROM dcf WHERE ticker=?", (ticker,)).fetchone()
    funds = [dict(r) for r in conn.execute(
        "SELECT * FROM fundamentals WHERE ticker=? ORDER BY fiscal_year", (ticker,))]
    news = [r["title"] for r in conn.execute(
        "SELECT title FROM news WHERE ticker=? ORDER BY published_at DESC LIMIT 4", (ticker,))]
    ins = conn.execute(
        "SELECT SUM(action='buy') buys, SUM(action='sell') sells FROM insider_tx "
        "WHERE ticker=? AND filed_at >= date('now','-90 day')", (ticker,)).fetchone()
    execs = [dict(r) for r in conn.execute(
        "SELECT name, title FROM executives WHERE ticker=? ORDER BY rank LIMIT 10", (ticker,))]

    cur = s["currency"]
    scores = metrics.axis_scores(checks)
    sector_bits = " · ".join(x for x in (s["sector"], s["industry"]) if x)
    lines = [f"Company: {s['name']} ({ticker}) on {s['exchange']}"
             + (f", {sector_bits}" if sector_bits else "") + f". Prices in {cur}."]
    if execs:
        # Leadership so Otto can answer "who is the CEO?" etc. from real data.
        lines.append("Leadership / key people (from Yahoo, by seniority): " + "; ".join(
            f"{e['name']} — {e['title']}" if e["title"] else e["name"] for e in execs))
    if snap:
        lines.append(
            f"Price {snap['price']}, change today {snap['change_pct']}%. "
            f"P/E {snap['pe']}, P/B {snap['pb']}, P/S {snap['ps']}, EPS {snap['eps']}, "
            f"dividend yield {snap['div_yield']}%, market cap {snap['market_cap']}, "
            f"52-week range {snap['wk52_low']}–{snap['wk52_high']}.")
    if scores:
        axis_label = dict(metrics.AXES)
        # An axis whose checks are all n/a scores None — a company paying no
        # dividend has no dividend checks to pass or fail. Drop those rather
        # than multiply None, the same guard metrics.snowflake() already makes.
        rated = {k: v for k, v in scores.items() if v is not None}
        if rated:
            lines.append("Snowflake axis scores (share of checks passed): " + ", ".join(
                f"{axis_label.get(k, k)} {round(v * 100)}%" for k, v in rated.items()))
    if dcf:
        d = dict(dcf)
        lines.append(
            f"Our DCF fair value {round(d['fair_value'], 2) if d['fair_value'] else 'n/a'} "
            f"{cur} (estimate from historical growth, not an analyst forecast); "
            f"upside vs price {d['upside_pct']}%. Assumptions: growth "
            f"{d['growth_used']}, discount {d['discount_rate']}, terminal {d['terminal_growth']}.")
    passed = [c for c in checks if c["passed"] is True]
    failed = [c for c in checks if c["passed"] is False]
    if passed:
        lines.append("Checks PASSED: " + "; ".join(
            f"{c['label']} ({c['detail']})" if c["detail"] else c["label"] for c in passed))
    if failed:
        lines.append("Checks FAILED: " + "; ".join(
            f"{c['label']} ({c['detail']})" if c["detail"] else c["label"] for c in failed))
    if funds:
        recent = funds[-5:]
        lines.append("Recent fundamentals (fiscal year: revenue / net income / free cash flow): "
                     + "; ".join(f"{f['fiscal_year']}: {f.get('revenue')} / "
                                 f"{f.get('net_income')} / {f.get('fcf')}" for f in recent))
    if ins and (ins["buys"] or ins["sells"]):
        lines.append(f"Insider trades last 90 days: {ins['buys'] or 0} buys, "
                     f"{ins['sells'] or 0} sells.")
    if news:
        lines.append("Recent headlines: " + " | ".join(news))
    return "\n".join(lines)


@app.post("/stock/<ticker>/ask")
def ask_otto(ticker):
    """Ask-Otto chatbot (Phase 9): answer a question about this stock via the free
    LLM, grounded in our saved metrics. Open to guests (no login). Returns JSON;
    any failure (no key, quota, network) degrades to a friendly message, never 500."""
    ticker = ticker.upper()
    question = (request.form.get("question") or "").strip()[:500]
    if not question:
        return jsonify(error="Ask Otto something about this stock first."), 400
    with get_conn() as conn:
        context = _stock_context(conn, ticker)
    if context is None:
        abort(404)
    _log("ask", ticker)
    try:
        answer = digest.ask(context, question)
        return jsonify(answer=answer)
    except Exception:
        return jsonify(answer="Otto can't reach his brain right now — the free AI "
                       "service is unset or busy. The numbers on this page still "
                       "tell the story. (Not investment advice.)"), 200


@app.post("/stock/<ticker>/watch")
@login_required
def toggle_watch(ticker):
    """Add/remove from the current user's watchlist without leaving the deep-dive."""
    user = current_user()
    ticker = ticker.upper()
    with get_conn() as conn:
        if not conn.execute("SELECT 1 FROM stocks WHERE ticker=?", (ticker,)).fetchone():
            abort(404)
        if user_watches(conn, user["id"], ticker):
            remove_user_watch(conn, user["id"], ticker)
        else:
            add_user_watch(conn, user["id"], ticker)   # per-user + global union
            try:
                refresh_job.run_screener(conn)
            except Exception:
                pass
    return redirect(url_for("stock", ticker=ticker))


_ALERT_CAP = 10   # max armed alerts per user (spec 08)


@app.post("/stock/<ticker>/alerts")
@login_required
def add_alert(ticker):
    """Arm a one-shot price alert on this stock (native currency). The nightly
    refresh checks the fresh snapshot and emails once, then marks it triggered."""
    user = current_user()
    ticker = ticker.upper()
    dest = redirect(url_for("stock", ticker=ticker) + "#alerts")
    direction = request.form.get("direction", "")
    if direction not in ("above", "below"):
        flash("Pick a direction for the alert.", "error")
        return dest
    try:
        threshold = float(request.form.get("threshold", ""))
    except (TypeError, ValueError):
        threshold = None
    if threshold is None or threshold <= 0:
        flash("Enter a price above zero for the alert.", "error")
        return dest
    with get_conn() as conn:
        if not conn.execute("SELECT 1 FROM stocks WHERE ticker=?", (ticker,)).fetchone():
            abort(404)
        armed = conn.execute(
            "SELECT COUNT(*) c FROM user_alerts WHERE user_id=? AND triggered_at IS NULL",
            (user["id"],)).fetchone()["c"]
        if armed >= _ALERT_CAP:
            flash(f"You already have {_ALERT_CAP} armed alerts — delete one first.", "error")
            return dest
        conn.execute(
            "INSERT INTO user_alerts (user_id, ticker, direction, threshold, created_at) "
            "VALUES (?,?,?,?,?)",
            (user["id"], ticker, direction, threshold,
             datetime.now().isoformat(timespec="seconds")))
    flash(f"Alert set — Otto emails you when {ticker} goes {direction} "
          f"{threshold:g}.", "ok")
    return dest


@app.post("/alerts/<int:alert_id>/delete")
@login_required
def delete_alert(alert_id):
    """Remove one of the current user's alerts (own rows only)."""
    user = current_user()
    with get_conn() as conn:
        conn.execute("DELETE FROM user_alerts WHERE id=? AND user_id=?",
                     (alert_id, user["id"]))
    flash("Alert removed.", "ok")
    # Return to wherever the ✕ was clicked (deep-dive or /account), but only
    # honour a relative same-site path — never an attacker-supplied absolute URL.
    nxt = request.form.get("next", "")
    if nxt.startswith("/") and not nxt.startswith("//"):
        return redirect(nxt)
    return redirect(url_for("auth.account") + "#alerts")


@app.post("/stock/<ticker>/peers/add")
@login_required
def add_peer(ticker):
    """Community peers: any signed-in user can add a competitor. Visible to
    everyone (badged "user added"); unknown symbols are ingested first, so the
    chip lands with real data — never a "wait for the next refresh"."""
    ticker = ticker.upper()
    with get_conn() as conn:
        if not conn.execute("SELECT 1 FROM stocks WHERE ticker=?", (ticker,)).fetchone():
            abort(404)
        known = {r["ticker"] for r in conn.execute("SELECT ticker FROM stocks")}
    symbol = (request.form.get("peer") or "").strip().upper()
    anchor = redirect(url_for("stock", ticker=ticker) + "#peers")
    if not symbol or symbol == ticker:
        flash("Add a different company's name or ticker as a competitor.", "error")
        return anchor
    if symbol not in known:
        meta = _ingest_stock(symbol)         # validates against Yahoo + saves data
        if not meta:
            flash(f"Couldn't find “{symbol}” on Yahoo — check the ticker.", "error")
            return anchor
        symbol = meta["ticker"]
    if symbol == ticker or symbol in metrics.PEERS.get(ticker, []):
        flash(f"{symbol} is already listed for {ticker}.", "info")
        return anchor
    with get_conn() as conn:
        add_user_peer(conn, ticker, symbol, current_user()["id"])
    _log("peer_add", ticker)
    flash(f"Added {symbol} as a competitor of {ticker}.", "ok")
    return anchor


@app.post("/stock/<ticker>/peers/remove")
@login_required
def remove_peer(ticker):
    """Remove a community-added peer (curated ones aren't in user_peers, so
    they can't be removed from the web — by design)."""
    ticker = ticker.upper()
    peer = (request.form.get("peer") or "").strip().upper()
    with get_conn() as conn:
        remove_user_peer(conn, ticker, peer)
    _log("peer_remove", ticker)
    return redirect(url_for("stock", ticker=ticker) + "#peers")


@app.template_filter("flowlabel")
def flowlabel(p):
    """Income-flow period → human label: 'FY2025' → 'FY 2025', '2025Q3' → 'Q3 2025'."""
    if not p:
        return ""
    if p.startswith("FY"):
        return "FY " + p[2:]
    year, _, q = p.partition("Q")
    return f"Q{q} {year}" if q else p


@app.template_filter("exch")
def exch(value):
    """Yahoo's exchange tags are sub-market codes (NasdaqGS = "Global Select",
    NasdaqGM = "Global Market") — visitors just need the exchange's name."""
    return {"nasdaqgs": "NASDAQ", "nasdaqgm": "NASDAQ", "nasdaqcm": "NASDAQ"}.get(
        (value or "").lower(), value or "")


@app.template_filter("money")
def money(value, currency="USD"):
    if value is None:
        return "—"
    sym = "₹" if currency == "INR" else "$" if currency == "USD" else currency + " "
    return f"{sym}{value:,.2f}"


@app.template_filter("bigmoney")
def bigmoney(value, currency="USD"):
    if not value:
        return "—"
    sym = "₹" if currency == "INR" else "$" if currency == "USD" else currency + " "
    for div, unit in ((1e12, "T"), (1e9, "B"), (1e6, "M")):
        if value >= div:
            return f"{sym}{value / div:,.2f}{unit}"
    return f"{sym}{value:,.0f}"


@app.errorhandler(404)
def not_found(_e):
    """Friendly, on-brand 404 instead of Flask's stock page — sleepy Otto plus a
    way back home / to the search. Every abort(404) in the app lands here."""
    return render_template("404.html"), 404


if __name__ == "__main__":
    import sys
    # Local HTTP dev: allow the session cookie over http://localhost (prod keeps
    # Secure on via Caddy's HTTPS). Optional port arg for running a second copy.
    app.config["SESSION_COOKIE_SECURE"] = False
    init_db()
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8700
    app.run(port=port, debug=True)
