//! (1.2.12) Rollouts with steps (plans/1.2.12/gradual-rollouts.md): a new version gets a few
//! visitors first and then more, while the version before stays beside it with all its pods.
//!
//! It is the trial of 1.2.6 ([`super::trial`]) made longer. The `rollout_step` row beside a
//! `rollout_trial` row says which share of the visitors has the new version, since when, and what
//! the app declared. The leader moves it on by its clock (`reconciler::rollout::TrialTask`), an
//! owner by `:promote`, and apply decides on both from committed rows alone. At 100 percent the
//! trial judges once more; then the version before is kept for a while, and goes.
//!
//! Each version has slots of its own while that lasts, and after a rollout failed: a pod of the
//! version before that is lost, drained or added by scaling is placed again with what that version
//! ran ([`Template`]), not with the newest declaration. [`Versions`] says it for one pod.
//!
//! `withdrawn_revision` has the revisions that `:rollback` without a revision passes over: they
//! failed, were rolled back, or were replaced before they had passed.

use super::apply::Ctx;
use super::trial::{Trial, TrialKey};
use super::{ResourceRow, batch, db, deploy, disk_slots, rollout, trial};
use crate::contract::wire;
use crate::types::*;
use crate::{Error, Result};
use rusqlite::{Connection, OptionalExtension, params};
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};
use std::sync::Arc;

/// A `rollout_step` row.
#[derive(Clone, Debug, PartialEq)]
pub struct Step {
    /// The new version.
    pub generation: u64,
    /// The percentage of the visitors that gets it.
    pub share: u32,
    /// The entry that set the share.
    pub at: LogIndex,
    /// When all pods that the share needs were ready for the first time.
    pub since: Option<Millis>,
    /// Somebody set the share by hand: it stays until the next promote.
    pub held: bool,
    pub token: PreviewToken,
    /// The app's `rollout`, as declared last.
    pub policy: wire::Rollout,
    /// When its last 10 seconds were over: from then on the version before is only kept.
    pub passed: Option<Millis>,
    /// The version before goes, slot by slot or once it was kept, and none of its pods comes back.
    pub ending: bool,
    /// How often containers of both versions exited since the rollout began.
    pub exits_new: u32,
    pub exits_old: u32,
    /// How many of `exits_new` were containers that hung and were started again.
    pub hung: u32,
    /// What both versions were asked until it passed.
    pub requests: RolloutRequests,
}

impl Step {
    /// The share after this one, `None` at 100.
    pub fn next(&self) -> Option<u32> {
        let after = self.policy.steps.iter().find(|&&s| s > self.share);
        (self.share < 100).then(|| after.copied().unwrap_or(100))
    }

    /// When the clock moves it on, `None` while the pods are not ready or it waits for a promote.
    pub fn next_at(&self) -> Option<Millis> {
        if self.held || self.share == 100 {
            return None;
        }
        Some(self.since?.saturating_add(ms(self.policy.wait?)))
    }

    /// When the version before stops, once everybody has the new one.
    pub fn kept_until(&self) -> Option<Millis> {
        Some(self.passed?.saturating_add(ms(self.policy.keep)))
    }

    /// The pods of the new version that this step runs: what the next share needs, so that moving
    /// on is instant.
    pub fn pods(&self, replicas: u32) -> u32 {
        pods_for(self.next().unwrap_or(100), replicas)
    }

    /// The pods this share needs. Nobody waits for a share of 0, so that one is in effect once
    /// everything is there for the next.
    pub fn needed(&self, replicas: u32) -> u32 {
        match self.share {
            0 => self.pods(replicas),
            share => pods_for(share, replicas),
        }
    }
}

fn ms(d: u64) -> Millis {
    Millis::try_from(d).unwrap_or(Millis::MAX)
}

fn pods_for(share: u32, replicas: u32) -> u32 {
    let pods = (u64::from(replicas) * u64::from(share))
        .div_ceil(100)
        .max(1);
    u32::try_from(pods).unwrap_or(replicas).min(replicas)
}

/// What the pods of an older version run: a `generation_template` row.
#[derive(Clone, Debug, PartialEq)]
pub struct Template {
    pub generation: u64,
    pub pod: Pod,
    pub env: Env,
    /// Environment variable name -> secret name.
    pub secrets: BTreeMap<String, String>,
    /// The last revision that declared it.
    pub revision: u64,
    /// The names of the connections that it declared (`batch::grant_names`).
    pub grants: Vec<String>,
    /// Whether it served when another version replaced it.
    pub served: bool,
}

impl Template {
    /// As [`deploy::containers`] says it of a declaration.
    pub(super) fn containers(&self) -> Result<Value> {
        deploy::containers_of(&self.pod, &self.secrets)
    }

    /// Whether a variable or a file of its containers is the secret `name`.
    pub(super) fn reads(&self, name: &str) -> bool {
        let files = self.pod.files.values().filter_map(|v| match v {
            wire::EnvValue::Secret(file) => Some(&file.secret),
            wire::EnvValue::Plain(_) => None,
        });
        self.secrets.values().chain(files).any(|s| s == name)
    }

    /// Whether its image is pulled with the secret `name`.
    pub(super) fn pulls_with(&self, name: &str) -> bool {
        use wire::ImageCredentials as C;
        match &self.pod.image_credentials {
            Some(C::Login { password, .. }) => password.secret == name,
            Some(C::AwsIam { secret_key, .. }) => {
                secret_key.as_ref().is_some_and(|s| s.secret == name)
            }
            None => false,
        }
    }
}

/// What the version before is there for.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Stage {
    /// Until its pods are replaced, one by one.
    Replaced,
    /// For the visitors that do not have the new version yet.
    Steps,
    /// For a rollback: everybody has the new version.
    Kept,
    /// For everybody: the new version failed.
    Failed,
}

/// The two versions of a pod that has a new one beside the one before.
#[derive(Clone, Debug, PartialEq)]
pub struct Versions {
    pub trial: Trial,
    pub step: Option<Step>,
    /// What the version before runs. `None`: a daemon before 1.2.12 replaced it, so none of its
    /// pods can be placed again.
    pub before: Option<Arc<Template>>,
}

impl Versions {
    /// `current`: the generation that is wanted.
    pub fn stage(&self, current: u64) -> Stage {
        if self.trial.failed >= current && self.trial.reserve < current {
            return match self.before {
                Some(_) => Stage::Failed,
                None => Stage::Replaced,
            };
        }
        match &self.step {
            Some(s) if s.generation != current || s.ending => Stage::Replaced,
            Some(s) if s.passed.is_some() => Stage::Kept,
            Some(_) => Stage::Steps,
            None => Stage::Replaced,
        }
    }

    /// How many slots the wanted version has beside the `replicas` slots of the version before.
    /// `None`: they share theirs.
    pub fn new_pods(&self, current: u64, replicas: u32) -> Option<u32> {
        match (self.stage(current), &self.step) {
            (Stage::Failed, _) => Some(0),
            (Stage::Kept, _) => Some(replicas),
            (Stage::Steps, Some(step)) => Some(step.pods(replicas)),
            _ => None,
        }
    }

    /// What the ingress machines have to know of the rollout to the `replicas` pods of `current`
    /// while it has steps, whether or not a pod of it is ready.
    pub fn on_trial(&self, app: &str, pod: &str, current: u64, replicas: u32) -> Option<OnTrial> {
        let step = self.step.as_ref()?;
        if step.generation != current || step.passed.is_some() {
            return None;
        }
        Some(OnTrial {
            id: self.id(app, pod),
            wave: TrialWave {
                step: step.at,
                ..TrialWave::default()
            },
            of: replicas,
            failed: self.trial.exited.is_some(),
            in_place: false,
            steps: Some(Steps {
                share: step.share,
                at: step.at,
                user_header: step.policy.user_header.clone(),
                token: step.token.0.clone(),
            }),
        })
    }

    /// Names the rollout in the tables and reports of the ingress machines: the same from its
    /// first step to its end.
    pub fn id(&self, app: &str, pod: &str) -> String {
        trial_id(app, pod, &self.trial, self.step.is_some())
    }
}

impl super::ClusterSnapshot {
    /// The two versions of a pod, if it has them.
    pub fn versions_of(&self, app: &str, pod: &str) -> Option<&Versions> {
        let mut of = self
            .versions
            .range(|((a, p), _)| (a.as_str(), p.as_str()).cmp(&(app, pod)));
        of.next().map(|(_, v)| v)
    }

    /// [`mounts`], as far as the snapshot knows the version of `a`.
    pub fn mounts(&self, a: &AllocationRecord, volume: &str) -> Option<bool> {
        let (app, name) = (a.instance.app.as_str(), a.instance.pod.as_str());
        let of = |(_, pod, generation): &&(String, Pod, u64)| {
            pod.name == name && *generation == a.generation
        };
        let wanted = self.pods.range(|(x, ..)| x.as_str().cmp(app)).find(of);
        let pod = match wanted {
            Some((_, pod, _)) => pod,
            None => {
                let before = self
                    .versions_of(app, name)
                    .and_then(|v| v.before.as_deref());
                let mut slots = self.disk_slots_of(app, name).into_values();
                let is_its = |t: &&Template| t.generation == a.generation;
                let its = before.filter(is_its);
                let its = its.or_else(|| slots.find_map(|s| s.template.as_deref().filter(is_its)));
                &its?.pod
            }
        };
        Some(pod.mounts_volume(volume))
    }
}

/// See [`Versions::id`]. A restart during a step is still the same rollout, so its generation has
/// no part in the name.
pub fn trial_id(app: &str, pod: &str, trial: &Trial, steps: bool) -> String {
    if steps {
        format!("{app}/{pod}/{}", trial.started)
    } else {
        trial.id(app, pod)
    }
}

// ───────────────────────────── the format ─────────────────────────────

/// `state_meta`: the rows of this module exist (1), or a command or declaration that a daemon
/// before 1.2.12 cannot read was committed (2).
const FORMAT: &str = "rollout_format_1_2_12";
const FIRST: &str = "1.2.12";

/// Whether every controller writes these rows. Until then none does, or they would differ.
pub(super) fn known(c: &Connection) -> Result<bool> {
    if db::meta_get(c, FORMAT)? > 0 {
        return Ok(true);
    }
    let all = super::update::supports(c, FIRST)?;
    if all {
        db::meta_set(c, FORMAT, 1)?;
    }
    Ok(all)
}

/// A declaration with `rollout`, or `what` else needs every machine on 1.2.12.
pub(crate) fn require(c: &Connection, what: &str) -> Result<()> {
    if db::meta_get(c, FORMAT)? < 2 && !super::update::supports(c, FIRST)? {
        return Err(Error::conflict(format!(
            "{what} needs nca {FIRST} on every machine: try again once the update of the cluster \
             is over"
        )));
    }
    Ok(())
}

/// [`require`], and from this entry on no machine with an older daemon joins.
pub(super) fn commit_format(c: &Connection, what: &str) -> Result<()> {
    require(c, what)?;
    if db::meta_get(c, FORMAT)? < 2 {
        db::meta_set(c, FORMAT, 2)?;
    }
    Ok(())
}

/// A machine that joins or becomes a controller must read what is committed.
pub(super) fn check_reader(c: &Connection, info: &MachineInfo, controller: bool) -> Result<()> {
    let format = db::meta_get(c, FORMAT)?;
    if (format >= 2 || (format == 1 && controller))
        && !crate::update::release::compare(&info.daemon_version, FIRST).is_some_and(|o| o.is_ge())
    {
        return Err(Error::conflict(format!(
            "this cluster's rollouts require nca {FIRST} or later: install it on this machine first"
        )));
    }
    Ok(())
}

// ───────────────────────────── rows ─────────────────────────────

/// The versions of every pod that has two of them, or of the pod `one`.
pub(super) fn versions(
    c: &Connection,
    one: Option<(&str, &str)>,
) -> Result<Vec<(TrialKey, Versions)>> {
    let mut out = Vec::new();
    for (key, trial) in trial::trials(c, one)? {
        let v = beside(c, &key, trial)?;
        if v.step.is_some() || v.before.is_some() {
            out.push((key, v));
        }
    }
    Ok(out)
}

/// The versions of the pod `key` that has `trial`.
pub(super) fn beside(c: &Connection, key: &TrialKey, trial: Trial) -> Result<Versions> {
    Ok(Versions {
        step: load(c, &key.0, &key.1)?,
        before: template(c, &key.0, &key.1, trial.reserve)?.map(Arc::new),
        trial,
    })
}

pub(super) fn of(c: &Connection, app: &str, pod: &str) -> Result<Option<Versions>> {
    Ok(versions(c, Some((app, pod)))?.pop().map(|(_, v)| v))
}

pub(super) fn load(c: &Connection, app: &str, pod: &str) -> Result<Option<Step>> {
    let count = |n: i64| u32::try_from(n).unwrap_or(u32::MAX);
    let row = c
        .prepare_cached(
            "SELECT generation, share, at, since, held, token, policy, passed, ending, exits_new,
                    exits_old, requests, hung
             FROM rollout_step WHERE app = ?1 AND pod = ?2",
        )?
        .query_row([app, pod], |r| {
            Ok((
                r.get::<_, String>(6)?,
                r.get::<_, Option<String>>(11)?,
                Step {
                    generation: db::u(r.get(0)?),
                    share: count(r.get(1)?),
                    at: db::u(r.get(2)?),
                    since: r.get(3)?,
                    held: r.get(4)?,
                    token: PreviewToken(r.get(5)?),
                    policy: ended_policy(),
                    passed: r.get(7)?,
                    ending: r.get(8)?,
                    exits_new: count(r.get(9)?),
                    exits_old: count(r.get(10)?),
                    hung: count(r.get(12)?),
                    requests: RolloutRequests::default(),
                },
            ))
        })
        .optional()?;
    row.map(|(policy, requests, step)| {
        Ok(Step {
            policy: serde_json::from_str(&policy)?,
            requests: match requests {
                Some(requests) => serde_json::from_str(&requests)?,
                None => step.requests,
            },
            ..step
        })
    })
    .transpose()
}

/// The policy of a rollout whose app no longer declares one: it finishes as soon as it can.
fn ended_policy() -> wire::Rollout {
    wire::Rollout {
        steps: Vec::new(),
        wait: Some(0),
        keep: 0,
        user_header: None,
    }
}

/// What `generation` of a pod runs, if the row is there: the newest version has none.
pub(super) fn template(
    c: &Connection,
    app: &str,
    pod: &str,
    generation: u64,
) -> Result<Option<Template>> {
    let row: Option<(String, String, String, i64, String, bool)> = c
        .prepare_cached(
            "SELECT pod_spec, app_env, app_secrets, revision, grants, served
             FROM generation_template WHERE app = ?1 AND pod = ?2 AND generation = ?3",
        )?
        .query_row(params![app, pod, db::i(generation)], |r| {
            Ok((
                r.get(0)?,
                r.get(1)?,
                r.get(2)?,
                r.get(3)?,
                r.get(4)?,
                r.get(5)?,
            ))
        })
        .optional()?;
    row.map(|(spec, env, secrets, revision, grants, served)| {
        Ok(Template {
            generation,
            pod: serde_json::from_str(&spec)?,
            env: serde_json::from_str(&env)?,
            secrets: serde_json::from_str(&secrets)?,
            revision: db::u(revision),
            grants: serde_json::from_str(&grants)?,
            served,
        })
    })
    .transpose()
}

/// The older versions, all or those of the pod `one`, that served when another one replaced them.
pub(super) fn served(
    c: &Connection,
    one: Option<(&str, &str)>,
) -> Result<Vec<(String, String, u64)>> {
    let clause = if one.is_some() {
        "app = ?1 AND pod = ?2"
    } else {
        "?1 = ?2"
    };
    let (app, pod) = one.unwrap_or_default();
    let mut st = c.prepare_cached(&format!(
        "SELECT app, pod, generation FROM generation_template
         WHERE served = 1 AND {clause} ORDER BY app, pod, generation"
    ))?;
    let rows = st.query_map([app, pod], |r| Ok((r.get(0)?, r.get(1)?, db::u(r.get(2)?))))?;
    Ok(rows.collect::<rusqlite::Result<_>>()?)
}

/// The older versions of `app` that have a pod which is not stopping, or whose next one is placed
/// all the same. What they use stays, whatever the newest declaration says.
pub(super) fn needed(c: &Connection, app: &str) -> Result<Vec<Template>> {
    let kept: Vec<(String, i64, bool)> = {
        let mut st = c.prepare_cached(
            "SELECT t.pod, t.generation,
                    EXISTS (SELECT 1 FROM allocation a
                            WHERE a.instance >= t.app || '/' || t.pod || '/'
                              AND a.instance < t.app || '/' || t.pod || '0'
                              AND a.generation = t.generation AND a.state = 'active')
             FROM generation_template t WHERE t.app = ?1 ORDER BY t.pod, t.generation",
        )?;
        let rows = st.query_map([app], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))?;
        rows.collect::<rusqlite::Result<_>>()?
    };
    let mut out = Vec::new();
    for (pod, generation, runs) in kept {
        let generation = db::u(generation);
        if runs
            || (before(c, app, &pod)? == Some(generation) && comes_back(c, app, &pod)?)
            || disk_slots::named(c, app, &pod)?.contains(&generation)
        {
            out.extend(template(c, app, &pod, generation)?);
        }
    }
    Ok(out)
}

/// The apps whose version before is there for visitors, at a step, after a failure or until its disk
/// is free for the new one, with a value of the secret `name` that is older than `version`. Its pods
/// keep that one.
pub(super) fn old_value_in(c: &Connection, name: &str, version: u64) -> Result<Vec<String>> {
    let mut out = disk_slots::old_value_in(c, name, version)?;
    for app in template_apps(c)? {
        let wanted = db::get_resource(c, Kind::Pod, &app, deploy::MAIN_POD)?;
        let (Some(v), Some(wanted)) = (of(c, &app, deploy::MAIN_POD)?, wanted) else {
            continue;
        };
        let visited = matches!(v.stage(wanted.generation), Stage::Steps | Stage::Failed);
        let Some(before) = v.before.filter(|b| visited && b.reads(name)) else {
            continue;
        };
        let older: bool = c
            .prepare_cached(
                "SELECT EXISTS(SELECT 1 FROM pinned_secret
                               WHERE app = ?1 AND pod = ?2 AND generation = ?3 AND secret = ?4
                                 AND version < ?5)",
            )?
            .query_row(
                params![
                    app,
                    deploy::MAIN_POD,
                    db::i(before.generation),
                    name,
                    db::i(version)
                ],
                |r| r.get(0),
            )?;
        if older {
            out.insert(app);
        }
    }
    Ok(out.into_iter().collect())
}

/// `target` is removed by force: no older version connects to it any more.
pub(super) fn disconnect(c: &Connection, target: &str) -> Result<()> {
    ungrant(c, |_, name| batch::grant_target(name) == Some(target))
}

/// The older versions do not have the connections any more for which `gone` (app, name) is true.
pub(super) fn ungrant(c: &Connection, gone: impl Fn(&str, &str) -> bool) -> Result<()> {
    let rows: Vec<(String, String, i64, String)> = {
        let mut st = c.prepare("SELECT app, pod, generation, grants FROM generation_template")?;
        let rows = st.query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)))?;
        rows.collect::<rusqlite::Result<_>>()?
    };
    for (app, pod, generation, grants) in rows {
        let mut grants: Vec<String> = serde_json::from_str(&grants)?;
        let all = grants.len();
        grants.retain(|name| !gone(&app, name));
        if grants.len() < all {
            c.execute(
                "UPDATE generation_template SET grants = ?4
                 WHERE app = ?1 AND pod = ?2 AND generation = ?3",
                params![app, pod, generation, serde_json::to_string(&grants)?],
            )?;
        }
    }
    Ok(())
}

/// What the pods of `generation` run: the declaration that is wanted, or what an older version was
/// replaced with ([`keep_template`]). Without that, as before 1.2.12, the wanted one.
pub(super) fn runs(c: &Connection, app: &str, pod: &str, generation: u64) -> Result<Option<Pod>> {
    match template(c, app, pod, generation)? {
        Some(t) => Ok(Some(t.pod)),
        None => Ok(db::get_typed::<Pod>(c, Kind::Pod, app, pod)?.map(|(p, _)| p)),
    }
}

/// Whether the pod of `i` at `generation` mounts the volume `name` of its app, by what its own
/// version declares. `None`: that is not known, for the pod is gone from the state or a daemon
/// before 1.2.12 replaced the version.
pub(super) fn mounts(
    c: &Connection,
    i: &InstanceId,
    generation: u64,
    name: &str,
) -> Result<Option<bool>> {
    if let Some(t) = template(c, &i.app, &i.pod, generation)? {
        return Ok(Some(t.pod.mounts_volume(name)));
    }
    Ok(db::get_typed::<Pod>(c, Kind::Pod, &i.app, &i.pod)?
        .filter(|(_, current)| *current == generation)
        .map(|(wanted, _)| wanted.mounts_volume(name)))
}

/// What the version runs whose slots the pod `a` takes (`Model::version`): the version before while
/// it has slots of its own, else the wanted one. `None`: the pod is gone from the state.
pub(super) fn version_of(c: &Connection, a: &AllocationRecord) -> Result<Option<Pod>> {
    let (app, pod) = (a.instance.app.as_str(), a.instance.pod.as_str());
    let Some((wanted, current)) = db::get_typed::<Pod>(c, Kind::Pod, app, pod)? else {
        return Ok(None);
    };
    if a.generation != current && disk_slots::of(c, &a.instance)?.is_some() {
        return runs(c, app, pod, a.generation);
    }
    let before = of(c, app, pod)?
        .filter(|v| v.new_pods(current, wanted.replicas).is_some())
        .and_then(|v| v.before)
        .filter(|b| a.generation <= b.generation);
    Ok(Some(before.map_or(wanted, |b| b.pod.clone())))
}

/// The pinned images of the older versions of `app`, each as in `app_decl.resolved_images`.
pub(super) fn template_pins(c: &Connection, app: &str) -> Result<Vec<String>> {
    let mut st = c.prepare_cached("SELECT pins FROM generation_template WHERE app = ?1")?;
    let rows = st.query_map([app], |r| r.get(0))?;
    Ok(rows.collect::<rusqlite::Result<_>>()?)
}

/// The apps with a row of [`template_pins`].
pub(super) fn template_apps(c: &Connection) -> Result<BTreeSet<String>> {
    let mut st = c.prepare_cached("SELECT DISTINCT app FROM generation_template")?;
    let rows = st.query_map([], |r| r.get(0))?;
    Ok(rows.collect::<rusqlite::Result<_>>()?)
}

/// Before another version overwrites the pod row `row` of `app`: what its pods run, for as long as
/// one of them is there or can come back ([`db::gc_generation_rows`]). `decl` declared it.
pub(super) fn keep_template(
    ctx: &Ctx<'_>,
    app: &App,
    row: &ResourceRow,
    decl: &AppDeclRow,
) -> Result<()> {
    if !known(ctx.c)? {
        return Ok(());
    }
    let pod: Pod = db::typed(row)?;
    let pins: BTreeMap<&str, &StoredPin> = decl
        .resolved_images
        .values()
        .filter(|p| p.reference == pod.image)
        .map(|p| (p.reference.as_str(), p))
        .collect();
    ctx.c.execute(
        "INSERT OR IGNORE INTO generation_template
             (app, pod, generation, pod_spec, app_env, app_secrets, revision, pins, grants,
              served)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10)",
        params![
            app.name,
            row.name,
            db::i(row.generation),
            serde_json::to_string(&row.spec)?,
            serde_json::to_string(&app.env)?,
            serde_json::to_string(&app.secrets)?,
            db::i(decl.revision),
            serde_json::to_string(&pins)?,
            serde_json::to_string(&batch::grant_names(&app.name, &decl.declared))?,
            trial::serves(ctx.c, &app.name, &row.name, row.generation)?
        ],
    )?;
    Ok(())
}

/// The generation of the version before, if a pod of it can be placed again.
pub(super) fn before(c: &Connection, app: &str, pod: &str) -> Result<Option<u64>> {
    let Some(reserve) = trial::row(c, app, pod)?.map(|t| t.reserve) else {
        return Ok(None);
    };
    Ok(template(c, app, pod, reserve)?.map(|t| t.generation))
}

/// The pod has no version before any more.
pub(super) fn forget(c: &Connection, app: &str, pod: &str) -> Result<()> {
    for table in ["rollout_step", "rollout_trial"] {
        c.execute(
            &format!("DELETE FROM {table} WHERE app = ?1 AND pod = ?2"),
            params![app, pod],
        )?;
    }
    Ok(())
}

/// Why the rollout of a restored app failed ([`restored`]).
const RESTORED: &str = "the cluster was restored from a backup during this rollout, so the version \
     before serves everybody: redeploy the app to start the rollout again";

/// A backup is restored, and no pod is left. An app comes back with one version for everybody: the
/// one it declares, or the version before when the rollout had failed. A rollout that was at its
/// steps fails with the restore: what a few visitors had, or nobody, is not for everybody unless
/// it passed. `pods` had a copy in the backup.
pub(crate) fn restored(
    c: &Connection,
    pods: impl Iterator<Item = TrialKey>,
    now: Millis,
) -> Result<()> {
    // The backup of an older nca has none of these tables.
    c.execute_batch(super::schema::ROLLOUT_STEPS)?;
    let mut had: BTreeSet<TrialKey> = {
        let mut st = c.prepare("SELECT DISTINCT app, pod FROM generation_template")?;
        let rows = st.query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?;
        rows.collect::<rusqlite::Result<_>>()?
    };
    had.extend(pods);
    for (key, trial) in trial::trials(c, None)? {
        let (app, pod) = (key.0.as_str(), key.1.as_str());
        let versions = beside(c, &key, trial)?;
        let current = db::get_resource(c, Kind::Pod, app, pod)?.map_or(0, |r| r.generation);
        match (versions.stage(current), &versions.step) {
            (Stage::Failed, _) => {}
            (Stage::Steps, Some(step)) if versions.before.is_some() => {
                cut_short(c, app, pod, current, RESTORED, now)?;
                if step.share > 0 {
                    let change =
                        json!({"app_id": app, "from": step.share, "to": 0, "by": "failure"});
                    db::append_event(c, now, event_type::APP_ROLLOUT, change)?;
                }
            }
            _ => forget(c, app, pod)?,
        }
    }
    disk_slots::restored(c, RESTORED, now)?;
    c.execute("DELETE FROM rollout_step", [])?;
    for (app, pod) in had {
        db::gc_generation_rows(c, &app, &pod)?;
    }
    Ok(())
}

/// The rollout to `current` ends as failed while no pod is left. The version before is the one for
/// everybody from then on.
pub(super) fn cut_short(
    c: &Connection,
    app: &str,
    pod: &str,
    current: u64,
    reason: &str,
    now: Millis,
) -> Result<()> {
    if let Some(decl) = deploy::load_decl(c, app)? {
        withdraw(c, &decl, pod)?;
    }
    rollout::put_failed(c, app, pod, current, Some(reason), now)?;
    trial::put_failed(c, app, pod, current)
}

/// The `rollout` that `app` declares.
pub(super) fn policy(c: &Connection, app: &str) -> Result<Option<wire::Rollout>> {
    let declared = deploy::load_decl(c, app)?.map(|mut d| d.declared["rollout"].take());
    Ok(match declared {
        Some(policy) => serde_json::from_value(policy)?,
        None => None,
    })
}

/// The last pod of the version before is gone: whether the next one is placed all the same. With
/// `rollout` a version that has not passed is for nobody outside its steps, so the version before
/// is also what an app without pods starts again with.
pub(super) fn comes_back(c: &Connection, app: &str, pod: &str) -> Result<bool> {
    let Some(v) = of(c, app, pod)? else {
        return Ok(false);
    };
    let Some((wanted, current)) = db::get_typed::<Pod>(c, Kind::Pod, app, pod)? else {
        return Ok(false);
    };
    let stage = v.stage(current);
    if stage == Stage::Replaced {
        return Ok(false);
    }
    let started = db::get_typed::<App>(c, Kind::App, "", app)?.is_some_and(|(a, _)| !a.stopped);
    let runs = started && wanted.replicas > 0;
    Ok(runs || (stage != Stage::Kept && policy(c, app)?.is_some()))
}

/// Whether the version `reserve` is one to go back to: it serves, or it did until it was replaced
/// and nothing has gone wrong with it since. The app may be stopped, or just started again.
fn stands(c: &Connection, app: &str, pod: &str, reserve: u64) -> Result<bool> {
    if trial::serves(c, app, pod, reserve)? {
        return Ok(true);
    }
    if !template(c, app, pod, reserve)?.is_some_and(|t| t.served) {
        return Ok(false);
    }
    for a in db::allocs_with_prefix(c, &format!("{app}/{pod}/"))? {
        if a.generation > reserve || a.state != AllocationState::Active {
            continue;
        }
        let detail = rollout::detail_at(c, &a.instance, a.generation, a.allocated_at)?;
        let fell = |d: &rollout::PodDetail| d.exits > 0 || d.waiting_since != d.created_at;
        if a.status == CommittedStatus::Failed || detail.as_ref().is_some_and(fell) {
            return Ok(false);
        }
    }
    Ok(true)
}

/// Whether `a` is of a version that is only kept: it serves nobody.
pub(super) fn only_kept(c: &Connection, a: &AllocationRecord) -> Result<bool> {
    let (app, pod) = (a.instance.app.as_str(), a.instance.pod.as_str());
    Ok(load(c, app, pod)?.is_some_and(|s| s.passed.is_some())
        && trial::row(c, app, pod)?.is_some_and(|t| a.generation <= t.reserve))
}

/// A version that was only kept is not needed any more: its pods stop.
fn end(ctx: &Ctx<'_>, app: &str, pod: &str, reserve: u64) -> Result<()> {
    stop(ctx, app, pod, reserve)?;
    forget(ctx.c, app, pod)
}

fn stop(ctx: &Ctx<'_>, app: &str, pod: &str, reserve: u64) -> Result<()> {
    for a in db::allocs_with_prefix(ctx.c, &format!("{app}/{pod}/"))? {
        if a.generation <= reserve && a.state == AllocationState::Active {
            super::alloc::stop_intent(ctx, &a)?;
        }
    }
    Ok(())
}

fn forget_step(c: &Connection, app: &str, pod: &str) -> Result<()> {
    c.execute(
        "DELETE FROM rollout_step WHERE app = ?1 AND pod = ?2",
        params![app, pod],
    )?;
    Ok(())
}

// ───────────────────────────── a new version ─────────────────────────────

/// What brings another version of an app.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum Why {
    Deploy,
    /// To the version before, whose pods serve everybody from this entry on.
    Back,
    /// To another one.
    Rollback,
}

/// Another version than the one that `decl` declares is about to be committed. A version on its way
/// to the visitors goes, and the version before serves until the next one is through. A version
/// that was only kept goes too, unless it is the one that comes back: the one it was kept from is
/// now the one to go back to.
pub(super) fn replaced(ctx: &Ctx<'_>, decl: &AppDeclRow, pod: &str, why: Why) -> Result<()> {
    let app = decl.app.as_str();
    let step = load(ctx.c, app, pod)?;
    let trial = trial::row(ctx.c, app, pod)?;
    let passed = step.as_ref().is_some_and(|s| s.passed.is_some());
    let unproven = (trial.is_some() && !passed) || disk_slots::updating(ctx.c, app, pod)?;
    if why != Why::Deploy || unproven {
        withdraw(ctx.c, decl, pod)?;
    }
    let (Some(step), Some(trial)) = (step, trial) else {
        return Ok(());
    };
    if passed && (why != Why::Back || step.ending) {
        return end(ctx, app, pod, trial.reserve);
    }
    forget_step(ctx.c, app, pod)?;
    if why != Why::Deploy {
        changed(ctx, app, step.share, 0, "rollback")?;
    }
    Ok(())
}

/// `generation` of `app` was committed with the steps of `policy`: its first share is in force from
/// this entry on, beside the version before. Without one that [`stands`], everybody gets the new one
/// as soon as it is ready.
pub(super) fn begin(
    ctx: &Ctx<'_>,
    app: &str,
    pod: &Pod,
    generation: u64,
    policy: &wire::Rollout,
    token: &PreviewToken,
) -> Result<()> {
    let name = pod.name.as_str();
    let Some(&share) = policy.steps.first() else {
        return Ok(());
    };
    let trial = trial::row(ctx.c, app, name)?;
    let reserve = match &trial {
        Some(t) => Some(t.reserve),
        None => trial::oldest(ctx.c, app, name, generation)?,
    };
    let Some(reserve) = reserve.filter(|&g| g < generation) else {
        return Ok(());
    };
    if !stands(ctx.c, app, name, reserve)? {
        return Ok(());
    }
    trial::start(ctx, app, name, generation, reserve)?;
    ctx.c.execute(
        "INSERT INTO rollout_step (app, pod, generation, share, at, token, policy)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7)",
        params![
            app,
            name,
            db::i(generation),
            share,
            db::i(ctx.idx),
            token.0,
            serde_json::to_string(policy)?
        ],
    )?;
    Ok(())
}

/// The same version was deployed as `spec` with `policy`, which applies to the rollout in progress.
/// Without a route nobody is left to split.
pub(super) fn declared(
    ctx: &Ctx<'_>,
    app: &str,
    spec: &Pod,
    policy: Option<&wire::Rollout>,
    routed: bool,
) -> Result<()> {
    let pod = spec.name.as_str();
    let Some(step) = load(ctx.c, app, pod)? else {
        return Ok(());
    };
    if !routed {
        return match trial::row(ctx.c, app, pod)? {
            Some(t) if step.passed.is_some() => end(ctx, app, pod, t.reserve),
            _ => forget_step(ctx.c, app, pod),
        };
    }
    if spec.replicas == 0 {
        return halted(ctx, app, pod, Halt::ScaleToZero);
    }
    // Without a policy the rollout finishes, also one that stays at a share set by hand.
    let held = step.held && policy.is_some();
    let policy = policy.cloned().unwrap_or_else(ended_policy);
    if policy != step.policy || held != step.held {
        ctx.c.execute(
            "UPDATE rollout_step SET policy = ?3, held = ?4 WHERE app = ?1 AND pod = ?2",
            params![app, pod, serde_json::to_string(&policy)?, held],
        )?;
    }
    Ok(())
}

/// The pods of `app` start again with what they run (a restart, a new secret), as the generation
/// that this returns. A step goes on with them at its share once they are ready. A version that is
/// only kept goes: the one that restarts is the one to go back to. A version that had failed goes
/// through its steps again, with `token`.
pub(super) fn restart(
    ctx: &Ctx<'_>,
    app: &App,
    row: &ResourceRow,
    token: Option<&PreviewToken>,
) -> Result<u64> {
    let (name, pod) = (app.name.as_str(), row.name.as_str());
    let step = load(ctx.c, name, pod)?;
    let failed = of(ctx.c, name, pod)?.is_some_and(|v| v.stage(row.generation) == Stage::Failed);
    let kept = step.as_ref().is_some_and(|s| s.passed.is_some());
    if let Some(trial) = trial::row(ctx.c, name, pod)?.filter(|_| kept) {
        end(ctx, name, pod, trial.reserve)?;
    }
    let generation = super::workloads::bump_pod(ctx, app, row)?;
    match step.filter(|_| !kept) {
        Some(s) if s.ending => forget_step(ctx.c, name, pod)?,
        Some(_) => {
            ctx.c.execute(
                "UPDATE rollout_step SET generation = ?3, since = NULL WHERE app = ?1 AND pod = ?2",
                params![name, pod, db::i(generation)],
            )?;
            ctx.c.execute(
                "UPDATE rollout_trial SET generation = ?3, exit_code = NULL, exited_at = NULL
                 WHERE app = ?1 AND pod = ?2",
                params![name, pod, db::i(generation)],
            )?;
        }
        None if failed => {
            if let Some(policy) = policy(ctx.c, name)? {
                let token = token.ok_or_else(|| {
                    Error::conflict(format!(
                        "the rollout of app {name:?} failed just now: try again"
                    ))
                })?;
                begin(ctx, name, &db::typed(row)?, generation, &policy, token)?;
            }
        }
        None => {}
    }
    Ok(generation)
}

/// What can start the rollout of an app that nobody deploys brings this, once every machine knows
/// them.
pub(crate) fn new_token(c: &Connection) -> Option<PreviewToken> {
    require(c, "a rollout").ok()?;
    Some(PreviewToken(uuid::Uuid::new_v4().simple().to_string()))
}

/// The token of `app` where one command starts the rollouts of several.
pub(super) fn derived(token: &PreviewToken, app: &str) -> PreviewToken {
    let d = aws_lc_rs::digest::digest(
        &aws_lc_rs::digest::SHA256,
        format!("{}\0{app}", token.0).as_bytes(),
    );
    PreviewToken(hex::encode(&d.as_ref()[..16]))
}

/// What leaves an app without pods.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Halt {
    Stop,
    MaxRuntime,
    ScaleToZero,
}

impl Halt {
    pub(super) fn reason(self) -> String {
        let (what, when) = match self {
            Halt::Stop => ("was stopped", "starts"),
            Halt::MaxRuntime => ("reached its `max_runtime`", "starts"),
            Halt::ScaleToZero => ("was scaled to 0", "has pods"),
        };
        format!(
            "the app {what} during the rollout, so the version before serves everybody when it \
             {when} again: redeploy the app to start the rollout again"
        )
    }
}

/// The app has no pods from this entry on, and its rollout ends. At a step it has failed, so the
/// version before is the one that starts again. A version that had passed starts again itself, and
/// none is kept any more.
pub(super) fn halted(ctx: &Ctx<'_>, app: &str, pod: &str, halt: Halt) -> Result<()> {
    let step = load(ctx.c, app, pod)?.filter(|s| s.passed.is_none() && !s.ending);
    let wanted = db::get_resource(ctx.c, Kind::Pod, app, pod)?;
    if let (Some(step), Some(wanted)) = (step, wanted)
        && policy(ctx.c, app)?.is_some()
        && before(ctx.c, app, pod)?.is_some()
    {
        cut_short(ctx.c, app, pod, wanted.generation, &halt.reason(), ctx.at)?;
        changed(ctx, app, step.share, 0, "failure")?;
    }
    forget_step(ctx.c, app, pod)?;
    trial::settle(ctx.c, app, pod)
}

// ───────────────────────────── the share ─────────────────────────────

/// One `app.rollout` event for each change of the share. `by`: `time`, `promote`, `rollback` or
/// `failure`.
fn changed(ctx: &Ctx<'_>, app: &str, from: u32, to: u32, by: &str) -> Result<()> {
    if from != to {
        ctx.event(
            event_type::APP_ROLLOUT,
            json!({"app_id": app, "from": from, "to": to, "by": by}),
        )?;
    }
    Ok(())
}

/// The step that a promote of `app` ends, and the share that it goes to: `to`, or the next one.
/// `from` is the share that the caller saw.
pub(crate) fn promote(
    c: &Connection,
    app: &str,
    pod: &str,
    to: Option<u32>,
    from: Option<u32>,
) -> Result<(Step, u32)> {
    if to.is_some_and(|to| to > 100) {
        return Err(Error::invalid_at("to", "must be from 0 to 100"));
    }
    let Some(step) = load(c, app, pod)?.filter(|s| !s.ending) else {
        return Err(Error::conflict(format!(
            "app {app:?} has no rollout with steps in progress, so there is nothing to promote"
        )));
    };
    let Some(next) = step.next() else {
        return Err(Error::conflict(format!(
            "everybody has the new version of app {app:?} already"
        )));
    };
    if from.is_some_and(|from| from != step.share) {
        return Err(Error::conflict(format!(
            "{}% of the visitors of app {app:?} have the new version by now: look at the rollout \
             again before you change it",
            step.share
        )));
    }
    Ok((step, to.unwrap_or(next)))
}

/// `SetShare`.
pub(super) fn set_share(ctx: &Ctx<'_>, app: &str, pod: &str, change: &ShareChange) -> Response {
    let current = db::get_typed::<Pod>(ctx.c, Kind::Pod, app, pod)?;
    let versions = of(ctx.c, app, pod)?;
    let step = versions.as_ref().and_then(|v| v.step.as_ref());
    match change {
        ShareChange::Promote { to, from } => {
            let (step, share) = promote(ctx.c, app, pod, *to, *from)?;
            let held = to.is_some_and(|to| to < 100);
            put_share(ctx, app, pod, &step, share, held, "promote")?;
            let rollout = status(ctx.c, app, of(ctx.c, app, pod)?.as_ref())?
                .ok_or_else(|| Error::internal("the rollout ended with its promote"))?;
            Ok(Outcome::Rollout {
                rollout: serde_json::to_value(rollout)?,
            })
        }
        ShareChange::Time { at, wave, ingress } => {
            let (Some(step), Some((spec, generation))) = (step, current) else {
                return Ok(Outcome::Ignored);
            };
            let (Some(next), Some(due)) = (step.next(), step.next_at()) else {
                return Ok(Outcome::Ignored);
            };
            let failed = versions
                .as_ref()
                .is_some_and(|v| v.trial.exited.is_some() || v.stage(generation) != Stage::Steps);
            if step.at != *at || ctx.at < due || failed {
                return Ok(Outcome::Ignored);
            }
            let seen = trial::observed(ctx, app, pod, generation)?;
            let enough = seen.whole && seen.held >= u64::from(step.needed(spec.replicas));
            let same = TrialWave {
                step: step.at,
                ..seen.wave
            } == *wave;
            if !enough || !same || seen.ingress != *ingress {
                return Ok(Outcome::Ignored);
            }
            put_share(ctx, app, pod, step, next, false, "time")?;
            Ok(Outcome::Done)
        }
    }
}

fn put_share(
    ctx: &Ctx<'_>,
    app: &str,
    pod: &str,
    step: &Step,
    share: u32,
    held: bool,
    by: &str,
) -> Result<()> {
    if share == step.share {
        ctx.c.execute(
            "UPDATE rollout_step SET held = ?3 WHERE app = ?1 AND pod = ?2",
            params![app, pod, held],
        )?;
        return Ok(());
    }
    ctx.c.execute(
        "UPDATE rollout_step SET share = ?3, held = ?4, at = ?5, since = NULL
         WHERE app = ?1 AND pod = ?2",
        params![app, pod, share, held, db::i(ctx.idx)],
    )?;
    observe(ctx, app, pod)?;
    changed(ctx, app, step.share, share, by)
}

/// After every entry that touched `app`: the clock of a share starts with the last ready pod it
/// needs.
pub(super) fn observe(ctx: &Ctx<'_>, app: &str, pod: &str) -> Result<()> {
    let Some(step) = load(ctx.c, app, pod)?.filter(|s| s.since.is_none()) else {
        return Ok(());
    };
    let Some((spec, generation)) = db::get_typed::<Pod>(ctx.c, Kind::Pod, app, pod)? else {
        return Ok(());
    };
    let ready: i64 = ctx
        .c
        .prepare_cached(
            "SELECT COUNT(DISTINCT a.instance) FROM allocation a JOIN machine m ON m.id = a.machine
             WHERE a.instance >= ?1 AND a.instance < ?2 AND a.generation = ?3
               AND a.state = 'active' AND a.status = 'ready' AND m.joined = 1 AND m.reachable = 1",
        )?
        .query_row(
            params![
                format!("{app}/{pod}/"),
                format!("{app}/{pod}0"),
                db::i(step.generation)
            ],
            |r| r.get(0),
        )?;
    if step.generation == generation
        && spec.replicas > 0
        && db::u(ready) >= u64::from(step.needed(spec.replicas))
    {
        ctx.c.execute(
            "UPDATE rollout_step SET since = ?3 WHERE app = ?1 AND pod = ?2",
            params![app, pod, ctx.at],
        )?;
    }
    Ok(())
}

/// Everybody has the new version, and its pods stayed healthy for the hold. Whether the version
/// before is kept now. Else it goes: at once, or slot by slot when not `all` new pods are there,
/// because the machines have no room for both versions.
pub(super) fn passed(
    ctx: &Ctx<'_>,
    app: &str,
    pod: &str,
    step: &Step,
    all: bool,
    requests: RolloutRequests,
) -> Result<bool> {
    let keep = all && step.policy.keep > 0 && !step.ending;
    if keep {
        ctx.c.execute(
            "UPDATE rollout_step SET passed = ?3, requests = ?4 WHERE app = ?1 AND pod = ?2",
            params![app, pod, ctx.at, serde_json::to_string(&requests)?],
        )?;
    } else {
        ctx.c.execute(
            "UPDATE rollout_step SET ending = 1 WHERE app = ?1 AND pod = ?2",
            params![app, pod],
        )?;
    }
    Ok(keep)
}

/// `EndKept`.
pub(super) fn end_kept(ctx: &Ctx<'_>, app: &str, pod: &str, at: LogIndex) -> Response {
    let step = load(ctx.c, app, pod)?;
    let trial = trial::row(ctx.c, app, pod)?;
    let (Some(step), Some(trial)) = (step, trial) else {
        return Ok(Outcome::Ignored);
    };
    if step.at != at || step.ending || step.kept_until().is_none_or(|until| ctx.at < until) {
        return Ok(Outcome::Ignored);
    }
    ctx.c.execute(
        "UPDATE rollout_step SET ending = 1 WHERE app = ?1 AND pod = ?2",
        params![app, pod],
    )?;
    stop(ctx, app, pod, trial.reserve)?;
    if trial::oldest(ctx.c, app, pod, step.generation)?.is_some() {
        // A zone still needs one of them: it is replaced like any older pod.
        forget(ctx.c, app, pod)?;
    }
    Ok(Outcome::Done)
}

/// The wanted version `generation` failed: everybody is back at the version before from this entry
/// on, and no rollback goes to what failed. `false`: it had passed before, so this says nothing
/// about its rollout.
pub(super) fn failed(ctx: &Ctx<'_>, app: &str, pod: &str, generation: u64) -> Result<bool> {
    let wanted = db::get_resource(ctx.c, Kind::Pod, app, pod)?.map(|r| r.generation);
    if wanted != Some(generation) {
        return Ok(true);
    }
    let step = load(ctx.c, app, pod)?;
    if step.as_ref().is_some_and(|s| s.passed.is_some()) {
        return Ok(false);
    }
    if let Some(decl) = deploy::load_decl(ctx.c, app)? {
        withdraw(ctx.c, &decl, pod)?;
    }
    if let Some(step) = step {
        forget_step(ctx.c, app, pod)?;
        changed(ctx, app, step.share, 0, "failure")?;
    }
    Ok(true)
}

/// A container of `a` exited, which had been ready, or `hangs` and is started again. Whether that
/// ends the rollout with `trial`: one exit does in the first 10 seconds and once everybody has the
/// new version. In between, which may be days, the third does, when the pods of the new version
/// exited more than twice as often as those of the version before. The clock of the step starts
/// again after each of the two before it.
pub(super) fn exited(
    ctx: &Ctx<'_>,
    trial: &Trial,
    step: &Step,
    a: &AllocationRecord,
    hangs: bool,
) -> Result<bool> {
    let (app, pod) = (a.instance.app.as_str(), a.instance.pod.as_str());
    let new = a.generation == trial.generation;
    if step.passed.is_some() || (!new && a.generation > trial.reserve) {
        return Ok(false);
    }
    ctx.c.execute(
        "UPDATE rollout_step SET exits_new = exits_new + ?3, exits_old = exits_old + ?4,
                hung = hung + ?5
         WHERE app = ?1 AND pod = ?2",
        params![app, pod, new, !new, new && hangs],
    )?;
    if !new {
        return Ok(false);
    }
    let early = step.at == trial.started
        && step.exits_new == 0
        && step
            .since
            .is_none_or(|at| ctx.at.saturating_sub(at) < rollout::HEALTHY_HOLD_MS);
    if early || step.share == 100 {
        return Ok(true);
    }
    let (mut new_pods, mut old_pods) = (0u64, 0u64);
    for b in db::allocs_with_prefix(ctx.c, &format!("{app}/{pod}/"))? {
        if b.state == AllocationState::Active {
            new_pods += u64::from(b.generation == trial.generation);
            old_pods += u64::from(b.generation <= trial.reserve);
        }
    }
    let new_exits = u64::from(step.exits_new) + 1;
    let more = new_exits * old_pods.max(1) > 2 * u64::from(step.exits_old) * new_pods.max(1);
    if more {
        ctx.c.execute(
            "UPDATE rollout_step SET since = NULL WHERE app = ?1 AND pod = ?2",
            params![app, pod],
        )?;
    }
    Ok(more && new_exits >= 3)
}

// ───────────────────────────── the version before ─────────────────────────────

/// `:rollback` without a revision passes over what `decl` declares, and over the earlier revisions
/// with the same containers, back to what the version before was declared by.
fn withdraw(c: &Connection, decl: &AppDeclRow, pod: &str) -> Result<()> {
    if !known(c)? {
        return Ok(());
    }
    let app = decl.app.as_str();
    let proven = match disk_slots::before(c, app, pod)? {
        Some(before) => before.revision,
        None => of(c, app, pod)?
            .and_then(|v| v.before.map(|b| b.revision))
            .unwrap_or(0),
    };
    let containers = deploy::containers(&decl.declared, &decl.resolved_images);
    let history = deploy::history(
        c,
        "app",
        app,
        Some(decl.revision.saturating_add(1)),
        u32::MAX,
    )?;
    for r in history {
        if r.revision <= proven || deploy::containers(&r.spec, &r.resolved_images) != containers {
            break;
        }
        c.execute(
            "INSERT OR IGNORE INTO withdrawn_revision (app, revision) VALUES (?1, ?2)",
            params![app, db::i(r.revision)],
        )?;
    }
    c.execute(
        "DELETE FROM withdrawn_revision WHERE app = ?1 AND revision NOT IN (
             SELECT revision FROM declaration_revision WHERE kind = 'app' AND resource_id = ?1)",
        [app],
    )?;
    Ok(())
}

/// An app of a name that had one before: what that one ran is no version to go back to.
pub(super) fn created(ctx: &Ctx<'_>, app: &str) -> Result<()> {
    let had: bool = ctx
        .c
        .prepare_cached(
            "SELECT EXISTS(SELECT 1 FROM declaration_revision
                           WHERE kind = 'app' AND resource_id = ?1)",
        )?
        .query_row([app], |r| r.get(0))?;
    if had && known(ctx.c)? {
        ctx.c.execute(
            "INSERT OR IGNORE INTO withdrawn_revision (app, revision)
             SELECT resource_id, revision FROM declaration_revision
             WHERE kind = 'app' AND resource_id = ?1",
            [app],
        )?;
    }
    Ok(())
}

pub(super) fn removed(c: &Connection, app: &str) -> Result<()> {
    c.execute("DELETE FROM withdrawn_revision WHERE app = ?1", [app])?;
    Ok(())
}

/// The revision that `:rollback` without one goes back to: what the version before was declared
/// by while a rollout is not over or failed or the version is kept, else the newest earlier
/// revision with other containers that nothing speaks against.
pub(crate) fn version_before(c: &Connection, app: &str) -> Result<Option<u64>> {
    let Some(decl) = deploy::load_decl(c, app)? else {
        return Err(Error::not_found(format!("app {app:?} not found")));
    };
    let history = deploy::history(c, "app", app, Some(decl.revision), u32::MAX)?;
    let now = deploy::containers(&decl.declared, &decl.resolved_images);
    if let Some(before) = disk_slots::before(c, app, deploy::MAIN_POD)?
        && (disk_slots::went_back(c, app, deploy::MAIN_POD)? || Some(before.containers()?) != now)
        && history.iter().any(|r| r.revision == before.revision)
    {
        return Ok(Some(before.revision));
    }
    if let Some(v) = of(c, app, deploy::MAIN_POD)?
        && let Some(before) = &v.before
        && let Some(row) = db::get_resource(c, Kind::Pod, app, deploy::MAIN_POD)?
        && (v.stage(row.generation) != Stage::Replaced || Some(before.containers()?) != now)
        && history.iter().any(|r| r.revision == before.revision)
    {
        return Ok(Some(before.revision));
    }
    let withdrawn: BTreeSet<u64> = {
        let mut st = c.prepare_cached("SELECT revision FROM withdrawn_revision WHERE app = ?1")?;
        let rows = st.query_map([app], |r| r.get(0))?;
        rows.map(|r| r.map(db::u))
            .collect::<rusqlite::Result<_>>()?
    };
    let to = history.into_iter().find(|r| {
        let containers = deploy::containers(&r.spec, &r.resolved_images);
        containers.is_some() && containers != now && !withdrawn.contains(&r.revision)
    });
    Ok(to.map(|r| r.revision))
}

// ───────────────────────────── status ─────────────────────────────

/// `AppStatus.rollout` without its `preview` link and what the ingress machines counted so far, which
/// are no part of the state: the machine that answers adds them ([`counted`]).
pub(crate) fn status(
    c: &Connection,
    app: &str,
    versions: Option<&Versions>,
) -> Result<Option<wire::RolloutStatus>> {
    let Some(v) = versions.filter(|v| v.step.is_some()) else {
        return Ok(None);
    };
    let Some((pod, current)) = db::get_typed::<Pod>(c, Kind::Pod, app, deploy::MAIN_POD)? else {
        return Ok(None);
    };
    let step = v.step.as_ref().filter(|s| s.generation == current);
    let Some(step) = step.filter(|s| !(s.ending && s.passed.is_some())) else {
        return Ok(None);
    };
    let decl = deploy::load_decl(c, app)?;
    let (mut new, mut old) = (
        wire::RolloutVersion {
            revision: decl.map_or(0, |d| d.revision),
            images: vec![pod.image],
            requests: step.requests.new,
            errors: step.requests.new_broken,
            ..Default::default()
        },
        wire::RolloutVersion {
            revision: v.before.as_ref().map_or(0, |b| b.revision),
            images: v.before.iter().map(|b| b.pod.image.clone()).collect(),
            requests: step.requests.old,
            errors: step.requests.old_broken,
            ..Default::default()
        },
    );
    for a in db::allocs_with_prefix(c, &format!("{app}/{}/", deploy::MAIN_POD))? {
        let version = if a.generation == current {
            &mut new
        } else if a.generation <= v.trial.reserve {
            &mut old
        } else {
            continue;
        };
        if a.state == AllocationState::Active {
            version.pods += 1;
            version.ready_pods += u32::from(
                a.status == CommittedStatus::Ready
                    && db::get_machine(c, a.machine)?.is_some_and(|m| m.reachable),
            );
        }
    }
    let state = if step.passed.is_some() {
        wire::RolloutState::Kept
    } else if step.since.is_none() || step.ending {
        wire::RolloutState::Starting
    } else {
        wire::RolloutState::Waiting
    };
    Ok(Some(wire::RolloutStatus {
        state,
        share: step.share,
        next: step.next(),
        next_at: step.next_at(),
        new,
        old,
        preview: None,
        kept_until: step.kept_until(),
    }))
}

/// What [`status`] leaves out of a rollout that is not over.
#[derive(Clone, Debug)]
pub struct Counted {
    /// The name under which the ingress machines count.
    pub id: String,
    /// Those of them that are not down.
    pub ingress: Vec<MachineId>,
    /// The link that opens the new version, at the app's first route with a plain domain.
    pub preview: Option<String>,
}

/// Until everybody has the new version of an app with a rollout. To be read together with
/// [`status`]: of a rollout that is over that one has the numbers, and this one knows nothing.
pub(crate) fn counted(c: &Connection, app: &str) -> Result<Option<Counted>> {
    let Some(v) = of(c, app, deploy::MAIN_POD)? else {
        return Ok(None);
    };
    let Some(step) = v.step.as_ref().filter(|s| s.passed.is_none()) else {
        return Ok(None);
    };
    let mut routes = Vec::new();
    for row in db::list_kind_app(c, Kind::Route, app)? {
        let route: Route = db::typed(&row)?;
        if !route.domain.contains('*') {
            routes.push((route.domain, route.path, route.https != Https::Bool(false)));
        }
    }
    let first = routes.into_iter().min();
    let link = first.map(|(domain, path, https)| {
        let scheme = if https { "https" } else { "http" };
        format!("{scheme}://{domain}{path}?nca-preview={}", step.token.0)
    });
    let machines = db::all_machines(c)?;
    Ok(Some(Counted {
        id: v.id(app, deploy::MAIN_POD),
        ingress: trial::participants(machines.iter().filter(|m| m.reachable)),
        preview: link,
    }))
}

/// The leader takes a second or two to move a rollout on. Later than this it waits for something.
const LATE_MS: Millis = 5_000;

/// Which pods of the new version worked and do not pass their ready check any more. That holds the
/// share, and visitors get the version before instead.
fn fallen(c: &Connection, app: &str, v: &Versions, now: Millis) -> Result<Option<String>> {
    let Some(step) = v.step.as_ref().filter(|s| s.passed.is_none() && !s.ending) else {
        return Ok(None);
    };
    let details = rollout::details_of_app(c, app)?;
    let (mut pods, mut since) = (0, Vec::new());
    for a in db::allocs_with_prefix(c, &format!("{app}/{}/", deploy::MAIN_POD))? {
        if a.generation != step.generation
            || a.state != AllocationState::Active
            || !db::get_machine(c, a.machine)?.is_some_and(|m| m.reachable)
        {
            continue;
        }
        pods += 1;
        let detail = details.get(&rollout::detail_key(&a));
        let fell = detail.filter(|d| d.waiting_since != d.created_at);
        if let Some(d) = fell.filter(|_| a.status != CommittedStatus::Ready) {
            since.push(d.waiting_since);
        }
    }
    let Some(&first) = since.iter().min() else {
        return Ok(None);
    };
    let first = clock(first, now);
    Ok(Some(match (since.len(), pods) {
        (1, 1) => format!("its pod has not passed its ready check since {first}"),
        (1, _) => format!("one of its {pods} pods has not passed its ready check since {first}"),
        (n, _) => format!(
            "{n} of its {pods} pods have not passed their ready check, the first since {first}"
        ),
    }))
}

/// What a rollout whose time has come still waits for.
fn waits_for(
    c: &Connection,
    v: &Versions,
    rollout: &wire::RolloutStatus,
    now: Millis,
) -> Result<Option<String>> {
    let step = v.step.as_ref().filter(|s| s.passed.is_none());
    let Some(step) = step.filter(|s| s.share == 100 || s.next_at().is_some_and(|at| at <= now))
    else {
        return Ok(None);
    };
    if step.share < 100 && rollout.new.ready_pods < rollout.new.pods {
        return Ok(Some("its pods are all ready".into()));
    }
    let machines = db::all_machines(c)?;
    let policy = super::zones::Policy::current(c)?;
    let silent = |m: &&MachineRecord| policy.trial_member(m) && !m.reachable;
    let silent = trial::participants(machines.iter().filter(silent));
    if let Some(m) = silent.first() {
        return Ok(Some(format!(
            "ingress machine {m} answers: remove that machine from the cluster if it is gone"
        )));
    }
    let late = step.next_at().is_some_and(|at| now >= at + LATE_MS);
    Ok(late.then(|| "its pods pass their checks and every ingress machine has reported".into()))
}

/// `AppStatus.message` of `app` with `rollout`, read at `now`.
pub(crate) fn sentence(
    c: &Connection,
    app: &str,
    v: &Versions,
    rollout: &wire::RolloutStatus,
    now: Millis,
) -> Result<String> {
    if let Some(what) = fallen(c, app, v, now)? {
        return Ok(match rollout.share {
            100 => format!("everybody has the new version, but {what}"),
            share => format!("the new version stays at {share}% of visitors: {what}"),
        });
    }
    Ok(progress(rollout, waits_for(c, v, rollout, now)?, now))
}

fn progress(rollout: &wire::RolloutStatus, waits_for: Option<String>, now: Millis) -> String {
    use wire::RolloutState as S;
    if rollout.share == 100 {
        return match (rollout.state, rollout.kept_until, waits_for) {
            (S::Kept, Some(until), _) => format!(
                "everybody has the new version, the version before stays ready until {}",
                clock(until, now)
            ),
            (S::Starting, ..) => "everybody gets the new version as its pods get ready".into(),
            (_, _, Some(what)) => {
                format!("everybody has the new version, which is judged once {what}")
            }
            _ => "everybody has the new version, which is judged for 10 more seconds".into(),
        };
    }
    let share = rollout.share;
    if rollout.state == S::Starting {
        return match share {
            0 => "the pods of the new version are not all ready yet".into(),
            _ => format!("{share}% of visitors get the new version once its pods are ready"),
        };
    }
    let next = match rollout.next {
        Some(100) | None => "everybody".to_string(),
        Some(next) => format!("{next}%"),
    };
    let when = match (rollout.next_at, waits_for) {
        (Some(_), Some(what)) => format!("once {what}"),
        (Some(at), None) => format!("at {}", clock(at, now)),
        (None, _) => "with the next promote".into(),
    };
    format!("{share}% of visitors have the new version, {next} {when}")
}

/// `14:20 UTC`, with the day when it is not today.
fn clock(at: Millis, now: Millis) -> String {
    let time = chrono::DateTime::from_timestamp_millis;
    match (time(at), time(now)) {
        (Some(t), Some(n)) if t.date_naive() == n.date_naive() => t.format("%H:%M UTC").to_string(),
        (Some(t), _) => t.format("%Y-%m-%d %H:%M UTC").to_string(),
        _ => format!("{at} ms"),
    }
}
