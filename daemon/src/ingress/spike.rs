//! THROWAWAY. The experiment of package 3: how fast is hyper + rustls + aws-lc-rs beside Caddy?
//! Honest about the hot path, short about everything else. Nothing here ships.
#![allow(clippy::all, dead_code)]

use bytes::Bytes;
use http_body_util::{Either, Full};
use hyper::body::{Body, Frame, Incoming, SizeHint};
use hyper::client::conn::http1::SendRequest;
use hyper::header::{self, HeaderMap, HeaderName, HeaderValue};
use hyper::{Method, Request, Response, StatusCode, Uri, Version};
use hyper_util::rt::{TokioExecutor, TokioIo, TokioTimer};
use rustls::crypto::aws_lc_rs as aws;
use rustls::pki_types::{CertificateDer, PrivateKeyDer, ServerName, pem::PemObject};
use rustls::server::{Acceptor, ClientHello, ResolvesServerCert};
use rustls::sign::CertifiedKey;
use std::cell::{Cell, RefCell};
use std::collections::HashMap;
use std::convert::Infallible;
use std::net::{IpAddr, SocketAddr};
use std::pin::Pin;
use std::sync::atomic::{AtomicU64, AtomicUsize, Ordering::*};
use std::sync::{Arc, Mutex, RwLock};
use std::task::{Context, Poll};
use std::time::{Duration, Instant};
use tokio::net::{TcpListener, TcpStream};

type Fail = Box<dyn std::error::Error + Send + Sync>;

// ───────────── table, read without a lock ─────────────

struct Table {
    hosts: HashMap<Box<str>, Host>,
    certs: HashMap<Box<str>, Arc<CertifiedKey>>,
}
struct Host {
    http: Vec<Route>,
    https: Vec<Route>,
    seen: Seen,
}
struct Route {
    path: Box<str>,
    pods: Vec<Arc<Pod>>,
    turn: AtomicUsize,
}
/// Requests of a domain: in progress, and when the last one was.
#[derive(Default)]
struct Seen {
    open: AtomicU64,
    last: AtomicU64,
}
struct Pod {
    addr: SocketAddr,
    failed: AtomicU64,
    idle: Vec<Mutex<Vec<SendRequest<Incoming>>>>,
}

static GENERATION: AtomicU64 = AtomicU64::new(0);
static TABLE: RwLock<Option<Arc<Table>>> = RwLock::new(None);
static HANDSHAKES: [AtomicU64; 2] = [AtomicU64::new(0), AtomicU64::new(0)];
static UPSTREAMS: AtomicU64 = AtomicU64::new(0);

thread_local! {
    static CURRENT: RefCell<(u64, Option<Arc<Table>>)> = const { RefCell::new((0, None)) };
    static WORKER: Cell<usize> = const { Cell::new(0) };
}

fn table() -> Arc<Table> {
    CURRENT.with_borrow_mut(|c| {
        let now = GENERATION.load(Acquire);
        if c.0 != now {
            *c = (now, TABLE.read().unwrap().clone());
        }
        c.1.clone().unwrap()
    })
}
fn publish(t: Table) {
    *TABLE.write().unwrap() = Some(Arc::new(t));
    GENERATION.fetch_add(1, Release);
}

fn millis() -> u64 {
    static START: std::sync::OnceLock<Instant> = std::sync::OnceLock::new();
    START.get_or_init(Instant::now).elapsed().as_millis() as u64 + 1
}

// ───────────── request path ─────────────

type Out = Either<Full<Bytes>, Tracked>;

/// A pod's answer: gives the connection back at its end and counts the request as open until then.
struct Tracked {
    body: Incoming,
    back: Option<(SendRequest<Incoming>, Arc<Pod>)>,
    open: Open,
    busy: Option<super::gate::Busy>,
}
struct Open(Arc<Table>, *const Seen);
// The pointer is into the table beside it.
unsafe impl Send for Open {}
unsafe impl Sync for Open {}
impl Open {
    fn new(t: &Arc<Table>, s: &Seen) -> Self {
        s.open.fetch_add(1, Relaxed);
        s.last.store(millis(), Relaxed);
        Open(t.clone(), s)
    }
}
impl Drop for Open {
    fn drop(&mut self) {
        let s = unsafe { &*self.1 };
        s.last.store(millis(), Relaxed);
        s.open.fetch_sub(1, Relaxed);
    }
}
impl Tracked {
    fn done(&mut self) {
        if self.body.is_end_stream()
            && let Some((mut s, pod)) = self.back.take()
        {
            if s.is_ready() {
                pod.idle[WORKER.get()].lock().unwrap().push(s);
            } else {
                tokio::spawn(async move {
                    if s.ready().await.is_ok() {
                        pod.idle[WORKER.get()].lock().unwrap().push(s);
                    }
                });
            }
        }
    }
}
impl Body for Tracked {
    type Data = Bytes;
    type Error = hyper::Error;
    fn poll_frame(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
    ) -> Poll<Option<Result<Frame<Bytes>, hyper::Error>>> {
        let r = Pin::new(&mut self.body).poll_frame(cx);
        if r.is_ready() {
            self.done();
        }
        r
    }
    fn is_end_stream(&self) -> bool {
        self.body.is_end_stream()
    }
    fn size_hint(&self) -> SizeHint {
        self.body.size_hint()
    }
}

fn text(status: StatusCode, s: &'static str) -> Response<Out> {
    let mut r = Response::new(Either::Left(Full::new(Bytes::from_static(s.as_bytes()))));
    *r.status_mut() = status;
    r
}

/// The name in a `Host`, without its port and in small letters.
fn with_host<R>(host: &str, f: impl FnOnce(&str) -> R) -> R {
    let name = match host.rsplit_once(':') {
        Some((n, p)) if !n.ends_with(':') && p.bytes().all(|b| b.is_ascii_digit()) => n,
        _ => host,
    };
    let name = name.strip_suffix('.').unwrap_or(name);
    if name.bytes().any(|b| b.is_ascii_uppercase()) {
        f(&name.to_ascii_lowercase())
    } else {
        f(name)
    }
}

/// The path as Caddy matches it: decoded, `.` and `..` resolved, `//` merged.
fn matched(path: &str) -> std::borrow::Cow<'_, str> {
    if !path.contains('%') && !path.contains("//") && !path.contains("/.") {
        return path.into();
    }
    let raw = path.as_bytes();
    let (mut out, mut i) = (Vec::with_capacity(raw.len()), 0);
    while i < raw.len() {
        let hex = |b: u8| (b as char).to_digit(16);
        match (
            raw[i],
            raw.get(i + 1).copied().and_then(hex),
            raw.get(i + 2).copied().and_then(hex),
        ) {
            (b'%', Some(a), Some(b)) => {
                out.push((a * 16 + b) as u8);
                i += 3;
            }
            (b, _, _) => {
                out.push(b);
                i += 1;
            }
        }
    }
    let text = String::from_utf8_lossy(&out);
    let mut parts: Vec<&str> = vec![];
    for p in text.split('/') {
        match p {
            "" | "." => {}
            ".." => {
                parts.pop();
            }
            p => parts.push(p),
        }
    }
    let slash = if text.ends_with('/') && !parts.is_empty() {
        "/"
    } else {
        ""
    };
    format!("/{}{slash}", parts.join("/")).into()
}

fn covers(route: &str, path: &str) -> bool {
    route.is_empty()
        || path
            .strip_prefix(route)
            .is_some_and(|rest| rest.is_empty() || rest.starts_with('/'))
}

fn strip_hop_by_hop(h: &mut HeaderMap) {
    if h.contains_key(header::CONNECTION) {
        let named: Vec<HeaderName> = h
            .get_all(header::CONNECTION)
            .iter()
            .filter_map(|v| v.to_str().ok())
            .flat_map(|v| v.split(','))
            .filter_map(|n| n.trim().parse().ok())
            .collect();
        for n in named {
            h.remove(n);
        }
        h.remove(header::CONNECTION);
    }
    static MORE: [HeaderName; 6] = [
        HeaderName::from_static("keep-alive"),
        HeaderName::from_static("proxy-connection"),
        header::PROXY_AUTHENTICATE,
        header::PROXY_AUTHORIZATION,
        header::UPGRADE,
        header::TRANSFER_ENCODING,
    ];
    for n in &MORE {
        h.remove(n);
    }
    if h.get(header::TE).is_some_and(|v| v != "trailers") {
        h.remove(header::TE);
    }
}

static XFF: HeaderName = HeaderName::from_static("x-forwarded-for");
static XFP: HeaderName = HeaderName::from_static("x-forwarded-proto");
static XFH: HeaderName = HeaderName::from_static("x-forwarded-host");

async fn serve(
    mut req: Request<Incoming>,
    from: HeaderValue,
    tls: bool,
) -> Result<Response<Out>, Infallible> {
    if req.version() == Version::HTTP_2 {
        TAKEN.fetch_add(1, Relaxed);
    }
    let t = table();
    let host = match req.headers().get(header::HOST) {
        Some(h) => h.clone(),
        None => match req.uri().authority() {
            Some(a) => HeaderValue::from_str(a.as_str()).unwrap(),
            None => return Ok(text(StatusCode::BAD_REQUEST, "")),
        },
    };
    let Ok(name) = host.to_str() else {
        return Ok(text(StatusCode::BAD_REQUEST, ""));
    };
    let Some(h) = with_host(name, |n| t.hosts.get(n)) else {
        return Ok(text(StatusCode::NOT_FOUND, ""));
    };
    let routes = if tls { &h.https } else { &h.http };
    let path = matched(req.uri().path());
    let Some(route) = routes.iter().find(|r| covers(&r.path, &path)) else {
        return Ok(text(StatusCode::NOT_FOUND, ""));
    };
    drop(path);
    let open = Open::new(&t, &h.seen);

    let headers = req.headers_mut();
    strip_hop_by_hop(headers);
    headers.insert(&XFF, from);
    headers.insert(
        &XFP,
        HeaderValue::from_static(if tls { "https" } else { "http" }),
    );
    headers.insert(&XFH, host.clone());
    headers.insert(header::HOST, host);
    *req.version_mut() = Version::HTTP_11;
    if req.uri().authority().is_some() {
        let pq = req.uri().path_and_query().cloned();
        *req.uri_mut() = pq.map(Uri::from).unwrap_or_else(|| Uri::from_static("/"));
    }
    // A `GET` can be sent again even after a pod may have seen it.
    let again = (req.method() == Method::GET && req.body().is_end_stream())
        .then(|| (req.uri().clone(), req.headers().clone()));

    let mut req = Some(req);
    let tries = if route.pods.len() > 1 { 5 } else { 3 };
    for _ in 0..tries {
        let Some(this) = req.take() else { break };
        let Some(pod) = choose(route) else { break };
        let mut conn = match connection(pod).await {
            Ok(c) => c,
            Err(_) => {
                pod.failed.store(millis(), Relaxed);
                req = Some(this);
                continue;
            }
        };
        match conn.try_send_request(this).await {
            Ok(mut answer) => {
                strip_hop_by_hop(answer.headers_mut());
                let (parts, body) = answer.into_parts();
                let mut body = Tracked {
                    body,
                    back: Some((conn, pod.clone())),
                    open,
                    busy: None,
                };
                body.done();
                return Ok(Response::from_parts(parts, Either::Right(body)));
            }
            Err(mut e) => {
                // An idle connection the pod closed says nothing about the pod.
                req = e.take_message();
                if req.is_none() {
                    pod.failed.store(millis(), Relaxed);
                    let _ = &again; // the body of a retry needs another type; not in the spike
                }
            }
        }
    }
    Ok(text(StatusCode::BAD_GATEWAY, ""))
}

fn choose(route: &Route) -> Option<&Arc<Pod>> {
    let n = route.pods.len();
    if n == 0 {
        return None;
    }
    let at = route.turn.fetch_add(1, Relaxed);
    let now = millis();
    (0..n)
        .map(|i| &route.pods[(at + i) % n])
        .find(|p| {
            let f = p.failed.load(Relaxed);
            f == 0 || now - f > 10_000
        })
        .or_else(|| Some(&route.pods[at % n]))
}

async fn connection(pod: &Arc<Pod>) -> Result<SendRequest<Incoming>, Fail> {
    loop {
        let Some(c) = pod.idle[WORKER.get()].lock().unwrap().pop() else {
            break;
        };
        if c.is_ready() {
            return Ok(c);
        }
    }
    let tcp = tokio::time::timeout(Duration::from_secs(1), TcpStream::connect(pod.addr)).await??;
    tcp.set_nodelay(true)?;
    UPSTREAMS.fetch_add(1, Relaxed);
    let (mut s, c) = hyper::client::conn::http1::Builder::new()
        .title_case_headers(true)
        .handshake(TokioIo::new(tcp))
        .await?;
    tokio::spawn(async move {
        let _ = c.with_upgrades().await;
    });
    s.ready().await?;
    Ok(s)
}

// ───────────── connections ─────────────

struct ByName;
impl std::fmt::Debug for ByName {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("ByName")
    }
}
impl ResolvesServerCert for ByName {
    fn resolve(&self, hello: ClientHello<'_>) -> Option<Arc<CertifiedKey>> {
        with_host(hello.server_name()?, |n| table().certs.get(n).cloned())
    }
}

fn provider() -> Arc<rustls::crypto::CryptoProvider> {
    let mut p = aws::default_provider();
    p.kx_groups = vec![
        aws::kx_group::X25519MLKEM768,
        aws::kx_group::X25519,
        aws::kx_group::SECP256R1,
        aws::kx_group::SECP384R1,
    ];
    Arc::new(p)
}

fn tls_config() -> Arc<rustls::ServerConfig> {
    let mut c = rustls::ServerConfig::builder_with_provider(provider())
        .with_safe_default_protocol_versions()
        .unwrap()
        .with_no_client_auth()
        .with_cert_resolver(Arc::new(ByName));
    c.alpn_protocols = vec![b"h2".to_vec(), b"http/1.1".to_vec()];
    c.ticketer = aws::Ticketer::new().unwrap();
    c.send_tls13_tickets = 1;
    Arc::new(c)
}

async fn connected(tcp: TcpStream, peer: SocketAddr, tls: Option<Arc<rustls::ServerConfig>>) {
    let _ = tcp.set_nodelay(true);
    let ip = match peer.ip() {
        IpAddr::V6(v6) => v6.to_ipv4_mapped().map_or(IpAddr::V6(v6), IpAddr::V4),
        ip => ip,
    };
    let from = HeaderValue::from_str(&ip.to_string()).unwrap();
    let Some(config) = tls else {
        return http1(tcp, from, false).await;
    };
    let shake = async {
        let start = tokio_rustls::LazyConfigAcceptor::new(Acceptor::default(), tcp).await?;
        start.into_stream(config).await
    };
    let Ok(Ok(stream)) = tokio::time::timeout(Duration::from_secs(60), shake).await else {
        return;
    };
    let session = stream.get_ref().1;
    let resumed = session.handshake_kind() == Some(rustls::HandshakeKind::Resumed);
    HANDSHAKES[resumed as usize].fetch_add(1, Relaxed);
    if session.alpn_protocol() == Some(b"h2") {
        let service = hyper::service::service_fn(move |r| serve(r, from.clone(), true));
        let mut http = hyper::server::conn::http2::Builder::new(TokioExecutor::new());
        http.timer(TokioTimer::new()).max_concurrent_streams(250);
        let mut conn = std::pin::pin!(http.serve_connection(TokioIo::new(stream), service));
        let mut finish = FINISH.subscribe();
        tokio::select! {
            _ = conn.as_mut() => return,
            _ = async { if !finishing() { let _ = finish.changed().await; } } => {}
        }
        conn.as_mut().graceful_shutdown();
        let _ = conn.await;
    } else {
        http1(stream, from, true).await;
    }
}

async fn http1<I>(io: I, from: HeaderValue, tls: bool)
where
    I: tokio::io::AsyncRead + tokio::io::AsyncWrite + Unpin + Send + 'static,
{
    static GATE: std::sync::LazyLock<bool> =
        std::sync::LazyLock::new(|| std::env::var_os("SPIKE_GATE").is_some());
    let mut http = hyper::server::conn::http1::Builder::new();
    http.title_case_headers(true).max_buf_size(1100 << 10);
    if *GATE {
        let (io, link) = super::gate::Gate::new(io);
        let service = hyper::service::service_fn(move |r: Request<Incoming>| {
            let (head, busy) = super::gate::begin(&link);
            let (from, link) = (from.clone(), link.clone());
            async move {
                if let Some(status) = head.refuse {
                    let mut r = text(StatusCode::from_u16(status).unwrap(), "");
                    r.headers_mut()
                        .insert(header::CONNECTION, HeaderValue::from_static("close"));
                    return Ok(r);
                }
                let upgrade = r.headers().contains_key(header::UPGRADE);
                let mut r = serve(r, from, tls).await;
                last(&mut r);
                if upgrade {
                    super::gate::decide(&link, false);
                }
                if let Ok(Either::Right(b)) = r.as_mut().map(|r| r.body_mut()) {
                    b.busy = Some(busy);
                }
                r
            }
        });
        http.max_headers(1000);
        let _ = http.serve_connection(TokioIo::new(io), service).await;
    } else {
        let service = hyper::service::service_fn(move |r| {
            let from = from.clone();
            async move {
                let mut r = serve(r, from, tls).await;
                last(&mut r);
                r
            }
        });
        http.timer(TokioTimer::new())
            .header_read_timeout(Duration::from_secs(60));
        let _ = http.serve_connection(TokioIo::new(io), service).await;
    }
}

static FINISH: std::sync::LazyLock<tokio::sync::watch::Sender<bool>> =
    std::sync::LazyLock::new(|| tokio::sync::watch::channel(false).0);
static OPEN: AtomicUsize = AtomicUsize::new(0);
/// HTTP/2 requests that reached the service.
static TAKEN: AtomicU64 = AtomicU64::new(0);

fn finishing() -> bool {
    *FINISH.borrow()
}

fn listen(port: u16) -> std::net::TcpListener {
    use std::os::fd::FromRawFd;
    // Shared sockets: 3 is port 80, 4 is port 443, as systemd gives them.
    if let Ok(first) = std::env::var("SPIKE_FDS") {
        let fd = first.parse::<i32>().unwrap() + i32::from(port % 1000 == 443);
        let l = unsafe { std::net::TcpListener::from_raw_fd(fd) };
        l.set_nonblocking(true).unwrap();
        return l;
    }
    let l = std::net::TcpListener::bind(("0.0.0.0", port)).unwrap();
    l.set_nonblocking(true).unwrap();
    l
}

async fn accept(l: std::net::TcpListener, tls: Option<Arc<rustls::ServerConfig>>) {
    let l = TcpListener::from_std(l).unwrap();
    let mut finish = FINISH.subscribe();
    loop {
        tokio::select! {
            _ = finish.changed() => return,
            r = l.accept() => match r {
                Ok((tcp, peer)) => {
                    OPEN.fetch_add(1, SeqCst);
                    let one = connected(tcp, peer, tls.clone());
                    tokio::spawn(async move {
                        one.await;
                        OPEN.fetch_sub(1, SeqCst);
                    });
                }
                Err(_) => tokio::time::sleep(Duration::from_millis(10)).await,
            },
        }
    }
}

/// Ends the process once it has finished, after SIGUSR1.
async fn finish() {
    use tokio::signal::unix::{SignalKind, signal};
    signal(SignalKind::user_defined1()).unwrap().recv().await;
    FINISH.send_replace(true);
    let began = Instant::now();
    tokio::time::sleep(Duration::from_millis(50)).await;
    while OPEN.load(SeqCst) > 0 {
        tokio::time::sleep(Duration::from_millis(5)).await;
    }
    println!(
        "finished in {:?} h2 {}",
        began.elapsed(),
        TAKEN.load(SeqCst)
    );
    std::process::exit(0);
}

fn last(r: &mut Result<Response<Out>, Infallible>) {
    if let Ok(r) = r
        && finishing()
    {
        r.headers_mut()
            .insert(header::CONNECTION, HeaderValue::from_static("close"));
    }
}

/// `ingress <http port> <https port> <table.json> <workers> multi|pinned`
fn ingress(a: &[String]) {
    let (http, https) = (listen(a[0].parse().unwrap()), listen(a[1].parse().unwrap()));
    let workers: usize = a[3].parse().unwrap();
    let pinned = a[4] == "pinned";
    let shards = if pinned { workers } else { 1 };
    let began = Instant::now();
    publish(read_table(&a[2], shards));
    println!("table in {:?}", began.elapsed());
    let tls = tls_config();
    let path = a[2].clone();
    std::thread::spawn(move || {
        let mut seen = std::fs::metadata(&path).unwrap().modified().unwrap();
        loop {
            std::thread::sleep(Duration::from_millis(50));
            let Ok(now) = std::fs::metadata(&path).and_then(|m| m.modified()) else {
                continue;
            };
            if now != seen {
                seen = now;
                let began = Instant::now();
                publish(read_table(&path, shards));
                println!("table again in {:?}", began.elapsed());
            }
        }
    });
    let stats = async || loop {
        tokio::time::sleep(Duration::from_secs(5)).await;
        println!(
            "handshakes full {} resumed {}, upstream connections {}",
            HANDSHAKES[0].load(Relaxed),
            HANDSHAKES[1].load(Relaxed),
            UPSTREAMS.load(Relaxed)
        );
    };
    if pinned {
        for i in 1..=workers {
            let (h, s, tls) = (
                http.try_clone().unwrap(),
                https.try_clone().unwrap(),
                tls.clone(),
            );
            let work = move || {
                WORKER.set(i - 1);
                let rt = tokio::runtime::Builder::new_current_thread()
                    .enable_all()
                    .build()
                    .unwrap();
                rt.block_on(async move {
                    tokio::spawn(accept(h, None));
                    accept(s, Some(tls)).await
                });
            };
            std::thread::spawn(work);
        }
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap();
        rt.block_on(stats());
    } else {
        let rt = tokio::runtime::Builder::new_multi_thread()
            .worker_threads(workers)
            .enable_all()
            .build()
            .unwrap();
        rt.block_on(async move {
            tokio::spawn(accept(http, None));
            tokio::spawn(accept(https, Some(tls)));
            tokio::spawn(finish());
            stats().await
        });
    }
}

#[derive(serde::Deserialize, serde::Serialize)]
struct File {
    table: super::protocol::Table,
    certificates: Vec<super::protocol::Certificate>,
}

fn read_table(path: &str, shards: usize) -> Table {
    let f: File = serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
    let old = TABLE.read().unwrap().clone();
    let mut pods: HashMap<SocketAddr, Arc<Pod>> = HashMap::new();
    if let Some(old) = &old {
        for r in old
            .hosts
            .values()
            .flat_map(|h| h.http.iter().chain(&h.https))
        {
            for p in &r.pods {
                pods.insert(p.addr, p.clone());
            }
        }
    }
    let p = provider();
    let mut by_id = HashMap::new();
    for c in &f.certificates {
        let chain: Vec<_> = CertificateDer::pem_slice_iter(c.chain.as_bytes())
            .map(|c| c.unwrap())
            .collect();
        let key = PrivateKeyDer::from_pem_slice(c.key.as_bytes()).unwrap();
        by_id.insert(
            &c.id,
            Arc::new(CertifiedKey::from_der(chain, key, &p).unwrap()),
        );
    }
    let mut certs = HashMap::new();
    for (d, w) in &f.table.domains {
        if let Some(c) = w.certificate.as_ref().and_then(|id| by_id.get(id)) {
            certs.insert(d.as_str().into(), c.clone());
        }
    }
    let mut hosts: HashMap<Box<str>, Host> = HashMap::new();
    for r in &f.table.routes {
        let h = hosts
            .entry(r.domain.as_str().into())
            .or_insert_with(|| Host {
                http: vec![],
                https: vec![],
                seen: Seen::default(),
            });
        let route = Route {
            path: r.path.trim_end_matches('/').into(),
            pods: r
                .pods
                .iter()
                .map(|a| {
                    pods.entry(*a)
                        .or_insert_with(|| {
                            Arc::new(Pod {
                                addr: *a,
                                failed: AtomicU64::new(0),
                                idle: (0..shards).map(|_| Mutex::new(vec![])).collect(),
                            })
                        })
                        .clone()
                })
                .collect(),
            turn: AtomicUsize::new(0),
        };
        if r.https { &mut h.https } else { &mut h.http }.push(route);
    }
    for h in hosts.values_mut() {
        h.http.sort_by_key(|r| std::cmp::Reverse(r.path.len()));
        h.https.sort_by_key(|r| std::cmp::Reverse(r.path.len()));
    }
    Table { hosts, certs }
}

// ───────────── what the experiment needs around it ─────────────

fn certificate(name: &str) -> (String, String) {
    let key = rcgen::KeyPair::generate_for(&rcgen::PKCS_ECDSA_P256_SHA256).unwrap();
    let cert = rcgen::CertificateParams::new(vec![name.to_string()])
        .unwrap()
        .self_signed(&key)
        .unwrap();
    (cert.pem(), key.serialize_pem())
}

/// `make <dir> <pod> <domains>`: the table for ours, and what 1.2.5 gives Caddy and CoreDNS.
fn make(a: &[String]) {
    use super::protocol as p;
    use crate::types::{Https, ResolvedRoute};
    let (dir, pod, n): (_, SocketAddr, usize) =
        (&a[0], a[1].parse().unwrap(), a[2].parse().unwrap());
    let route = |app: &str, domain: &str, https| p::Route {
        app: app.into(),
        domain: domain.into(),
        path: "/".into(),
        https,
        pods: vec![pod],
        when_empty: p::WhenEmpty::Ask,
        until: None,
    };
    let (chain, key) = certificate("tls.test");
    let write = |name: &str, extra: usize| {
        let mut table = p::Table::default();
        let mut certificates = vec![p::Certificate {
            id: "one".into(),
            chain: chain.clone(),
            key: key.clone(),
        }];
        table.routes = vec![
            route("web", "plain.test", false),
            route("web", "tls.test", true),
        ];
        let of = |id: &str| p::Domain {
            certificate: Some(id.into()),
            ..Default::default()
        };
        table.domains.insert("tls.test".into(), of("one"));
        for i in 0..extra {
            let d = format!("d{i}.many.test");
            let (chain, key) = certificate(&d);
            certificates.push(p::Certificate {
                id: format!("c{i}"),
                chain,
                key,
            });
            table.routes.push(route("web", &d, true));
            table.domains.insert(d, of(&format!("c{i}")));
        }
        std::fs::write(
            format!("{dir}/{name}"),
            serde_json::to_vec(&File {
                table,
                certificates,
            })
            .unwrap(),
        )
        .unwrap();
    };
    write("one.json", 0);
    if n > 0 {
        write("many.json", n);
    }
    let resolved = |domain: &str, https, certificate| ResolvedRoute {
        app: "web".into(),
        name: format!("{domain}/"),
        domain: domain.into(),
        path: "/".into(),
        https,
        port: pod.port(),
        upstreams: vec![pod],
        certificate,
    };
    let routes = [
        resolved("plain.test", Https::Bool(false), None),
        resolved("tls.test", Https::Bool(true), Some("one".into())),
    ];
    let cert = crate::proxy::LoadedCertificate {
        id: "one".into(),
        chain_pem: chain,
        key_pem: key,
    };
    crate::proxy::spike_files(std::path::Path::new(dir), &routes, &cert);
}

/// `pod <port> <threads>`: 1 KiB for every request, from a loop that does nothing else.
fn pod(a: &[String]) {
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    let l = listen(a[0].parse().unwrap());
    let rt = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(a[1].parse().unwrap())
        .enable_all()
        .build()
        .unwrap();
    rt.block_on(async move {
        let l = TcpListener::from_std(l).unwrap();
        let answer: &'static [u8] = Box::leak(
            format!(
                "HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 1024\r\n\r\n{}",
                "x".repeat(1024)
            )
            .into_bytes()
            .into_boxed_slice(),
        );
        loop {
            let (mut s, _) = l.accept().await.unwrap();
            let _ = s.set_nodelay(true);
            tokio::spawn(async move {
                let (mut buf, mut n) = (vec![0u8; 16384], 0);
                loop {
                    match s.read(&mut buf[n..]).await {
                        Ok(0) | Err(_) => return,
                        Ok(m) => n += m,
                    }
                    if n >= 4 && buf[..n].ends_with(b"\r\n\r\n") {
                        n = 0;
                        if s.write_all(answer).await.is_err() {
                            return;
                        }
                    }
                }
            });
        }
    });
}

#[derive(Debug)]
struct Trusting;
impl rustls::client::danger::ServerCertVerifier for Trusting {
    fn verify_server_cert(
        &self,
        _: &CertificateDer<'_>,
        _: &[CertificateDer<'_>],
        _: &ServerName<'_>,
        _: &[u8],
        _: rustls::pki_types::UnixTime,
    ) -> Result<rustls::client::danger::ServerCertVerified, rustls::Error> {
        Ok(rustls::client::danger::ServerCertVerified::assertion())
    }
    fn verify_tls12_signature(
        &self,
        _: &[u8],
        _: &CertificateDer<'_>,
        _: &rustls::DigitallySignedStruct,
    ) -> Result<rustls::client::danger::HandshakeSignatureValid, rustls::Error> {
        Ok(rustls::client::danger::HandshakeSignatureValid::assertion())
    }
    fn verify_tls13_signature(
        &self,
        _: &[u8],
        _: &CertificateDer<'_>,
        _: &rustls::DigitallySignedStruct,
    ) -> Result<rustls::client::danger::HandshakeSignatureValid, rustls::Error> {
        Ok(rustls::client::danger::HandshakeSignatureValid::assertion())
    }
    fn supported_verify_schemes(&self) -> Vec<rustls::SignatureScheme> {
        provider()
            .signature_verification_algorithms
            .supported_schemes()
    }
}

fn client() -> tokio_rustls::TlsConnector {
    let mut c = rustls::ClientConfig::builder_with_provider(provider())
        .with_safe_default_protocol_versions()
        .unwrap()
        .dangerous()
        .with_custom_certificate_verifier(Arc::new(Trusting))
        .with_no_client_auth();
    c.resumption = rustls::client::Resumption::disabled();
    c.alpn_protocols = vec![b"http/1.1".to_vec()];
    Arc::new(c).into()
}

async fn ask<S: tokio::io::AsyncRead + tokio::io::AsyncWrite + Unpin>(
    s: &mut S,
    host: &str,
) -> Result<(), Fail> {
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    s.write_all(format!("GET / HTTP/1.1\r\nHost: {host}\r\n\r\n").as_bytes())
        .await?;
    let (mut buf, mut n) = ([0u8; 4096], 0);
    loop {
        let m = s.read(&mut buf[n..]).await?;
        if m == 0 {
            return Err("closed".into());
        }
        n += m;
        if let Some(end) = buf[..n].windows(4).position(|w| w == b"\r\n\r\n") {
            if !buf.starts_with(b"HTTP/1.1 200") {
                return Err("not 200".into());
            }
            if n >= end + 4 + 1024 {
                return Ok(());
            }
        }
    }
}

/// `shake <addr> <connections> <seconds> <threads>`: new TLS connections, one request on each.
fn shake(a: &[String]) {
    let (addr, n, secs): (SocketAddr, usize, u64) = (
        a[0].parse().unwrap(),
        a[1].parse().unwrap(),
        a[2].parse().unwrap(),
    );
    let rt = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(a[3].parse().unwrap())
        .enable_all()
        .build()
        .unwrap();
    rt.block_on(async move {
        let (tls, end) = (client(), Instant::now() + Duration::from_secs(secs));
        let tasks: Vec<_> = (0..n)
            .map(|_| {
                let tls = tls.clone();
                tokio::spawn(async move {
                    let (mut ok, mut bad) = (0u64, 0u64);
                    while Instant::now() < end {
                        let one = async {
                            let tcp = TcpStream::connect(addr).await?;
                            tcp.set_nodelay(true)?;
                            let _ = tcp.set_zero_linger();
                            let mut s = tls
                                .connect(ServerName::try_from("tls.test").unwrap(), tcp)
                                .await?;
                            ask(&mut s, "tls.test").await
                        };
                        match one.await {
                            Ok(()) => ok += 1,
                            Err(_) => bad += 1,
                        }
                    }
                    (ok, bad)
                })
            })
            .collect();
        let (mut ok, mut bad) = (0, 0);
        for t in tasks {
            let (o, b) = t.await.unwrap();
            ok += o;
            bad += b;
        }
        println!("{{\"new_tls_a_second\": {}, \"failed\": {bad}}}", ok / secs);
    });
}

/// `spread <addr> <domains> <rate> <seconds> <threads>`: requests at a fixed rate over all domains,
/// four on each connection. Latency counts from when a request was due.
fn spread(a: &[String]) {
    let (addr, domains, rate, secs): (SocketAddr, u64, u64, u64) = (
        a[0].parse().unwrap(),
        a[1].parse().unwrap(),
        a[2].parse().unwrap(),
        a[3].parse().unwrap(),
    );
    let rt = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(a[4].parse().unwrap())
        .enable_all()
        .build()
        .unwrap();
    rt.block_on(async move {
        let tls = client();
        let lanes = 200u64;
        let next = Arc::new(AtomicU64::new(0));
        let start = tokio::time::Instant::now() + Duration::from_millis(100);
        let tasks: Vec<_> = (0..lanes)
            .map(|lane| {
                let (tls, next) = (tls.clone(), next.clone());
                tokio::spawn(async move {
                    let (mut first, mut kept, mut bad) = (vec![], vec![], 0u64);
                    let mut conn = None;
                    for i in 0..rate * secs / lanes {
                        let due = start + Duration::from_nanos((i * lanes + lane) * 1_000_000_000 / rate);
                        tokio::time::sleep_until(due).await;
                        let new = i % 4 == 0;
                        let done: Result<(), Fail> = async {
                            if new || conn.is_none() {
                                let d = format!("d{}.many.test", next.fetch_add(1, Relaxed) % domains);
                                let tcp = TcpStream::connect(addr).await?;
                                tcp.set_nodelay(true)?;
                                conn = Some((tls.connect(ServerName::try_from(d.clone())?, tcp).await?, d));
                            }
                            let (s, d) = conn.as_mut().unwrap();
                            ask(s, d).await
                        }
                        .await;
                        if done.is_err() {
                            bad += 1;
                            conn = None;
                        }
                        let took = due.elapsed().as_micros() as u64;
                        if new { first.push(took) } else { kept.push(took) }
                    }
                    (first, kept, bad)
                })
            })
            .collect();
        let (mut first, mut kept, mut bad) = (vec![], vec![], 0);
        for t in tasks {
            let (f, k, b) = t.await.unwrap();
            first.extend(f);
            kept.extend(k);
            bad += b;
        }
        let mut all: Vec<u64> = first.iter().chain(&kept).copied().collect();
        let p = |v: &mut Vec<u64>, q: f64| {
            v.sort_unstable();
            v[(v.len() as f64 * q) as usize]
        };
        println!(
            "{{\"requests\": {}, \"failed\": {bad}, \"visited\": {}, \"all_p50_us\": {}, \"all_p99_us\": {}, \"new_p99_us\": {}, \"kept_p99_us\": {}}}",
            all.len(), next.load(Relaxed).min(domains), p(&mut all, 0.5), p(&mut all, 0.99), p(&mut first, 0.99), p(&mut kept, 0.99)
        );
    });
}

/// `steady <http> <https> <seconds>`: requests on kept and new connections, and what was lost. A
/// request is lost when the client could not know that no pod saw it.
fn steady(a: &[String]) {
    let (http, https, secs): (SocketAddr, SocketAddr, u64) = (
        a[0].parse().unwrap(),
        a[1].parse().unwrap(),
        a[2].parse().unwrap(),
    );
    static N: [AtomicU64; 9] = [const { AtomicU64::new(0) }; 9]; // ok, lost, reopened: kept, new, h2
    let count = |i: usize| N[i].fetch_add(1, Relaxed);
    let rt = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(6)
        .enable_all()
        .build()
        .unwrap();
    rt.block_on(async move {
        let end = Instant::now() + Duration::from_secs(secs);
        let mut tasks = vec![];
        for _ in 0..100 {
            tasks.push(tokio::spawn(async move {
                use tokio::io::{AsyncReadExt, AsyncWriteExt};
                let mut conn: Option<TcpStream> = None;
                while Instant::now() < end {
                    tokio::time::sleep(Duration::from_millis(5)).await;
                    let one: Result<bool, Fail> = async {
                        if conn.is_none() {
                            count(2);
                            let c = TcpStream::connect(http).await?;
                            c.set_nodelay(true)?;
                            conn = Some(c);
                        }
                        let s = conn.as_mut().unwrap();
                        s.write_all(b"GET / HTTP/1.1\r\nHost: plain.test\r\n\r\n")
                            .await?;
                        let (mut buf, mut n) = ([0u8; 4096], 0);
                        loop {
                            let m = s.read(&mut buf[n..]).await?;
                            if m == 0 {
                                return Err("closed".into());
                            }
                            n += m;
                            if let Some(e) = buf[..n].windows(4).position(|w| w == b"\r\n\r\n")
                                && n >= e + 4 + 1024
                            {
                                return Ok(String::from_utf8_lossy(&buf[..e])
                                    .to_ascii_lowercase()
                                    .contains("connection: close"));
                            }
                        }
                    }
                    .await;
                    match one {
                        Ok(closing) => {
                            count(0);
                            if closing {
                                conn = None;
                            }
                        }
                        Err(e) => {
                            if count(1) < 5 {
                                println!("kept: {e}");
                            }
                            conn = None;
                        }
                    }
                }
            }));
        }
        for _ in 0..30 {
            let tls = client();
            tasks.push(tokio::spawn(async move {
                while Instant::now() < end {
                    let one = async {
                        let tcp = TcpStream::connect(https).await?;
                        let mut s = tls
                            .connect(ServerName::try_from("tls.test").unwrap(), tcp)
                            .await?;
                        ask(&mut s, "tls.test").await
                    };
                    match one.await {
                        Ok(()) => count(3),
                        Err(e) => {
                            if N[4].load(Relaxed) < 5 {
                                println!("new: {e}");
                            }
                            count(4)
                        }
                    };
                    tokio::time::sleep(Duration::from_millis(10)).await;
                }
            }));
        }
        for _ in 0..20 {
            let mut c = rustls::ClientConfig::builder_with_provider(provider())
                .with_safe_default_protocol_versions()
                .unwrap()
                .dangerous()
                .with_custom_certificate_verifier(Arc::new(Trusting))
                .with_no_client_auth();
            c.alpn_protocols = vec![b"h2".to_vec()];
            let tls: tokio_rustls::TlsConnector = Arc::new(c).into();
            tasks.push(tokio::spawn(async move {
                while Instant::now() < end {
                    count(8);
                    let tcp = TcpStream::connect(https).await.unwrap();
                    let s = tls
                        .connect(ServerName::try_from("tls.test").unwrap(), tcp)
                        .await
                        .unwrap();
                    let (send, conn) =
                        hyper::client::conn::http2::Builder::new(TokioExecutor::new())
                            .handshake::<_, Full<Bytes>>(TokioIo::new(s))
                            .await
                            .unwrap();
                    tokio::spawn(conn);
                    let lanes: Vec<_> = (0..10)
                        .map(|_| {
                            let mut send = send.clone();
                            tokio::spawn(async move {
                                while Instant::now() < end && !send.is_closed() {
                                    if send.ready().await.is_err() {
                                        return;
                                    }
                                    let q = Request::get("https://tls.test/")
                                        .body(Full::new(Bytes::new()))
                                        .unwrap();
                                    match send.try_send_request(q).await {
                                        Ok(r) => {
                                            match http_body_util::BodyExt::collect(r.into_body())
                                                .await
                                                .map(|b| b.to_bytes().len())
                                            {
                                                Ok(1024) => count(6),
                                                _ => count(7),
                                            }
                                        }
                                        Err(mut e) => {
                                            // Given back: it never left. A browser sends it again.
                                            if e.take_message().is_none() {
                                                if N[7].load(Relaxed) < 5 {
                                                    println!("h2: {:?}", e.into_error());
                                                }
                                                count(7);
                                            }
                                            return;
                                        }
                                    };
                                    tokio::time::sleep(Duration::from_millis(5)).await;
                                }
                            })
                        })
                        .collect();
                    for l in lanes {
                        let _ = l.await;
                    }
                }
            }));
        }
        for t in tasks {
            if let Err(e) = t.await {
                println!("a client task failed: {e}");
            }
        }
        let n = |i: usize| N[i].load(Relaxed);
        println!(
            "kept http/1.1: {} ok, {} lost, {} connections",
            n(0),
            n(1),
            n(2)
        );
        println!("new tls:       {} ok, {} lost", n(3), n(4));
        println!(
            "http/2:        {} ok, {} lost, {} connections",
            n(6),
            n(7),
            n(8)
        );
    });
}

pub fn main(args: Vec<String>) {
    let a = &args[1..];
    match args[0].as_str() {
        "ingress" => ingress(a),
        "make" => make(a),
        "pod" => pod(a),
        "shake" => shake(a),
        "steady" => steady(a),
        "spread" => spread(a),
        other => panic!("{other}?"),
    }
}
