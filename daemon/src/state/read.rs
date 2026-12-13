//! Owner: A. The declared [`StateReader`] queries and [`StateReader::snapshot`].

use super::capacity::{self, CapacityRequestRow};
use super::jobs;
use super::{
    ActiveRun, ClusterSnapshot, CronRow, IdempotencyRow, JobRunRow, ResourceRow, RevisionRow,
    SecretRow, StateReader, TokenRow, blueprint, db, lock,
};
use crate::Result;
use crate::error::Error;
use crate::types::*;
use rusqlite::{Connection, OptionalExtension, params};
use std::collections::{BTreeMap, BTreeSet};

/// A webhook event that exhausted its retries (Webhook spec, `DeadLetterRecorded`).
#[derive(Clone, Debug, PartialEq, serde::Serialize, serde::Deserialize)]
pub struct DeadLetterRow {
    pub webhook: String,
    pub seq: u64,
    pub attempts: u32,
    pub error: String,
    pub at: Millis,
}

use super::secrets::{RegistryLoginRecord, SecretInfoRow};

fn secret_info_row(r: &rusqlite::Row<'_>) -> rusqlite::Result<SecretInfoRow> {
    Ok(SecretInfoRow {
        name: r.get(0)?,
        version: db::u(r.get(1)?),
        updated_at: r.get(2)?,
    })
}

pub(crate) struct PodAllocation {
    pub allocation: AllocationRecord,
    pub reachable: bool,
    pub cell: Option<String>,
}

pub(crate) struct ViewCoreSource {
    pub runtimes: BTreeMap<String, ViewRuntime>,
    pub secret_pins: BTreeMap<(String, u64), String>,
    pub record: MachineRecord,
    pub settings: ClusterSettings,
    pub allocations: Vec<AllocationRecord>,
    pub apps: BTreeMap<String, String>,
    pub pods: BTreeMap<(String, String), String>,
    pub retired_pods: BTreeMap<(String, String), u64>,
    /// The stop gates of this machine's allocations (decision 55).
    pub stop_gates: Vec<super::alloc::StopGateRow>,
    /// The withdrawal index of the newest stop gate that waits for other machines.
    pub stop_gate_at: LogIndex,
}

/// A named cell and the machine and placement rows from the same committed snapshot.
pub(crate) struct CellView {
    pub cell: ResourceRow,
    pub machines: Vec<MachineRecord>,
    pub allocations: BTreeMap<MachineId, Vec<AllocationRecord>>,
    pub apps: BTreeSet<String>,
    pub pods: BTreeSet<(String, String)>,
}

pub(crate) struct MetricsView {
    pub active: BTreeMap<InstanceId, BTreeSet<MachineId>>,
    pub autoscaled: BTreeMap<String, BTreeSet<String>>,
    pub applied: LogIndex,
}

fn rev_key(id: u64) -> String {
    format!("{id:020}")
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

    /// Everything the I/O-free cores need, read in one transaction.
    pub fn snapshot(&self) -> Result<ClusterSnapshot> {
        let mut snap = self.read(Self::snapshot_from)?;
        // Decision 56: the leader's liveness view (leader memory; empty elsewhere).
        super::machines::fill_liveness(self, &mut snap);
        Ok(snap)
    }

    fn cell_view_from(c: &Connection, row: ResourceRow) -> Result<CellView> {
        let machines = db::machines_where(
            c,
            "WHERE json_extract(info, '$.cell') = ?1 ORDER BY id",
            &[&row.name],
        )?;
        let mut allocations = BTreeMap::new();
        let mut apps = BTreeSet::new();
        let mut pods = BTreeSet::new();
        for machine in &machines {
            let placed = db::allocs_of_machine(c, machine.id)?;
            for allocation in &placed {
                let id = &allocation.instance;
                // Job-attempt rows are not pods.
                if !id.pod.contains('.') {
                    pods.insert((id.app.clone(), id.pod.clone()));
                }
                apps.insert(id.app.clone());
            }
            allocations.insert(machine.id, placed);
        }
        Ok(CellView {
            cell: row,
            machines,
            allocations,
            apps,
            pods,
        })
    }

    pub(crate) fn cell_view(&self, cell: &str) -> Result<CellView> {
        self.read(|c| {
            let row = db::get_resource(c, Kind::Cell, "", cell)?
                .ok_or_else(|| Error::not_found(format!("cell {cell:?}")))?;
            Self::cell_view_from(c, row)
        })
    }

    /// Validate the continuation against this cell version and traverse exactly its occupied
    /// resources. The cursor is opened inside the same read snapshot as the rows.
    pub(crate) fn cell_resource_page<T>(
        &self,
        cell: &str,
        kind: Kind,
        pagination: impl FnOnce(u64) -> Result<(T, PageRequest)>,
    ) -> Result<(T, Page<ResourceRow>)> {
        self.read(|c| {
            let row = db::get_resource(c, Kind::Cell, "", cell)?
                .ok_or_else(|| Error::not_found(format!("cell {cell:?}")))?;
            let (response, request) = pagination(row.version)?;
            let after = db::after(&request)?;
            let limit = db::limit(&request);
            let view = Self::cell_view_from(c, row)?;
            let keys = match kind {
                Kind::App => view
                    .apps
                    .into_iter()
                    .map(|name| (String::new(), name))
                    .collect(),
                Kind::Pod => view.pods,
                _ => return Err(Error::invalid("unsupported cell resource collection")),
            };
            let key = |app: &str, name: &str| {
                if app.is_empty() {
                    name.to_owned()
                } else {
                    format!("{app}\0{name}")
                }
            };
            let mut rows = Vec::new();
            for (app, name) in keys {
                if key(&app, &name) <= after {
                    continue;
                }
                if let Some(row) = db::get_resource(c, kind, &app, &name)? {
                    rows.push(row);
                    if rows.len() > limit as usize {
                        break;
                    }
                }
            }
            Ok((
                response,
                db::page(rows, limit, |row| {
                    key(row.app.as_deref().unwrap_or(""), &row.name)
                }),
            ))
        })
    }

    /// State and the last committed manual or automatic scale time in one snapshot.
    pub fn autoscaling_inputs(&self) -> Result<(ClusterSnapshot, Vec<(String, String, Millis)>)> {
        self.read(|c| {
            let snapshot = Self::snapshot_from(c)?;
            let mut query = c.prepare_cached("SELECT app, pod, changed_at FROM pod_scale_clock")?;
            let rows = query
                .query_map([], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)))?
                .collect::<rusqlite::Result<_>>()?;
            Ok((snapshot, rows))
        })
    }

    fn snapshot_from(c: &Connection) -> Result<ClusterSnapshot> {
        let applied = super::read_applied(c)?;
        let mut s = ClusterSnapshot {
            applied,
            settings: db::settings(c)?,
            revision: db::current_revision(c)?,
            machines: db::all_machines(c)?,
            allocations: db::allocs_where(c, "ORDER BY instance, generation", &[])?,
            secret_versions: db::secret_versions(c)?,
            volume_homes: db::volume_homes(c)?,
            controllers: super::machines::controllers(c)?,
            handler_reserve: super::machines::handler_reserve(c)?,
            image_platforms: image_platforms(c)?,
            volume_zones: super::volumes_v2::volume_zones(c)?,
            volume_home_disk: super::volumes_v2::volume_home_disk(c)?,
            ..Default::default()
        };
        for row in db::list_kind(c, Kind::Cell)? {
            s.cells.push(db::typed(&row)?);
        }
        for row in db::list_kind(c, Kind::App)? {
            s.apps.push(db::typed(&row)?);
        }
        for row in db::list_kind(c, Kind::Pod)? {
            s.pods.push((
                row.app.clone().unwrap_or_default(),
                db::typed(&row)?,
                row.generation,
            ));
        }
        for row in db::list_kind(c, Kind::Volume)? {
            s.volumes
                .push((row.app.clone().unwrap_or_default(), db::typed(&row)?));
        }
        for row in db::list_kind(c, Kind::Connection)? {
            s.connections.push(db::typed(&row)?);
        }
        for row in db::list_kind(c, Kind::Route)? {
            s.routes
                .push((row.app.clone().unwrap_or_default(), db::typed(&row)?));
        }
        for row in db::list_kind(c, Kind::Job)? {
            s.jobs
                .push((row.app.clone().unwrap_or_default(), db::typed(&row)?));
        }
        Self::read_crons(c, &mut s)?;
        for row in db::list_kind(c, Kind::Autoscaling)? {
            s.machine_autoscaling.push(db::typed(&row)?);
        }
        s.active_runs = active_runs(c)?;
        Ok(s)
    }

    fn read_crons(c: &Connection, snapshot: &mut ClusterSnapshot) -> Result<()> {
        for row in db::list_kind(c, Kind::Cron)? {
            let app = row.app.clone().unwrap_or_default();
            let cron = format!("{app}/{}", row.name);
            snapshot.cron_state.push(cron_row(c, &cron)?);
            snapshot.crons.push((app, db::typed(&row)?));
        }
        Ok(())
    }

    /// The cron pass uses schedules, their state, and their app and job specs. (1.1.0, P4:
    /// always, whether or not the 1.0.0 replay protocol was activated.)
    pub(crate) fn cron_inputs(&self) -> Result<ClusterSnapshot> {
        self.read(|c| {
            let mut snapshot = ClusterSnapshot::default();
            Self::read_crons(c, &mut snapshot)?;
            if !snapshot.crons.is_empty() {
                for row in db::list_kind(c, Kind::App)? {
                    snapshot.apps.push(db::typed(&row)?);
                }
                for row in db::list_kind(c, Kind::Job)? {
                    snapshot
                        .jobs
                        .push((row.app.clone().unwrap_or_default(), db::typed(&row)?));
                }
            }
            Ok(snapshot)
        })
    }

    /// Active runs need every allocation for capacity checks. Without active runs,
    /// only the release pass can act, on leftover active job-attempt allocations.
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

    /// Active placements and autoscaling policies as of the same applied index.
    pub(crate) fn metrics_view(&self, cell: Option<&str>) -> Result<MetricsView> {
        self.read(|c| {
            let query = if let Some(name) = cell {
                if db::get_resource(c, Kind::Cell, "", name)?.is_none() {
                    return Err(Error::not_found(format!("cell {name:?}")));
                }
                "SELECT DISTINCT a.instance, a.machine FROM allocation a
                 JOIN machine m ON m.id = a.machine
                 WHERE a.state = 'active' AND json_extract(m.info, '$.cell') = ?1"
            } else {
                "SELECT DISTINCT instance, machine FROM allocation WHERE state = 'active'"
            };
            let mut st = c.prepare_cached(query)?;
            let rows = st.query_map(rusqlite::params_from_iter(cell), |r| {
                Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?))
            })?;
            let mut active = BTreeMap::<InstanceId, BTreeSet<MachineId>>::new();
            for row in rows {
                let (instance, machine) = row?;
                if let (Ok(instance), Ok(machine)) = (instance.parse(), machine.parse()) {
                    active.entry(instance).or_default().insert(machine);
                }
            }
            let mut st = c.prepare_cached(
                "SELECT app, name FROM resource
                 WHERE kind = 'pod' AND json_type(spec, '$.autoscaling') = 'object'",
            )?;
            let rows = st.query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?;
            let mut autoscaled = BTreeMap::<String, BTreeSet<String>>::new();
            for row in rows {
                let (app, pod) = row?;
                autoscaled.entry(app).or_default().insert(pod);
            }
            Ok(MetricsView {
                active,
                autoscaled,
                applied: super::read_applied(c)?,
            })
        })
    }

    pub(crate) fn job_inputs(&self) -> Result<(ClusterSnapshot, Vec<JobRunId>)> {
        let (mut snap, stops) = self.job_inputs_committed()?;
        // Decision 56: run attempts go only to machines the leader knows alive.
        super::machines::fill_liveness(self, &mut snap);
        Ok((snap, stops))
    }

    fn job_inputs_committed(&self) -> Result<(ClusterSnapshot, Vec<JobRunId>)> {
        self.read(|c| {
            let active: bool = c
                .prepare_cached("SELECT EXISTS(SELECT 1 FROM run WHERE done = 0)")?
                .query_row([], |r| r.get(0))?;
            if active {
                let mut snapshot = Self::snapshot_from(c)?;
                // (1.1.0, P4) The architectures of each cron's image, under its scope.
                for (scope, images) in super::decl_cron::image_platforms(c)? {
                    snapshot
                        .image_platforms
                        .entry(scope)
                        .or_default()
                        .extend(images);
                }
                return Ok((snapshot, job_stop_ids(c)?));
            }
            // Job attempts are app/job.run/attempt. The pattern includes every
            // instance whose pod component contains a dot, as in release_pass.
            let allocations = db::allocs_where(
                c,
                "WHERE state != 'stopping' AND instance GLOB '*/*.*/*'
                 ORDER BY instance, generation",
                &[],
            )?;
            Ok((
                ClusterSnapshot {
                    allocations,
                    ..ClusterSnapshot::default()
                },
                Vec::new(),
            ))
        })
    }

    /// A bounded page from the committed sweep position. None selects legacy scheduling.
    pub fn cron_sweep_page(&self) -> Result<Option<super::CronSweepPage>> {
        self.read(|c| {
            let Some((activated_at, after)) = jobs::cron_protocol(c)? else {
                return Ok(None);
            };
            let (app, name) = after
                .as_ref()
                .map_or(("", ""), |key| (key.app.as_str(), key.name.as_str()));
            let mut query = c.prepare_cached(&format!(
                "SELECT {} FROM resource WHERE kind = ?1 AND (app, name) > (?2, ?3)
                 ORDER BY app, name LIMIT ?4",
                db::RESOURCE_COLS
            ))?;
            let limit = crate::jobs::CRON_SWEEP_PAGE_SIZE;
            let rows = query.query_map(
                params![Kind::Cron.as_str(), app, name, (limit + 1) as i64],
                db::resource_from_row,
            )?;
            let rows = rows.collect::<rusqlite::Result<Vec<_>>>()?;
            let has_more = rows.len() > limit;
            let mut crons = Vec::with_capacity(rows.len().min(limit));
            for raw in rows.into_iter().take(limit) {
                let row = db::to_resource(raw)?;
                let key = CronSweepKey {
                    app: row.app.clone().unwrap_or_default(),
                    name: row.name.clone(),
                };
                let cron = db::typed::<Cron>(&row)?;
                let (paused, fence) = jobs::cron_fence(
                    c,
                    &format!("{}/{}", key.app, key.name),
                    row.version,
                    activated_at,
                )?;
                let eligible = !paused && jobs::cron_eligible(c, &key.app, &cron)?;
                crons.push(super::CronSweepItem {
                    key,
                    cron,
                    fence,
                    eligible,
                });
            }
            let next_after = if has_more {
                crons.last().map(|item| item.key.clone())
            } else {
                None
            };
            Ok(Some(super::CronSweepPage {
                after,
                next_after,
                crons,
            }))
        })
    }

    pub fn cron_replay_active(&self) -> Result<bool> {
        self.read(|c| Ok(jobs::cron_protocol(c)?.is_some()))
    }

    /// The current recovery fence and optionally a previously committed cutoff receipt.
    pub fn cron_recovery(
        &self,
        app: &str,
        name: &str,
        lookup: Option<(u64, Millis)>,
    ) -> Result<serde_json::Value> {
        self.read(|c| {
            let key = format!("{app}/{name}");
            let Some((activated_at, _)) = jobs::cron_protocol(c)? else {
                return Err(Error::conflict("cron replay is inactive"));
            };
            let resource = db::get_resource(c, Kind::Cron, app, name)?;
            let receipt = lookup
                .map(|(version, cutoff)| jobs::cron_recovery_receipt(c, &key, version, cutoff))
                .transpose()?
                .flatten();
            let current = resource
                .as_ref()
                .map(|resource| jobs::cron_fence(c, &key, resource.version, activated_at))
                .transpose()?;
            if current.is_none() && receipt.is_none() {
                return Err(Error::not_found(format!("cron {key:?}")));
            }
            Ok(serde_json::json!({
                "fence": current.map(|(_, fence)| fence),
                "paused": current.map(|(paused, _)| paused),
                "receipt": receipt,
            }))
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

    pub(crate) fn machines_matching(
        &self,
        page: &PageRequest,
        matches: impl Fn(&MachineRecord) -> bool,
    ) -> Result<Page<MachineRecord>> {
        let limit = db::limit(page);
        let after = db::after(page)?;
        self.read(|c| {
            let mut query = c.prepare_cached(&format!(
                "SELECT {} FROM machine WHERE id > ?1 ORDER BY id",
                db::MACHINE_COLS,
            ))?;
            let rows = query.query_map([after], db::machine_from_row)?;
            let mut items = Vec::new();
            for row in rows {
                let machine = db::to_machine(row?)?;
                if matches(&machine) {
                    items.push(machine);
                    if items.len() > limit as usize {
                        break;
                    }
                }
            }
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
                        o.public_key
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

    pub fn allocations(&self, page: &PageRequest) -> Result<Page<AllocationRecord>> {
        let limit = db::limit(page);
        let after = db::after(page)?;
        // Page key: "<instance>\n<generation>"; rows are ordered by (instance, generation).
        let (after_instance, after_generation) = match after.split_once('\n') {
            Some((i, g)) => (
                i.to_string(),
                g.parse::<i64>()
                    .map_err(|_| Error::invalid("bad page_token"))?,
            ),
            None => (after, -1),
        };
        self.read(|c| {
            let items = db::allocs_where(
                c,
                "WHERE (instance, generation) > (?1, ?2) ORDER BY instance, generation LIMIT ?3",
                &[&after_instance, &after_generation, &i64::from(limit + 1)],
            )?;
            Ok(db::page(items, limit, |a| {
                format!("{}\n{}", a.instance, a.generation)
            }))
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
            Ok(ViewCoreSource {
                runtimes,
                record,
                settings,
                allocations,
                apps: app_specs,
                pods: pod_specs,
                retired_pods,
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

    /// Allocations changed after `cursor` (view deltas cut by `changed_at`).
    pub fn allocations_changed_since(
        &self,
        id: MachineId,
        cursor: LogIndex,
    ) -> Result<Vec<AllocationRecord>> {
        self.read(|c| {
            db::allocs_where(
                c,
                "WHERE machine = ?1 AND changed_at > ?2 ORDER BY changed_at, instance",
                &[&id.to_string(), &db::i(cursor)],
            )
        })
    }

    /// (D) What every view's endpoint section is made of, in one read transaction: the
    /// applied index, every allocation (the active ones are the endpoints; a stopping one's
    /// machine stays a peer until it is gone), the machines committed unreachable (their pods
    /// are not ready endpoints: no traffic, no DNS; decision 43), the pending rollout holds,
    /// and each pod's
    /// `(app, name, version, spec)` (the spec only when its `version` is not `known`'s for that
    /// pod; versions are never reused, so an unchanged version is an unchanged spec).
    #[allow(clippy::type_complexity)]
    pub fn endpoint_source(
        &self,
        known: &dyn Fn(&str, &str) -> Option<u64>,
    ) -> Result<(
        LogIndex,
        Vec<AllocationRecord>,
        std::collections::BTreeSet<MachineId>,
        BTreeMap<super::rollout::DetailKey, Millis>,
        BTreeMap<super::rollout::DetailKey, Vec<u16>>,
        Vec<(String, String, u64, Option<serde_json::Value>)>,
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
                super::rollout::traffic_holds(c)?,
                ports,
                pods,
            ))
        })
    }

    pub fn allocations_of_app(&self, app: &str) -> Result<Vec<AllocationRecord>> {
        self.read(|c| db::allocs_with_prefix(c, &format!("{app}/")))
    }

    /// (P9) Every active allocation (pods and run attempts): `GET /v2/cluster/metrics`.
    pub fn active_allocations(&self) -> Result<Vec<AllocationRecord>> {
        self.read(|c| db::allocs_where(c, "WHERE state = 'active'", &[]))
    }

    /// The home machine of each instance's data of volume `name` of `app` ('' for a
    /// top-level volume), by instance (G14). Kept while the volume row exists, also after
    /// its app and pods are deleted.
    pub fn volume_homes_of(&self, app: &str, name: &str) -> Result<Vec<(String, String)>> {
        self.read(|c| {
            let mut st = c.prepare_cached(
                "SELECT instance, machine FROM volume_home WHERE scope = ?1 AND volume = ?2
                 ORDER BY instance",
            )?;
            let rows = st.query_map(params![app, name], |r| {
                Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?))
            })?;
            Ok(rows.collect::<rusqlite::Result<Vec<_>>>()?)
        })
    }

    /// Fetch the pod, whether it or its app is stopped (`:stop`), and the status of its
    /// allocated instances at one SQLite snapshot.
    pub(crate) fn pod_instances(
        &self,
        app: &str,
        pod: &str,
    ) -> Result<(ResourceRow, bool, Vec<PodAllocation>)> {
        self.read(|c| {
            let spec = db::get_resource(c, Kind::Pod, app, pod)?
                .ok_or_else(|| Error::not_found(format!("pod {app}/{pod} not found")))?;
            let flag = |row: &ResourceRow| {
                row.spec
                    .get("stopped")
                    .and_then(serde_json::Value::as_bool)
                    .unwrap_or(false)
            };
            let stopped = flag(&spec)
                || db::get_resource(c, Kind::App, "", app)?
                    .as_ref()
                    .is_some_and(flag);
            // '/' to '0' is the exact lexicographic range for the app/pod/ prefix.
            let mut query = c.prepare_cached(&format!(
                "SELECT {}, COALESCE(host.reachable, 0), json_extract(host.info, '$.cell')
                 FROM allocation
                 LEFT JOIN (SELECT id, reachable, info FROM machine) AS host
                   ON allocation.machine = host.id
                 WHERE instance >= ?1 AND instance < ?2",
                db::ALLOC_COLS
            ))?;
            let rows = query.query_map(
                params![format!("{app}/{pod}/"), format!("{app}/{pod}0")],
                |row| Ok((db::alloc_from_row(row)?, row.get(11)?, row.get(12)?)),
            )?;
            let mut allocations = Vec::new();
            for row in rows {
                let (raw, reachable, cell) = row?;
                allocations.push(PodAllocation {
                    allocation: db::to_alloc(raw)?,
                    reachable,
                    cell,
                });
            }
            Ok((spec, stopped, allocations))
        })
    }

    pub fn resource(
        &self,
        kind: Kind,
        app: Option<&str>,
        name: &str,
    ) -> Result<Option<ResourceRow>> {
        self.read(|c| db::get_resource(c, kind, app.unwrap_or(""), name))
    }

    /// Observe an action's target and cursor in the same committed snapshot. Zero means
    /// the named app or pod was missing at admission.
    pub(crate) fn observe_workload(&self, app: &str, pod: Option<&str>) -> Result<LogIndex> {
        self.read(|c| {
            let (kind, scope, name) = match pod {
                Some(pod) => (Kind::Pod, app, pod),
                None => (Kind::App, "", app),
            };
            if db::get_resource(c, kind, scope, name)?.is_none() {
                return Ok(0);
            }
            super::read_applied(c)
        })
    }

    /// (D) The `version` of a resource row, without reading its spec (versions are never
    /// reused, so a reader may keep a parsed spec per version).
    pub fn resource_version(
        &self,
        kind: Kind,
        app: Option<&str>,
        name: &str,
    ) -> Result<Option<u64>> {
        self.read(|c| {
            let v: Option<i64> = c
                .prepare_cached(
                    "SELECT version FROM resource WHERE kind = ?1 AND app = ?2 AND name = ?3",
                )?
                .query_row(
                    rusqlite::params![kind.as_str(), app.unwrap_or(""), name],
                    |r| r.get(0),
                )
                .optional()?;
            Ok(v.map(db::u))
        })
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

    /// The current blueprint, reassembled from the resource rows.
    pub fn blueprint(&self) -> Result<(u64, Blueprint)> {
        self.read(|c| Ok((db::current_revision(c)?, blueprint::assemble(c)?)))
    }

    /// Admission input from one read snapshot: every committed blueprint row's spec by
    /// `(kind, app, name)`, and the names of the secrets that are set.
    #[allow(clippy::type_complexity)]
    pub(crate) fn admission_rows(
        &self,
    ) -> Result<(
        BTreeMap<(Kind, String, String), serde_json::Value>,
        BTreeSet<String>,
    )> {
        self.read(|c| {
            let rows = blueprint::committed_map(c)?
                .into_iter()
                .map(|(k, row)| (k, row.spec))
                .collect();
            let mut st = c.prepare_cached("SELECT name FROM secret")?;
            let names = st
                .query_map([], |r| r.get::<_, String>(0))?
                .collect::<rusqlite::Result<BTreeSet<String>>>()?;
            Ok((rows, names))
        })
    }

    /// Every machine record (admission checks that need the whole membership).
    pub(crate) fn all_machines(&self) -> Result<Vec<MachineRecord>> {
        self.read(db::all_machines)
    }

    /// The machines that store volume `app/volume` (EDGE-024): its committed homes, and the
    /// machines holding an allocation of a pod of `app` that mounts it.
    pub(crate) fn volume_machines(&self, app: &str, volume: &str) -> Result<Vec<MachineRecord>> {
        self.read(|c| {
            let mut ids = BTreeSet::new();
            let mut st = c.prepare_cached(
                "SELECT DISTINCT machine FROM volume_home WHERE scope = ?1 AND volume = ?2",
            )?;
            for m in st.query_map(params![app, volume], |r| r.get::<_, String>(0))? {
                ids.insert(m?);
            }
            for row in db::list_kind_app(c, Kind::Pod, app)? {
                let pod: Pod = db::typed(&row)?;
                if pod.mounts.iter().any(|m| m.volume == volume) {
                    for a in db::allocs_with_prefix(c, &format!("{app}/{}/", row.name))? {
                        ids.insert(a.machine.to_string());
                    }
                }
            }
            let mut out = Vec::new();
            for id in ids {
                if let Some(m) = db::get_machine(c, id.parse()?)? {
                    out.push(m);
                }
            }
            Ok(out)
        })
    }

    /// The current blueprint and one historical revision from the same read snapshot.
    pub(crate) fn blueprints_for_diff(&self, target: u64) -> Result<(u64, Blueprint, Blueprint)> {
        self.read(|c| {
            let historical = blueprint::revision_blueprint(c, target)?
                .ok_or_else(|| Error::not_found(format!("revision {target} not found")))?;
            Ok((
                db::current_revision(c)?,
                blueprint::assemble(c)?,
                historical,
            ))
        })
    }

    pub fn revisions(&self, page: &PageRequest) -> Result<Page<RevisionRow>> {
        let limit = db::limit(page);
        let after = db::after(page)?;
        let after: i64 = if after.is_empty() {
            0
        } else {
            after
                .parse()
                .map_err(|_| Error::invalid("bad page_token"))?
        };
        self.read(|c| {
            let mut st = c.prepare_cached(
                "SELECT id, blueprint, created_at FROM revision WHERE id > ?1 ORDER BY id LIMIT ?2",
            )?;
            let rows = st.query_map(params![after, i64::from(limit + 1)], |r| {
                Ok((
                    r.get::<_, i64>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, i64>(2)?,
                ))
            })?;
            let mut items = Vec::new();
            for r in rows {
                items.push(to_revision(r?)?);
            }
            Ok(db::page(items, limit, |r| rev_key(r.id)))
        })
    }

    pub fn revision(&self, id: u64) -> Result<Option<RevisionRow>> {
        self.read(|c| {
            let raw = c
                .query_row(
                    "SELECT id, blueprint, created_at FROM revision WHERE id = ?1",
                    [db::i(id)],
                    |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
                )
                .optional()?;
            raw.map(to_revision).transpose()
        })
    }

    // ── P2: v2 app declarations (`state/deploy.rs`) ──

    /// `state_meta.cluster_revision` (v2.md §10.3).
    pub fn cluster_revision(&self) -> Result<u64> {
        self.read(super::deploy::cluster_revision)
    }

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

    /// History of one app, newest first; `None` when the app does not exist (v2.md §10.3:
    /// the rows outlive the app, so a re-created app sees its earlier history again).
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

    /// (P5b) The stored declaration of a connection, webhook or other `decl` kind.
    pub fn decl_declared(&self, kind: &str, id: &str) -> Result<Option<serde_json::Value>> {
        self.read(|c| super::decl_connection::declared(c, kind, id))
    }

    /// (P5b) Connections in ID order; with `app`, only those whose source or target it is.
    pub fn connection_decls(
        &self,
        page: &PageRequest,
        app: Option<&str>,
    ) -> Result<Page<(String, serde_json::Value)>> {
        let limit = db::limit(page);
        let after = db::after(page)?;
        self.read(|c| {
            let items = super::decl_connection::list(c, &after, app, limit + 1)?;
            Ok(db::page(items, limit, |(id, _)| id.clone()))
        })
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
    ) -> Result<Option<Page<crate::v2::wire::Delivery>>> {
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
            if super::decl_connection::declared(c, "webhook", webhook)?.is_none() {
                return Ok(None);
            }
            let items = super::webhook::deliveries(c, webhook, before, limit + 1)?;
            Ok(Some(db::page(items, limit, |d| d.event_id.to_string())))
        })
    }

    /// `GET /v2/deployments/{id}` from one read transaction; `None` for an unknown ID or a
    /// row older than the retention (v2.md §10.1).
    pub fn deployment_status(
        &self,
        id: &str,
        now: Millis,
    ) -> Result<Option<crate::v2::wire::DeploymentStatus>> {
        let Some(seq) = super::deploy::parse_deployment_id(id) else {
            return Ok(None);
        };
        let not_before = now.saturating_sub(super::deploy::DEPLOYMENT_RETENTION_MS);
        self.read(|c| {
            let Some(mut status) = super::deploy::deployment_status(c, seq, not_before, now)?
            else {
                return Ok(None);
            };
            // A pending app's entry says why, as `apps.status` does (v2.md §9 `AppStatus`
            // counts): the reason of its first pod with no machine. One dry scheduling pass
            // over this same read, only when some entry has a pod waiting for a machine.
            let mut snapshot = None;
            for app in &mut status.apps {
                if app.state != crate::v2::wire::DeploymentState::Pending
                    || app.message.is_some()
                    || app.pending_pods == 0
                {
                    continue;
                }
                let snap = match &snapshot {
                    Some(s) => s,
                    None => snapshot.insert(Self::snapshot_from(c)?),
                };
                let unplaced =
                    crate::scheduler::unplaced(snap, &app.app_id, super::deploy::MAIN_POD);
                if let Some(first) = unplaced.into_iter().next() {
                    app.message = Some(pending_reason(&first));
                }
            }
            // v2.md §10.2: the `message` of a `pending` or `rolling_out` deployment names its
            // first app entry in the deciding state and that entry's reason (`"<app_id>:
            // <reason>"` in a batch, the reason alone for one app), as the deciding state of
            // every other combined state does. A batch that is `rolling_out` because some apps
            // are `ready` and none is `rolling_out` names its first app that is not `ready`
            // (the one it waits for).
            use crate::v2::wire::DeploymentState as S;
            let batch = status.apps.len() > 1;
            let named = |a: &crate::v2::wire::AppStatus| match (&a.message, batch) {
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
            Ok(Some(status))
        })
    }

    /// (P3) What the reconciler and the rollout task read beside the snapshot.
    pub fn rollout_inputs(&self) -> Result<super::rollout::RolloutInputs> {
        self.read(super::rollout::inputs)
    }

    /// (P3) `apps.status`; `None` when the app is not declared.
    pub fn app_status(&self, app: &str) -> Result<Option<crate::v2::wire::AppStatus>> {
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

    pub fn token(&self, id: &TokenId) -> Result<Option<TokenRow>> {
        self.read(|c| db::get_token(c, id))
    }

    pub(crate) fn token_with_role(&self, id: &TokenId) -> Result<Option<(TokenRow, Option<Role>)>> {
        self.read(|c| {
            let Some(token) = db::get_token(c, id)? else {
                return Ok(None);
            };
            let mut role = None;
            if db::scoped_roles_active(c)?
                && let Some(row) = db::get_resource(c, Kind::Role, "", &token.role)?
                && let Some(epoch) = db::scoped_role_epoch(c, &token.role, row.version)?
                && db::meta_get(c, &db::role_token_key(id))? == epoch
            {
                role = serde_json::from_value(row.spec).ok();
            }
            Ok(Some((token, role)))
        })
    }

    pub fn tokens(&self, page: &PageRequest) -> Result<Page<TokenRow>> {
        let limit = db::limit(page);
        let after = db::after(page)?;
        self.read(|c| {
            let mut st = c.prepare_cached(
                "SELECT id, hash, role, expires_at, uses_left FROM token WHERE id > ?1
                 ORDER BY id LIMIT ?2",
            )?;
            let rows = st.query_map(params![after, i64::from(limit + 1)], db::token_from_row)?;
            let items = rows.collect::<rusqlite::Result<Vec<_>>>()?;
            Ok(db::page(items, limit, |t| t.id.0.clone()))
        })
    }

    pub fn secret(&self, name: &str) -> Result<Option<SecretRow>> {
        self.read(|c| db::get_secret(c, name))
    }

    /// The registry and the ciphertext referenced by that same committed spec.
    pub(crate) fn registry_for_test(&self, name: &str) -> Result<(Registry, Option<Vec<u8>>)> {
        self.read(|c| {
            let (registry, _) = db::get_typed::<Registry>(c, Kind::Registry, "", name)?
                .ok_or_else(|| Error::not_found(format!("registry {name:?}")))?;
            let secret = match &registry.auth {
                Some(auth) => Some(
                    db::get_secret(c, &auth.password.secret)?
                        .ok_or_else(|| Error::not_found("registry password secret is missing"))?
                        .ciphertext,
                ),
                None => None,
            };
            Ok((registry, secret))
        })
    }

    /// Names and versions only.
    pub fn secrets(&self, page: &PageRequest) -> Result<Page<(String, u64)>> {
        let limit = db::limit(page);
        let after = db::after(page)?;
        self.read(|c| {
            let mut st = c.prepare_cached(
                "SELECT name, version FROM secret WHERE name > ?1 ORDER BY name LIMIT ?2",
            )?;
            let rows = st.query_map(params![after, i64::from(limit + 1)], |r| {
                Ok((r.get::<_, String>(0)?, db::u(r.get::<_, i64>(1)?)))
            })?;
            let items = rows.collect::<rusqlite::Result<Vec<_>>>()?;
            Ok(db::page(items, limit, |s| s.0.clone()))
        })
    }

    // ───────────── (1.1.0, P5) secrets and registry logins ─────────────

    /// `SecretInfo` of user secrets by name (registry passwords are not listed). Metadata
    /// only; `updated_at` is 0 for a secret no 1.1.0 write has touched.
    pub fn secret_infos(&self, page: &PageRequest) -> Result<Page<SecretInfoRow>> {
        let limit = db::limit(page);
        let after = db::after(page)?;
        self.read(|c| {
            let mut st = c.prepare_cached(
                "SELECT s.name, s.version, COALESCE(m.updated_at, 0) FROM secret s
                 LEFT JOIN secret_meta m ON m.name = s.name
                 WHERE s.name > ?1 AND substr(s.name, 1, ?2) != ?3
                 ORDER BY s.name LIMIT ?4",
            )?;
            let prefix = super::secrets::REGISTRY_SECRET_PREFIX;
            let rows = st.query_map(
                params![after, prefix.len() as i64, prefix, i64::from(limit + 1)],
                secret_info_row,
            )?;
            let items = rows.collect::<rusqlite::Result<Vec<_>>>()?;
            Ok(db::page(items, limit, |s| s.name.clone()))
        })
    }

    /// `SecretInfo` of one user secret.
    pub fn secret_info(&self, name: &str) -> Result<Option<SecretInfoRow>> {
        if super::secrets::registry_host_of(name).is_some() {
            return Ok(None);
        }
        self.read(|c| {
            Ok(c.prepare_cached(
                "SELECT s.name, s.version, COALESCE(m.updated_at, 0) FROM secret s
                 LEFT JOIN secret_meta m ON m.name = s.name WHERE s.name = ?1",
            )?
            .query_row([name], secret_info_row)
            .optional()?)
        })
    }

    /// Every registry login (one per host, the first row in storage order for a host that
    /// 1.0.0 declared twice), by host.
    pub fn registry_logins(&self) -> Result<Vec<RegistryLoginRecord>> {
        self.read(|c| {
            let mut out: BTreeMap<String, RegistryLoginRecord> = BTreeMap::new();
            for row in db::list_kind(c, Kind::Registry)? {
                let Ok(r) = db::typed::<Registry>(&row) else {
                    continue;
                };
                let host = super::secrets::registry_row_host(&r);
                if out.contains_key(&host) {
                    continue;
                }
                let Some(auth) = r.auth else { continue };
                let updated_at = super::secrets::meta(c, &auth.password.secret)?
                    .map(|m| m.updated_at)
                    .unwrap_or(0);
                let ciphertext = db::get_secret(c, &auth.password.secret)?.map(|s| s.ciphertext);
                out.insert(
                    host.clone(),
                    RegistryLoginRecord {
                        host,
                        url: r.url,
                        username: auth.username,
                        updated_at,
                        ciphertext,
                    },
                );
            }
            Ok(out.into_values().collect())
        })
    }

    /// The login for `host` (normalized), if any.
    pub fn registry_login(&self, host: &str) -> Result<Option<RegistryLoginRecord>> {
        Ok(self.registry_logins()?.into_iter().find(|l| l.host == host))
    }

    /// The registry login an image pull or tag resolution of `image` uses (v2 registries:
    /// "the login whose host matches the image reference's registry host"; Docker Hub images
    /// match `docker.io`), with the password opened with the data key. `None`: anonymous.
    /// The same row the machine pull path pins (`secrets::pin_assignment`) and the leader's
    /// `scheduler::digest::RuntimeResolver::auth_for` pick.
    pub fn registry_auth_for_image(
        &self,
        image: &str,
        key: &crate::auth::DataKey,
    ) -> Result<Option<RegistryAuth>> {
        let found = self.read(|c| {
            for row in db::list_kind(c, Kind::Registry)? {
                let Ok(r) = db::typed::<Registry>(&row) else {
                    continue;
                };
                if !crate::scheduler::digest::image_uses_registry(image, &r.url) {
                    continue;
                }
                let Some(auth) = r.auth.clone() else {
                    return Ok(None);
                };
                let secret = db::get_secret(c, &auth.password.secret)?.ok_or_else(|| {
                    Error::unavailable(format!(
                        "the password of the registry login for {:?} is missing",
                        super::secrets::registry_row_host(&r)
                    ))
                })?;
                return Ok(Some((auth.username, secret.ciphertext)));
            }
            Ok(None)
        })?;
        let Some((username, ciphertext)) = found else {
            return Ok(None);
        };
        let password = String::from_utf8(key.open(&ciphertext)?)
            .map_err(|_| Error::invalid("registry password is not UTF-8"))?;
        Ok(Some(RegistryAuth {
            server: crate::scheduler::digest::image_host(image).to_string(),
            username,
            password,
        }))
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
            let rows = st.query_map(rusqlite::params_from_iter(p.iter()), |r| {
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

    pub fn webhook_cursors(&self) -> Result<BTreeMap<String, u64>> {
        self.read(|c| {
            let mut st = c.prepare_cached("SELECT webhook, seq FROM webhook_cursor")?;
            let rows = st.query_map([], |r| Ok((r.get::<_, String>(0)?, db::u(r.get(1)?))))?;
            Ok(rows.collect::<rusqlite::Result<BTreeMap<_, _>>>()?)
        })
    }

    /// One row per run for the SDK collection. A retry changes the row's
    /// attempt without changing its position in the walk.
    pub(crate) fn latest_job_runs(
        &self,
        app: &str,
        page: &PageRequest,
    ) -> Result<Page<super::LatestJobRun>> {
        let limit = db::limit(page);
        let after = db::after(page)?;
        self.read(|c| {
            let mut st = c.prepare_cached(
                "SELECT r.id, r.job, j.attempt, CASE WHEN r.done = 0 AND j.state = 'cancelled' THEN 'pending' ELSE j.state END
                 FROM run r JOIN job_run j ON j.id = r.id
                   AND j.attempt = (SELECT MAX(attempt) FROM job_run WHERE id = r.id)
                 WHERE r.app = ?1 AND r.id > ?2
                 ORDER BY r.id LIMIT ?3",
            )?;
            let rows = st.query_map(params![app, after, i64::from(limit + 1)], |r| {
                Ok(super::LatestJobRun {
                    run: JobRunRow {
                        id: JobRunId(r.get(0)?),
                        attempt: u32::try_from(r.get::<_, i64>(2)?).unwrap_or(0),
                        state: jobs::state_parse(&r.get::<_, String>(3)?),
                    },
                    job: r.get(1)?,
                })
            })?;
            let items = rows.collect::<rusqlite::Result<Vec<_>>>()?;
            Ok(db::page(items, limit, |j| j.run.id.0.clone()))
        })
    }

    pub fn job_runs(
        &self,
        app: &str,
        job: Option<&str>,
        page: &PageRequest,
    ) -> Result<Page<JobRunRow>> {
        let limit = db::limit(page);
        let after = db::after(page)?;
        self.read(|c| {
            let mut st = c.prepare_cached(
                "SELECT j.id, j.attempt, j.state FROM job_run j JOIN run r ON r.id = j.id
                 WHERE r.app = ?1 AND (?2 IS NULL OR r.job = ?2)
                 AND (j.id || '/' || printf('%010d', j.attempt)) > ?3
                 ORDER BY j.id, j.attempt LIMIT ?4",
            )?;
            let rows = st.query_map(params![app, job, after, i64::from(limit + 1)], |r| {
                Ok(JobRunRow {
                    id: JobRunId(r.get(0)?),
                    attempt: u32::try_from(r.get::<_, i64>(1)?).unwrap_or(0),
                    state: jobs::state_parse(&r.get::<_, String>(2)?),
                })
            })?;
            let items = rows.collect::<rusqlite::Result<Vec<_>>>()?;
            Ok(db::page(items, limit, |j| {
                format!("{}/{:010}", j.id.0, j.attempt)
            }))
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

    /// The machine an attempt of a run was placed on: `None` when the attempt does not
    /// exist, `Some(None)` while it is not placed.
    pub fn job_attempt_machine(
        &self,
        run: &str,
        attempt: u32,
    ) -> Result<Option<Option<MachineId>>> {
        self.read(|c| {
            let m: Option<Option<String>> = c
                .query_row(
                    "SELECT machine FROM job_attempt WHERE id = ?1 AND attempt = ?2",
                    params![run, attempt],
                    |r| r.get(0),
                )
                .optional()?;
            m.map(|m| m.map(|s| s.parse::<MachineId>()).transpose())
                .transpose()
        })
    }

    /// A cron's recorded occurrences, oldest first (page key: `scheduled_at`).
    pub fn cron_occurrences(
        &self,
        cron: &str,
        page: &PageRequest,
    ) -> Result<Page<(Millis, Option<JobRunId>)>> {
        let limit = db::limit(page);
        let after = db::after(page)?;
        let after: i64 = if after.is_empty() {
            i64::MIN
        } else {
            after
                .parse()
                .map_err(|_| Error::invalid("bad page_token"))?
        };
        self.read(|c| {
            let mut st = c.prepare_cached(
                "SELECT scheduled_at, job_run FROM cron_occurrence WHERE cron = ?1
                 AND scheduled_at > ?2 ORDER BY scheduled_at LIMIT ?3",
            )?;
            let rows = st.query_map(params![cron, after, i64::from(limit + 1)], |r| {
                Ok((
                    r.get::<_, i64>(0)?,
                    r.get::<_, Option<String>>(1)?.map(JobRunId),
                ))
            })?;
            let items = rows.collect::<rusqlite::Result<Vec<_>>>()?;
            Ok(db::page(items, limit, |o| o.0.to_string()))
        })
    }

    /// A cron's history: its recorded occurrences (keyed by `scheduled_at`) merged with its
    /// manual runs (keyed by `created_at`, then run id), oldest first. Items are
    /// `(time, run, manual)`; the page key is `time` for an occurrence and `time:run` for a
    /// manual run, so a bare-integer token from an older daemon still resumes correctly.
    pub fn cron_history(
        &self,
        cron: &str,
        page: &PageRequest,
    ) -> Result<Page<(Millis, Option<JobRunId>, bool)>> {
        let limit = db::limit(page);
        let after = db::after(page)?;
        let (after, after_run): (i64, String) = if after.is_empty() {
            (i64::MIN, String::new())
        } else {
            let (at, run) = after.split_once(':').unwrap_or((after.as_str(), ""));
            (
                at.parse().map_err(|_| Error::invalid("bad page_token"))?,
                run.to_owned(),
            )
        };
        let app = cron.split_once('/').map(|(app, _)| app).unwrap_or("");
        let prefix = super::jobs::manual_run_prefix(cron);
        // Every manual run id is `prefix` + hex, so it sorts strictly below `prefix` + "~".
        let upper = format!("{prefix}~");
        self.read(|c| {
            let mut st = c.prepare_cached(
                "SELECT scheduled_at, job_run FROM cron_occurrence WHERE cron = ?1
                 AND scheduled_at > ?2 ORDER BY scheduled_at LIMIT ?3",
            )?;
            let rows = st.query_map(params![cron, after, i64::from(limit + 1)], |r| {
                Ok((
                    r.get::<_, i64>(0)?,
                    r.get::<_, Option<String>>(1)?.map(JobRunId),
                    false,
                ))
            })?;
            let mut items = rows.collect::<rusqlite::Result<Vec<_>>>()?;
            let mut st = c.prepare_cached(
                "SELECT created_at, id FROM run WHERE id > ?1 AND id < ?2 AND app = ?3
                 AND (created_at > ?4 OR (created_at = ?4 AND id > ?5))
                 ORDER BY created_at, id LIMIT ?6",
            )?;
            let rows = st.query_map(
                params![prefix, upper, app, after, after_run, i64::from(limit + 1)],
                |r| {
                    Ok((
                        r.get::<_, i64>(0)?,
                        Some(JobRunId(r.get::<_, String>(1)?)),
                        true,
                    ))
                },
            )?;
            items.extend(rows.collect::<rusqlite::Result<Vec<_>>>()?);
            // An occurrence sorts before a manual run created at the same millisecond.
            items.sort_by(|a, b| {
                let key = |o: &(Millis, Option<JobRunId>, bool)| {
                    (
                        o.0,
                        o.2,
                        o.1.as_ref().map(|r| r.0.clone()).unwrap_or_default(),
                    )
                };
                key(a).cmp(&key(b))
            });
            items.truncate(limit as usize + 1);
            Ok(db::page(items, limit, |o| match (&o.1, o.2) {
                (Some(run), true) => format!("{}:{}", o.0, run.0),
                _ => o.0.to_string(),
            }))
        })
    }

    // A: extend here

    /// Dead letters of one cluster webhook, oldest first (page key: seq).
    pub fn dead_letters(&self, webhook: &str, page: &PageRequest) -> Result<Page<DeadLetterRow>> {
        let limit = db::limit(page);
        let after = db::after(page)?;
        let after: i64 = if after.is_empty() {
            0
        } else {
            after
                .parse()
                .map_err(|_| Error::invalid("bad page_token"))?
        };
        self.read(|c| {
            let mut st = c.prepare_cached(
                "SELECT webhook, seq, attempts, error, at FROM webhook_dead_letter
                 WHERE webhook = ?1 AND seq > ?2 ORDER BY seq LIMIT ?3",
            )?;
            let rows = st.query_map(params![webhook, after, i64::from(limit + 1)], |r| {
                Ok(DeadLetterRow {
                    webhook: r.get(0)?,
                    seq: db::u(r.get(1)?),
                    attempts: u32::try_from(r.get::<_, i64>(2)?).unwrap_or(0),
                    error: r.get(3)?,
                    at: r.get(4)?,
                })
            })?;
            let items = rows.collect::<rusqlite::Result<Vec<_>>>()?;
            Ok(db::page(items, limit, |d| d.seq.to_string()))
        })
    }

    /// The secret versions a pod generation fixes (rule "Secrets"): name -> version.
    pub fn pinned_secrets(
        &self,
        app: &str,
        pod: &str,
        generation: u64,
    ) -> Result<BTreeMap<String, u64>> {
        self.read(|c| {
            let mut st = c.prepare_cached(
                "SELECT secret, version FROM pinned_secret WHERE app = ?1 AND pod = ?2
                 AND generation = ?3",
            )?;
            let rows = st.query_map(params![app, pod, db::i(generation)], |r| {
                Ok((r.get::<_, String>(0)?, db::u(r.get(1)?)))
            })?;
            Ok(rows.collect::<rusqlite::Result<BTreeMap<_, _>>>()?)
        })
    }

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

    /// Runs with a stop intent (cron `replace`) that are not done yet: the job pass cancels
    /// them and records the attempt `Cancelled`.
    pub fn runs_to_stop(&self) -> Result<Vec<JobRunId>> {
        self.read(job_stop_ids)
    }

    /// The oldest kept event seq bound: every event below it was trimmed.
    pub fn event_floor(&self) -> Result<u64> {
        self.read(|c| Ok(db::u(db::meta_get(c, "event_floor")?)))
    }

    /// A value the Raft state machine stored with [`super::StateStore::apply_raft_entry`].
    pub fn raft_meta(&self, key: &str) -> Result<Option<Vec<u8>>> {
        self.read(|c| {
            Ok(
                c.query_row("SELECT value FROM raft_meta WHERE key = ?1", [key], |r| {
                    r.get(0)
                })
                .optional()?,
            )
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

    pub fn capacity_requests(&self, page: &PageRequest) -> Result<Page<CapacityRequestRow>> {
        let limit = db::limit(page);
        let after = db::after(page)?;
        self.read(|c| {
            let mut st = c.prepare_cached(&format!(
                "SELECT {} FROM capacity_request WHERE id > ?1 ORDER BY id LIMIT ?2",
                capacity::ROW_COLS
            ))?;
            let rows = st.query_map(params![after, i64::from(limit + 1)], capacity::row)?;
            let items = rows.collect::<rusqlite::Result<Vec<_>>>()?;
            Ok(db::page(items, limit, |r| r.id.clone()))
        })
    }
}

fn to_revision(raw: (i64, String, i64)) -> Result<RevisionRow> {
    Ok(RevisionRow {
        id: db::u(raw.0),
        blueprint: serde_json::from_str(&raw.1)
            .map_err(|e| Error::internal(format!("bad stored revision: {e}")))?,
        created_at: raw.2,
    })
}

fn cron_row(c: &Connection, cron: &str) -> Result<CronRow> {
    let (paused, cursor) = c
        .query_row(
            "SELECT paused, MAX(cursor, COALESCE((SELECT value FROM state_meta WHERE key='upgrade_ms'),0))
               FROM cron_state WHERE cron = ?1",
            [cron],
            |r| Ok((r.get::<_, i64>(0)? != 0, r.get::<_, i64>(1)?)),
        )
        .optional()?
        .unwrap_or((false, 0));
    let last = c
        .query_row(
            "SELECT scheduled_at, job_run FROM cron_occurrence WHERE cron = ?1
             ORDER BY scheduled_at DESC LIMIT 1",
            [cron],
            |r| {
                Ok((
                    r.get::<_, i64>(0)?,
                    r.get::<_, Option<String>>(1)?.map(JobRunId),
                ))
            },
        )
        .optional()?;
    Ok(CronRow {
        cron: cron.to_string(),
        paused,
        cursor,
        last_occurrence: last,
    })
}

fn job_stop_ids(c: &Connection) -> Result<Vec<JobRunId>> {
    let mut st = c.prepare_cached("SELECT id FROM run WHERE stop = 1 AND done = 0 ORDER BY id")?;
    let rows = st.query_map([], |r| Ok(JobRunId(r.get(0)?)))?;
    Ok(rows.collect::<rusqlite::Result<Vec<_>>>()?)
}

fn active_runs(c: &Connection) -> Result<Vec<ActiveRun>> {
    let mut st = c.prepare_cached(
        "SELECT r.id, r.app, r.job, r.cron, r.scheduled_at, j.attempt, j.state, a.machine, a.started_at,
                (SELECT COUNT(*) FROM job_run p WHERE p.id = r.id AND p.attempt < j.attempt
                   AND p.state = 'cancelled'),
                r.spec
         FROM run r
         LEFT JOIN job_run j ON j.id = r.id
              AND j.attempt = (SELECT MAX(attempt) FROM job_run WHERE id = r.id)
         LEFT JOIN job_attempt a ON a.id = j.id AND a.attempt = j.attempt
         WHERE r.done = 0 ORDER BY r.id",
    )?;
    let rows = st.query_map([], |r| {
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
    /// `GET /v2/crons`: the stored declarations in ID order.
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
    pub(crate) fn cron_run(&self, id: &str) -> Result<Option<crate::v2::wire::CronRun>> {
        self.read(|c| super::decl_cron::get_run(c, id))
    }

    /// `GET /v2/runs`: newest first, optionally of one cron and in one state.
    pub(crate) fn cron_runs(
        &self,
        cron_id: Option<&str>,
        state: Option<&str>,
        page: &PageRequest,
    ) -> Result<Page<crate::v2::wire::CronRun>> {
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

/// The architectures of one `app_decl.resolved_images` document, keyed by both the image
/// string as declared and its pinned reference: `{"<image>": {"ref": "...", "platforms":
/// ["linux/amd64", ...]}}` (the deploy package's form; an empty list means any). A plain
/// string value (a pin without platforms) also means any.
fn platforms_from(raw: &str) -> BTreeMap<String, Vec<String>> {
    let mut out = BTreeMap::new();
    let Ok(serde_json::Value::Object(map)) = serde_json::from_str::<serde_json::Value>(raw) else {
        return out;
    };
    for (image, pin) in map {
        let (reference, platforms) = match &pin {
            serde_json::Value::String(r) => (Some(r.clone()), Vec::new()),
            serde_json::Value::Object(o) => (
                o.get("ref").and_then(|r| r.as_str()).map(str::to_string),
                o.get("platforms")
                    .and_then(|p| p.as_array())
                    .map(|a| {
                        let mut v: Vec<String> = a
                            .iter()
                            .filter_map(|x| x.as_str())
                            .map(crate::machine::facts::platform_architecture)
                            .collect();
                        v.sort();
                        v.dedup();
                        v
                    })
                    .unwrap_or_default(),
            ),
            _ => (None, Vec::new()),
        };
        if let Some(r) = reference {
            out.insert(r, platforms.clone());
        }
        out.insert(image, platforms);
    }
    out
}

/// The image architectures of `app` (the one accessor of `app_decl.resolved_images` for
/// the architecture rule): image (declared or pinned) -> architectures, `[]` for any.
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
    Ok(raw.as_deref().map(platforms_from).unwrap_or_default())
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
        let p = platforms_from(&raw);
        if !p.is_empty() {
            out.insert(app, p);
        }
    }
    Ok(out)
}

impl StateReader {
    /// Image architectures of `app` (see [`image_platforms_of`]).
    pub fn image_platforms(&self, app: &str) -> Result<BTreeMap<String, Vec<String>>> {
        self.read(|c| image_platforms_of(c, app))
    }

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
            let r = super::machines::machine_resources(c, &m)?;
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
                let r = super::machines::resources_with_pool(c, &m, controller, &handlers)?;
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

    // ── P7: volumes (`state/volumes_v2.rs`) ──

    /// The leader's volume task input: `None` when no app declares an externally provisioned
    /// volume and none is left (nothing to decide), else the snapshot and every `volume_v2`
    /// row from one transaction.
    pub fn volume_inputs(
        &self,
    ) -> Result<Option<(ClusterSnapshot, Vec<super::volumes_v2::VolumeRow>)>> {
        self.read(|c| {
            if !super::volumes_v2::any_provisioned(c)? {
                return Ok(None);
            }
            Ok(Some((
                Self::snapshot_from(c)?,
                super::volumes_v2::all_rows(c)?,
            )))
        })
    }

    /// `GET /v2/volumes`: declared volumes (and retained ones), by app then name.
    pub fn volume_entries(&self, app: Option<&str>) -> Result<Vec<crate::v2::wire::VolumeEntry>> {
        self.read(|c| super::volumes_v2::entries(c, app))
    }

    /// `GET /v2/apps/{app}/volumes/{name}/status`; `None` when no such volume.
    pub fn volume_status(
        &self,
        app: &str,
        name: &str,
    ) -> Result<Option<Vec<crate::v2::wire::VolumeStatus>>> {
        self.read(|c| super::volumes_v2::status(c, app, name))
    }

    /// View section `volumes_v2` of `machine`.
    pub fn volume_view(&self, machine: MachineId) -> Result<Vec<ViewVolume>> {
        self.read(|c| super::volumes_v2::view_section(c, machine))
    }

    // ── P10: usage and costs (`state/usage.rs`)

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

    /// Whether a `RecordUsage` without reports has work (volumes, removed machines).
    pub fn usage_leader_work(&self) -> Result<bool> {
        self.read(super::usage::leader_work)
    }

    /// The oldest day with usage rows.
    pub fn usage_oldest_day(&self) -> Result<Option<String>> {
        self.read(super::usage::oldest_day)
    }

    /// Usage retention in days: the cluster setting, else `default` (node configuration).
    pub fn usage_retention_days(&self, default: u32) -> Result<u32> {
        self.read(|c| {
            Ok(
                super::cluster_config::get(c, super::cluster_config::USAGE_RETENTION_DAYS)?
                    .and_then(|v| v.as_u64())
                    .and_then(|v| u32::try_from(v).ok())
                    .unwrap_or(default),
            )
        })
    }

    /// The view's usage section: attribution of each listed pod (`state::usage::attribution`).
    pub fn usage_attribution(
        &self,
        pods: &[(InstanceId, u64, LogIndex)],
    ) -> Result<serde_json::Value> {
        self.read(|c| super::usage::attribution(c, pods))
    }

    /// `usage.query` / `usage.costs` rows (`prices` prices them).
    pub fn usage_query(
        &self,
        q: &crate::usage::UsageQuery,
        prices: Option<&crate::usage::Prices>,
    ) -> Result<Vec<crate::usage::Grouped>> {
        self.read(|c| super::usage::query(c, q, prices))
    }

    /// The deployed price sheet (normalized declaration).
    pub fn price_sheet(&self) -> Result<Option<serde_json::Value>> {
        self.read(super::usage::price_sheet)
    }

    /// Totals of a cron run over its attempts, and whether every attempt was metered to its end.
    pub fn usage_run(&self, run: &str) -> Result<Option<(UsageRow, bool)>> {
        self.read(|c| super::usage::run_totals(c, run))
    }
}

/// `"pod <pending pod id>: <reason>"`, the message `apps.status` gives a pending app (the same
/// pod id `apps.pods` lists: `<app>:<slot>:pending`, `api/v2/apps_read.rs`).
fn pending_reason(u: &crate::scheduler::Unplaced) -> String {
    let i = &u.instance;
    let id = if i.pod == super::deploy::MAIN_POD {
        format!("{}:{}:pending", i.app, i.ordinal)
    } else {
        format!("{}:{}-{}:pending", i.app, i.pod, i.ordinal)
    };
    format!("pod {id}: {}", u.reason)
}
