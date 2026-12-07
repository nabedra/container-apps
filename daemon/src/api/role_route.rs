//! Scoped role policy for actual matched admin handlers.

use crate::auth::Access;
use crate::auth::Access::{Read, Write};
use crate::auth::roles::{Collection, Grants};
use crate::{Error, Result};
use axum::body::Body;
use axum::extract::MatchedPath;
use axum::http::{Method, Request};

use Collection::*;

#[derive(Clone, Copy)]
pub(super) struct Operation {
    primary: (Collection, Access),
    child_reads: &'static [Collection],
    child_writes: &'static [Collection],
}

impl Operation {
    fn new(collection: Collection, access: Access) -> Self {
        Self {
            primary: (collection, access),
            child_reads: &[],
            child_writes: &[],
        }
    }

    fn with_write(mut self, collections: &'static [Collection]) -> Self {
        self.child_writes = collections;
        self
    }

    fn with_read(mut self, collections: &'static [Collection]) -> Self {
        self.child_reads = collections;
        self
    }

    pub(super) fn check(self, grants: &Grants) -> Result<()> {
        grants.require(self.primary.0, self.primary.1)?;
        for collection in self.child_reads {
            grants.require(*collection, Read)?;
        }
        for collection in self.child_writes {
            grants.require(*collection, Write)?;
        }
        Ok(())
    }
}

const APP_DELETE: &[Collection] = &[Pods, Jobs, Crons, Routes, Volumes];
const APP_STOP: &[Collection] = &[Pods, Jobs, Crons];

fn executable_spec(collection: Collection) -> Operation {
    let required = match collection {
        Pods | Jobs => &[Apps][..],
        Crons => &[Apps, Jobs][..],
        _ => &[],
    };
    Operation::new(collection, Write).with_write(required)
}

fn name(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 63
        && value
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, b'_' | b'-'))
}

fn action(value: &str) -> Option<&str> {
    let (resource, action) = value.split_once(':')?;
    name(resource).then_some(action)
}

fn resource(value: &str, collection: Collection) -> bool {
    if collection != Connections || !value.contains('%') {
        return name(value);
    }
    // Implicit connection names include `->` and may include a `app/pod` reference.
    // The CLI uses those encoded in a single path parameter.
    let decoded = value.replace("%3E", ">").replace("%2F", "/");
    let Some((source, target)) = decoded.split_once("->") else {
        return false;
    };
    [source, target].into_iter().all(|reference| {
        reference
            .split_once('/')
            .map_or_else(|| name(reference), |(app, pod)| name(app) && name(pod))
    })
}

fn access(method: &Method) -> Option<Access> {
    match *method {
        Method::GET | Method::HEAD => Some(Read),
        Method::POST | Method::PUT | Method::DELETE => Some(Write),
        _ => None,
    }
}

pub(super) fn operation(req: &Request<Body>) -> Result<Operation> {
    let template = req
        .extensions()
        .get::<MatchedPath>()
        .map(MatchedPath::as_str);
    let template = template.map(|p| p.strip_prefix("/peer/v1/admin").unwrap_or(p));
    let path = req.uri().path();
    let path = path.strip_prefix("/peer/v1/admin").unwrap_or(path);
    match (template, path.strip_prefix("/v1/")) {
        (Some(template), Some(path)) => {
            let segments: Vec<_> = path.split('/').collect();
            matched_operation(template, &segments, req.method())
        }
        _ => None,
    }
    .ok_or_else(|| Error::forbidden("the custom role cannot use this operation"))
}

fn matched_operation(template: &str, seg: &[&str], method: &Method) -> Option<Operation> {
    let access = access(method)?;
    let basic = |collection| Some(Operation::new(collection, access));
    let app_children = |child_writes| Some(Operation::new(Apps, Write).with_write(child_writes));

    match (template, seg, method) {
        ("/v1/status" | "/v1/resources" | "/v1/metrics", [_], _) if access == Read => {
            basic(Cluster)
        }
        ("/v1/events", ["events"], _) if access == Read => basic(Events),
        ("/v1/cells/{name}/{view}", ["cells", id, view], _) if access == Read && name(id) => {
            let required: &[Collection] = match *view {
                "status" => &[Machines, Apps, Pods],
                "resources" => &[Machines],
                "metrics" => &[Machines, Pods],
                "apps" => &[Apps],
                "pods" => &[Pods],
                _ => return None,
            };
            Some(Operation::new(Cells, Read).with_read(required))
        }
        ("/v1/autoscaling/requests", ["autoscaling", "requests"], _) if access == Read => {
            basic(Autoscaling)
        }
        ("/v1/autoscaling/requests/{id}", ["autoscaling", "requests", id], _) => match *method {
            Method::GET | Method::HEAD if name(id) => basic(Autoscaling),
            Method::POST if matches!(action(id), Some("acknowledge" | "fail")) => {
                basic(Autoscaling)
            }
            _ => None,
        },
        ("/v1/apps/{app}/job-runs", ["apps", app, "job-runs"], _)
            if access == Read && name(app) =>
        {
            basic(Jobs)
        }
        ("/v1/apps/{app}/{kind}", ["apps", app, kind], _) if name(app) => {
            let collection = child_collection(kind)?;
            match *method {
                Method::GET | Method::HEAD => basic(collection),
                Method::POST => Some(executable_spec(collection)),
                _ => None,
            }
        }
        ("/v1/apps/{app}/{kind}/{name}", ["apps", app, kind, id], _) if name(app) => {
            let collection = child_collection(kind)?;
            if *method == Method::POST {
                match (collection, action(id)?) {
                    (Pods, "scale" | "start" | "stop" | "restart" | "metrics")
                    | (Jobs, "run" | "cancel")
                    | (Crons, "pause" | "resume")
                    | (Volumes, "resize") => basic(collection),
                    (Pods, "rollback") => Some(executable_spec(Pods)),
                    (Crons, "recover" | "run") => {
                        Some(Operation::new(Crons, Write).with_write(&[Jobs]))
                    }
                    _ => None,
                }
            } else if name(id) {
                match *method {
                    Method::PUT => Some(executable_spec(collection)),
                    Method::GET | Method::HEAD | Method::DELETE => basic(collection),
                    _ => None,
                }
            } else {
                None
            }
        }
        ("/v1/apps/{app}/{kind}/{name}/{sub}", ["apps", app, kind, id, sub], _)
            if name(app) && name(id) =>
        {
            match (*kind, *sub, access) {
                ("pods", "instances", Read) => basic(Pods),
                ("pods", "metrics", Write) if *method == Method::POST => basic(Pods),
                ("crons", "history" | "recovery", Read) => basic(Crons),
                ("jobs", "runs" | "logs", Read) => basic(Jobs),
                _ => None,
            }
        }
        (
            "/v1/apps/{app}/{kind}/{name}/{sub}/{n}",
            ["apps", app, "pods", pod, "instances", id],
            &Method::POST,
        ) if name(app) && name(pod) && matches!(action(id), Some("restart" | "drain")) => {
            basic(Pods)
        }
        (
            "/v1/apps/{app}/{kind}/{name}/{sub}/{n}/{op}",
            ["apps", app, "pods", pod, "instances", id, op],
            _,
        ) if name(app) && name(pod) && name(id) => match (*op, method) {
            ("logs", &Method::GET | &Method::HEAD) | ("exec", &Method::POST) => basic(Pods),
            _ => None,
        },
        ("/v1/machines", ["machines"], _) if access == Read => basic(Machines),
        ("/v1/volumes", ["volumes"], _) if access == Read => basic(Volumes),
        ("/v1/machines/{id}", ["machines", id], _) => match *method {
            Method::GET | Method::HEAD if name(id) => basic(Machines),
            Method::POST
                if matches!(action(id), Some("label" | "cordon" | "uncordon" | "drain")) =>
            {
                basic(Machines)
            }
            _ => None,
        },
        ("/v1/secrets", ["secrets"], _)
            if matches!(*method, Method::GET | Method::HEAD | Method::POST) =>
        {
            basic(Secrets)
        }
        ("/v1/secrets/{name}", ["secrets", id], _) if name(id) && *method != Method::POST => {
            basic(Secrets)
        }
        ("/v1/webhooks", ["webhooks"], _) if access == Read => basic(Webhooks),
        ("/v1/webhooks/{name}", ["webhooks", id], _) if name(id) && access == Read => {
            basic(Webhooks)
        }
        (_, [collection], _) if template.strip_prefix("/v1/") == Some(*collection) => {
            let collection = generic_top_collection(collection)?;
            if access == Read || (*method == Method::POST && collection != Registries) {
                basic(collection)
            } else {
                None
            }
        }
        (_, [collection, id], _)
            if template
                .strip_prefix("/v1/")
                .and_then(|p| p.strip_suffix("/{name}"))
                == Some(*collection) =>
        {
            let collection = generic_top_collection(collection)?;
            match (method, collection) {
                (&Method::GET | &Method::HEAD, _) if resource(id, collection) => basic(collection),
                (&Method::POST, Apps) => match action(id)? {
                    "start" | "stop" => app_children(APP_STOP),
                    "restart" => app_children(&[Pods]),
                    _ => None,
                },
                (&Method::POST, Autoscaling) if matches!(action(id), Some("pause" | "resume")) => {
                    basic(Autoscaling)
                }
                (&Method::DELETE, Apps) if name(id) => app_children(APP_DELETE),
                (&Method::PUT | &Method::DELETE, kind)
                    if kind != Registries && resource(id, kind) =>
                {
                    basic(kind)
                }
                _ => None,
            }
        }
        _ => None,
    }
}

fn generic_top_collection(value: &str) -> Option<Collection> {
    match Collection::parse(value)? {
        c @ (Apps | Autoscaling | Cells | Connections | Registries) => Some(c),
        _ => None,
    }
}

fn child_collection(value: &str) -> Option<Collection> {
    match Collection::parse(value)? {
        c @ (Crons | Jobs | Pods | Routes | Volumes) => Some(c),
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn scoped_role_exec_witness_rejects_read_only_permission() {
        let viewer = Grants::parse(&["pods.read".into()]).unwrap();
        let executor = Grants::parse(&["pods.write".into()]).unwrap();
        let operation = matched_operation(
            "/v1/apps/{app}/{kind}/{name}/{sub}/{n}/{op}",
            &["apps", "example", "pods", "web", "instances", "0", "exec"],
            &Method::POST,
        )
        .unwrap();
        assert!(operation.check(&viewer).is_err());
        assert!(operation.check(&executor).is_ok());
        let wrong_policy = Operation {
            primary: (Pods, Read),
            ..operation
        };
        assert!(
            wrong_policy.check(&viewer).is_ok(),
            "a read mapping would fail the denial oracle"
        );
    }
}
