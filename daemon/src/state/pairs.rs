//! (1.2.6) The secret behind the preshared keys of WireGuard: each two machines have a key of
//! their own ([`crate::auth::pairs`]), so traffic recorded today stays closed to a future quantum
//! computer.
//!
//! One secret for the cluster, sealed with its data key. The leader makes it as soon as every
//! daemon knows it ([`StateReader::knows_126`]) and it is never replaced. From then on each view
//! carries the keys of its machine's own pairs. A machine that has stored such a view says so, and
//! is a holder. A pair uses its key once both its machines are holders: a session needs the same
//! key at both ends, and neither may be left without it. A machine that joins later is a holder
//! from the start, since it can't have a peer without the key.
//!
//! That there is a secret also means that every machine has run 1.2.6, so a machine that offers
//! only an old key exchange is refused ([`crate::auth::require_quantum_safe`]).

use super::StateReader;
use super::apply::Ctx;
use crate::leader::{LeaderContext, LeaderTask};
use crate::raft::RaftHandle;
use crate::types::*;
use crate::{Error, Result};
use rusqlite::{OptionalExtension, params};
use std::collections::BTreeSet;
use std::sync::Mutex;
use std::time::Duration;

/// How long a controller collects the machines that hold the secret before it records them, so
/// that a thousand of them are one log entry and one change of the views.
const COLLECT: Duration = Duration::from_secs(5);

/// View `extra` key: [`PairView`].
const VIEW_KEY: &str = "pair_secret";

/// What a view says about the secret its keys come from.
#[derive(Clone, Debug, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub(crate) struct PairView {
    pub id: String,
    /// The cluster knows that this machine holds its keys.
    pub held: bool,
}

impl PairView {
    pub fn of(view: &View) -> Option<PairView> {
        serde_json::from_value(view.extra.get(VIEW_KEY)?.clone()).ok()
    }
}

#[derive(Clone)]
pub(crate) struct PairSecret {
    pub id: String,
    pub sealed: Vec<u8>,
    pub holders: BTreeSet<MachineId>,
}

impl PairSecret {
    /// Gives the peers of `machine`'s view their keys.
    pub fn fill(
        &self,
        machine: MachineId,
        view: &mut View,
        data_key: Option<&crate::auth::DataKey>,
    ) -> Result<()> {
        let data_key = data_key
            .ok_or_else(|| Error::internal("no data key for the keys between the machines"))?;
        let keys = crate::auth::pairs::Keys::open(data_key, &self.id, &self.sealed)?;
        let held = self.holders.contains(&machine);
        for peer in &mut view.peers {
            peer.pair = Some(PairKey {
                key: keys.of(machine, peer.machine)?,
                both: held && self.holders.contains(&peer.machine),
            });
        }
        let seen = PairView {
            id: self.id.clone(),
            held,
        };
        view.extra
            .insert(VIEW_KEY.into(), serde_json::to_value(seen)?);
        Ok(())
    }
}

/// `CreatePairSecret`: `applied: false` when there is one.
pub(crate) fn create(ctx: &Ctx<'_>, id: &str, sealed: &[u8]) -> Response {
    if id.is_empty() || sealed.is_empty() {
        return Err(Error::invalid("bad pair secret"));
    }
    let n = ctx.c.execute(
        "INSERT INTO pair_secret (id, sealed, created_at)
         SELECT ?1, ?2, ?3 WHERE NOT EXISTS (SELECT 1 FROM pair_secret)",
        params![id, sealed, ctx.at],
    )?;
    Ok(Outcome::Applied { applied: n > 0 })
}

/// `HoldPairSecret`. A machine that left meanwhile stays gone, and so does another secret.
pub(crate) fn hold(ctx: &Ctx<'_>, id: &str, machines: &BTreeSet<MachineId>) -> Response {
    let mut insert = ctx.c.prepare_cached(
        "INSERT OR IGNORE INTO pair_holder (machine, secret)
         SELECT m.id, s.id FROM machine m, pair_secret s WHERE m.id = ?1 AND s.id = ?2",
    )?;
    let mut n = 0;
    for machine in machines {
        n += insert.execute(params![machine.to_string(), id])?;
    }
    Ok(Outcome::Applied { applied: n > 0 })
}

/// A machine that is new in the cluster.
pub(crate) fn registered(ctx: &Ctx<'_>, machine: MachineId) -> Result<()> {
    ctx.c.execute(
        "INSERT OR IGNORE INTO pair_holder (machine, secret) SELECT ?1, id FROM pair_secret",
        [machine.to_string()],
    )?;
    Ok(())
}

/// A backup holds no secret of the cluster it was taken from, and a restored cluster makes
/// itself a new one.
pub(crate) const FORGET: &str = "DELETE FROM pair_holder; DELETE FROM pair_secret;";

impl StateReader {
    pub(crate) fn pair_secret(&self) -> Result<Option<PairSecret>> {
        self.read(|c| {
            let row = c
                .prepare_cached("SELECT id, sealed FROM pair_secret")?
                .query_row([], |r| Ok((r.get(0)?, r.get(1)?)))
                .optional()?;
            let Some((id, sealed)) = row else {
                return Ok(None);
            };
            let mut holders = BTreeSet::new();
            let mut query =
                c.prepare_cached("SELECT machine FROM pair_holder WHERE secret = ?1")?;
            let mut rows = query.query([&id])?;
            while let Some(row) = rows.next()? {
                holders.insert(row.get::<_, String>(0)?.parse()?);
            }
            Ok(Some(PairSecret {
                id,
                sealed,
                holders,
            }))
        })
    }

    pub(crate) fn has_pair_secret(&self) -> Result<bool> {
        self.read(|c| {
            Ok(
                c.prepare_cached("SELECT EXISTS(SELECT 1 FROM pair_secret)")?
                    .query_row([], |r| r.get(0))?,
            )
        })
    }
}

/// Makes the secret once every daemon of the cluster knows it.
pub struct PairTask;

#[async_trait::async_trait]
impl LeaderTask for PairTask {
    fn name(&self) -> &'static str {
        "pair-secret"
    }

    fn interval(&self, _cfg: &crate::NodeConfig) -> Duration {
        Duration::from_secs(5)
    }

    async fn tick(&mut self, ctx: &LeaderContext) -> Result<()> {
        if ctx.state.has_pair_secret()? || !ctx.state.knows_126() {
            return Ok(());
        }
        let data_key = crate::webhooks::local_data_key(&ctx.local)?;
        let (id, sealed) = crate::auth::pairs::generate(&data_key)?;
        ctx.propose(Command::CreatePairSecret { id, sealed })
            .await??;
        tracing::info!(
            "every machine runs nca {} or newer: the keys between them get a protection against quantum computers",
            super::SINCE_126
        );
        Ok(())
    }
}

/// The machines that told this controller that they hold the secret, until they are recorded.
#[derive(Default)]
pub(crate) struct Holders(Mutex<Option<(String, BTreeSet<MachineId>)>>);

impl Holders {
    fn lock(&self) -> std::sync::MutexGuard<'_, Option<(String, BTreeSet<MachineId>)>> {
        self.0
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
    }

    /// `machine` holds the secret `id`. It says so again until its view shows it, so a proposal
    /// that fails only waits.
    pub fn add(&self, raft: &RaftHandle, machine: MachineId, id: String) {
        {
            let mut waiting = self.lock();
            if let Some((of, machines)) = waiting.as_mut() {
                if *of == id {
                    machines.insert(machine);
                }
                return;
            }
            *waiting = Some((id, BTreeSet::from([machine])));
        }
        let raft = raft.clone();
        tokio::spawn(async move {
            tokio::time::sleep(COLLECT).await;
            let Some((id, machines)) = raft.pair_holders().lock().take() else {
                return;
            };
            let command = Command::HoldPairSecret { id, machines };
            match raft.propose_no_read(command, None).await {
                Ok(Ok(_)) => {}
                Ok(Err(e)) | Err(e) => tracing::debug!("holders of the pair secret: {e}"),
            }
        });
    }
}
