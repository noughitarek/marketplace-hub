"""Pool of Gemini API keys: round robin, with a rest period for keys that ran out of quota.

Google counts free quota per project and per model, so a key rests per model. All bookkeeping uses its own
short transaction: the caller's session may hold unfinished work that must not be committed from here.
"""
import re
import threading
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, update

from ..extensions import db
from ..models import GeminiKey, utcnow
from . import settings

MINUTE_REST = 60          # seconds, when Google does not say how long to wait
REJECTED_REST = 3600      # a refused key is tried again after an hour
KEY_RE = re.compile(r"[A-Za-z0-9._\-]{20,200}")

_lock = threading.Lock()  # one gunicorn worker by design (see README), so a process lock is enough
_t = GeminiKey.__table__


def _pacific():
    try:
        return ZoneInfo("America/Los_Angeles")
    except Exception:
        return timezone(timedelta(hours=-8))


def quota_day():
    """Google's daily quota runs on Pacific time."""
    return datetime.now(_pacific()).date()


def next_daily_reset():
    """Next midnight Pacific, as naive UTC."""
    tz = _pacific()
    tomorrow = datetime.now(tz).date() + timedelta(days=1)
    midnight = datetime(tomorrow.year, tomorrow.month, tomorrow.day, tzinfo=tz)
    return midnight.astimezone(timezone.utc).replace(tzinfo=None)


def mask(key):
    return f"…{key[-4:]}"


# ---- used by the Gemini client --------------------------------------------------
def available():
    return db.session.query(GeminiKey.id).filter_by(enabled=True).first() is not None


def _free_at(row, model):
    """When this key can be used for the model again (None = now)."""
    now = utcnow()
    until = [row.rejected_until] if row.rejected_until else []
    if (row.rest or {}).get(model):
        until.append(datetime.fromisoformat(row.rest[model]))
    until = [u for u in until if u > now]
    return max(until) if until else None


def claim(model, exclude=()):
    """Take the least recently used key that is not resting. Returns a row (id, key) or None."""
    with _lock, db.engine.begin() as conn:
        rows = conn.execute(select(_t).where(_t.c.enabled.is_(True))
                            .order_by(_t.c.last_used_at.is_not(None), _t.c.last_used_at, _t.c.id)).all()
        for row in rows:
            if row.id not in exclude and _free_at(row, model) is None:
                conn.execute(update(_t).where(_t.c.id == row.id).values(last_used_at=utcnow()))
                return row
    return None


def next_free_at(model):
    """Earliest time a resting key comes back, or None if there is no enabled key."""
    with db.engine.connect() as conn:
        rows = conn.execute(select(_t).where(_t.c.enabled.is_(True))).all()
    return min((_free_at(r, model) or utcnow() for r in rows), default=None)


def record_success(key_id):
    day = quota_day()
    with _lock, db.engine.begin() as conn:
        row = conn.execute(select(_t.c.day, _t.c.day_count).where(_t.c.id == key_id)).first()
        if row:
            conn.execute(update(_t).where(_t.c.id == key_id).values(
                day=day, day_count=(row.day_count or 0) + 1 if row.day == day else 1,
                total_count=func.coalesce(_t.c.total_count, 0) + 1, rejected_until=None, last_error=None))


def record_exhausted(key_id, model, until, error):
    with _lock, db.engine.begin() as conn:
        row = conn.execute(select(_t.c.rest).where(_t.c.id == key_id)).first()
        if row:
            now = utcnow().isoformat()
            rest = {m: u for m, u in (row.rest or {}).items() if u > now}
            rest[model] = until.isoformat()
            conn.execute(update(_t).where(_t.c.id == key_id).values(rest=rest, last_error=error[:500]))


def record_rejected(key_id, error):
    with _lock, db.engine.begin() as conn:
        conn.execute(update(_t).where(_t.c.id == key_id).values(
            rejected_until=utcnow() + timedelta(seconds=REJECTED_REST), last_error=error[:500]))


# ---- used by the settings page --------------------------------------------------
def add_many(text):
    """One key per line, optionally preceded by a name. Returns (added, duplicates, invalid)."""
    known = {k for (k,) in db.session.query(GeminiKey.key).all()}
    added = duplicates = invalid = 0
    for line in text.splitlines():
        words = line.split()
        if not words:
            continue
        key, label = words[-1], " ".join(words[:-1]).rstrip(":=").strip()
        if not KEY_RE.fullmatch(key):
            invalid += 1
        elif key in known:
            duplicates += 1
        else:
            known.add(key)
            db.session.add(GeminiKey(key=key, label=label[:80]))
            added += 1
    db.session.commit()
    return added, duplicates, invalid


def overview():
    """Rows for the settings page. Never contains a full key."""
    now, day, out = utcnow(), quota_day(), []
    for k in GeminiKey.query.order_by(GeminiKey.id).all():
        rest = {m: datetime.fromisoformat(u) for m, u in (k.rest or {}).items()}
        rest = sorted((m, u) for m, u in rest.items() if u > now)
        rejected = bool(k.rejected_until and k.rejected_until > now)
        out.append({
            "id": k.id, "label": k.label or f"Key {k.id}", "masked": mask(k.key), "enabled": k.enabled,
            "status": "paused" if not k.enabled else "rejected" if rejected else "resting" if rest else "ready",
            "rest": rest, "today": k.day_count if k.day == day else 0, "total": k.total_count or 0,
            "last_used_at": k.last_used_at, "error": k.last_error if rejected or rest else None,
        })
    return out


def import_legacy_key():
    """Move the single key of earlier versions into the pool (runs at start, does nothing afterwards)."""
    old = settings.get("gemini_api_key").strip()
    if not old:
        return
    if not GeminiKey.query.filter_by(key=old).first():
        db.session.add(GeminiKey(key=old, label="Main key"))
    settings.set_value("gemini_api_key", "")
    db.session.commit()
