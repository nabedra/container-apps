//! Behavioural fakes for the three host traits. One [`FakeWorld`] is shared by every machine
//! of a test cluster, so a test can ask cluster-wide questions ("was any stateful ordinal
//! ever running on two machines at once?", "was anything stopped while quorum was lost?").
//! Every call is recorded in order with the machine that made it.

use async_trait::async_trait;
use nabedra_container_apps::types::*;
use nabedra_container_apps::{ContainerRuntime, Error, HostNet, Proxy, Result};
use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use tokio::sync::Notify;

/// What a runtime call was.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Op {
    Pull(String),
    Create,
    Start,
    StartFailed,
    Stop,
    Remove,
    Exec(Vec<String>),
    Logs,
    Stats,
    List,
}

/// One recorded runtime call.
#[derive(Clone, Debug)]
pub struct Call {
    pub seq: u64,
    pub at: Instant,
    pub machine: usize,
    pub op: Op,
    pub container: Option<String>,
    /// `nca.alloc` label of the container, when there is one.
    pub alloc: Option<String>,
    pub generation: Option<u64>,
}

/// One registry access a runtime call made (`resolve_image`, `inspect_image` or `pull`): what
/// the product presented and whether the fake registry accepted it. Passwords are kept for the
/// tests' sake; the fake lives only in test processes.
#[derive(Clone, Debug)]
pub struct RegistryUse {
    pub machine: usize,
    /// `resolve`, `inspect` or `pull`.
    pub call: &'static str,
    /// The image string exactly as the runtime was given it.
    pub image: String,
    /// The registry host of `image` (`docker.io` when it names none).
    pub host: String,
    /// `(server, username, password)` presented; `None`: anonymous.
    pub auth: Option<(String, String, String)>,
    /// Whether the fake registry let the call through.
    pub accepted: bool,
}

#[derive(Clone, Debug)]
pub struct FakeContainer {
    pub id: String,
    pub machine: usize,
    pub spec: ContainerSpec,
    pub state: ContainerState,
    pub exit_code: Option<i64>,
    pub started_at: Option<Millis>,
    last_start_identity: Option<i64>,
    pub digest: Option<ImageDigest>,
    /// Every container ever created stays here; `removed` marks the ones Docker forgot.
    pub removed: bool,
}

impl FakeContainer {
    pub fn alloc(&self) -> Option<String> {
        self.spec.labels.get(labels::ALLOC).cloned()
    }
    pub fn generation(&self) -> Option<u64> {
        self.spec
            .labels
            .get(labels::GENERATION)
            .and_then(|g| g.parse().ok())
    }
    pub fn op(&self) -> Option<String> {
        self.spec.labels.get(labels::OP).cloned()
    }
    pub fn running(&self) -> bool {
        !self.removed && self.state == ContainerState::Running
    }
    pub fn live(&self) -> bool {
        !self.removed
    }
}

/// A runtime call that applies its Docker effect before the test releases its response.
pub struct CallHold {
    /// Substring of the container name to hold.
    pub pattern: String,
    /// Fired when a matching start is reached.
    pub reached: Arc<Notify>,
    /// The held call waits on this before returning.
    pub release: Arc<Notify>,
}

#[derive(Default)]
struct WorldState {
    seq: u64,
    calls: Vec<Call>,
    containers: BTreeMap<String, FakeContainer>,
    /// Image tag -> digest. Missing tags resolve to a digest derived from the reference.
    tags: HashMap<String, String>,
    /// Image reference -> architectures the registry reports (`inspect_image`); unset: none.
    platforms: HashMap<String, Vec<String>>,
    /// Images in each machine's local runtime, indexed by repository and digest.
    images: BTreeSet<(usize, String, String)>,
    /// Image substring -> remaining pull failures (`u32::MAX`: forever).
    pull_failures: HashMap<String, u32>,
    /// Image substring -> remaining start failures (`u32::MAX`: forever).
    start_failures: HashMap<String, u32>,
    /// `nca.alloc` label (or job container name substring) -> exec exit code.
    exec_exit: HashMap<String, i64>,
    /// Command (joined by space) -> exit code, applies to every container.
    exec_cmd_exit: HashMap<String, i64>,
    /// `nca.alloc` label -> cpu millicores reported by `stats`.
    cpu: HashMap<String, u64>,
    /// Default cpu millicores for every container.
    cpu_default: u64,
    /// `nca.alloc` label -> memory bytes reported by `stats` (default: 16 MiB).
    mem: HashMap<String, u64>,
    /// Memory bytes reported for every container without its own entry in `mem`.
    mem_default: Option<u64>,
    /// Containers whose `nca.alloc` label contains one of these answer `stats` with an error
    /// (no usage sample is produced for them).
    stats_failing: Vec<String>,
    /// Image or `nca.alloc` substring -> how long `stop` takes before the container is gone
    /// (`set_stop_delay`): a process that traps SIGTERM, or ignores it until the kill.
    stop_delays: Vec<(String, Duration)>,
    /// Image substring -> (exit code, run for): job containers exit by themselves.
    exits: HashMap<String, (i64, Duration)>,
    /// Highest number of simultaneously running containers seen per `nca.alloc` label.
    max_running: HashMap<String, usize>,
    /// The same per image reference (job containers).
    max_running_image: HashMap<String, usize>,
    start_holds: Vec<Arc<CallHold>>,
    create_holds: Vec<Arc<CallHold>>,
    stats_holds: Vec<Arc<CallHold>>,
    /// Machines whose runtime is down (every call fails).
    down: BTreeSet<usize>,
    /// Log lines served for every container that has none of its own.
    log_lines: Vec<String>,
    /// Container id -> the lines its runtime recorded (`append_log`); a container with at least
    /// one line serves exactly these, in this order, with these streams and timestamps.
    container_logs: HashMap<String, Vec<LogLine>>,
    /// Substring of a container's image or `nca.alloc` label -> its health
    /// (`set_health`); unmatched containers are healthy.
    health: Vec<(String, FakeHealth)>,
    /// Substring of a container's image or `nca.alloc` label -> the text its `/metrics`
    /// endpoint serves (`set_metrics`); unmatched containers have no metrics endpoint.
    metrics: Vec<(String, String)>,
    /// Registries that demand a login: host -> (username, password). A call presenting
    /// anything else (including no credentials) is refused with `forbidden`.
    private_registries: HashMap<String, (String, String)>,
    /// Image references (exactly as the runtime is given them) the registry has no manifest for:
    /// resolving, inspecting or pulling one answers `not_found`, as Docker does for a tag or a
    /// repository that does not exist. Empty unless a test names one.
    missing_images: BTreeSet<String>,
    /// Every registry access, in order.
    registry_log: Vec<RegistryUse>,
}

/// How the fake answers the HTTP and TCP health probes of matching containers
/// (`ContainerRuntime::probe`). An HTTP probe whose path asks `probe=live` gets `live`; any
/// other HTTP probe gets `ready`; a TCP probe gets `ready && live`. Exec probes keep their
/// exec answers (`set_exec_exit`, `set_cmd_exit`).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct FakeHealth {
    pub ready: bool,
    pub live: bool,
}

/// State shared by every fake of one test cluster.
#[derive(Default)]
pub struct FakeWorld {
    st: Mutex<WorldState>,
}

pub fn digest_of(s: &str) -> String {
    use std::hash::{Hash, Hasher};
    let mut out = String::from("sha256:");
    for i in 0..4u64 {
        let mut h = std::collections::hash_map::DefaultHasher::new();
        (i, s).hash(&mut h);
        out.push_str(&format!("{:016x}", h.finish()));
    }
    out
}

/// The registry host of an image reference: its first path segment when that looks like a
/// host (a dot, a port or `localhost`), else `docker.io`.
pub fn registry_host_of(image: &str) -> String {
    match image.split_once('/') {
        Some((first, _)) if first.contains('.') || first.contains(':') || first == "localhost" => {
            first.to_ascii_lowercase()
        }
        _ => "docker.io".to_string(),
    }
}

impl WorldState {
    /// Records one registry access and applies the fake registry's rule: a private host
    /// accepts only its own username and password, presented for that very host.
    fn registry_access(
        &mut self,
        machine: usize,
        call: &'static str,
        image: &str,
        auth: Option<&RegistryAuth>,
    ) -> Result<()> {
        let host = registry_host_of(image);
        let accepted = match self.private_registries.get(&host) {
            None => true,
            Some((user, password)) => auth.is_some_and(|a| {
                a.username == *user && a.password == *password && a.server == host
            }),
        };
        self.registry_log.push(RegistryUse {
            machine,
            call,
            image: image.to_string(),
            host: host.clone(),
            auth: auth.map(|a| (a.server.clone(), a.username.clone(), a.password.clone())),
            accepted,
        });
        if accepted && self.missing_images.contains(image) {
            return Err(Error::not_found(format!(
                "fake registry {host}: manifest unknown for {image}"
            )));
        }
        if accepted {
            Ok(())
        } else {
            Err(Error::forbidden(format!(
                "fake registry {host}: authentication required"
            )))
        }
    }
}

impl FakeWorld {
    /// Makes `host` (normalized `host[:port]`) a private registry: resolving or pulling an
    /// image of it succeeds only with exactly this login. Replaces an earlier login for it.
    pub fn require_login(&self, host: &str, username: &str, password: &str) {
        self.st.lock().unwrap().private_registries.insert(
            host.to_string(),
            (username.to_string(), password.to_string()),
        );
    }

    /// Makes the registry answer `not_found` for `image` (the reference as the runtime receives
    /// it, normalized: `docker.io/repo/name:tag`) while `missing`, as for a tag or a repository
    /// that does not exist; `false` makes it resolve again. Nothing is missing by default.
    pub fn set_image_missing(&self, image: &str, missing: bool) {
        let mut st = self.st.lock().unwrap();
        if missing {
            st.missing_images.insert(image.to_string());
        } else {
            st.missing_images.remove(image);
        }
    }

    /// Every registry access made so far, in order.
    pub fn registry_uses(&self) -> Vec<RegistryUse> {
        self.st.lock().unwrap().registry_log.clone()
    }

    /// Empties `machine`'s local image store of the images whose repository contains
    /// `repository_substring`, so the next pod placed there pulls again (as a machine whose Docker
    /// pruned the image). Returns how many images went.
    pub fn evict_images(&self, machine: usize, repository_substring: &str) -> usize {
        let mut st = self.st.lock().unwrap();
        let before = st.images.len();
        st.images
            .retain(|(m, repo, _)| !(*m == machine && repo.contains(repository_substring)));
        before - st.images.len()
    }

    /// Registry accesses so far whose image contains `image_substring`.
    pub fn registry_uses_of(&self, image_substring: &str) -> Vec<RegistryUse> {
        self.registry_uses()
            .into_iter()
            .filter(|u| u.image.contains(image_substring))
            .collect()
    }

    pub fn new() -> Arc<FakeWorld> {
        let w = FakeWorld::default();
        w.st.lock().unwrap().log_lines = vec!["fake log line\n".into()];
        Arc::new(w)
    }

    pub fn runtime(self: &Arc<Self>, machine: usize) -> Arc<FakeRuntime> {
        Arc::new(FakeRuntime {
            world: self.clone(),
            machine,
        })
    }

    // ── test controls ──

    /// Points `image` (a tag reference) at `digest`; the registry "moved the tag".
    pub fn set_tag(&self, image: &str, digest: &str) {
        self.st
            .lock()
            .unwrap()
            .tags
            .insert(image.into(), digest.into());
    }
    /// The architectures the registry reports for `image` (deploy-time pinning).
    pub fn set_platforms(&self, image: &str, platforms: &[&str]) {
        self.st.lock().unwrap().platforms.insert(
            image.into(),
            platforms.iter().map(|p| p.to_string()).collect(),
        );
    }
    /// What `pull(image)` resolves to now.
    pub fn resolve(&self, image: &str) -> String {
        let st = self.st.lock().unwrap();
        resolve_locked(&st, image)
    }
    pub fn fail_pulls(&self, image_substring: &str, times: u32) {
        self.st
            .lock()
            .unwrap()
            .pull_failures
            .insert(image_substring.into(), times);
    }
    pub fn fail_starts(&self, image_substring: &str, times: u32) {
        self.st
            .lock()
            .unwrap()
            .start_failures
            .insert(image_substring.into(), times);
    }
    pub fn clear_failures(&self) {
        let mut st = self.st.lock().unwrap();
        st.pull_failures.clear();
        st.start_failures.clear();
    }
    /// Exit code of every exec in containers of `alloc` (an `app/pod/n` label).
    pub fn set_exec_exit(&self, alloc: &str, code: i64) {
        self.st.lock().unwrap().exec_exit.insert(alloc.into(), code);
    }
    /// Exit code of an exec of exactly `cmd` in any container (health checks, hooks).
    pub fn set_cmd_exit(&self, cmd: &[&str], code: i64) {
        self.st
            .lock()
            .unwrap()
            .exec_cmd_exit
            .insert(cmd.join(" "), code);
    }
    /// Health probes of containers whose image or `nca.alloc` label contains `pattern`
    /// answer `health` from now on (the latest matching setting wins; default healthy).
    pub fn set_health(&self, pattern: &str, health: FakeHealth) {
        let mut st = self.st.lock().unwrap();
        st.health.retain(|(p, _)| p != pattern);
        st.health.push((pattern.into(), health));
    }
    /// [`Self::set_health`] with readiness and liveness both `healthy`.
    pub fn set_healthy(&self, pattern: &str, healthy: bool) {
        self.set_health(
            pattern,
            FakeHealth {
                ready: healthy,
                live: healthy,
            },
        );
    }
    /// The `/metrics` endpoint (`ContainerRuntime::scrape_metrics`) of running containers whose
    /// image or `nca.alloc` label contains `pattern` serves `text` (Prometheus text format)
    /// from now on; `None` removes it (the latest matching setting wins; default: no endpoint,
    /// the scrape gets no answer).
    pub fn set_metrics(&self, pattern: &str, text: Option<&str>) {
        let mut st = self.st.lock().unwrap();
        st.metrics.retain(|(p, _)| p != pattern);
        if let Some(text) = text {
            st.metrics.push((pattern.into(), text.into()));
        }
    }
    pub fn set_cpu(&self, alloc: &str, milli: u64) {
        self.st.lock().unwrap().cpu.insert(alloc.into(), milli);
    }
    pub fn set_cpu_default(&self, milli: u64) {
        self.st.lock().unwrap().cpu_default = milli;
    }
    /// Memory bytes `stats` reports for the container of `alloc` (an `app/pod/n` label).
    pub fn set_memory(&self, alloc: &str, bytes: u64) {
        self.st.lock().unwrap().mem.insert(alloc.into(), bytes);
    }
    /// Memory bytes `stats` reports for every container without its own `set_memory`.
    pub fn set_memory_default(&self, bytes: u64) {
        self.st.lock().unwrap().mem_default = Some(bytes);
    }
    /// While `failing`, `stats` of containers whose `nca.alloc` label contains `pattern`
    /// answers an error, so the machine reports no usage sample for them (pods that do not
    /// report). `false` ends it.
    pub fn set_stats_failing(&self, pattern: &str, failing: bool) {
        let mut st = self.st.lock().unwrap();
        st.stats_failing.retain(|p| p != pattern);
        if failing {
            st.stats_failing.push(pattern.into());
        }
    }
    /// `stop` of a container whose image or `nca.alloc` label contains `pattern` takes `delay`
    /// before the container is gone (it stays `Running` meanwhile), as when its process traps
    /// SIGTERM, or ignores it until Docker kills it after the grace. The latest setting for a
    /// pattern wins; `Duration::ZERO` ends it.
    pub fn set_stop_delay(&self, pattern: &str, delay: Duration) {
        let mut st = self.st.lock().unwrap();
        st.stop_delays.retain(|(p, _)| p != pattern);
        st.stop_delays.push((pattern.into(), delay));
    }
    /// Containers whose image contains `image_substring` exit with `code` after `after`.
    pub fn exit_after(&self, image_substring: &str, code: i64, after: Duration) {
        self.st
            .lock()
            .unwrap()
            .exits
            .insert(image_substring.into(), (code, after));
    }
    /// Holds the next start whose container name contains `pattern`.
    pub fn hold_start(&self, pattern: &str) -> Arc<CallHold> {
        let hold = Self::new_hold(pattern);
        self.st.lock().unwrap().start_holds.push(hold.clone());
        hold
    }

    /// Holds the response after creating the next matching container.
    pub fn hold_create(&self, pattern: &str) -> Arc<CallHold> {
        let hold = Self::new_hold(pattern);
        self.st.lock().unwrap().create_holds.push(hold.clone());
        hold
    }

    /// Holds the next stats response for a matching container.
    pub fn hold_stats(&self, pattern: &str) -> Arc<CallHold> {
        let hold = Self::new_hold(pattern);
        self.st.lock().unwrap().stats_holds.push(hold.clone());
        hold
    }

    fn new_hold(pattern: &str) -> Arc<CallHold> {
        Arc::new(CallHold {
            pattern: pattern.into(),
            reached: Arc::new(Notify::new()),
            release: Arc::new(Notify::new()),
        })
    }
    /// The runtime of container `id` recorded one more line written to `stream` at `timestamp`
    /// (Unix ms). From the first such line on, `logs` of that container serves only the lines
    /// appended this way (filtered by stream and tail like Docker does), not the default line.
    pub fn append_log(&self, id: &str, stream: LogSource, timestamp: Millis, message: &str) {
        self.st
            .lock()
            .unwrap()
            .container_logs
            .entry(id.to_string())
            .or_default()
            .push(LogLine {
                timestamp,
                stream,
                message: message.to_string(),
            });
    }
    /// The container of `alloc` on any machine dies (exit 137), as if the process crashed.
    pub fn crash(&self, alloc: &str) -> usize {
        let mut st = self.st.lock().unwrap();
        let mut n = 0;
        for c in st.containers.values_mut() {
            if c.running() && c.alloc().as_deref() == Some(alloc) {
                c.state = ContainerState::Exited;
                c.exit_code = Some(137);
                n += 1;
            }
        }
        n
    }
    /// The container of `alloc` on any machine ends with `code` by itself (a program that
    /// finished while its daemon was away). Returns how many containers ended.
    pub fn exit_with(&self, alloc: &str, code: i64) -> usize {
        let mut st = self.st.lock().unwrap();
        let mut n = 0;
        for c in st.containers.values_mut() {
            if c.running() && c.alloc().as_deref() == Some(alloc) {
                c.state = ContainerState::Exited;
                c.exit_code = Some(code);
                n += 1;
            }
        }
        n
    }
    /// The machine loses power: every container on it stops (they stay, exited, and are
    /// not restarted: restart policy `no`).
    pub fn power_off(&self, machine: usize) {
        let mut st = self.st.lock().unwrap();
        for c in st.containers.values_mut() {
            if c.machine == machine && c.running() {
                c.state = ContainerState::Exited;
                c.exit_code = Some(137);
            }
        }
    }
    /// Every runtime call on `machine` fails while down (Docker unreachable).
    pub fn set_down(&self, machine: usize, down: bool) {
        let mut st = self.st.lock().unwrap();
        if down {
            st.down.insert(machine);
        } else {
            st.down.remove(&machine);
        }
    }

    // ── observations ──

    pub fn calls(&self) -> Vec<Call> {
        self.st.lock().unwrap().calls.clone()
    }
    pub fn calls_since(&self, seq: u64) -> Vec<Call> {
        self.st
            .lock()
            .unwrap()
            .calls
            .iter()
            .filter(|c| c.seq > seq)
            .cloned()
            .collect()
    }
    pub fn last_seq(&self) -> u64 {
        self.st.lock().unwrap().seq
    }
    pub fn containers(&self) -> Vec<FakeContainer> {
        self.st
            .lock()
            .unwrap()
            .containers
            .values()
            .cloned()
            .collect()
    }
    pub fn live_containers(&self) -> Vec<FakeContainer> {
        self.containers().into_iter().filter(|c| c.live()).collect()
    }
    pub fn running(&self) -> Vec<FakeContainer> {
        self.containers()
            .into_iter()
            .filter(|c| c.running())
            .collect()
    }
    pub fn running_on(&self, machine: usize) -> Vec<FakeContainer> {
        self.running()
            .into_iter()
            .filter(|c| c.machine == machine)
            .collect()
    }
    /// Running containers whose `nca.alloc` label starts with `prefix` (`"app/pod/"`).
    pub fn running_of(&self, prefix: &str) -> Vec<FakeContainer> {
        self.running()
            .into_iter()
            .filter(|c| c.alloc().is_some_and(|a| a.starts_with(prefix)))
            .collect()
    }
    /// Highest simultaneous running count ever seen for `alloc`, across all machines.
    pub fn max_running(&self, alloc: &str) -> usize {
        self.st
            .lock()
            .unwrap()
            .max_running
            .get(alloc)
            .copied()
            .unwrap_or(0)
    }

    /// Highest simultaneous running count ever seen for containers whose image reference
    /// contains `pattern` (the product pins `repo@sha256:..`, so match on the repository).
    pub fn max_running_image(&self, pattern: &str) -> usize {
        self.st
            .lock()
            .unwrap()
            .max_running_image
            .iter()
            .filter(|(k, _)| k.contains(pattern))
            .map(|(_, v)| *v)
            .max()
            .unwrap_or(0)
    }

    fn record(
        &self,
        st: &mut WorldState,
        machine: usize,
        op: Op,
        container: Option<&FakeContainer>,
    ) {
        st.seq += 1;
        let seq = st.seq;
        st.calls.push(Call {
            seq,
            at: Instant::now(),
            machine,
            op,
            container: container.map(|c| c.spec.name.clone()),
            alloc: container.and_then(|c| c.alloc()),
            generation: container.and_then(|c| c.generation()),
        });
    }
}

fn resolve_locked(st: &WorldState, image: &str) -> String {
    if let Some((_, d)) = image.split_once('@') {
        return d.to_string();
    }
    st.tags
        .get(image)
        .cloned()
        .unwrap_or_else(|| digest_of(image))
}

fn take_failure(map: &mut HashMap<String, u32>, image: &str) -> bool {
    for (k, left) in map.iter_mut() {
        if image.contains(k.as_str()) && *left > 0 {
            if *left != u32::MAX {
                *left -= 1;
            }
            return true;
        }
    }
    false
}

/// `trait ContainerRuntime` for one machine.
pub struct FakeRuntime {
    pub world: Arc<FakeWorld>,
    pub machine: usize,
}

impl FakeRuntime {
    fn check_up(&self, st: &WorldState) -> Result<()> {
        if st.down.contains(&self.machine) {
            return Err(Error::unavailable("fake docker: daemon unreachable"));
        }
        Ok(())
    }

    /// The id range of this machine's containers (`fake-<machine>-<seq>`).
    fn ids(&self) -> std::ops::Range<String> {
        format!("fake-{}-", self.machine)..format!("fake-{}.", self.machine)
    }

    /// Applies timed exits (job containers) before answering.
    fn settle(&self, st: &mut WorldState) {
        let now = nabedra_container_apps::types::now_ms();
        if st.exits.is_empty() {
            return;
        }
        let exits = st.exits.clone();
        for (_, c) in st.containers.range_mut(self.ids()) {
            if !c.running() {
                continue;
            }
            for (pat, (code, after)) in &exits {
                if c.spec.image.0.contains(pat.as_str())
                    && c.started_at
                        .is_some_and(|s| now - s >= after.as_millis() as i64)
                {
                    c.state = ContainerState::Exited;
                    c.exit_code = Some(*code);
                }
            }
        }
    }
}

#[async_trait]
impl ContainerRuntime for FakeRuntime {
    async fn resolve_image(
        &self,
        image: &ImageRef,
        auth: Option<&RegistryAuth>,
    ) -> Result<ImageDigest> {
        let mut state = self.world.st.lock().unwrap();
        self.check_up(&state)?;
        state.registry_access(self.machine, "resolve", &image.0, auth)?;
        Ok(ImageDigest(resolve_locked(&state, &image.0)))
    }

    async fn inspect_image(
        &self,
        image: &ImageRef,
        auth: Option<&RegistryAuth>,
    ) -> Result<ResolvedImage> {
        let mut state = self.world.st.lock().unwrap();
        self.check_up(&state)?;
        state.registry_access(self.machine, "inspect", &image.0, auth)?;
        let mut platforms = state.platforms.get(&image.0).cloned().unwrap_or_default();
        platforms.sort();
        platforms.dedup();
        Ok(ResolvedImage {
            digest: ImageDigest(resolve_locked(&state, &image.0)),
            platforms,
        })
    }

    async fn image_present(&self, image: &ImageRef) -> Result<bool> {
        let st = self.world.st.lock().unwrap();
        self.check_up(&st)?;
        let repo = nabedra_container_apps::docker::repository(&image.0);
        let digest = resolve_locked(&st, &image.0);
        Ok(st.images.contains(&(self.machine, repo, digest)))
    }

    async fn pull(&self, image: &ImageRef, auth: Option<&RegistryAuth>) -> Result<ImageDigest> {
        let mut st = self.world.st.lock().unwrap();
        self.check_up(&st)?;
        self.world
            .record(&mut st, self.machine, Op::Pull(image.0.clone()), None);
        st.registry_access(self.machine, "pull", &image.0, auth)?;
        if take_failure(&mut st.pull_failures, &image.0) {
            return Err(Error::unavailable(format!(
                "fake docker: pull {} failed",
                image.0
            )));
        }
        let repo = nabedra_container_apps::docker::repository(&image.0);
        let digest = resolve_locked(&st, &image.0);
        st.images.insert((self.machine, repo, digest.clone()));
        Ok(ImageDigest(digest))
    }

    async fn create(&self, spec: &ContainerSpec) -> Result<ContainerId> {
        let (id, hold) = {
            let mut st = self.world.st.lock().unwrap();
            self.check_up(&st)?;
            if st
                .containers
                .range(self.ids())
                .any(|(_, c)| c.live() && c.spec.name == spec.name)
            {
                return Err(Error::conflict(format!(
                    "fake docker: name {} in use",
                    spec.name
                )));
            }
            st.seq += 1;
            let id = format!("fake-{}-{}", self.machine, st.seq);
            let digest = Some(ImageDigest(resolve_locked(&st, &spec.image.0)));
            let c = FakeContainer {
                id: id.clone(),
                machine: self.machine,
                spec: spec.clone(),
                state: ContainerState::Created,
                exit_code: None,
                started_at: None,
                last_start_identity: None,
                digest,
                removed: false,
            };
            self.world
                .record(&mut st, self.machine, Op::Create, Some(&c));
            st.containers.insert(id.clone(), c);
            let pos = st
                .create_holds
                .iter()
                .position(|h| spec.name.contains(h.pattern.as_str()));
            (id, pos.map(|p| st.create_holds.remove(p)))
        };
        if let Some(hold) = hold {
            hold.reached.notify_one();
            hold.release.notified().await;
        }
        Ok(ContainerId(id))
    }

    async fn start(&self, id: &ContainerId) -> Result<()> {
        let hold = {
            let mut st = self.world.st.lock().unwrap();
            self.check_up(&st)?;
            let Some(c) = st.containers.get(&id.0).cloned() else {
                return Err(Error::not_found("fake docker: no such container"));
            };
            if c.removed {
                return Err(Error::not_found("fake docker: no such container"));
            }
            if take_failure(&mut st.start_failures, &c.spec.image.0) {
                self.world
                    .record(&mut st, self.machine, Op::StartFailed, Some(&c));
                if let Some(cm) = st.containers.get_mut(&id.0) {
                    cm.state = ContainerState::Exited;
                    cm.exit_code = Some(127);
                }
                return Err(Error::unavailable("fake docker: container failed to start"));
            }
            self.world
                .record(&mut st, self.machine, Op::Start, Some(&c));
            let identity = i64::try_from(st.seq).unwrap();
            if let Some(cm) = st.containers.get_mut(&id.0) {
                cm.state = ContainerState::Running;
                cm.exit_code = None;
                cm.started_at = Some(nabedra_container_apps::types::now_ms());
                cm.last_start_identity = Some(identity);
            }
            let image = c.spec.image.0.clone();
            let by_image = st
                .containers
                .values()
                .filter(|o| o.running() && o.spec.image.0 == image)
                .count();
            let e = st.max_running_image.entry(image).or_insert(0);
            *e = (*e).max(by_image);
            if let Some(alloc) = c.alloc() {
                let n = st
                    .containers
                    .values()
                    .filter(|o| o.running() && o.alloc().as_deref() == Some(alloc.as_str()))
                    .count();
                let e = st.max_running.entry(alloc).or_insert(0);
                *e = (*e).max(n);
            }
            let pos = st
                .start_holds
                .iter()
                .position(|h| c.spec.name.contains(h.pattern.as_str()));
            pos.map(|p| st.start_holds.remove(p))
        };
        if let Some(h) = hold {
            // The container runs; the daemon never hears back (killed before it persists).
            h.reached.notify_one();
            h.release.notified().await;
            return Err(Error::unavailable("fake docker: daemon killed mid-start"));
        }
        Ok(())
    }

    async fn container_started(&self, container: &ContainerStatus) -> Result<bool> {
        Ok(self.last_start_identity(&container.id).await?.is_some())
    }

    async fn last_start_identity(&self, id: &ContainerId) -> Result<Option<i64>> {
        let state = self.world.st.lock().unwrap();
        self.check_up(&state)?;
        Ok(state
            .containers
            .get(&id.0)
            .filter(|container| container.machine == self.machine && container.live())
            .ok_or_else(|| Error::not_found("fake docker: no such container"))?
            .last_start_identity)
    }

    async fn stop(&self, id: &ContainerId, _grace: Duration) -> Result<()> {
        let delay = {
            let mut st = self.world.st.lock().unwrap();
            self.check_up(&st)?;
            let Some(c) = st.containers.get(&id.0).cloned() else {
                return Err(Error::not_found("fake docker: no such container"));
            };
            self.world.record(&mut st, self.machine, Op::Stop, Some(&c));
            let alloc = c.alloc().unwrap_or_default();
            st.stop_delays
                .iter()
                .rev()
                .find(|(p, _)| c.spec.image.0.contains(p.as_str()) || alloc.contains(p.as_str()))
                .map(|(_, d)| *d)
                .filter(|d| !d.is_zero() && c.state == ContainerState::Running)
        };
        if let Some(delay) = delay {
            tokio::time::sleep(delay).await;
        }
        let mut st = self.world.st.lock().unwrap();
        self.check_up(&st)?;
        if let Some(cm) = st.containers.get_mut(&id.0) {
            if cm.state == ContainerState::Running {
                cm.state = ContainerState::Exited;
                cm.exit_code = Some(0);
            }
        }
        Ok(())
    }

    async fn remove(&self, id: &ContainerId) -> Result<()> {
        let mut st = self.world.st.lock().unwrap();
        self.check_up(&st)?;
        let Some(c) = st.containers.get(&id.0).cloned() else {
            return Err(Error::not_found("fake docker: no such container"));
        };
        if c.removed {
            return Err(Error::not_found("fake docker: no such container"));
        }
        self.world
            .record(&mut st, self.machine, Op::Remove, Some(&c));
        if let Some(cm) = st.containers.get_mut(&id.0) {
            cm.removed = true;
            cm.state = ContainerState::Exited;
        }
        Ok(())
    }

    async fn list(&self) -> Result<Vec<ContainerStatus>> {
        let mut st = self.world.st.lock().unwrap();
        self.check_up(&st)?;
        self.settle(&mut st);
        // `list` runs every reconcile pass on every machine: not recorded, to keep the log small.
        Ok(st
            .containers
            .range(self.ids())
            .map(|(_, c)| c)
            .filter(|c| c.live())
            .filter(|c| c.spec.labels.keys().any(|k| k.starts_with("nca.")))
            .map(|c| ContainerStatus {
                id: ContainerId(c.id.clone()),
                name: c.spec.name.clone(),
                labels: c.spec.labels.clone(),
                state: c.state,
                exit_code: c.exit_code,
                oom_killed: false,
                started_at: c.started_at,
                ip: c.spec.ip,
                image_digest: c.digest.clone(),
            })
            .collect())
    }

    async fn exec(&self, id: &ContainerId, cmd: &[String]) -> Result<ExecOutput> {
        let mut st = self.world.st.lock().unwrap();
        self.check_up(&st)?;
        self.settle(&mut st);
        let Some(c) = st.containers.get(&id.0).cloned() else {
            return Err(Error::not_found("fake docker: no such container"));
        };
        self.world
            .record(&mut st, self.machine, Op::Exec(cmd.to_vec()), Some(&c));
        if !c.running() {
            return Err(Error::conflict("fake docker: container is not running"));
        }
        let by_alloc = c.alloc().and_then(|a| st.exec_exit.get(&a).copied());
        let by_cmd = st.exec_cmd_exit.get(&cmd.join(" ")).copied();
        let exit_code = by_alloc.or(by_cmd).unwrap_or(0);
        Ok(ExecOutput {
            exit_code,
            stdout: format!("ran {}\n", cmd.join(" ")).into_bytes(),
            stderr: Vec::new(),
        })
    }

    async fn probe(&self, id: &ContainerId, _ip: std::net::Ipv4Addr, check: &HealthCheck) -> bool {
        if let Probe::Exec { command } = &check.probe {
            return matches!(self.exec(id, command).await, Ok(out) if out.exit_code == 0);
        }
        let st = self.world.st.lock().unwrap();
        if self.check_up(&st).is_err() {
            return false;
        }
        let Some(c) = st.containers.get(&id.0).filter(|c| c.running()) else {
            return false;
        };
        let alloc = c.alloc().unwrap_or_default();
        let health = st
            .health
            .iter()
            .rev()
            .find(|(p, _)| c.spec.image.0.contains(p.as_str()) || alloc.contains(p.as_str()))
            .map(|(_, h)| *h)
            .unwrap_or(FakeHealth {
                ready: true,
                live: true,
            });
        match &check.probe {
            Probe::Http { path, .. } if path.contains("probe=live") => health.live,
            Probe::Http { .. } => health.ready,
            _ => health.ready && health.live,
        }
    }

    async fn scrape_metrics(
        &self,
        id: &ContainerId,
        _ip: std::net::Ipv4Addr,
        _port: u16,
    ) -> Option<String> {
        let st = self.world.st.lock().unwrap();
        self.check_up(&st).ok()?;
        let c = st.containers.get(&id.0).filter(|c| c.running())?;
        let alloc = c.alloc().unwrap_or_default();
        st.metrics
            .iter()
            .rev()
            .find(|(p, _)| c.spec.image.0.contains(p.as_str()) || alloc.contains(p.as_str()))
            .map(|(_, text)| text.clone())
    }

    async fn logs(&self, id: &ContainerId, query: &LogQuery) -> Result<LogLines> {
        let mut st = self.world.st.lock().unwrap();
        self.check_up(&st)?;
        let Some(c) = st.containers.get(&id.0).cloned() else {
            return Err(Error::not_found("fake docker: no such container"));
        };
        self.world.record(&mut st, self.machine, Op::Logs, Some(&c));
        // The lines the test appended to this container, else the default line on stdout.
        let mut lines: Vec<LogLine> = match st.container_logs.get(&c.id) {
            Some(own) if !own.is_empty() => own.clone(),
            _ => st
                .log_lines
                .iter()
                .map(|l| LogLine {
                    timestamp: now_ms(),
                    stream: LogSource::Stdout,
                    message: format!("{}: {}", c.spec.name, l.trim_end_matches('\n')),
                })
                .collect(),
        };
        // `tail` counts the lines of the selected streams (the `LogQuery` contract).
        lines.retain(|l| query.wants(l.stream));
        let skip = query.tail.map_or(0, |n| lines.len().saturating_sub(n));
        Ok(Box::pin(futures_util::stream::iter(
            lines.into_iter().skip(skip).map(Ok),
        )))
    }

    async fn stats(&self, id: &ContainerId) -> Result<Usage> {
        let (cpu, hold) = {
            let mut st = self.world.st.lock().unwrap();
            self.check_up(&st)?;
            let Some(c) = st.containers.get(&id.0).cloned() else {
                return Err(Error::not_found("fake docker: no such container"));
            };
            self.world
                .record(&mut st, self.machine, Op::Stats, Some(&c));
            let alloc = c.alloc();
            if let Some(a) = &alloc {
                if st.stats_failing.iter().any(|p| a.contains(p.as_str())) {
                    return Err(Error::unavailable("fake docker: stats unavailable"));
                }
            }
            let cpu = alloc
                .as_ref()
                .and_then(|a| st.cpu.get(a).copied())
                .unwrap_or(st.cpu_default);
            let mem = alloc
                .as_ref()
                .and_then(|a| st.mem.get(a).copied())
                .or(st.mem_default)
                .unwrap_or(16 << 20);
            let pos = st
                .stats_holds
                .iter()
                .position(|h| c.spec.name.contains(h.pattern.as_str()));
            (
                (if c.running() { cpu } else { 0 }, mem),
                pos.map(|p| st.stats_holds.remove(p)),
            )
        };
        let (cpu, mem) = cpu;
        if let Some(hold) = hold {
            hold.reached.notify_one();
            hold.release.notified().await;
        }
        Ok(Usage {
            at: nabedra_container_apps::types::now_ms(),
            cpu_milli: cpu,
            memory_bytes: mem,
            rx_bytes: 0,
            tx_bytes: 0,
        })
    }
}

/// `trait HostNet`: records the block, the overlay peers and the policy each time.
#[derive(Default)]
pub struct FakeNet {
    pub ensures: Mutex<Vec<(Ipv4Net, Vec<PeerRoute>)>>,
    pub policies: Mutex<Vec<PolicySet>>,
}

impl FakeNet {
    pub fn new() -> Arc<FakeNet> {
        Arc::new(FakeNet::default())
    }
    pub fn last_peers(&self) -> Option<(Ipv4Net, Vec<PeerRoute>)> {
        self.ensures.lock().unwrap().last().cloned()
    }
    pub fn last_policy(&self) -> Option<PolicySet> {
        self.policies.lock().unwrap().last().cloned()
    }
}

#[async_trait]
impl HostNet for FakeNet {
    async fn ensure(&self, block: Ipv4Net, peers: &[PeerRoute]) -> Result<()> {
        self.ensures.lock().unwrap().push((block, peers.to_vec()));
        Ok(())
    }
    async fn apply_policy(&self, rules: &PolicySet) -> Result<()> {
        self.policies.lock().unwrap().push(rules.clone());
        Ok(())
    }
}

/// `trait Proxy`: records every full route set loaded, and (1.2.1) the stored certificates
/// given with it.
#[derive(Default)]
pub struct FakeProxy {
    pub loads: Mutex<Vec<Vec<ResolvedRoute>>>,
    pub certificate_loads: Mutex<Vec<Vec<nabedra_container_apps::proxy::LoadedCertificate>>>,
}

impl FakeProxy {
    pub fn new() -> Arc<FakeProxy> {
        Arc::new(FakeProxy::default())
    }
    pub fn last_routes(&self) -> Vec<ResolvedRoute> {
        self.loads
            .lock()
            .unwrap()
            .last()
            .cloned()
            .unwrap_or_default()
    }
    pub fn route(&self, name: &str) -> Option<ResolvedRoute> {
        self.last_routes().into_iter().find(|r| r.name == name)
    }
    /// The stored certificates given with the last load.
    pub fn last_certificates(&self) -> Vec<nabedra_container_apps::proxy::LoadedCertificate> {
        self.certificate_loads
            .lock()
            .unwrap()
            .last()
            .cloned()
            .unwrap_or_default()
    }
}

#[async_trait]
impl Proxy for FakeProxy {
    async fn load(
        &self,
        routes: &[ResolvedRoute],
        certificates: &[nabedra_container_apps::proxy::LoadedCertificate],
    ) -> Result<()> {
        self.loads.lock().unwrap().push(routes.to_vec());
        self.certificate_loads
            .lock()
            .unwrap()
            .push(certificates.to_vec());
        Ok(())
    }
}
