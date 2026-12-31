//! Owner: A. The declared [`StateReader`] queries and [`StateReader::snapshot`].

use super::copy::ScaleClock;
use super::jobs;
use super::machines::Volumes;
use super::{
    ActiveRun, ClusterSnapshot, CronRow, IdempotencyRow, JobRunRow, ResourceRow, SecretRow,
    StateReader, db, lock,
};
use crate::Result;
use crate::error::Error;
use crate::types::*;
use rusqlite::{Connection, OptionalExtension, params, params_from_iter};
use std::collections::{BTreeMap, BTreeSet};

use super::rows::Rows;
use super::secrets::SecretInfoRow;

fn secret_info_row(r: &rusqlite::Row<'_>) -> rusqlite::Result<SecretInfoRow> {
    Ok(SecretInfoRow {
        name: r.get(0)?,
        version: db::u(r.get(1)?),
        updated_at: r.get(2)?,
    })
}

pub(crate) struct ViewCoreSource {
    /// The applied index all of this was read at.
    pub at: LogIndex,
    pub runtimes: BTreeMap<String, ViewRuntime>,
    pub secret_pins: BTreeMap<(String, u64), String>,
    pub record: MachineRecord,
    pub settings: ClusterSettings,
    pub allocations: Vec<AllocationRecord>,
    pub apps: BTreeMap<String, String>,
    pub pods: BTreeMap<(String, String), String>,
    /// (1.2.12) What the pods of an older version here run, by app, pod and generation.
    pub templates: BTreeMap<(String, String, u64), super::steps::Template>,
    pub retired_pods: BTreeMap<(String, String), u64>,
    /// The ports each withdrawn (stopping) pod of this machine was placed with. They outlive
    /// its spec, which is gone or replaced once its app is removed or deployed again.
    pub withdrawn_ports: BTreeMap<super::rollout::DetailKey, Vec<u16>>,
    /// The stop gates of this machine's allocations (decision 55).
    pub stop_gates: Vec<super::alloc::StopGateRow>,
    /// The withdrawal index of the newest stop gate that waits for other machines.
    pub stop_gate_at: LogIndex,
}

/// The trial of a pod whose app has a route, with the generation and the count wanted now.
pub struct PodTrial {
    pub app: String,
    pub pod: String,
    pub versions: super::steps::Versions,
    pub current: u64,
    pub replicas: u32,
}

fn pod_trials(c: &Connection) -> Result<Vec<PodTrial>> {
    let mut out = Vec::new();
    for (key, trial) in super::trial::trials(c, None)? {
        if super::trial::routed(c, &key.0, &key.1)?
            && let Some((spec, current)) = db::get_typed::<Pod>(c, Kind::Pod, &key.0, &key.1)?
        {
            let versions = super::steps::beside(c, &key, trial)?;
            let (app, pod) = key;
            out.push(PodTrial {
                app,
                pod,
                versions,
                current,
                replicas: spec.replicas,
            });
        }
    }
    Ok(out)
}

impl StateReader {
    /// Runs `f` inside one read transaction, so multi-table reads are consistent.
    pub(crate) fn read<T>(&self, f: impl FnOnce(&Connection) -> Result<T>) -> Result<T> {
        let conn = lock(&self.conn)?;
        let tx = conn.unchecked_transaction()?;
        let out = f(&tx)?;
        tx.finish()?;
        Ok(out)
    }

    /// Everything the I/O-free cores need, as of one applied entry: the shared copy
    /// ([`super::copy`]). A clone costs reference counts, whatever the size of the cluster.
    pub fn snapshot(&self) -> Result<ClusterSnapshot> {
        let mut snap = self.copied(|copy| copy.snap.clone())?;
        // Decision 56: the leader's liveness view (leader memory; empty elsewhere).
        super::machines::fill_liveness(self, &mut snap);
        Ok(snap)
    }

    /// State and the last committed manual or automatic scale time in one snapshot.
    pub fn autoscaling_inputs(&self) -> Result<(ClusterSnapshot, ScaleClock)> {
        self.copied(|copy| (copy.snap.clone(), copy.scale_clock.clone()))
    }

    /// What the cron pass reads: committed state only.
    pub(crate) fn cron_inputs(&self) -> Result<ClusterSnapshot> {
        self.copied(|copy| copy.snap.clone())
    }

    /// The snapshot and the active runs under a stop intent.
    pub(crate) fn job_inputs(&self) -> Result<(ClusterSnapshot, Vec<JobRunId>)> {
        let (mut snap, stops) = self.copied(|copy| (copy.snap.clone(), copy.stopping.clone()))?;
        // Job runs carry their pinned architectures. The snapshot already has
        // app image platforms for handler attempts.
        // Decision 56: run attempts go only to machines the leader knows alive.
        super::machines::fill_liveness(self, &mut snap);
        Ok((snap, stops))
    }

    /// COR-019: the committed time each Draining or Leaving machine entered that state.
    pub(crate) fn vacating_since(&self) -> Result<BTreeMap<MachineId, Millis>> {
        self.read(|c| {
            let mut st = c.prepare_cached("SELECT machine, since FROM machine_vacate")?;
            let rows = st.query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?)))?;
            let mut out = BTreeMap::new();
            for row in rows {
                let (machine, since) = row?;
                if let Ok(id) = machine.parse::<MachineId>() {
                    out.insert(id, since);
                }
            }
            Ok(out)
        })
    }

    pub fn settings(&self) -> Result<Option<ClusterSettings>> {
        self.read(db::settings)
    }

    pub fn machines(&self, page: &PageRequest) -> Result<Page<MachineRecord>> {
        let limit = db::limit(page);
        let after = db::after(page)?;
        self.read(|c| {
            let items = db::machines_where(
                c,
                "WHERE id > ?1 ORDER BY id LIMIT ?2",
                &[&after, &i64::from(limit + 1)],
            )?;
            Ok(db::page(items, limit, |m| m.id.to_string()))
        })
    }

    pub fn machine(&self, id: MachineId) -> Result<Option<MachineRecord>> {
        self.read(|c| db::get_machine(c, id))
    }

    pub(crate) fn machine_records(&self) -> Result<Vec<MachineRecord>> {
        self.read(db::all_machines)
    }

    pub(crate) fn machine_identity(&self, machine: MachineId) -> Result<Option<(String, bool)>> {
        let conn = lock(&self.membership_conn)?;
        Ok(conn
            .prepare_cached(
                "SELECT recipient_key, control_plane FROM machine_identity WHERE machine = ?1",
            )?
            .query_row([machine.to_string()], |row| Ok((row.get(0)?, row.get(1)?)))
            .optional()?)
    }

    pub(crate) fn trusted_machines(&self) -> Result<Vec<MachineRecord>> {
        self.read(|conn| db::machines_where(
            conn,
            "WHERE id IN (SELECT machine FROM machine_identity WHERE control_plane = 1) ORDER BY id",
            &[],
        ))
    }

    pub(crate) fn authorization_roster(
        &self,
        held_epoch: Option<u64>,
    ) -> Result<Option<(u64, crate::machine::authorization::Roster)>> {
        self.read(|conn| {
            let epoch = db::u(db::meta_get(conn, super::machines::AUTHORIZATION_EPOCH)?);
            if held_epoch == Some(epoch) {
                return Ok(None);
            }
            let mut query = conn.prepare_cached(
                "SELECT m.id, i.recipient_key, i.control_plane, json_extract(m.info, '$.advertise'),
                        o.public_key, o.port
                 FROM machine m JOIN machine_identity i ON i.machine = m.id
                 LEFT JOIN machine_overlay o ON o.machine = m.id WHERE m.joined = 1",
            )?;
            let mut rows = query.query([])?;
            let mut roster = crate::machine::authorization::Roster::new();
            while let Some(row) = rows.next()? {
                roster.insert(
                    row.get::<_, String>(0)?.parse::<MachineId>()?,
                    crate::machine::authorization::MemberGrant {
                        key_id: row.get(1)?,
                        control: row.get(2)?,
                        address: row.get::<_, String>(3)?.parse().map_err(Error::internal)?,
                        wireguard_key: row.get(4)?,
                        wireguard_port: row.get(5)?,
                    },
                );
            }
            Ok(Some((epoch, roster)))
        })
    }

    pub(crate) fn recovery_head(&self) -> Result<(u64, u64, Vec<String>, Vec<String>)> {
        self.read(|conn| {
            let keys = |sql: &str| -> Result<Vec<String>> {
                let mut query = conn.prepare_cached(sql)?;
                let rows = query.query_map([], |row| row.get::<_, String>(0))?;
                Ok(rows.collect::<rusqlite::Result<_>>()?)
            };
            Ok((
                db::u(db::meta_get(conn, super::machines::AUTHORIZATION_EPOCH)?),
                db::u(db::meta_get(conn, "machine_seq")?),
                keys("SELECT public_key FROM machine_overlay UNION SELECT public_key FROM retired_overlay_key ORDER BY 1")?,
                keys("SELECT recipient_key FROM machine_identity UNION SELECT recipient_key FROM retired_recipient_key ORDER BY 1")?,
            ))
        })
    }

    pub(crate) fn overlay_routes(&self) -> Result<std::collections::HashMap<MachineId, PeerRoute>> {
        self.read(|c| {
            let mut query = c.prepare_cached(
                "SELECT m.id, m.block, json_extract(m.info, '$.advertise'), o.public_key, o.port
                 FROM machine m LEFT JOIN machine_overlay o ON m.joined = 1 AND o.machine = m.id",
            )?;
            let mut rows = query.query([])?;
            let mut routes = std::collections::HashMap::new();
            while let Some(row) = rows.next()? {
                let machine = row.get::<_, String>(0)?.parse::<MachineId>()?;
                let block = row
                    .get::<_, String>(1)?
                    .parse::<Ipv4Net>()
                    .map_err(Error::internal)?;
                let underlay = row
                    .get::<_, String>(2)?
                    .parse::<std::net::SocketAddr>()
                    .map_err(Error::internal)?
                    .ip();
                let overlay = match row.get::<_, Option<String>>(3)? {
                    Some(public_key) => Some(OverlayIdentity {
                        public_key,
                        port: row.get(4)?,
                    }),
                    None => None,
                };
                routes.insert(
                    machine,
                    PeerRoute {
                        machine,
                        block,
                        underlay,
                        overlay,
                        pair: None,
                    },
                );
            }
            Ok(routes)
        })
    }

    /// The joined flag, or absence, from the latest locally applied state.
    pub(crate) fn peer_joined(&self, id: MachineId) -> Result<Option<bool>> {
        let conn = lock(&self.membership_conn)?;
        Ok(conn
            .prepare_cached("SELECT joined FROM machine WHERE id = ?1")?
            .query_row([id.to_string()], |r| r.get(0))
            .optional()?)
    }

    /// Boot confirmation after a read barrier: verify presence and fencing in one read.
    pub(crate) fn peer_present(&self, id: MachineId) -> Result<bool> {
        let conn = lock(&self.membership_conn)?;
        Ok(conn
            .prepare_cached(
                "SELECT EXISTS(SELECT 1 FROM machine WHERE id = ?1)
                    AND NOT EXISTS(SELECT 1 FROM removed_machine WHERE id = ?1)",
            )?
            .query_row([id.to_string()], |r| r.get(0))?)
    }

    pub fn machine_by_install_id(&self, install_id: uuid::Uuid) -> Result<Option<MachineRecord>> {
        self.read(|c| {
            Ok(
                db::machines_where(c, "WHERE install_id = ?1", &[&install_id.to_string()])?
                    .into_iter()
                    .next(),
            )
        })
    }

    pub fn allocations_of_machine(&self, id: MachineId) -> Result<Vec<AllocationRecord>> {
        self.read(|c| db::allocs_of_machine(c, id))
    }

    /// Attach only the active deadlines needed by this host's resolver or proxy.
    pub(crate) fn add_remote_runtimes(
        &self,
        reach: &BTreeSet<String>,
        own: &BTreeSet<String>,
        runtimes: &mut BTreeMap<String, ViewRuntime>,
    ) -> Result<()> {
        self.read(|c| {
            let mut query = c.prepare_cached(
                "SELECT app, activation, max_runtime, expires_at FROM app_activation
                 WHERE stopped = 0 AND expires_at IS NOT NULL",
            )?;
            let mut rows = query.query([])?;
            while let Some(row) = rows.next()? {
                let app: String = row.get(0)?;
                if reach.contains(&app) && !own.contains(&app) {
                    runtimes.insert(
                        app,
                        ViewRuntime {
                            activation: db::u(row.get(1)?),
                            max_runtime: row.get(2)?,
                            expires_at: row.get(3)?,
                        },
                    );
                }
            }
            Ok(())
        })
    }

    /// Reads the machine and the specs its allocations reference at one SQLite snapshot.
    /// Keep the specs as JSON text so decoding does not occupy the shared reader.
    pub(crate) fn view_core_source(&self, machine: MachineId) -> Result<ViewCoreSource> {
        self.read(|c| {
            let at = super::read_applied(c)?;
            let record = db::get_machine(c, machine)?
                .ok_or_else(|| Error::gone(format!("machine {machine} was removed")))?;
            let settings =
                db::settings(c)?.ok_or_else(|| Error::unavailable("cluster not initialised"))?;
            let allocations = db::allocs_of_machine(c, machine)?;
            let apps = allocations
                .iter()
                .map(|r| r.instance.app.as_str())
                .collect::<BTreeSet<_>>();
            let pods = allocations
                .iter()
                .map(|r| (r.instance.app.as_str(), r.instance.pod.as_str()))
                .collect::<BTreeSet<_>>();
            let mut query = c.prepare_cached(
                "SELECT spec FROM resource WHERE kind = ?1 AND app = ?2 AND name = ?3",
            )?;
            let mut app_specs = BTreeMap::new();
            let mut runtimes = BTreeMap::new();
            for name in apps {
                if let Some(run) = super::activation::load(c, name)?
                    && !run.stopped
                    && let Some(max_runtime) = run.max_runtime
                {
                    runtimes.insert(
                        name.to_owned(),
                        ViewRuntime {
                            activation: run.id,
                            max_runtime,
                            expires_at: run.expires_at,
                        },
                    );
                }
                if let Some(raw) = query
                    .query_row(params![Kind::App.as_str(), "", name], |row| row.get(0))
                    .optional()?
                {
                    app_specs.insert(name.to_owned(), raw);
                }
            }
            let mut pod_specs = BTreeMap::new();
            let mut retired_pods = BTreeMap::new();
            for (app, name) in pods {
                let retired = db::retired_pod_generation(c, app, name)?;
                if retired != 0 {
                    retired_pods.insert((app.to_owned(), name.to_owned()), retired);
                }
                if let Some(raw) = query
                    .query_row(params![Kind::Pod.as_str(), app, name], |row| row.get(0))
                    .optional()?
                {
                    pod_specs.insert((app.to_owned(), name.to_owned()), raw);
                }
            }
            let mut templates = BTreeMap::new();
            for r in &allocations {
                let (i, generation) = (&r.instance, r.generation);
                if let Some(t) = super::steps::template(c, &i.app, &i.pod, generation)? {
                    templates.insert((i.app.clone(), i.pod.clone(), generation), t);
                }
            }
            let mut withdrawn_ports = BTreeMap::new();
            let mut query = c.prepare_cached(
                "SELECT p.instance, p.generation, p.allocated_at, p.ports FROM allocation a
                 JOIN allocation_ports p ON p.instance = a.instance
                     AND p.generation = a.generation AND p.allocated_at = a.allocated_at
                 WHERE a.machine = ?1 AND a.state = 'stopping'",
            )?;
            let mut rows = query.query([machine.to_string()])?;
            while let Some(row) = rows.next()? {
                let key = (
                    row.get::<_, String>(0)?.parse()?,
                    db::u(row.get(1)?),
                    db::u(row.get(2)?),
                );
                withdrawn_ports.insert(key, serde_json::from_str(&row.get::<_, String>(3)?)?);
            }
            Ok(ViewCoreSource {
                at,
                runtimes,
                record,
                settings,
                allocations,
                apps: app_specs,
                pods: pod_specs,
                templates,
                retired_pods,
                withdrawn_ports,
                stop_gates: super::alloc::stop_gates(c, Some(machine), false)?,
                stop_gate_at: db::u(db::meta_get(c, super::alloc::STOP_GATE_AT)?),
                secret_pins: {
                    let mut query = c.prepare_cached(
                        "SELECT p.instance, p.generation, p.spec FROM allocation a
                         JOIN allocation_secret_pins p ON p.instance = a.instance
                             AND p.generation = a.generation AND p.allocated_at = a.allocated_at
                         WHERE a.machine = ?1 AND a.state = 'active'",
                    )?;
                    let rows = query.query_map([machine.to_string()], |row| {
                        Ok(((row.get(0)?, db::u(row.get(1)?)), row.get(2)?))
                    })?;
                    rows.collect::<rusqlite::Result<_>>()?
                },
            })
        })
    }

    /// (D) What every view's endpoint section is made of, in one read transaction: the
    /// applied index, every allocation (the active ones are the endpoints; a stopping one's
    /// machine stays a peer until it is gone), the machines committed unreachable (their pods
    /// are not ready endpoints: no traffic, no DNS; decision 43),
    /// the trials of new versions (1.2.6), those that have the disk of the version before (1.3.1),
    /// and each pod's `(app, name, version, spec)` (the spec only when its `version` is not `known`'s for that
    /// pod; versions are never reused, so an unchanged version is an unchanged spec).
    #[allow(clippy::type_complexity)]
    pub fn endpoint_source(
        &self,
        known: &dyn Fn(&str, &str) -> Option<u64>,
    ) -> Result<(
        LogIndex,
        Vec<AllocationRecord>,
        std::collections::BTreeSet<MachineId>,
        BTreeMap<super::rollout::DetailKey, Vec<u16>>,
        Vec<(String, String, u64, Option<serde_json::Value>)>,
        Vec<PodTrial>,
        Vec<super::disk_slots::OnTry>,
    )> {
        self.read(|c| {
            let at: Option<i64> = c
                .query_row("SELECT log_idx FROM applied WHERE id = 1", [], |r| r.get(0))
                .optional()?;
            let allocs = db::allocs_where(c, "", &[])?;
            let unreachable = c
                .prepare_cached("SELECT id FROM machine WHERE reachable = 0")?
                .query_map([], |r| r.get::<_, String>(0))?
                .collect::<rusqlite::Result<Vec<String>>>()?
                .iter()
                .filter_map(|m| m.parse::<MachineId>().ok())
                .collect();
            let mut st =
                c.prepare_cached("SELECT app, name, version FROM resource WHERE kind = ?1")?;
            let mut pods = Vec::new();
            let mut rows = st.query([Kind::Pod.as_str()])?;
            while let Some(r) = rows.next()? {
                let (app, name, version): (String, String, i64) = (r.get(0)?, r.get(1)?, r.get(2)?);
                pods.push((app, name, db::u(version), None));
            }
            for p in pods.iter_mut() {
                if known(&p.0, &p.1) != Some(p.2) {
                    p.3 = db::get_resource(c, Kind::Pod, &p.0, &p.1)?.map(|r| r.spec);
                }
            }
            let mut ports = BTreeMap::new();
            let mut query = c.prepare_cached(
                "SELECT instance,generation,allocated_at,ports FROM allocation_ports",
            )?;
            let mut rows = query.query([])?;
            while let Some(row) = rows.next()? {
                let key = (
                    row.get::<_, String>(0)?.parse()?,
                    db::u(row.get(1)?),
                    db::u(row.get(2)?),
                );
                ports.insert(key, serde_json::from_str(&row.get::<_, String>(3)?)?);
            }
            Ok((
                at.map(db::u).unwrap_or(0),
                allocs,
                unreachable,
                ports,
                pods,
                pod_trials(c)?,
                super::disk_slots::all_on_try(c)?,
            ))
        })
    }

    /// (1.2.12) The rollouts with steps of the apps that have a route, by app and pod.
    pub(crate) fn rollouts_with_steps(&self) -> Result<Vec<(super::trial::TrialKey, OnTrial)>> {
        let trials = self.read(pod_trials)?;
        let of = |t: PodTrial| {
            let shown = t.versions.on_trial(&t.app, &t.pod, t.current, t.replicas)?;
            Some(((t.app, t.pod), shown))
        };
        Ok(trials.into_iter().filter_map(of).collect())
    }

    pub fn allocations_of_app(&self, app: &str) -> Result<Vec<AllocationRecord>> {
        self.read(|c| db::allocs_with_prefix(c, &format!("{app}/")))
    }

    /// (P9) Every active allocation (pods and run attempts): `GET /v3/cluster/metrics`.
    pub fn active_allocations(&self) -> Result<Vec<AllocationRecord>> {
        self.read(|c| db::allocs_where(c, "WHERE state = 'active'", &[]))
    }

    pub fn resource(
        &self,
        kind: Kind,
        app: Option<&str>,
        name: &str,
    ) -> Result<Option<ResourceRow>> {
        self.read(|c| db::get_resource(c, kind, app.unwrap_or(""), name))
    }

    /// `app: None` lists the kind across every app; the page key is `app/name`.
    pub fn resources(
        &self,
        kind: Kind,
        app: Option<&str>,
        page: &PageRequest,
    ) -> Result<Page<ResourceRow>> {
        let limit = db::limit(page);
        let after = db::after(page)?;
        self.read(|c| {
            let sql = match app {
                Some(_) => format!(
                    "SELECT {} FROM resource WHERE kind = ?1 AND app = ?2 AND name > ?3
                     ORDER BY name LIMIT ?4",
                    db::RESOURCE_COLS
                ),
                None => format!(
                    "SELECT {} FROM resource WHERE kind = ?1 AND (app || '/' || name) > ?3
                     AND ?2 = ?2 ORDER BY app || '/' || name LIMIT ?4",
                    db::RESOURCE_COLS
                ),
            };
            let mut st = c.prepare_cached(&sql)?;
            let rows = st.query_map(
                params![
                    kind.as_str(),
                    app.unwrap_or(""),
                    after,
                    i64::from(limit + 1)
                ],
                db::resource_from_row,
            )?;
            let mut items = Vec::new();
            for r in rows {
                items.push(db::to_resource(r?)?);
            }
            Ok(db::page(items, limit, |r: &ResourceRow| match app {
                Some(_) => r.name.clone(),
                None => format!("{}/{}", r.app.clone().unwrap_or_default(), r.name),
            }))
        })
    }

    // ── P2: app declarations (`state/deploy.rs`) ──

    /// The stored declaration of one app.
    pub fn app_decl(&self, app: &str) -> Result<Option<AppDeclRow>> {
        self.read(|c| super::deploy::load_decl(c, app))
    }

    /// Declarations in ID order whose labels match every `(key, value)` of `labels`.
    pub fn app_decls(
        &self,
        page: &PageRequest,
        labels: &[(String, String)],
    ) -> Result<Page<AppDeclRow>> {
        let limit = db::limit(page);
        let after = db::after(page)?;
        self.read(|c| {
            let items = super::deploy::list_decls(c, &after, labels, limit + 1)?;
            Ok(db::page(items, limit, |d| d.app.clone()))
        })
    }

    /// History of one app, newest first; `None` when the app does not exist.
    /// The rows outlive the app, so a re-created app sees its earlier history again.
    pub fn app_history(
        &self,
        app: &str,
        page: &PageRequest,
    ) -> Result<Option<Page<DeclRevisionRow>>> {
        let limit = db::limit(page);
        let after = db::after(page)?;
        let before = if after.is_empty() {
            None
        } else {
            Some(
                after
                    .parse::<u64>()
                    .map_err(|_| Error::invalid("bad page_token"))?,
            )
        };
        self.read(|c| {
            if super::deploy::load_decl(c, app)?.is_none() {
                return Ok(None);
            }
            let items = super::deploy::history(c, "app", app, before, limit + 1)?;
            Ok(Some(db::page(items, limit, |r| r.revision.to_string())))
        })
    }

    /// (P5b) The stored declaration of a webhook or another `decl` kind.
    pub fn decl_declared(&self, kind: &str, id: &str) -> Result<Option<serde_json::Value>> {
        self.read(|c| super::decl::declared(c, kind, id))
    }

    /// (P5b) Cluster webhooks in name order.
    pub fn webhook_decls(&self, page: &PageRequest) -> Result<Page<(String, serde_json::Value)>> {
        let limit = db::limit(page);
        let after = db::after(page)?;
        self.read(|c| {
            let items = super::decl_webhook::list(c, &after, limit + 1)?;
            Ok(db::page(items, limit, |(id, _)| id.clone()))
        })
    }

    /// (P5b) The replicated delivery log of one webhook, newest event first; `None` when the
    /// webhook does not exist.
    pub fn webhook_deliveries(
        &self,
        webhook: &str,
        page: &PageRequest,
    ) -> Result<Option<Page<crate::contract::wire::Delivery>>> {
        let limit = db::limit(page);
        let after = db::after(page)?;
        let before = if after.is_empty() {
            None
        } else {
            Some(
                after
                    .parse::<u64>()
                    .map_err(|_| Error::invalid("bad page_token"))?,
            )
        };
        self.read(|c| {
            if super::decl::declared(c, "webhook", webhook)?.is_none() {
                return Ok(None);
            }
            let items = super::webhook::deliveries(c, webhook, before, limit + 1)?;
            Ok(Some(db::page(items, limit, |d| d.event_id.to_string())))
        })
    }

    /// `GET /v3/deployments/{id}` from one read transaction; `None` for an unknown ID or a
    /// row older than the retention. With `steps::counted` of each app that has a rollout.
    pub fn deployment_status(
        &self,
        id: &str,
        now: Millis,
    ) -> Result<
        Option<(
            crate::contract::wire::DeploymentStatus,
            BTreeMap<String, super::steps::Counted>,
        )>,
    > {
        let Some(seq) = super::deploy::parse_deployment_id(id) else {
            return Ok(None);
        };
        let not_before = now.saturating_sub(super::deploy::DEPLOYMENT_RETENTION_MS);
        let read = |c: &Connection| {
            let Some(status) = super::deploy::deployment_status(c, seq, not_before, now)? else {
                return Ok(None);
            };
            let mut counted = BTreeMap::new();
            for app in status.apps.iter().filter(|app| app.rollout.is_some()) {
                if let Some(rollout) = super::steps::counted(c, &app.app_id)? {
                    counted.insert(app.app_id.clone(), rollout);
                }
            }
            Ok(Some((status, counted)))
        };
        let Some((mut status, mut counted)) = self.read(read)? else {
            return Ok(None);
        };
        // A pending app's entry says why, as `apps.status` does (`AppStatus`
        // counts): the reason of its first pod with no machine. One dry scheduling pass
        // over the same state, only when some entry has a pod waiting for a machine.
        let unexplained = |app: &crate::contract::wire::AppStatus| {
            app.state == crate::contract::wire::DeploymentState::Pending
                && app.message.is_none()
                && app.pending_pods > 0
        };
        if status.apps.iter().any(unexplained) {
            let (again, snap, no_new_machine) = self.copied_with(|copy, c| {
                let no_new_machine = super::shortage::no_new_machine(c, now)?;
                Ok((read(c)?, copy.snap.clone(), no_new_machine))
            })?;
            let Some(again) = again else {
                return Ok(None);
            };
            (status, counted) = again;
            for app in status.apps.iter_mut().filter(|app| unexplained(app)) {
                let unplaced = crate::scheduler::unplaced(
                    &snap,
                    &app.app_id,
                    super::deploy::MAIN_POD,
                    &no_new_machine,
                );
                if let Some(first) = unplaced.into_iter().next() {
                    app.message = Some(pending_reason(&first));
                }
            }
        }
        // the `message` of a `pending` or `rolling_out` deployment names its
        // first app entry in the deciding state and that entry's reason (`"<app_id>:
        // <reason>"` in a batch, the reason alone for one app), as the deciding state of
        // every other combined state does. A batch that is `rolling_out` because some apps
        // are `ready` and none is `rolling_out` names its first app that is not `ready`
        // (the one it waits for).
        use crate::contract::wire::DeploymentState as S;
        let batch = status.apps.len() > 1;
        let named = |a: &crate::contract::wire::AppStatus| match (&a.message, batch) {
            (Some(m), true) => Some(format!("{}: {m}", a.app_id)),
            (Some(m), false) => Some(m.clone()),
            (None, true) => Some(a.app_id.clone()),
            (None, false) => None,
        };
        if status.message.is_none() {
            let deciding = match status.state {
                S::Pending => status.apps.iter().find(|a| a.state == S::Pending),
                S::RollingOut => status
                    .apps
                    .iter()
                    .find(|a| a.state == S::RollingOut)
                    .or_else(|| status.apps.iter().find(|a| a.state == S::Degraded))
                    .or_else(|| status.apps.iter().find(|a| a.state != S::Ready)),
                _ => None,
            };
            status.message = deciding.and_then(named);
        }
        Ok(Some((status, counted)))
    }

    /// (P3) What the reconciler and the rollout task read beside the snapshot.
    pub fn rollout_inputs(&self) -> Result<super::rollout::RolloutInputs> {
        self.copied(|copy| copy.rollout.clone())
    }

    /// (1.2.12) The machines that were committed unreachable at `since` or later.
    pub fn lost_since(&self, since: Millis) -> Result<BTreeSet<MachineId>> {
        self.read(|c| super::rollout::lost_since(c, since))
    }

    /// (P3) `apps.status`; `None` when the app is not declared.
    pub fn app_status(&self, app: &str) -> Result<Option<crate::contract::wire::AppStatus>> {
        self.read(|c| super::rollout::app_status(c, app))
    }

    /// (P3) An app's allocations with what their machines last reported.
    pub fn pods_of_app(&self, app: &str) -> Result<Vec<super::rollout::PodRow>> {
        self.read(|c| super::rollout::pods_of_app(c, app))
    }

    /// (P3) A machine's allocations with what it last reported about them.
    pub fn pods_of_machine(&self, machine: MachineId) -> Result<Vec<super::rollout::PodRow>> {
        self.read(|c| super::rollout::pods_of_machine(c, machine))
    }

    pub fn secret(&self, name: &str) -> Result<Option<SecretRow>> {
        self.read(|c| db::get_secret(c, name))
    }

    // ───────────── (1.1.0, P5) secrets ─────────────

    /// Metadata of user secrets by name.
    pub fn secret_infos(&self, page: &PageRequest) -> Result<Page<SecretInfoRow>> {
        let limit = db::limit(page);
        let after = db::after(page)?;
        self.read(|c| {
            let mut st = c.prepare_cached(
                "SELECT name, version, updated_at FROM secret WHERE name > ?1 ORDER BY name LIMIT ?2",
            )?;
            let rows = st.query_map(params![after, i64::from(limit + 1)], secret_info_row)?;
            let items = rows.collect::<rusqlite::Result<Vec<_>>>()?;
            Ok(db::page(items, limit, |s| s.name.clone()))
        })
    }

    /// `SecretInfo` of one user secret.
    pub fn secret_info(&self, name: &str) -> Result<Option<SecretInfoRow>> {
        self.read(|c| {
            Ok(
                c.prepare_cached("SELECT name, version, updated_at FROM secret WHERE name = ?1")?
                    .query_row([name], secret_info_row)
                    .optional()?,
            )
        })
    }

    pub fn idempotency(&self, key: &str) -> Result<Option<IdempotencyRow>> {
        self.read(|c| {
            let raw: Option<(String, String, Vec<u8>, String, i64)> = c
                .query_row(
                    "SELECT key, token, request_hash, response, created_at FROM idempotency
                     WHERE key = ?1",
                    [key],
                    |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?)),
                )
                .optional()?;
            raw.map(|(key, token, request_hash, response, created_at)| {
                Ok(IdempotencyRow {
                    key,
                    token: TokenId(token),
                    request_hash,
                    response: serde_json::from_str(&response)
                        .map_err(|e| Error::internal(format!("bad stored response: {e}")))?,
                    created_at,
                })
            })
            .transpose()
        })
    }

    /// Events with `seq > cursor`, filtered by type. `not_found` if `cursor` is older than
    /// the oldest kept event (rule "Events and webhooks", WatchNoGap).
    pub fn events(&self, cursor: u64, types: &[String], limit: u32) -> Result<Vec<Event>> {
        let limit = limit.clamp(1, db::MAX_LIMIT);
        self.read(|c| {
            let floor = db::u(db::meta_get(c, "event_floor")?);
            if cursor.saturating_add(1) < floor {
                return Err(Error::not_found(format!(
                    "cursor {cursor} is older than the oldest kept event {floor}"
                )));
            }
            let mut sql = String::from("SELECT seq, type, ts, data FROM event WHERE seq > ?1");
            let mut p: Vec<Box<dyn rusqlite::ToSql>> = vec![Box::new(db::i(cursor))];
            if !types.is_empty() {
                sql.push_str(" AND type IN (");
                for (n, t) in types.iter().enumerate() {
                    if n > 0 {
                        sql.push(',');
                    }
                    sql.push_str(&format!("?{}", n + 2));
                    p.push(Box::new(t.clone()));
                }
                sql.push(')');
            }
            sql.push_str(&format!(" ORDER BY seq LIMIT {limit}"));
            let mut st = c.prepare(&sql)?;
            let rows = st.query_map(params_from_iter(p.iter()), |r| {
                Ok((
                    r.get::<_, i64>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, i64>(2)?,
                    r.get::<_, String>(3)?,
                ))
            })?;
            let mut out = Vec::new();
            for r in rows {
                let (seq, t, ts, data) = r?;
                out.push(Event {
                    seq: db::u(seq),
                    event_type: t,
                    ts,
                    data: serde_json::from_str(&data).unwrap_or(serde_json::Value::Null),
                });
            }
            Ok(out)
        })
    }

    /// One run of `app` by its id, at its latest attempt, with the job it runs.
    pub fn job_run(&self, app: &str, id: &str) -> Result<Option<(String, JobRunRow)>> {
        self.read(|c| {
            Ok(c.query_row(
                "SELECT r.job, j.attempt, CASE WHEN r.done = 0 AND j.state = 'cancelled' THEN 'pending' ELSE j.state END FROM run r JOIN job_run j ON j.id = r.id
                 WHERE r.app = ?1 AND r.id = ?2 ORDER BY j.attempt DESC LIMIT 1",
                params![app, id],
                |r| {
                    Ok((
                        r.get::<_, String>(0)?,
                        JobRunRow {
                            id: JobRunId(id.to_string()),
                            attempt: u32::try_from(r.get::<_, i64>(1)?).unwrap_or(0),
                            state: jobs::state_parse(&r.get::<_, String>(2)?),
                        },
                    ))
                },
            )
            .optional()?)
        })
    }

    // A: extend here

    /// The digest a pod generation is fixed to (G22), once its first instance is allocated.
    pub fn generation_digest(
        &self,
        app: &str,
        pod: &str,
        generation: u64,
    ) -> Result<Option<ImageDigest>> {
        self.read(|c| {
            Ok(c.query_row(
                "SELECT digest FROM generation_digest WHERE app = ?1 AND pod = ?2 AND generation = ?3",
                params![app, pod, db::i(generation)],
                |r| r.get::<_, String>(0),
            )
            .optional()?
            .map(ImageDigest))
        })
    }

    /// Whether a machine id was removed (peer calls from it are answered `gone`).
    pub fn machine_removed(&self, id: MachineId) -> Result<bool> {
        self.read(|c| {
            Ok(c.query_row(
                "SELECT 1 FROM removed_machine WHERE id = ?1",
                [id.to_string()],
                |_| Ok(()),
            )
            .optional()?
            .is_some())
        })
    }
}

/// The whole snapshot, from the database.
pub(super) fn snapshot_from(
    c: &Connection,
    quotas: super::quota::QuotaBook,
) -> Result<ClusterSnapshot> {
    let crons: Rows<(String, Cron)> = children(c, Kind::Cron, None)?.into();
    let mut allocations = db::allocs_where(c, "", &[])?;
    allocations.sort_unstable_by(|a, b| {
        let key = |a: &AllocationRecord| (a.generation, a.allocated_at);
        a.instance
            .cmp(&b.instance)
            .then_with(|| key(a).cmp(&key(b)))
    });
    let mut snap = ClusterSnapshot {
        sandboxes: super::sandboxes::all(c)?.into(),
        sandbox_snapshots: super::sandboxes::snapshots(c)?.into(),
        applied: super::read_applied(c)?,
        machines: db::all_machines(c)?.into(),
        allocations: allocations.into(),
        apps: apps(c, None)?.into(),
        pods: pods(c, None)?.into(),
        volumes: children(c, Kind::Volume, None)?.into(),
        routes: children(c, Kind::Route, None)?.into(),
        connections: children(c, Kind::Connection, None)?.into(),
        jobs: children(c, Kind::Job, None)?.into(),
        cron_state: crons
            .iter()
            .map(|(app, cron)| cron_row(c, &format!("{app}/{}", cron.name)))
            .collect::<Result<Vec<_>>>()?
            .into(),
        crons,
        active_runs: active_runs(c, None)?.into(),
        volume_homes: db::volume_homes(c, None)?.into(),
        controllers: super::machines::controllers(c)?,
        handler_reserve: super::machines::handler_reserve(c)?,
        image_platforms: image_platforms(c)?.into_iter().collect(),
        volume_zones: super::volumes::volume_zones(c, None)?.into(),
        volume_waits: super::volumes::volume_waits(c, None)?.into(),
        volume_home_disk: super::volumes::volume_home_disk(c, None)?.into(),
        versions: super::steps::versions(c, None)?.into(),
        disk_slots: super::disk_slots::rows(c, None)?.into(),
        quotas,
        counting: super::least::Counting::read(c)?,
        ..Default::default()
    };
    let mut overcommitted = Vec::new();
    snap.zones = super::zones::Policy::read(c, &snap.machines, &snap.controllers)?;
    for m in &snap.machines {
        let slots = super::machines::overcommitted(c, &snap, m)?;
        overcommitted.extend(slots.map(|slots| (m.id, slots)));
    }
    snap.overcommitted = overcommitted.into();
    Ok(snap)
}

// Every row of a kind, or the row `(app, name)`, in the order of its key.

pub(super) fn apps(c: &Connection, one: Option<(&str, &str)>) -> Result<Vec<App>> {
    let rows = db::specs(c, Kind::App, one)?;
    Ok(rows.into_iter().map(|(_, _, app)| app).collect())
}

pub(super) fn pods(c: &Connection, one: Option<(&str, &str)>) -> Result<Vec<(String, Pod, u64)>> {
    let rows = db::specs(c, Kind::Pod, one)?;
    Ok(rows
        .into_iter()
        .map(|(app, g, pod)| (app, pod, g))
        .collect())
}

pub(super) fn children<T: serde::de::DeserializeOwned>(
    c: &Connection,
    kind: Kind,
    one: Option<(&str, &str)>,
) -> Result<Vec<(String, T)>> {
    let rows = db::specs(c, kind, one)?;
    Ok(rows.into_iter().map(|(app, _, spec)| (app, spec)).collect())
}

/// (app, pod, time) of the last committed scale of every pod, or of `one`.
pub(super) fn scale_clock(
    c: &Connection,
    one: Option<(&str, &str)>,
) -> Result<Vec<(String, String, Millis)>> {
    let which = one.map_or("", |_| "WHERE app = ?1 AND pod = ?2");
    let mut st = c.prepare_cached(&format!(
        "SELECT app, pod, changed_at FROM pod_scale_clock {which} ORDER BY app, pod"
    ))?;
    let p = one.map(|(app, pod)| [app, pod]);
    let rows = st.query_map(params_from_iter(p.iter().flatten()), |r| {
        Ok((r.get(0)?, r.get(1)?, r.get(2)?))
    })?;
    Ok(rows.collect::<rusqlite::Result<_>>()?)
}

pub(super) fn cron_row(c: &Connection, cron: &str) -> Result<CronRow> {
    let (paused, cursor) = c
        .query_row(
            "SELECT paused, MAX(cursor, 0)
               FROM cron_state WHERE cron = ?1",
            [cron],
            |r| Ok((r.get::<_, i64>(0)? != 0, r.get::<_, i64>(1)?)),
        )
        .optional()?
        .unwrap_or((false, 0));
    let last = c
        .query_row(
            "SELECT scheduled_at FROM cron_occurrence WHERE cron = ?1
             ORDER BY scheduled_at DESC LIMIT 1",
            [cron],
            |r| r.get(0),
        )
        .optional()?;
    Ok(CronRow {
        cron: cron.to_string(),
        paused,
        cursor,
        last_occurrence: last,
    })
}

pub(super) fn job_stop_ids(c: &Connection) -> Result<Vec<JobRunId>> {
    let mut st = c.prepare_cached("SELECT id FROM run WHERE stop = 1 AND done = 0 ORDER BY id")?;
    let rows = st.query_map([], |r| Ok(JobRunId(r.get(0)?)))?;
    Ok(rows.collect::<rusqlite::Result<Vec<_>>>()?)
}

/// Every run that is not over, or the run `one` while it is not.
pub(super) fn active_runs(c: &Connection, one: Option<&str>) -> Result<Vec<ActiveRun>> {
    let which = one.map_or("", |_| "AND r.id = ?1");
    let mut st = c.prepare_cached(&format!(
        "SELECT r.id, r.app, r.job, r.cron, r.scheduled_at, j.attempt, j.state, a.machine, a.started_at,
                (SELECT COUNT(*) FROM job_run p WHERE p.id = r.id AND p.attempt < j.attempt
                   AND p.state = 'cancelled'),
                r.spec
         FROM run r
         LEFT JOIN job_run j ON j.id = r.id
              AND j.attempt = (SELECT MAX(attempt) FROM job_run WHERE id = r.id)
         LEFT JOIN job_attempt a ON a.id = j.id AND a.attempt = j.attempt
         WHERE r.done = 0 {which} ORDER BY r.id"
    ))?;
    let rows = st.query_map(params_from_iter(one), |r| {
        Ok((
            r.get::<_, String>(0)?,
            r.get::<_, String>(1)?,
            r.get::<_, String>(2)?,
            r.get::<_, Option<String>>(3)?,
            r.get::<_, Option<i64>>(4)?,
            r.get::<_, Option<i64>>(5)?,
            r.get::<_, Option<String>>(6)?,
            r.get::<_, Option<String>>(7)?,
            r.get::<_, Option<i64>>(8)?,
            r.get::<_, Option<i64>>(9)?,
            r.get::<_, Option<String>>(10)?,
        ))
    })?;
    let mut out = Vec::new();
    for r in rows {
        let (
            id,
            app,
            job,
            cron,
            scheduled_at,
            attempt,
            state,
            machine,
            started_at,
            preempted,
            spec,
        ) = r?;
        // COR-217: what a cron run pinned at its creation.
        let spec = spec
            .map(|s| {
                serde_json::from_str::<super::RunSpec>(&s)
                    .map_err(|e| Error::internal(format!("bad stored spec of run {id}: {e}")))
            })
            .transpose()?;
        out.push(ActiveRun {
            app,
            job,
            run: JobRunId(id),
            attempt: attempt.and_then(|a| u32::try_from(a).ok()).unwrap_or(0),
            state: state
                .as_deref()
                .map(jobs::state_parse)
                .unwrap_or(JobRunState::Pending),
            machine: machine.and_then(|m| m.parse().ok()),
            started_at,
            cron: match (cron, scheduled_at) {
                (Some(cron), Some(scheduled_at)) => Some(CronOccurrenceRef { cron, scheduled_at }),
                _ => None,
            },
            preempted: preempted.and_then(|n| u32::try_from(n).ok()).unwrap_or(0),
            spec,
        });
    }
    Ok(out)
}

// ───────────────────────────── 1.1.0 crons and runs (P4) ─────────────────────────────

/// Where a cron run's pod is, for its logs and its cancellation.
pub(crate) struct CronRunTarget {
    /// The engine scope of the run's pod (the cron's app, or `_crons`).
    pub scope: String,
    pub job: String,
    /// The latest attempt that was placed, and its machine.
    pub placed: Option<(u32, MachineId)>,
}

impl StateReader {
    /// `GET /v3/jobs`: the stored declarations in ID order.
    pub(crate) fn cron_decls(&self, page: &PageRequest) -> Result<Page<serde_json::Value>> {
        let limit = db::limit(page);
        let after = db::after(page)?;
        self.read(|c| {
            let rows = super::decl_cron::list(c, &after, limit + 1)?;
            let p = db::page(rows, limit, |d| d.id.clone());
            Ok(Page {
                items: p.items.into_iter().map(|d| d.declared).collect(),
                next_page_token: p.next_page_token,
            })
        })
    }

    /// One cron: its stored declaration, its image pins and its engine key (`"scope/id"`).
    pub(crate) fn cron_decl(
        &self,
        id: &str,
    ) -> Result<Option<(serde_json::Value, StoredPins, String)>> {
        self.read(|c| {
            Ok(super::decl_cron::load(c, id)?.map(|d| {
                let key = d.key();
                (d.declared, d.pins, key)
            }))
        })
    }

    /// One run of a cron (`usage` unset).
    pub(crate) fn cron_run(&self, id: &str) -> Result<Option<crate::contract::wire::CronRun>> {
        self.read(|c| super::decl_cron::get_run(c, id))
    }

    /// `GET /v3/runs`: newest first, optionally of one cron and in one state.
    pub(crate) fn cron_runs(
        &self,
        cron_id: Option<&str>,
        state: Option<&str>,
        page: &PageRequest,
    ) -> Result<Page<crate::contract::wire::CronRun>> {
        let limit = db::limit(page);
        let after = db::after(page)?;
        let (before_at, before_id) = if after.is_empty() {
            (i64::MAX, String::new())
        } else {
            let (at, id) = after
                .split_once(':')
                .ok_or_else(|| Error::invalid("bad page_token"))?;
            (
                at.parse::<i64>()
                    .map_err(|_| Error::invalid("bad page_token"))?,
                id.to_string(),
            )
        };
        self.read(|c| {
            let mut st = c.prepare_cached(&format!(
                "SELECT {} FROM cron_run
                 WHERE (?1 IS NULL OR cron_id = ?1) AND (?2 IS NULL OR state = ?2)
                   AND (?3 = '' OR (created_at, id) < (?4, ?3))
                 ORDER BY created_at DESC, id DESC LIMIT ?5",
                super::decl_cron::RUN_COLS
            ))?;
            let rows = st.query_map(
                params![cron_id, state, before_id, before_at, i64::from(limit) + 1],
                super::decl_cron::run_from_row,
            )?;
            let items = rows.collect::<rusqlite::Result<Vec<_>>>()?;
            Ok(db::page(items, limit, |r| {
                format!("{}:{}", r.created_at, r.id)
            }))
        })
    }

    /// The pod side of cron run `id` (`None`: no such run of a cron).
    pub(crate) fn cron_run_target(&self, id: &str) -> Result<Option<CronRunTarget>> {
        self.read(|c| {
            let run: Option<(String, String)> = c
                .query_row(
                    "SELECT r.app, r.job FROM run r JOIN cron_run x ON x.id = r.id
                     WHERE r.id = ?1",
                    [id],
                    |r| Ok((r.get(0)?, r.get(1)?)),
                )
                .optional()?;
            let Some((scope, job)) = run else {
                return Ok(None);
            };
            let placed: Option<(i64, String)> = c
                .query_row(
                    "SELECT attempt, machine FROM job_attempt WHERE id = ?1 AND machine IS NOT NULL
                     ORDER BY attempt DESC LIMIT 1",
                    [id],
                    |r| Ok((r.get(0)?, r.get(1)?)),
                )
                .optional()?;
            Ok(Some(CronRunTarget {
                scope,
                job,
                placed: placed.and_then(|(n, m)| {
                    Some((u32::try_from(n).ok()?, m.parse::<MachineId>().ok()?))
                }),
            }))
        })
    }
}

// ───────────────────────────── 1.1.0 machines (P6) ─────────────────────────────

/// The architectures a machine read from the image pinned as `reference` (`image_platform`,
/// by its digest; `RecordImagePlatform`), `None` while none did. An image of another operating
/// system than Linux is `os/architecture`, which no machine has.
pub(crate) fn learned_architectures(
    c: &Connection,
    reference: &str,
) -> Result<Option<Vec<String>>> {
    let Some(digest) = crate::scheduler::pinned_digest(reference) else {
        return Ok(None);
    };
    let platform: Option<String> = c
        .prepare_cached("SELECT platform FROM image_platform WHERE digest = ?1")?
        .query_row([digest.0], |r| r.get(0))
        .optional()?;
    Ok(platform.map(|p| match p.split_once('/') {
        Some(("linux", arch)) => vec![crate::machine::facts::architecture(arch)],
        _ => vec![p],
    }))
}

/// The architectures a stored declaration's pin of the image `digest` names, `None` when no
/// pin of it does.
pub(crate) fn pinned_platforms(
    c: &Connection,
    digest: &ImageDigest,
) -> Result<Option<Vec<String>>> {
    let mut st = c.prepare_cached(
        "SELECT resolved_images FROM app_decl WHERE instr(resolved_images, ?1)
         UNION ALL SELECT resolved_images FROM decl WHERE instr(resolved_images, ?1)",
    )?;
    let mut rows = st.query([&digest.0])?;
    while let Some(row) = rows.next()? {
        let pins: StoredPins = serde_json::from_str(&row.get::<_, String>(0)?)?;
        let named = pins
            .into_values()
            .filter(|p| crate::scheduler::pinned_digest(&p.reference).as_ref() == Some(digest))
            .find_map(|p| p.platforms.filter(|named| !named.is_empty()));
        if named.is_some() {
            return Ok(named);
        }
    }
    Ok(None)
}

/// The architectures of one `app_decl.resolved_images` document, keyed by both the image
/// string as declared and its pinned reference: `{"<image>": {"ref": "...", "platforms":
/// ["linux/amd64", ...]}}` (the deploy package's form). A pin without `platforms` (the
/// registry did not say), or a plain string value, has those a machine read from the image
/// ([`learned_architectures`]) and, while none did, no entry: it may go anywhere, and a
/// machine of another platform refuses to start it.
fn platforms_from(c: &Connection, raw: &str) -> Result<BTreeMap<String, Vec<String>>> {
    let mut out = BTreeMap::new();
    let Ok(serde_json::Value::Object(map)) = serde_json::from_str::<serde_json::Value>(raw) else {
        return Ok(out);
    };
    for (image, pin) in map {
        let (reference, platforms) = match &pin {
            serde_json::Value::String(r) => (Some(r.clone()), None),
            serde_json::Value::Object(o) => (
                o.get("ref").and_then(|r| r.as_str()).map(str::to_string),
                o.get("platforms").and_then(|p| p.as_array()).map(|a| {
                    let mut v: Vec<String> = a
                        .iter()
                        .filter_map(|x| x.as_str())
                        .map(crate::machine::facts::platform_architecture)
                        .collect();
                    v.sort();
                    v.dedup();
                    v
                }),
            ),
            _ => continue,
        };
        let platforms = match (platforms, &reference) {
            (Some(p), _) => p,
            (None, Some(r)) => match learned_architectures(c, r)? {
                Some(p) => p,
                None => continue,
            },
            (None, None) => continue,
        };
        if let Some(r) = reference {
            out.insert(r, platforms.clone());
        }
        out.insert(image, platforms);
    }
    Ok(out)
}

/// The image architectures of `app` (the one accessor of `app_decl.resolved_images` for
/// the architecture rule), and of its older versions that still have pods: image (declared or
/// pinned) -> architectures, `[]` or no entry for any.
pub(crate) fn image_platforms_of(
    c: &Connection,
    app: &str,
) -> Result<BTreeMap<String, Vec<String>>> {
    let raw: Option<String> = c
        .query_row(
            "SELECT resolved_images FROM app_decl WHERE app = ?1",
            [app],
            |r| r.get(0),
        )
        .optional()?;
    let mut out = BTreeMap::new();
    for raw in raw.into_iter().chain(super::steps::template_pins(c, app)?) {
        for (image, platforms) in platforms_from(c, &raw)? {
            out.entry(image).or_insert(platforms);
        }
    }
    Ok(out)
}

/// [`image_platforms_of`] for every app.
pub(crate) fn image_platforms(
    c: &Connection,
) -> Result<BTreeMap<String, BTreeMap<String, Vec<String>>>> {
    let mut st = c.prepare_cached("SELECT app, resolved_images FROM app_decl")?;
    let rows = st.query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)))?;
    let mut out = BTreeMap::new();
    for row in rows {
        let (app, raw) = row?;
        let p = platforms_from(c, &raw)?;
        if !p.is_empty() {
            out.insert(app, p);
        }
    }
    for app in super::steps::template_apps(c)? {
        let p = image_platforms_of(c, &app)?;
        if !p.is_empty() {
            out.insert(app, p);
        }
    }
    Ok(out)
}

impl StateReader {
    /// Capacity, allocatable and allocated of machine `id` from committed state, with its
    /// record and whether it is a controller.
    pub fn machine_resources(
        &self,
        id: MachineId,
    ) -> Result<Option<(MachineRecord, bool, super::machines::MachineResources)>> {
        self.read(|c| {
            let Some(m) = db::get_machine(c, id)? else {
                return Ok(None);
            };
            let controller = super::machines::is_controller(c, id)?;
            let r = super::machines::machine_resources(c, &m, Volumes::Running)?;
            Ok(Some((m, controller, r)))
        })
    }

    /// Every machine with whether it is a controller and its resources, by ID.
    pub fn machines_with_resources(
        &self,
    ) -> Result<Vec<(MachineRecord, bool, super::machines::MachineResources)>> {
        self.read(|c| {
            let controllers = super::machines::controllers(c)?;
            let handlers = super::machines::handler_reserve(c)?;
            let mut out = Vec::new();
            for m in db::all_machines(c)? {
                let controller = controllers.contains(&m.id);
                let r = super::machines::resources_with_pool(
                    c,
                    &m,
                    controller,
                    &handlers,
                    Volumes::Running,
                )?;
                out.push((m, controller, r));
            }
            Ok(out)
        })
    }

    /// Whether machine `id` stores a local persistent volume (retained ones included).
    pub fn holds_local_persistent(&self, id: MachineId) -> Result<bool> {
        self.read(|c| super::machines::holds_local_persistent(c, id))
    }

    /// G14: the instances whose local persistent volume keeps its data on machine `id`
    /// ([`db::volume_homes_on`]).
    pub fn volume_homes_on(&self, id: MachineId) -> Result<BTreeSet<InstanceId>> {
        self.read(|c| db::volume_homes_on(c, id))
    }

    /// The drain episode of machine `id`, if it ever had one.
    pub fn drain_episode(&self, id: MachineId) -> Result<Option<super::drain::DrainEpisode>> {
        self.read(|c| super::drain::episode(c, id))
    }

    /// Every drain episode still running.
    pub fn running_drains(&self) -> Result<Vec<super::drain::DrainEpisode>> {
        self.read(super::drain::running)
    }

    // ── P7: volumes (`state/volumes.rs`) ──

    /// The leader's volume task input: `None` when no app declares an externally provisioned
    /// volume and none is left (nothing to decide), else the snapshot and every `provisioned_volume`
    /// row from one transaction.
    pub fn volume_inputs(
        &self,
    ) -> Result<Option<(ClusterSnapshot, Vec<super::volumes::VolumeRow>)>> {
        if !self.read(super::volumes::any_provisioned)? {
            return Ok(None);
        }
        let inputs = |copy: &super::copy::Copy, c: &Connection| {
            Ok((copy.snap.clone(), super::volumes::all_rows(c)?))
        };
        self.copied_with(inputs).map(Some)
    }

    /// View section `provisioned_volumes` of `machine`.
    pub fn volume_view(&self, machine: MachineId) -> Result<Vec<ViewVolume>> {
        self.read(|c| super::volumes::view_section(c, machine))
    }

    // ── P10: usage (`state/usage.rs`)

    /// The usage report sequence committed for `machine` (0 before its first report).
    pub fn usage_committed_seq(&self, machine: MachineId) -> Result<u64> {
        self.read(|c| super::usage::report_seq(c, machine))
    }

    /// The committed stops `machine` must reconcile its meters to (`usage::UsageStop`).
    pub fn usage_stops(&self, machine: MachineId) -> Result<Vec<crate::usage::UsageStop>> {
        self.read(|c| super::usage::stops(c, machine))
    }

    /// Every machine's committed usage report sequence.
    pub fn usage_report_seqs(&self) -> Result<Vec<(MachineId, u64)>> {
        self.read(super::usage::report_seqs)
    }

    /// The machines with a committed stop that no committed report of theirs carries yet.
    pub(crate) fn usage_machines_with_stops(
        &self,
    ) -> Result<std::collections::BTreeSet<MachineId>> {
        self.read(super::usage::machines_with_stops)
    }

    /// Whether a `RecordUsage` without reports has work (volumes, removed machines).
    pub fn usage_leader_work(&self) -> Result<bool> {
        self.read(super::usage::leader_work)
    }

    /// The view's usage section: attribution of each listed pod (`state::usage::attribution`).
    pub fn usage_attribution(
        &self,
        pods: &[(InstanceId, u64, LogIndex)],
    ) -> Result<serde_json::Value> {
        self.read(|c| super::usage::attribution(c, pods))
    }

    /// Totals of a cron run over its attempts, and whether every attempt was metered to its end.
    pub fn usage_run(&self, run: &str) -> Result<Option<(UsageRow, bool)>> {
        self.read(|c| super::usage::run_totals(c, run))
    }

    /// (1.2.3) The deployed `UsageWebhook`, if any.
    pub fn usage_webhook(&self) -> Result<Option<super::usage::UsageWebhookRow>> {
        self.read(super::usage::webhook)
    }

    /// (1.2.3) The undelivered usage batches in sealing order (without their bytes).
    pub fn usage_outbox(&self) -> Result<Vec<super::usage::OutboxEntry>> {
        self.read(super::usage::outbox)
    }

    /// (1.2.3) The exact bytes of undelivered usage batch `seq`.
    pub fn usage_outbox_body(&self, seq: u64) -> Result<Option<Vec<u8>>> {
        self.read(|c| super::usage::outbox_body(c, seq))
    }

    /// (1.2.3) `GET /v3/usage-webhook`: the declaration and the delivery state.
    pub fn usage_webhook_status(&self) -> Result<Option<serde_json::Value>> {
        self.read(super::decl_usage_webhook::status)
    }
}

/// `"pod <pending pod id>: <reason>"`, the message `apps.status` gives a pending app (the same
/// pod id `apps.pods` lists: `<app>:<slot>:pending`, `api/admin/apps_read.rs`).
fn pending_reason(u: &crate::scheduler::Unplaced) -> String {
    let i = &u.instance;
    let id = if i.pod == super::deploy::MAIN_POD {
        format!("{}:{}:pending", i.app, i.ordinal)
    } else {
        format!("{}:{}-{}:pending", i.app, i.pod, i.ordinal)
    };
    format!("pod {id}: {}", u.reason)
}
