//! User operations. Resolve references only after checking all grants to avoid existence oracles.
use super::*;
use crate::contract::validate;

fn valid_name(name: &str) -> Result<()> {
    validate::dns_label("name", name, "sandbox name")?;
    if name.len() > 40 {
        return Err(Error::invalid_at("name", "use at most 40 characters"));
    }
    Ok(())
}

fn next_id(c: &Connection, prefix: &str) -> Result<String> {
    // One monotonically increasing namespace, independent of user-supplied names,
    // deletions, compaction and duplicate proposals.
    let seq = db::meta_get(c, "sandbox_sequence")? + 1;
    if seq >= (1_i64 << 48) {
        return Err(Error::unavailable("sandbox identifier space exhausted"));
    }
    db::meta_set(c, "sandbox_sequence", seq)?;
    Ok(format!("{prefix}_{seq:012x}"))
}

fn destination(raw: &str, port_allowed: bool) -> bool {
    let host = match raw.rsplit_once(':') {
        Some((host, port)) if port_allowed && port.parse::<u16>().is_ok_and(|p| p != 0) => host,
        Some(_) => return false,
        None => raw,
    };
    let domain = host.strip_prefix("*.").unwrap_or(host);
    domain.len() <= 253
        && domain.split('.').all(validate::is_dns_label)
        && ((host == domain && port_allowed) || domain.parse::<std::net::IpAddr>().is_err())
}

fn allow(grant: Option<&SandboxGrant>, requires: &SandboxRights) -> Result<()> {
    if grant.is_some_and(|g| !requires.allowed(g)) {
        return Err(Error::forbidden(
            "the sandbox key does not grant the requested secret, image credentials or app",
        ));
    }
    Ok(())
}

fn validate_spec(
    c: &Connection,
    spec: &mut SandboxSpec,
    grant: Option<&SandboxGrant>,
    rights: &mut SandboxRights,
) -> Result<()> {
    if spec.image.is_some() && spec.snapshot.is_some() {
        return Err(Error::invalid("choose image or snapshot"));
    }
    if spec.image.is_none() && spec.image_credentials.is_some() {
        return Err(Error::invalid("image credentials need an image"));
    }
    if let Some(creds) = &spec.image_credentials {
        match creds {
            wire::ImageCredentials::Login { password, .. } => {
                rights.secrets.insert(password.secret.clone());
            }
            wire::ImageCredentials::AwsIam {
                secret_key: Some(key),
                ..
            } => {
                rights.secrets.insert(key.secret.clone());
            }
            wire::ImageCredentials::AwsIam { .. } => rights.machine_role = true,
        }
    }
    for value in spec.env.values().chain(spec.files.values()) {
        if let SandboxValue::Secret { secret, .. } = value {
            rights.secrets.insert(secret.clone());
        }
    }
    rights.connects_to.extend(spec.connects_to.iter().cloned());
    allow(grant, rights)?;
    if let Some(grant) = grant {
        for (k, v) in &grant.labels {
            if spec
                .labels
                .insert(k.clone(), v.clone())
                .is_some_and(|old| old != *v)
            {
                return Err(Error::forbidden(
                    "a sandbox key's labels cannot be overridden",
                ));
            }
        }
    }
    validate::labels("labels", &spec.labels)?;
    if let Some(image) = &mut spec.image {
        *image = validate::normalize_image(image).map_err(|e| Error::invalid_at("image", e))?;
        if let Some(creds) = &spec.image_credentials {
            validate::image_credentials("image_credentials", image, creds)?;
        }
    }
    check_size(spec.cpu, spec.memory, spec.disk)?;
    if spec.sleep_after.is_some_and(|t| t <= 0) || spec.remove_after.is_some_and(|t| t <= 0) {
        return Err(Error::invalid(
            "sleep_after and remove_after must be positive milliseconds or null",
        ));
    }
    for (name, value) in &spec.env {
        if !validate::env_name_ok(name)
            || matches!(value,SandboxValue::Plain(v)
            if v.contains('\0') || name.len()+v.len()+2>validate::MAX_EXEC_STRING)
        {
            return Err(Error::invalid_at(
                "env",
                "expected a valid environment name and value",
            ));
        }
    }
    for path in spec.files.keys() {
        if !path.starts_with('/')
            || path.contains('\0')
            || path[1..].split('/').any(|p| matches!(p, "" | "." | ".."))
        {
            return Err(Error::invalid_at(
                "files",
                "supply absolute paths without empty, '.' or '..' components",
            ));
        }
    }
    for value in spec.env.values().chain(spec.files.values()) {
        if let SandboxValue::Secret {
            only_for: Some(hosts),
            ..
        } = value
            && (hosts.is_empty() || hosts.iter().any(|h| !destination(h, false)))
        {
            return Err(Error::invalid_at("only_for", "supply HTTPS host names"));
        }
    }
    if let SandboxInternet::Allow(hosts) = &spec.internet
        && hosts.iter().any(|h| !destination(h, true))
    {
        return Err(Error::invalid_at(
            "internet",
            "supply host names or hosts with a port",
        ));
    }
    for name in &rights.secrets {
        validate::dns_label("secret", name, "secret name")?;
        if !c.query_row(
            "SELECT EXISTS(SELECT 1 FROM secret WHERE name=?1)",
            [name],
            |r| r.get::<_, bool>(0),
        )? {
            return Err(Error::not_found("sandbox secret"));
        }
    }
    for name in &rights.connects_to {
        validate::dns_label("connects_to", name, "app name")?;
        if !c.query_row(
            "SELECT EXISTS(SELECT 1 FROM app_decl WHERE app=?1)",
            [name],
            |r| r.get::<_, bool>(0),
        )? {
            return Err(Error::not_found("sandbox app"));
        }
    }
    Ok(())
}

fn check_size(cpu: u32, memory: u64, disk: u64) -> Result<()> {
    if cpu == 0
        || [memory, disk]
            .iter()
            .any(|&v| v == 0 || v > i64::MAX as u64 || v % (1 << 20) != 0)
    {
        return Err(Error::invalid(
            "use a positive CPU count and positive whole MiB for memory and disk",
        ));
    }
    Ok(())
}

fn create(
    ctx: &Ctx<'_>,
    grant: Option<&SandboxGrant>,
    name: Option<&str>,
    mut spec: SandboxSpec,
    fork: Option<&SandboxRecord>,
) -> Response {
    let labels = grant.map(|g| g.labels.clone()).unwrap_or_default();
    let mut rights = fork.map(|s| s.requires.clone()).unwrap_or_default();
    let mut snapshot_id = None;
    if fork.is_none()
        && let Some(source) = &spec.snapshot
    {
        let saved = snapshot(ctx.c, source, &labels)?;
        rights = saved.requires;
        allow(grant, &rights)?;
        spec.disk = spec.disk.max(saved.size);
        snapshot_id = Some(saved.id);
    }
    validate_spec(ctx.c, &mut spec, grant, &mut rights)?;
    let id = next_id(ctx.c, "sb")?;
    let name = name
        .map(str::to_owned)
        .unwrap_or_else(|| format!("box-{}", &id[3..]));
    valid_name(&name)?;
    if let Some(existing) = named(ctx.c, &name, &Labels::new())? {
        return Err(if matches(&existing.spec.labels, &labels) {
            Error::conflict("sandbox name already in use")
        } else {
            Error::not_found("sandbox")
        });
    }
    let mut s = SandboxRecord {
        id,
        name,
        spec,
        requires: rights,
        state: SandboxState::Pending,
        reason: None,
        machine: None,
        ip: None,
        incarnation: 0,
        copied_at: None,
        generation: None,
        restore: false,
        evicting: false,
        slept_at: None,
        restarted_at: None,
        created_at: ctx.at,
        used_at: ctx.at,
        version: ctx.idx,
        task: None,
        fork_of: fork.map(|s| s.id.clone()),
        snapshot_id,
        stopping_vm: false,
        urls: Default::default(),
    };
    if let Some(parent) = fork {
        // Do not block a live source behind a fork that cannot even reserve quota.
        s.machine = parent.machine;
        s.state = SandboxState::Starting;
        if let Some(why) = super::super::quota::sandbox_blocked(ctx.c, &s, None)? {
            return Err(Error::conflict(why));
        }
        let machine = parent
            .machine
            .ok_or_else(|| Error::conflict("sandbox has no assigned machine"))?;
        s.machine = None;
        s.state = SandboxState::Pending;
        event(ctx, &s, event_type::SANDBOX_CREATED)?;
        return match reports::place(ctx, s, machine)? {
            Outcome::Ignored => Err(Error::conflict("the source machine cannot accept a copy")),
            outcome => Ok(outcome),
        };
    }
    store(ctx, s, Some(event_type::SANDBOX_CREATED))
}

pub(super) fn request(
    ctx: &Ctx<'_>,
    grant: Option<&SandboxGrant>,
    action: &SandboxRequest,
    expected_id: Option<&str>,
) -> Response {
    use SandboxRequest::*;
    let labels = grant.map(|g| g.labels.clone()).unwrap_or_default();
    let name = match action {
        Create { name, spec } => {
            return create(ctx, grant, name.as_deref(), (**spec).clone(), None);
        }
        RemoveSnapshot { name } => {
            let saved = snapshot(ctx.c, name, &labels)?;
            if expected_id.is_some_and(|id| id != saved.id) {
                return Err(Error::not_found("sandbox snapshot"));
            }
            if ctx.c.query_row("SELECT EXISTS(SELECT 1 FROM sandbox WHERE json_extract(record,'$.snapshot_id')=?1)",
                [&saved.id],|r|r.get::<_,bool>(0))?{
                return Err(Error::conflict("a sandbox is still starting from this snapshot"));
            }
            ctx.c
                .execute("DELETE FROM sandbox_snapshot WHERE id=?1", [&saved.id])?;
            ctx.event(
                event_type::SANDBOX_SNAPSHOT_REMOVED,
                json!({"id":saved.id,"name":saved.name,"labels":saved.labels}),
            )?;
            return Ok(Outcome::Done);
        }
        Remove { name }
        | Wake { name }
        | Url { name, .. }
        | Sleep { name }
        | Resize { name, .. }
        | Fork { name, .. }
        | Save { name, .. } => name,
    };
    let mut s = named(ctx.c, name, &labels)?.ok_or_else(|| Error::not_found("sandbox"))?;
    if expected_id.is_some_and(|id| id != s.id) {
        return Err(Error::not_found("sandbox"));
    }
    if matches!(action, Remove { .. }) {
        return remove(ctx, s);
    }
    allow(grant, &s.requires)?;
    if matches!(action, Wake { .. }) {
        if s.state == SandboxState::Asleep {
            if s.evicting {
                return result(s);
            }
            if let Some(machine) = s.machine {
                // A drain can win the race with a wake. Wait for eviction or
                // machine removal. A cancelled drain must not strand a disk.
                if s.can_release()
                    && db::get_machine(ctx.c, machine)?.is_some_and(|host| {
                        matches!(
                            host.state,
                            OperationalState::Draining | OperationalState::Leaving
                        )
                    })
                {
                    return reports::evict(ctx, s);
                }
                super::super::idle_episodes::end(ctx, machine)?;
            }
            s.state = SandboxState::Pending;
            s.reason = None;
            s.used_at = ctx.at.max(s.used_at);
            return store(ctx, s, Some(event_type::SANDBOX_WAKING));
        }
        if s.state == SandboxState::Running
            && s.task.is_none()
            && ctx.at.saturating_sub(s.used_at) >= 60_000
        {
            s.used_at = ctx.at;
            return store(ctx, s, None);
        }
        return result(s);
    }
    if matches!(action, Sleep { .. })
        && (s.state == SandboxState::Asleep || s.task == Some(SandboxTask::Sleep))
    {
        return result(s);
    }
    if s.state != SandboxState::Running || s.task.is_some() {
        return Err(Error::conflict(
            "wait for the sandbox to be running and its current operation to finish",
        ));
    }
    if let Url {
        port,
        public,
        domain,
        ..
    } = action
    {
        if *port == 0 || config(ctx.c)?.domain.as_ref() != Some(domain) {
            return Err(Error::conflict(
                "the sandbox address is no longer available",
            ));
        }
        let port = port.to_string();
        if s.urls
            .get(&port)
            .is_some_and(|url| url.public == *public && url.domain == *domain)
        {
            return result(s);
        }
        s.urls.insert(
            port,
            SandboxUrl {
                public: *public,
                domain: domain.clone(),
                revision: ctx.idx,
            },
        );
        return store(ctx, s, Some(event_type::SANDBOX_URL_CHANGED));
    }
    if !matches!(action, Fork { .. }) && forking(ctx.c, &s.id)? {
        return Err(Error::conflict("a copy of this sandbox is still starting"));
    }
    s.reason = None;
    let (task, kind) = match action {
        Sleep { .. } => (SandboxTask::Sleep, event_type::SANDBOX_SLEEPING),
        Resize {
            cpu, memory, disk, ..
        } => {
            let cpu = cpu.unwrap_or(s.spec.cpu);
            let memory = memory.unwrap_or(s.spec.memory);
            let disk = disk.unwrap_or(s.spec.disk);
            check_size(cpu, memory, disk)?;
            if cpu < s.spec.cpu || memory < s.spec.memory || disk < s.spec.disk {
                return Err(Error::invalid("CPU, memory and disk can only grow"));
            }
            if (cpu, memory, disk) == (s.spec.cpu, s.spec.memory, s.spec.disk) {
                return result(s);
            }
            let previous = s.reservation();
            s.task = Some(SandboxTask::Resize { cpu, memory, disk });
            if let Some(why) = super::super::quota::sandbox_blocked(ctx.c, &s, Some(previous))? {
                return Err(Error::conflict(why));
            }
            let machine = s
                .machine
                .ok_or_else(|| Error::conflict("sandbox has no assigned machine"))?;
            super::super::sandbox_capacity::check(ctx.c, &s, machine)?;
            return store(ctx, s, Some(event_type::SANDBOX_RESIZING));
        }
        Fork { target, .. } => {
            let mut spec = s.spec.clone();
            spec.remove_after = target.is_none().then_some(86_400_000);
            return create(ctx, grant, target.as_deref(), spec, Some(&s));
        }
        Save { target, .. } => {
            valid_name(target)?;
            if let Some(owner)=one::<Labels>(ctx.c,
                "SELECT json_extract(record,'$.labels') FROM sandbox_snapshot WHERE name=?1
                 UNION ALL SELECT json_extract(record,'$.spec.labels') FROM sandbox WHERE json_extract(record,'$.task.name')=?1",target)? {
                return Err(if matches(&owner,&labels){Error::conflict("snapshot name already in use")}
                    else{Error::not_found("sandbox snapshot")});
            }
            let machine = s
                .machine
                .ok_or_else(|| Error::conflict("sandbox has no assigned machine"))?;
            let host = super::super::alloc::eligible_machine(ctx.c, machine)?;
            let available = super::super::machines::machine_resources(
                ctx.c,
                &host,
                super::super::machines::Volumes::Declared,
            )?
            .available()
            .2;
            if available < i128::from(s.spec.disk) {
                return Err(Error::conflict(
                    "not enough room on this machine for a saved disk",
                ));
            }
            (
                SandboxTask::Save {
                    id: next_id(ctx.c, "ss")?,
                    name: target.clone(),
                },
                event_type::SANDBOX_SAVING,
            )
        }
        _ => return Err(Error::invalid("invalid sandbox operation")),
    };
    s.task = Some(task);
    store(ctx, s, Some(kind))
}
