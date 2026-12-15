"""PYCOR-023: how each token of the extracted table is read. Written from the documents, not from the SDK code.

Classes:
  EXPORTED   a Python class, alias or error the 1.2 documents (or the 1.1.0 plan, where 1.2 says nothing against it)
             present as importable from the package root
  SUBMODULE  a Python class the documents import from a submodule, not from the root
  RETURNED   named on the record's removed list, brought back by 1.2 with a new meaning
  REMOVED_12 a 1.1 SDK name that 1.2 itself removed or replaced (the quote is the 1.2 sentence)
  OLD        named on the record's removed list; the documents mention it only as removed or as Rust
  OTHER      not a Python SDK name: built-in or standard library, wire value, daemon (Rust) type, AWS API name,
             HTTP verb, file label, or an ordinary capitalised word
"""

EXPORTED = {
    "App", "AppCollection", "AppStatus", "Autoscale", "AuthenticationError", "Certificate", "CertificateCollection",
    "Change", "CheckResult", "Cluster", "ClusterResources", "ClusterStatus", "ConflictError", "ContainerAppsError",
    "CostRow", "CursorExpiredError", "Delivery", "Deployment", "DeploymentAction", "DeploymentError",
    "DeploymentState", "DeploymentStatus", "Duration", "Event", "ForbiddenError", "JSON", "JSONValue", "Log", "Login",
    "Machine", "MachineCollection", "MachineScale", "MachineScaleStatus", "MachineState", "Metric", "Metrics",
    "NotFoundError", "Pod", "PodState", "Preview", "Price", "PriceCollection", "PriceSheet", "PrivateImage",
    "Quantity", "Revision", "Route", "RunState", "Secret", "SecretCollection", "SecretInfo", "Size", "Timeout",
    "Token", "TokenCollection", "TokenScope", "TransportError", "UnavailableError", "UnknownOutcomeError",
    "UsageCollection", "UsageRow", "ValidationError", "Volume", "VolumeCollection", "VolumeStatus",
    "WaitTimeoutError", "Watch", "Webhook", "WebhookCollection",
    # Named by sdk/python/README.md only since PR #158 (lines 121-123): the first run of this check found them
    # exported and named by no document. They are expected at the root because of those README lines.
    "LogStream", "JobRun", "Source", "JobCollection", "JobRunCollection", "MachineScaleCollection",
}
DOCUMENTED_AFTER_FIRST_RUN = {"LogStream", "JobRun", "Source", "JobCollection", "JobRunCollection",
                              "MachineScaleCollection"}
# Stale wording: `InvalidError` of plans/1.2.1 and plans/1.2.2 is the error that sdk/python/README.md (a named source of
# the reading table) calls `ValidationError` for the same refusals. name -> (file, line, quote) pairs that must be true.
STALE_WORDING = {
    "InvalidError": [
        ("plans/1.2.1/README.md", 71, "Each failure is `InvalidError`"),
        ("plans/1.2.2/implementation.md", 175, "raises `InvalidError` at path `image.credentials.secret_key`"),
        ("sdk/python/README.md", 96, "a literal raises `ValidationError` at `image.credentials.password`"),
        ("sdk/python/README.md", 106, "A failed check raises `ValidationError` and stores nothing."),
    ],
}
# The 13 subclasses the record counts, and what the reading table makes of them (table rows: SDK `TimeoutError` ->
# `WaitTimeoutError`; the three `Deployment*Error` names -> `DeploymentError`).
RECORD_ERRORS = ["ValidationError", "AuthenticationError", "ForbiddenError", "NotFoundError", "ConflictError",
                 "UnavailableError", "TransportError", "UnknownOutcomeError", "TimeoutError",
                 "DeploymentFailedError", "SupersededError", "DeploymentStoppedError", "CursorExpiredError"]
ERROR_TABLE = {"TimeoutError": "WaitTimeoutError", "DeploymentFailedError": "DeploymentError",
               "SupersededError": "DeploymentError", "DeploymentStoppedError": "DeploymentError"}
SUBMODULE = {"IAM": "nabedra_container_apps.aws (plans/1.2.2/README.md:9, sdk/python/README.md:75)"}
RETURNED = {"Job"}
# name -> (file, line, quote that must stand on that line). The checker reads the line and refuses a quote that is not there.
REMOVED_12 = {
    "PodSpec": ("docs/release-1.2.md", 11, "Give `App` or `Job` the image and workload fields directly."),
    "Cron": ("docs/release-1.2.md", 13, "Use `Job` for manual runs, schedules and event subscriptions."),
    "Handler": ("docs/release-1.2.md", 13, "Use `Job` for manual runs, schedules and event subscriptions."),
    "Connection": ("docs/release-1.2.md", 14, "Declare outgoing access with `connects_to`."),
    "CronRun": ("docs/testing/1.2.2-backlog/README.md", 26, "| `CronRun`, `crons.runs` | `JobRun`, `jobs.runs` |"),
    "RegistryInfo": ("docs/release-1.2.2.md", 87, "| `cluster.registries`, `RegistryInfo`, `nca registry`, `/v3/registries` |"),
    "RegistryCollection": ("docs/release-1.2.2.md", 87, "| `cluster.registries`, `RegistryInfo`, `nca registry`, `/v3/registries` |"),
    "ImageCollection": ("plans/1.2.0/cluster.md", 130, "Remove `rotate` and the standalone `images.resolve` surface."),
    "CronCollection": ("plans/1.2.0/implementation.md", 34, "| `Cron` | Use `Job(id=...)`."),
    "CronRunCollection": ("plans/1.2.0/implementation.md", 34, "| `Cron` | Use `Job(id=...)`."),
    "ConnectionCollection": ("plans/1.2.0/implementation.md", 37, "| Named or bidirectional connection | Move each direction to its source."),
    "TimeoutError": ("plans/1.2.0/cluster.md", 123, "Other waits use `WaitTimeoutError` inheriting both `ContainerAppsError` and built-in `TimeoutError`."),
    "DeploymentFailedError": ("plans/1.2.0/cluster.md", 123, "`DeploymentError` carries `state` (`failed`, `superseded`, `stopped` or `timeout`)"),
    "SupersededError": ("plans/1.2.0/cluster.md", 123, "`DeploymentError` carries `state` (`failed`, `superseded`, `stopped` or `timeout`)"),
    "DeploymentStoppedError": ("plans/1.2.0/cluster.md", 123, "`DeploymentError` carries `state` (`failed`, `superseded`, `stopped` or `timeout`)"),
}
# The quote for Job coming back (plans/1.2.0/README.md:5), and the 1.1 sentence that had removed it.
JOB_RETURNED = ("plans/1.2.0/README.md", 5, "An `App` keeps replicas running. A `Job` runs a command to completion.")
JOB_REMOVED_IN_11 = ("plans/1.1.0/cluster/crons.md", 7, "There is no separate `Job` type")
# Named on the record's removed list; the 1.2 documents name them only as removed or as Rust type names.
OLD = {"Blueprint", "Capacity", "Autoscaling", "MachineAutoscaling", "Registry", "Credentials", "Cell", "AppHandle",
       "PodHandle", "Snapshot"}

OTHER_REASON = {}
for _reason, _names in {
    "built-in or standard library": "None True False Exception BaseException RuntimeError TypeError Decimal Literal "
        "Mapping Sequence Iterator AsyncIterator PathLike Self TracebackType Python".split(),
    "HTTP verb or protocol word": "GET POST PUT DELETE HTTP HTTPS TCP TLS DNS URL PORT".split(),
    "file, key or certificate label": "BEGIN CERTIFICATE PRIVATE KEY ENCRYPTED PEM PFX PKCS DER RSA EC OpenSSL SHA "
        "BLOB TEXT NULL NOT PRIMARY Proc MemTotal Dockerfile Cargo README REFERENCE RUBRIC FREEZE MANIFEST".split(),
    "AWS or provider name": "AKIA AKIAEXAMPLE Amz AWS ECR EFS EC2 AMI ACME Nitro GetAuthorizationToken AttachVolume "
        "AvailabilityZone ClientToken CreateTags CreateVolume DeleteVolume DescribeVolumes DetachVolume InstanceId "
        "InstanceIds InstanceType LaunchTemplate LaunchTemplateName MaxCount MinCount ModifyVolume PassRole "
        "ResourceType RunInstances SubnetId TagSpecifications TerminateInstances UserData VolumeId VolumeIds "
        "VolumeType Tags Device Force Value".split(),
    "daemon (Rust) type or API record": "CapacityCommand CapacityRequestRow CertificateExpiry CertificateExpiryTask "
        "ClusterSnapshot DeclKind DeleteCertificate DeploymentKind IdleInputs IdleObservation NodeConfig NotWakeable "
        "PutCertificate RegistryCmd RegistryCredentials RegistryLoginRow ResolvedRoute RuntimeResolver SecretWrite "
        "StateReader WakeApp WakeResult AwsIam Kind Collection Certificates Registries Proxy Entry".split(),
    "unit, abbreviation or constant": "Ki Mi Gi Ti GiB USD UTC ISO IANA ID IDs CA CAS CPU SUBNETS TYPES KEY".split(),
    "ordinary capitalised word": "After Approximate Ask Conceptual Content Expired Grow Join Madrid Europe Pass "
        "Repeat Retry Running Started Stopped Smallest Target The Type Password Emit Key Command Idempotent "
        "Idempotency".split(),
}.items():
    for _n in _names:
        OTHER_REASON[_n] = _reason

# Modules and dunder names the record or the documents place at the root without being classes.
MODULES = {
    "webhook": "the record lists the `webhook` module",
    "__version__": "the record lists `__version__`",
    "aws": "a module of 1.2: plans/1.2.0/jobs.md:63 `from nabedra_container_apps import aws`; docs/release-1.2.2.md:7 uses `nabedra_container_apps.aws`",
}

# The record's own list of removed and deferred names (29); `Job` leaves it, see RETURNED.
RECORD_REMOVED = ["Blueprint", "Credentials", "Cell", "Placement", "MachineSelector", "Resources", "Capacity",
                  "HealthCheck", "Lifecycle", "Registry", "Image", "StorageDriver", "Mount", "Autoscaling",
                  "MachineAutoscaling", "Job", "Role", "EventType", "Plan", "ExecResult", "PodHandle", "AppHandle",
                  "Snapshot", "Network", "Bootstrap", "Daemon", "Topology", "Gossip", "Consensus"]


def classify(name: str) -> tuple[str, str]:
    if name in STALE_WORDING:
        return "STALE_WORDING", "stale wording for ValidationError: " + "; ".join(f"{f}:{n}" for f, n, _ in STALE_WORDING[name])
    if name in EXPORTED:
        return "EXPORTED", "documented after the first run found it (PR #158)" if name in DOCUMENTED_AFTER_FIRST_RUN else ""
    if name in SUBMODULE:
        return "SUBMODULE", SUBMODULE[name]
    if name in RETURNED:
        return "RETURNED", "plans/1.2.0/README.md:5"
    if name in REMOVED_12:
        file, line, _ = REMOVED_12[name]
        return "REMOVED_12", f"{file}:{line}"
    if name in OLD:
        return "OLD", "record list; named in the documents only as removed or as a Rust type"
    if name in OTHER_REASON:
        return "OTHER", OTHER_REASON[name]
    return "UNCLASSIFIED", ""
