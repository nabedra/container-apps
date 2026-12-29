//! (1.2.12) The connections and volumes that only an older version of an app uses: its newest
//! declaration has them no more. They stay for as long as a pod of that version runs or can come
//! back ([`steps::needed`]): during the steps of a rollout, while the version before is kept, and
//! after a failure. Then the connection closes, and the volume goes or is retained, as declared.

use super::apply::Ctx;
use super::{db, deploy, steps};
use crate::Result;
use crate::types::*;
use rusqlite::{Connection, params};

/// The newest declaration of `app` does not have `name` any more. Whether [`release`] decides about
/// it, which whoever writes the declaration calls last. Else the caller deletes it.
pub(super) fn hold(c: &Connection, app: &str, kind: Kind, name: &str) -> Result<bool> {
    if !steps::known(c)? {
        return Ok(false);
    }
    c.prepare_cached("INSERT OR IGNORE INTO held_resource (app, kind, name) VALUES (?1, ?2, ?3)")?
        .execute(params![app, kind.as_str(), name])?;
    Ok(true)
}

/// The newest declaration of `app` has `name` (again).
pub(super) fn declared(c: &Connection, app: &str, kind: Kind, name: &str) -> Result<()> {
    c.prepare_cached("DELETE FROM held_resource WHERE app = ?1 AND kind = ?2 AND name = ?3")?
        .execute(params![app, kind.as_str(), name])?;
    Ok(())
}

pub(super) fn is_held(c: &Connection, app: &str, kind: Kind, name: &str) -> Result<bool> {
    Ok(c.prepare_cached(
        "SELECT EXISTS(SELECT 1 FROM held_resource WHERE app = ?1 AND kind = ?2 AND name = ?3)",
    )?
    .query_row(params![app, kind.as_str(), name], |r| r.get(0))?)
}

/// After every entry that touched `app`: what no version of it uses any more goes.
pub(super) fn release(ctx: &Ctx<'_>, app: &str) -> Result<()> {
    let held: Vec<(String, String)> = {
        let mut st = ctx.c.prepare_cached(
            "SELECT kind, name FROM held_resource WHERE app = ?1 ORDER BY kind, name",
        )?;
        let rows = st.query_map([app], |r| Ok((r.get(0)?, r.get(1)?)))?;
        rows.collect::<rusqlite::Result<_>>()?
    };
    if held.is_empty() {
        return Ok(());
    }
    let versions = steps::needed(ctx.c, app)?;
    for (kind, name) in held {
        let volume = kind == Kind::Volume.as_str();
        let used = versions.iter().any(|v| match volume {
            true => v.pod.mounts.iter().any(|m| m.volume == name),
            false => v.grants.contains(&name),
        });
        if used {
            continue;
        }
        if volume {
            declared(ctx.c, app, Kind::Volume, &name)?;
            if let Some(row) = db::get_resource(ctx.c, Kind::Volume, app, &name)? {
                deploy::drop_volume(ctx, app, row)?;
            }
        } else {
            declared(ctx.c, app, Kind::Connection, &name)?;
            db::delete_resource_row(ctx.c, Kind::Connection, "", &name)?;
        }
    }
    Ok(())
}

pub(super) fn removed(c: &Connection, app: &str) -> Result<()> {
    c.execute("DELETE FROM held_resource WHERE app = ?1", [app])?;
    Ok(())
}

/// `target` is removed by force: no older version of another app connects to it any more either.
pub(super) fn disconnect(c: &Connection, target: &str) -> Result<()> {
    steps::disconnect(c, target)?;
    let held: Vec<(String, String)> = {
        let mut st = c.prepare(
            "SELECT h.app, h.name FROM held_resource h
             JOIN resource r ON r.kind = 'connection' AND r.app = '' AND r.name = h.name
             WHERE h.kind = 'connection' AND json_extract(r.spec, '$.target') = ?1
             ORDER BY h.app, h.name",
        )?;
        let rows = st.query_map([target], |r| Ok((r.get(0)?, r.get(1)?)))?;
        rows.collect::<rusqlite::Result<_>>()?
    };
    for (app, name) in held {
        declared(c, &app, Kind::Connection, &name)?;
        db::delete_resource_row(c, Kind::Connection, "", &name)?;
    }
    Ok(())
}

/// Whether `source` connects to `target` only for an older version of it.
pub(super) fn only_before(c: &Connection, source: &str, target: &str) -> Result<bool> {
    Ok(c.prepare_cached(
        "SELECT NOT EXISTS(
             SELECT 1 FROM resource r
             WHERE r.kind = 'connection' AND json_extract(r.spec, '$.target') = ?2
               AND json_extract(r.spec, '$.source') = ?1
               AND NOT EXISTS (SELECT 1 FROM held_resource h
                               WHERE h.app = ?1 AND h.kind = 'connection' AND h.name = r.name))",
    )?
    .query_row([source, target], |r| r.get(0))?)
}
