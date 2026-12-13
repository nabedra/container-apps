use super::Access;
use crate::{Error, Result};
use std::collections::HashSet;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub(crate) enum Collection {
    Apps,
    Autoscaling,
    Cells,
    /// (1.2.1) Uploaded certificates: read only, like `Registries`.
    Certificates,
    Cluster,
    Connections,
    Crons,
    Events,
    Jobs,
    Machines,
    Pods,
    Registries,
    Routes,
    Secrets,
    Volumes,
    Webhooks,
}

impl Collection {
    pub(crate) fn parse(value: &str) -> Option<Self> {
        Some(match value {
            "apps" => Self::Apps,
            "autoscaling" => Self::Autoscaling,
            "cells" => Self::Cells,
            "certificates" => Self::Certificates,
            "cluster" => Self::Cluster,
            "connections" => Self::Connections,
            "crons" => Self::Crons,
            "events" => Self::Events,
            "jobs" => Self::Jobs,
            "machines" => Self::Machines,
            "pods" => Self::Pods,
            "registries" => Self::Registries,
            "routes" => Self::Routes,
            "secrets" => Self::Secrets,
            "volumes" => Self::Volumes,
            "webhooks" => Self::Webhooks,
            _ => return None,
        })
    }

    fn supports(self, access: Access) -> bool {
        match access {
            Access::Read => true,
            Access::Write => !matches!(
                self,
                Self::Certificates
                    | Self::Cluster
                    | Self::Events
                    | Self::Registries
                    | Self::Webhooks
            ),
            Access::Join => false,
        }
    }
}

#[derive(Clone)]
pub(crate) struct Grants(HashSet<(Collection, Access)>);

impl Grants {
    pub(crate) fn parse(permissions: &[String]) -> Result<Self> {
        if permissions.len() > 30 {
            return Err(Error::invalid("too many custom role permissions"));
        }
        permissions
            .iter()
            .map(|permission| {
                let invalid = || Error::invalid("unknown or unsupported custom role permission");
                let (collection, access) = permission.split_once('.').ok_or_else(invalid)?;
                let collection = Collection::parse(collection).ok_or_else(invalid)?;
                let access = match access {
                    "read" => Access::Read,
                    "write" => Access::Write,
                    _ => return Err(invalid()),
                };
                if !collection.supports(access) {
                    return Err(invalid());
                }
                Ok((collection, access))
            })
            .collect::<Result<_>>()
            .map(Self)
    }

    pub(crate) fn require(&self, collection: Collection, access: Access) -> Result<()> {
        if self.0.contains(&(collection, access)) {
            Ok(())
        } else {
            Err(Error::forbidden(
                "the custom role does not grant this operation",
            ))
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::auth::{generate_token, verify_custom_bearer};
    use crate::state::{RaftApplyEntry, StateStore};
    use crate::types::{Command, Entry, Kind, ScopedRoleBinding};
    use serde_json::json;

    #[test]
    fn scoped_role_bindings_survive_snapshot() {
        let work = tempfile::tempdir().unwrap();
        let store = StateStore::open(&work.path().join("source.db")).unwrap();
        let created = generate_token();
        let legacy = generate_token();
        let reissued = generate_token();
        let apply = |idx, command| {
            let entry = RaftApplyEntry {
                idx,
                term: 1,
                membership_idx: Some(11),
                entry: Entry {
                    at: 1,
                    command,
                    idempotency: None,
                },
            };
            store
                .apply_raft_entries(&[entry])
                .unwrap()
                .pop()
                .unwrap()
                .unwrap()
        };
        let set_role = |permissions| Command::PutResource {
            kind: Kind::Role,
            app: None,
            name: "reviewer".into(),
            expected_version: None,
            observed_at: None,
            spec: json!({"name": "reviewer", "permissions": [permissions]}),
        };
        let issue = |token: &crate::auth::NewToken, scoped_role| Command::PutToken {
            id: token.id.clone(),
            hash: token.hash.clone(),
            role: "reviewer".into(),
            expires_at: None,
            uses_left: None,
            scoped_role,
            v2: None,
        };
        apply(12, set_role("apps.read"));
        apply(13, issue(&legacy, None));
        let version = store
            .reader()
            .resource(Kind::Role, None, "reviewer")
            .unwrap()
            .unwrap()
            .version;
        apply(
            14,
            issue(
                &created,
                Some(ScopedRoleBinding {
                    role_version: version,
                    membership_idx: 11,
                }),
            ),
        );
        apply(15, set_role("pods.read"));
        let (_, updated) = verify_custom_bearer(&store.reader(), &created.bearer, 2).unwrap();
        assert!(updated.require(Collection::Pods, Access::Read).is_ok());
        assert!(updated.require(Collection::Apps, Access::Read).is_err());
        apply(
            16,
            Command::DeleteResource {
                kind: Kind::Role,
                app: None,
                name: "reviewer".into(),
            },
        );
        apply(17, set_role("apps.read"));
        let version = store
            .reader()
            .resource(Kind::Role, None, "reviewer")
            .unwrap()
            .unwrap()
            .version;
        apply(
            18,
            issue(
                &reissued,
                Some(ScopedRoleBinding {
                    role_version: version,
                    membership_idx: 11,
                }),
            ),
        );
        let snapshot = work.path().join("snapshot.db");
        store.vacuum_into(&snapshot).unwrap();
        let restored = StateStore::open(&work.path().join("restored.db")).unwrap();
        restored.install(&snapshot).unwrap();
        assert!(restored.scoped_roles_active());
        for token in [&created, &legacy] {
            let error = verify_custom_bearer(&restored.reader(), &token.bearer, 2)
                .err()
                .expect("retired or unbound credential must be refused after snapshot");
            assert_eq!(error.code, crate::ErrorCode::Forbidden);
        }
        let (_, active) = verify_custom_bearer(&restored.reader(), &reissued.bearer, 2).unwrap();
        assert!(active.require(Collection::Apps, Access::Read).is_ok());
        assert!(active.require(Collection::Pods, Access::Read).is_err());
    }
}
