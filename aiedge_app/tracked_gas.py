"""Count timely movement along a continuous photo-anchored meter track for HA Energy."""
from datetime import datetime
from decimal import Decimal

from absolute_motion import METHOD, matches_measurement


def advance(prior, track, current, now, max_age, rate):
    if not current or not track or rate is None:
        return prior
    display = track["display"]
    if track.get("needs_confirmation") or not matches_measurement(display,track["source"]):
        return prior
    return from_measurement(prior, display, now, max_age, rate)


def from_measurement(prior, display, now, max_age, rate):
    if display.get("method") != METHOD or display.get("status") != "estimated":
        return prior
    stamp = datetime.fromisoformat(display["measured_at"])
    if stamp.tzinfo is None or not 0 <= (now-stamp).total_seconds() <= max_age:
        return prior
    identity = [display[k] for k in ("anchor_event_id", "anchor_source_sha256", "anchor_measured_at")]
    level = Decimal(display["value_ft3"])
    if not level.is_finite() or level < 0:
        return prior
    total = Decimal(prior["total"]) if prior else Decimal(0)
    state = "baseline"
    if prior:
        previous_at = datetime.fromisoformat(prior["at"])
        seconds = Decimal(str((stamp-previous_at).total_seconds()))
        if seconds <= 0 or display["event_id"] <= prior["event"]:
            return prior
        delta = level - Decimal(prior["level"])
        # Absolute motion keeps an anchor only while it can propagate every
        # intervening dial observation. A recovered register starts a new anchor.
        if (identity == prior["identity"] and seconds <= max_age
                and 0 <= delta <= seconds*Decimal(str(rate))):
            total += delta
            state = "tracking"
        else:
            state = "new_baseline"
    return dict(identity=identity, at=display["measured_at"], event=display["event_id"], sha=display["source_sha256"],
                level=str(level), total=str(total), status=state,
                since=prior["since"] if prior else display["measured_at"])


def payload(record):
    return dict(value_ft3=record["total"] if record["status"]!="new_baseline" else None,
                measured_at=record["at"], event_id=record["event"], since=record["since"],
                status=record["status"], coverage="supported photo intervals only")
