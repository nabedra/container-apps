//! Where a cluster webhook may send: rubric SEC-040 in full (`docs/testing/daemon/rubrics/
//! security.csv`; plan-silent, not a launch blocker; v2.md §7.4, §11.11, §14; DECISIONS.md point
//! 29; `webhooks/target.rs`, `v2/validate/webhook.rs`). Helpers: `support/v2_connections_webhooks.rs`.
//!
//! The rule: never a link-local address (cloud metadata included), the unspecified address, an
//! IPv4 host in another notation than dotted decimal, loopback or `localhost` (unless
//! `NodeConfig.allow_loopback_webhooks`, which only in-process tests set), and never a port of
//! the daemon itself (7400, 2019, the configured listen, advertise and proxy-admin ports) on
//! loopback or on a machine of the cluster; private ranges are allowed. A host name is checked
//! again on the address it resolves to at every delivery, which then fails with a reason,
//! backs off like any failure and ends in the dead letter. `webhooks.test` runs the same check.
//!
//! In-process limits: every machine address of the harness is `127.x.y.z`, so the "machine of
//! the cluster" rule is exercised through addresses that are also loopback (the message tells
//! which rule answered, the test accepts either). A name that resolves to a refused address is
//! built from the host's own `/etc/hosts` (`ip6-localhost`, or the host name): the test fails,
//! it never skips, when the host has none.
//!
//! Every test names its negative control.

#[path = "support/v2_connections_webhooks.rs"]
mod cw;
mod support;

use cw::*;
use serde_json::{Value, json};
use std::net::{IpAddr, SocketAddr, ToSocketAddrs};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use support::v2::*;
use support::v2_secrets_events::*;
use support::wait_until;

const SECRET: &str = "whsec-target-sentinel-signing-secret";
const KEY: &str = "hook-key";

/// `hooks` with the loopback switch off (the production default).
fn hooks_loopback_off(cfg: &mut nabedra_container_apps::NodeConfig) {
    hooks(cfg);
    cfg.allow_loopback_webhooks = false;
}

/// Puts `url` as webhook `w` and returns the answer.
async fn put_url(api: &V2, url: &str) -> Resp {
    api.wh_put(wh_json("w", url, &["app.*"], KEY)).await
}

/// The answers that are `invalid` at `url`, as a list of wrong ones.
async fn refusals(api: &V2, urls: &[String]) -> Vec<String> {
    let mut wrong = Vec::new();
    for url in urls {
        let r = put_url(api, url).await;
        match r.error() {
            Some(e) if r.status == 400 && e.code == "invalid" => {
                if e.path.as_deref() != Some("url") || !e.message.starts_with("url: ") {
                    wrong.push(format!("{url}: invalid but at {:?}: {}", e.path, e.message));
                }
            }
            _ => wrong.push(format!("{url}: expected 400 invalid, got {}", r.summary())),
        }
    }
    wrong
}

/// The URLs of `urls` that were accepted (`2xx`) are removed again; the wrong answers are listed.
async fn acceptances(api: &V2, urls: &[String]) -> Vec<String> {
    let mut wrong = Vec::new();
    for url in urls {
        let r = put_url(api, url).await;
        if !r.is_success() {
            wrong.push(format!("{url}: expected acceptance, got {}", r.summary()));
        }
    }
    wrong
}

/// A TCP listener that only counts connections (and closes them).
struct Counter {
    addr: SocketAddr,
    count: Arc<AtomicUsize>,
    task: tokio::task::JoinHandle<()>,
}

impl Counter {
    async fn bind(addr: SocketAddr) -> Counter {
        let l = tokio::net::TcpListener::bind(addr)
            .await
            .unwrap_or_else(|e| panic!("bind the connection counter on {addr}: {e}"));
        let addr = l.local_addr().expect("addr");
        let count = Arc::new(AtomicUsize::new(0));
        let c = count.clone();
        let task = tokio::spawn(async move {
            loop {
                if let Ok((s, _)) = l.accept().await {
                    c.fetch_add(1, Ordering::SeqCst);
                    drop(s);
                }
            }
        });
        Counter { addr, count, task }
    }
    fn connections(&self) -> usize {
        self.count.load(Ordering::SeqCst)
    }
}

impl Drop for Counter {
    fn drop(&mut self) {
        self.task.abort();
    }
}

/// A host name that resolves to exactly one loopback address on this host, and that address.
fn name_of_loopback() -> (String, IpAddr) {
    let mut names = vec!["ip6-localhost".to_string(), "ip6-loopback".to_string()];
    if let Ok(h) = std::fs::read_to_string("/proc/sys/kernel/hostname") {
        names.push(h.trim().to_string());
    }
    for name in &names {
        if name.is_empty() || !name.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-') {
            continue;
        }
        let Ok(addrs) = (name.as_str(), 0).to_socket_addrs() else {
            continue;
        };
        let ips: std::collections::BTreeSet<IpAddr> = addrs.map(|a| a.ip()).collect();
        if ips.len() == 1 && ips.iter().all(IpAddr::is_loopback) {
            return (name.clone(), *ips.iter().next().unwrap());
        }
    }
    panic!(
        "SEC-040 needs a host name that resolves to one loopback address (ip6-localhost or the \
         host name in /etc/hosts); tried {names:?}"
    );
}

fn failed_row(log: &[Value], event: u64) -> Option<&Value> {
    delivery_of(log, event).filter(|d| d["state"] == "failed")
}

// ═════════════════════════════════ declaration ═════════════════════════════════

/// SEC-040, v2.md §7.4: with the loopback switch ON (the harness), each refused class is
/// `invalid` at `url` on create and on update, whole (revision, list and event log unchanged, a
/// stored URL unchanged): link-local IPv4 (the metadata address, both ends of 169.254.0.0/16,
/// any port) and IPv6 (fe80::/10 both ends), the unspecified address in both families, the
/// IPv4-mapped forms of those (dotted and hex), IPv4 in another notation than dotted decimal
/// (`127.1`, `2130706433`, `0x7f.1`, `0x7f.0.0.1`, `0177.0.0.1`), loopback and
/// `localhost` on each daemon port (7400, 2019, the proxy admin port, the listen port), and every
/// machine address of a three-machine cluster on each of those ports. Accepted: private ranges
/// (10/8, 172.16/12, 192.168/16, fc00::/7, 100.64/10), public addresses, host names, loopback
/// receivers and the machine addresses on another port. Negative control: the accepted list; a
/// refused URL is also accepted once it is rewritten to an allowed port or address, so the
/// refusals come from the target rule and not from the URL syntax.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn sec040_each_refused_address_class_is_invalid_at_create_and_update() {
    let env = Env::new(0, 3, Some(hooks)).await;
    let api = env.api();
    api.secret_put(KEY, SECRET).await.ok();
    let cluster_port = env.c.nodes[0].advertise().port();
    assert!(
        ![7400, 2019, 9, 9000].contains(&cluster_port),
        "the harness's cluster port {cluster_port} would blur the table"
    );
    let rev = api.revision().await;
    let head = api.event_head().await;

    let s = |x: &str| x.to_string();
    let mut refused: Vec<String> = vec![
        // link-local IPv4 (the cloud metadata service) on any port
        s("https://169.254.169.254/latest"),
        s("https://169.254.169.254:8443/latest/meta-data"),
        s("https://169.254.0.0/"),
        s("https://169.254.255.255:9000/"),
        s("https://169.254.1.1:80/x"),
        // link-local IPv6 (fe80::/10)
        s("https://[fe80::1]:8080/"),
        s("https://[fe80::a9fe:a9fe]/"),
        s("https://[febf:ffff:ffff:ffff:ffff:ffff:ffff:ffff]:9000/"),
        // the unspecified address, both families, any port
        s("https://0.0.0.0/"),
        s("https://0.0.0.0:7400/"),
        s("https://0.0.0.0:9000/hook"),
        s("https://[::]/"),
        s("https://[::]:9000/hook"),
        // IPv4-mapped IPv6 forms of the above
        s("https://[::ffff:169.254.169.254]/"),
        s("https://[::ffff:a9fe:a9fe]/"),
        s("https://[::ffff:0.0.0.0]:9000/"),
        s("https://[::ffff:127.0.0.1]:7400/"),
        s("https://[::ffff:7f00:1]:2019/"),
        // IPv4 in another notation than dotted decimal (the resolver reads them as loopback)
        s("https://127.1/"),
        s("https://127.1:9000/hook"),
        s("https://2130706433/"),
        s("https://2130706433:9000/"),
        s("https://0x7f.1/"),
        s("https://0x7f.0.0.1/"),
        s("https://0x7f000001/"),
        s("https://0177.0.0.1/"),
        s("https://0xa9fea9fe/"),
        // loopback and localhost on each daemon port (the switch is on: other ports are fine)
        s("https://127.0.0.1:2019/load"),
        s("https://127.0.0.1:7400/v2/apps"),
        s("https://127.0.0.1:9/admin"),
        s("https://127.5.5.5:7400/"),
        s("https://localhost:7400/v2/apps"),
        s("https://localhost:2019/load"),
        s("https://LOCALHOST:2019/load"),
        s("https://sub.localhost:7400/"),
        s("https://[::1]:7400/"),
        s("https://[::1]:2019/"),
        format!("https://127.0.0.1:{cluster_port}/v2/apps"),
        format!("https://localhost:{cluster_port}/"),
    ];
    // every machine of the cluster, on each daemon port
    let mut machine_urls = Vec::new();
    for n in &env.c.nodes {
        let host = |a: SocketAddr| match a.ip() {
            IpAddr::V4(v4) => v4.to_string(),
            IpAddr::V6(v6) => format!("[{v6}]"),
        };
        for addr in [n.advertise(), n.listen()] {
            for port in [7400, 2019, 9, cluster_port] {
                machine_urls.push(format!("https://{}:{port}/", host(addr)));
            }
        }
    }
    refused.extend(machine_urls.iter().cloned());
    let wrong = refusals(&api, &refused).await;
    assert!(
        wrong.is_empty(),
        "{} of {} URLs were not refused at `url` on create:\n{}",
        wrong.len(),
        refused.len(),
        wrong.join("\n")
    );
    assert_eq!(
        api.revision().await,
        rev,
        "a refused URL bumped the revision"
    );
    assert!(api.wh_list().await.is_empty(), "a refused URL was stored");
    assert_eq!(
        api.event_head().await,
        head,
        "a refused URL emitted an event"
    );

    // The allowed side (and the negative control of the table above).
    let mut allowed: Vec<String> = vec![
        s("https://127.0.0.1:9000/hook"),
        s("https://localhost:9000/hook"),
        s("https://[::1]:9000/hook"),
        s("https://10.0.0.5/hook"),
        s("https://10.255.255.255:8443/hook"),
        s("https://172.16.0.1/hook"),
        s("https://172.31.255.255/hook"),
        s("https://192.168.1.10:8080/hook"),
        s("https://[fc00::1]/hook"),
        s("https://[fd12:3456::1]:8443/hook"),
        s("https://100.64.0.1/hook"),
        s("https://203.0.113.7/hook"),
        s("https://hooks.example.com/nca"),
        s("https://hooks.example.com:7400/nca"),
        s("https://[::ffff:10.0.0.1]/hook"),
        s("https://169.253.255.255/hook"),
    ];
    // a machine of the cluster is allowed on a port that is not the daemon's
    for n in &env.c.nodes {
        allowed.push(format!("https://{}:9000/hook", n.advertise().ip()));
        allowed.push(format!("https://{}:9443/hook", n.listen().ip()));
    }
    let wrong = acceptances(&api, &allowed).await;
    assert!(wrong.is_empty(), "wrongly refused:\n{}", wrong.join("\n"));

    // Update: a valid webhook cannot be edited to a refused URL, and keeps the old one.
    put_url(&api, "https://10.0.0.5/hook").await.ok();
    let rev = api.revision().await;
    let wrong = refusals(
        &api,
        &[
            s("https://169.254.169.254/latest"),
            s("https://[fe80::1]/"),
            s("https://127.1/"),
            s("https://localhost:7400/"),
            s("https://0.0.0.0/"),
            format!("https://{}:7400/", env.c.nodes[1].advertise().ip()),
        ],
    )
    .await;
    assert!(wrong.is_empty(), "on update:\n{}", wrong.join("\n"));
    assert_eq!(
        api.revision().await,
        rev,
        "a refused update bumped the revision"
    );
    assert_eq!(
        api.wh_get("w").await.ok()["url"],
        json!("https://10.0.0.5/hook"),
        "a refused update changed the stored URL"
    );
    // Control: the same update to an allowed URL commits.
    put_url(&api, "https://10.0.0.6/hook").await.ok();
    assert_eq!(
        api.wh_get("w").await.ok()["url"],
        json!("https://10.0.0.6/hook")
    );
    assert!(api.revision().await > rev);
    env.shutdown().await;
}

/// SEC-040, DECISIONS.md point 29: with the switch OFF (the production default) loopback is
/// refused at `url` whatever the port: `127.0.0.1`, any `127.x.y.z`, `[::1]`, `[::ffff:127.0.0.1]`,
/// `localhost` and `x.localhost`, on a port that is no daemon port too. Negative control: private
/// ranges, public addresses and host names are accepted by the same daemon, and the same
/// loopback URL is accepted by a daemon with the switch on (the first test and every delivery test).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn sec040_loopback_is_refused_when_the_switch_is_off() {
    let env = Env::new(1, 1, Some(hooks_loopback_off)).await;
    let api = env.api();
    api.secret_put(KEY, SECRET).await.ok();
    let rev = api.revision().await;
    let s = |x: &str| x.to_string();
    let refused = vec![
        s("https://127.0.0.1:9000/hook"),
        s("https://127.0.0.1/hook"),
        s("https://127.9.9.9:8443/hook"),
        s("https://[::1]:9000/hook"),
        s("https://[::ffff:127.0.0.1]:9000/hook"),
        s("https://localhost:9000/hook"),
        s("https://localhost/hook"),
        s("https://anything.localhost:9000/hook"),
        s("https://127.0.0.1:7400/"),
        s("https://localhost:2019/"),
        // the classes that do not depend on the switch are refused here too
        s("https://169.254.169.254/latest"),
        s("https://0.0.0.0/"),
        s("https://127.1/"),
    ];
    let wrong = refusals(&api, &refused).await;
    assert!(wrong.is_empty(), "{}", wrong.join("\n"));
    assert_eq!(api.revision().await, rev);
    assert!(api.wh_list().await.is_empty());

    let allowed = vec![
        s("https://10.1.2.3:9000/hook"),
        s("https://192.168.0.2/hook"),
        s("https://172.20.0.9:8443/hook"),
        s("https://[fd00::5]:9000/hook"),
        s("https://203.0.113.9/hook"),
        s("https://hooks.example.com:9000/hook"),
    ];
    let wrong = acceptances(&api, &allowed).await;
    assert!(wrong.is_empty(), "{}", wrong.join("\n"));
    env.shutdown().await;
}

// ═════════════════════════════════ delivery ═════════════════════════════════

/// SEC-040, the delivery-time half (DNS rebinding): a URL whose host NAME passes the declaration
/// (a name is not resolved at create) but resolves to a refused address at delivery is never
/// connected to. The receiver is a listener on that very address that counts connections.
/// Switch OFF, name -> loopback: 0 connections over the whole life of the delivery; the attempt
/// fails with the reason (the name, the address, "loopback", "not delivered"), the row is
/// `pending` with `attempts` rising on the normal backoff (100 ms doubling to 800 ms in this
/// harness: ten attempts take about 5.5 s, never a burst), then `failed` with 10 attempts (the
/// dead letter) and stays there (no retry storm after it); the next event is handled the same;
/// `webhooks.test` answers `ok: false` with the same reason and makes 0 connections; the secret
/// is nowhere in the message. Negative control: a daemon with the switch ON and the same URL
/// connects to the same listener (so the counter works, and the rule is what stopped the
/// request); with the switch on, the same name on the daemon's own port 2019 is refused at
/// delivery again, 0 connections.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn sec040_a_name_that_resolves_to_a_refused_address_is_never_connected_to() {
    let (name, ip) = name_of_loopback();
    let counter = Counter::bind(SocketAddr::new(ip, 0)).await;
    let port = counter.addr.port();
    let url = format!("https://{name}:{port}/hook");

    let env = Env::new(2, 1, Some(hooks_loopback_off)).await;
    let api = env.api();
    api.secret_put(KEY, SECRET).await.ok();
    // The name passes the declaration (it is checked on the address it resolves to).
    let dep = api
        .wh_put(wh_json("rebind", &url, &["run.started"], KEY))
        .await
        .ok();
    assert_eq!(dep["action"], json!("created"), "{dep}");

    // webhooks.test: the same rule, no connection.
    let t = api.wh_test("rebind").await.ok();
    assert_eq!(t["ok"], json!(false), "{t}");
    let msg = t["message"].as_str().unwrap_or_default().to_string();
    assert!(
        msg.contains(&name) && msg.contains("loopback") && msg.contains("not delivered"),
        "the refusal names the host and the reason: {t}"
    );
    assert!(!msg.contains(SECRET));
    assert_eq!(
        counter.connections(),
        0,
        "webhooks.test connected to a refused address"
    );

    // A real delivery: failed attempts on the normal backoff, then the dead letter.
    let e1 = inject(&env.c, "run.started", json!({"tag": "one"})).await;
    let e2 = inject(&env.c, "run.started", json!({"tag": "two"})).await;
    let t0 = Instant::now();
    let observed: Arc<Mutex<Vec<(u64, Duration)>>> = Arc::default();
    let log = wait_until(
        Duration::from_secs(60),
        "the first delivery is dead-lettered",
        || {
            let api = api.clone();
            let observed = observed.clone();
            async move {
                let log = api.wh_deliveries("rebind").await;
                if let Some(d) = delivery_of(&log, e1) {
                    let n = d["attempts"].as_u64().unwrap_or(0);
                    let mut seen = observed.lock().unwrap();
                    if seen.last().map_or(0, |(n, _)| *n) != n {
                        seen.push((n, t0.elapsed()));
                    }
                }
                let done = failed_row(&log, e1).is_some();
                done.then_some(log)
            }
        },
    )
    .await;
    let seen = observed.lock().unwrap().clone();
    let row = failed_row(&log, e1).unwrap();
    assert_eq!(
        row["attempts"],
        json!(10),
        "ten attempts, then the dead letter: {row}"
    );
    let reason = row["message"].as_str().unwrap_or_default();
    assert!(
        reason.contains(&name) && reason.contains("loopback") && reason.contains("not delivered"),
        "the dead letter says why: {row}"
    );
    assert!(!reason.contains(SECRET));
    // No retry storm: nine back-offs of 0.1, 0.2, 0.4 and six of 0.8 s (+-10 %) separate the
    // ten attempts. The first attempt may start before the first poll and the last attempt's
    // outcome is committed after it, so the span observed from the first value >= 1 to the end
    // is at least the sum of the delays (5.5 s) less the first one.
    let first = seen
        .iter()
        .find(|(n, _)| *n >= 1)
        .map(|(_, at)| *at)
        .unwrap_or(t0.elapsed());
    let span = t0.elapsed() - first;
    assert!(
        span >= Duration::from_millis(4_000),
        "ten attempts within {span:?} is a retry storm (the back-off needs ~5.5 s): {seen:?}"
    );
    assert!(
        seen.windows(2).all(|w| w[0].0 < w[1].0),
        "attempts went backwards: {seen:?}"
    );
    // The second event gets the same treatment, one at a time and after the first (the webhook
    // moves on only once the dead letter is committed).
    wait_until(
        Duration::from_secs(60),
        "the second delivery is dead-lettered",
        || {
            let api = api.clone();
            async move { failed_row(&api.wh_deliveries("rebind").await, e2).map(|_| ()) }
        },
    )
    .await;
    // After the dead letters nothing is retried.
    tokio::time::sleep(Duration::from_millis(1_500)).await;
    let log = api.wh_deliveries("rebind").await;
    for e in [e1, e2] {
        let d = delivery_of(&log, e).unwrap();
        assert_eq!(
            (d["state"].clone(), d["attempts"].clone()),
            (json!("failed"), json!(10)),
            "a dead letter was retried: {d}"
        );
    }
    assert_eq!(
        counter.connections(),
        0,
        "the daemon connected to an address the rule refuses ({} connections)",
        counter.connections()
    );
    env.shutdown().await;

    // Negative control: switch on, same name, same listener: the daemon connects.
    let on = Env::new(3, 1, Some(hooks)).await;
    let api = on.api();
    api.secret_put(KEY, SECRET).await.ok();
    api.wh_put(wh_json("rebind", &url, &["run.started"], KEY))
        .await
        .ok();
    let t = api.wh_test("rebind").await.ok();
    assert_eq!(
        t["ok"],
        json!(false),
        "the listener never answers HTTP: {t}"
    );
    assert!(
        !t["message"]
            .as_str()
            .unwrap_or_default()
            .contains("not delivered"),
        "with the switch on the address is not refused: {t}"
    );
    assert!(
        counter.connections() >= 1,
        "the control did not connect: the counter or the setup is broken"
    );
    // ... but the daemon's own port stays refused with the switch on, also for a name.
    let daemon_port = Counter::bind(SocketAddr::new(ip, 2019)).await;
    api.wh_put(wh_json(
        "own-port",
        &format!("https://{name}:2019/load"),
        &["run.started"],
        KEY,
    ))
    .await
    .ok();
    let t = api.wh_test("own-port").await.ok();
    assert_eq!(t["ok"], json!(false), "{t}");
    assert!(
        t["message"]
            .as_str()
            .unwrap_or_default()
            .contains("port of the daemon"),
        "{t}"
    );
    let e = inject(&on.c, "run.started", json!({"tag": "own"})).await;
    wait_until(
        Duration::from_secs(20),
        "an attempt at the daemon port is recorded",
        || {
            let api = api.clone();
            async move {
                let log = api.wh_deliveries("own-port").await;
                delivery_of(&log, e)
                    .filter(|d| d["attempts"].as_u64().unwrap_or(0) >= 2)
                    .map(|_| ())
            }
        },
    )
    .await;
    assert_eq!(
        daemon_port.connections(),
        0,
        "a delivery connected to the daemon's own port"
    );
    on.shutdown().await;
}
