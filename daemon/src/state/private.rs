//! Authorization for the ordinary service name of a TCP app that can sleep.
//! Only the derived connects_to row can authorize a start. Check it both at
//! the read barrier and at apply, including the identity of both incarnations.

use super::{StateReader, activation, db};
use crate::net::service::Service;
use crate::types::*;
use crate::{Error, Result};
use rusqlite::{Connection as Db, OptionalExtension};
use std::collections::{BTreeMap, BTreeSet};

impl StateReader {
    /// Include private services only in views that already contain a TCP grant.
    /// No endpoint is required to discover the port or the service address.
    pub(crate) fn private_services(
        &self,
        connections: &[Connection],
    ) -> Result<BTreeMap<String, Service>> {
        let targets = connections
            .iter()
            .filter(|c| c.protocol == Protocol::Tcp)
            .map(|c| c.target.as_str())
            .collect::<BTreeSet<_>>();
        let mut services = BTreeMap::new();
        if targets.is_empty() || !self.supports_private_wake()? {
            return Ok(services);
        }
        self.read(|c| {
            for target in targets {
                if let Some(entry) = service(c, target)? {
                    services.insert(target.to_owned(), entry);
                }
            }
            Ok(services)
        })
    }

    /// Avoid advertising a new path during a mixed-version upgrade. This
    /// view projection only needs the update target, not the machine list.
    fn supports_private_wake(&self) -> Result<bool> {
        Ok(self
            .update_versions()?
            .iter()
            .all(|v| crate::update::release::compare(v, "1.2.10").is_some_and(|o| !o.is_lt())))
    }

    pub(crate) fn authorize_wake(
        &self,
        from: MachineId,
        app: &str,
        private: Option<&PrivateWake>,
        now: Millis,
    ) -> Result<bool> {
        self.read(|c| match private {
            Some(source) if source.machine == from => {
                authorize(c, app, source, now)?;
                // Old voters would ignore the extra WakeApp field. Check
                // committed versions here, only on the cold path.
                super::update::supports_1_2_10(c)
            }
            Some(_) => Err(denied()),
            None => {
                if !db::get_machine(c, from)?.is_some_and(|r| crate::proxy::is_ingress(&r)) {
                    return Err(Error::forbidden(
                        "a public wake requires an ingress machine",
                    ));
                }
                Ok(!db::list_kind_app(c, Kind::Route, app)?.is_empty())
            }
        })
    }
}

/// Keep the view projection small even for declarations with many file mounts.
fn service(c: &Db, target: &str) -> Result<Option<Service>> {
    Ok(c.prepare_cached(
        "SELECT d.incarnation, json_extract(d.declared,'$.pod_spec.port')
         FROM app_decl d LEFT JOIN app_activation a ON a.app = d.app
         WHERE d.app = ?1 AND json_extract(d.declared,'$.scale.min') = 0
         AND json_extract(d.declared,'$.pod_spec.port') > 0 AND coalesce(a.stopped,0) = 0",
    )?
    .query_row([target], |row| {
        Ok(Service {
            incarnation: db::u(row.get(0)?),
            port: row.get(1)?,
        })
    })
    .optional()?)
}

fn denied() -> Error {
    Error::forbidden("private wake requires an active local caller and a matching TCP grant")
}

pub(super) fn authorize(c: &Db, target: &str, source: &PrivateWake, now: Millis) -> Result<()> {
    let owner = crate::net::network_owner(&source.instance);
    let name = format!("grant:{owner}:{target}:tcp");
    let grant = db::get_typed::<Connection>(c, Kind::Connection, "", &name)?;
    if !grant.is_some_and(|(g, _)| crate::net::service::permits(&g, &owner, target, source.port))
        || !service(c, target)?
            .is_some_and(|s| s.incarnation == source.incarnation && s.port == source.port)
        || !db::allocs_of_instance(c, &source.instance)?
            .iter()
            .any(|a| {
                a.machine == source.machine
                    && a.allocated_at == source.allocated_at
                    && a.state == AllocationState::Active
            })
        || activation::load(c, &source.instance.app)?
            .is_some_and(|run| run.stopped || run.expires_at.is_some_and(|end| end <= now))
    {
        return Err(denied());
    }
    Ok(())
}
