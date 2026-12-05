"""AlphaStake — Streamlit football accumulator terminal.

Revision notes (what changed vs. the previous version):
  * Settlement only uses genuinely finished matches (a live 60' score is no
    longer written into the "finished" map and used to settle a ticket).
  * Status parsing uses word-boundary regexes, so "Postponed" is no longer
    treated as "post" (finished) and dropped from the feed.
  * Passwords are PBKDF2-HMAC-SHA256 with a per-user salt; the plaintext
    comparison branch is gone. Legacy unsalted SHA-256 hashes still sign in and
    are upgraded transparently on the next successful login.
  * Login failures no longer reveal whether a username exists.
  * The slip's stake/odds are stored when it is generated, so the payout shown
    matches the ticket that was actually saved.
  * ROI is computed against settled stake (exposure), not against every ticket.
  * Ambiguous team-name matches are reported as unknown instead of settling on
    the wrong fixture; unknown markets leave a ticket pending.
  * Fixture/results scraping is parallel (thread-local sessions, bounded
    workers, one retry) instead of ~128 sequential requests.
  * Ticket numbering no longer collides after deletions; small helpers guard
    int/float conversions.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from typing import Any

import requests
import streamlit as st
from supabase import Client, create_client

# ==============================================================================
# PAGE CONFIG & EXCLUSIVE 16 LEAGUES (BRAZILIAN SERIE A REMOVED)
# ==============================================================================
st.set_page_config(
    page_title="AlphaStake",
    layout="wide",
    initial_sidebar_state="expanded",
)

LEAGUE_CONFIG: list[dict[str, Any]] = [
    {"name": "English Premier League", "slug": "eng.1", "weight": 1.08},
    {"name": "Ligue 1", "slug": "fra.1", "weight": 1.02},
    {"name": "La Liga", "slug": "esp.1", "weight": 1.05},
    {"name": "Italian Serie A", "slug": "ita.1", "weight": 1.04},
    {"name": "UEFA Champions League", "slug": "uefa.champions", "weight": 1.06},
    {"name": "UEFA Nations League", "slug": "uefa.nations", "weight": 0.96},
    {"name": "UEFA Conference League", "slug": "uefa.europa.conf", "weight": 0.97},
    {"name": "UEFA Europa League", "slug": "uefa.europa", "weight": 1.02},
    {"name": "Scottish Premiership", "slug": "sco.1", "weight": 0.99},
    {"name": "Bundesliga", "slug": "ger.1", "weight": 1.07},
    {"name": "Africa Cup of Nations", "slug": "caf.nations", "weight": 0.95},
    {"name": "Belgian Pro League", "slug": "bel.1", "weight": 1.01},
    {"name": "Netherlands Eredivisie", "slug": "ned.1", "weight": 1.05},
    {"name": "Norwegian Eliteserien", "slug": "nor.1", "weight": 1.02},
    {"name": "Liga Portugal", "slug": "por.1", "weight": 1.03},
    {"name": "Turkish Süper Lig", "slug": "tur.1", "weight": 1.02},
]

LEAGUE_NAME_BY_SLUG = {cfg["slug"]: cfg["name"] for cfg in LEAGUE_CONFIG}

MARKET_TEMPLATES: list[dict[str, Any]] = [
    {"market": "Double Chance 1X", "base_odds": 1.27},
    {"market": "Over 1.5 Match Goals", "base_odds": 1.24},
    {"market": "Home Team Over 0.5 Goals", "base_odds": 1.21},
    {"market": "Both Teams to Score (BTTS - Yes)", "base_odds": 1.34},
    {"market": "Over 2.5 Match Goals", "base_odds": 1.62},
]
MARKET_BY_NAME = {m["market"]: m for m in MARKET_TEMPLATES}

# Match states that mean "no longer playable / already played".
# Word boundaries matter: a bare "post" used to swallow "Postponed".
FINISHED_STATUS_RE = re.compile(
    r"\b(ft|full[- ]time|final|completed|finished|aet|after extra time|"
    r"pen|penalties|end_period|ended)\b"
)
NON_PLAYABLE_STATUS_RE = re.compile(
    r"\b(postponed|postponement|cancell?ed|abandoned|suspended|delayed)\b"
)

DEFAULT_WEIGHTS = {"market_multiplier": 1.00, "penalties": 0}

ESPN_SCOREBOARD_URL = "https://site.api.espn.com/apis/site/v2/sports/soccer/{slug}/scoreboard"
HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
}
HTTP_TIMEOUT = 8
HTTP_RETRIES = 1
FETCH_WORKERS = 8

PBKDF2_ITERATIONS = 210_000
MIN_PASSWORD_LENGTH = 8


# ==============================================================================
# SMALL SAFE HELPERS
# ==============================================================================
def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def get_leg_match(leg: Any) -> str:
    if isinstance(leg, str):
        return leg
    if not isinstance(leg, dict):
        return "Match"
    home = leg.get("home") or leg.get("home_team")
    away = leg.get("away") or leg.get("away_team")
    fallback = f"{home} vs {away}" if home and away else "Match"
    return str(
        leg.get("matchup")
        or leg.get("match")
        or leg.get("fixture")
        or leg.get("event")
        or leg.get("name")
        or fallback
    )


def get_leg_league(leg: Any) -> str:
    if not isinstance(leg, dict):
        return "League"
    return str(leg.get("league") or leg.get("competition") or "League")


def get_leg_kickoff(leg: Any) -> str:
    if not isinstance(leg, dict):
        return "Upcoming"
    return str(leg.get("kickoff") or leg.get("time") or leg.get("date") or "Upcoming")


def get_leg_market(leg: Any) -> str:
    if not isinstance(leg, dict):
        return "Market"
    return str(leg.get("market") or leg.get("pick") or leg.get("selection") or "Market")


def get_leg_odds(leg: Any) -> float:
    if not isinstance(leg, dict):
        return 1.0
    return _as_float(leg.get("odds"), 1.0)


def is_upcoming_fixture(item: Any) -> bool:
    """True only for fixtures that have not kicked off / finished.

    Postponed, cancelled and suspended fixtures are excluded too: they are not
    playable now, and keeping them in the pool produced slips on dead games.
    """
    if not isinstance(item, dict):
        return True
    if item.get("is_completed") or item.get("is_finished") or item.get("completed"):
        return False

    status_str = " ".join(
        str(item.get(key) or "")
        for key in ("status", "status_detail", "match_status", "state")
    ).strip().lower()
    if not status_str:
        return True
    if NON_PLAYABLE_STATUS_RE.search(status_str):
        return False
    return not FINISHED_STATUS_RE.search(status_str)


# ==============================================================================
# MINIMAL SPACING OVERRIDE (THEME HANDLED BY .streamlit/config.toml)
# ==============================================================================
st.markdown(
    """
    <style>
        .block-container {
            padding-top: 1.75rem;
            padding-bottom: 3rem;
            max-width: 1120px;
        }
    </style>
    """,
    unsafe_allow_html=True,
)


# ==============================================================================
# PASSWORD HASHING
# ==============================================================================
def hash_password(password: str) -> str:
    """PBKDF2-HMAC-SHA256 with a random per-user salt.

    Unsalted SHA-256 (the previous scheme) is trivially reversible with rainbow
    tables, so it is only supported for verification, never written again.
    """
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt.encode("utf-8"), PBKDF2_ITERATIONS
    )
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt}${digest.hex()}"


def verify_password(password: str, stored: str) -> tuple[bool, bool]:
    """Return (is_valid, needs_rehash)."""
    stored = str(stored or "")
    if not stored:
        return False, False

    if stored.startswith("pbkdf2_sha256$"):
        try:
            _scheme, iterations, salt, expected = stored.split("$", 3)
            derived = hashlib.pbkdf2_hmac(
                "sha256", password.encode("utf-8"), salt.encode("utf-8"), int(iterations)
            ).hex()
        except (ValueError, TypeError):
            return False, False
        is_valid = hmac.compare_digest(derived, expected)
        return is_valid, is_valid and int(iterations) < PBKDF2_ITERATIONS

    # Legacy unsalted SHA-256: verify, then migrate on success.
    legacy = hashlib.sha256(password.encode("utf-8")).hexdigest()
    if hmac.compare_digest(legacy, stored):
        return True, True
    return False, False


# ==============================================================================
# SUPABASE & AUTH HELPERS
# ==============================================================================
@st.cache_resource
def get_supabase_client() -> Client | None:
    url = st.secrets.get("SUPABASE_URL", "")
    key = st.secrets.get("SUPABASE_KEY", "") or st.secrets.get("SUPABASE_ANON_KEY", "")
    if not url or not key:
        return None
    try:
        return create_client(url, key)
    except Exception:
        return None


def init_session_state() -> None:
    defaults: dict[str, Any] = {
        "authenticated": False,
        "username": "",
        "weights": dict(DEFAULT_WEIGHTS),
        "tickets": [],
        "current_slip": [],
        "current_slip_stake": 0,
        "current_slip_odds": 0.0,
        "fixture_cache_bust": 0,
        "last_feed_errors": [],
    }
    for key, val in defaults.items():
        if key not in st.session_state:
            st.session_state[key] = val


def fetch_user_record(sb: Client | None, username: str) -> dict[str, Any] | None:
    if not sb:
        return None
    res = sb.table("users").select("*").eq("username", username).limit(1).execute()
    rows = res.data or []
    return rows[0] if rows else None


def load_user_tickets(sb: Client | None, username: str) -> list[dict[str, Any]]:
    if not sb:
        return st.session_state.get("tickets", [])
    res = (
        sb.table("user_tickets")
        .select("*")
        .eq("username", username)
        .order("id", desc=False)
        .execute()
    )
    normalized: list[dict[str, Any]] = []
    for idx, row in enumerate(res.data or [], start=1):
        data = row.get("ticket_data") or {}
        if isinstance(data, dict):
            item = dict(data)
            item.setdefault("db_id", row.get("id"))
            item.setdefault("ticket_no", idx)
            normalized.append(item)
    return normalized


def save_ticket_to_db(sb: Client | None, username: str, ticket: dict[str, Any]) -> None:
    if not sb:
        st.session_state.tickets.append(ticket)
        return
    inserted = (
        sb.table("user_tickets")
        .insert({"username": username, "ticket_data": ticket})
        .execute()
    )
    if inserted.data and isinstance(inserted.data, list):
        ticket["db_id"] = inserted.data[0].get("id")


def update_ticket_status_in_db(
    sb: Client | None, username: str, ticket: dict[str, Any], new_status: str
) -> None:
    ticket["status"] = new_status
    if not sb:
        return

    db_id = ticket.get("db_id")
    if db_id is not None:
        sb.table("user_tickets").update({"ticket_data": ticket}).eq("id", db_id).execute()
        return

    # Legacy rows saved before db_id was tracked: match on created_at only.
    created_at = ticket.get("created_at")
    if not created_at:
        return
    rows = (
        sb.table("user_tickets")
        .select("id, ticket_data")
        .eq("username", username)
        .execute()
        .data
        or []
    )
    for row in rows:
        if (row.get("ticket_data") or {}).get("created_at") == created_at:
            sb.table("user_tickets").update({"ticket_data": ticket}).eq("id", row["id"]).execute()
            ticket["db_id"] = row["id"]
            break


def update_weights_in_db(sb: Client | None, username: str, weights: dict[str, Any]) -> None:
    st.session_state.weights = weights
    if not sb:
        return
    sb.table("users").update({"weights": weights}).eq("username", username).execute()


# ==============================================================================
# ESPN FEED TRANSPORT (PARALLEL, BOUNDED, ONE RETRY)
# ==============================================================================
_thread_local = threading.local()


def _get_session() -> requests.Session:
    session = getattr(_thread_local, "session", None)
    if session is None:
        session = requests.Session()
        session.headers.update(HTTP_HEADERS)
        _thread_local.session = session
    return session


def _fetch_scoreboard(slug: str, date_str: str) -> tuple[dict[str, Any] | None, str | None]:
    url = ESPN_SCOREBOARD_URL.format(slug=slug)
    last_error = "unknown error"

    for attempt in range(HTTP_RETRIES + 1):
        try:
            resp = _get_session().get(
                url, params={"dates": date_str, "limit": 500}, timeout=HTTP_TIMEOUT
            )
        except requests.RequestException as exc:
            last_error = type(exc).__name__
        else:
            if resp.status_code == 200:
                try:
                    return resp.json(), None
                except ValueError:
                    last_error = "invalid JSON"
            elif resp.status_code < 500:
                return None, f"HTTP {resp.status_code}"  # retrying a 4xx is pointless
            else:
                last_error = f"HTTP {resp.status_code}"

        if attempt < HTTP_RETRIES:
            time.sleep(0.4 * (attempt + 1))

    return None, last_error


def _fetch_scoreboards(
    dates: list[str],
) -> tuple[dict[tuple[str, str], dict[str, Any]], list[str]]:
    tasks = [(cfg["slug"], date_str) for cfg in LEAGUE_CONFIG for date_str in dates]
    payloads: dict[tuple[str, str], dict[str, Any]] = {}
    errors: list[str] = []

    with ThreadPoolExecutor(max_workers=FETCH_WORKERS) as pool:
        futures = {pool.submit(_fetch_scoreboard, slug, d): (slug, d) for slug, d in tasks}
        for future in as_completed(futures):
            slug, date_str = futures[future]
            payload, error = future.result()
            if payload is not None:
                payloads[(slug, date_str)] = payload
            if error:
                errors.append(f"{slug} ({date_str}): {error}")

    return payloads, errors


# ==============================================================================
# TEAM FORM PARSER
# ==============================================================================
def _extract_competitor_strength(comp_entry: dict[str, Any]) -> float:
    """Return a 0–15 strength score (last-5 points, or ppg scaled to 5 games)."""
    form = str(comp_entry.get("form") or "").upper().replace(" ", "")
    if form:
        points = {"W": 3.0, "D": 1.0, "L": 0.0}
        return sum(points.get(ch, 0.0) for ch in form[-5:])

    for rec in comp_entry.get("records") or []:
        if not isinstance(rec, dict):
            continue
        summary = str(rec.get("summary") or "").replace(" ", "")
        parts = [p for p in summary.split("-") if p != ""]
        try:
            if len(parts) >= 3:
                wins, draws, losses = float(parts[0]), float(parts[1]), float(parts[2])
            elif len(parts) == 2:  # "W-L" summary: no draws column
                wins, draws, losses = float(parts[0]), 0.0, float(parts[1])
            else:
                continue
        except ValueError:
            continue
        played = max(1.0, wins + draws + losses)
        return ((wins * 3.0 + draws) / played) * 5.0

    return 5.0


def _parse_espn_event(
    event: dict[str, Any], league_name: str, weight: float
) -> dict[str, Any] | None:
    competitions = event.get("competitions") or []
    if not competitions:
        return None
    comp = competitions[0]
    competitors = comp.get("competitors") or []
    if len(competitors) < 2:
        return None

    home_comp = next((c for c in competitors if c.get("homeAway") == "home"), competitors[0])
    away_comp = next((c for c in competitors if c.get("homeAway") == "away"), competitors[1])

    home_team = (
        home_comp.get("team", {}).get("shortDisplayName")
        or home_comp.get("team", {}).get("displayName")
        or "Home"
    )
    away_team = (
        away_comp.get("team", {}).get("shortDisplayName")
        or away_comp.get("team", {}).get("displayName")
        or "Away"
    )

    status_obj = comp.get("status") or event.get("status") or {}
    status_type = status_obj.get("type") or {}
    state_str = str(status_type.get("state") or "")
    name_str = str(status_type.get("name") or "")
    short_detail = str(status_type.get("shortDetail") or status_type.get("detail") or "")

    completed = bool(status_type.get("completed")) or state_str.lower() == "post"

    kickoff_str = comp.get("date") or event.get("date") or ""
    kickoff_dt: datetime | None = None
    if kickoff_str:
        try:
            kickoff_dt = datetime.fromisoformat(str(kickoff_str).replace("Z", "+00:00"))
        except ValueError:
            kickoff_dt = None

    return {
        "id": str(event.get("id", "")),
        "league": league_name,
        "weight": weight,
        "home": home_team,
        "away": away_team,
        "home_strength": _extract_competitor_strength(home_comp),
        "away_strength": _extract_competitor_strength(away_comp),
        "home_score": _as_int(home_comp.get("score"), 0),
        "away_score": _as_int(away_comp.get("score"), 0),
        "matchup": f"{home_team} vs {away_team}",
        "kickoff": kickoff_dt.strftime("%b %d %H:%M UTC") if kickoff_dt else "Upcoming",
        "kickoff_dt": kickoff_dt,
        "status": short_detail or state_str or "Scheduled",
        "status_detail": name_str,
        "is_completed": completed,
    }


@st.cache_data(ttl=600, show_spinner=False)
def fetch_espn_fixtures(
    window_days: int, cache_bust: int
) -> tuple[list[dict[str, Any]], dict[str, int], list[str]]:
    _ = cache_bust  # cache key only
    now_utc = _now_utc()
    cutoff_utc = now_utc + timedelta(days=window_days)
    dates_to_query = [
        (now_utc + timedelta(days=offset)).strftime("%Y%m%d")
        for offset in range(0, max(window_days, 1) + 1)
    ]

    payloads, errors = _fetch_scoreboards(dates_to_query)

    all_upcoming: list[dict[str, Any]] = []
    league_counts: dict[str, int] = {cfg["name"]: 0 for cfg in LEAGUE_CONFIG}
    seen_ids: set[str] = set()

    for cfg in LEAGUE_CONFIG:
        for date_str in dates_to_query:
            payload = payloads.get((cfg["slug"], date_str))
            if not payload:
                continue
            for event in payload.get("events") or []:
                parsed = _parse_espn_event(event, cfg["name"], cfg["weight"])
                if not parsed or not parsed["id"] or parsed["id"] in seen_ids:
                    continue

                kickoff_dt = parsed.get("kickoff_dt")
                if kickoff_dt is not None and (
                    kickoff_dt <= now_utc or kickoff_dt > cutoff_utc
                ):
                    continue
                if not is_upcoming_fixture(parsed):
                    continue

                seen_ids.add(parsed["id"])
                all_upcoming.append(parsed)
                league_counts[cfg["name"]] = league_counts.get(cfg["name"], 0) + 1

    active_league_counts = {name: count for name, count in league_counts.items() if count > 0}
    all_upcoming.sort(key=lambda f: (f.get("kickoff_dt") or cutoff_utc, f["matchup"]))
    return all_upcoming, active_league_counts, errors[:6]


@st.cache_data(ttl=300, show_spinner=False)
def fetch_recent_finished_results(
    days_back: int, cache_bust: int
) -> dict[str, tuple[int, int]]:
    """Map "home||away" (lowercase) -> final score, completed matches only."""
    _ = cache_bust
    now_utc = _now_utc()
    dates_to_query = [
        (now_utc - timedelta(days=offset)).strftime("%Y%m%d")
        for offset in range(0, max(days_back, 1) + 1)
    ]

    payloads, _errors = _fetch_scoreboards(dates_to_query)
    results_by_pair: dict[str, tuple[int, int]] = {}

    for cfg in LEAGUE_CONFIG:
        for date_str in dates_to_query:
            payload = payloads.get((cfg["slug"], date_str))
            if not payload:
                continue
            for event in payload.get("events") or []:
                parsed = _parse_espn_event(event, cfg["name"], cfg["weight"])
                # Only finished matches: a live 60' score is not a result.
                if not parsed or not parsed["is_completed"]:
                    continue
                key = f"{parsed['home'].strip().lower()}||{parsed['away'].strip().lower()}"
                results_by_pair[key] = (parsed["home_score"], parsed["away_score"])

    return results_by_pair


# ==============================================================================
# AUTOMATIC SETTLEMENT & P&L ENGINE
# ==============================================================================
def _evaluate_market_outcome(market: str, home_goals: int, away_goals: int) -> bool | None:
    """None means "cannot judge this market", so the ticket stays pending."""
    total_goals = home_goals + away_goals
    m_low = market.lower()
    if "over 1.5" in m_low:
        return total_goals >= 2
    if "over 2.5" in m_low:
        return total_goals >= 3
    if "home team over 0.5" in m_low:
        return home_goals >= 1
    if "double chance 1x" in m_low:
        return home_goals >= away_goals
    if "btts" in m_low and "yes" in m_low:
        return home_goals >= 1 and away_goals >= 1
    return None


def _normalize_team(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", name.lower()).strip()


def _teams_match(left: str, right: str) -> bool:
    a, b = _normalize_team(left), _normalize_team(right)
    if not a or not b:
        return False
    if a == b:
        return True
    # Tolerate "Brighton" vs "Brighton & Hove Albion" without letting a short
    # generic token ("united", "city") match every club in the league.
    return min(len(a), len(b)) >= 5 and (a in b or b in a)


def _find_match_score(
    match_label: str, finished_map: dict[str, tuple[int, int]]
) -> tuple[int, int] | None:
    """Exact first, then a single unambiguous name-variant match."""
    if " vs " not in match_label:
        return None
    home_key, away_key = (part.strip().lower() for part in match_label.split(" vs ", 1))

    direct = finished_map.get(f"{home_key}||{away_key}")
    if direct is not None:
        return direct

    candidates = [
        scores
        for pair_key, scores in finished_map.items()
        if (lambda h, a: _teams_match(home_key, h) and _teams_match(away_key, a))(
            *pair_key.split("||", 1)
        )
    ]
    # More than one possible fixture means we cannot safely settle: skip.
    return candidates[0] if len(candidates) == 1 else None


def auto_settle_tickets(
    sb: Client | None,
    username: str,
    tickets: list[dict[str, Any]],
    weights: dict[str, Any],
    finished_map: dict[str, tuple[int, int]],
) -> tuple[int, dict[str, Any]]:
    settled_count = 0
    cur_mult = _as_float(weights.get("market_multiplier"), 1.00)
    cur_pen = _as_int(weights.get("penalties"), 0)
    weights_changed = False

    for ticket in tickets:
        if ticket.get("status") in {"Won", "Lost"}:
            continue
        legs = ticket.get("legs") or []
        if not legs:
            continue

        leg_outcomes: list[bool | None] = []
        for leg in legs:
            score = _find_match_score(get_leg_match(leg), finished_map)
            leg_outcomes.append(
                None
                if score is None
                else _evaluate_market_outcome(get_leg_market(leg), score[0], score[1])
            )

        if any(outcome is False for outcome in leg_outcomes):
            update_ticket_status_in_db(sb, username, ticket, "Lost")
            cur_mult = round(max(0.80, cur_mult - 0.01), 2)
            cur_pen += 1
            weights_changed = True
            settled_count += 1
        elif all(outcome is True for outcome in leg_outcomes):
            update_ticket_status_in_db(sb, username, ticket, "Won")
            cur_mult = round(min(1.30, cur_mult + 0.01), 2)
            weights_changed = True
            settled_count += 1

    updated_weights = {"market_multiplier": cur_mult, "penalties": cur_pen}
    if weights_changed:
        update_weights_in_db(sb, username, updated_weights)

    return settled_count, updated_weights


def _ticket_stake(ticket: dict[str, Any]) -> int:
    return _as_int(ticket.get("stake"), 0)


def _ticket_payout(ticket: dict[str, Any]) -> int:
    stake = _ticket_stake(ticket)
    payout = _as_int(ticket.get("est_payout"), 0)
    return payout or int(round(stake * _as_float(ticket.get("odds"), 1.0)))


def compute_session_pnl(tickets: list[dict[str, Any]]) -> dict[str, Any]:
    settled = [t for t in tickets if t.get("status") in {"Won", "Lost"}]
    won_tickets = [t for t in settled if t.get("status") == "Won"]
    pending_tickets = [t for t in tickets if t.get("status") not in {"Won", "Lost"}]

    total_staked = sum(_ticket_stake(t) for t in tickets)
    settled_staked = sum(_ticket_stake(t) for t in settled)

    net_pnl = 0
    for ticket in settled:
        stake = _ticket_stake(ticket)
        if ticket.get("status") == "Won":
            net_pnl += _ticket_payout(ticket) - stake
        else:
            net_pnl -= stake

    # ROI must use the money actually at risk (settled), not open exposure.
    roi_pct = (net_pnl / settled_staked * 100.0) if settled_staked > 0 else 0.0
    win_rate = (len(won_tickets) / len(settled) * 100.0) if settled else 0.0
    return {
        "total_staked": total_staked,
        "settled_staked": settled_staked,
        "settled_count": len(settled),
        "won_count": len(won_tickets),
        "pending_count": len(pending_tickets),
        "net_pnl": net_pnl,
        "roi_pct": roi_pct,
        "win_rate": win_rate,
    }


# ==============================================================================
# FORM-SCORED SLIP BUILDER (MAX 4 LEGS, SAFE MARKETS, UPCOMING ONLY)
# ==============================================================================
def _fixture_confidence_score(fix: dict[str, Any]) -> float:
    weight_pts = _as_float(fix.get("weight"), 1.0) * 12.0
    home_str = _as_float(fix.get("home_strength"), 5.0)
    away_str = _as_float(fix.get("away_strength"), 5.0)
    # Reward strong home form + clear positive form differential over the away side
    form_edge = (home_str * 1.4) - (away_str * 0.8) + 2.0
    return weight_pts + form_edge


def _pick_market(fix: dict[str, Any]) -> dict[str, Any]:
    home_str = _as_float(fix.get("home_strength"), 5.0)
    away_str = _as_float(fix.get("away_strength"), 5.0)
    if home_str >= away_str + 2.5:
        return MARKET_BY_NAME["Double Chance 1X"]
    if (home_str + away_str) >= 12.0:
        return MARKET_BY_NAME["Over 1.5 Match Goals"]
    return MARKET_BY_NAME["Home Team Over 0.5 Goals"]


def build_smart_slip(
    fixtures: list[dict[str, Any]],
    target_odds: float,
    market_multiplier: float,
    max_legs: int = 4,
) -> tuple[list[dict[str, Any]], float]:
    eligible = [f for f in fixtures if is_upcoming_fixture(f)]
    if not eligible:
        return [], 1.0

    # Deterministic ranking: strongest form first, then earliest kickoff.
    ranked_pool: list[dict[str, Any]] = []
    seen_matchups: set[str] = set()
    for fix in sorted(
        eligible,
        key=lambda f: (-_fixture_confidence_score(f), get_leg_kickoff(f), get_leg_match(f)),
    ):
        matchup = get_leg_match(fix).strip().lower()
        if matchup in seen_matchups:
            continue
        seen_matchups.add(matchup)
        ranked_pool.append(fix)

    capped_legs = max(2, min(4, _as_int(max_legs, 4)))
    selected_legs: list[dict[str, Any]] = []
    running_odds = 1.0

    for fix in ranked_pool:
        if len(selected_legs) >= capped_legs:
            break
        if len(selected_legs) >= 2 and running_odds >= target_odds:
            break

        market = _pick_market(fix)
        leg_odds = round(
            max(1.15, market["base_odds"] * _as_float(fix.get("weight"), 1.0) * market_multiplier),
            2,
        )
        selected_legs.append(
            {
                "matchup": get_leg_match(fix),
                "league": get_leg_league(fix),
                "kickoff": get_leg_kickoff(fix),
                "status": str(fix.get("status", "Scheduled")),
                "market": market["market"],
                "odds": leg_odds,
            }
        )
        running_odds = round(running_odds * leg_odds, 2)

    return selected_legs, running_odds


# ==============================================================================
# AUTHENTICATION SCREEN
# ==============================================================================
def _start_session(username: str, weights: dict[str, Any], tickets: list[dict[str, Any]]) -> None:
    st.session_state.authenticated = True
    st.session_state.username = username
    st.session_state.weights = weights or dict(DEFAULT_WEIGHTS)
    st.session_state.tickets = tickets
    st.session_state.current_slip = []
    st.session_state.current_slip_stake = 0
    st.session_state.current_slip_odds = 0.0


def render_auth_screen(sb: Client | None) -> None:
    st.title("AlphaStake")
    sync_label = "Supabase Synced" if sb else "Local Session"
    st.caption(f"16 Leagues · Upcoming Fixtures Only · {sync_label}")

    _, center, _ = st.columns([1, 1.4, 1])
    with center:
        with st.container(border=True):
            tab_login, tab_register = st.tabs(["Sign In", "Register"])

            with tab_login:
                with st.form("login_form", border=False):
                    username = st.text_input("Username").strip().lower()
                    password = st.text_input("Password", type="password")
                    submitted = st.form_submit_button(
                        "Sign In", type="primary", use_container_width=True
                    )

                if submitted:
                    if not username or not password:
                        st.error("Enter both username and password.")
                    elif not sb:
                        _start_session(username, dict(DEFAULT_WEIGHTS), [])
                        st.rerun()
                    else:
                        user_row = fetch_user_record(sb, username)
                        stored = str((user_row or {}).get("password") or "")
                        is_valid, needs_rehash = verify_password(password, stored)
                        if not user_row or not is_valid:
                            # Same message either way: no username enumeration.
                            st.error("Invalid username or password.")
                        else:
                            if needs_rehash:
                                sb.table("users").update(
                                    {"password": hash_password(password)}
                                ).eq("username", username).execute()
                            _start_session(
                                username,
                                user_row.get("weights") or dict(DEFAULT_WEIGHTS),
                                load_user_tickets(sb, username),
                            )
                            st.rerun()

            with tab_register:
                with st.form("register_form", border=False):
                    new_user = st.text_input("Choose Username").strip().lower()
                    new_pw = st.text_input("Choose Password", type="password")
                    confirm_pw = st.text_input("Confirm Password", type="password")
                    reg_submitted = st.form_submit_button(
                        "Create Account", type="primary", use_container_width=True
                    )

                if reg_submitted:
                    if not new_user or not new_pw:
                        st.error("Username and password are required.")
                    elif len(new_pw) < MIN_PASSWORD_LENGTH:
                        st.error(f"Password must be at least {MIN_PASSWORD_LENGTH} characters.")
                    elif new_pw != confirm_pw:
                        st.error("Passwords do not match.")
                    elif sb and fetch_user_record(sb, new_user):
                        st.error("Username already exists. Sign in instead.")
                    else:
                        pw_hash = hash_password(new_pw)
                        if sb:
                            sb.table("users").insert(
                                {
                                    "username": new_user,
                                    "password": pw_hash,
                                    "weights": dict(DEFAULT_WEIGHTS),
                                }
                            ).execute()
                        _start_session(new_user, dict(DEFAULT_WEIGHTS), [])
                        st.rerun()


# ==============================================================================
# MAIN TERMINAL (NATIVE BORDERED CARDS + CLEAN TABS + AUTO P&L)
# ==============================================================================
def render_terminal(sb: Client | None) -> None:
    window_options = {
        "Today & Tomorrow (48h)": 2,
        "3-Day Schedule": 3,
        "7-Day Schedule": 7,
    }

    with st.sidebar:
        st.subheader("Feed & Session")
        selected_window_label = st.selectbox(
            "Fixture Window",
            list(window_options.keys()),
            index=2,
        )
        window_days = window_options[selected_window_label]

        if st.button("Refresh Feed Cache", use_container_width=True):
            st.session_state.fixture_cache_bust += 1
            fetch_espn_fixtures.clear()
            fetch_recent_finished_results.clear()
            st.rerun()

        if st.button("Reset Neural Weights", use_container_width=True):
            update_weights_in_db(sb, st.session_state.username, dict(DEFAULT_WEIGHTS))
            st.rerun()

        if st.button("Lock Terminal Session", use_container_width=True):
            st.session_state.authenticated = False
            st.session_state.current_slip = []
            st.rerun()

        fixtures, active_leagues, feed_errors = fetch_espn_fixtures(
            window_days=window_days,
            cache_bust=st.session_state.fixture_cache_bust,
        )
        st.session_state.last_feed_errors = feed_errors

        st.divider()
        with st.expander(f"League Feed Status ({len(active_leagues)}/16)", expanded=False):
            if active_leagues:
                for lg_name, cnt in sorted(active_leagues.items(), key=lambda x: (-x[1], x[0])):
                    st.write(f"`{cnt:02d}` · {lg_name}")
            else:
                st.caption("No upcoming fixtures in this window.")
            if feed_errors:
                st.caption("Feed warnings:")
                for err in feed_errors[:3]:
                    st.caption(err)

    finished_map = fetch_recent_finished_results(
        days_back=7,
        cache_bust=st.session_state.fixture_cache_bust,
    )
    auto_settled_now, updated_weights = auto_settle_tickets(
        sb=sb,
        username=st.session_state.username,
        tickets=st.session_state.tickets,
        weights=st.session_state.weights,
        finished_map=finished_map,
    )
    if auto_settled_now > 0 and sb:
        st.session_state.tickets = load_user_tickets(sb, st.session_state.username)

    weights = updated_weights
    multiplier = _as_float(weights.get("market_multiplier"), 1.00)
    penalties = _as_int(weights.get("penalties"), 0)
    sync_status = "SUPABASE SYNCED" if sb else "LOCAL SESSION"

    st.title("AlphaStake")
    st.caption(f"Operator: {st.session_state.username} · {sync_status} · Form Engine + Auto P&L")

    m1, m2, m3, m4 = st.columns(4)
    with m1:
        with st.container(border=True):
            st.metric("Market Weight", f"{multiplier:.2f}x")
    with m2:
        with st.container(border=True):
            st.metric("Upcoming Fixtures", len(fixtures))
    with m3:
        with st.container(border=True):
            st.metric("Active Leagues", f"{len(active_leagues)} / 16")
    with m4:
        with st.container(border=True):
            st.metric("Neural Penalties", penalties)

    tab_slip, tab_history, tab_pnl = st.tabs(
        ["Slip Terminal", "History & Training", "P&L Analytics"]
    )

    tickets = st.session_state.tickets
    pnl = compute_session_pnl(tickets)

    # --------------------------------------------------------------------------
    # TAB 1: SLIP GENERATOR & ACTIVE ACCUMULATOR SLIP
    # --------------------------------------------------------------------------
    with tab_slip:
        with st.container(border=True):
            st.subheader("Slip Generator")
            c1, c2, c3, c4 = st.columns([1, 1, 0.9, 1.1], vertical_alignment="bottom")
            with c1:
                target_odds = st.number_input(
                    "Target Total Odds",
                    min_value=1.20,
                    max_value=50.0,
                    value=2.50,
                    step=0.25,
                )
            with c2:
                stake_amount = st.number_input(
                    "Stake Amount (UGX)",
                    min_value=500,
                    max_value=50_000_000,
                    value=5000,
                    step=500,
                )
            with c3:
                max_legs = st.selectbox("Max Legs", options=[2, 3, 4], index=1)
            with c4:
                generate_clicked = st.button(
                    "Generate Smart Slip",
                    type="primary",
                    use_container_width=True,
                )

            if generate_clicked:
                legs, total_odds = build_smart_slip(
                    fixtures=fixtures,
                    target_odds=float(target_odds),
                    market_multiplier=multiplier,
                    max_legs=int(max_legs),
                )
                if not legs:
                    st.warning(
                        "No upcoming fixtures in this window. "
                        "Try 7-Day Schedule or Refresh Feed Cache."
                    )
                else:
                    stake_value = _as_int(stake_amount, 5000)
                    next_num = (
                        max((_as_int(t.get("ticket_no"), 0) for t in tickets), default=0) + 1
                    )
                    new_ticket = {
                        "ticket_no": next_num,
                        "odds": total_odds,
                        "stake": stake_value,
                        "est_payout": int(round(stake_value * total_odds)),
                        "status": "Pending",
                        "created_at": _now_utc().isoformat(),
                        "legs": legs,
                    }
                    save_ticket_to_db(sb, st.session_state.username, new_ticket)

                    # Remember the exact slip that was saved so the preview below
                    # cannot drift from the ticket when the inputs change.
                    st.session_state.current_slip = legs
                    st.session_state.current_slip_stake = stake_value
                    st.session_state.current_slip_odds = total_odds
                    if sb:
                        st.session_state.tickets = load_user_tickets(sb, st.session_state.username)
                    st.rerun()

        st.subheader("Accumulator Slip")
        upcoming_slip_legs = [
            leg for leg in (st.session_state.get("current_slip") or []) if is_upcoming_fixture(leg)
        ]

        if upcoming_slip_legs:
            slip_odds = 1.0
            for idx, leg in enumerate(upcoming_slip_legs, start=1):
                leg_odds = get_leg_odds(leg)
                slip_odds = round(slip_odds * leg_odds, 2)
                with st.container(border=True):
                    col_left, col_right = st.columns([3, 1.2])
                    with col_left:
                        st.markdown(f"**{idx:02d}. {get_leg_match(leg)}**")
                        st.caption(f"{get_leg_league(leg)} · {get_leg_kickoff(leg)}")
                    with col_right:
                        st.markdown(f"**{get_leg_market(leg)}**")
                        st.caption(f"Odds: `{leg_odds:.2f}`")

            slip_stake = _as_int(st.session_state.get("current_slip_stake"), 0) or _as_int(
                stake_amount, 5000
            )
            est_return = int(round(slip_stake * slip_odds))
            with st.container(border=True):
                s1, s2, s3, s4 = st.columns(4)
                s1.metric("Selections", f"{len(upcoming_slip_legs)} Legs")
                s2.metric("Combined Odds", f"{slip_odds:.2f}x")
                s3.metric("Stake", f"{slip_stake:,} UGX")
                s4.metric("Est. Payout", f"{est_return:,} UGX")
        else:
            with st.container(border=True):
                st.caption("No active upcoming slip staged. Click Generate Smart Slip above.")

    # --------------------------------------------------------------------------
    # TAB 2: HISTORY & WEIGHT TRAINING
    # --------------------------------------------------------------------------
    with tab_history:
        if tickets:
            h_left, h_mid, h_right = st.columns([2.2, 1, 1], vertical_alignment="center")
            with h_left:
                st.subheader(f"Ticket Log ({len(tickets)})")
            with h_mid:
                if st.button("Auto-Check Results", use_container_width=True):
                    st.session_state.fixture_cache_bust += 1
                    fetch_recent_finished_results.clear()
                    st.rerun()
            with h_right:
                if st.button("Clear History Log", use_container_width=True):
                    if sb:
                        sb.table("user_tickets").delete().eq(
                            "username", st.session_state.username
                        ).execute()
                    st.session_state.tickets = []
                    st.session_state.current_slip = []
                    st.rerun()

            for idx, ticket in enumerate(reversed(tickets)):
                t_num = _as_int(ticket.get("ticket_no"), len(tickets) - idx)
                t_odds = _as_float(ticket.get("odds"), 1.0)
                t_status = ticket.get("status", "Pending")
                t_stake = _ticket_stake(ticket)
                t_payout = _ticket_payout(ticket)
                t_legs = ticket.get("legs") or []

                with st.expander(
                    f"Ticket #{t_num:02d}  ·  {t_odds:.2f}x  ·  "
                    f"{t_stake:,} → {t_payout:,} UGX  ·  [{t_status}]",
                    expanded=(idx == 0),
                ):
                    b1, b2, b3 = st.columns(3)
                    with b1:
                        if st.button("Mark Won", key=f"won_{t_num}_{idx}", use_container_width=True):
                            update_ticket_status_in_db(
                                sb, st.session_state.username, ticket, "Won"
                            )
                            update_weights_in_db(
                                sb,
                                st.session_state.username,
                                {
                                    "market_multiplier": round(min(1.30, multiplier + 0.01), 2),
                                    "penalties": penalties,
                                },
                            )
                            st.rerun()
                    with b2:
                        if st.button("Mark Lost", key=f"lost_{t_num}_{idx}", use_container_width=True):
                            update_ticket_status_in_db(
                                sb, st.session_state.username, ticket, "Lost"
                            )
                            update_weights_in_db(
                                sb,
                                st.session_state.username,
                                {
                                    "market_multiplier": round(max(0.80, multiplier - 0.01), 2),
                                    "penalties": penalties + 1,
                                },
                            )
                            st.rerun()
                    with b3:
                        if st.button(
                            "Reset Pending", key=f"pend_{t_num}_{idx}", use_container_width=True
                        ):
                            update_ticket_status_in_db(
                                sb, st.session_state.username, ticket, "Pending"
                            )
                            st.rerun()

                    for l_idx, leg in enumerate(t_legs, start=1):
                        with st.container(border=True):
                            lc1, lc2 = st.columns([3, 1.2])
                            with lc1:
                                st.markdown(f"**{l_idx:02d}. {get_leg_match(leg)}**")
                                st.caption(get_leg_league(leg))
                            with lc2:
                                st.markdown(f"**{get_leg_market(leg)}**")
                                st.caption(f"Odds: `{get_leg_odds(leg):.2f}`")
        else:
            with st.container(border=True):
                st.caption("No logged tickets yet. Generate a slip in the Slip Terminal tab.")

    # --------------------------------------------------------------------------
    # TAB 3: AUTOMATIC SESSION P&L ANALYTICS
    # --------------------------------------------------------------------------
    with tab_pnl:
        with st.container(border=True):
            top_l, top_r = st.columns([3, 1], vertical_alignment="center")
            with top_l:
                st.subheader("Automatic Session P&L")
                st.caption(
                    "Automatically settles finished matches from your 16-league feed "
                    "and updates P&L, ROI, and win rate."
                )
            with top_r:
                if st.button("Sync Live Results", type="primary", use_container_width=True):
                    st.session_state.fixture_cache_bust += 1
                    fetch_recent_finished_results.clear()
                    st.rerun()

        p1, p2, p3 = st.columns(3)
        with p1:
            with st.container(border=True):
                st.metric("Net P&L", f"{pnl['net_pnl']:+,} UGX", f"{pnl['roi_pct']:+.1f}% ROI")
        with p2:
            with st.container(border=True):
                st.metric(
                    "Total Staked",
                    f"{pnl['total_staked']:,} UGX",
                    f"{pnl['settled_staked']:,} settled · {pnl['pending_count']} pending",
                )
        with p3:
            with st.container(border=True):
                st.metric(
                    "Win Rate",
                    f"{pnl['win_rate']:.1f}%",
                    f"{pnl['won_count']}/{pnl['settled_count']} settled · "
                    f"{pnl['pending_count']} pending",
                )


# ==============================================================================
# ENTRYPOINT
# ==============================================================================
def main() -> None:
    init_session_state()
    sb = get_supabase_client()
    if not st.session_state.authenticated:
        render_auth_screen(sb)
    else:
        render_terminal(sb)


if __name__ == "__main__":
    main()
