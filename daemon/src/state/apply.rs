//! Owner: A. Dispatch of every [`Command`], idempotency keys (rule "Idempotency keys"), and
//! the event-log commands (rule "Events and webhooks").

use super::db;
use super::{alloc, blueprint, jobs, machines};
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
        let stored: Option<(String, Vec<u8>, String)> = c
            .query_row(
                "SELECT token, request_hash, response FROM idempotency WHERE key = ?1",
                [&k.key],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
            )
            .optional()?;
        if let Some((token, hash, response)) = stored {
            super::volumes_v2::authorize(c, term, entry.at, &entry.command)?;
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
        super::rollout::forget_replaced(&ctx)?;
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
                    Command::PutToken {
                        id,
                        role,
                        expires_at,
                        uses_left,
                        ..
                    },
                    Ok(Outcome::Done),
                ) => serde_json::to_string(&Ok::<_, Error>(Outcome::Replayed {
                    response: serde_json::json!({
                        "type": "done",
                        "id": id,
                        "role": role,
                        "expires_at": expires_at,
                        "uses_left": uses_left,
                    }),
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
                // The committed version goes to the proposer only (CON-019): the retained
                // answer, and so the wire `result` of a replay, stays the `done` it always was.
                (Command::PutSecret { .. }, Ok(Outcome::SecretVersion { .. })) => {
                    serde_json::to_string(&Ok::<_, Error>(Outcome::Done))?
                }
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
    super::volumes_v2::authorize(ctx.c, ctx.term, ctx.at, command)?;
    match command {
        Command::InfrastructureAction { .. } => {
            Err(Error::invalid("unexpected nested infrastructure command"))
        }
        Command::ActivateLifecycleEvents { membership_idx } => {
            super::lifecycle::activate(ctx, *membership_idx)
        }
        Command::ActivateMachineSuspicion { membership_idx } => {
            super::suspicion::activate(ctx, *membership_idx)
        }
        Command::ActivateCellLifecycle { membership_idx } => {
            super::cells::activate(ctx, *membership_idx)
        }
        Command::ActivateWorkerReceipts { membership_idx } => {
            super::worker_receipts::activate(ctx, *membership_idx)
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
        Command::ActivateRouteReceipts { membership_idx } => {
            super::route_receipts::activate(ctx, *membership_idx)
        }
        Command::RecordRouteReady { machine, route } => {
            super::route_receipts::record_ready(ctx, *machine, route)
        }
        Command::ActivateVolumeReceipts { membership_idx } => {
            super::volume_receipts::activate(ctx, *membership_idx)
        }
        Command::ActivateMachineIdle { membership_idx } => {
            super::idle_episodes::activate(ctx, *membership_idx)
        }
        Command::ActivateJobVolumeReceipts { membership_idx } => {
            super::job_mounts::activate(ctx, *membership_idx)
        }
        Command::ActivatePodRestarts { membership_idx } => {
            super::restart_receipts::activate(ctx, *membership_idx)
        }
        Command::ActivateCellTransitions { membership_idx } => {
            super::cells::activate_transitions(ctx, *membership_idx)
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
        Command::ApplyBlueprint {
            blueprint,
            expected_revision,
            prune,
        } => blueprint::apply_blueprint(ctx, blueprint, *expected_revision, *prune),
        Command::PutResource {
            kind,
            app,
            name,
            spec,
            expected_version,
            observed_at,
        } => blueprint::put_resource(
            ctx,
            *kind,
            app.as_deref(),
            name,
            spec,
            *expected_version,
            *observed_at,
        ),
        Command::DeleteResource { kind, app, name } => {
            blueprint::delete_resource(ctx, *kind, app.as_deref(), name, None)
        }
        Command::DeleteResourceIfMatch {
            kind,
            app,
            name,
            expected_version,
        } => blueprint::delete_resource(ctx, *kind, app.as_deref(), name, Some(*expected_version)),
        Command::Rollback {
            revision,
            expected_revision,
        } => blueprint::rollback(ctx, *revision, *expected_revision),
        Command::ScalePod {
            app,
            pod,
            replicas,
            observed_at,
        } => blueprint::scale(ctx, app, pod, *replicas, false, *observed_at),
        Command::ScalePodBounded {
            app,
            pod,
            replicas,
            observed_at,
        } => blueprint::scale(ctx, app, pod, *replicas, true, *observed_at),
        Command::WakeApp { app } => super::wake::wake(ctx, app),
        Command::RegisterMachine {
            install_id,
            token,
            info,
            recipient_key,
        } => machines::register(ctx, *install_id, token, info, recipient_key.as_deref()),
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
        Command::PromoteRolloutPod {
            instance,
            generation,
            allocated_at,
        } => super::rollout::promote_traffic(ctx, instance, *generation, *allocated_at),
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
        Command::RecordCronOccurrence {
            cron,
            scheduled_at,
            skipped,
        } => jobs::record_occurrence(ctx, cron, *scheduled_at, *skipped),
        Command::ActivateCronReplay { membership_idx } => {
            jobs::activate_cron_replay(ctx, *membership_idx)
        }
        Command::RecordNextCronOccurrence {
            cron,
            scheduled_at,
            fence,
        } => jobs::record_next_occurrence(ctx, cron, *scheduled_at, *fence),
        Command::RecoverCron {
            cron,
            cutoff,
            fence,
        } => jobs::recover_cron(ctx, cron, *cutoff, *fence),
        Command::AdvanceCronSweep {
            expected_after,
            after,
        } => jobs::advance_cron_sweep(ctx, expected_after.as_ref(), after.as_ref()),
        Command::SetCronPaused { cron, paused } => jobs::set_paused(ctx, cron, *paused),
        Command::PutToken {
            id,
            hash,
            role,
            expires_at,
            uses_left,
            scoped_role,
            v2,
        } => super::tokens::put_token(
            ctx,
            id,
            hash,
            role,
            *expires_at,
            *uses_left,
            scoped_role.as_ref(),
            v2.as_ref(),
        ),
        Command::RevokeToken { id } => super::tokens::revoke_token(ctx, id),
        Command::PutSecret {
            name,
            ciphertext,
            v2,
        } => blueprint::put_secret(ctx, name, ciphertext, v2.as_ref()),
        Command::DeleteSecret { name } => blueprint::delete_secret(ctx, name),
        Command::AppendEvent { event_type, data } => {
            if event_type == event_type::MACHINE_DRAINED && super::cells::active(ctx.c)? {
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
        Command::AckWebhook {
            webhook,
            cursor,
            dead_letter,
        } => ack_webhook(ctx, webhook, *cursor, dead_letter.as_ref()),
        Command::TrimEvents { before } => trim_events(ctx, *before),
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
            pod,
            stopped,
            observed_at,
        } => blueprint::set_stopped(ctx, app, pod.as_deref(), *stopped, *observed_at),
        Command::Restart {
            app,
            pod,
            observed_at,
            // (1.1.0, P2) A v2 app's restart also writes its `deployment` row; a 1.0.0 app's is
            // `blueprint::restart` unchanged.
        } => super::deploy::restart(ctx, app, pod.as_deref(), *observed_at),
        // ── 1.1.0 commands: one arm each, calling the owning package's state file.
        // extend here: P2
        Command::DeployResources { batch } => super::batch::apply(ctx, batch),
        Command::DeployApps {
            apps,
            expected_revision,
            refresh,
            batch,
        } => super::deploy::deploy_apps(ctx, apps, *expected_revision, *refresh, *batch),
        Command::RollbackApp {
            app,
            revision,
            expected_revision,
        } => super::deploy::rollback_app(ctx, app, *revision, *expected_revision),
        // extend here: P2/P4/P5/P10
        Command::DeployDecl {
            kind,
            id,
            declared,
            normalized_hash,
            resolved_images,
            expected_revision,
        } => super::decl::deploy_decl(
            ctx,
            *kind,
            id,
            declared,
            normalized_hash,
            resolved_images,
            *expected_revision,
        ),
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
        } => super::volumes_v2::request(ctx, volume_id, *op, payload),
        Command::VolumeAnswer { .. } => {
            Err(Error::invalid("a volume callback requires a request ID"))
        }
        Command::ClaimEbs {
            machine,
            request_id,
            external_id,
        } => super::volumes_v2::claim_ebs(ctx, *machine, request_id, external_id),
        Command::AnswerVolumeRequest {
            request_id, answer, ..
        } => super::volumes_v2::answer(ctx, request_id, answer),
        Command::RemoveRetainedVolume { volume_id, .. } => {
            super::volumes_v2::remove(ctx, volume_id)
        }
        Command::LocalDiskDeleted { machine, volume_id } => {
            super::volumes_v2::cleaned(ctx, *machine, volume_id)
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
        } => super::quota::set(
            ctx,
            key,
            value,
            &super::quota::Limits {
                cpu_milli: *cpu_milli,
                memory_bytes: *memory_bytes,
                pods: *pods,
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
        Command::IngressHandedOver { machine, caddy } => {
            super::ingress::hand_over(ctx, *machine, *caddy)
        }
        Command::IngressMove {
            machine,
            state,
            attempt,
            reason,
        } => super::ingress::moved(ctx, *machine, *state, *attempt, reason.as_deref()),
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
        Command::AdoptCertificates {
            machine,
            certificates,
            root,
        } => super::automatic::adopt(ctx, *machine, certificates, root.as_ref()),
        Command::CreatePairSecret { id, sealed } => super::pairs::create(ctx, id, sealed),
        Command::HoldPairSecret { id, machines } => super::pairs::hold(ctx, id, machines),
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
    if commands.iter().any(|command| {
        matches!(
            command,
            Command::ActivateCronReplay { .. }
                | Command::ActivateLifecycleEvents { .. }
                | Command::ActivateMachineSuspicion { .. }
                | Command::DrainCell { .. }
                | Command::ActivateCellLifecycle { .. }
                | Command::ActivateWorkerReceipts { .. }
                | Command::ActivateRouteReceipts { .. }
                | Command::ActivateVolumeReceipts { .. }
                | Command::ActivateMachineIdle { .. }
                | Command::ActivateJobVolumeReceipts { .. }
                | Command::ActivatePodRestarts { .. }
                | Command::ActivateCellTransitions { .. }
                | Command::WebhookProtocol {
                    action: WebhookCommand::Activate { .. }
                }
        )
    }) {
        return Err(Error::invalid(
            "protocol activation must be a standalone command",
        ));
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

fn webhook_cursor(c: &Connection, webhook: &str) -> Result<u64> {
    let v: Option<i64> = c
        .query_row(
            "SELECT seq FROM webhook_cursor WHERE webhook = ?1",
            [webhook],
            |r| r.get(0),
        )
        .optional()?;
    Ok(v.map(db::u).unwrap_or(0))
}

/// Rule "Events and webhooks", with the Webhook spec's design fix: a dead letter commits in
/// the same entry as the cursor that passes it.
fn ack_webhook(
    ctx: &Ctx<'_>,
    webhook: &str,
    cursor: u64,
    dead_letter: Option<&DeadLetter>,
) -> Response {
    super::webhook::require_legacy(ctx.c)?;
    if db::get_resource(ctx.c, Kind::Webhook, "", webhook)?.is_none() {
        return Err(Error::not_found(format!("webhook {webhook:?}")));
    }
    let current = webhook_cursor(ctx.c, webhook)?;
    // CursorMonotonic: a stale or repeated acknowledgement is a no-op.
    if cursor <= current {
        return Ok(Outcome::Ignored);
    }
    let last = db::u(db::meta_get(ctx.c, "event_seq")?);
    if cursor > last {
        return Err(Error::invalid(format!(
            "cursor {cursor} is past the last event {last}"
        )));
    }
    // CursorNeverSkips: the dead letter, if any, is an event this entry passes.
    if let Some(dl) = dead_letter {
        if dl.seq <= current || dl.seq > cursor {
            return Err(Error::invalid(
                "dead letter is not an event this acknowledgement passes",
            ));
        }
        ctx.c.execute(
            "INSERT OR IGNORE INTO webhook_dead_letter (webhook, seq, attempts, error, at)
             VALUES (?1, ?2, ?3, ?4, ?5)",
            params![webhook, db::i(dl.seq), dl.attempts, dl.error, ctx.at],
        )?;
    }
    ctx.c.execute(
        "INSERT INTO webhook_cursor (webhook, seq) VALUES (?1, ?2)
         ON CONFLICT(webhook) DO UPDATE SET seq = excluded.seq",
        params![webhook, db::i(cursor)],
    )?;
    Ok(Outcome::Done)
}

/// Trims events with `seq < before`, never past the lowest cluster webhook cursor.
fn trim_events(ctx: &Ctx<'_>, before: u64) -> Response {
    super::webhook::require_legacy(ctx.c)?;
    // Never past the end of the log either, so the floor stays a real event bound.
    let last = db::u(db::meta_get(ctx.c, "event_seq")?);
    let mut bound = before.min(last.saturating_add(1));
    for row in db::list_kind(ctx.c, Kind::Webhook)? {
        let cursor = webhook_cursor(ctx.c, &row.name)?;
        // Events at or below the cursor are delivered; the next one must stay.
        bound = bound.min(cursor.saturating_add(1));
    }
    let floor = db::u(db::meta_get(ctx.c, "event_floor")?);
    if bound <= floor {
        return Ok(Outcome::Done);
    }
    ctx.c
        .execute("DELETE FROM event WHERE seq < ?1", [db::i(bound)])?;
    db::meta_set(ctx.c, "event_floor", db::i(bound))?;
    Ok(Outcome::Done)
}

/// Helper for handlers: `conflict` naming the property the check enforces.
pub(crate) fn violates(property: &str, message: impl std::fmt::Display) -> Error {
    Error::conflict(format!("{message} ({property})"))
}
