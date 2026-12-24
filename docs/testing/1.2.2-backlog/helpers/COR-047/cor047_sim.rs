//! COR-047, the part on the I/O-free scheduler core. A test module of `state::read` (added to a copy of the
//! tree by `scheduler-core.patch`, never to the product; this file is the same text as the patch's new file).
//!
//! It builds `ClusterSnapshot` values by hand and calls `scheduler::schedule`, `scheduler::pending` and
//! `scheduler::unplaced` (the same pass the leader runs, no I/O), and it makes the snapshot's `image_platforms`
//! with the real `read::platforms_from` over a `resolved_images` document in the deploy package's form, so that the
//! way the daemon reads an image's architectures is the product's.
//!
//! Fixed before the first run (the record: 5 machines of `amd64` and `arm64`, images amd64-only, arm64-only or
//! multi-arch, 2,000 seeds, every placement matches the image's architectures, seeds where nothing qualifies leave the
//! pod pending, at least 100 of them):
//!
//! S1  Seeds 1..=2000 (`COR047_SEEDS` may lower the count for a smoke run; the judged run uses 2000). A seed has
//!     5 machines, all eligible, with ample room; each machine's architecture is amd64 or arm64 (a seed is all amd64
//!     in a quarter of the cases, all arm64 in a quarter, random per machine in the rest; the machine states its
//!     architecture as `facts.arch` or as the raw `x86_64`/`aarch64`/`amd64`/`arm64` of its info), and 1 to 4 apps of
//!     one pod each, 1 to 4 replicas, each app's image amd64-only (`linux/amd64`), arm64-only (`linux/arm64`) or
//!     multi-arch (both). The test `cor047_registry_names_the_platforms` runs these.
//! S2  Five phases per seed, each settled by passes of `schedule` (each `Allocate` becomes a ready row, the older
//!     generation's row of that instance goes, as the cluster reconciler does): 1 deploy (generation 1), 2 scale up
//!     (replicas + 1 to 3), 3 rollout (generation 2, a surge beside the old copy), 4 restart (generation 3, the
//!     same shape), 5 stop (every row gone and not one `Allocate` for a stopped app), then start (all placed again).
//! S3  Every `Allocate` of every pass of every phase goes to a machine whose architecture the image supports.
//!     Failing it for one placement fails the seed.
//! S4  After each settled phase: an instance whose image supports the architecture of at least one of the 5 machines
//!     has a row at the current generation (placed, so a pod is not pending without cause); an instance whose image
//!     supports none has no row, is listed by `scheduler::pending`, and its `scheduler::unplaced` reason is
//!     `no machine has an architecture its image supports (<the image's architecture>)`. That is the "nothing
//!     qualifies" case; a seed with at least one such app at deploy is a "pending seed", and at least 100 of the
//!     2,000 seeds must be pending seeds (non-vacuous). Both architectures must have received amd64-only, arm64-only
//!     and multi-arch placements across the run.
//!
//! U1..U3 (beyond the record's count, the 1.2.2 fix): `cor047_registry_names_nothing` makes every image an
//!     "OCI single manifest" one, whose registry answer names no platform (the pin has no `platforms`), with a true
//!     architecture amd64 or arm64. The scheduler cannot know it before a machine read it: a placement on a machine
//!     of the other architecture is answered by the machine with `PlatformMismatch::message()` (the product's own
//!     text; this model replays the machine's comparison, which needs a Docker and cannot run here), the voters'
//!     `RecordImagePlatform` is the insert `INSERT OR IGNORE INTO image_platform` of `state/alloc.rs` on an
//!     in-memory table, and `platforms_from` then gives the learned architectures.
//!     U1 a refused placement creates no row (no container) and is followed by placements that match the true
//!     architecture only; U2 after the first refusal of a digest no later placement of that digest goes to a machine
//!     of the other architecture (no refusal after learning), in any of the five phases; U3 the S4 expectation holds
//!     after learning (pending with the reason when no machine has the true architecture, placed when one has).
//!
//! Output: one line per statistic, `FAILED` lines for the first failing seeds; the tests fail when any seed fails.

use crate::scheduler;
use crate::state::ClusterSnapshot;
use crate::types::*;
use std::collections::{BTreeMap, BTreeSet};

struct Rng(u64);
impl Rng {
    fn new(seed: u64) -> Rng {
        Rng(seed.wrapping_mul(0x9E37_79B9_7F4A_7C15) | 1)
    }
    fn next(&mut self) -> u64 {
        let mut x = self.0;
        x ^= x >> 12;
        x ^= x << 25;
        x ^= x >> 27;
        self.0 = x;
        x.wrapping_mul(0x2545_F491_4F6C_DD1D)
    }
    fn below(&mut self, n: u64) -> u64 {
        self.next() % n
    }
}

#[derive(Clone, Copy, PartialEq, Eq, Debug, PartialOrd, Ord)]
enum Kind {
    AmdOnly,
    ArmOnly,
    Multi,
    OciAmd,
    OciArm,
}

impl Kind {
    /// The architectures the image runs on (the truth).
    fn archs(self) -> &'static [&'static str] {
        match self {
            Kind::AmdOnly | Kind::OciAmd => &["amd64"],
            Kind::ArmOnly | Kind::OciArm => &["arm64"],
            Kind::Multi => &["amd64", "arm64"],
        }
    }
    /// Whether the registry answer names the platforms.
    fn named(self) -> bool {
        matches!(self, Kind::AmdOnly | Kind::ArmOnly | Kind::Multi)
    }
}

struct AppSpec {
    name: String,
    kind: Kind,
    replicas: u32,
    generation: u64,
    stopped: bool,
    image: String,
    digest: ImageDigest,
    raw: String,
}

struct World {
    machines: Vec<MachineRecord>,
    arch: BTreeMap<MachineId, &'static str>,
    apps: Vec<AppSpec>,
    rows: Vec<AllocationRecord>,
    db: rusqlite::Connection,
    next_row: u64,
}

fn machine(id: u64, arch: &'static str, form: u64) -> MachineRecord {
    let raw = match (arch, form % 3) {
        ("amd64", 1) => "x86_64",
        ("arm64", 1) => "aarch64",
        (a, _) => a,
    };
    let big = Quantity {
        cpu_milli: 64_000,
        memory_bytes: 256 << 30,
        disk_bytes: 4 << 40,
        gpu: 0,
    };
    MachineRecord {
        id: MachineId(id),
        install_id: uuid::Uuid::nil(),
        info: MachineInfo {
            hostname: format!("m{id}"),
            addresses: Vec::new(),
            advertise: "127.0.0.1:7400".parse().unwrap(),
            architecture: raw.into(),
            operating_system: "linux".into(),
            daemon_version: "sim".into(),
            capacity: big,
            allocatable: big,
            facts: MachineFacts {
                arch: (form % 3 == 0).then(|| arch.to_string()),
                ..MachineFacts::default()
            },
            reserve: Default::default(),
            labels: Default::default(),
            cell: None,
            ingress: false,
        },
        state: OperationalState::Active,
        reachable: true,
        joined: true,
        token: None,
        block: format!("10.4.{id}.0/24").parse().unwrap(),
        changed_at: 1,
    }
}

fn make_world(seed: u64, kinds: &[Kind], rng: &mut Rng) -> World {
    let mode = rng.below(4);
    let mut machines = Vec::new();
    let mut arch = BTreeMap::new();
    for id in 1..=5u64 {
        let a: &'static str = match mode {
            0 => "amd64",
            1 => "arm64",
            _ => {
                if rng.below(2) == 0 {
                    "amd64"
                } else {
                    "arm64"
                }
            }
        };
        let m = machine(id, a, rng.below(3));
        arch.insert(m.id, a);
        machines.push(m);
    }
    let db = rusqlite::Connection::open_in_memory().unwrap();
    db.execute(
        "CREATE TABLE image_platform (digest TEXT PRIMARY KEY, platform TEXT NOT NULL)",
        [],
    )
    .unwrap();
    let mut apps = Vec::new();
    for n in 0..(1 + rng.below(4)) {
        let kind = kinds[rng.below(kinds.len() as u64) as usize];
        let name = format!("app{n}");
        let image = format!("reg/{name}:1");
        let hex = format!("{:064x}", ((seed as u128) << 16) | (n as u128 + 1));
        let reference = format!("reg/{name}@sha256:{hex}");
        let pin = if kind.named() {
            serde_json::json!({"ref": reference, "platforms": kind.archs().iter().map(|a| format!("linux/{a}")).collect::<Vec<_>>()})
        } else {
            serde_json::json!({"ref": reference})
        };
        apps.push(AppSpec {
            name,
            kind,
            replicas: 1 + rng.below(4) as u32,
            generation: 1,
            stopped: false,
            digest: ImageDigest(format!("sha256:{hex}")),
            raw: serde_json::json!({ (image.clone()): pin }).to_string(),
            image,
        });
    }
    World {
        machines,
        arch,
        apps,
        rows: Vec::new(),
        db,
        next_row: 1,
    }
}

fn snapshot(w: &World) -> ClusterSnapshot {
    let mut snap = ClusterSnapshot {
        applied: 1,
        revision: 1,
        machines: w.machines.clone(),
        allocations: w.rows.clone(),
        ..ClusterSnapshot::default()
    };
    for a in &w.apps {
        snap.apps.push(App {
            name: a.name.clone(),
            stopped: a.stopped,
            ..App::default()
        });
        snap.pods.push((
            a.name.clone(),
            Pod {
                name: "main".into(),
                image: a.image.clone(),
                replicas: a.replicas,
                ..Pod::default()
            },
            a.generation,
        ));
        // `read::image_platforms`: an app with no entry has no restriction.
        let p = super::platforms_from(&w.db, &a.raw).unwrap();
        if !p.is_empty() {
            snap.image_platforms.insert(a.name.clone(), p);
        }
    }
    snap
}

fn digests(w: &World) -> scheduler::DigestMap {
    let mut d = BTreeMap::new();
    for a in &w.apps {
        for g in 1..=a.generation {
            d.insert((a.name.clone(), "main".to_string(), g), a.digest.clone());
        }
    }
    d
}

#[derive(Default)]
struct Stats {
    seeds: u64,
    pending_seeds: u64,
    placements: u64,
    by_kind_arch: BTreeMap<(Kind, &'static str), u64>,
    instance_checks: u64,
    instances_placed: u64,
    instances_pending: u64,
    pending_reason_checked: u64,
    stopped_allocates: u64,
    refusals: u64,
    refused_seeds: u64,
    refused_by_message: u64,
    learned: u64,
    failed_seeds: u64,
    failures: Vec<String>,
}

struct Ctx<'a> {
    seed: u64,
    st: &'a mut Stats,
    ok: bool,
    /// digests a machine has refused (learned), by `digest`.
    learned: BTreeSet<String>,
}

impl Ctx<'_> {
    fn fail(&mut self, what: String) {
        self.ok = false;
        if self.st.failures.len() < 12 {
            self.st.failures.push(format!("seed {}: {what}", self.seed));
        } else if self.st.failures.len() == 12 {
            self.st.failures.push("... (further failures not listed)".into());
        }
    }
}

/// Passes of the scheduler until one places nothing. Each placement is judged (S3 or U1, U2).
fn settle(w: &mut World, cx: &mut Ctx<'_>, phase: &str) {
    for _ in 0..24 {
        let snap = snapshot(w);
        let cmds = scheduler::schedule(&snap, &digests(w), 0);
        let allocs: Vec<(InstanceId, MachineId, u64, ImageDigest)> = cmds
            .iter()
            .filter_map(|c| match c {
                Command::Allocate {
                    instance,
                    machine,
                    generation,
                    digest,
                } => Some((instance.clone(), *machine, *generation, digest.clone())),
                _ => None,
            })
            .collect();
        if allocs.is_empty() {
            return;
        }
        // What the cluster knew when this pass was decided (U2 judges against it).
        let known_at_pass = cx.learned.clone();
        for (instance, machine, generation, digest) in allocs {
            let app = w.apps.iter().find(|a| a.name == instance.app).unwrap();
            let kind = app.kind;
            let have = w.arch[&machine];
            cx.st.placements += 1;
            *cx.st.by_kind_arch.entry((kind, have)).or_default() += 1;
            if app.stopped {
                cx.st.stopped_allocates += 1;
                cx.fail(format!("{phase}: an Allocate for the stopped {instance}"));
            }
            let matches = kind.archs().contains(&have);
            if kind.named() {
                // S3
                if !matches {
                    cx.fail(format!(
                        "{phase}: {instance} ({kind:?}, supports {:?}) placed on machine {machine} of {have}",
                        kind.archs()
                    ));
                }
            } else if !matches {
                // U1: the machine reads the image's platform and creates nothing.
                let truth = format!("linux/{}", kind.archs()[0]);
                let message = crate::machine::facts::PlatformMismatch {
                    image: truth.clone(),
                    machine: format!("linux/{have}"),
                }
                .message();
                cx.st.refusals += 1;
                match crate::machine::facts::PlatformMismatch::parse(&message) {
                    Some(p) if p == truth => cx.st.refused_by_message += 1,
                    other => cx.fail(format!("{phase}: the refusal message does not parse back: {other:?}")),
                }
                // U2: a refusal after the digest was learned is a placement on the wrong architecture.
                if known_at_pass.contains(&digest.0) {
                    cx.fail(format!(
                        "{phase}: {instance} placed on machine {machine} of {have} after the platform {truth} of {} was learned",
                        digest.0
                    ));
                }
                let changed = w
                    .db
                    .execute(
                        "INSERT OR IGNORE INTO image_platform (digest, platform) VALUES (?1, ?2)",
                        rusqlite::params![digest.0, truth],
                    )
                    .unwrap();
                if changed > 0 {
                    cx.st.learned += 1;
                    cx.learned.insert(digest.0.clone());
                }
                continue; // no container, no row
            }
            let at = w.next_row;
            w.next_row += 1;
            w.rows.retain(|r| !(r.instance == instance && r.generation < generation));
            w.rows.push(AllocationRecord {
                instance,
                machine,
                generation,
                state: AllocationState::Active,
                status: CommittedStatus::Ready,
                cpu_milli: 0,
                memory_bytes: 0,
                digest,
                ip: std::net::Ipv4Addr::new(10, 4, machine.0 as u8, 2 + (at % 200) as u8),
                changed_at: at,
                allocated_at: at,
            });
        }
    }
    cx.fail(format!("{phase}: the scheduler did not come to rest in 24 passes"));
}

/// S4 / U3 after a settled phase.
fn judge(w: &World, cx: &mut Ctx<'_>, phase: &str) {
    let snap = snapshot(w);
    let pending: BTreeSet<InstanceId> = scheduler::pending(&snap).into_iter().collect();
    for a in &w.apps {
        if a.stopped {
            continue;
        }
        let qualifies = w.machines.iter().any(|m| a.kind.archs().contains(&w.arch[&m.id]));
        let reasons: BTreeMap<InstanceId, String> = scheduler::unplaced(&snap, &a.name, "main", None)
            .into_iter()
            .map(|u| (u.instance, u.reason))
            .collect();
        for ordinal in 0..a.replicas {
            let i = InstanceId::new(a.name.clone(), "main", ordinal);
            let has = w.rows.iter().any(|r| r.instance == i && r.generation == a.generation);
            cx.st.instance_checks += 1;
            if qualifies {
                cx.st.instances_placed += 1;
                if !has {
                    cx.fail(format!("{phase}: {i} ({:?}) has a machine it runs on but no row", a.kind));
                }
            } else {
                cx.st.instances_pending += 1;
                let want = format!(
                    "no machine has an architecture its image supports ({})",
                    a.kind.archs().join(" or ")
                );
                if has {
                    cx.fail(format!("{phase}: {i} ({:?}) has a row though no machine has its architecture", a.kind));
                } else if !pending.contains(&i) {
                    cx.fail(format!("{phase}: {i} is not listed pending"));
                } else if reasons.get(&i).map(String::as_str) != Some(want.as_str()) {
                    cx.fail(format!("{phase}: {i} pending reason {:?}, wanted {want:?}", reasons.get(&i)));
                } else {
                    cx.st.pending_reason_checked += 1;
                }
            }
        }
    }
}

fn run_seed(seed: u64, kinds: &[Kind], st: &mut Stats) {
    let mut rng = Rng::new(seed);
    let mut w = make_world(seed, kinds, &mut rng);
    let before = st.refusals;
    let mut cx = Ctx {
        seed,
        st,
        ok: true,
        learned: BTreeSet::new(),
    };
    // Whether some app of this seed has no machine at all that supports it.
    let nothing_qualifies = w
        .apps
        .iter()
        .any(|a| !w.machines.iter().any(|m| a.kind.archs().contains(&w.arch[&m.id])));
    // 1 deploy
    settle(&mut w, &mut cx, "deploy");
    judge(&w, &mut cx, "deploy");
    // 2 scale up
    for a in &mut w.apps {
        a.replicas += 1 + rng.below(3) as u32;
    }
    settle(&mut w, &mut cx, "scale up");
    judge(&w, &mut cx, "scale up");
    // 3 rollout
    for a in &mut w.apps {
        a.generation += 1;
    }
    settle(&mut w, &mut cx, "rollout");
    judge(&w, &mut cx, "rollout");
    // 4 restart
    for a in &mut w.apps {
        a.generation += 1;
    }
    settle(&mut w, &mut cx, "restart");
    judge(&w, &mut cx, "restart");
    // 5 stop: every row goes, nothing is allocated for a stopped app
    for a in &mut w.apps {
        a.stopped = true;
    }
    w.rows.clear();
    settle(&mut w, &mut cx, "stop");
    for a in &mut w.apps {
        a.stopped = false;
    }
    settle(&mut w, &mut cx, "start");
    judge(&w, &mut cx, "start");
    cx.st.seeds += 1;
    if nothing_qualifies {
        cx.st.pending_seeds += 1;
    }
    if cx.st.refusals > before {
        cx.st.refused_seeds += 1;
    }
    if !cx.ok {
        cx.st.failed_seeds += 1;
    }
}

fn seeds() -> u64 {
    std::env::var("COR047_SEEDS")
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(2000)
}

fn report(tag: &str, s: &Stats) {
    println!("COR047 {tag} seeds run: {}", s.seeds);
    println!("COR047 {tag} seeds in which no machine supports some app's image (pending seeds): {}", s.pending_seeds);
    println!("COR047 {tag} Allocate commands judged: {}", s.placements);
    for ((k, a), n) in &s.by_kind_arch {
        println!("COR047 {tag}   {k:?} placed on {a}: {n}");
    }
    println!(
        "COR047 {tag} instance checks after settled phases: {} ({} with a machine that supports the image, all placed; {} with none, all pending with the reason: {})",
        s.instance_checks, s.instances_placed, s.instances_pending, s.pending_reason_checked
    );
    println!("COR047 {tag} Allocate commands for a stopped app: {}", s.stopped_allocates);
    println!(
        "COR047 {tag} machine refusals (no container created): {} in {} seeds; parsed back from the product's message: {}; platforms learned: {}",
        s.refusals, s.refused_seeds, s.refused_by_message, s.learned
    );
    for f in &s.failures {
        println!("COR047 FAILED {f}");
    }
    println!("COR047 {tag} seeds failing: {} of {}", s.failed_seeds, s.seeds);
}

#[test]
fn cor047_registry_names_the_platforms() {
    let mut s = Stats::default();
    for seed in 1..=seeds() {
        run_seed(seed, &[Kind::AmdOnly, Kind::ArmOnly, Kind::Multi], &mut s);
    }
    report("A", &s);
    let both = |k: Kind| (s.by_kind_arch.get(&(k, "amd64")).copied().unwrap_or(0) > 0, s.by_kind_arch.get(&(k, "arm64")).copied().unwrap_or(0) > 0);
    println!("COR047 A multi placed on (amd64, arm64): {:?}", both(Kind::Multi));
    assert_eq!(s.failed_seeds, 0, "{} seeds failed", s.failed_seeds);
    assert!(s.pending_seeds >= 100 || seeds() < 2000, "only {} pending seeds", s.pending_seeds);
    assert_eq!(both(Kind::Multi), (true, true));
    assert!(s.by_kind_arch.get(&(Kind::AmdOnly, "amd64")).copied().unwrap_or(0) > 0);
    assert!(s.by_kind_arch.get(&(Kind::ArmOnly, "arm64")).copied().unwrap_or(0) > 0);
}

#[test]
fn cor047_registry_names_nothing() {
    let mut s = Stats::default();
    for seed in 1..=seeds() {
        run_seed(seed, &[Kind::OciAmd, Kind::OciArm], &mut s);
    }
    report("U", &s);
    assert_eq!(s.failed_seeds, 0, "{} seeds failed", s.failed_seeds);
    assert!(s.refusals > 0, "no placement was ever refused: vacuous");
}
