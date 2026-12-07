//! Tester harness for the admission wave (EDGE-010, EDGE-012, EDGE-013, EDGE-016, EDGE-005,
//! RES-008). Simulated clusters, raw JSON through `PUT /v1/blueprint` and
//! `POST /v1/blueprint/plan`. Each case checks: both routes answer `invalid` and name the
//! offending path or entries, the committed state is byte-equal before and after, and the
//! valid twin is accepted by both routes.

mod support;

use nabedra_container_apps::ErrorCode;
use serde_json::{Value, json};
use support::*;

fn set(doc: &mut Value, ptr: &str, v: Option<Value>) {
    let (parent, last) = ptr.rsplit_once('/').expect("pointer");
    let p = if parent.is_empty() {
        &mut *doc
    } else {
        doc.pointer_mut(parent)
            .unwrap_or_else(|| panic!("no parent for {ptr}"))
    };
    match p {
        Value::Object(o) => match v {
            Some(v) => {
                o.insert(last.to_string(), v);
            }
            None => {
                o.remove(last);
            }
        },
        Value::Array(a) => {
            if last == "-" {
                a.push(v.unwrap());
            } else {
                let i: usize = last.parse().unwrap();
                match v {
                    Some(v) => a[i] = v,
                    None => {
                        a.remove(i);
                    }
                }
            }
        }
        _ => panic!("bad parent for {ptr}"),
    }
}

fn edit(base: &Value, edits: &[(&str, Option<Value>)]) -> Value {
    let mut d = base.clone();
    for (p, v) in edits {
        set(&mut d, p, v.clone());
    }
    d
}

fn base() -> Value {
    json!({
      "cells": [{"name": "edge"}],
      "registries": [{"name": "reg", "url": "registry.test",
                      "auth": {"username": "u", "password": {"secret": "regpw"}}}],
      "apps": [
        {"name": "web",
         "secrets": {"TOKEN": "apitoken"},
         "pods": [
           {"name": "fe", "image": "img/fe:1", "replicas": 0, "ports": [8080],
            "depends_on": ["be"],
            "readiness": {"type": "http", "path": "/ready", "interval": "5s", "timeout": "2s", "retries": 2},
            "lifecycle": {"grace_period": "10s", "drain_timeout": "1m"},
            "resources": {"cpu": 0.1, "memory": "32Mi"}},
           {"name": "be", "image": "img/be:1", "replicas": 1, "ports": [9090],
            "mounts": [{"volume": "data", "path": "/data"}],
            "resources": {"requests": {"cpu": 0.1, "memory": "32Mi"},
                          "limits": {"cpu": 0.5, "memory": "64Mi"}}}
         ],
         "volumes": [{"name": "data", "type": "persistent", "scope": "pod", "size": "10Mi"}],
         "routes": [{"name": "r1", "domain": "web.test", "target": "fe:8080", "path": "/"}],
         "jobs": [{"name": "j1", "image": "img/j:1", "timeout": "30s", "retries": 2,
                   "resources": {"cpu": 0.1, "memory": "32Mi"}}],
         "crons": [{"name": "c1", "schedule": "*/5 * * * *", "job": "j1", "timezone": "Europe/Madrid"}],
         "connections": [{"name": "c-web-api", "source": "web", "target": "api/srv", "ports": [7000]}]},
        {"name": "api",
         "resources": {"cpu": 2.0, "memory": "1Gi"},
         "pods": [{"name": "srv", "image": "img/api:1", "replicas": 1, "ports": [7000],
                   "resources": {"cpu": 0.1, "memory": "32Mi"}}]},
        {"name": "worker",
         "pods": [{"name": "w", "image": "img/w:1", "replicas": 1,
                   "resources": {"cpu": 0.1, "memory": "32Mi"},
                   "autoscaling": {"min_replicas": 1, "max_replicas": 2,
                                   "metrics": [{"type": "cpu", "target": 0.9}], "cooldown": "60s"}}]}
      ],
      "autoscaling": [{"name": "scale1", "cell": "edge", "min_machines": 0, "max_machines": 1,
                       "idle_timeout": "10m"}]
    })
}

async fn three(test_id: u8) -> Cluster {
    let mut c = Cluster::new(test_id).await;
    for _ in 0..3 {
        c.add_node(NodeOpts {
            ingress: true,
            ..Default::default()
        })
        .await;
    }
    c.init(0).await;
    c.join(1).await;
    c.join(2).await;
    c.wait_voters(3).await;
    c
}

async fn snapshot(c: &Cluster, admin: &Admin) -> Value {
    let mut m = serde_json::Map::new();
    m.insert(
        "status".into(),
        admin
            .get("/v1/status")
            .await
            .map(|s| s["revision"].clone())
            .unwrap_or(Value::Null),
    );
    m.insert(
        "blueprint".into(),
        admin.get("/v1/blueprint").await.unwrap_or(Value::Null),
    );
    let apps = admin.list_all("/v1/apps").await.unwrap_or_default();
    m.insert("apps".into(), json!(apps));
    for p in [
        "/v1/cells",
        "/v1/registries",
        "/v1/secrets",
        "/v1/blueprint/history",
        "/v1/webhooks",
        "/v1/autoscaling",
    ] {
        m.insert(p.into(), json!(admin.list_all(p).await.unwrap_or_default()));
    }
    for a in &apps {
        let name = a["name"].as_str().unwrap_or("");
        for k in ["pods", "volumes", "routes", "jobs", "crons", "connections"] {
            let p = format!("/v1/apps/{name}/{k}");
            m.insert(
                p.clone(),
                json!(admin.list_all(&p).await.unwrap_or_default()),
            );
        }
    }
    let events = admin
        .list_all("/v1/events?cursor=0")
        .await
        .unwrap_or_default();
    let keep = [
        "blueprint.",
        "app.created",
        "app.updated",
        "app.deleted",
        "cell.",
        "route.created",
        "route.deleted",
    ];
    let n = events
        .iter()
        .filter(|e| {
            e["type"]
                .as_str()
                .is_some_and(|t| keep.iter().any(|k| t.starts_with(k)))
        })
        .count();
    m.insert("events".into(), json!(n));
    m.insert(
        "connections_top".into(),
        json!(admin.list_all("/v1/connections").await.unwrap_or_default()),
    );
    let starts = c
        .world
        .calls()
        .iter()
        .filter(|x| matches!(x.op, Op::Create | Op::Start))
        .count();
    m.insert("container_starts".into(), json!(starts));
    let routes: Vec<Value> = c
        .nodes
        .iter()
        .map(|n| serde_json::to_value(n.proxy.last_routes()).unwrap())
        .collect();
    m.insert("proxy".into(), json!(routes));
    Value::Object(m)
}

async fn all_ready(c: &Cluster, admin: &Admin, what: &str) {
    wait_for(std::time::Duration::from_secs(90), what, || async {
        let Ok(bp) = admin.blueprint().await else {
            return false;
        };
        for a in &bp.apps {
            for p in &a.pods {
                if p.replicas == 0 {
                    continue;
                }
                match admin.instances(&a.name, &p.name).await {
                    Ok(l) if l.iter().filter(|i| i.is_ready()).count() as u32 >= p.replicas => {}
                    _ => return false,
                }
            }
        }
        let _ = c;
        true
    })
    .await;
    tokio::time::sleep(std::time::Duration::from_secs(1)).await;
}

struct Outcome {
    id: String,
    ok: bool,
    detail: String,
}

fn msg(r: &Result<Value, nabedra_container_apps::Error>) -> String {
    match r {
        Ok(v) => format!(
            "ACCEPTED {}",
            v.to_string().chars().take(120).collect::<String>()
        ),
        Err(e) => format!("{:?}: {}", e.code, e.message),
    }
}

fn is_invalid(r: &Result<Value, nabedra_container_apps::Error>) -> bool {
    matches!(r, Err(e) if e.code == ErrorCode::Invalid)
}

/// bad: refused by apply and plan, message contains every `expect`, state unchanged.
/// twin: accepted by plan and apply.
async fn case(
    c: &Cluster,
    admin: &Admin,
    id: &str,
    bad: &Value,
    twin: &Value,
    expect: &[&str],
    prune_bad: bool,
    out: &mut Vec<Outcome>,
) {
    // Wait until reconciliation noise (route readiness, proxy reloads) has stopped.
    let mut prev = snapshot(c, admin).await;
    for _ in 0..20 {
        tokio::time::sleep(std::time::Duration::from_millis(1500)).await;
        let now = snapshot(c, admin).await;
        let same = now == prev;
        prev = now;
        if same {
            break;
        }
    }
    let before = prev;
    let path = if prune_bad {
        "/v1/blueprint?prune=true"
    } else {
        "/v1/blueprint"
    };
    let put = admin.call("PUT", path, Some(bad.clone()), &[]).await;
    let plan_path = if prune_bad {
        "/v1/blueprint/plan?prune=true"
    } else {
        "/v1/blueprint/plan"
    };
    let plan = admin.post(plan_path, bad.clone()).await;
    let after = snapshot(c, admin).await;
    let mut problems = Vec::new();
    for (what, r) in [("PUT", &put), ("plan", &plan)] {
        if !is_invalid(r) {
            problems.push(format!("{what} -> {}", msg(r)));
        } else {
            let m = r.as_ref().unwrap_err().message.clone();
            for e in expect {
                if !m.contains(e) {
                    problems.push(format!("{what} message lacks {e:?}: {m}"));
                }
            }
        }
    }
    if before != after {
        let keys: Vec<&String> = before
            .as_object()
            .unwrap()
            .keys()
            .filter(|k| before[k.as_str()] != after[k.as_str()])
            .collect();
        problems.push(format!("state changed: {keys:?}"));
    }
    // twin
    let tplan = admin.post("/v1/blueprint/plan", twin.clone()).await;
    let tput = admin
        .call("PUT", "/v1/blueprint", Some(twin.clone()), &[])
        .await;
    if tplan.is_err() || tput.is_err() {
        problems.push(format!("twin plan {} / apply {}", msg(&tplan), msg(&tput)));
    }
    let detail = if problems.is_empty() {
        format!(
            "refused: {}",
            msg(&put).chars().take(200).collect::<String>()
        )
    } else {
        problems.join(" | ")
    };
    println!(
        "CASE {id} {} {detail}",
        if problems.is_empty() { "OK" } else { "BAD" }
    );
    out.push(Outcome {
        id: id.into(),
        ok: problems.is_empty(),
        detail,
    });
}

fn summary(out: &[Outcome]) {
    let bad: Vec<_> = out.iter().filter(|o| !o.ok).collect();
    println!(
        "SUMMARY total={} ok={} bad={}",
        out.len(),
        out.len() - bad.len(),
        bad.len()
    );
    for b in &bad {
        println!("BADCASE {}: {}", b.id, b.detail);
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge010_malformed_blueprints() {
    let mut cluster = three(231).await;
    let leader = cluster.leader().await;
    let admin = cluster.admin_of(leader);
    admin.set_secret("regpw", "x").await.unwrap();
    admin.set_secret("apitoken", "y").await.unwrap();
    let b = base();
    // The base itself must apply.
    let plan = admin.post("/v1/blueprint/plan", b.clone()).await;
    assert!(plan.is_ok(), "base plan: {}", msg(&plan));
    let put = admin
        .call("PUT", "/v1/blueprint", Some(b.clone()), &[])
        .await;
    assert!(put.is_ok(), "base apply: {}", msg(&put));
    all_ready(&cluster, &admin, "base ready").await;

    let s = |x: &str| Some(json!(x));
    let n = |x: i64| Some(json!(x));
    // (id, pointer, bad, good, expected path)
    let cases: Vec<(&str, &str, Option<Value>, Option<Value>, &str)> = vec![
        ("unknown-top", "/bogus", n(1), None, "bogus"),
        ("unknown-app", "/apps/0/bogus", n(1), None, "apps[0].bogus"),
        (
            "unknown-pod",
            "/apps/0/pods/0/bogus",
            n(1),
            None,
            "apps[0].pods[0].bogus",
        ),
        (
            "unknown-readiness",
            "/apps/0/pods/0/readiness/bogus",
            n(1),
            None,
            "apps[0].pods[0].readiness.bogus",
        ),
        (
            "unknown-lifecycle",
            "/apps/0/pods/0/lifecycle/bogus",
            n(1),
            None,
            "apps[0].pods[0].lifecycle.bogus",
        ),
        (
            "unknown-route",
            "/apps/0/routes/0/bogus",
            n(1),
            None,
            "apps[0].routes[0].bogus",
        ),
        (
            "unknown-volume",
            "/apps/0/volumes/0/bogus",
            n(1),
            None,
            "apps[0].volumes[0].bogus",
        ),
        (
            "unknown-job",
            "/apps/0/jobs/0/bogus",
            n(1),
            None,
            "apps[0].jobs[0].bogus",
        ),
        (
            "unknown-cron",
            "/apps/0/crons/0/bogus",
            n(1),
            None,
            "apps[0].crons[0].bogus",
        ),
        (
            "unknown-resources",
            "/apps/0/pods/0/resources/bogus",
            n(1),
            None,
            "apps[0].pods[0].resources.bogus",
        ),
        (
            "unknown-limits",
            "/apps/0/pods/1/resources/limits/bogus",
            n(1),
            None,
            "apps[0].pods[1].resources.limits.bogus",
        ),
        (
            "unknown-connection",
            "/apps/0/connections/0/bogus",
            n(1),
            None,
            "apps[0].connections[0].bogus",
        ),
        (
            "unknown-registry-auth",
            "/registries/0/auth/bogus",
            n(1),
            None,
            "registries[0].auth.bogus",
        ),
        (
            "unknown-autoscaling",
            "/apps/2/pods/0/autoscaling/bogus",
            n(1),
            None,
            "apps[2].pods[0].autoscaling.bogus",
        ),
        (
            "unknown-machine-autoscaling",
            "/autoscaling/0/bogus",
            n(1),
            None,
            "autoscaling[0].bogus",
        ),
        (
            "type-replicas-string",
            "/apps/0/pods/0/replicas",
            s("two"),
            n(1),
            "apps[0].pods[0].replicas",
        ),
        (
            "type-ports-string",
            "/apps/0/pods/0/ports",
            s("8080"),
            Some(json!([8080])),
            "apps[0].pods[0].ports",
        ),
        (
            "type-name-number",
            "/apps/2/name",
            n(5),
            s("worker"),
            "apps[2].name",
        ),
        (
            "type-env-int",
            "/apps/0/env",
            Some(json!({"A": 1})),
            Some(json!({"A": "1"})),
            "apps[0].env",
        ),
        (
            "type-apps-object",
            "/apps",
            Some(json!({})),
            Some(base()["apps"].clone()),
            "apps",
        ),
        (
            "type-cpu-string",
            "/apps/0/pods/0/resources/cpu",
            s("1"),
            Some(json!(0.1)),
            "apps[0].pods[0].resources.cpu",
        ),
        (
            "type-retries-string",
            "/apps/0/jobs/0/retries",
            s("3"),
            n(2),
            "apps[0].jobs[0].retries",
        ),
        (
            "dur-interval-10x",
            "/apps/0/pods/0/readiness/interval",
            s("10x"),
            s("5s"),
            "apps[0].pods[0].readiness.interval",
        ),
        (
            "dur-interval-neg",
            "/apps/0/pods/0/readiness/interval",
            s("-5s"),
            s("5s"),
            "apps[0].pods[0].readiness.interval",
        ),
        (
            "dur-interval-zero",
            "/apps/0/pods/0/readiness/interval",
            s("0s"),
            s("5s"),
            "apps[0].pods[0].readiness.interval",
        ),
        (
            "dur-interval-empty",
            "/apps/0/pods/0/readiness/interval",
            s(""),
            s("5s"),
            "apps[0].pods[0].readiness.interval",
        ),
        (
            "dur-timeout-zero",
            "/apps/0/pods/0/readiness/timeout",
            s("0s"),
            s("2s"),
            "apps[0].pods[0].readiness.timeout",
        ),
        (
            "dur-job-timeout-zero",
            "/apps/0/jobs/0/timeout",
            s("0s"),
            s("30s"),
            "apps[0].jobs[0].timeout",
        ),
        (
            "dur-job-timeout-neg",
            "/apps/0/jobs/0/timeout",
            s("-5s"),
            s("30s"),
            "apps[0].jobs[0].timeout",
        ),
        (
            "dur-job-timeout-10x",
            "/apps/0/jobs/0/timeout",
            s("10x"),
            s("30s"),
            "apps[0].jobs[0].timeout",
        ),
        (
            "dur-job-timeout-numneg",
            "/apps/0/jobs/0/timeout",
            n(-5),
            s("30s"),
            "apps[0].jobs[0].timeout",
        ),
        (
            "dur-grace",
            "/apps/0/pods/0/lifecycle/grace_period",
            s("5 minutes"),
            s("10s"),
            "apps[0].pods[0].lifecycle.grace_period",
        ),
        (
            "dur-drain-neg",
            "/apps/0/pods/0/lifecycle/drain_timeout",
            s("-1m"),
            s("1m"),
            "apps[0].pods[0].lifecycle.drain_timeout",
        ),
        (
            "dur-cooldown",
            "/apps/2/pods/0/autoscaling/cooldown",
            s("abc"),
            s("60s"),
            "apps[2].pods[0].autoscaling.cooldown",
        ),
        (
            "dur-machine-idle",
            "/autoscaling/0/idle_timeout",
            s("10x"),
            s("10m"),
            "autoscaling[0].idle_timeout",
        ),
        (
            "size-volume-8GB2",
            "/apps/0/volumes/0/size",
            s("8GB2"),
            s("10Mi"),
            "apps[0].volumes[0].size",
        ),
        (
            "size-volume-neg",
            "/apps/0/volumes/0/size",
            s("-1Mi"),
            s("10Mi"),
            "apps[0].volumes[0].size",
        ),
        (
            "size-memory-8GB2",
            "/apps/0/pods/0/resources/memory",
            s("8GB2"),
            s("32Mi"),
            "apps[0].pods[0].resources.memory",
        ),
        (
            "size-memory-neg",
            "/apps/0/pods/0/resources/memory",
            s("-1Mi"),
            s("32Mi"),
            "apps[0].pods[0].resources.memory",
        ),
        (
            "size-limit-memory",
            "/apps/0/pods/1/resources/limits/memory",
            s("1.2.3Gi"),
            s("64Mi"),
            "apps[0].pods[1].resources.limits.memory",
        ),
        (
            "size-quota",
            "/apps/1/resources/memory",
            s("lots"),
            s("1Gi"),
            "apps[1].resources.memory",
        ),
        (
            "cpu-negative",
            "/apps/0/pods/0/resources/cpu",
            n(-1),
            Some(json!(0.1)),
            "apps[0].pods[0].resources.cpu",
        ),
        (
            "cpu-request-negative",
            "/apps/0/pods/1/resources/requests/cpu",
            Some(json!(-0.5)),
            Some(json!(0.1)),
            "apps[0].pods[1].resources.requests.cpu",
        ),
        (
            "cpu-limit-negative",
            "/apps/0/pods/1/resources/limits/cpu",
            n(-2),
            Some(json!(0.5)),
            "apps[0].pods[1].resources.limits.cpu",
        ),
        (
            "cpu-quota-negative",
            "/apps/1/resources/cpu",
            n(-2),
            Some(json!(2.0)),
            "apps[1].resources.cpu",
        ),
        (
            "cron-garbage",
            "/apps/0/crons/0/schedule",
            s("not a cron"),
            s("*/5 * * * *"),
            "apps[0].crons[0].schedule",
        ),
        (
            "cron-never",
            "/apps/0/crons/0/schedule",
            s("0 0 30 2 *"),
            s("0 0 28 2 *"),
            "apps[0].crons[0].schedule",
        ),
        (
            "cron-range",
            "/apps/0/crons/0/schedule",
            s("61 * * * *"),
            s("59 * * * *"),
            "apps[0].crons[0].schedule",
        ),
        (
            "cron-tz",
            "/apps/0/crons/0/timezone",
            s("Mars/Phobos"),
            s("Europe/Madrid"),
            "apps[0].crons[0].timezone",
        ),
        (
            "retries-negative",
            "/apps/0/jobs/0/retries",
            n(-1),
            n(2),
            "apps[0].jobs[0].retries",
        ),
        (
            "retries-health-zero",
            "/apps/0/pods/0/readiness/retries",
            n(0),
            n(2),
            "apps[0].pods[0].readiness.retries",
        ),
        (
            "name-uppercase",
            "/apps/2/pods/0/name",
            s("Bad_Name"),
            s("w"),
            "apps[2].pods[0].name",
        ),
    ];
    let mut out = Vec::new();
    for (id, ptr, bad, good, expect) in &cases {
        let bd = edit(&b, &[(ptr, bad.clone())]);
        let tw = edit(&b, &[(ptr, good.clone())]);
        case(&cluster, &admin, id, &bd, &tw, &[expect], false, &mut out).await;
    }
    // A document with five defects names five paths.
    let five = edit(
        &b,
        &[
            ("/apps/0/pods/0/readiness/interval", s("10x")),
            ("/apps/0/jobs/0/timeout", s("0s")),
            ("/apps/0/volumes/0/size", s("8GB2")),
            ("/apps/0/crons/0/schedule", s("0 0 30 2 *")),
            ("/apps/2/pods/0/bogus", n(1)),
        ],
    );
    case(
        &cluster,
        &admin,
        "five-defects",
        &five,
        &b,
        &[
            "apps[0].pods[0].readiness.interval",
            "apps[0].jobs[0].timeout",
            "apps[0].volumes[0].size",
            "apps[0].crons[0].schedule",
            "apps[2].pods[0].bogus",
        ],
        false,
        &mut out,
    )
    .await;
    println!("CORPUS EDGE-010 cases={}", out.len());
    summary(&out);
    cluster.shutdown_all().await;
    assert!(out.iter().all(|o| o.ok), "see BADCASE lines");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge012_dangling_and_cycles() {
    let mut cluster = three(232).await;
    let leader = cluster.leader().await;
    let admin = cluster.admin_of(leader);
    admin.set_secret("regpw", "x").await.unwrap();
    admin.set_secret("apitoken", "y").await.unwrap();
    admin.set_secret("hooksecret", "z").await.unwrap();
    let b = base();
    let put = admin
        .call("PUT", "/v1/blueprint", Some(b.clone()), &[])
        .await;
    assert!(put.is_ok(), "base apply: {}", msg(&put));
    all_ready(&cluster, &admin, "base ready").await;
    let s = |x: &str| Some(json!(x));
    let pod = |name: &str, deps: &[&str]| json!({"name": name, "image": "img/x:1", "replicas": 0, "depends_on": deps});
    let mut out = Vec::new();
    let mut run =
        |id: &'static str, bad: Value, twin: Value, expect: Vec<&'static str>, prune: bool| {
            (id, bad, twin, expect, prune)
        };
    let list = vec![
        run(
            "mount-missing-volume",
            edit(&b, &[("/apps/0/pods/1/mounts/0/volume", s("ghostvol"))]),
            b.clone(),
            vec!["ghostvol"],
            false,
        ),
        run(
            "secret-not-set",
            edit(&b, &[("/apps/0/secrets/TOKEN", s("ghostsecret"))]),
            b.clone(),
            vec!["ghostsecret"],
            false,
        ),
        run(
            "registry-secret-not-set",
            edit(&b, &[("/registries/0/auth/password/secret", s("ghostpw"))]),
            b.clone(),
            vec!["ghostpw"],
            false,
        ),
        run(
            "image-missing-registry",
            edit(
                &b,
                &[("/apps/2/pods/0/image", s("ghost.registry.example/w:1"))],
            ),
            edit(&b, &[("/apps/2/pods/0/image", s("registry.test/w:1"))]),
            vec!["ghost.registry.example"],
            false,
        ),
        run(
            "depends-on-missing-pod",
            edit(
                &b,
                &[("/apps/0/pods/0/depends_on", Some(json!(["ghostpod"])))],
            ),
            b.clone(),
            vec!["ghostpod"],
            false,
        ),
        run(
            "route-target-missing-pod",
            edit(&b, &[("/apps/0/routes/0/target", s("ghosttarget:8080"))]),
            b.clone(),
            vec!["ghosttarget"],
            false,
        ),
        run(
            "connection-source-missing-app",
            edit(&b, &[("/apps/0/connections/0/source", s("ghostsrc"))]),
            b.clone(),
            vec!["ghostsrc"],
            false,
        ),
        run(
            "connection-target-missing-pod",
            edit(&b, &[("/apps/0/connections/0/target", s("api/ghostpod2"))]),
            b.clone(),
            vec!["ghostpod2"],
            false,
        ),
        run(
            "connection-target-missing-app",
            edit(&b, &[("/apps/0/connections/0/target", s("ghostapp/srv"))]),
            b.clone(),
            vec!["ghostapp"],
            false,
        ),
        run(
            "machine-autoscaling-missing-cell",
            edit(&b, &[("/autoscaling/0/cell", s("ghostcell1"))]),
            b.clone(),
            vec!["ghostcell1"],
            false,
        ),
        run(
            "pod-placement-missing-cell",
            edit(
                &b,
                &[(
                    "/apps/2/pods/0/placement",
                    Some(json!({"cells": ["ghostcell2"]})),
                )],
            ),
            edit(
                &b,
                &[("/apps/2/pods/0/placement", Some(json!({"cells": ["edge"]})))],
            ),
            vec!["ghostcell2"],
            false,
        ),
        run(
            "app-placement-missing-cell",
            edit(
                &b,
                &[("/apps/2/placement", Some(json!({"cells": ["ghostcell3"]})))],
            ),
            edit(
                &b,
                &[("/apps/2/placement", Some(json!({"cells": ["edge"]})))],
            ),
            vec!["ghostcell3"],
            false,
        ),
        run(
            "cron-missing-job",
            edit(&b, &[("/apps/0/crons/0/job", s("ghostjob"))]),
            b.clone(),
            vec!["ghostjob"],
            false,
        ),
        run(
            "job-mount-missing-volume",
            edit(
                &b,
                &[(
                    "/apps/0/jobs/0/mounts",
                    Some(json!([{"volume": "ghostvol2", "path": "/x"}])),
                )],
            ),
            b.clone(),
            vec!["ghostvol2"],
            false,
        ),
        run(
            "webhook-secret-missing",
            edit(
                &b,
                &[(
                    "/webhooks",
                    Some(
                        json!([{"name": "hk", "url": "http://127.0.0.1:9/h", "events": ["app.ready"], "secret": {"secret": "ghosthook"}}]),
                    ),
                )],
            ),
            edit(
                &b,
                &[(
                    "/webhooks",
                    Some(
                        json!([{"name": "hk", "url": "http://127.0.0.1:9/h", "events": ["app.ready"], "secret": {"secret": "hooksecret"}}]),
                    ),
                )],
            ),
            vec!["ghosthook"],
            false,
        ),
        run(
            "cycle-1-self",
            edit(&b, &[("/apps/2/pods/-", Some(pod("p1", &["p1"])))]),
            edit(&b, &[("/apps/2/pods/-", Some(pod("p1", &[])))]),
            vec!["p1"],
            false,
        ),
        run(
            "cycle-2",
            edit(
                &b,
                &[
                    ("/apps/2/pods/-", Some(pod("pa", &["pb"]))),
                    ("/apps/2/pods/-", Some(pod("pb", &["pa"]))),
                ],
            ),
            edit(
                &b,
                &[
                    ("/apps/2/pods/-", Some(pod("pa", &["pb"]))),
                    ("/apps/2/pods/-", Some(pod("pb", &[]))),
                ],
            ),
            vec!["pa", "pb"],
            false,
        ),
        run(
            "cycle-4",
            edit(
                &b,
                &[
                    ("/apps/2/pods/-", Some(pod("q1", &["q2"]))),
                    ("/apps/2/pods/-", Some(pod("q2", &["q3"]))),
                    ("/apps/2/pods/-", Some(pod("q3", &["q4"]))),
                    ("/apps/2/pods/-", Some(pod("q4", &["q1"]))),
                ],
            ),
            edit(
                &b,
                &[
                    ("/apps/2/pods/-", Some(pod("q1", &["q2"]))),
                    ("/apps/2/pods/-", Some(pod("q2", &["q3"]))),
                    ("/apps/2/pods/-", Some(pod("q3", &["q4"]))),
                    ("/apps/2/pods/-", Some(pod("q4", &[]))),
                ],
            ),
            vec!["q1", "q2", "q3", "q4"],
            false,
        ),
    ];
    for (id, bad, twin, expect, prune) in &list {
        case(&cluster, &admin, id, bad, twin, expect, *prune, &mut out).await;
    }
    // Prune: the document keeps a pod mounting a volume the prune removes (retain=false).
    let with_tmp = edit(
        &b,
        &[
            (
                "/apps/2/volumes",
                Some(
                    json!([{"name": "tmpv", "type": "persistent", "scope": "pod", "size": "10Mi", "retain": false}]),
                ),
            ),
            (
                "/apps/2/pods/0/mounts",
                Some(json!([{"volume": "tmpv", "path": "/t"}])),
            ),
        ],
    );
    let r = admin
        .call("PUT", "/v1/blueprint", Some(with_tmp.clone()), &[])
        .await;
    assert!(r.is_ok(), "prune setup apply: {}", msg(&r));
    let bad = edit(&with_tmp, &[("/apps/2/volumes", Some(json!([])))]);
    case(
        &cluster,
        &admin,
        "prune-leaves-dangling-mount",
        &bad,
        &with_tmp,
        &["tmpv"],
        true,
        &mut out,
    )
    .await;
    println!("CORPUS EDGE-012 cases={}", out.len());
    summary(&out);
    cluster.shutdown_all().await;
    assert!(out.iter().all(|o| o.ok), "see BADCASE lines");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge013_conflicts() {
    let mut cluster = three(233).await;
    let leader = cluster.leader().await;
    let admin = cluster.admin_of(leader);
    let owner = json!({
      "apps": [
        {"name": "owner", "pods": [{"name": "o", "image": "img/o:1", "replicas": 1, "ports": [80, 81],
                                   "resources": {"cpu": 0.1, "memory": "32Mi"}}],
         "routes": [{"name": "root", "domain": "a.test", "target": "o:80", "path": "/"}]},
        {"name": "second", "pods": [{"name": "s", "image": "img/s:1", "replicas": 1, "ports": [80],
                                    "resources": {"cpu": 0.1, "memory": "32Mi"},
                                    "autoscaling": {"min_replicas": 1, "max_replicas": 2, "metrics": [{"type": "cpu", "target": 0.9}], "cooldown": "60s"}},
                                    {"name": "noports", "image": "img/n:1", "replicas": 0}]}
      ],
      "autoscaling": [{"name": "scale1", "min_machines": 0, "max_machines": 2, "idle_timeout": "10m"}]
    });
    let put = admin
        .call("PUT", "/v1/blueprint", Some(owner.clone()), &[])
        .await;
    assert!(put.is_ok(), "owner apply: {}", msg(&put));
    all_ready(&cluster, &admin, "owner ready").await;
    let s = |x: &str| Some(json!(x));
    let route = |name: &str, domain: &str, target: &str, path: &str| json!({"name": name, "domain": domain, "target": target, "path": path});
    let mut out = Vec::new();
    let list: Vec<(&str, Value, Value, Vec<&str>)> = vec![
        (
            "dup-port",
            edit(&owner, &[("/apps/1/pods/0/ports", Some(json!([80, 80])))]),
            owner.clone(),
            vec!["ports[0]", "ports[1]"],
        ),
        (
            "route-undeclared-port",
            edit(
                &owner,
                &[(
                    "/apps/1/routes",
                    Some(json!([route("rx", "u.test", "s:8081", "/")])),
                )],
            ),
            edit(
                &owner,
                &[(
                    "/apps/1/routes",
                    Some(json!([route("rx", "u.test", "s:80", "/")])),
                )],
            ),
            vec!["8081"],
        ),
        (
            "route-port-on-pod-without-ports",
            edit(
                &owner,
                &[(
                    "/apps/1/routes",
                    Some(json!([route("rn", "n.test", "noports:8080", "/")])),
                )],
            ),
            edit(
                &owner,
                &[(
                    "/apps/1/routes",
                    Some(json!([route("rn", "n.test", "s:80", "/")])),
                )],
            ),
            vec!["8080"],
        ),
        (
            "route-dup-in-app",
            edit(
                &owner,
                &[(
                    "/apps/0/routes/-",
                    Some(route("dup", "a.test", "o:81", "/")),
                )],
            ),
            owner.clone(),
            vec!["root", "dup"],
        ),
        (
            "route-dup-across-apps",
            edit(
                &owner,
                &[
                    (
                        "/apps/1/routes",
                        Some(json!([route("x1", "z.test", "s:80", "/p")])),
                    ),
                    (
                        "/apps/0/routes/-",
                        Some(route("x0", "z.test", "o:80", "/p")),
                    ),
                ],
            ),
            edit(
                &owner,
                &[
                    (
                        "/apps/1/routes",
                        Some(json!([route("x1", "z.test", "s:80", "/p")])),
                    ),
                    (
                        "/apps/0/routes/-",
                        Some(route("x0", "z.test", "o:80", "/q")),
                    ),
                ],
            ),
            vec!["x1", "x0"],
        ),
        (
            "route-dup-vs-committed",
            edit(
                &owner,
                &[
                    ("/apps/0/routes", Some(json!([]))),
                    (
                        "/apps/1/routes",
                        Some(json!([route("steal", "a.test", "s:80", "/")])),
                    ),
                ],
            ),
            edit(
                &owner,
                &[(
                    "/apps/1/routes",
                    Some(json!([route("steal", "a.test", "s:80", "/steal")])),
                )],
            ),
            vec!["steal", "root"],
        ),
        (
            "cpu-requests-above-limits",
            edit(
                &owner,
                &[(
                    "/apps/1/pods/0/resources",
                    Some(json!({"requests": {"cpu": 2.0}, "limits": {"cpu": 1.0}})),
                )],
            ),
            edit(
                &owner,
                &[(
                    "/apps/1/pods/0/resources",
                    Some(json!({"requests": {"cpu": 1.0}, "limits": {"cpu": 1.0}})),
                )],
            ),
            vec!["requests.cpu", "limits.cpu"],
        ),
        (
            "memory-requests-above-limits",
            edit(
                &owner,
                &[(
                    "/apps/1/pods/0/resources",
                    Some(json!({"requests": {"memory": "128Mi"}, "limits": {"memory": "64Mi"}})),
                )],
            ),
            edit(
                &owner,
                &[(
                    "/apps/1/pods/0/resources",
                    Some(json!({"requests": {"memory": "64Mi"}, "limits": {"memory": "64Mi"}})),
                )],
            ),
            vec!["requests.memory", "limits.memory"],
        ),
        (
            "min-replicas-above-max",
            edit(
                &owner,
                &[("/apps/1/pods/0/autoscaling/min_replicas", Some(json!(5)))],
            ),
            owner.clone(),
            vec!["min_replicas", "max_replicas"],
        ),
        (
            "min-machines-above-max",
            edit(&owner, &[("/autoscaling/0/min_machines", Some(json!(5)))]),
            owner.clone(),
            vec!["min_machines", "max_machines"],
        ),
    ];
    for (id, bad, twin, expect) in &list {
        case(&cluster, &admin, id, bad, twin, expect, false, &mut out).await;
    }
    // Legal neighbours accepted.
    let mut neigh = Vec::new();
    for (id, doc) in [
        (
            "neighbour-same-domain-other-path",
            edit(
                &owner,
                &[(
                    "/apps/1/routes",
                    Some(json!([route("api", "a.test", "s:80", "/api")])),
                )],
            ),
        ),
        (
            "neighbour-other-domain-same-path",
            edit(
                &owner,
                &[(
                    "/apps/1/routes",
                    Some(json!([route("bee", "b.test", "s:80", "/")])),
                )],
            ),
        ),
        (
            "neighbour-requests-equal-limits",
            edit(
                &owner,
                &[(
                    "/apps/1/pods/0/resources",
                    Some(
                        json!({"requests": {"cpu": 1.0, "memory": "64Mi"}, "limits": {"cpu": 1.0, "memory": "64Mi"}}),
                    ),
                )],
            ),
        ),
    ] {
        let plan = admin.post("/v1/blueprint/plan", doc.clone()).await;
        let put = admin.call("PUT", "/v1/blueprint", Some(doc), &[]).await;
        let ok = plan.is_ok() && put.is_ok();
        println!(
            "NEIGHBOUR {id} {} plan={} put={}",
            if ok { "OK" } else { "BAD" },
            msg(&plan),
            msg(&put)
        );
        neigh.push(ok);
    }
    let _ = s("");
    println!(
        "CORPUS EDGE-013 conflicts={} neighbours={}",
        out.len(),
        neigh.len()
    );
    summary(&out);
    cluster.shutdown_all().await;
    assert!(neigh.iter().all(|x| *x), "neighbours");
    assert!(out.iter().all(|o| o.ok), "see BADCASE lines");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge016_delete_referenced() {
    let mut cluster = three(234).await;
    let leader = cluster.leader().await;
    let admin = cluster.admin_of(leader);
    for (k, v) in [("regpw", "x"), ("apitoken", "y")] {
        admin.set_secret(k, v).await.unwrap();
    }
    let doc = json!({
      "cells": [{"name": "edge"}],
      "registries": [{"name": "reg", "url": "registry.test", "auth": {"username": "u", "password": {"secret": "regpw"}}}],
      "apps": [
        {"name": "web", "secrets": {"TOKEN": "apitoken"},
         "pods": [
           {"name": "fe", "image": "registry.test/fe:1", "replicas": 1, "ports": [8080], "depends_on": ["be"],
            "resources": {"cpu": 0.1, "memory": "32Mi"}},
           {"name": "be", "image": "img/be:1", "replicas": 1, "ports": [9090],
            "mounts": [{"volume": "data", "path": "/data"}], "resources": {"cpu": 0.1, "memory": "32Mi"}},
           {"name": "cellpod", "image": "img/c:1", "replicas": 0, "placement": {"cells": ["edge"]}}],
         "volumes": [{"name": "data", "type": "persistent", "scope": "pod", "size": "10Mi"}],
         "routes": [{"name": "r1", "domain": "web.test", "target": "fe:8080", "path": "/"}]},
        {"name": "api", "pods": [{"name": "srv", "image": "img/api:1", "replicas": 0}],
         "connections": [{"name": "c-api-fe", "source": "api", "target": "web/fe"}]}
      ]
    });
    let put = admin
        .call("PUT", "/v1/blueprint", Some(doc.clone()), &[])
        .await;
    assert!(put.is_ok(), "apply: {}", msg(&put));
    all_ready(&cluster, &admin, "ready").await;
    let ids = |c: &Cluster| {
        let mut v: Vec<String> = c.world.running().iter().map(|x| x.id.clone()).collect();
        v.sort();
        v
    };
    let targets: Vec<(&str, &str, &str)> = vec![
        ("secret apitoken (app web)", "/v1/secrets/apitoken", "web"),
        ("secret regpw (registry reg)", "/v1/secrets/regpw", "reg"),
        ("volume data (pod be)", "/v1/apps/web/volumes/data", "be"),
        ("registry reg (image of fe)", "/v1/registries/reg", "fe"),
        ("cell edge (pod cellpod)", "/v1/cells/edge", "cellpod"),
        ("pod be (depends_on of fe)", "/v1/apps/web/pods/be", "fe"),
        (
            "pod fe (route r1 / connection c-api-fe)",
            "/v1/apps/web/pods/fe",
            "r1",
        ),
    ];
    let mut bad = Vec::new();
    for round in ["running", "scaled-to-zero"] {
        if round == "scaled-to-zero" {
            admin.scale("web", "fe", 0).await.unwrap();
            admin.scale("web", "be", 0).await.unwrap();
            tokio::time::sleep(std::time::Duration::from_secs(3)).await;
        }
        let before = snapshot(&cluster, &admin).await;
        let run_before = ids(&cluster);
        for (what, path, user) in &targets {
            let r = admin.delete(path).await;
            let ok =
                matches!(&r, Err(e) if e.code == ErrorCode::Conflict && e.message.contains(user));
            println!(
                "DELETE[{round}] {what}: {} {}",
                if ok { "OK" } else { "BAD" },
                msg(&r)
            );
            if !ok {
                bad.push(format!("[{round}] {what}: {}", msg(&r)));
            }
        }
        let after = snapshot(&cluster, &admin).await;
        let same = before == after;
        println!(
            "STATE[{round}] unchanged={same} container_ids_equal={}",
            run_before == ids(&cluster)
        );
        if !same {
            bad.push(format!("[{round}] state changed"));
        }
        if round == "running" && run_before != ids(&cluster) {
            bad.push("containers changed".into());
        }
    }
    // Referrers first, then the referenced resources.
    let seq: Vec<(&str, &str)> = vec![
        ("route r1", "/v1/apps/web/routes/r1"),
        ("connection", "/v1/connections/c-api-fe"),
        ("pod fe", "/v1/apps/web/pods/fe"),
        ("pod be", "/v1/apps/web/pods/be"),
        ("volume data", "/v1/apps/web/volumes/data"),
        ("pod cellpod", "/v1/apps/web/pods/cellpod"),
        ("cell edge", "/v1/cells/edge"),
        ("registry reg", "/v1/registries/reg"),
        ("secret regpw", "/v1/secrets/regpw"),
        ("app web", "/v1/apps/web"),
        ("secret apitoken", "/v1/secrets/apitoken"),
    ];
    for (what, path) in seq {
        let r = admin.delete(path).await;
        println!(
            "DELETE-ORDERED {what}: {} {}",
            if r.is_ok() { "OK" } else { "BAD" },
            msg(&r)
        );
        if r.is_err() {
            bad.push(format!("ordered {what}: {}", msg(&r)));
        }
    }
    println!("EDGE-016 bad={bad:?}");
    cluster.shutdown_all().await;
    assert!(bad.is_empty(), "{bad:?}");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge005_only_voter() {
    let mut bad = Vec::new();
    for seed in 0..20u8 {
        let mut cluster = Cluster::new(100 + seed).await;
        cluster.add_node(NodeOpts::default()).await;
        let res = cluster.init(0).await;
        let admin = cluster.admin_of(0);
        let id = cluster.nodes[0].id();
        let put = admin
            .call("PUT", "/v1/blueprint", Some(json!({"apps": [{"name": "solo", "pods": [{"name": "p", "image": "img/p:1", "replicas": 1, "resources": {"cpu": 0.1, "memory": "32Mi"}}]}]})), &[])
            .await;
        assert!(put.is_ok(), "apply {}", msg(&put));
        all_ready(&cluster, &admin, "solo ready").await;
        let tls = Admin::tls(cluster.nodes[0].listen(), Some(&res.admin_token));
        let ids = |c: &Cluster| {
            let mut v: Vec<String> = c.world.running().iter().map(|x| x.id.clone()).collect();
            v.sort();
            v
        };
        let snap = |a: Admin| async move {
            let st = a.get("/v1/status").await.unwrap();
            let m = a.get(&format!("/v1/machines/{id}")).await.unwrap();
            let ev = a.list_all("/v1/events?cursor=0").await.unwrap();
            let left = ev.iter().filter(|e| e["type"] == "machine.left").count();
            (
                st["voters"].clone(),
                m["status"].clone(),
                m["state"].clone(),
                ev.len(),
                left,
            )
        };
        let before = snap(admin.clone()).await;
        let cb = ids(&cluster);
        for (via, a) in [("socket", admin.clone()), ("https", tls.clone())] {
            for force in [false, true] {
                let r = a.machine_action(id, "leave", json!({"force": force})).await;
                let ok = matches!(&r, Err(e) if e.code == ErrorCode::Conflict && e.message.to_lowercase().contains("voter"));
                if seed == 0 {
                    println!(
                        "LEAVE via={via} force={force}: {} {}",
                        if ok { "OK" } else { "BAD" },
                        msg(&r)
                    );
                }
                if !ok {
                    bad.push(format!("seed {seed} {via} force={force}: {}", msg(&r)));
                }
            }
            // DELETE route variants
            for q in ["", "?force=true"] {
                let r = a.delete(&format!("/v1/machines/{id}{q}")).await;
                let ok = matches!(&r, Err(e) if e.code == ErrorCode::Conflict);
                if seed == 0 {
                    println!(
                        "DELETE via={via} q={q:?}: {} {}",
                        if ok { "OK" } else { "BAD" },
                        msg(&r)
                    );
                }
                if !ok {
                    bad.push(format!("seed {seed} {via} DELETE{q}: {}", msg(&r)));
                }
            }
        }
        let after = snap(admin.clone()).await;
        if before != after || cb != ids(&cluster) {
            bad.push(format!(
                "seed {seed}: state changed {before:?} -> {after:?}"
            ));
        }
        let w = admin.set_secret("after", "1").await;
        if w.is_err() {
            bad.push(format!(
                "seed {seed}: write after refusal failed {}",
                msg(&w)
            ));
        }
        cluster.shutdown_all().await;
    }
    println!("EDGE-005 seeds=20 bad={}", bad.len());
    for b in &bad {
        println!("BAD {b}");
    }
    assert!(bad.is_empty());
}

async fn retry_write<F, Fut>(what: &str, mut f: F) -> Result<Value, String>
where
    F: FnMut() -> Fut,
    Fut: std::future::Future<Output = Result<Value, nabedra_container_apps::Error>>,
{
    let mut last = String::new();
    for _ in 0..80 {
        match f().await {
            Ok(v) => return Ok(v),
            Err(e) if matches!(e.code, ErrorCode::Unavailable) || e.message.contains("leader") => {
                last = e.message;
                tokio::time::sleep(std::time::Duration::from_millis(150)).await;
            }
            Err(e) => return Err(format!("{what}: {:?} {}", e.code, e.message)),
        }
    }
    Err(format!("{what}: gave up: {last}"))
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn res008_app_quota() {
    use std::sync::Arc;
    use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
    let seeds: u8 = std::env::var("SEEDS")
        .ok()
        .and_then(|s| s.parse().ok())
        .unwrap_or(50);
    let mut bad = Vec::new();
    let from: u8 = std::env::var("SEED_FROM")
        .ok()
        .and_then(|s| s.parse().ok())
        .unwrap_or(0);
    for seed in from..seeds {
        let mut c = Cluster::new(140u8.wrapping_add(seed)).await;
        for _ in 0..5 {
            c.add_node(NodeOpts::default()).await;
        }
        c.init(0).await;
        for i in 1..5 {
            c.join(i).await;
        }
        let admins: Vec<Admin> = (0..5).map(|i| c.admin_of(i)).collect();
        let lead = c.leader().await;
        let doc = |image: &str, replicas: u32| {
            json!({"apps": [{"name": "q", "resources": {"cpu": 2.0},
              "pods": [{"name": "p", "image": image, "replicas": replicas,
                        "resources": {"cpu": 0.5, "memory": "32Mi"}}]}]})
        };
        let r = admins[lead]
            .call("PUT", "/v1/blueprint", Some(doc("img/p:1", 2)), &[])
            .await;
        assert!(r.is_ok(), "apply {}", msg(&r));
        {
            let a = admins[lead].clone();
            wait_for(std::time::Duration::from_secs(90), "2 ready", || {
                let a = a.clone();
                async move {
                    a.ready_instances("q", "p")
                        .await
                        .map(|l| l.len() >= 2)
                        .unwrap_or(false)
                }
            })
            .await;
        }
        let stop = Arc::new(AtomicBool::new(false));
        let max_held = Arc::new(AtomicU64::new(0));
        let polls = Arc::new(AtomicU64::new(0));
        let mon = {
            let (admins, stop, max_held, polls) = (
                admins.clone(),
                stop.clone(),
                max_held.clone(),
                polls.clone(),
            );
            tokio::spawn(async move {
                while !stop.load(Ordering::Relaxed) {
                    for a in &admins {
                        if let Ok(l) = a.instances("q", "p").await {
                            let held = l
                                .iter()
                                .filter(|i| i.status != "Pending" && !i.status.is_empty())
                                .count() as u64;
                            max_held.fetch_max(held, Ordering::Relaxed);
                            polls.fetch_add(1, Ordering::Relaxed);
                        }
                    }
                    tokio::time::sleep(std::time::Duration::from_millis(30)).await;
                }
            })
        };
        let a_scale = {
            let a = admins[(lead + 1) % 5].clone();
            tokio::spawn(async move { retry_write("scale", || a.scale("q", "p", 6)).await })
        };
        let b_roll = {
            let a = admins[(lead + 2) % 5].clone();
            let d = doc("img/p:2", 6);
            tokio::spawn(async move {
                retry_write("roll", || {
                    a.call("PUT", "/v1/blueprint", Some(d.clone()), &[])
                })
                .await
            })
        };
        tokio::time::sleep(std::time::Duration::from_millis(250)).await;
        c.kill(lead).await;
        let ra = a_scale.await.unwrap();
        let rb = b_roll.await.unwrap();
        if let Err(e) = &ra {
            bad.push(format!("seed {seed}: client A {e}"));
        }
        if let Err(e) = &rb {
            bad.push(format!("seed {seed}: client B {e}"));
        }
        tokio::time::sleep(std::time::Duration::from_secs(12)).await;
        stop.store(true, Ordering::Relaxed);
        mon.await.unwrap();
        let up = c.any_up_except(lead);
        let a = c.admin_of(up);
        let l = a.instances("q", "p").await.unwrap_or_default();
        let pending = l.iter().filter(|i| i.status == "Pending").count();
        let held = l.len() - pending;
        let caps: Vec<_> = a
            .events(0, &["capacity.required"])
            .await
            .unwrap_or_default()
            .into_iter()
            .filter(|e| e.data.to_string().contains("\"q/") || e.data.to_string().contains("q/p"))
            .collect();
        let mh = max_held.load(Ordering::Relaxed);
        println!(
            "SEED {seed} polls={} max_non_pending={mh} final_non_pending={held} pending={pending} capacity_required_for_q={} statuses={:?}",
            polls.load(Ordering::Relaxed),
            caps.len(),
            l.iter().map(|i| i.status.clone()).collect::<Vec<_>>()
        );
        if mh > 4 {
            bad.push(format!(
                "seed {seed}: {mh} instances held at once (quota allows 4)"
            ));
        }
        if held != 4 || pending != 2 {
            bad.push(format!("seed {seed}: final held={held} pending={pending}"));
        }
        if !caps.is_empty() {
            bad.push(format!(
                "seed {seed}: {} capacity.required events for q",
                caps.len()
            ));
        }
        c.shutdown_all().await;
    }
    println!("RES-008 seeds={seeds} bad={}", bad.len());
    for b in &bad {
        println!("BAD {b}");
    }
    assert!(bad.is_empty());
}
