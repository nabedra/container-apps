//! Manual membership rubric fixtures driven by the T2 simulated wire and real core.

use super::*;
use nabedra_container_apps::swim::{MembershipFixture, SYNC_PAGE_MAX};
use std::collections::HashMap;
use std::time::Instant;

const TICKS_PER_PERIOD: u64 = PERIOD_MS / TICK_MS;
const SEEDS: std::ops::Range<u64> = 1301..1321;

#[derive(Default)]
struct JoinObservation {
    node: usize,
    started: u64,
    cursor: Option<MachineId>,
    pulls: BTreeMap<u64, usize>,
    largest_page: usize,
    no_news: Option<u64>,
    late_pulls: usize,
}

#[derive(Default)]
pub(super) struct Observation {
    measure_probes: bool,
    record_new_probes: bool,
    probe_messages: HashMap<ProbeTag, usize>,
    probes_to_crashed: usize,
    message_kinds: [usize; 5],
    measure_suspicions: bool,
    suspicions: HashMap<(usize, MachineId), (u64, u64)>,
    suspects_raised: usize,
    suspects_refuted: usize,
    suspects_late_refuted: usize,
    removals_of_live: usize,
    without_death_gossip: bool,
    join: Option<JoinObservation>,
}

impl Observation {
    pub(super) fn on_send(
        &mut self,
        tick: u64,
        from: usize,
        to: usize,
        alive: &[bool],
        tag: Option<ProbeTag>,
        message: &mut Message,
    ) {
        if self.without_death_gossip {
            let events = match message {
                Message::Ping { updates, .. }
                | Message::Ack { updates, .. }
                | Message::PingReq { updates, .. } => updates,
                Message::SyncPage { members, .. } => members,
                Message::SyncReq { .. } => return,
            };
            events.retain(|member| member.liveness != Liveness::Dead);
        }
        if self.measure_probes {
            if self.record_new_probes {
                let kind = match message {
                    Message::Ping { .. } => 0,
                    Message::Ack { .. } => 1,
                    Message::PingReq { .. } => 2,
                    Message::SyncReq { .. } => 3,
                    Message::SyncPage { .. } => 4,
                };
                self.message_kinds[kind] += 1;
            }
            if let Some(tag) = tag {
                if self.record_new_probes
                    && matches!(message, Message::Ping { .. })
                    && tag.0 == from
                {
                    if let std::collections::hash_map::Entry::Vacant(entry) =
                        self.probe_messages.entry(tag)
                    {
                        entry.insert(0);
                        self.probes_to_crashed += usize::from(!alive[to]);
                    }
                }
                if let Some(messages) = self.probe_messages.get_mut(&tag) {
                    *messages += 1;
                }
            }
        }
        if let (Some(join), Message::SyncReq { after, .. }) = (&mut self.join, message) {
            if join.node == from {
                join.cursor = *after;
                let period = (tick - join.started).div_ceil(TICKS_PER_PERIOD);
                *join.pulls.entry(period).or_default() += 1;
                join.late_pulls += usize::from(join.no_news.is_some());
            }
        }
    }

    pub(super) fn on_receive(&mut self, tick: u64, to: usize, node: &Swim, message: &Message) {
        let Some(join) = &mut self.join else { return };
        let Message::SyncPage { after, members, .. } = message else {
            return;
        };
        if to != join.node || *after != join.cursor {
            return;
        }
        join.largest_page = join.largest_page.max(members.len());
        let teaches_member = members
            .iter()
            .any(|member| member.liveness == Liveness::Alive && node.liveness(member.id).is_none());
        if !teaches_member {
            join.no_news.get_or_insert(tick);
        }
    }

    pub(super) fn on_change(
        &mut self,
        tick: u64,
        observer: usize,
        member: &Member,
        alive: &[bool],
    ) {
        let subject = (member.id.0 - 1) as usize;
        if matches!(member.liveness, Liveness::Dead | Liveness::Left) && alive[subject] {
            self.removals_of_live += 1;
        }
        let key = (observer, member.id);
        match member.liveness {
            Liveness::Suspect if self.measure_suspicions => {
                self.suspicions.insert(key, (member.incarnation, tick));
                self.suspects_raised += 1;
            }
            Liveness::Alive => {
                if let Some((old, raised)) = self.suspicions.remove(&key) {
                    if self.measure_suspicions && member.incarnation > old {
                        let deadline =
                            raised + u64::from(sim_cfg().suspicion_periods) * TICKS_PER_PERIOD;
                        if tick <= deadline {
                            self.suspects_refuted += 1;
                        } else {
                            self.suspects_late_refuted += 1;
                        }
                    }
                }
            }
            _ => {}
        }
    }
}

fn fail(failures: &mut Vec<String>, passed: bool, label: String) {
    if !passed {
        failures.push(label);
    }
}

fn configure(sim: &mut Sim, fixture: MembershipFixture) {
    for node in &mut sim.nodes {
        node.set_membership_fixture(fixture);
    }
}

fn traffic(
    size: usize,
    seed: u64,
    loss: f64,
    helpers: usize,
    fixture: MembershipFixture,
) -> (f64, usize, usize) {
    let start = Instant::now();
    let mut sim = Sim::with_config(
        size,
        seed,
        SwimConfig {
            indirect_probes: helpers,
            ..sim_cfg()
        },
    );
    configure(&mut sim, fixture);
    sim.loss = loss;
    sim.periods(5);
    let before = sim.sent;
    sim.review = Some(Observation {
        measure_probes: true,
        record_new_probes: true,
        ..Default::default()
    });
    sim.periods(20);
    let mut rng = Rng::new(seed ^ 0x9ceb41);
    let mut crashed = std::collections::BTreeSet::new();
    while crashed.len() < 10 {
        crashed.insert(rng.below(size as u64) as usize);
    }
    for index in &crashed {
        sim.alive[*index] = false;
    }
    sim.periods(30);
    let total = sim.sent - before;
    let rate = total as f64 / (size * 50) as f64;
    sim.review.as_mut().unwrap().record_new_probes = false;
    sim.periods(3);
    let review = sim.review.take().unwrap();
    let max = review.probe_messages.values().copied().max().unwrap_or(0);
    let to_crashed = review.probes_to_crashed;
    let [ping, ack, ping_req, sync_req, sync_page] = review.message_kinds;
    assert_eq!(ping + ack + ping_req + sync_req + sync_page, total as usize);
    println!(
        "SCA-001 n={size} seed={seed} loss={loss:.2} k={helpers} mean={rate:.5} max_probe={max} crashed_targets={to_crashed} ping={ping} ack={ack} ping_req={ping_req} sync_req={sync_req} sync_page={sync_page} wall_ms={}",
        start.elapsed().as_millis()
    );
    (rate, max, to_crashed)
}

#[test]
#[ignore = "manual four-CPU membership review"]
fn sca001_membership_traffic() {
    let mut failures = Vec::new();
    for (loss, helpers) in [(0.0, 3), (0.20, 3), (0.20, 1)] {
        let mut totals = BTreeMap::new();
        let sizes: &[usize] = if helpers == 3 { &[200, 2000] } else { &[2000] };
        let bound = 2 + 4 * helpers;
        for &size in sizes {
            for seed in SEEDS {
                let (rate, maximum, to_crashed) =
                    traffic(size, seed, loss, helpers, MembershipFixture::default());
                *totals.entry(size).or_insert(0.0) += rate;
                fail(
                    &mut failures,
                    rate <= bound as f64 && maximum <= bound && to_crashed >= 100,
                    format!("n={size}, loss={loss}, k={helpers}, seed={seed}"),
                );
            }
        }
        if helpers == 3 {
            let ratio = totals[&2000] / totals[&200];
            println!("SCA-001 loss={loss} ratio={ratio:.5}");
            fail(
                &mut failures,
                ratio <= 1.05,
                format!("candidate ratio loss={loss}"),
            );
        }
    }
    println!("SCA-001 control=duplicate-direct-at-timeout");
    let duplicate = MembershipFixture {
        duplicate_direct_ping: true,
        ..Default::default()
    };
    let (_, maximum, _) = traffic(2000, SEEDS.start, 0.0, 3, duplicate);
    fail(
        &mut failures,
        maximum >= 15,
        "negative duplicate direct ping".to_string(),
    );
    println!("SCA-001 control=logarithmic-probe-width");
    let volume = |size: usize| {
        let width = size.next_power_of_two().ilog2() as usize;
        let fixture = MembershipFixture {
            extra_regular_probes: width - 1,
            ..Default::default()
        };
        traffic(size, SEEDS.start, 0.0, 3, fixture).0
    };
    let ratio = volume(2000) / volume(200);
    println!("SCA-001 control_width_ratio={ratio:.5}");
    fail(
        &mut failures,
        ratio > 1.05,
        "negative logarithmic width".to_string(),
    );
    assert!(failures.is_empty(), "SCA-001 failures: {failures:?}");
}

fn crash_detection(n: usize, loss: f64, seed: u64, without_gossip: bool) -> (bool, Option<u64>) {
    let start = Instant::now();
    let mut sim = Sim::new(n, seed);
    sim.loss = loss;
    sim.periods(10);
    let mut random = Rng::new(seed ^ 0x32119a);
    let mut remaining: Vec<usize> = (0..n).collect();
    let mut rejected = Vec::new();
    let (index, id) = loop {
        if remaining.is_empty() {
            println!(
                "SCA-002 n={n} loss={loss:.2} seed={seed} no_gossip={without_gossip} all_live_precondition=false rejected={rejected:?}"
            );
            return (false, None);
        }
        let index = remaining.swap_remove(random.below(remaining.len() as u64) as usize);
        let id = MachineId(index as u64 + 1);
        let not_alive = sim
            .nodes
            .iter()
            .filter(|node| node.liveness(id) != Some(Liveness::Alive))
            .count();
        if not_alive == 0 {
            break (index, id);
        }
        rejected.push((id.0, not_alive));
    };
    sim.alive[index] = false;
    sim.review = Some(Observation {
        without_death_gossip: without_gossip,
        ..Default::default()
    });
    let multiplier = if loss > 0.0 { 2 } else { 1 };
    let bound = multiplier * (6 + 3 * n.next_power_of_two().ilog2() as u64 + 5);
    let mut detected = None;
    for period in 1..=bound {
        sim.periods(1);
        if sim.removed_by(id) == n - 1 {
            detected = Some(period);
            break;
        }
    }
    if detected.is_none() || (n == 2000 && loss > 0.0 && seed == SEEDS.start) {
        let mut final_states = BTreeMap::new();
        for (_, node) in sim.nodes.iter().enumerate().filter(|(i, _)| *i != index) {
            let state = node.members().into_iter().find(|member| member.id == id);
            let state = state.map(|member| (format!("{:?}", member.liveness), member.incarnation));
            *final_states.entry(state).or_insert(0usize) += 1;
        }
        println!(
            "SCA-002 n={n} loss={loss:.2} seed={seed} no_gossip={without_gossip} final_states={final_states:?}"
        );
    }
    println!(
        "SCA-002 n={n} loss={loss:.2} seed={seed} no_gossip={without_gossip} all_live_precondition=true crashed={} rejected={rejected:?} detected_period={detected:?} bound={bound} seen_dead={} wall_ms={}",
        id.0,
        sim.removed_by(id),
        start.elapsed().as_millis()
    );
    (true, detected)
}

#[test]
#[ignore = "manual four-CPU membership review"]
fn sca002_crash_detection() {
    let mut failures = Vec::new();
    for n in [200, 2000] {
        for loss in [0.0, 0.20] {
            let mut observed = 0;
            for seed in SEEDS {
                let (precondition, detected) = crash_detection(n, loss, seed, false);
                if let Some(periods) = detected {
                    observed = observed.max(periods);
                }
                fail(
                    &mut failures,
                    precondition && detected.is_some(),
                    format!("n={n}, loss={loss}, seed={seed}"),
                );
            }
            println!("SCA-002 n={n} loss={loss} max_completed_period={observed}");
        }
    }
    let (precondition, detected) = crash_detection(2000, 0.0, SEEDS.start, true);
    fail(
        &mut failures,
        precondition && detected.is_none(),
        "negative no death gossip".into(),
    );
    assert!(failures.is_empty(), "SCA-002 failures: {failures:?}");
}

fn lossy_window(seed: u64, disable_refutation: bool) -> Observation {
    let start = Instant::now();
    let mut sim = Sim::new(2000, seed);
    configure(
        &mut sim,
        MembershipFixture {
            disable_refutation,
            ..Default::default()
        },
    );
    sim.review = Some(Observation::default());
    sim.periods(10);
    sim.loss = 0.20;
    sim.review.as_mut().unwrap().measure_suspicions = true;
    sim.periods(30);
    sim.loss = 0.0;
    sim.review.as_mut().unwrap().measure_suspicions = false;
    sim.periods(8);
    let result = sim.review.take().unwrap();
    println!(
        "SCA-003 seed={seed} no_refutation={disable_refutation} raised={} refuted_with_higher_incarnation={} refuted_after_timeout={} removals_of_live={} wall_ms={}",
        result.suspects_raised,
        result.suspects_refuted,
        result.suspects_late_refuted,
        result.removals_of_live,
        start.elapsed().as_millis()
    );
    result
}

fn packets(outputs: Vec<Output>) -> impl Iterator<Item = (SocketAddr, Message)> {
    outputs.into_iter().filter_map(|output| match output {
        Output::Send { to, message } => Some((to, message)),
        Output::Changed(_) => None,
    })
}

#[test]
fn legacy_sync_wire() {
    use nabedra_container_apps::{
        auth::GossipKey,
        swim::{MAX_PACKET, TAG_LEN, decode, encode},
    };
    use std::{net::UdpSocket, time::Duration};

    fn member(id: u64, addr: SocketAddr) -> Member {
        Member {
            id: MachineId(id),
            addr,
            incarnation: 0,
            liveness: Liveness::Alive,
        }
    }

    fn old_member(id: u64, addr: SocketAddr) -> String {
        format!(r#"{{"id":"{id:016x}","addr":"{addr}","incarnation":0,"liveness":"alive"}}"#)
    }

    fn roundtrip(from: &UdpSocket, to: &UdpSocket, bytes: &[u8]) -> Vec<u8> {
        assert!(bytes.len() <= MAX_PACKET);
        assert_eq!(
            from.send_to(bytes, to.local_addr().unwrap()).unwrap(),
            bytes.len()
        );
        let mut buf = [0; MAX_PACKET + 1];
        let (size, source) = to.recv_from(&mut buf).unwrap();
        assert_eq!(source, from.local_addr().unwrap());
        assert_eq!(&buf[..size], bytes);
        buf[..size].to_vec()
    }

    let key = GossipKey([0xa3; 32]);
    let receiver = UdpSocket::bind("127.0.0.1:0").unwrap();
    let seed = UdpSocket::bind("127.0.0.1:0").unwrap();
    for socket in [&receiver, &seed] {
        socket
            .set_read_timeout(Some(Duration::from_secs(2)))
            .unwrap();
    }
    let receiver_addr = receiver.local_addr().unwrap();
    let seed_addr = seed.local_addr().unwrap();
    let third_addr = sim_addr(3);
    let old_open = format!(
        r#"{{"SyncReq":{{"from":{},"after":null}}}}"#,
        old_member(2, receiver_addr)
    );
    let old_answer = format!(
        r#"{{"SyncPage":{{"from":{},"after":null,"members":[{},{}],"next":null}}}}"#,
        old_member(1, seed_addr),
        old_member(2, receiver_addr),
        old_member(3, third_addr)
    );
    let old_packet = |payload: &str| {
        let mut packet = key.sign(payload.as_bytes()).to_vec();
        packet.extend_from_slice(payload.as_bytes());
        packet
    };

    let mut joiner = Swim::new(sim_cfg(), member(2, receiver_addr), 1);
    let join = joiner.step(
        0,
        Input::Join {
            seeds: vec![seed_addr],
        },
    );
    let (to, open) = packets(join)
        .find(|(_, message)| matches!(message, Message::SyncReq { .. }))
        .expect("legacy sync open");
    assert_eq!(to, seed_addr);
    let received = roundtrip(&receiver, &seed, &encode(&key, &open));
    assert_eq!(&received[TAG_LEN..], old_open.as_bytes());
    assert_eq!(received, old_packet(&old_open));
    let packet = roundtrip(&seed, &receiver, &old_packet(&old_answer));
    joiner.step(
        20,
        Input::Receive {
            from: seed_addr,
            message: decode(&key, &packet).unwrap(),
        },
    );
    assert_eq!(joiner.liveness(MachineId(3)), Some(Liveness::Alive));
    assert!(
        !packets(joiner.step(PERIOD_MS, Input::Tick))
            .any(|(_, message)| matches!(message, Message::SyncReq { .. }))
    );

    let mut donor = Swim::new(sim_cfg(), member(1, seed_addr), 2);
    donor.step(
        0,
        Input::Hint {
            member: member(3, third_addr),
        },
    );
    let packet = roundtrip(&receiver, &seed, &old_packet(&old_open));
    let response = donor.step(
        20,
        Input::Receive {
            from: receiver_addr,
            message: decode(&key, &packet).unwrap(),
        },
    );
    let (to, page) = packets(response).next().expect("legacy sync response");
    assert_eq!(to, receiver_addr);
    let received = roundtrip(&seed, &receiver, &encode(&key, &page));
    assert_eq!(received, old_packet(&old_answer));
    println!("legacy SWIM UDP interoperability: authenticated wire equality in both directions");
}

fn delayed_death_after_heal(seed: u64, disable_refutation: bool) -> bool {
    use nabedra_container_apps::auth::GossipKey;
    use nabedra_container_apps::swim::{decode, encode};

    let node = |i| Member {
        id: MachineId(i as u64 + 1),
        addr: sim_addr(i),
        incarnation: 0,
        liveness: Liveness::Alive,
    };
    let refuter = node(0);
    let suspect = node(1);
    let witness = node(2);
    let mut a = Swim::new(sim_cfg(), refuter.clone(), seed);
    let mut b = Swim::new(sim_cfg(), suspect.clone(), seed + 1);
    let mut c = Swim::new(sim_cfg(), witness.clone(), seed + 2);
    b.set_membership_fixture(MembershipFixture {
        disable_refutation,
        ..Default::default()
    });
    for member in [suspect.clone(), witness.clone()] {
        a.step(0, Input::Hint { member });
    }
    c.step(
        0,
        Input::Hint {
            member: suspect.clone(),
        },
    );
    let key = GossipKey::generate();
    let deliver = |receiver: &mut Swim, at, from, message: Message| {
        receiver.step(
            at,
            Input::Receive {
                from,
                message: decode(&key, &encode(&key, &message)).expect("authentic SWIM packet"),
            },
        )
    };
    let carries_death = |message: &Message| {
        let updates = match message {
            Message::Ping { updates, .. }
            | Message::Ack { updates, .. }
            | Message::PingReq { updates, .. } => updates.as_slice(),
            Message::SyncReq { .. } | Message::SyncPage { .. } => &[],
        };
        updates
            .iter()
            .any(|m| m.id == suspect.id && m.incarnation == 0 && m.liveness == Liveness::Dead)
    };

    let mut now = 0;
    let mut to_suspect = None;
    let mut to_witness = None;
    // The refuter loses contact with the suspect but still exchanges real probes with
    // the witness. Hold its actual death broadcasts until the path has healed.
    for _ in 0..30 {
        for (to, message) in packets(a.step(now, Input::Tick)) {
            if carries_death(&message) {
                if to == suspect.addr {
                    to_suspect.get_or_insert(message);
                    continue;
                }
                if to == witness.addr {
                    to_witness.get_or_insert(message);
                    continue;
                }
            }
            if to == witness.addr {
                for (to, reply) in packets(deliver(&mut c, now + TICK_MS, refuter.addr, message)) {
                    if to == refuter.addr {
                        deliver(&mut a, now + 2 * TICK_MS, witness.addr, reply);
                    }
                }
            }
        }
        now += PERIOD_MS;
        if to_suspect.is_some() && to_witness.is_some() {
            break;
        }
    }
    assert_eq!(a.liveness(suspect.id), Some(Liveness::Dead));
    assert_eq!(c.liveness(suspect.id), Some(Liveness::Alive));
    deliver(
        &mut b,
        now,
        refuter.addr,
        to_suspect.expect("death for suspect"),
    );

    // The witness obtains a genuine direct reply in both builds. Only the incremented
    // incarnation can supersede the delayed authenticated death announcement.
    let mut saw_reply = false;
    for _ in 0..6 {
        for (to, probe) in packets(c.step(now, Input::Tick)) {
            if to != suspect.addr {
                continue;
            }
            for (to, reply) in packets(deliver(&mut b, now + TICK_MS, witness.addr, probe)) {
                if to == witness.addr && matches!(reply, Message::Ack { .. }) {
                    deliver(&mut c, now + 2 * TICK_MS, suspect.addr, reply);
                    saw_reply = true;
                }
            }
        }
        now += PERIOD_MS;
        if saw_reply {
            break;
        }
    }
    assert!(
        saw_reply,
        "the witness must get a genuine response in both builds"
    );
    assert_eq!(c.liveness(suspect.id), Some(Liveness::Alive));
    let after_proof = c
        .members()
        .into_iter()
        .find(|m| m.id == suspect.id)
        .unwrap();
    assert_eq!(after_proof.incarnation, (!disable_refutation) as u64);
    deliver(
        &mut c,
        now,
        refuter.addr,
        to_witness.expect("death for witness"),
    );
    c.liveness(suspect.id) == Some(Liveness::Dead)
}

#[test]
#[ignore = "manual four-CPU membership review"]
fn sca003_live_members_under_loss() {
    let mut failures = Vec::new();
    for seed in SEEDS {
        let result = lossy_window(seed, false);
        fail(
            &mut failures,
            result.removals_of_live == 0 && result.suspects_refuted >= 100,
            format!("candidate seed={seed}"),
        );
    }
    let mut control_removals = 0;
    for seed in SEEDS {
        control_removals += lossy_window(seed, true).removals_of_live;
        if control_removals > 0 {
            break;
        }
    }
    let healed_control = delayed_death_after_heal(SEEDS.start, true);
    let healed_candidate = delayed_death_after_heal(SEEDS.start, false);
    println!(
        "SCA-003 uniform_no_refutation_removals={control_removals} delayed_death_control_removed_live={healed_control} delayed_death_candidate_removed_live={healed_candidate}"
    );
    fail(
        &mut failures,
        healed_control && !healed_candidate,
        "negative no refutation in authenticated delayed death history".into(),
    );
    assert!(failures.is_empty(), "SCA-003 failures: {failures:?}");
}

fn member_pull(n: usize, seed: u64, loss: f64, restart_pull_each_period: bool) -> bool {
    let start = Instant::now();
    let mut sim = Sim::new(n, seed);
    sim.loss = loss;
    sim.periods(10);
    let mut joiner = Swim::new(
        sim_cfg(),
        Member {
            id: MachineId(n as u64 + 1),
            addr: sim_addr(n),
            incarnation: 0,
            liveness: Liveness::Alive,
        },
        seed,
    );
    joiner.set_membership_fixture(MembershipFixture {
        restart_pull_each_period,
        ..Default::default()
    });
    let seed_node = Rng::new(seed ^ 0x44a5).below(n as u64) as usize;
    let out = joiner.step(
        sim.tick * TICK_MS,
        Input::Join {
            seeds: vec![sim_addr(seed_node)],
        },
    );
    let began = sim.tick;
    sim.nodes.push(joiner);
    sim.alive.push(true);
    sim.views.push(BTreeMap::new());
    sim.by_addr.insert(sim_addr(n), n);
    sim.review = Some(Observation {
        join: Some(JoinObservation {
            node: n,
            started: began,
            ..Default::default()
        }),
        ..Default::default()
    });
    sim.handle(n, out, None);
    let mut full = None;
    let clean_bound = n.div_ceil(256) + 3;
    let limit = if loss > 0.0 {
        clean_bound * 2
    } else {
        clean_bound
    };
    for _ in 0..TICKS_PER_PERIOD * (clean_bound * 2) as u64 {
        sim.step();
        if full.is_none() && sim.views[n].len() == n {
            full = Some((sim.tick - began).div_ceil(TICKS_PER_PERIOD));
        }
    }
    let remaining = n - sim.views[n].len();
    let review = sim.review.take().unwrap().join.unwrap();
    let requests: usize = review.pulls.values().sum();
    let peak = review.pulls.values().copied().max().unwrap_or(0);
    let request_bound = n.div_ceil(64) + 1;
    println!(
        "SCA-004 n={n} seed={seed} loss={loss:.2} repeated_pull={restart_pull_each_period} requests={requests} max_per_period={peak} largest_page={} complete_period={full:?} missing={remaining} after_no_news={} wall_ms={}",
        review.largest_page,
        review.late_pulls,
        start.elapsed().as_millis()
    );
    if restart_pull_each_period {
        return requests > request_bound;
    }
    full.is_some_and(|period| period <= limit as u64)
        && review.largest_page <= SYNC_PAGE_MAX
        && peak <= 4
        && if loss > 0.0 {
            review.late_pulls == 0
        } else {
            requests <= request_bound
        }
}

#[test]
#[ignore = "manual four-CPU membership review"]
fn sca004_member_pull() {
    let mut failures = Vec::new();
    for n in [200, 2000] {
        for loss in [0.0, 0.20] {
            for seed in SEEDS {
                fail(
                    &mut failures,
                    member_pull(n, seed, loss, false),
                    format!("n={n}, loss={loss}, seed={seed}"),
                );
            }
        }
    }
    fail(
        &mut failures,
        member_pull(2000, SEEDS.start, 0.0, true),
        "negative repeated pull".into(),
    );
    assert!(failures.is_empty(), "SCA-004 failures: {failures:?}");
}
