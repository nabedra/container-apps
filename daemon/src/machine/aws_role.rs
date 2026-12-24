//! (1.2.6) `aws_role` of an infrastructure job: the region, the instance and the short-lived keys
//! of the controller as environment variables of a run.
//!
//! They are read from the metadata service each time a container is created, which gives the
//! newest keys it has, and go into that container only. Nothing here stores or logs them, and
//! the view, the state and the answer for the run's secrets never hold them.

use super::facts::{AwsInstance, aws_instance};
use crate::types::*;

const REGIONS: [&str; 2] = ["AWS_REGION", "AWS_DEFAULT_REGION"];
const KEY_ID: &str = "AWS_ACCESS_KEY_ID";
const SECRET: &str = "AWS_SECRET_ACCESS_KEY";
const TOKEN: &str = "AWS_SESSION_TOKEN";
const INSTANCE: &str = "NCA_INSTANCE_ID";

/// What a log of a run never shows of these variables ([`ContainerRuntime::environment`]).
pub(super) const HIDDEN: [&str; 2] = [SECRET, TOKEN];

/// What the controller adds to a run of `job`, below the environment `own` of the job itself.
/// Empty outside EC2, without keys on a controller that has no role: then the program in the
/// image says what it is missing.
pub(super) async fn environment(metadata_url: Option<&str>, job: &Job, own: &Env) -> Env {
    let mut env = Env::new();
    let Some(AwsInstance {
        region,
        instance_id,
        role,
    }) = aws_instance(metadata_url).await
    else {
        tracing::warn!(job = %job.name, "a run starts without AWS's region and keys: this controller has no AWS metadata service");
        return env;
    };
    // One of the two names decides both, so that a run never sees two regions.
    let region = REGIONS.iter().find_map(|r| own.get(*r)).cloned().or(region);
    if let Some(region) = region {
        for name in REGIONS {
            env.insert(name.into(), region.clone());
        }
    }
    if let Some(id) = instance_id {
        env.insert(INSTANCE.into(), id);
    }
    // The keys belong together: the job's id with the controller's secret would only confuse.
    if [KEY_ID, SECRET, TOKEN].iter().any(|k| own.contains_key(*k)) {
        return env;
    }
    let role = match role {
        Ok(role) => role,
        Err(e) => {
            tracing::warn!(job = %job.name, "a run starts without AWS keys: {}", e.message);
            return env;
        }
    };
    let timeout = job
        .timeout
        .as_deref()
        .and_then(|t| crate::v2::units::parse_duration_ms(t).ok())
        .and_then(|t| Millis::try_from(t).ok())
        .unwrap_or(0);
    if role
        .expires_at
        .is_some_and(|end| end < now_ms().saturating_add(timeout))
    {
        tracing::info!(job = %job.name, "the AWS keys of a run end before its timeout: AWS has no newer ones yet");
    }
    env.insert(KEY_ID.into(), role.keys.id);
    env.insert(SECRET.into(), role.keys.secret);
    if let Some(token) = role.keys.token {
        env.insert(TOKEN.into(), token);
    }
    env
}
