//! N real `Node`s in one process over loopback: real Raft, SWIM, SQLite and API, on temp
//! dirs, every timer in `NodeConfig` shortened.
//!
//! Addressing. Node `i` of test `t` listens on `127.<t>.1.<i+1>:<port>` and advertises
//! `127.<t>.2.<i+1>:<port>`, where a harness proxy forwards TCP and UDP to it. Partitioning
//! node `i` makes every proxy drop what goes to it and what comes from its listen IP (the
//! daemon binds outgoing sockets to `cfg.listen`'s IP: see the report's seam requests).
//! The port is ephemeral, picked once per test and free on every address used.

use super::api::Admin;
use super::fakes::{FakeNet, FakeProxy, FakeRuntime, FakeWorld};
use super::wait_until;
use nabedra_container_apps::cluster::{InitOptions, InitResult, JoinOptions};
use nabedra_container_apps::types::*;
use nabedra_container_apps::{Node, NodeConfig};
use std::collections::{BTreeSet, HashMap};
use std::net::{IpAddr, Ipv4Addr, SocketAddr};
use std::path::PathBuf;
use std::sync::{Arc, Mutex};
use std::time::Duration;
use tokio::net::{TcpListener, TcpStream, UdpSocket};
use tokio::sync::watch;

pub const SHORT: Duration = Duration::from_secs(20);
pub const LONG: Duration = Duration::from_secs(60);

/// Timers shrunk so a test runs in seconds. The ratios between them keep the production
/// ordering (heartbeat < election timeout < reschedule delay < resync).
pub fn fast_config(dir: &std::path::Path, listen: SocketAddr, advertise: SocketAddr) -> NodeConfig {
    let ms = Duration::from_millis;
    NodeConfig {
        data_dir: dir.join("data"),
        config_path: dir.join("config.json"),
        socket_path: dir.join("nca.sock"),
        docker_socket: dir.join("docker.sock"),
        listen,
        advertise: Some(advertise),
        caddy_admin: "127.0.0.1:9".parse().unwrap(),
        // Pod DNS is not served on the host in tests (no bridge); tests read the resolver
        // table through `net::dns::table_from_view`.
        dns_port: 0,
        swim_period: ms(100),
        swim_probe_timeout: ms(40),
        swim_indirect_probes: 3,
        swim_suspicion_periods: 5,
        swim_piggyback: 8,
        raft_heartbeat: ms(50),
        election_timeout_min: ms(300),
        election_timeout_max: ms(600),
        snapshot_logs_since_last: 500,
        raft_catch_up_lag: 50,
        raft_catch_up_window: ms(1_000),
        propose_timeout: ms(3_000),
        reschedule_delay: ms(2_000),
        resync_interval: ms(3_000),
        view_poll_timeout: ms(1_000),
        status_retry: ms(150),
        scheduler_interval: ms(100),
        reconcile_interval: ms(100),
        machine_reconcile_interval: ms(150),
        cron_interval: ms(100),
        autoscale_interval: ms(250),
        capacity_interval: ms(250),
        start_backoff_min: ms(100),
        start_backoff_max: ms(800),
        webhook_backoff_min: ms(100),
        webhook_backoff_max: ms(800),
        webhook_timeout: ms(1_000),
        idempotency_ttl: Duration::from_secs(24 * 3600),
        event_retention: Duration::from_secs(3600),
        housekeeping_interval: ms(500),
        stop_grace: ms(200),
        ..NodeConfig::default()
    }
}

/// Per-node options at creation.
#[derive(Clone, Debug, Default)]
pub struct NodeOpts {
    pub labels: Labels,
    pub cell: Option<String>,
    pub ingress: bool,
}

pub struct TestNode {
    pub idx: usize,
    pub cfg: NodeConfig,
    pub dir: PathBuf,
    pub node: Option<Node>,
    pub rt: Arc<FakeRuntime>,
    pub net: Arc<FakeNet>,
    pub proxy: Arc<FakeProxy>,
    pub machine: Option<MachineId>,
}

impl TestNode {
    pub fn up(&self) -> bool {
        self.node.is_some()
    }
    pub fn admin(&self) -> Admin {
        Admin::local(self.cfg.socket_path.clone())
    }
    pub fn listen(&self) -> SocketAddr {
        self.cfg.listen
    }
    pub fn advertise(&self) -> SocketAddr {
        self.cfg.advertise.expect("advertise")
    }
    pub fn id(&self) -> MachineId {
        self.machine.expect("node enrolled")
    }
    pub fn cluster(&self) -> &nabedra_container_apps::NodeCluster {
        self.node
            .as_ref()
            .and_then(|n| n.cluster.as_ref())
            .expect("node up and enrolled")
    }
}

/// Which nodes are cut off. Proxies consult it on every packet and connection.
#[derive(Default)]
pub struct NetControl {
    isolated: Mutex<BTreeSet<usize>>,
    blocked_pairs: Mutex<BTreeSet<(usize, usize)>>,
    inbound_tcp_blocked: Mutex<BTreeSet<usize>>,
    epoch: Mutex<Option<watch::Sender<u64>>>,
    /// listen IP -> node index.
    by_ip: Mutex<HashMap<IpAddr, usize>>,
}

impl NetControl {
    fn tcp_blocked(&self, to: usize, from_ip: IpAddr) -> bool {
        self.inbound_tcp_blocked.lock().unwrap().contains(&to) || self.blocked(to, from_ip)
    }

    fn blocked(&self, to: usize, from_ip: IpAddr) -> bool {
        let iso = self.isolated.lock().unwrap();
        if iso.contains(&to) {
            return true;
        }
        match self.by_ip.lock().unwrap().get(&from_ip) {
            Some(from) => {
                iso.contains(from)
                    || self
                        .blocked_pairs
                        .lock()
                        .unwrap()
                        .contains(&((*from).min(to), (*from).max(to)))
            }
            None => false,
        }
    }
    fn bump(&self) {
        if let Some(tx) = self.epoch.lock().unwrap().as_ref() {
            tx.send_modify(|e| *e += 1);
        }
    }
    fn subscribe(&self) -> watch::Receiver<u64> {
        let mut g = self.epoch.lock().unwrap();
        if g.is_none() {
            *g = Some(watch::channel(0).0);
        }
        g.as_ref().unwrap().subscribe()
    }
}

pub struct Cluster {
    pub tmp: tempfile::TempDir,
    pub test_id: u8,
    pub port: u16,
    pub nodes: Vec<TestNode>,
    pub world: Arc<FakeWorld>,
    pub netctl: Arc<NetControl>,
    pub admin_token: Option<String>,
    /// Applied to every node config at creation (T5 slows the per-machine loops).
    pub tweak: Option<fn(&mut NodeConfig)>,
    pub init_result: Option<InitResult>,
    proxy_tasks: Vec<tokio::task::JoinHandle<()>>,
}

impl Drop for Cluster {
    fn drop(&mut self) {
        // A panicking trial must not leave the forwarding sockets behind.
        for task in &self.proxy_tasks {
            task.abort();
        }
    }
}

fn listen_ip(test_id: u8, idx: usize) -> Ipv4Addr {
    Ipv4Addr::new(
        127,
        test_id,
        1 + (idx / 250) as u8 * 4,
        (idx % 250) as u8 + 1,
    )
}
fn proxy_ip(test_id: u8, idx: usize) -> Ipv4Addr {
    Ipv4Addr::new(
        127,
        test_id,
        2 + (idx / 250) as u8 * 4,
        (idx % 250) as u8 + 1,
    )
}

/// Verify all three-voter addresses on both transports, holding each socket until
/// the complete candidate has been checked. The sockets are released on return.
async fn candidate_port(test_id: u8) -> std::io::Result<u16> {
    let probe = TcpListener::bind((listen_ip(test_id, 0), 0)).await?;
    let port = probe.local_addr()?.port();
    let mut tcp = vec![probe];
    let mut udp = Vec::new();
    for idx in 0..3 {
        for ip in [listen_ip(test_id, idx), proxy_ip(test_id, idx)] {
            if !(idx == 0 && ip == listen_ip(test_id, 0)) {
                tcp.push(TcpListener::bind((ip, port)).await?);
            }
            udp.push(UdpSocket::bind((ip, port)).await?);
        }
    }
    Ok(port)
}

impl Cluster {
    /// `test_id` keeps the address ranges of different test files apart (1..=7).
    pub async fn new(test_id: u8) -> Cluster {
        super::init_tracing();
        let tmp = tempfile::Builder::new()
            .prefix(&format!("nca-t{test_id}-"))
            .tempdir()
            .expect("tempdir");
        // Candidate sockets are released after checking, before node creation binds them.
        let mut selected = None;
        for _ in 0..100 {
            match candidate_port(test_id).await {
                Ok(port) => {
                    selected = Some(port);
                    break;
                }
                Err(error) if error.kind() == std::io::ErrorKind::AddrInUse => continue,
                Err(error) => panic!("checking fixture addresses for test {test_id}: {error}"),
            }
        }
        let port = selected.expect("no port available on three-node TCP/UDP fixture addresses");
        Cluster {
            tmp,
            test_id,
            port,
            nodes: Vec::new(),
            world: FakeWorld::new(),
            netctl: Arc::new(NetControl::default()),
            admin_token: None,
            tweak: None,
            init_result: None,
            proxy_tasks: Vec::new(),
        }
    }

    /// Creates node `idx` (not started).
    pub async fn add_node(&mut self, opts: NodeOpts) -> usize {
        let idx = self.nodes.len();
        let listen = SocketAddr::new(IpAddr::V4(listen_ip(self.test_id, idx)), self.port);
        let advertise = SocketAddr::new(IpAddr::V4(proxy_ip(self.test_id, idx)), self.port);
        let dir = self.tmp.path().join(format!("n{idx}"));
        std::fs::create_dir_all(&dir).unwrap();
        let mut cfg = fast_config(&dir, listen, advertise);
        if let Some(t) = self.tweak {
            t(&mut cfg);
        }
        cfg.labels = opts.labels;
        cfg.cell = opts.cell;
        cfg.ingress = opts.ingress;
        self.netctl.by_ip.lock().unwrap().insert(listen.ip(), idx);
        self.proxy_tasks
            .extend(spawn_proxy(idx, advertise, listen, self.netctl.clone()).await);
        self.nodes.push(TestNode {
            idx,
            cfg,
            dir,
            node: None,
            rt: self.world.runtime(idx),
            net: FakeNet::new(),
            proxy: FakeProxy::new(),
            machine: None,
        });
        idx
    }

    pub async fn start(&mut self, idx: usize) {
        let n = &mut self.nodes[idx];
        assert!(n.node.is_none(), "node {idx} already running");
        let node = Node::start(n.cfg.clone(), n.rt.clone(), n.net.clone(), n.proxy.clone())
            .await
            .unwrap_or_else(|e| panic!("Node::start {idx}: {e}"));
        n.node = Some(node);
    }

    /// Stops the daemon (tasks and databases); its containers keep running in the fake
    /// Docker, as they do when the real daemon dies.
    pub async fn kill(&mut self, idx: usize) {
        if let Some(node) = self.nodes[idx].node.take() {
            tokio::time::timeout(Duration::from_secs(15), node.shutdown())
                .await
                .unwrap_or_else(|_| panic!("Node::shutdown {idx} took over 15 s"));
        }
    }

    pub async fn restart(&mut self, idx: usize) {
        self.kill(idx).await;
        self.start(idx).await;
        if self.nodes[idx].machine.is_some() {
            self.wait_serving(idx).await;
        }
    }

    /// Waits until the node's own `GET /v2/local/status` (Unix socket) says it is initialised
    /// and, for a voter, that it knows a leader. Every node answers it, workers included
    /// (`/v1/status` is a controller route: a worker never answers it, so a restarted worker
    /// would be waited for forever).
    pub async fn wait_serving(&self, idx: usize) {
        let admin = self.nodes[idx].admin();
        wait_until(LONG, &format!("node {idx} serves /v2/local/status"), || {
            let admin = admin.clone();
            async move {
                let s = admin.get("/v2/local/status").await.ok()?;
                let ready =
                    s["initialised"] == true && (s["voter"] != true || !s["leader"].is_null());
                ready.then_some(())
            }
        })
        .await;
    }

    /// `nca init` on node `idx` (started first if needed). The node is restarted afterwards
    /// so it comes up from its enrolled `data_dir`; see the report.
    pub async fn init(&mut self, idx: usize) -> InitResult {
        if !self.nodes[idx].up() {
            self.start(idx).await;
        }
        let opts = InitOptions {
            name: format!("t{}", self.test_id),
            advertise: self.nodes[idx].advertise(),
            pod_cidr: "100.64.0.0/10".parse().unwrap(),
            machine_prefix: 24,
            restore: None,
            restore_authority: None,
            admin_sans: Vec::new(),
            reserve: Default::default(),
        };
        self.init_with(idx, opts).await
    }

    pub async fn init_with(&mut self, idx: usize, opts: InitOptions) -> InitResult {
        if !self.nodes[idx].up() {
            self.start(idx).await;
        }
        let res =
            nabedra_container_apps::cluster::init(self.nodes[idx].node.as_ref().unwrap(), opts)
                .await
                .unwrap_or_else(|e| panic!("init on node {idx}: {e}"));
        self.nodes[idx].machine = Some(res.machine);
        self.admin_token = Some(res.api_key.clone());
        self.init_result = Some(res.clone());
        self.restart(idx).await;
        res
    }

    /// A join token from any serving node.
    pub async fn join_token(&self, expires_in: Option<&str>, max_uses: Option<u32>) -> String {
        self.admin()
            .await
            .create_token("join", expires_in, max_uses)
            .await
            .expect("create join token")
            .1
    }

    /// `nca join` of node `idx` through `peer` with `token`. Returns the identity.
    pub async fn try_join(
        &mut self,
        idx: usize,
        peer: usize,
        token: &str,
    ) -> nabedra_container_apps::Result<MachineId> {
        if !self.nodes[idx].up() {
            self.start(idx).await;
        }
        let opts = JoinOptions {
            peer: self.nodes[peer].advertise(),
            token: token.to_string(),
            cell: self.nodes[idx].cfg.cell.clone(),
            advertise: self.nodes[idx].cfg.advertise,
            ingress: self.nodes[idx].cfg.ingress,
            admin_sans: Vec::new(),
            reserve: Default::default(),
        };
        let id =
            nabedra_container_apps::cluster::join(self.nodes[idx].node.as_ref().unwrap(), opts)
                .await?;
        self.nodes[idx].machine = Some(id);
        Ok(id)
    }

    /// Join with a fresh single-use token through node 0, then restart into the enrolled
    /// state and wait until the machine is joined and serving.
    pub async fn join(&mut self, idx: usize) -> MachineId {
        // The first slots cover the three-voter group and two standby positions; later ones
        // enrol as workers (1.1.0: they serve no admin API; see [`Cluster::join_as`] for a
        // controller outside the Raft group, which relays admin calls).
        let scope = if idx < 5 {
            "join-control-plane"
        } else {
            "join"
        };
        self.join_as(idx, scope).await
    }

    /// Like [`Cluster::join`] with the legacy v1 token scope given: `join-control-plane` (a
    /// controller: voter, standby, or a member outside the group that relays) or `join` (a
    /// worker).
    pub async fn join_as(&mut self, idx: usize, scope: &str) -> MachineId {
        let token = self
            .admin()
            .await
            .create_token(scope, Some("10m"), Some(1))
            .await
            .expect("create join token")
            .1;
        let peer = self.any_up_except(idx);
        let id = self
            .try_join(idx, peer, &token)
            .await
            .unwrap_or_else(|e| panic!("join node {idx}: {e}"));
        self.restart(idx).await;
        self.wait_joined(id).await;
        // `wait_serving` no longer asks a controller route, so it does not prove that the
        // member took part in membership: wait until the node that enrolled it sees it alive.
        wait_until(
            LONG,
            &format!("node {peer} sees machine {id} alive"),
            || async {
                matches!(
                    self.nodes[peer].cluster().swim.liveness(id),
                    Some(nabedra_container_apps::swim::Liveness::Alive)
                )
                .then_some(())
            },
        )
        .await;
        id
    }

    pub async fn wait_joined(&self, id: MachineId) {
        let admin = self.admin().await;
        wait_until(LONG, &format!("machine {id} joined and reachable"), || {
            let admin = admin.clone();
            async move {
                let m = admin.machine(id).await.ok()?;
                (m.joined && m.reachable).then_some(())
            }
        })
        .await;
    }

    pub fn any_up_except(&self, skip: usize) -> usize {
        self.nodes
            .iter()
            .find(|n| n.idx != skip && n.up() && n.machine.is_some())
            .map(|n| n.idx)
            .expect("another enrolled node is up")
    }

    /// Admin client of the first enrolled node that answers.
    pub async fn admin(&self) -> Admin {
        wait_until(LONG, "some enrolled node serves the admin API", || async {
            for n in &self.nodes {
                if n.up() && n.machine.is_some() {
                    let a = n.admin();
                    if a.status().await.is_ok() {
                        return Some(a);
                    }
                }
            }
            None
        })
        .await
    }

    /// Admin client of node `idx`.
    pub fn admin_of(&self, idx: usize) -> Admin {
        self.nodes[idx].admin()
    }

    pub fn idx_of(&self, id: MachineId) -> Option<usize> {
        self.nodes
            .iter()
            .find(|n| n.machine == Some(id))
            .map(|n| n.idx)
    }

    /// The node that leads, as the cluster reports it.
    pub async fn leader(&self) -> usize {
        let admin = self.admin().await;
        wait_until(LONG, "a leader is known", || {
            let admin = admin.clone();
            async move {
                let s = admin.status().await.ok()?;
                let id = s.leader?;
                let idx = self.idx_of(id)?;
                self.nodes[idx].up().then_some(idx)
            }
        })
        .await
    }

    pub async fn voters(&self) -> Vec<MachineId> {
        let mut v = self.admin().await.status().await.expect("status").voters;
        v.sort();
        v
    }

    pub async fn wait_voters(&self, n: usize) -> Vec<MachineId> {
        let admin = self.admin().await;
        wait_until(LONG, &format!("{n} voters"), || {
            let admin = admin.clone();
            async move {
                let s = admin.status().await.ok()?;
                (s.voters.len() == n).then_some(s.voters)
            }
        })
        .await
    }

    /// Cuts node `idx` off from every other node, in both directions, TCP and UDP.
    pub fn partition(&self, idx: usize) {
        self.netctl.isolated.lock().unwrap().insert(idx);
        self.netctl.bump();
    }
    pub fn heal(&self, idx: usize) {
        self.netctl.isolated.lock().unwrap().remove(&idx);
        self.netctl.bump();
    }

    /// Partition only this pair; both nodes can still reach other members.
    pub fn partition_pair(&self, a: usize, b: usize) {
        self.netctl
            .blocked_pairs
            .lock()
            .unwrap()
            .insert((a.min(b), a.max(b)));
        self.netctl.bump();
    }

    pub fn heal_pair(&self, a: usize, b: usize) {
        self.netctl
            .blocked_pairs
            .lock()
            .unwrap()
            .remove(&(a.min(b), a.max(b)));
        self.netctl.bump();
    }

    /// Blocks inbound advertised TCP while leaving SWIM and outbound TCP alone.
    pub fn block_inbound_tcp(&self, idx: usize) {
        self.netctl.inbound_tcp_blocked.lock().unwrap().insert(idx);
        self.netctl.bump();
    }

    pub fn heal_inbound_tcp(&self, idx: usize) {
        self.netctl.inbound_tcp_blocked.lock().unwrap().remove(&idx);
        self.netctl.bump();
    }

    /// Stops every node (end of test).
    pub async fn shutdown_all(&mut self) {
        for i in 0..self.nodes.len() {
            self.kill(i).await;
        }
        for t in &self.proxy_tasks {
            t.abort();
        }
        for t in self.proxy_tasks.drain(..) {
            let _ = t.await;
        }
    }
}

pub fn join_csr() -> String {
    let key = rcgen::KeyPair::generate().unwrap();
    rcgen::CertificateParams::new(Vec::<String>::new())
        .unwrap()
        .serialize_request(&key)
        .unwrap()
        .pem()
        .unwrap()
}

pub async fn restore_authority(
    cluster: &nabedra_container_apps::NodeCluster,
    file: std::path::PathBuf,
) -> nabedra_container_apps::cluster::RestoreAuthorityInput {
    let record = nabedra_container_apps::cluster::export_restore_authority(cluster)
        .await
        .unwrap();
    let bytes = serde_json::to_vec(&record).unwrap();
    std::fs::write(&file, &bytes).unwrap();
    nabedra_container_apps::cluster::RestoreAuthorityInput {
        file,
        sha256: nabedra_container_apps::auth::fingerprint_der(&bytes),
    }
}

/// TCP and UDP forwarding from `public` to `target` for node `idx`, consulting `ctl`.
async fn spawn_proxy(
    idx: usize,
    public: SocketAddr,
    target: SocketAddr,
    ctl: Arc<NetControl>,
) -> Vec<tokio::task::JoinHandle<()>> {
    let tcp = TcpListener::bind(public).await.expect("bind tcp proxy");
    let udp = Arc::new(UdpSocket::bind(public).await.expect("bind udp proxy"));
    let ctl_t = ctl.clone();
    let t = tokio::spawn(async move {
        let mut children = tokio::task::JoinSet::new();
        loop {
            while children.try_join_next().is_some() {}
            let Ok((mut inbound, from)) = tcp.accept().await else {
                continue;
            };
            if ctl_t.tcp_blocked(idx, from.ip()) {
                drop(inbound);
                continue;
            }
            let ctl_c = ctl_t.clone();
            children.spawn(async move {
                let Ok(mut outbound) = TcpStream::connect(target).await else {
                    return;
                };
                let mut epoch = ctl_c.subscribe();
                let cut = async {
                    loop {
                        if epoch.changed().await.is_err() {
                            std::future::pending::<()>().await;
                        }
                        if ctl_c.tcp_blocked(idx, from.ip()) {
                            return;
                        }
                    }
                };
                tokio::select! {
                    _ = tokio::io::copy_bidirectional(&mut inbound, &mut outbound) => {}
                    _ = cut => {}
                }
            });
        }
    });
    // UDP: one upstream socket per client address, bound to the client's IP so the node
    // sees which machine sent it; replies go back out of the public socket.
    let ctl_u = ctl;
    let u = tokio::spawn(async move {
        let mut children = tokio::task::JoinSet::new();
        let upstreams: Arc<Mutex<HashMap<SocketAddr, Arc<UdpSocket>>>> = Default::default();
        let mut buf = vec![0u8; 65_536];
        loop {
            while children.try_join_next().is_some() {}
            let Ok((n, from)) = udp.recv_from(&mut buf).await else {
                continue;
            };
            if ctl_u.blocked(idx, from.ip()) {
                continue;
            }
            let existing = upstreams.lock().unwrap().get(&from).cloned();
            let up = match existing {
                Some(s) => s,
                None => {
                    let bind_ip = from.ip();
                    let Ok(s) = UdpSocket::bind(SocketAddr::new(bind_ip, 0)).await else {
                        continue;
                    };
                    if s.connect(target).await.is_err() {
                        continue;
                    }
                    let s = Arc::new(s);
                    upstreams.lock().unwrap().insert(from, s.clone());
                    let back = s.clone();
                    let public = udp.clone();
                    let ctl_r = ctl_u.clone();
                    children.spawn(async move {
                        let mut b = vec![0u8; 65_536];
                        loop {
                            let Ok(n) = back.recv(&mut b).await else {
                                return;
                            };
                            if ctl_r.blocked(idx, from.ip()) {
                                continue;
                            }
                            let _ = public.send_to(&b[..n], from).await;
                        }
                    });
                    s
                }
            };
            let _ = up.send(&buf[..n]).await;
        }
    });
    vec![t, u]
}
