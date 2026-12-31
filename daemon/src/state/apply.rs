//! Owner: A. Dispatch of every [`Command`], idempotency keys (rule "Idempotency keys"), and
//! the event-log commands (rule "Events and webhooks").

use super::db;
use super::{alloc, jobs, machines, workloads};
use crate::error::{Error, ErrorCode, Result};
use crate::types::*;
use rusqlite::{Connection, OptionalExtension, params};

/// What every handler gets: the transaction, the entry's log index (`changed_at`) and the
/// leader-stamped time (rule "Time": the only clock `apply` sees).
pub(crate) struct Ctx<'a> {
    pub c: &'a Connection,
    pub idx: LogIndex,
    pub term: u64,
    pub membership_idx: Option<LogIndex>,
    pub at: Millis,
    pub(super) batch: Option<super::batch::Writes>,
    /// Specs, eligibility and reservations reused by placements within this entry.
    /// Each successful allocation adds its reservation. Any other command clears the
    /// cache before it can change those inputs.
    pub allocations: std::cell::RefCell<super::alloc::EntryCache>,
}

impl Ctx<'_> {
    pub fn event(&self, event_type: &str, data: serde_json::Value) -> Result<u64> {
        let seq = db::append_event(self.c, self.at, event_type, data.clone())?;
        super::event_jobs::admit(
            self,
            Event {
                seq,
                event_type: event_type.into(),
                ts: self.at,
                data,
            },
        )?;
        Ok(seq)
    }
}

const DAY_MS: i64 = 86_400_000;

pub(crate) fn run(
    c: &Connection,
    log_idx: LogIndex,
    term: u64,
    membership_idx: Option<LogIndex>,
    entry: &Entry,
) -> Response {
    // Even a rejected write has put the new representation in the replicated log.
    // Keep its reader floor across savepoint rollback and idempotent retries.
    if super::sandboxes::needs_support(&entry.command) {
        super::sandboxes::activate(c)?;
    }
    // Authorization must precede even a replay of a sealed issuance response.
    if let Command::InfrastructureAction { caller, command } = &entry.command {
        super::handlers::check_action(c, caller, term, entry.at, command)?;
        return run(
            c,
            log_idx,
            term,
            membership_idx,
            &Entry {
                at: entry.at,
                idempotency: entry.idempotency.clone(),
                command: (**command).clone(),
            },
        );
    }
    // RetryAppliesOnce: a recorded key with the same request returns the stored response.
    if let Some(k) = &entry.idempotency {
        super::sandboxes::authorize_replay(c, &entry.command, &k.token, entry.at)?;
        let stored: Option<(String, Vec<u8>, String)> = c
            .query_row(
                "SELECT token, request_hash, response FROM idempotency WHERE key = ?1",
                [&k.key],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
            )
            .optional()?;
        if let Some((token, hash, response)) = stored {
            super::volumes::authorize(c, term, entry.at, &entry.command)?;
            if let Command::DeployResources { batch } = &entry.command {
                super::batch::authorize(c, batch, entry.at)?;
            }
            if token != k.token.0 || hash != k.request_hash {
                return Err(Error::conflict(
                    "Idempotency-Key was already used for a different request",
                ));
            }
            let previous: Response = serde_json::from_str(&response)
                .map_err(|e| Error::internal(format!("bad stored idempotent response: {e}")))?;
            return match previous {
                Ok(Outcome::Replayed { response }) => Ok(Outcome::Replayed { response }),
                Ok(o) => Ok(Outcome::Replayed {
                    response: serde_json::to_value(&o)?,
                }),
                Err(e) => Err(e),
            };
        }
    }

    let ctx = Ctx {
        c,
        idx: log_idx,
        term,
        membership_idx,
        at: entry.at,
        batch: None,
        allocations: Default::default(),
    };
    c.execute_batch("SAVEPOINT nca_cmd")?;
    let response = dispatch(&ctx, &entry.command).and_then(|outcome| {
        super::lifecycle::observe(&ctx, &entry.command, &outcome)?;
        // Decision 57: the pod addresses this entry released carry its time.
        alloc::stamp_released(&ctx)?;
        super::least::begin(&ctx, &entry.command)?;
        Ok(outcome)
    });
    match &response {
        Ok(_) => c.execute_batch("RELEASE nca_cmd")?,
        // A rejected command changes nothing.
        Err(_) => c.execute_batch("ROLLBACK TO nca_cmd; RELEASE nca_cmd")?,
    }

    if let Some(k) = &entry.idempotency {
        let storable = !matches!(&response, Err(e) if e.code == ErrorCode::Unavailable);
        if storable {
            let retained = match (&entry.command, &response) {
                (
                    Command::PutToken { id, .. } | Command::ClaimPlacement { id, .. },
                    Ok(Outcome::Done),
                ) => serde_json::to_string(&Ok::<_, Error>(Outcome::Replayed {
                    response: serde_json::json!({"id": id}),
                }))?,
                (
                    Command::RecordJobAttempt {
                        job,
                        run,
                        attempt: 1,
                        state: JobRunState::Pending,
                        machine: None,
                        cron: None,
                        ..
                    },
                    Ok(Outcome::Done),
                ) => serde_json::to_string(&Ok::<_, Error>(Outcome::Replayed {
                    response: serde_json::json!({"type": "done", "run_id": run, "job": job}),
                }))?,
                _ => serde_json::to_string(&response)?,
            };
            c.execute(
                "INSERT INTO idempotency (key, token, request_hash, response, created_at)
                 VALUES (?1, ?2, ?3, ?4, ?5)",
                params![k.key, k.token.0, k.request_hash, retained, entry.at],
            )?;
        }
    }
    response
}

fn dispatch(ctx: &Ctx<'_>, command: &Command) -> Response {
    super::volumes::authorize(ctx.c, ctx.term, ctx.at, command)?;
    match command {
        Command::Sandbox { op } => super::sandboxes::apply(ctx, op),
        Command::InfrastructureAction { .. } => {
            Err(Error::invalid("unexpected nested infrastructure command"))
        }
        Command::RecordPodStart {
            machine,
            start,
            started_at,
        } => super::worker_receipts::record_pod_start(ctx, *machine, start, *started_at),
        Command::SetMaxRuntime {
            app,
            activation,
            max_runtime,
        } => super::activation::set_limit(ctx, app, *activation, *max_runtime),
        Command::ExpireApp {
            app,
            activation,
            expires_at,
        } => super::activation::expire(ctx, app, *activation, *expires_at),
        Command::RecordPodRestart { machine, restart } => {
            super::restart_receipts::record(ctx, *machine, restart)
        }
        Command::RecordRouteReady { machine, route } => {
            super::route_receipts::record_ready(ctx, *machine, route)
        }
        Command::RecordVolumeReceipt { machine, receipt } => {
            super::volume_receipts::record(ctx, *machine, receipt)
        }
        Command::RecordViewLoaded { machine, index } => {
            alloc::record_view_loaded(ctx, *machine, *index)
        }
        Command::PassStopGates { allocations } => alloc::pass_stop_gates(ctx, allocations),
        Command::RecordImagePlatform {
            instance,
            generation,
            machine,
            allocated_at,
            platform,
        } => alloc::record_image_platform(
            ctx,
            instance,
            *generation,
            *machine,
            *allocated_at,
            platform,
        ),
        Command::DrainCell {
            name,
            membership_idx,
        } => super::cells::drain(ctx, name, *membership_idx),
        Command::ObserveMachineSuspicion {
            machine,
            incarnation,
            machine_changed_at,
            term,
        } => super::suspicion::observe(ctx, *machine, *incarnation, *machine_changed_at, *term),
        Command::InitializeCluster { settings } => super::cluster_config::initialize(ctx, settings),
        Command::ScalePod {
            app,
            pod,
            replicas,
            observed_at,
        } => workloads::scale(ctx, app, pod, *replicas, *observed_at),
        Command::WakeApp { app, private } => {
            if let Some(source) = private {
                super::private::authorize(ctx.c, app, source, ctx.at)?;
            }
            super::wake::wake(ctx, app)
        }
        Command::RegisterMachine {
            install_id,
            token,
            info,
            recipient_key,
        } => machines::register(ctx, *install_id, token, info, recipient_key, false),
        Command::RegisterAutomaticMachine {
            install_id,
            token,
            info,
            recipient_key,
        } => machines::register(ctx, *install_id, token, info, recipient_key, true),
        Command::ReserveController {
            id,
            install_id,
            recipient_key,
            membership_idx,
            disk_bytes,
        } => super::promotion::reserve(
            ctx,
            *id,
            *install_id,
            recipient_key,
            *membership_idx,
            *disk_bytes,
        ),
        Command::ClaimController {
            id,
            install_id,
            recipient_key,
            generation,
        } => super::promotion::claim(ctx, *id, *install_id, recipient_key, *generation),
        Command::ConfirmController {
            id,
            recipient_key,
            generation,
        } => super::promotion::confirm(ctx, *id, recipient_key, *generation),
        Command::SetMachineState {
            id,
            state,
            reachable,
            joined,
            labels,
        } => machines::set_state(ctx, *id, *state, *reachable, *joined, labels.as_ref()),
        Command::LabelMachine { id, labels, answer } => machines::label(ctx, *id, labels, answer),
        Command::SetMachineOverlay { id, identity } => machines::set_overlay(ctx, *id, identity),
        Command::RemoveMachine { id, force } => machines::remove(ctx, *id, *force),
        Command::Allocate {
            instance,
            machine,
            generation,
            digest,
        }
        | Command::AllocateSurge {
            instance,
            machine,
            generation,
            digest,
        } => {
            let t = std::time::Instant::now();
            let beside_others = matches!(command, Command::AllocateSurge { .. });
            let r = alloc::allocate(ctx, instance, *machine, *generation, digest, beside_others);
            crate::probe::ALLOCATE.since(t);
            r
        }
        Command::Release {
            instance,
            generation,
            confirmed,
            allocated_at,
        } => alloc::release(ctx, instance, *generation, *confirmed, *allocated_at),
        Command::ReplaceSlot {
            instance,
            generation,
            allocated_at,
        } => alloc::replace_slot(ctx, instance, *generation, *allocated_at),
        Command::JudgeTrial {
            app,
            pod,
            started,
            generation,
            verdict,
        } => super::trial::judge(ctx, app, pod, *started, *generation, verdict),
        Command::SetShare { app, pod, change } => super::steps::set_share(ctx, app, pod, change),
        Command::EndKept { app, pod, at } => super::steps::end_kept(ctx, app, pod, *at),
        Command::Redeploy { batch, revision } => super::batch::redeploy(ctx, batch, *revision),
        Command::DiskSlot {
            instance,
            generation,
            step,
        } => super::disk_slots::step(ctx, instance, *generation, *step),
        Command::ReleaseUnacknowledged {
            instance,
            generation,
            allocated_at,
        } => alloc::release_unacknowledged(ctx, instance, *generation, *allocated_at),
        Command::RecordStatus {
            instance,
            generation,
            machine,
            allocated_at,
            status,
        } => alloc::record_status(ctx, instance, *generation, *machine, *allocated_at, *status),
        Command::RecordJobAttempt {
            app,
            job,
            run,
            attempt,
            state,
            machine,
            cron,
        } => jobs::record_attempt(
            ctx,
            app,
            job,
            run,
            *attempt,
            *state,
            *machine,
            cron.as_ref(),
        ),
        Command::RecordCronOccurrence { cron, scheduled_at } => {
            jobs::record_occurrence(ctx, cron, *scheduled_at)
        }
        Command::SetCronPaused { cron, paused } => jobs::set_paused(ctx, cron, *paused),
        Command::PlanMachines { by, plan, nonce } => super::placements::plan(ctx, by, plan, *nonce),
        Command::ClaimPlacement {
            claim,
            id,
            hash,
            grant,
        } => super::placements::claim(ctx, claim, id, hash, grant),
        Command::PutToken {
            id,
            hash,
            expires_at,
            uses_left,
            grant,
        } => super::tokens::put_token(ctx, id, hash, *expires_at, *uses_left, grant),
        Command::RevokeToken { id } => super::tokens::revoke_token(ctx, id),
        Command::PutSecret {
            name,
            ciphertext,
            digest,
            token,
        } => workloads::put_secret(ctx, name, ciphertext, digest, token.as_ref()),
        Command::DeleteSecret { name } => workloads::delete_secret(ctx, name),
        Command::AppendEvent { event_type, data } => {
            if event_type == event_type::NAT_RECONCILE
                && super::event_jobs::nat_due(ctx.c)?.as_ref() != Some(data)
            {
                return Ok(Outcome::Ignored);
            }
            if event_type == event_type::MACHINE_DRAINED {
                return Err(Error::forbidden(
                    "machine drain requires a committed drain episode",
                ));
            }
            if matches!(
                event_type.as_str(),
                event_type::CELL_DEGRADED | event_type::CELL_RECOVERED | event_type::CELL_DRAINED
            ) {
                return Err(Error::forbidden(
                    "cell events require a committed cell transition",
                ));
            }
            if event_type == event_type::MACHINE_SUSPECTED {
                return Err(Error::forbidden(
                    "suspicion events require a membership observation",
                ));
            }
            if event_type.is_empty() || event_type.len() > 128 {
                return Err(Error::invalid("bad event type"));
            }
            let seq = ctx.event(event_type, data.clone())?;
            Ok(Outcome::Event { seq })
        }
        Command::WebhookProtocol { action } => super::webhook::apply(ctx, action),
        Command::ExpireIdempotency => {
            ctx.c.execute(
                "DELETE FROM idempotency WHERE created_at < ?1",
                [ctx.at.saturating_sub(DAY_MS)],
            )?;
            Ok(Outcome::Done)
        }
        Command::SetStopped {
            app,
            stopped,
            observed_at,
        } => {
            let halt = stopped.then_some(super::steps::Halt::Stop);
            workloads::set_stopped(ctx, app, halt, *observed_at)
        }
        Command::Restart {
            app,
            observed_at,
            token,
        } => super::deploy::restart(ctx, app, *observed_at, token.as_ref()),
        Command::DeployResources { batch } => super::batch::apply(ctx, batch),
        Command::RollbackApp {
            app,
            revision,
            expected_revision,
        } => super::deploy::rollback_app(ctx, app, *revision, *expected_revision),
        Command::DisconnectApp {
            id,
            expected_version,
        } => super::deploy::disconnect_app(ctx, id, *expected_version),
        Command::RemoveDecl {
            kind,
            id,
            expected_revision,
        } => super::decl::remove_decl(ctx, *kind, id, *expected_revision),
        // extend here: P1
        Command::ConfirmToken { id, by } => super::tokens::confirm_token(ctx, id, by),
        Command::ExpirePendingTokens { now } => super::tokens::expire_pending(ctx, *now),
        // extend here: P0/P6/P10
        Command::SetClusterConfig { key, value } => super::cluster_config::set(ctx, key, value),
        Command::Update { op } => super::update::apply(ctx, op),
        // extend here: P6
        Command::UpdateMachineFacts {
            machine,
            facts,
            reserve,
        } => machines::update_facts(ctx, *machine, facts, reserve),
        Command::StartDrain { machine, deadline } => {
            super::drain::start_drain(ctx, *machine, *deadline)
        }
        Command::FinishDrain {
            machine,
            outcome,
            message,
        } => super::drain::finish_drain(ctx, *machine, *outcome, message.as_deref()),
        Command::Shortage { op, id, payload } => super::shortage::apply(ctx, *op, *id, payload),
        Command::MoveBuiltinImage { image, reference } => {
            super::decl_cron::move_builtin(ctx, image, reference)
        }
        Command::ShortageFailed { id, message } => super::shortage::failed(ctx, *id, message),
        Command::IdleEpisode { machines, op } => super::shortage::idle_episode(ctx, machines, *op),
        // extend here: P7
        Command::VolumeRequest {
            volume_id,
            op,
            payload,
        } => super::volumes::request(ctx, volume_id, *op, payload),
        Command::VolumeAnswer { .. } => {
            Err(Error::invalid("a volume callback requires a request ID"))
        }
        Command::ClaimEbs {
            machine,
            request_id,
            external_id,
        } => super::volumes::claim_ebs(ctx, *machine, request_id, external_id),
        Command::AnswerVolumeRequest {
            request_id, answer, ..
        } => super::volumes::answer(ctx, request_id, answer),
        Command::RemoveRetainedVolume { volume_id, .. } => super::volumes::remove(ctx, volume_id),
        Command::LocalDiskDeleted { machine, volume_id } => {
            super::volumes::cleaned(ctx, *machine, volume_id)
        }
        // extend here: P8
        Command::CancelRun { run } => jobs::cancel(ctx, run),
        Command::FenceResponders => super::event_jobs::fence(ctx),
        Command::DispatchEventJob {
            run,
            attempt,
            machine,
            key,
        } => super::event_jobs::dispatch(ctx, run, *attempt, *machine, key.as_ref()),
        Command::StartHandlerRun {
            app,
            event_seq,
            job,
            key,
        } => super::handlers::start_run(ctx, app, *event_seq, job, key),
        Command::AckHandler { app, seq, outcome } => super::handlers::ack(ctx, app, *seq, *outcome),
        // extend here: P10
        Command::RecordUsage { reports } => super::usage::record(ctx, reports),
        Command::SealUsage { batch_records } => super::usage::seal(ctx, *batch_records),
        Command::AckUsage {
            seqs,
            set_error,
            last_error,
            failing,
        } => super::usage::ack(
            ctx,
            seqs,
            *set_error,
            last_error.as_deref(),
            failing.as_ref(),
        ),
        // extend here: P3
        Command::SetRolloutState {
            app,
            pod,
            generation,
            state,
            message,
        } => super::rollout::set_state(ctx, app, pod, *generation, state, message.as_deref()),
        Command::RecordPodDetail {
            instance,
            generation,
            machine,
            allocated_at,
            status,
            message,
        } => super::rollout::record_detail(
            ctx,
            instance,
            *generation,
            *machine,
            *allocated_at,
            *status,
            message.as_deref(),
        ),
        // end of 1.1.0 commands
        // 1.2.1 certificates
        Command::PutCertificate { row } => super::certificates::put(ctx, row),
        Command::DeleteCertificate { id, force } => super::certificates::delete(ctx, id, *force),
        Command::CertificateExpiry { id, days } => super::certificates::expiry(ctx, id, *days),
        // end of 1.2.1 commands
        // 1.2.3 label quotas
        Command::SetQuota {
            key,
            value,
            cpu_milli,
            memory_bytes,
            pods,
            reserved_cpu_milli,
            reserved_memory_bytes,
        } => super::quota::set(
            ctx,
            key,
            value,
            &super::quota::Limits {
                cpu_milli: *cpu_milli,
                memory_bytes: *memory_bytes,
                pods: *pods,
                reserved_cpu_milli: *reserved_cpu_milli,
                reserved_memory_bytes: *reserved_memory_bytes,
            },
        ),
        Command::RemoveQuota { key, value } => super::quota::remove(ctx, key, value),
        // 1.2.5 cluster links
        Command::PutLink {
            id,
            url,
            name,
            code_hash,
            code,
            key,
            token_hash,
            scope,
            workloads,
            sandbox,
        } => super::links::put(
            ctx,
            &super::links::NewLink {
                id,
                url,
                name: name.as_deref(),
                code_hash,
                code,
                key,
                token_hash,
                scope,
                workloads,
                sandbox: sandbox.as_deref(),
            },
        ),
        Command::SetLinkState {
            id,
            state,
            reason,
            last_answer_at,
            connected,
        } => super::links::set_state(
            ctx,
            id,
            *state,
            reason.as_deref(),
            *last_answer_at,
            *connected,
        ),
        Command::RemoveLink { id } => super::links::remove(ctx, id),
        // 1.2.6
        Command::ReportIngress {
            machine,
            reason,
            probe,
        } => super::ingress::report(ctx, *machine, reason.as_deref(), *probe),
        // 1.2.6 automatic certificates
        Command::PutAcmeAccount {
            directory,
            key,
            fingerprint,
            url,
        } => super::automatic::put_account(ctx, directory, key, fingerprint, url.as_deref()),
        Command::AutomaticCertificate { domain, change } => {
            super::automatic::change(ctx, domain, change)
        }
        Command::SetInternalRoot { root } => super::automatic::set_internal_root(ctx, root),
        Command::CreatePairSecret { id, sealed } => super::pairs::create(ctx, id, sealed),
        Command::Batch { commands } => batch(ctx, commands),
    }
}

/// `Batch`: each command runs under its own savepoint with every check it has as an entry of
/// its own; a rejection rolls back that command only. A storage fault (`unavailable`) fails
/// the whole entry, as it would fail a single command's entry.
fn batch(ctx: &Ctx<'_>, commands: &[Command]) -> Response {
    if commands.len() > MAX_BATCH {
        return Err(Error::invalid(format!(
            "a batch carries at most {MAX_BATCH} commands"
        )));
    }
    if commands.iter().any(|c| matches!(c, Command::Batch { .. })) {
        return Err(Error::invalid("a batch cannot contain a batch"));
    }
    if commands
        .iter()
        .any(|command| matches!(command, Command::DrainCell { .. }))
    {
        return Err(Error::invalid("a cell drain must stand alone"));
    }
    let mut results = Vec::with_capacity(commands.len());
    // A16: `allocated_at` (the entry's index) names an allocation, so one entry never
    // creates two allocations of the same instance.
    let mut allocated = std::collections::HashSet::new();
    for command in commands {
        if matches!(command, Command::WebhookProtocol { .. }) {
            results.push(Err(Error::invalid(
                "webhook protocol commands cannot be batched",
            )));
            continue;
        }
        let placed = match command {
            Command::Allocate { instance, .. } | Command::AllocateSurge { instance, .. } => {
                Some(instance)
            }
            _ => None,
        };
        if let Some(instance) = placed {
            if !allocated.insert(instance) {
                results.push(Err(Error::conflict(format!(
                    "{instance} is allocated earlier in this batch"
                ))));
                continue;
            }
        }
        if placed.is_none() {
            ctx.allocations.borrow_mut().clear();
        }
        ctx.c.execute_batch("SAVEPOINT nca_batch_cmd")?;
        let response = dispatch(ctx, command);
        match &response {
            Ok(_) => ctx.c.execute_batch("RELEASE nca_batch_cmd")?,
            Err(_) => ctx
                .c
                .execute_batch("ROLLBACK TO nca_batch_cmd; RELEASE nca_batch_cmd")?,
        }
        if let Err(e) = &response {
            if e.code == ErrorCode::Unavailable {
                return Err(e.clone());
            }
        }
        results.push(response);
    }
    Ok(Outcome::Batch { results })
}

/// Helper for handlers: `conflict` naming the property the check enforces.
pub(crate) fn violates(property: &str, message: impl std::fmt::Display) -> Error {
    Error::conflict(format!("{message} ({property})"))
}
