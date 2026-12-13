//! Owner: P2a. Validation and normalization of `Cron` (v2.md §7.3; plan `crons.md`).
//!
//! Order in which failures are reported: `cron_id`, `pod_spec` (as for apps), `schedule`
//! (its form), `timezone` (a known IANA name), then a cron expression that never occurs in
//! that zone (at `schedule`), then `timezone` other than `"UTC"` for a schedule that is not a
//! cron expression, `app_id`, `timeout`, `labels`. An `app_id` naming an existing app is checked at commit by
//! the state machine.

use super::{bad, dns_label, labels, pod_spec};
use crate::error::Result;
use crate::v2::{units, wire};
use serde_json::{Map, Value};

/// The shortest interval (plan: minimum `"1m"`).
pub const MIN_INTERVAL_MS: u64 = 60_000;

/// A parsed `schedule`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Schedule {
    /// Manual runs only.
    Manual,
    /// Every `ms`, anchored to the Unix epoch.
    Interval(u64),
    /// A five-field cron expression, single-spaced.
    Cron(String),
}

/// Parses and checks `schedule` (`path` names it in errors).
pub fn schedule(path: &str, s: Option<&str>) -> Result<Schedule> {
    let Some(s) = s else {
        return Ok(Schedule::Manual);
    };
    let fields: Vec<&str> = s.split_whitespace().collect();
    if fields.len() > 1 {
        if fields.len() != 5 {
            return Err(bad(
                path,
                format!(
                    "{s:?} is not a five-field cron expression (minute hour day-of-month month day-of-week), e.g. \"0 3 * * *\""
                ),
            ));
        }
        let expr = fields.join(" ");
        // The grammar of v2.md §7.3 is the scheduler's own (`jobs`), so what is accepted here
        // is exactly what the scheduler evaluates; its message names the field and the reason.
        crate::jobs::validate(&expr, "UTC").map_err(|e| {
            bad(
                path,
                format!(
                    "{expr:?} is not a valid cron expression (minute hour day-of-month month day-of-week): {}",
                    e.message
                ),
            )
        })?;
        return Ok(Schedule::Cron(expr));
    }
    let interval_form = || {
        bad(
            path,
            format!(
                "{s:?} is neither an interval (a whole number with unit s, m, h or d, e.g. \"5m\") nor a five-field cron expression"
            ),
        )
    };
    let b = s.as_bytes();
    let unit_ok = matches!(b.last(), Some(b's' | b'm' | b'h' | b'd'));
    let digits = &s[..s.len().saturating_sub(1)];
    if !unit_ok
        || digits.is_empty()
        || digits.starts_with('0')
        || !digits.bytes().all(|c| c.is_ascii_digit())
    {
        return Err(interval_form());
    }
    let ms = units::parse_duration_ms(s).map_err(|_| interval_form())?;
    if ms < MIN_INTERVAL_MS {
        return Err(bad(path, format!("interval {s:?} is shorter than 1m")));
    }
    Ok(Schedule::Interval(ms))
}

/// Refuses a cron expression that never occurs (`0 0 30 2 *`, EDGE-010). The check asks the
/// scheduler's own calendar (`jobs::next_after`: the expression in `timezone`, with its
/// daylight-saving rules) for the next occurrence after now, so validation and scheduling
/// cannot disagree. The search is bounded by that calendar (the `cron` crate stops at the
/// year 2100, and a search looks at a bounded number of matching local times); an
/// expression that occurs only in leap years (`0 0 29 2 *`) has an occurrence in it.
fn occurs(path: &str, expr: &str, timezone: &str) -> Result<()> {
    let now = crate::types::now_ms();
    match crate::jobs::next_after(expr, timezone, now) {
        Ok(Some(_)) => Ok(()),
        Ok(None) => Err(bad(
            path,
            format!(
                "{expr:?} never occurs: no date and time matches it{}",
                if timezone == "UTC" {
                    String::new()
                } else {
                    format!(" in time zone {timezone}")
                }
            ),
        )),
        Err(e) => Err(bad(
            path,
            format!("{expr:?} cannot be evaluated: {}", e.message),
        )),
    }
}

/// Checks every state-independent rule of `spec`.
pub fn validate(spec: &wire::Cron) -> Result<()> {
    normalized(spec).map(|_| ())
}

/// The canonical declaration: defaults filled, the pod spec normalized, an interval written
/// in its largest exact unit (`"300s"` -> `"5m"`) and a cron expression single-spaced
/// (v2.md §8.6), `labels` sorted.
pub fn normalized(spec: &wire::Cron) -> Result<Value> {
    dns_label("cron_id", &spec.cron_id, "cron id")?;
    let pod = pod_spec("pod_spec", &spec.pod_spec)?;
    let sched = schedule("schedule", spec.schedule.as_deref())?;
    let tz: chrono_tz::Tz = spec.timezone.parse().map_err(|_| {
        bad(
            "timezone",
            format!(
                "unknown time zone {:?}: use an IANA name such as \"Europe/Madrid\" or \"UTC\"",
                spec.timezone
            ),
        )
    })?;
    if let Schedule::Cron(expr) = &sched {
        // Decision 63: whether the expression occurs depends on `schedule` and `timezone`, so
        // it is checked after the own rules of both and reported at the earlier, `schedule`.
        occurs("schedule", expr, tz.name())?;
    }
    if tz.name() != "UTC" && !matches!(sched, Schedule::Cron(_)) {
        return Err(bad(
            "timezone",
            "a time zone applies only to a cron expression; intervals and manual crons use \"UTC\"",
        ));
    }
    if let Some(a) = &spec.app_id {
        dns_label("app_id", a, "app id")?;
    }
    if spec.timeout == Some(0) {
        return Err(bad(
            "timeout",
            "must be greater than 0, or null for no timeout",
        ));
    }
    let labels = labels("labels", &spec.labels)?;

    let mut m = Map::new();
    if !matches!(spec.overlap.as_str(), "allow" | "skip") {
        return Err(bad("overlap", "expected skip or allow"));
    }
    let mut on = spec.on.clone();
    on.sort();
    m.insert(
        "connects_to".into(),
        serde_json::to_value(&spec.connects_to)?,
    );
    m.insert("on".into(), serde_json::to_value(on)?);
    m.insert("infrastructure".into(), Value::from(spec.infrastructure));
    m.insert("overlap".into(), Value::from(spec.overlap.clone()));
    m.insert("cron_id".into(), Value::String(spec.cron_id.clone()));
    m.insert("pod_spec".into(), pod);
    m.insert(
        "schedule".into(),
        match &sched {
            Schedule::Manual => Value::Null,
            Schedule::Interval(ms) => Value::String(units::format_duration_ms(*ms)),
            Schedule::Cron(expr) => Value::String(expr.clone()),
        },
    );
    m.insert("timezone".into(), Value::String(tz.name().to_string()));
    m.insert(
        "app_id".into(),
        spec.app_id.clone().map_or(Value::Null, Value::String),
    );
    m.insert("retries".into(), Value::from(spec.retries));
    m.insert(
        "timeout".into(),
        spec.timeout.map_or(Value::Null, Value::from),
    );
    m.insert("labels".into(), labels);
    Ok(Value::Object(m))
}
