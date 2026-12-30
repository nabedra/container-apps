//! Replicated sandbox state. Only the assigned machine at the issued incarnation
//! and decision version can complete an operation. Running a command is never a log entry.
pub(crate) mod network;
mod reports;
mod requests;
pub(crate) mod worker;

use super::{StateReader, apply::Ctx, db};
use crate::contract::{normalize, wire};
use crate::types::*;
use crate::{Error, Result};
use rusqlite::{Connection, OptionalExtension, params};
use serde::de::DeserializeOwned;
use serde_json::{Value, json};

const KIND: &str = "sandboxes";
const FORMAT: &str = "sandbox_format";
const FIRST: &str = "1.3.0";

// Subscriptions can be deployed before the first sandbox. Older controllers
// reject these patterns, so they need the same version gate as the events.
fn uses_sandboxes(kind: DeclKind, spec: &Value) -> bool {
    let field = match kind {
        DeclKind::Sandboxes => return true,
        DeclKind::Cron => "on",
        DeclKind::Webhook => "events",
        DeclKind::App => "handlers",
        _ => return false,
    };
    spec[field].as_array().is_some_and(|patterns| {
        patterns.iter().any(|entry| {
            let pattern = if kind == DeclKind::App {
                &entry["event"]
            } else {
                entry
            };
            pattern.as_str().is_some_and(|s| s.starts_with("sandbox."))
        })
    })
}

pub(crate) fn needs_support(command: &Command) -> bool {
    match command {
        Command::Sandbox { .. }
        | Command::PutLink {
            sandbox: Some(_), ..
        }
        | Command::RemoveDecl {
            kind: DeclKind::Sandboxes,
            ..
        } => true,
        Command::DeployResources { batch } | Command::Redeploy { batch, .. } => batch
            .resources
            .iter()
            .any(|(kind, decl)| uses_sandboxes(*kind, &decl.declared)),
        Command::PutToken { grant, .. } | Command::ClaimPlacement { grant, .. } => {
            grant.scope == wire::Scope::Sandbox
        }
        Command::Batch { commands } => commands.iter().any(needs_support),
        Command::InfrastructureAction { command, .. } => needs_support(command),
        _ => false,
    }
}

fn require(c: &Connection) -> Result<()> {
    if db::meta_get(c, FORMAT)? == 0 && !super::update::supports(c, FIRST)? {
        return Err(Error::conflict(
            "sandboxes require every controller and worker to finish updating to nca 1.3.0 or later",
        ));
    }
    Ok(())
}

pub(super) fn activate(c: &Connection) -> Result<()> {
    if db::meta_get(c, FORMAT)? == 0 {
        require(c)?;
        db::meta_set(c, FORMAT, 1)?;
    }
    Ok(())
}

pub(super) fn check_reader(c: &Connection, info: &MachineInfo) -> Result<()> {
    if !crate::update::release::compare(&info.daemon_version, FIRST).is_some_and(|o| o.is_ge())
        && db::meta_get(c, FORMAT)? != 0
    {
        return Err(Error::conflict(
            "this cluster uses sandboxes and requires nca 1.3.0 or later",
        ));
    }
    Ok(())
}

pub(super) fn authorize_replay(
    c: &Connection,
    command: &Command,
    token: &TokenId,
    now: Millis,
) -> Result<()> {
    match command {
        Command::Sandbox { op } => match op.as_ref() {
            SandboxOp::Request { actor, .. } if actor == token => {
                super::tokens::sandbox_grant(c, actor, now)?;
            }
            _ => {
                return Err(Error::forbidden(
                    "sandbox request needs the caller's own key",
                ));
            }
        },
        Command::Batch { commands } => {
            for cmd in commands {
                authorize_replay(c, cmd, token, now)?;
            }
        }
        _ => {}
    }
    Ok(())
}

pub(crate) fn config(c: &Connection) -> Result<wire::Sandboxes> {
    Ok(match super::decl::decl_row(c, KIND, KIND)? {
        Some(row) => wire::from_value(&row.declared)?,
        None => wire::Sandboxes::default(),
    })
}

/// An exact app route must never receive a private link or a service cookie.
/// Reserve only the name-port labels, leaving other app domains alone.
pub(super) fn check_route(domain: &str, host: &str) -> Result<()> {
    let host = host.trim_end_matches('.').to_ascii_lowercase();
    if sandbox_address(&host).is_some_and(|(_, _, suffix)| suffix == domain) {
        return Err(Error::conflict(format!(
            "the app route {host} overlaps a sandbox address"
        )));
    }
    Ok(())
}

pub(super) fn deploy(ctx: &Ctx<'_>, id: &str, declared: &Value) -> Response {
    use super::decl::{change, decl_row, write_decl_row};
    use super::deploy::{
        append_revision, bump_cluster_revision, cluster_revision, record_deployment,
    };
    if id != KIND {
        return Err(Error::invalid("use the cluster declaration sandboxes"));
    }
    let spec: wire::Sandboxes = wire::from_value(declared)?;
    let n = normalize::sandboxes(&spec)?;
    let stored = decl_row(ctx.c, KIND, KIND)?;
    let (revision, action, changes) = if stored.as_ref().is_some_and(|s| s.hash == n.hash) {
        (
            cluster_revision(ctx.c)?,
            wire::DeploymentAction::Unchanged,
            Vec::new(),
        )
    } else {
        if let Some(domain) = &spec.domain {
            let mut query = ctx.c.prepare_cached(
                "SELECT DISTINCT json_extract(spec,'$.domain') FROM resource WHERE kind='route'",
            )?;
            for host in query.query_map([], |r| r.get::<_, String>(0))? {
                check_route(domain, &host?)?;
            }
        }
        if config(ctx.c)?.store != spec.store && ctx.c.query_row(
            "SELECT EXISTS(SELECT 1 FROM sandbox WHERE json_extract(record,'$.copied_at') IS NOT NULL
                 OR json_extract(record,'$.generation') IS NOT NULL
                 OR json_extract(record,'$.task.kind')='save')
             OR EXISTS(SELECT 1 FROM sandbox_snapshot WHERE json_extract(record,'$.stored'))",[],|r|r.get::<_,bool>(0))? {
            return Err(Error::conflict("the current store still holds sandbox disks"));
        }
        let revision = bump_cluster_revision(ctx)?;
        write_decl_row(ctx.c, KIND, KIND, &n.declared, &n.hash, revision)?;
        append_revision(ctx, KIND, KIND, revision, &n.declared, &StoredPins::new())?;
        let action = if stored.is_some() {
            wire::DeploymentAction::Updated
        } else {
            wire::DeploymentAction::Created
        };
        let changes = change(
            KIND,
            KIND,
            stored.as_ref().map(|s| &s.declared),
            Some(&n.declared),
        );
        (revision, action, changes)
    };
    let id = record_deployment(ctx, KIND, KIND, revision, &[])?;
    Ok(Outcome::Deployment {
        deployment: serde_json::to_value(wire::Deployment {
            id,
            kind: wire::DeploymentKind::Sandboxes,
            resource_id: KIND.into(),
            app_id: None,
            revision,
            action,
            changes,
        })?,
    })
}

fn one<T: DeserializeOwned>(c: &Connection, sql: &str, key: &str) -> Result<Option<T>> {
    let v = c
        .prepare_cached(sql)?
        .query_row([key], |r| r.get::<_, String>(0))
        .optional()?;
    Ok(v.map(|raw| serde_json::from_str(&raw)).transpose()?)
}

fn rows<T: DeserializeOwned>(c: &Connection, sql: &str) -> Result<Vec<T>> {
    let mut statement = c.prepare_cached(sql)?;
    let rows = statement.query_map([], |r| r.get::<_, String>(0))?;
    rows.map(|row| Ok(serde_json::from_str(&row?)?)).collect()
}

pub(super) fn by_id(c: &Connection, id: &str) -> Result<Option<SandboxRecord>> {
    one(c, "SELECT record FROM sandbox WHERE id=?1", id)
}

pub(super) fn snapshot_by_id(c: &Connection, id: &str) -> Result<Option<SandboxSnapshot>> {
    one(c, "SELECT record FROM sandbox_snapshot WHERE id=?1", id)
}

pub(crate) fn all(c: &Connection) -> Result<Vec<SandboxRecord>> {
    rows(c, "SELECT record FROM sandbox ORDER BY id")
}

pub(crate) fn snapshots(c: &Connection) -> Result<Vec<SandboxSnapshot>> {
    rows(c, "SELECT record FROM sandbox_snapshot ORDER BY id")
}

fn matches(labels: &Labels, required: &Labels) -> bool {
    required.iter().all(|(k, v)| labels.get(k) == Some(v))
}

fn named(c: &Connection, name: &str, labels: &Labels) -> Result<Option<SandboxRecord>> {
    Ok(
        one::<SandboxRecord>(c, "SELECT record FROM sandbox WHERE name=?1", name)?
            .filter(|s| matches(&s.spec.labels, labels)),
    )
}

fn snapshot(c: &Connection, name: &str, labels: &Labels) -> Result<SandboxSnapshot> {
    one::<SandboxSnapshot>(c, "SELECT record FROM sandbox_snapshot WHERE name=?1", name)?
        .filter(|s| matches(&s.labels, labels))
        .ok_or_else(|| Error::not_found("sandbox snapshot"))
}

impl StateReader {
    pub(crate) fn sandbox_format_active(&self) -> Result<bool> {
        self.read(|c| Ok(db::meta_get(c, FORMAT)? != 0))
    }

    pub fn ensure_sandbox_support(&self) -> Result<()> {
        self.read(require)
    }
    pub fn sandbox_config(&self) -> Result<wire::Sandboxes> {
        self.read(config)
    }
    pub fn sandbox(&self, name: &str, labels: &Labels) -> Result<Option<SandboxRecord>> {
        self.read(|c| named(c, name, labels))
    }
    pub fn sandboxes(&self, labels: &Labels) -> Result<Vec<SandboxRecord>> {
        self.read(|c| {
            let mut list = all(c)?;
            list.retain(|s| matches(&s.spec.labels, labels));
            list.sort_by(|a, b| a.name.cmp(&b.name));
            Ok(list)
        })
    }
    pub fn sandbox_snapshots(&self, labels: &Labels) -> Result<Vec<SandboxSnapshot>> {
        self.read(|c| {
            let mut list = snapshots(c)?;
            list.retain(|s| matches(&s.labels, labels));
            list.sort_by(|a, b| a.name.cmp(&b.name));
            Ok(list)
        })
    }
}

fn result(s: SandboxRecord) -> Response {
    Ok(Outcome::Sandbox {
        sandbox: Box::new(s),
    })
}

fn event(ctx: &Ctx<'_>, s: &SandboxRecord, kind: &str) -> Result<()> {
    ctx.event(
        kind,
        json!({"id":s.id,"name":s.name,"labels":s.spec.labels,"machine":s.machine,
        "state":s.state,"incarnation":s.incarnation,"cpu":s.spec.cpu,"memory":s.spec.memory,
        "disk":s.spec.disk}),
    )?;
    Ok(())
}

/// Split the metering interval only at a change in the actual reservation.
fn store(ctx: &Ctx<'_>, mut s: SandboxRecord, kind: Option<&str>) -> Response {
    let old = by_id(ctx.c, &s.id)?;
    let change =
        old.as_ref().map(|r| (r.machine, r.reservation())) != Some((s.machine, s.reservation()));
    if change {
        super::usage::settle_sandbox(ctx, &s.id)?;
        if let Some(machine) = s.machine {
            let q = s.reservation();
            ctx.c.execute(
                "INSERT INTO sandbox_holding(id,machine,labels,cpu_milli,memory_bytes,disk_bytes,metered_at)
                 VALUES(?1,?2,?3,?4,?5,?6,?7)
                 ON CONFLICT(id) DO UPDATE SET machine=excluded.machine,cpu_milli=excluded.cpu_milli,
                 memory_bytes=excluded.memory_bytes,disk_bytes=excluded.disk_bytes,
                 metered_at=MAX(metered_at,excluded.metered_at)",
                 params![s.id,machine.to_string(),serde_json::to_string(&s.spec.labels)?,db::i(q.cpu_milli),
                    db::i(q.memory_bytes),db::i(q.disk_bytes),ctx.at])?;
        } else if old.is_some() {
            ctx.c
                .execute("DELETE FROM sandbox_holding WHERE id=?1", [&s.id])?;
        }
    }
    if let Some(old) = old
        && old.ip != s.ip
    {
        release_ip(ctx, &old)?;
    }
    s.version = ctx.idx;
    ctx.c.execute(
        "INSERT INTO sandbox(id,name,record) VALUES(?1,?2,?3)
        ON CONFLICT(id) DO UPDATE SET record=excluded.record",
        params![s.id, s.name, serde_json::to_string(&s)?],
    )?;
    if let Some(kind) = kind {
        event(ctx, &s, kind)?;
    }
    result(s)
}

fn release_ip(ctx: &Ctx<'_>, s: &SandboxRecord) -> Result<()> {
    if let (Some(ip), Some(machine)) = (s.ip, s.machine) {
        ctx.c.execute(
            "INSERT OR REPLACE INTO released_address(machine,ip,released_ms) VALUES(?1,?2,?3)",
            params![machine.to_string(), ip.to_string(), ctx.at],
        )?;
    }
    Ok(())
}

fn delete(ctx: &Ctx<'_>, s: &SandboxRecord) -> Response {
    super::usage::settle_sandbox(ctx, &s.id)?;
    release_ip(ctx, s)?;
    ctx.c
        .execute("DELETE FROM sandbox_holding WHERE id=?1", [&s.id])?;
    ctx.c.execute("DELETE FROM sandbox WHERE id=?1", [&s.id])?;
    event(ctx, s, event_type::SANDBOX_REMOVED)?;
    Ok(Outcome::Done)
}

fn forking(c: &Connection, id: &str) -> Result<bool> {
    Ok(c.query_row(
        "SELECT EXISTS(SELECT 1 FROM sandbox WHERE json_extract(record,'$.fork_of')=?1)",
        [id],
        |r| r.get(0),
    )?)
}

fn remove(ctx: &Ctx<'_>, mut s: SandboxRecord) -> Response {
    if s.state == SandboxState::Removing {
        return result(s);
    }
    if forking(ctx.c, &s.id)? || s.task.is_some() {
        return Err(Error::conflict("a sandbox operation is still in progress"));
    }
    if s.machine.is_none() {
        return delete(ctx, &s);
    }
    s.stopping_vm = s.holds_cpu();
    s.evicting = false;
    s.state = SandboxState::Removing;
    s.reason = None;
    store(ctx, s, Some(event_type::SANDBOX_REMOVING))
}

pub(super) fn apply(ctx: &Ctx<'_>, op: &SandboxOp) -> Response {
    match op {
        SandboxOp::Request {
            actor,
            action,
            expected_id,
        } => {
            let grant = super::tokens::sandbox_grant(ctx.c, actor, ctx.at)?;
            requests::request(ctx, grant.as_ref(), action, expected_id.as_deref())
        }
        SandboxOp::Place { id, version, .. }
        | SandboxOp::Waiting { id, version, .. }
        | SandboxOp::Expire { id, version }
        | SandboxOp::Evict { id, version }
        | SandboxOp::Report { id, version, .. } => {
            let Some(s) = by_id(ctx.c, id)?.filter(|s| s.version == *version) else {
                return Ok(Outcome::Ignored);
            };
            // Acknowledgements do not echo user input across the peer API.
            reports::apply(ctx, s, op).map(|result| match result {
                Outcome::Sandbox { .. } => Outcome::Done,
                other => other,
            })
        }
    }
}

pub(super) use reports::machine_removed;

/// Backup recovery replaces the machine group. No assignment, memory image
/// or address of a former member may be sent to a new one.
pub(crate) fn restored(c: &Connection) -> Result<()> {
    c.execute_batch(super::schema::SANDBOXES)?;
    c.execute("DELETE FROM sandbox_holding", [])?;
    for mut saved in snapshots(c)? {
        if !saved.has_copy() {
            c.execute("DELETE FROM sandbox_snapshot WHERE id=?1", [&saved.id])?;
        } else {
            saved.machines.clear();
            c.execute(
                "UPDATE sandbox_snapshot SET record=?2 WHERE id=?1",
                params![saved.id, serde_json::to_string(&saved)?],
            )?;
        }
    }
    for mut s in all(c)? {
        if s.state == SandboxState::Removing {
            c.execute("DELETE FROM sandbox WHERE id=?1", [&s.id])?;
            continue;
        }
        let lost_source = s.fork_of.is_some()
            || match &s.snapshot_id {
                Some(id) => snapshot_by_id(c, id)?.is_none(),
                None => false,
            };
        s.restore = s.has_copy();
        s.evicting = false;
        if lost_source || (s.machine.is_some() && !s.restore) {
            s.state = SandboxState::Failed;
            s.reason = Some("the disk was on a machine outside the restored cluster".into());
            s.fork_of = None;
            s.snapshot_id = None;
        } else if s.state != SandboxState::Asleep && s.state != SandboxState::Failed {
            s.state = SandboxState::Pending;
        }
        s.machine = None;
        s.ip = None;
        s.task = None;
        s.version = 0;
        c.execute(
            "UPDATE sandbox SET record=?2 WHERE id=?1",
            params![s.id, serde_json::to_string(&s)?],
        )?;
    }
    Ok(())
}
