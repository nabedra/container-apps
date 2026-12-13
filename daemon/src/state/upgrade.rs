//! Offline 1.1 state conversion. The caller owns a private staged transaction.
//! Never deploy, append events, resolve images or execute provider commands here.
use super::{batch, db, decl_cron, deploy, responders, volumes_v2};
use crate::types::{AppDeclRow, InstanceId, Kind, StoredPins, Volume, VolumeScope, VolumeType};
use crate::v2::{normalize, validate, wire};
use crate::{Error, Result, v3};
use rusqlite::{Connection, OptionalExtension, params};
use serde::Deserialize;
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};

#[derive(Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
struct Review {
    crons: BTreeMap<String, CronReview>,
    handlers: BTreeMap<String, HandlerReview>,
    webhooks: BTreeMap<String, bool>,
    local_disks: BTreeMap<String, Home>,
    history: BTreeMap<String, HistoricalJob>,
    discard_ignored: BTreeSet<String>,
}

#[derive(Default, Deserialize)]
#[serde(deny_unknown_fields)]
struct CronReview {
    timeout_ms: Option<u64>,
    connects_to: Option<Vec<String>>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct HandlerReview {
    id: String,
    incarnation: u64,
    revision: u64,
    infrastructure: bool,
    paused: bool,
    connects_to: Vec<String>,
    on: Option<Vec<String>>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Home {
    machine: String,
    incarnation: u64,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct HistoricalJob {
    id: String,
    incarnation: u64,
    revision: u64,
}

#[derive(Default, serde::Serialize)]
struct Report {
    blockers: Vec<String>,
    mappings: Vec<Value>,
    local_disks: Vec<Value>,
    external_volumes: Vec<Value>,
    ignored: Vec<Value>,
    legacy_runs: Vec<Value>,
    controller_reservation: Value,
    preserved: BTreeMap<String, Value>,
}

impl Report {
    fn discard(&mut self, review: &mut Review, field: String, default: bool) {
        let reviewed = review.discard_ignored.remove(&field);
        if !default && !reviewed {
            self.blockers
                .push(format!("review non-default {field} in discard_ignored"));
        }
        self.ignored
            .push(json!({"field":field,"default":default,"reviewed":reviewed}));
    }

    fn job_fields(&mut self, review: &mut Review, key: &str, pod: &wire::PodSpec) {
        for (field, default) in [
            ("port", pod.port == 8080),
            ("health", pod.health.is_none()),
            ("metrics_port", pod.metrics_port.is_none()),
        ] {
            self.discard(review, format!("{key}/{field}"), default);
        }
    }

    fn check(&mut self, c: &Connection, sql: &str, reason: &str) -> Result<()> {
        let count: i64 = c.query_row(sql, [], |r| r.get(0))?;
        if count > 0 {
            self.blockers.push(format!("{reason} ({count})"));
        }
        Ok(())
    }
}

fn quiescent(c: &Connection, r: &mut Report) -> Result<()> {
    // Wildcards in 1.1 select current events only. Legacy internal events
    // such as volume.created never advance a handler cursor.
    c.execute_batch("CREATE TEMP TABLE upgrade_events(type TEXT PRIMARY KEY)")?;
    for event in crate::types::event_type::CURRENT {
        c.execute("INSERT INTO upgrade_events VALUES(?1)", [event])?;
    }
    for (sql,reason) in [
        ("SELECT count(*) FROM run WHERE NOT done","finish or cancel outstanding runs"),
        ("SELECT count(*) FROM cron_run WHERE state NOT IN ('failed','cancelled','succeeded')","unfinished cron history"),
        ("SELECT count(*) FROM handler_cursor WHERE run IS NOT NULL","handler still owns a run"),
        ("SELECT count(*) FROM handler_delivery WHERE state='pending'","unfinished handler delivery"),
        ("SELECT count(*) FROM handler h LEFT JOIN handler_cursor s ON h.app=s.app
          WHERE s.seq IS NULL OR EXISTS (SELECT 1 FROM event e JOIN upgrade_events u USING(type)
            WHERE e.seq>MAX(h.since,s.seq) AND e.type GLOB h.event)","drain undelivered handler events in 1.1"),
        ("SELECT count(*) FROM webhook_claim","outstanding webhook claims"),
        ("SELECT count(*) FROM webhook_delivery WHERE state='pending'","unfinished webhook delivery"),
        ("SELECT count(*) FROM decl d LEFT JOIN webhook_cursor w ON d.id=w.webhook
          WHERE d.kind='webhook' AND (w.seq IS NULL OR EXISTS(
            SELECT 1 FROM json_each(d.declared,'$.events') p JOIN event e ON e.type GLOB p.value
              JOIN upgrade_events u ON u.type=e.type WHERE e.seq>w.seq))",
         "drain undelivered webhook events in 1.1"),
        ("SELECT count(*) FROM token WHERE run IS NOT NULL OR state<>'active'","outstanding attempt credentials or pending tokens"),
        ("SELECT count(*) FROM capacity_request WHERE state IN ('requested','acknowledged')","unfinished capacity requests"),
        ("SELECT count(*) FROM shortage WHERE closed_at IS NULL","unsettled capacity shortages"),
        ("SELECT count(*) FROM drain_episode WHERE finished_at IS NULL","unfinished machine drains"),
        ("SELECT count(*) FROM cell_drain WHERE completed_at IS NULL","unfinished cell drains"),
        ("SELECT count(*) FROM allocation WHERE state<>'active' OR instance NOT GLOB '*/main/*'","unreleased attempts or stopping allocations"),
        ("SELECT count(*) FROM usage_meter WHERE closed=0 AND (released_ms IS NOT NULL OR run IS NOT NULL)","flush outstanding usage meters"),
        ("SELECT count(*) FROM resource r WHERE kind='app' AND NOT EXISTS(SELECT 1 FROM app_decl d WHERE d.app=r.name)","app without 1.1 declaration"),
        ("SELECT count(*) FROM resource r WHERE kind='connection' AND NOT EXISTS(SELECT 1 FROM decl d WHERE d.kind=r.kind AND d.id=r.name)","unmapped legacy connections"),
        ("SELECT count(*) FROM volume_v2 WHERE pending_op IS NOT NULL OR pending_event IS NOT NULL OR pending_since IS NOT NULL OR target_size IS NOT NULL
           OR state NOT IN ('available','detached') OR force OR (removed AND NOT retained)","unfinished provider operations"),
        ("SELECT count(*) FROM volume_v2 WHERE slot NOT BETWEEN 0 AND 4294967295 OR incarnation<=0 OR (machine IS NOT NULL AND machine NOT IN (SELECT id FROM machine))","unknown external owner or slot"),
        ("SELECT count(*) FROM (SELECT external_id FROM volume_v2 WHERE external_id IS NOT NULL GROUP BY external_id HAVING count(*)>1)","ambiguous external disk identity"),
    ] {r.check(c,sql,reason)?;}
    c.execute_batch("DROP TABLE temp.upgrade_events")?;
    Ok(())
}

// Length-delimited SQLite values, in primary-key order. No row contents are
// printed. This includes events, token hashes and encrypted secret versions.
fn inventory(c: &Connection) -> Result<BTreeMap<String, Value>> {
    use rusqlite::types::ValueRef;
    let mut out = BTreeMap::new();
    for table in [
        "machine",
        "machine_identity",
        "machine_overlay",
        "token",
        "secret",
        "secret_version",
        "secret_version_floor",
        "secret_meta",
        "deployment",
        "revision_v2",
        "idempotency",
        "event",
        "allocation",
        "allocation_extra",
        "allocation_secret_pins",
        "generation_digest",
        "pinned_secret",
        "volume_home",
        "volume_v2",
        "observed_volume",
        "handler_cursor",
        "handler_delivery",
        "webhook_cursor",
        "webhook_delivery",
        "webhook_dead_letter",
        "usage_days",
        "usage_meter",
        "usage_run",
        "usage_report",
        "usage_volume",
        "usage_volume_bytes",
        "run",
        "job_run",
        "job_attempt",
    ] {
        let order:String=c.query_row("SELECT group_concat(cid+1,',') FROM (SELECT cid FROM pragma_table_info(?1) WHERE pk>0 ORDER BY pk)",[table],|row|row.get(0))?;
        let mut st = c.prepare(&format!("SELECT * FROM {table} ORDER BY {order}"))?;
        let cols = st.column_count();
        let mut rows = st.query([])?;
        let mut hash = ring::digest::Context::new(&ring::digest::SHA256);
        let mut count = 0u64;
        while let Some(row) = rows.next()? {
            count += 1;
            for i in 0..cols {
                match row.get_ref(i)? {
                    ValueRef::Null => hash.update(&[0]),
                    ValueRef::Integer(n) => {
                        hash.update(&[1]);
                        hash.update(&n.to_le_bytes());
                    }
                    ValueRef::Real(x) => {
                        hash.update(&[2]);
                        hash.update(&x.to_le_bytes());
                    }
                    v @ (ValueRef::Text(s) | ValueRef::Blob(s)) => {
                        hash.update(&[if matches!(v, ValueRef::Text(_)) { 3 } else { 4 }]);
                        hash.update(&(s.len() as u64).to_le_bytes());
                        hash.update(s);
                    }
                }
            }
        }
        out.insert(
            table.into(),
            json!({"rows":count,"sha256":hex::encode(hash.finish())}),
        );
    }
    Ok(out)
}

type Grants = BTreeMap<String, BTreeSet<String>>;

fn connections(c: &Connection, apps: &[AppDeclRow], r: &mut Report) -> Result<Grants> {
    let mut grants = Grants::new();
    let mut st = c.prepare("SELECT id,declared FROM decl WHERE kind='connection' ORDER BY id")?;
    let mut rows = st.query([])?;
    while let Some(row) = rows.next()? {
        let id: String = row.get(0)?;
        let spec: wire::Connection = serde_json::from_str(&row.get::<_, String>(1)?)?;
        let mut directions = vec![(&spec.source, &spec.target)];
        if spec.bidirectional {
            directions.push((&spec.target, &spec.source));
        }
        let mut targets = vec![];
        for (source, target) in directions {
            for name in [source, target] {
                if !apps
                    .iter()
                    .any(|a| a.app == *name && !a.declared["pod_spec"].is_null())
                {
                    r.blockers.push(format!(
                        "connection/{id} refers to missing or handler-only app {name}"
                    ));
                }
            }
            let grant = if spec.protocol == wire::Protocol::Udp {
                format!("{target}/udp")
            } else {
                target.clone()
            };
            grants
                .entry(source.clone())
                .or_default()
                .insert(grant.clone());
            targets.push(json!({"source":source,"connects_to":grant}));
        }
        r.mappings
            .push(json!({"from":format!("connection/{id}"),"to":targets}));
    }
    c.execute("DELETE FROM resource WHERE kind='connection'", [])?;
    c.execute("DELETE FROM decl WHERE kind='connection'", [])?;
    Ok(grants)
}

fn storage(c: &Connection, review: &mut Review, r: &mut Report) -> Result<()> {
    for row in db::list_kind(c, Kind::Volume)? {
        let v: Volume = db::typed(&row)?;
        let key = format!("{}/{}", row.app.as_deref().unwrap_or_default(), row.name);
        let valid = matches!(
            (v.kind, v.scope, v.driver.name.as_str()),
            (
                VolumeType::Ephemeral | VolumeType::Persistent,
                VolumeScope::Pod,
                "local"
            ) | (VolumeType::Persistent, VolumeScope::Pod, "external")
                | (VolumeType::Shared, VolumeScope::App, "nfs")
        );
        if !valid || row.app.as_deref().is_none_or(str::is_empty) || v.name != row.name {
            r.blockers.push(format!("unknown volume backing for {key}"));
        }
    }
    for row in volumes_v2::all_rows(c)? {
        let id = &row.volume_id;
        let driver = if row.persistent() { "external" } else { "nfs" };
        let matches_resource = db::get_resource(c, Kind::Volume, &row.app, &row.name)?
            .is_some_and(|v| v.spec["driver"]["name"] == driver && v.spec["type"] == row.kind);
        let owner = declared_owner(c, &row.app, &row.name)?;
        if !matches_resource
            || row.backing != "external"
            || row
                .external_id
                .as_deref()
                .is_none_or(|s| s.trim().is_empty())
            || row.retained != row.removed
            || owner != (!row.removed).then_some(row.incarnation)
            || (row.persistent()
                && (row.nfs.is_some() || (row.state == "available") != row.machine.is_some()))
            || (!row.persistent()
                && (row.nfs.as_deref().is_none_or(str::is_empty) || row.machine.is_some()))
        {
            r.blockers
                .push(format!("inconsistent backing, slot or ownership for {id}"));
        }
        r.external_volumes.push(json!({"volume_id":id,"app":row.app,"name":row.name,"slot":row.slot,
            "incarnation":row.incarnation,"machine":row.machine,"zone":row.zone,"external_id":row.external_id,
            "type":row.kind,"state":row.state,"retained":row.retained,"pending":row.pending_op}));
    }
    let mut st = c.prepare(
        "SELECT instance,scope,volume,machine FROM volume_home ORDER BY scope,volume,instance",
    )?;
    let mut rows = st.query([])?;
    while let Some(row) = rows.next()? {
        let (raw, app, name, machine): (String, String, String, String) =
            (row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?);
        let Ok(instance) = raw.parse::<InstanceId>() else {
            r.blockers.push(format!("invalid local slot {raw}"));
            continue;
        };
        let slot = instance.ordinal;
        let key = format!("{app}/{name}/{slot}");
        let id = volumes_v2::local_volume_id(&app, &name, Some(slot));
        let owner = declared_owner(c, &app, &name)?;
        let home = review.local_disks.remove(&key);
        let reviewed = home.as_ref().map(|h| h.incarnation);
        let zone: Option<Option<String>> = c
            .query_row(
                "SELECT json_extract(info,'$.facts.zone') FROM machine WHERE id=?1",
                [&machine],
                |q| q.get(0),
            )
            .optional()?;
        r.local_disks.push(json!({"volume_id":id,"app":app,"name":name,"slot":slot,"instance":raw,"machine":machine,
            "zone":zone,"retained":owner.is_none(),"incarnation":reviewed,"declared_incarnation":owner}));
        let valid = db::get_resource(c, Kind::Volume, &app, &name)?.is_some_and(|v| {
            v.spec["type"] == "persistent"
                && v.spec["driver"]["name"] == "local"
                && (owner.is_some() || v.spec["retain"] == true)
        });
        let mismatch: bool = c.query_row(
            "SELECT EXISTS(SELECT 1 FROM allocation WHERE instance=?1 AND machine<>?2
            UNION ALL SELECT 1 FROM volume_v2 WHERE volume_id=?3 OR (app=?4 AND name=?5))",
            params![raw, machine, id, app, name],
            |q| q.get(0),
        )?;
        if !valid
            || mismatch
            || zone.is_none()
            || instance.app != app
            || instance.pod != deploy::MAIN_POD
            || raw != instance.to_string()
        {
            r.blockers
                .push(format!("invalid backing, machine or slot for {key}"));
            continue;
        }
        let Some(home) = home else {
            r.blockers.push(format!(
                "review original incarnation and machine for local_disks/{key}"
            ));
            continue;
        };
        if home.machine != machine
            || home.incarnation == 0
            || home.incarnation > db::u(db::meta_get(c, "incarnation_seq")?)
            || owner.is_some_and(|i| i != home.incarnation)
        {
            r.blockers.push(format!(
                "incorrect original incarnation or machine for local_disks/{key}"
            ));
            continue;
        }
        let known:bool=c.query_row("SELECT EXISTS(
             SELECT 1 FROM app_decl WHERE app=?1 AND incarnation=?2
             UNION ALL SELECT 1 FROM deployment d,json_each(d.targets) t WHERE json_extract(t.value,'$.app')=?1 AND json_extract(t.value,'$.incarnation')=?2)",
             params![app,db::i(home.incarnation)],|q|q.get(0))?;
        if !known {
            r.blockers.push(format!(
                "cannot verify original incarnation for local_disks/{key}"
            ));
            continue;
        }
        c.execute("INSERT INTO local_disk(volume_id,instance,app,name,incarnation,machine,zone,removed_at,legacy_path)
            VALUES(?1,?2,?3,?4,?5,?6,?7,CASE WHEN ?8 THEN (SELECT log_idx FROM applied) END,1)",
            params![id,raw,app,name,db::i(home.incarnation),machine,zone.flatten(),owner.is_none()])?;
    }
    Ok(())
}

fn declared_owner(c: &Connection, app: &str, name: &str) -> Result<Option<u64>> {
    Ok(c.query_row(
        "SELECT incarnation FROM app_decl a,json_each(a.declared,'$.volumes') v
         WHERE app=?1 AND json_extract(v.value,'$.name')=?2",
        params![app, name],
        |r| r.get(0).map(db::u),
    )
    .optional()?)
}

fn app_volumes(
    c: &Connection,
    app: &mut wire::App,
    review: &mut Review,
    r: &mut Report,
) -> Result<()> {
    for (path, v) in &mut app.volumes {
        let key = format!("{}/{}", app.id, v.name);
        let Some((row, _)) = db::get_typed::<Volume>(c, Kind::Volume, &app.id, &v.name)? else {
            r.blockers
                .push(format!("missing recorded backing for volume/{key}"));
            continue;
        };
        if row.driver.config.get(volumes_v2::MOUNT_PATH_KEY) != Some(path)
            || v.retain != row.retain
            || v.size.map(|s| s.to_string()) != row.size
        {
            r.blockers
                .push(format!("inconsistent volume declaration for {key}"));
        }
        match (v.kind, row.kind, row.driver.name.as_str()) {
            (wire::VolumeType::Ephemeral, VolumeType::Ephemeral, "local") => {
                r.discard(review, format!("volume/{key}/retain"), v.retain);
                v.retain = true;
            }
            (wire::VolumeType::Persistent, VolumeType::Persistent, "local") => {
                v.kind = wire::VolumeType::Local
            }
            (wire::VolumeType::Persistent, VolumeType::Persistent, "external")
            | (wire::VolumeType::Shared, VolumeType::Shared, "nfs") => {}
            _ => r
                .blockers
                .push(format!("inconsistent volume backing for {key}")),
        }
        if v.kind == wire::VolumeType::Ephemeral {
            continue;
        }
        let missing:bool=c.query_row("SELECT EXISTS(SELECT 1 FROM allocation a WHERE a.instance GLOB ?1||'/main/*'
            AND NOT EXISTS(SELECT 1 FROM volume_home h WHERE h.instance=a.instance AND h.scope=?1 AND h.volume=?2 AND h.machine=a.machine)
            AND NOT EXISTS(SELECT 1 FROM volume_v2 v WHERE v.app=?1 AND v.name=?2 AND v.state='available'
             AND (v.slot IS NULL OR (a.instance=?1||'/main/'||v.slot AND v.machine=a.machine))))",
             params![app.id,v.name],|row|row.get(0))?;
        if missing {
            r.blockers.push(format!(
                "missing physical binding for a placed replica of {key}"
            ));
        }
        r.mappings.push(json!({"from":format!("volume/{key}"),"to":format!("volume/{key}"),"type":v.kind,"retain":v.retain,
            "driver":row.driver.name,"size":v.size}));
    }
    Ok(())
}

struct Job {
    spec: wire::Cron,
    pins: StoredPins,
    revision: u64,
    paused: bool,
    sources: Vec<String>,
}

fn app(
    c: &Connection,
    mut row: AppDeclRow,
    grants: Vec<String>,
    review: &mut Review,
    r: &mut Report,
    jobs: &mut BTreeMap<String, Job>,
) -> Result<()> {
    let mut spec: wire::App = wire::from_value(&row.declared)?;
    let id = row.app.clone();
    let Some(resource) = db::get_resource(c, Kind::App, "", &id)? else {
        r.blockers
            .push(format!("missing runtime state for app/{id}"));
        return Ok(());
    };
    let stopped = resource.spec["stopped"].as_bool().unwrap_or_default();
    if spec.id != id || row.incarnation == 0 || row.revision == 0 {
        r.blockers.push(format!("invalid identity for app/{id}"));
    }
    let mut events = BTreeMap::new();
    for h in std::mem::take(&mut spec.handlers) {
        let key = format!("{id}/{}", h.event);
        let source = format!("handler/{key}");
        let legacy = deploy::handler_job_name(&h.event);
        r.job_fields(review, &source, &h.pod_spec);
        let known: bool = c.query_row(
            "SELECT EXISTS(SELECT 1 FROM handler WHERE app=?1 AND job=?2 AND event=?3)",
            params![id, legacy, h.event],
            |q| q.get(0),
        )?;
        if !known {
            r.blockers
                .push(format!("missing handler identity for {source}"));
        }
        c.execute(
            "DELETE FROM handler WHERE app=?1 AND job=?2",
            params![id, legacy],
        )?;
        db::delete_resource_row(c, Kind::Job, &id, &legacy)?;
        let resolution = review.handlers.remove(&key);
        let on = resolution
            .as_ref()
            .and_then(|v| v.on.clone())
            .unwrap_or_else(|| vec![h.event.clone()]);
        for event in crate::types::event_type::CURRENT {
            if on.iter().any(|p| v3::matches_event(p, event))
                && events.insert(event, key.clone()).is_some()
            {
                r.blockers.push(format!(
                    "overlapping legacy handlers for {id}/{event}, narrow on explicitly"
                ));
            }
        }
        r.mappings.push(json!({"from":source,"to":resolution.as_ref().map(|h|format!("job/{}",h.id)),
            "legacy_job":legacy,"incarnation":row.incarnation,"revision":row.revision,"stopped":stopped,"timeout":h.timeout,
            "reserved_cpu":h.pod_spec.cpu,"reserved_memory":h.pod_spec.memory,"pin":row.resolved_images.get(&h.pod_spec.image)}));
        let Some(res) = resolution else {
            r.blockers.push(format!(
                "review split, trigger authority, grants and suspension for handlers/{key}"
            ));
            continue;
        };
        if row.incarnation != res.incarnation
            || row.revision != res.revision
            || res.paused != stopped
        {
            r.blockers
                .push(format!("stale handler identity or suspension for {key}"));
            continue;
        }
        if on.is_empty() || on.iter().any(|e| !v3::matches_event(&h.event, e)) {
            r.blockers
                .push(format!("invalid trigger selection for {key}"));
            continue;
        }
        if decl_cron::load(c, &res.id)?.is_some() {
            r.blockers
                .push(format!("handler collides with existing job/{}", res.id));
            continue;
        }
        let job = wire::Cron {
            cron_id: res.id.clone(),
            on,
            connects_to: res.connects_to,
            infrastructure: res.infrastructure,
            overlap: "skip".into(),
            pod_spec: h.pod_spec,
            schedule: None,
            timezone: "UTC".into(),
            app_id: None,
            retries: 0,
            timeout: Some(h.timeout),
            labels: spec.labels.clone(),
        };
        let mut pins = row.resolved_images.clone();
        pins.retain(|name, _| *name == job.pod_spec.image);
        if let Some(group) = jobs.get_mut(&res.id) {
            let mut merged = job;
            let on = std::mem::replace(&mut merged.on, group.spec.on.clone());
            if group.spec != merged
                || group.revision != row.revision
                || group.paused != stopped
                || group.pins != pins
            {
                r.blockers
                    .push(format!("incompatible handler grouping for job/{}", res.id));
                continue;
            }
            group.spec.on.extend(on);
            group.sources.push(key);
        } else {
            jobs.insert(
                res.id,
                Job {
                    spec: job,
                    pins,
                    revision: row.revision,
                    paused: stopped,
                    sources: vec![key],
                },
            );
        }
    }
    let Some(pod) = spec.pod_spec.as_ref() else {
        r.mappings.push(json!({"from":format!("app/{id}"),"to":null,"reason":"handler-only","incarnation":row.incarnation,"stopped":stopped}));
        c.execute("DELETE FROM app_decl WHERE app=?1", [&id])?;
        db::delete_resource_row(c, Kind::App, "", &id)?;
        c.execute("DELETE FROM lifecycle_app WHERE app=?1", [&id])?;
        return Ok(());
    };
    let Some(mut runtime) = db::get_resource(c, Kind::Pod, &id, deploy::MAIN_POD)? else {
        r.blockers.push(format!("missing pod for app/{id}"));
        return Ok(());
    };
    let generation = runtime.generation;
    // 1.1 did not snapshot ports or caps alongside the reservation. An older
    // running generation cannot safely inherit the current template.
    for a in db::allocs_with_prefix(c, &format!("{id}/main/"))? {
        if a.generation != generation {
            r.blockers
                .push(format!("settle the rollout before converting app/{id}"));
            continue;
        }
        super::rollout::pin_allocation(c, &a.instance, a.generation, a.allocated_at)?;
    }
    row.resolved_images.retain(|name, _| *name == pod.image);
    if !row
        .resolved_images
        .get(&pod.image)
        .is_some_and(|p| runtime.spec["image"] == p.reference)
    {
        r.blockers
            .push(format!("missing or inconsistent pin for app/{id}"));
    }
    // Normalize the spelling of 30 seconds in the materialized template so
    // a later metadata-only edit won't bump the generation.
    if runtime.spec["lifecycle"]["grace_period"] == "30s" {
        runtime.spec["lifecycle"]["grace_period"] = json!("30000ms");
        c.execute(
            "UPDATE resource SET spec=?1 WHERE kind='pod' AND app=?2 AND name='main'",
            params![runtime.spec.to_string(), id],
        )?;
    }
    spec.connects_to = grants;
    spec.max_runtime = None;
    app_volumes(c, &mut spec, review, r)?;
    let old_hash = hex::encode(&row.normalized_hash);
    row.declared = normalize::app(&spec)?.declared;
    row.normalized_hash = deploy::effective_hash(&row.declared, &row.resolved_images);
    deploy::write_decl(c, &row)?;
    c.execute("INSERT INTO app_activation(app,activation,overridden,started_at,stopped)
        SELECT ?1,COALESCE(MIN(a.allocated_at),(SELECT log_idx FROM applied)),0,
             CASE WHEN NOT ?2 THEN MIN(CASE WHEN p.created_at>0 THEN p.created_at END) END,?2
        FROM allocation a LEFT JOIN pod_detail p USING(instance,generation,allocated_at) WHERE a.instance GLOB ?1||'/main/*'",
        params![id,stopped])?;
    r.mappings.push(json!({"from":format!("app/{id}"),"to":format!("app/{id}"),"incarnation":row.incarnation,
        "revision":row.revision,"generation":generation,"stopped":stopped,"max_runtime":null,"old_hash":old_hash,
        "hash":hex::encode(row.normalized_hash),"images":row.resolved_images,"connects_to":spec.connects_to,
        "reserved_cpu":row.declared["pod_spec"]["cpu"],"reserved_memory":row.declared["pod_spec"]["memory"]}));
    Ok(())
}

fn cron(
    c: &Connection,
    old: decl_cron::CronDecl,
    review: &mut Review,
    r: &mut Report,
) -> Result<Job> {
    let mut spec = old.spec()?;
    let id = &old.id;
    let key = old.key();
    let new = format!("{}/{id}", decl_cron::NO_APP_SCOPE);
    let source = format!("cron/{id}");
    let res = review.crons.remove(id).unwrap_or_default();
    r.job_fields(review, &source, &spec.pod_spec);
    let state: Option<(bool, i64)> = c
        .query_row(
            "SELECT paused,cursor FROM cron_state WHERE cron=?1",
            [&key],
            |q| Ok((q.get(0)?, q.get(1)?)),
        )
        .optional()?;
    if spec.cron_id != *id || (spec.schedule.is_some() && state.is_none()) || old.revision == 0 {
        r.blockers.push(format!(
            "inconsistent identity or schedule cursor for {source}"
        ));
    }
    if spec.timeout.is_none() {
        spec.timeout = res.timeout_ms;
        if !spec.timeout.is_some_and(|t| t > 0 && t <= i64::MAX as u64) {
            r.blockers.push(format!(
                "supply positive crons/{id}/timeout_ms for unlimited attempts"
            ));
        }
    } else if res.timeout_ms.is_some() {
        r.blockers
            .push(format!("existing timeout cannot be changed for {source}"));
    }
    if spec.schedule.is_some() {
        spec.overlap = "allow".into();
    }
    if spec.app_id.take().is_some() {
        if let Some(grants) = res.connects_to {
            spec.connects_to = grants;
        } else {
            r.blockers.push(format!(
                "review crons/{id}/connects_to for previous scope {}",
                old.scope()
            ));
        }
        for table in [
            "cron_state",
            "cron_occurrence",
            "cron_cutoff",
            "cron_recovery",
        ] {
            let collision: bool = c.query_row(
                &format!("SELECT EXISTS(SELECT 1 FROM {table} WHERE cron=?1)"),
                [&new],
                |q| q.get(0),
            )?;
            if collision {
                r.blockers.push(format!("ambiguous {table} for {new}"));
                continue;
            }
            c.execute(
                &format!("UPDATE {table} SET cron=?2 WHERE cron=?1"),
                params![key, new],
            )?;
        }
        c.execute(
            "UPDATE resource SET app=?1 WHERE kind IN ('job','cron') AND app=?2 AND name=?3",
            params![decl_cron::NO_APP_SCOPE, old.scope(), id],
        )?;
    } else if res.connects_to.is_some() {
        r.blockers
            .push(format!("unexpected network review for {source}"));
    }
    if db::get_resource(c, Kind::Job, decl_cron::NO_APP_SCOPE, id)?.is_none()
        || db::get_resource(c, Kind::Cron, decl_cron::NO_APP_SCOPE, id)?.is_some()
            != spec.schedule.is_some()
    {
        r.blockers
            .push(format!("missing or inconsistent engine rows for {source}"));
    }
    r.mappings.push(json!({"from":source,"to":format!("job/{id}"),"old_hash":hex::encode(old.hash),
        "app_id":old.declared["app_id"],"cursor":state.map(|s|s.1),"overlap":spec.overlap,"retries":spec.retries,
        "timeout_ms":spec.timeout,"images":old.pins}));
    Ok(Job {
        spec,
        pins: old.pins,
        revision: old.revision,
        paused: state.is_some_and(|s| s.0),
        sources: vec![],
    })
}

fn install_job(c: &Connection, job: Job, r: &mut Report) -> Result<()> {
    let Job {
        spec,
        pins,
        revision,
        paused,
        sources,
    } = job;
    let id = &spec.cron_id;
    if spec.timeout.is_none() {
        return Ok(());
    }
    if !pins.contains_key(&spec.pod_spec.image) {
        r.blockers.push(format!("missing pin for job/{id}"));
        return Ok(());
    }
    // Normalize through the public shape to remove ignored legacy job fields
    // and enforce the same authority, trigger and grant rules as a new deploy.
    let public = v3::public("job", serde_json::to_value(&spec)?, None);
    let canonical = v3::internal("job", public)
        .and_then(|v| wire::from_value::<wire::Cron>(&v))
        .and_then(|job| normalize::cron(&job));
    let n = match canonical {
        Ok(n) => n,
        Err(e) => {
            r.blockers.push(format!(
                "invalid job/{id} at {}",
                e.path.as_deref().unwrap_or("spec")
            ));
            return Ok(());
        }
    };
    let hash = deploy::effective_hash(&n.declared, &pins);
    let key = format!("{}/{id}", decl_cron::NO_APP_SCOPE);
    if !sources.is_empty() {
        c.execute(
            "INSERT INTO cron_state(cron,paused,cursor) VALUES(?1,?2,0)",
            params![key, paused],
        )?;
    }
    c.execute("INSERT INTO decl(kind,id,declared,normalized_hash,resolved_images,revision) VALUES('cron',?1,?2,?3,?4,?5)
        ON CONFLICT(kind,id) DO UPDATE SET declared=excluded.declared, normalized_hash=excluded.normalized_hash",
        params![id,n.declared.to_string(),hash,serde_json::to_string(&pins)?,db::i(revision)])?;
    c.execute(
        "INSERT INTO job_identity(id,incarnation) VALUES(?1,?2)",
        params![id, db::i(revision)],
    )?;
    let runtime = decl_cron::job_of(id, &spec, &pins);
    let generation = db::get_resource(c, Kind::Job, decl_cron::NO_APP_SCOPE, id)?
        .map_or(1, |row| row.generation);
    db::write_resource(
        c,
        Kind::Job,
        decl_cron::NO_APP_SCOPE,
        id,
        &serde_json::to_value(runtime)?,
        generation,
    )?;
    if let Err(e) = batch::replace_grants(c, "job", id, &n.declared) {
        r.blockers.push(format!("job/{id} {}", e.message));
    }
    r.mappings.push(json!({"from":if sources.is_empty(){vec![format!("cron/{id}")]}else{sources},"to":format!("job/{id}"),
        "hash":hex::encode(hash),"revision":revision,"incarnation":revision,"paused":paused,
        "reserved_cpu":spec.pod_spec.cpu,"reserved_memory":spec.pod_spec.memory,
        "infrastructure":spec.infrastructure,"on":spec.on,"timeout_ms":spec.timeout,"connects_to":spec.connects_to}));
    Ok(())
}

fn webhooks(c: &Connection, review: &mut Review, r: &mut Report) -> Result<()> {
    let rows = c
        .prepare("SELECT id,declared,revision FROM decl WHERE kind='webhook' ORDER BY id")?
        .query_map([], |q| {
            Ok((
                q.get::<_, String>(0)?,
                q.get::<_, String>(1)?,
                db::u(q.get(2)?),
            ))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    for (id, raw, revision) in rows {
        let mut spec: wire::Webhook = serde_json::from_str(&raw)?;
        if spec
            .events
            .iter()
            .any(|e| matches!(e.split('.').next(), Some("capacity" | "machine" | "volume")))
        {
            let Some(infra) = review.webhooks.remove(&id) else {
                r.blockers
                    .push(format!("review responder authority for webhooks/{id}"));
                continue;
            };
            spec.infrastructure = infra;
        }
        let Ok(n) = normalize::webhook(&spec) else {
            r.blockers
                .push(format!("unsupported webhook/{id} events or authority"));
            continue;
        };
        super::decl_connection::write_decl_row(c, "webhook", &id, &n.declared, &n.hash, revision)?;
        r.mappings.push(json!({"from":format!("webhook/{id}"),"to":format!("webhook/{id}"),"hash":hex::encode(n.hash),
            "revision":revision,"infrastructure":spec.infrastructure,"events":spec.events}));
    }
    Ok(())
}

fn history(c: &Connection, review: &mut Review, r: &mut Report) -> Result<()> {
    // Deleting a 1.1 cron also deleted its history. Its surviving runs
    // therefore belong to its last live identity, even after a scope move.
    c.execute(
        "INSERT INTO run_trigger(id,job,incarnation)
          SELECT x.id,x.cron_id,i.incarnation FROM cron_run x JOIN run USING(id)
          JOIN job_identity i ON x.cron_id=i.id WHERE run.event_seq IS NULL",
        [],
    )?;
    let mut st = c.prepare(
        "SELECT r.id,r.app,r.job,r.event_seq,d.state,d.finished_at,d.message,
          (SELECT MAX(attempt) FROM job_run WHERE id=r.id),
          (SELECT MIN(started_at) FROM job_attempt WHERE id=r.id),r.created_at
          FROM run r LEFT JOIN handler_delivery d ON d.run=r.id
          WHERE r.event_seq IS NOT NULL AND r.done ORDER BY r.id",
    )?;
    let mut rows = st.query([])?;
    while let Some(row) = rows.next()? {
        let (id, app, job, seq): (String, String, String, i64) =
            (row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?);
        let mapping = review.history.remove(&id);
        r.legacy_runs.push(json!({"run":id,"app":app,"legacy_job":job,"event_seq":seq,"job":mapping.as_ref().map(|m|&m.id),
            "incarnation":mapping.as_ref().map(|m|m.incarnation),"revision":mapping.as_ref().map(|m|m.revision)}));
        let Some(m) = mapping else {
            r.blockers.push(format!(
                "map historical handler run history/{id} to a reviewed job identity"
            ));
            continue;
        };
        if !validate::is_dns_label(&m.id)
            || m.incarnation == 0
            || m.revision == 0
            || m.revision > deploy::cluster_revision(c)?
            || m.incarnation > deploy::cluster_revision(c)?
        {
            r.blockers
                .push(format!("invalid historical job identity for history/{id}"));
            continue;
        }
        let state: Option<String> = row.get(4)?;
        let finished: Option<i64> = row.get(5)?;
        let message: Option<String> = row.get(6)?;
        let attempt: Option<i64> = row.get(7)?;
        let started: Option<i64> = row.get(8)?;
        let created: i64 = row.get(9)?;
        let last: Option<String> = c
            .query_row(
                "SELECT state FROM job_run WHERE id=?1 AND attempt=?2",
                params![id, attempt],
                |q| q.get(0),
            )
            .optional()?;
        let terminal = match state.as_deref() {
            Some("delivered") => "succeeded",
            Some("failed") if last.as_deref() != Some("cancelled") => "failed",
            _ => match last.as_deref() {
                Some(s @ ("failed" | "cancelled" | "succeeded")) => s,
                _ => {
                    r.blockers.push(format!("unknown outcome for history/{id}"));
                    continue;
                }
            },
        };
        if c.execute(
            "INSERT OR IGNORE INTO run_trigger(id,job,incarnation,event_seq) VALUES(?1,?2,?3,?4)",
            params![id, m.id, db::i(m.incarnation), seq],
        )? != 1
        {
            r.blockers.push(format!(
                "ambiguous duplicate event identity for history/{id}"
            ));
            continue;
        }
        c.execute("INSERT INTO cron_run(id,cron_id,revision,state,attempt,created_at,started_at,finished_at,message)
             VALUES(?1,?2,?3,?4,?5,?6,?7,?8,?9)",params![id,m.id,db::i(m.revision),terminal,attempt.unwrap_or_default(),created,started,finished,message])?;
    }
    c.execute(
        "INSERT INTO attempt_history(id,attempt,created_at,finished_at,message,exit_code)
        SELECT x.id,j.attempt,x.created_at,x.finished_at,x.message,x.exit_code
        FROM cron_run x JOIN job_run j USING(id) WHERE x.attempt=j.attempt",
        [],
    )?;
    r.check(
        c,
        "SELECT count(*) FROM run r LEFT JOIN run_trigger t ON t.id=r.id WHERE t.id IS NULL",
        "unmapped legacy runs",
    )?;
    r.check(
        c,
        "SELECT count(*) FROM cron_run x LEFT JOIN run r USING(id) WHERE r.id IS NULL",
        "missing legacy run rows",
    )?;
    Ok(())
}

pub(crate) fn convert(c: &Connection, at_ms: i64, resolutions: &Value) -> Result<Value> {
    let mut review: Review = serde_json::from_value(resolutions.clone())
        .map_err(|_| Error::invalid("invalid upgrade review, see docs/upgrade-1.2-input.md"))?;
    if at_ms <= 0 {
        return Err(Error::invalid("invalid upgrade boundary"));
    }
    let mut r = Report::default();
    quiescent(c, &mut r)?;
    r.preserved = inventory(c)?;
    db::meta_set(c, "upgrade_ms", at_ms)?;
    storage(c, &mut review, &mut r)?;
    let apps = deploy::list_decls(c, "", &[], u32::MAX)?;
    let mut grants = connections(c, &apps, &mut r)?;
    let mut jobs = BTreeMap::new();
    for row in apps {
        let targets = grants
            .remove(&row.app)
            .unwrap_or_default()
            .into_iter()
            .collect();
        app(c, row, targets, &mut review, &mut r, &mut jobs)?;
    }
    for row in deploy::list_decls(c, "", &[], u32::MAX)? {
        if let Err(e) = batch::replace_grants(c, "app", &row.app, &row.declared) {
            r.blockers.push(format!("app/{} {}", row.app, e.message));
        }
    }
    for old in decl_cron::list(c, "", u32::MAX)? {
        let job = cron(c, old, &mut review, &mut r)?;
        jobs.insert(job.spec.cron_id.clone(), job);
    }
    for job in jobs.into_values() {
        install_job(c, job, &mut r)?;
    }
    webhooks(c, &mut review, &mut r)?;
    history(c, &mut review, &mut r)?;
    if let Err(e) = responders::validate(c) {
        r.blockers.push(e.message);
    }
    if let Ok(room) = responders::reserve(c) {
        r.controller_reservation =
            json!({"cpu_milli":room.cpu_milli,"memory_bytes":room.memory_bytes});
    }
    r.check(
        c,
        "SELECT count(*) FROM handler",
        "unmapped legacy handlers",
    )?;
    r.check(c,"SELECT count(*) FROM resource WHERE kind IN ('job','cron') AND (app<>'_crons' OR name NOT IN (SELECT id FROM job_identity))","unconverted engine jobs or schedules")?;
    if !review.handlers.is_empty()
        || !review.crons.is_empty()
        || !review.webhooks.is_empty()
        || !review.local_disks.is_empty()
        || !review.discard_ignored.is_empty()
        || !review.history.is_empty()
    {
        r.blockers.push("unused or stale review inputs".into());
    }
    r.check(
        c,
        "SELECT count(*) FROM allocation a
        LEFT JOIN allocation_limits l USING(instance,generation,allocated_at)
        LEFT JOIN allocation_ports p USING(instance,generation,allocated_at)
        WHERE l.instance IS NULL OR p.instance IS NULL",
        "missing allocation limits or ports",
    )?;
    if r.blockers.is_empty() && r.preserved != inventory(c)? {
        r.blockers
            .push("immutable state changed during conversion".into());
    }
    Ok(serde_json::to_value(r)?)
}
