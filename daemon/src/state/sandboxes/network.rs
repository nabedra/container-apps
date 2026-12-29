//! A caller needs its own outbound policy and the endpoints of its grants.
//! A receiver only needs the caller's address, identity and grants to apps
//! it hosts. In particular no setup, env, files or secret names travel here.
use super::{StateReader, db};
use crate::net::sandboxes::{Grant, KEY, Local, Projection};
use crate::types::*;
use crate::{Error, Result};
use std::collections::{BTreeMap, BTreeSet};

pub(crate) fn project(
    state: &StateReader,
    machine: MachineId,
    own: &BTreeSet<String>,
    reach: &mut BTreeSet<String>,
    peers: &mut BTreeSet<MachineId>,
    extra: &mut BTreeMap<String, serde_json::Value>,
) -> Result<()> {
    let policy = state.read(|c| {
        let mut policy = Projection::default();
        let mut q = c.prepare_cached(
            "SELECT h.machine,h.id,json_extract(record,'$.ip'),json_extract(record,'$.incarnation'),
                    json_extract(record,'$.spec.connects_to')
             FROM sandbox_holding h JOIN sandbox USING(id)
             WHERE cpu_milli>0 AND (h.machine=?1 OR ?2) AND json_extract(record,'$.ip') IS NOT NULL",
        )?;
        let mut rows = q.query(rusqlite::params![machine.to_string(), !own.is_empty()])?;
        while let Some(row) = rows.next()? {
            let owner: MachineId = row.get::<_, String>(0)?.parse()
                .map_err(|_| Error::internal("invalid sandbox machine"))?;
            let id: String = row.get(1)?;
            let ip = row.get::<_, String>(2)?.parse()
                .map_err(|_| Error::internal("invalid sandbox address"))?;
            let incarnation = u64::try_from(row.get::<_, i64>(3)?)
                .map_err(|_| Error::internal("invalid sandbox incarnation"))?;
            let mut apps: BTreeSet<String> = serde_json::from_str(&row.get::<_, String>(4)?)?;
            if owner == machine {
                let s = super::by_id(c, &id)?.ok_or_else(|| Error::internal("missing sandbox"))?;
                let intercept = s.spec.env.values().chain(s.spec.files.values())
                    .any(|v| matches!(v, SandboxValue::Secret { only_for: Some(_), .. }));
                policy.local.insert(ip, Local { internet: s.spec.internet, intercept });
                reach.extend(apps.iter().cloned());
            } else {
                apps.retain(|app| own.contains(app));
                if apps.is_empty() {
                    continue;
                }
                peers.insert(owner);
            }
            policy.grants.insert(ip, Grant { id, incarnation, apps });
        }
        if !policy.local.is_empty() {
            for m in db::machines_where(c, "WHERE joined=1", &[])? {
                policy.machines.extend(m.info.addresses.into_iter()
                    .chain([m.info.advertise.ip()])
                    .filter_map(|addr| match addr {
                        std::net::IpAddr::V4(ip) => Some(ip),
                        std::net::IpAddr::V6(ip) => ip.to_ipv4_mapped(),
                    }));
            }
        }
        Ok(policy)
    })?;
    if !policy.grants.is_empty() {
        extra.insert(KEY.into(), serde_json::to_value(policy)?);
    }
    Ok(())
}
