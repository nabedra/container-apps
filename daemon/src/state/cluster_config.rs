//! Owner: P0 (foundation; P6 and P10 add their keys in the marked region). Cluster-wide
//! settings committed through Raft (`cluster_config` table, change-map 2.2): `admin_sans`
//! (v2.md §3.4), the capacity and idle timings (P6) and the usage retention (P10).

use super::apply::Ctx;
use crate::error::{Error, Result};
use crate::types::*;
use rusqlite::{Connection, OptionalExtension, params};
use serde_json::Value;

pub const ADMIN_SANS: &str = "admin_sans";
// extend here: P6
pub const CAPACITY_GRACE: &str = "capacity_grace";
pub const CAPACITY_REPEAT: &str = "capacity_repeat";
pub const IDLE_AFTER: &str = "idle_after";
// extend here: P10
pub const USAGE_RETENTION_DAYS: &str = "usage_retention_days";

/// `SetClusterConfig`: replaces one key. `null` deletes it (the node default applies again).
pub(crate) fn set(ctx: &Ctx<'_>, key: &str, value: &Value) -> Response {
    check(key, value)?;
    if value.is_null() {
        ctx.c
            .execute("DELETE FROM cluster_config WHERE key = ?1", [key])?;
    } else {
        ctx.c.execute(
            "INSERT INTO cluster_config (key, value) VALUES (?1, ?2)
             ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            params![key, serde_json::to_string(value)?],
        )?;
    }
    Ok(Outcome::Done)
}

fn check(key: &str, value: &Value) -> Result<()> {
    if value.is_null() {
        return match key {
            ADMIN_SANS | CAPACITY_GRACE | CAPACITY_REPEAT | IDLE_AFTER | USAGE_RETENTION_DAYS => {
                Ok(())
            }
            _ => Err(Error::invalid(format!("unknown cluster setting {key:?}"))),
        };
    }
    match key {
        ADMIN_SANS => {
            let ok = value
                .as_array()
                .is_some_and(|a| a.iter().all(|s| s.as_str().is_some_and(|s| !s.is_empty())));
            if !ok {
                return Err(Error::invalid("admin_sans must be a list of names"));
            }
        }
        CAPACITY_GRACE | CAPACITY_REPEAT | IDLE_AFTER | USAGE_RETENTION_DAYS => {
            if !value.as_u64().is_some_and(|n| n > 0) {
                return Err(Error::invalid(format!("{key} must be a positive integer")));
            }
        }
        _ => return Err(Error::invalid(format!("unknown cluster setting {key:?}"))),
    }
    Ok(())
}

/// The committed value of `key`, if any.
pub fn get(conn: &Connection, key: &str) -> Result<Option<Value>> {
    let raw: Option<String> = conn
        .query_row(
            "SELECT value FROM cluster_config WHERE key = ?1",
            [key],
            |r| r.get(0),
        )
        .optional()?;
    raw.map(|s| serde_json::from_str(&s).map_err(Error::internal))
        .transpose()
}
