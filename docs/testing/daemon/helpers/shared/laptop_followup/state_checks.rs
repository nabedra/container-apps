//! Directed checks against production apply, view, scheduler and capacity implementations.
use nabedra_container_apps::local::LocalHandle;
use nabedra_container_apps::machine::view::{ViewCache, build_view};
use nabedra_container_apps::scheduler::{DigestMap, schedule};
use nabedra_container_apps::scaling::capacity::{CapacityMemory, capacity_pass};
use nabedra_container_apps::state::{CapacityCommand, RaftApplyEntry, StateStore};
use nabedra_container_apps::types::*;
use serde_json::{json, to_value};
use std::collections::{BTreeMap, BTreeSet};
use std::path::{Path, PathBuf};
use std::time::Instant;
use uuid::Uuid;

const AT: Millis = 1_800_000_000_000;
const DAY: Millis = 86_400_000;
const IMAGE: &str = "fixture/web@sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";

struct Fixture {
    db: StateStore,
    path: PathBuf,
    token: TokenId,
}

impl Fixture {
    fn new(root: &Path, name: &str) -> Self {
        let path = root.join(format!("{name}.db"));
        let fixture = Self {
            db: StateStore::open(&path).unwrap(), path, token: TokenId("fixture-enrollment".into()),
        };
        fixture.ok(Command::PutResource {
            kind: Kind::Cluster, app: None, name: "cluster".into(), expected_version: None,
            spec: to_value(ClusterSettings { id: Uuid::from_u128(123456), name: "direct-check".into(),
                pod_cidr: "10.88.0.0/16".parse().unwrap(), machine_prefix: 24 }).unwrap(),
        });
        fixture.ok(Command::PutToken { id: fixture.token.clone(), hash: vec![1; 32], role: "join".into(),
            expires_at: None, uses_left: Some(1000), scoped_role: None });
        fixture
    }

    fn apply(&self, at: Millis, command: Command, key: Option<IdempotencyKey>) -> Response {
        self.db.apply_raft_entries(&[RaftApplyEntry {
            idx: self.db.reader().applied() + 1, term: 1, membership_idx: None,
            entry: Entry { at, command, idempotency: key },
        }]).unwrap().remove(0)
    }

    fn ok(&self, command: Command) -> Outcome {
        self.apply(AT, command, None).unwrap()
    }

    fn register(&self, identity: u128, cpu: u64) -> Response {
        let quantity = Quantity { cpu_milli: cpu, memory_bytes: 8 * 1024 * 1024 * 1024, ..Quantity::default() };
        self.apply(AT, Command::RegisterMachine {
            install_id: Uuid::from_u128(identity), token: self.token.clone(),
            info: MachineInfo { hostname: format!("fixture-{identity}"), addresses: vec![],
                advertise: "127.0.0.1:7400".parse().unwrap(), architecture: "amd64".into(),
                operating_system: "linux".into(), daemon_version: "fixture".into(),
                capacity: quantity, allocatable: quantity, labels: BTreeMap::new(), cell: None, ingress: false },
        }, None)
    }

    fn join(&self, identity: u128, cpu: u64) -> MachineId {
        let Outcome::Machine { id, .. } = self.register(identity, cpu).unwrap() else { panic!("expected machine") };
        self.set(id, OperationalState::Active, Some(true));
        id
    }

    fn set(&self, id: MachineId, state: OperationalState, joined: Option<bool>) {
        self.ok(Command::SetMachineState { id, state: Some(state), reachable: Some(true), joined, labels: None });
    }

    fn install(&self, apps: Vec<App>, autoscaling: Vec<MachineAutoscaling>) {
        self.ok(Command::ApplyBlueprint { blueprint: Blueprint { apps, autoscaling, ..Blueprint::default() },
            expected_revision: None, prune: false });
    }

    fn allocation(&self, app: &str, pod: &str, index: u32, machine: MachineId) -> Response {
        let snapshot = self.db.reader().snapshot().unwrap();
        let generation = snapshot.pods.iter().find(|row| row.0 == app && row.1.name == pod).unwrap().2;
        self.apply(AT, Command::Allocate { instance: InstanceId::new(app, pod, index),
            machine, generation, digest: IMAGE.split('@').last().unwrap().into() }, None)
    }

    fn release(&self, row: &AllocationRecord) {
        self.ok(Command::Release { instance: row.instance.clone(), generation: row.generation,
            confirmed: false, allocated_at: Some(row.allocated_at) });
        self.ok(Command::Release { instance: row.instance.clone(), generation: row.generation,
            confirmed: true, allocated_at: Some(row.allocated_at) });
    }

    fn rows(&self) -> Vec<AllocationRecord> {
        self.db.reader().snapshot().unwrap().allocations
    }
}

fn workload(app: &str, pod: &str, replicas: u32, cpu: f64) -> App {
    App { name: app.into(), pods: vec![Pod { name: pod.into(), image: IMAGE.into(), replicas,
        resources: Some(Resources { cpu: Some(cpu), ..Resources::default() }), ..Pod::default() }], ..App::default() }
}

fn enrollment(f: &Fixture, check: &str) {
    for n in 1..=3 { f.join(n, 1000); }
    let before = f.db.reader().token(&f.token).unwrap().unwrap().uses_left;
    let old = f.register(4, 1000).unwrap();
    let Outcome::Machine { id, block } = old else { panic!("expected machine") };
    assert!(!f.db.reader().machine(id).unwrap().unwrap().eligible());
    if check == "REC-003" {
        assert_eq!(f.register(4, 1000).unwrap(), Outcome::Machine { id, block });
        assert_eq!(f.db.reader().token(&f.token).unwrap().unwrap().uses_left, before.map(|n| n - 1));
        f.set(id, OperationalState::Active, Some(true));
        assert!(f.db.reader().machine(id).unwrap().unwrap().eligible());
        println!("same_install=4 same_id={id} block={block} uses_charged=1 joined_and_eligible=true");
    } else {
        f.ok(Command::RemoveMachine { id, force: true });
        assert!(f.db.reader().machine(id).unwrap().is_none());
        assert!(f.register(4, 1000).is_err());
        let Outcome::Machine { id: replacement, block: reclaimed } = f.register(5, 1000).unwrap()
        else { panic!("expected replacement") };
        assert_ne!(replacement, id);
        assert_eq!(reclaimed, block);
        println!("never_joined={id} gone=true returned_install_refused=true reused_block={reclaimed} new_machine={replacement}");
    }
}

fn expire(root: &Path, f: &Fixture) {
    let peer = Fixture::new(root, "expiry-peer");
    let third = Fixture::new(root, "expiry-third");
    let stores = [f, &peer, &third];
    let append = |value| Command::AppendEvent { event_type: "fixture".into(), data: json!({"value":value}) };
    let key_for = |value, hash| IdempotencyKey { key: format!("review-{value}"), token: f.token.clone(), request_hash: vec![hash;32] };
    for store in stores {
        for value in 0..1000 {
            let key = key_for(value, 7);
            assert!(matches!(store.apply(AT, append(value), Some(key.clone())).unwrap(), Outcome::Event { .. }));
        }
        store.apply(AT+DAY-1000, Command::ExpireIdempotency, None).unwrap();
        for value in 0..1000 {
            assert!(matches!(store.apply(AT+DAY-1000, append(value), Some(key_for(value, 7))).unwrap(), Outcome::Replayed { .. }));
        }
        store.apply(AT+DAY+2000, Command::ExpireIdempotency, None).unwrap();
        for value in 0..1000 {
            let replaced = key_for(value, 8);
            assert!(store.db.reader().idempotency(&replaced.key).unwrap().is_none());
            assert!(matches!(store.apply(AT+DAY+2000, append(value+1000), Some(replaced)).unwrap(), Outcome::Event { .. }));
        }
    }
    let expected = f.db.reader().events(0, &[], 2500).unwrap();
    for store in stores {
        assert_eq!(store.db.reader().applied(), f.db.reader().applied());
        assert_eq!(store.db.reader().events(0, &[], 2500).unwrap(), expected);
    }
    println!("voter_stores=3 distinct_keys=1000 replay_before_boundary=true accepted_reuse_after_boundary=true applied_equal={} event_count={}",
             f.db.reader().applied(), expected.len());
}

fn allocations(f: &Fixture, check: &str) {
    let machine = f.join(1, if check=="RES-010" { 256 } else { 4000 });
    if check == "RES-010" {
        #[cfg(cpu_ceil_fixture)]
        {
            let exact = 4.001_f64;
            assert_eq!(cpu_request_milli(0.0),0);
            assert_eq!(cpu_request_milli(exact),4001);
            assert_eq!(cpu_request_milli(exact.next_down()),4001);
            assert_eq!(cpu_request_milli(exact.next_up()),4002);
            println!("zero_and_integer_boundary=true next_down_mcpu=4001 next_up_mcpu=4002");
        }
        f.install(vec![workload("half", "web", 3, 0.0005), workload("fraction", "web", 1, 0.0011),
                       workload("quarter", "web", 1, 0.25), workload("tiny", "web", 2, 0.0001)], vec![]);
        for (app,count) in [("half",3),("fraction",1),("quarter",1),("tiny",1)] {
            for index in 0..count { f.allocation(app,"web",index,machine).unwrap(); }
        }
        let snap = f.db.reader().snapshot().unwrap();
        let known = snap.pods.iter().map(|(app, pod, generation)|
            ((app.clone(), pod.name.clone(), *generation), IMAGE.split('@').last().unwrap().into())).collect();
        let second = InstanceId::new("tiny","web",1);
        let proposals = schedule(&snap, &known, &mut BTreeSet::new(), AT);
        assert!(!proposals.iter().any(|proposal| matches!(proposal, Command::Allocate {instance,..} if instance == &second)));
        let last = f.allocation("tiny","web",1,machine);
        println!("second_tiny_proposal_response={last:?}");
        assert!(f.rows().iter().all(|row| row.instance != InstanceId::new("tiny","web",1)));
        let mut totals: BTreeMap<String,u64> = BTreeMap::new();
        for row in f.rows() { *totals.entry(row.instance.app).or_default() += row.cpu_milli; }
        assert_eq!(totals.values().sum::<u64>(), 256);
        assert_eq!([totals["half"],totals["fraction"],totals["quarter"],totals["tiny"]],[3,2,250,1]);
        println!("capacity_mcpu=256 observed_mcpu={totals:?} first_tiny_placed=true second_tiny_refused=true scheduler_refused=true");
        return;
    }
    let mut app = workload("main","web",6,0.5);
    if check == "RES-008" { app.resources = Some(Capacity {cpu:Some(2.0),..Capacity::default()}); }
    f.install(vec![app], vec![]);
    if check == "REC-011" {
        f.set(machine, OperationalState::Cordoned, None);
        assert!(f.allocation("main","web",0,machine).is_err());
        f.set(machine, OperationalState::Active, None);
        f.allocation("main","web",0,machine).unwrap();
        assert_eq!(f.rows().len(),1);
        println!("rejected_while_cordoned=true accepted_after_active=true duplicate_allocations=0");
        return;
    }
    for i in 0..4 { f.allocation("main","web",i,machine).unwrap(); }
    assert_eq!(f.rows().iter().map(|r| r.cpu_milli).sum::<u64>(),2000);
    if check == "RES-008" {
        let fifth = f.allocation("main","web",4,machine);
        let sixth = f.allocation("main","web",5,machine);
        println!("overquota_proposal_responses={fifth:?} {sixth:?}");
        assert_eq!(f.rows().len(),4);
        println!("app_quota_mcpu=2000 machine_capacity_mcpu=4000 accepted=4 rejected=2 allocated_mcpu=2000");
        return;
    }
    for row in f.rows() { f.release(&row); }
    assert!(f.rows().is_empty());
    if check == "RES-006" {
        for i in 0..6 { f.allocation("main","web",i,machine).unwrap(); }
        assert_eq!(f.rows().iter().map(|r| r.cpu_milli).sum::<u64>(),3000);
        println!("removed=4 allocated_after_release=0 new_allocations=6 new_allocated_mcpu=3000");
    } else {
        f.allocation("main","web",0,machine).unwrap();
        let active = f.rows()[0].clone();
        let stale = active.allocated_at - 1;
        assert_eq!(f.ok(Command::Release { instance:active.instance, generation:active.generation,
            confirmed:true, allocated_at:Some(stale) }),Outcome::Ignored);
        assert_eq!(f.rows()[0].allocated_at,active.allocated_at);
        println!("stale_release_position={stale} current_position={} current_copy_preserved=true",active.allocated_at);
    }
}

fn addresses(f: &Fixture) {
    let base = f.join(1, 8000);
    f.install(vec![workload("main","web",12,0.01)], vec![]);
    for i in 0..12 { f.allocation("main","web",i,base).unwrap(); }
    for row in f.rows().into_iter().filter(|row| row.instance.ordinal < 6) { f.release(&row); }
    let mut previous = None;
    for identity in 2..32 {
        let id = f.join(identity, 1000);
        let block = f.db.reader().machine(id).unwrap().unwrap().block;
        if let Some(old) = previous { assert_eq!(block, old); }
        for ordinal in 0..6 { f.allocation("main","web",ordinal,id).unwrap(); }
        let rows=f.rows();
        assert_eq!(rows.iter().map(|r| r.ip).collect::<BTreeSet<_>>().len(),rows.len());
        assert_ne!(block,f.db.reader().machine(base).unwrap().unwrap().block);
        for row in rows.into_iter().filter(|r| r.machine==id) { f.release(&row); }
        f.ok(Command::RemoveMachine { id, force:true });
        previous = Some(block);
    }
    println!("sequential_cycles=30 observed_reused_block={} allocations_per_cycle=12 duplicate_ips=0",previous.unwrap());
}

fn provisioner(f: &Fixture, check: &str) {
    let machines:Vec<_> = (1..=3).map(|id| f.join(id, if check=="RES-023" {1} else {2000})).collect();
    f.install(vec![workload("main","web",10,0.5)],vec![MachineAutoscaling {name:"limit".into(),
        min_machines:2,max_machines:5,idle_timeout:"5s".into(),..MachineAutoscaling::default()}]);
    if check=="RES-022" {
        let busy = machines[1];
        f.allocation("main","web",0,busy).unwrap();
        let shrink = Command::Capacity { op:CapacityCommand::Terminate { id:"term".into(), autoscaling:"limit".into(),
            machine:busy,deadline:AT+10000 } };
        assert!(f.apply(AT,shrink.clone(),None).is_err());
        f.set(busy, OperationalState::Draining,None);
        assert!(f.apply(AT,shrink.clone(),None).is_err());
        f.release(&f.rows()[0]);
        assert_eq!(f.ok(shrink),Outcome::Done);
        println!("active_termination_refused=true busy_draining_termination_refused=true idle_draining_termination_accepted=true");
        return;
    }
    let mut accepted=0;
    for ordinal in 0..10 {
        let response=f.apply(AT,Command::Capacity { op:CapacityCommand::Request { id:format!("request-{ordinal}"),
            autoscaling:"limit".into(),instance:InstanceId::new("main","web",ordinal),
            token:TokenId(format!("fixture-{ordinal}")),token_hash:vec![2;32],deadline:AT+10000 } },None);
        if matches!(response,Ok(Outcome::Done)) { accepted+=1; }
    }
    assert_eq!(accepted,2);
    println!("joined=3 configured_max=5 requested=10 accepted=2 rejected_or_ignored=8");
}

fn replay(f: Fixture) {
    let mut jobs = Vec::new();
    for i in 0..64 {
        jobs.push(Command::AppendEvent { event_type:"fixture".into(),data:json!({"ordinal":i}) });
    }
    let before=f.db.reader().applied();
    let Outcome::Batch { results }=f.ok(Command::Batch { commands:jobs }) else { panic!("expected batch") };
    assert_eq!(results.len(),64);
    assert!(results.iter().all(Result::is_ok));
    let path=f.path.clone();
    drop(f);
    let restored=StateStore::open(&path).unwrap();
    assert_eq!(restored.reader().applied(),before+1);
    let events=restored.reader().events(0,&["fixture".into()],64).unwrap();
    assert_eq!(events.iter().map(|row| row.data["ordinal"].as_i64().unwrap()).collect::<Vec<_>>(),(0..64).collect::<Vec<_>>());
    println!("batch_subcommands=64 committed_boundary={} reopened_events=64 ordinal_order=true",before+1);
}

fn snapshots(root: &Path, f: &Fixture, check: &str) {
    let machines:Vec<_>=(1..=25).map(|id| f.join(id,2400)).collect();
    let sizes = if check=="SCA-006" { [1250,2500,5000] } else { [125,250,500] };
    let mut previous=0;
    let mut lengths=Vec::new();
    for count in sizes {
        f.install(vec![workload("large","web",count,0.001)],vec![]);
        let generation=f.db.reader().snapshot().unwrap().pods[0].2;
        let commands=(previous..count).map(|ordinal| Command::Allocate { instance:InstanceId::new("large","web",ordinal),
            machine:machines[(ordinal%25) as usize],generation,digest:IMAGE.split('@').last().unwrap().into() }).collect::<Vec<_>>();
        for batch in commands.chunks(64) {
            let Outcome::Batch { results }=f.ok(Command::Batch { commands:batch.to_vec() }) else { panic!("expected placements") };
            assert!(results.iter().all(Result::is_ok));
        }
        assert_eq!(f.rows().len(),count as usize);
        let path=root.join(format!("snapshot-{count}.db"));
        f.db.vacuum_into(&path).unwrap();
        let size=std::fs::metadata(path).unwrap().len();
        lengths.push(size);
        previous=count;
        println!("hosts=25 placements={count} snapshot_bytes={size}");
    }
    assert!(lengths[2]>=lengths[0] && (lengths[2] as f64)/(lengths[0] as f64)<=4.4);
    println!("size_ratio_large_to_small={:.6}",lengths[2] as f64/lengths[0] as f64);
}

fn schedule_checks(f: &Fixture) {
    let machines:Vec<_>=(1..=24).map(|id| f.join(id,2400)).collect();
    for count in [125,250,500,1000] {
        f.install(vec![workload("fleet","web",count,0.001)],vec![]);
        let snapshot=f.db.reader().snapshot().unwrap();
        let generation=snapshot.pods[0].2;
        let known=DigestMap::from([(("fleet".into(),"web".into(),generation),IMAGE.split('@').last().unwrap().into())]);
        let started=Instant::now();
        let placements=schedule(&snapshot,&known,&mut BTreeSet::new(),AT);
        let sched=started.elapsed().as_nanos();
        let started=Instant::now();
        let _capacity=capacity_pass(&snapshot,&[],&machines[..3],&CapacityMemory::default(),AT);
        let capacity=started.elapsed().as_nanos();
        let selected=placements.iter().filter(|command| matches!(command,Command::Allocate {..})).count();
        assert_eq!(selected,count as usize);
        println!("machines=24 pending={count} scheduled={selected} schedule_ns={sched} capacity_ns={capacity}");
    }
}

fn small_change(root: &Path) {
    for total in [10,100] {
        let fixture=Fixture::new(root,&format!("blueprint-{total}"));
        let apps=(0..total).map(|id| workload(&format!("app-{id}"),"web",1,0.01)).collect();
        fixture.install(apps,vec![]);
        let mut elapsed=Vec::new();
        for sample in 0..20 {
            let replicas=2+sample%2;
            let start=Instant::now();
            fixture.ok(Command::ScalePod{app:"app-0".into(),pod:"web".into(),replicas});
            elapsed.push(start.elapsed().as_nanos());
            let current=fixture.db.reader().snapshot().unwrap();
            assert_eq!(current.apps.len(),total);
            assert_eq!(current.pods.iter().find(|row|row.0=="app-0").unwrap().1.replicas,replicas);
        }
        println!("apps={total} small_scale_commands=20 apply_elapsed_ns={elapsed:?}");
    }
}

fn view_recovery(root: &Path, f: &Fixture) {
    let first=f.join(1,4000);
    f.join(2,4000);
    let mut app=workload("subject","web",2,0.01);
    app.pods[0].ports=vec![80];
    f.install(vec![app],vec![]);
    f.allocation("subject","web",0,first).unwrap();
    for row in f.rows() {
        f.ok(Command::RecordStatus {instance:row.instance,machine:row.machine,generation:row.generation,
            allocated_at:row.allocated_at,status:InstanceStatus::Ready});
    }
    let before=build_view(&f.db.reader(),first).unwrap();
    assert!(!before.endpoints.is_empty());
    let path=root.join("member.db");
    let local=LocalHandle::open(&path).unwrap();
    assert!(ViewCache::load(&local).unwrap().current().is_none());
    let mut empty=before.clone();
    empty.endpoints.clear();
    empty.endpoints_digest=0;
    ViewCache::new(None).store(&local,empty.clone()).unwrap();
    assert_eq!(*ViewCache::load(&local).unwrap().current().unwrap(),empty);
    ViewCache::new(None).store(&local,before.clone()).unwrap();
    assert_eq!(*ViewCache::load(&local).unwrap().current().unwrap(),before);
    let removed=local.conn.lock().unwrap().execute("DELETE FROM view_endpoint",[]).unwrap();
    assert_eq!(removed,before.endpoints.len());
    drop(local);
    let local=LocalHandle::open(&path).unwrap();
    let resumed=ViewCache::load(&local).unwrap();
    let stored_rows: i64=local.conn.lock().unwrap().query_row("SELECT count(*) FROM view",[],|row| row.get(0)).unwrap();
    println!("healthy_and_empty_reopen=true original_endpoints={} deleted_endpoint_rows={removed} "
             ,before.endpoints.len());
    println!("reopened_corrupt_view={} retained_on_disk_view_rows={stored_rows}",resumed.current().is_some());
    assert_eq!(stored_rows,1);
    assert!(resumed.current().is_none());
    resumed.store(&local,before.clone()).unwrap();
    assert_eq!(*ViewCache::load(&local).unwrap().current().unwrap(),before);
    let mut old=to_value(&before).unwrap();
    old.as_object_mut().unwrap().remove("endpoints_digest");
    local.conn.lock().unwrap().execute("UPDATE view SET body=?1",
                                      [serde_json::to_string(&old).unwrap()]).unwrap();
    assert_eq!(*ViewCache::load(&local).unwrap().current().unwrap(),before);
    println!("full_replacement_reopened=true legacy_inline_digest_normalized=true");
}

fn view_checks(f: &Fixture) {
    let first=f.join(1,4000);
    let second=f.join(2,4000);
    let third=f.join(3,4000);
    let mut a=workload("subject","web",1,0.01);
    a.connections.push(Connection {source:"subject".into(),target:"reachable".into(),ports:vec![80],..Connection::default()});
    let mut b=workload("reachable","web",10,0.01);
    b.pods[0].ports=vec![80];
    f.install(vec![a,b,workload("unrelated","web",100,0.01)],vec![]);
    f.allocation("subject","web",0,first).unwrap();
    for i in 0..10 { f.allocation("reachable","web",i,second).unwrap(); }
    let before=build_view(&f.db.reader(),first).unwrap();
    for i in 0..100 { f.allocation("unrelated","web",i,third).unwrap(); }
    let after=build_view(&f.db.reader(),first).unwrap();
    let without_revision=|view| {
        let mut value=to_value(view).unwrap();
        for name in ["position","applied","index","idx","revision"] { value.as_object_mut().unwrap().remove(name); }
        value
    };
    let before=without_revision(before);
    let after=without_revision(after);
    let before_size=serde_json::to_vec(&before).unwrap().len();
    let after_size=serde_json::to_vec(&after).unwrap().len();
    assert!(after_size as f64 <= 1.02 * before_size as f64);
    assert!(!serde_json::to_string(&after).unwrap().contains("unrelated"));
    println!("host_count=3 reachable_instances=10 unrelated_instances_added=100 before_bytes={before_size} after_bytes={after_size} unrelated_entries=0");
}

fn cursor(f: &Fixture) {
    for ordinal in 0..2000 {
        f.ok(Command::AppendEvent { event_type:"fixture".into(),data:json!({"ordinal":ordinal}) });
    }
    let start = f.db.reader().events(0, &["fixture".into()],1).unwrap()[0].seq - 1;
    for (offset,ordinal) in [0,311,1500].into_iter().enumerate() {
        let previous = start + ordinal;
        let page=f.db.reader().events(previous,&["fixture".into()],7).unwrap();
        assert_eq!(page.len(),7);
        assert_eq!(page[0].data["ordinal"].as_i64(),Some(ordinal as i64));
        assert!(page.windows(2).all(|pair|pair[0].seq+1==pair[1].seq));
        println!("probe={offset} cursor={previous} page=7 first={} last={}",page[0].seq,page[6].seq);
    }
}

fn main() {
    let mut args=std::env::args().skip(1);
    let check=args.next().expect("rubric ID");
    let root=PathBuf::from(args.next().expect("empty scratch directory"));
    let fixture=Fixture::new(&root,"primary");
    match check.as_str() {
        "REC-003"|"REC-010" => enrollment(&fixture,&check),
        "REC-006" => replay(fixture),
        "REC-017" => view_recovery(&root,&fixture),
        "RES-005" => expire(&root,&fixture),
        "REC-011"|"RES-006"|"RES-008"|"RES-010"|"RES-016" => allocations(&fixture,&check),
        "RES-017" => addresses(&fixture),
        "RES-022"|"RES-023" => provisioner(&fixture,&check),
        "RES-002"|"SCA-006" => snapshots(&root,&fixture,&check),
        "SCA-009" => small_change(&root),
        "SCA-011" => schedule_checks(&fixture),
        "SCA-014" => view_checks(&fixture),
        "SCA-017" => cursor(&fixture),
        _ => panic!("unknown case {check}"),
    }
}
