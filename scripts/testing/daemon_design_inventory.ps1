[CmdletBinding()]
param([switch]$Verify, [string]$MappingOutput, [ValidatePattern('^[a-f0-9]{40}$')][string]$ReviewedCommit)

$ErrorActionPreference = 'Stop'
Push-Location (Join-Path $PSScriptRoot '../..')
try {
    $root = (Get-Location).Path
    $models = 'docs/testing/daemon/helpers/shared'
    $checks = @{}
    $mutants = @{}
    $witnesses = @{}
    $goalById = @{
        'COR-011' = 'ThreeVoters'
        'COO-019' = 'ClusterServesWithoutInitMachine'
        'COR-028' = 'RevisionAdvanced'
        'COR-034' = 'AllInstancesRunning'
        'COR-097' = 'OccurrenceCompleted'
        'COR-109' = 'Delivered'
    }

    function Add-Entry($index, $key, $file) {
        if (!$index.ContainsKey($key)) { $index[$key] = @() }
        $index[$key] += $file
    }

    $extraGoals = @{
        'CON-008' = @('RacingScalesConverge')
        'REC-011' = @('PendingRecoveredAfterStaleReject')
        'RES-011' = @('ShortagesRecurAfterScale')
        'FT-035' = @('ReissueBeyondConcreteIds')
        'REC-024' = @('ConcurrentReplay')
        'COR-095' = @('WaitingCancelReached','LateStartReplyReached','RetryRacesCancel','GoneAfterLostReply','CancelledContainerGoneAfterHeal')
        'COR-110' = @('LostAckRecovered','EditFiltersEvent','DeletedInFlightRejected','EditedBacklogDelivered')
        'SEC-029' = @('RevokedRemoteAfterLoss','RevokedLocalStream')
        'SEC-030' = @('RoleReducedWhileRelayed','RoleRegrantedOnMember','RoleDeletedOnMember')
    }
    foreach ($file in Get-ChildItem $models -Recurse -Filter '*.cfg' | Sort-Object FullName) {
        $path = [IO.Path]::GetRelativePath($root, $file.FullName).Replace('\', '/')
        $content = Get-Content $file.FullName -Raw
        $active = @([regex]::Matches($content, '(?m)^[ \t]*(?:INVARIANTS?|PROPERT(?:Y|IES))\b([ \t]*[^\r\n]*(?:\r?\n[ \t]+[A-Za-z][A-Za-z0-9_]*(?:[ \t]+[A-Za-z][A-Za-z0-9_]*)*[ \t]*(?=\r?$))*)') |
            ForEach-Object { ($_.Groups[1].Value -split '\\\*')[0] -split '\s+' } | Where-Object { $_ })
        if ($file.Directory.Name -eq 'mutants') {
            if ($content -notmatch '(?m)^\\\* expect:\s+(\w+)') { throw "Missing expect directive in $path" }
            $expect = $Matches[1]
            if ($expect -notin $active) { throw "$path does not check declared property $expect" }
            Add-Entry $mutants "$($file.Directory.Parent.FullName)|$expect" $path
        } elseif ($file.Directory.Name -eq 'witnesses') {
            if ($content -notmatch '(?m)^\\\* witness:\s+(\w+)') { throw "Missing witness directive in $path" }
            $goal = $Matches[1]
            if ("Not$goal" -notin $active) { throw "$path does not check Not$goal" }
            Add-Entry $witnesses $goal $path
        } else {
            foreach ($property in $active) {
                if ($property -eq 'QuietTailRemoved') {
                    $id = 'RES-020'
                } elseif ($property -match '^([A-Z]+)(\d{3})_') {
                    $id = "$($Matches[1])-$($Matches[2])"
                } else {
                    continue
                }
                $definitions = @(Get-ChildItem $file.Directory.FullName -Filter '*.tla' |
                    Where-Object { (Get-Content $_.FullName -Raw) -match "(?m)^$property\s*==" })
                if ($definitions.Count -ne 1) { throw "$path has $($definitions.Count) definitions of $property" }
                Add-Entry $checks $id ([pscustomobject]@{
                    property = $property
                    path = $path
                })
            }
        }
    }

    $related = @{
        'PYCOR-009' = 'COR-028 | The daemon witness checks read-only planning. The SDK must demonstrate which request it emits.'
        'PYCOR-010' = 'COO-004 | A successful daemon reply is tied to a committed revision. The SDK must decode that revision.'
        'PYCOR-018' = 'CON-007, CON-004 | B03 and the daemon CAS model cover the race. The SDK must send a field patch and the observed version, and surface conflict after one request.'
        'PYEDGE-005' = 'CON-006 | The daemon checks the revision. The SDK must preserve the stale expected revision and map the error.'
        'PYFT-001' = 'COO-004, FT-008 | Endpoint failure can overlap a committed write. SDK endpoint selection and connection behavior are separate.'
        'PYFT-003' = 'IDM-004, IDM-005, IDM-006 | The server deduplicates a stable key. The SDK must retain the key across replay and generate a fresh one per call.'
        'PYFT-004' = 'FT-008, IDM-006 | The daemon distinguishes unproposed and uncertain writes. The SDK must enforce retry classes and retry counts.'
        'PYFT-006' = 'FT-008, IDM-006 | A truncated success can occur after commit. The SDK must classify the incomplete response and preserve key identity.'
        'PYFT-009' = 'REC-023 | W06 covers the server cursor. SDK reconnection must use the last yielded cursor across endpoints.'
        'PYFT-010' = 'REC-023, RES-020 | Trimming can race a reconnect. The server rejects the stale cursor and SDK maps it to NotFoundError.'
        'PYFT-011' = 'FT-008, IDM-006 | An earlier submitted write can still commit when the next endpoint refuses one. The SDK must retain the strongest uncertainty across endpoints.'
    }
    $gaps = @{
        'IDM-011' = 'A duplicate pause or resume can survive election. Check the scheduled cursor and each accepted occurrence across those duplicate requests.'
        'RES-002' = 'Repeated compaction across election needs a join between the durable applied and snapshot install cursors. Disk size and rate stay measured.'
        'RES-018' = 'Check retained volumes through owner deletion, duplicate garbage-collection or deletion requests and leader change.'
        'SEC-001' = 'Verify deployed host port ownership after process restart and policy reapply.'
        'SEC-007' = 'Check negotiated TLS wire versions before and after restart.'
        'SEC-020' = 'Policy rewrite can reorder foreign firewall state. Model an independent owner update racing managed chain replacement and validate exact rules on a real host.'
        'SEC-026' = 'Inspect on-disk files, process environment and write-ahead logs after restart for exposure.'
        'COO-007' = 'Replication equivalence requires independent applied state per voter. A single abstract store cannot reveal a local-clock or non-deterministic apply.'
        'COO-011' = 'View projection must be consistent at one applied index. The reconcile model checks version order and digest recovery and leaves projection equality open.'
        'COR-124' = 'Snapshot publication can race commit and partial apply. Restore explores a representative index without proving the full durable snapshot contract.'
        'FT-001' = 'Distinguish dead daemon from surviving runtime and jointly observe the running instance, route and policy.'
        'FT-002' = 'Core failure can race serve and an in-flight reply. Journal abstracts daemon lifecycle and process/supervisor ordering.'
        'FT-009' = 'Disconnect races a committed rollout. The rollout model examines leadership change without client disconnect.'
        'FT-012' = 'Registry outage races restart of a cached image and resolution of unseen content.'
        'FT-014' = 'A halted pull competes with reconciliation of other allocations.'
        'FT-017' = 'Member disk exhaustion races cached view publication, runtime activity and connectivity.'
        'FT-024' = 'DNS answers from last installed state during quorum loss. Joint view and endpoint behavior remain open.'
        'FT-025' = 'Kernel policy must survive vote loss and daemon restart while endpoint ownership changes.'
        'FT-026' = 'Last-good routes and backend readiness have a cross-protocol failure path under quorum loss.'
        'FT-027' = 'Ingress failover involves caller routing, a surviving proxy and the latest valid backend set.'
        'FT-028' = 'Lost backend remains configured until an independent reachability detector and proxy update agree.'
        'FT-036' = 'Local status must separate unavailable consensus from cached identity and runtime health.'
        'REC-002' = 'Rolling replacement can mix binaries and durable state schemas. Deployment testing also needs the actual units and binary.'
        'REC-013' = 'Restart and discovery compete with start acknowledgement and adoption of the same container.'
        'REC-019' = 'A proxy can crash or reject a full load while publication advances. A retry/reload check is missing.'
        'REC-020' = 'Container or daemon restart can intersect with remount and volume release. Retained bytes require live evidence.'
        'REC-026' = 'Round-trip state identity and failed publication should compose snapshot, validation and restore. The model uses representative values.'
        'SEC-019' = 'Kernel programming may interleave with traffic and view apply. Address reuse checks cover one case and do not establish atomic policy replacement.'
        'COR-110' = 'Subscription edits can precede sending or race an in-flight send and ack. Delivery currently models a stable subscription per worker.'
        'COR-095' = 'A cancellation can race a late start/status and a retry. The combined cancel/late-status execution needs a check.'
        'SEC-009' = 'An idempotency key is scoped to the credential as well as payload. A fingerprint model alone cannot detect cross-token cached replies.'
        'SEC-029' = 'Revocation can race authorization, relay and cache expiry. The propagation time still needs a live measurement.'
        'SEC-030' = 'Role updates and a relayed in-flight write need an explicit authorization linearization point.'
    }
    $partial = @{
        'COO-011' = 'CON-016, REC-017'; 'COO-012' = 'COO-013, COO-016'
        'COR-124' = 'COO-009, REC-027'
        'EDGE-001' = 'COO-019, COR-011'; 'EDGE-002' = 'COO-005, CON-011'
        'EDGE-003' = 'SEC-002, SEC-003'; 'EDGE-004' = 'CON-001, RES-017'
        'EDGE-005' = 'COO-014, COO-016'; 'EDGE-006' = 'REC-009, COO-014'
        'EDGE-007' = 'CON-010, FT-015'; 'EDGE-012' = 'COR-042, COR-028'
        'EDGE-016' = 'CON-009, COR-033'; 'EDGE-017' = 'COR-031'
        'EDGE-018' = 'CON-008, CON-012'; 'EDGE-019' = 'CON-009, FT-029'
        'EDGE-020' = 'RES-009'; 'EDGE-021' = 'CON-011'; 'EDGE-022' = 'RES-017, CON-010'
        'EDGE-024' = 'CON-015, COR-033'; 'EDGE-025' = 'SEC-002, CON-001'
        'EDGE-026' = 'COR-093'; 'EDGE-027' = 'COR-093'; 'EDGE-029' = 'CON-008, RES-023'
        'EDGE-030' = 'REC-027, REC-028'; 'EDGE-031' = 'REC-027, REC-028'
        'FT-001' = 'REC-001, FT-015'; 'FT-002' = 'FT-004, COO-009'; 'FT-009' = 'REC-012'
        'FT-012' = 'CON-013, REC-015'; 'FT-014' = 'CON-013, REC-011'
        'FT-017' = 'FT-013, FT-015'; 'FT-024' = 'CON-016, FT-015'
        'FT-025' = 'SEC-017, FT-015'; 'FT-026' = 'CON-016, FT-015'
        'FT-027' = 'CON-016, FT-015'; 'FT-028' = 'FT-018, REC-017'; 'FT-036' = 'FT-004, REC-015'
        'REC-013' = 'REC-001, REC-014'; 'REC-020' = 'FT-020, REC-016'
        'REC-026' = 'COO-009, REC-027'; 'SEC-009' = 'IDM-005'; 'SEC-019' = 'SEC-017'
        'IDM-011' = 'COR-102, REC-022'; 'RES-002' = 'REC-007, REC-005'
        'RES-018' = 'COR-033'
    }
    $edge = @{
        '001' = 'All protocols are composed at quorum size one with no second machine.'
        '002' = 'A two-node topology composes member placement and relay visibility.'
        '003' = 'An existing local identity must bar enrolment before any remote token charge.'
        '004' = 'Exhaustion races token charge, removal, address reuse and cross-endpoint retries.'
        '005' = 'Both leave paths must preserve the only voter and running allocations.'
        '006' = 'Acceptance must reach the caller before self-removal, then another voter finishes drain.'
        '007' = 'All-cordoned eligibility spans DNS, existing containers and new placements.'
        '012' = 'Dependency graph validation must precede any commit.'
        '016' = 'Deletion observes current references at commit, including competing creates or updates.'
        '017' = 'A missing rollback target must neither append a revision nor mutate state.'
        '018' = 'Scale through zero removes occupants and addresses before new generations use those ordinals.'
        '019' = 'App deletion must cancel running attempts and prevent a late retry.'
        '020' = 'Oversized demand stays pending without a reservation against capacity.'
        '021' = 'Exhausted isolation slots leave excess replicas pending without co-location.'
        '022' = 'IP exhaustion participates in eligibility and reservation without aliasing.'
        '024' = 'Unsatisfied resize must preserve backing data, allocation and requested size.'
        '025' = 'Expiry and exhausted uses are checked at apply; previous registration retry is a distinct case.'
        '026' = 'Zero retries has a precise one-attempt bound, included in the Jobs abstraction.'
        '027' = 'No timeout cannot be conflated with a zero-valued finite timeout.'
        '029' = 'Manual scale must linearize with the policy and respect its current bounds.'
        '030' = 'Restore validates publication preconditions before touching existing state.'
        '031' = 'Corrupt input must leave destination untouched; the byte-level corruption check is separate.'
    }

    function Classify($row, $file, $project) {
        $id = $row.id
        if ($row.pass_criteria -match '(?i)(?<!No )design check\b|TLC explores exhaustively') {
            return @('Explicit', 'The pass criteria require a TLC property or reachability witness.')
        }
        if ($related.ContainsKey($id)) { return @('Indirect', $related[$id].Replace(' | ', '. ')) }
        if ($gaps.ContainsKey($id)) { return @('Design obligation', $gaps[$id]) }
        if ($id -match '^EDGE-(\d{3})$' -and $edge.ContainsKey($Matches[1])) {
            return @('Design obligation', $edge[$Matches[1]])
        }
        if ($id -eq 'COO-012') { return @('Design obligation', 'Voter-set cardinality must hold during each committed configuration transition.') }
        if ($id -eq 'COO-006') { return @('Indirect', 'COO-004 and COO-005 check commit and visibility. This record requires endpoint-by-endpoint forwarding and error parity.') }
        if ($id -eq 'EDGE-028') { return @('External', 'Calendar and timezone representation require concrete scheduling boundary tests. Cron safety and progress are checked separately.') }
        if ($file -in 'performance', 'scalability') {
            if ($id -in 'SCA-003','SCA-012','SCA-013') { return @('Indirect', 'Uses the same failure and convergence invariants at operational scale. Concrete fault schedules, node sizes and elapsed times are separate criteria.') }
            return @('External', 'Quantitative size, resource or timing threshold requires a measured deployment and workload.')
        }
        if ($project -eq 'sdk/python') {
            return @('External', 'Client API, transport, local state, packaging or encoding behavior requires SDK execution or compatibility evidence.')
        }
        if ($row.pass_criteria -match 'No design check:\s*([^\.]+)') {
            return @('External', "Rubric exclusion: $($Matches[1]).")
        }
        $faultWords = '\b(rac(?:e[sd]?|ing)|concurrent(?:ly)?|interleav\w*|partition(?:ed|s)?|crash(?:es|ed)?|failover|leader change|daemon restart|runtime restart|stale|quorum loss|reorder\w*)\b'
        if ($row.specification -match $faultWords) {
            return @('Design obligation', "The specification names $($Matches[0]); this record has no explicit TLC acceptance input. A protocol check or encoding/timing boundary justification is open.")
        }
        if ($row.functionality -in 'Cluster bootstrap and enrolment', 'Membership and failure detection', 'Consensus and replicated state', 'Machine management', 'Blueprint management', 'App and pod lifecycle', 'Scheduling and placement', 'Rolling updates', 'Machine reconciliation', 'Failure handling and rescheduling', 'Storage and volumes', 'Jobs', 'Crons', 'Events', 'Webhooks', 'Pod autoscaling', 'Machine autoscaling', 'Cells', 'Backup and restore') {
            if ($row.name -match '(?i)round.trip|\blist\b|\bget\b|\blogs?\b.*\b(read|query|size)|\bJSON\b|\bsecret value\b') {
                return @('External', 'API representation, query result or concrete output requires execution evidence.')
            }
            return @('Indirect', "Related to the $($row.functionality.ToLowerInvariant()) protocol. This criterion still needs its own concrete scenario and observations.")
        }
        return @('External', "The $($row.functionality.ToLowerInvariant()) criterion depends on concrete API, host, transport or runtime observations.")
    }

    $beginGenerated = '<!-- Generated by scripts/testing/daemon_design_inventory.ps1. -->'
    $endGenerated = '<!-- End generated inventory. -->'
    function Write-Generated($path, $lines) {
        if ($path -notlike '*/STATUS.md') {
            if (Test-Path $path) {
                $saved = (Get-Content $path -Raw).TrimEnd()
                if (!$saved.StartsWith($beginGenerated) -or !$saved.EndsWith($endGenerated)) {
                    throw "Refusing to overwrite unmanaged evidence: $path"
                }
            }
            $lines = @($beginGenerated, '') + $lines + @('', $endGenerated)
        }
        $actual = ($lines -join "`n") + "`n"
        if ($Verify) {
            if (!(Test-Path $path) -or ((Get-Content $path -Raw).Replace("`r`n", "`n") -ne $actual)) {
                throw "Stale generated evidence: $path"
            }
        } else {
            New-Item -ItemType Directory -Force (Split-Path (Join-Path $root $path)) | Out-Null
            [IO.File]::WriteAllText((Join-Path $root $path), $actual)
        }
    }

    $designFailures = @{
        'CON-006' = 'Two conditional identical writes at one revision both succeed without changing the revision.'
        'REC-024' = 'A surviving acknowledgement applies before the takeover worker sends, violating the required resend.'
        'RES-020' = 'The current last-acknowledged cursor interpretation retains a delivered quiet tail forever, violating its age bound.'
    }
    $cronTraceFile = 'docs/testing/daemon/evidence/fault_tolerance/assets/FT-031/Cron.short-gap-current.cex.json'
    $cronTraceSource = 'docs/testing/daemon/evidence/fault_tolerance/assets/FT-031/source.json'
    $cronFinding = $null
    if ((Test-Path $cronTraceFile) -and (Test-Path $cronTraceSource)) {
        $cronFinding = Get-Content $cronTraceSource -Raw | ConvertFrom-Json
        $digest = (Get-FileHash $cronTraceFile -Algorithm SHA256).Hash
        if ($cronFinding.sha256 -ne $digest -or $cronFinding.commit -notmatch '^[a-f0-9]{40}$' -or
            $cronFinding.property -ne 'FT031_DueOccurrenceEventuallyRecorded' -or
            $cronFinding.jobUrl -notmatch '^https://github\.com/nabedra/container-apps/actions/runs/\d+/job/\d+$') {
            throw 'Invalid Actions trace or source for FT-031.'
        }
        $designFailures['FT-031'] = 'A short gap in leadership lets the current plan record a newer occurrence and skip an older due one.'
    }
    $map = @()
    $explicit = @()
    $allDaemonIds = @()
    $coveredModules = @()
    foreach ($project in 'daemon', 'sdk/python') {
        $scopeRoot = "docs/testing/$project"
        $statusPath = "$scopeRoot/STATUS.md"
        $status = (Get-Content $statusPath -Raw).Replace("`r`n", "`n").TrimEnd("`n")
        # This snapshot must not overwrite subsequent evidence or verdicts.
        $managedStatus = '(?m)^\| [A-Z]+-\d{3} \|[^\r\n]*\| (?:🟠 UNVERIFIED|🔴 FAIL) \| (?:none|\[Design review\]\(evidence/[^)]+\)) \|$'
        $allStatusRows = '(?m)^\| [A-Z]+-\d{3} \|'
        if ([regex]::Matches($status, $managedStatus).Count -ne [regex]::Matches($status, $allStatusRows).Count) {
            throw "Refusing to overwrite $statusPath after a later reviewer recorded evidence or a verdict."
        }
        if ($status -notmatch '(?m)^\| Commit \| (?:none:.*|([a-f0-9]{40}) \(PR2 design evidence\)) \|$') {
            throw "Refusing to overwrite metadata for another review in $statusPath."
        }
        $otherFailures = @([regex]::Matches($status, '(?m)^\| ([A-Z]+-\d{3}) \|[^\r\n]*\| 🔴 FAIL \|') |
            ForEach-Object { $_.Groups[1].Value } | Where-Object { !$designFailures.ContainsKey($_) })
        if ($otherFailures.Count) {
            throw "Refusing to overwrite manually added failures in $($statusPath): $($otherFailures -join ', ')."
        }
        $scope = @('# PR2 rubric design scope', '', 'This inventory classifies design obligations. STATUS records FAIL for decisive current-design counterexamples and UNVERIFIED where mandatory evidence is incomplete.', '', '| Record | Guarantee | Classification | Reason |', '| --- | --- | --- | --- |')
        $failedRows = @()
        $storedCommit = [regex]::Match($status, '(?m)^\| Commit \| ([a-f0-9]{40}) \(PR2 design evidence\) \|$').Groups[1].Value
        $statusCommit = if ($ReviewedCommit) { $ReviewedCommit } elseif ($storedCommit) { $storedCommit } else { '3ba02ae1b2011beba3bfb771720f2ee3ef5dcff1' }
        $status = [regex]::Replace($status, '(?m)^\| Commit \| .* \|$', "| Commit | $statusCommit (PR2 design evidence) |")
        $status = [regex]::Replace($status, '(?m)^\| Branch \| .* \|$', '| Branch | review/system-design-pr2 |')
        $status = [regex]::Replace($status, '(?m)^\| Reviewed at \| .* \|$', '| Reviewed at | 2026-12-06, design review |')
        $counts = @{}
        foreach ($file in Get-ChildItem "$scopeRoot/rubrics" -Filter '*.csv' | Sort-Object Name) {
            foreach ($row in Import-Csv $file.FullName) {
                $id = $row.id
                if ($project -eq 'daemon') { $allDaemonIds += $id }
                $class, $reason = Classify $row $file.BaseName $project
                $waiver = $row.pass_criteria -match 'No design check:\s*([^\.]+)'
                if ($waiver -and $class -eq 'Design obligation') {
                    $class = 'Waived with design gap'
                    $reason += " The rubric expressly waives a formal check: $($Matches[1])."
                }
                if ($id -in 'SEC-001', 'SEC-007', 'SEC-026') { $class = 'External' }
                if ($class -eq 'Design obligation' -and !$partial.ContainsKey($id)) {
                    $class = 'Design check missing'
                }
                if ($partial.ContainsKey($id)) {
                    $reason += " Related checks: $($partial[$id])."
                }
                if ($class -eq 'Design check missing' -and $checks.ContainsKey($id)) {
                    $class = 'Supplemental'
                    $reason += ' A focused candidate model is now present. Its Actions evidence and integration with the original protocol remain separate.'
                }
                $counts[$class]++
                $caseChecks = @()
                $caseWitnesses = @()
                $designLines = @()
                if ($class -eq 'Explicit' -or ($project -eq 'daemon' -and $checks.ContainsKey($id))) {
                    if ($class -eq 'Explicit') { $explicit += $id }
                    $entries = @($checks[$id] | Where-Object { $_ })
                    $goal = $goalById[$id]
                    if (!$entries -and !$goal) { throw "$id has no checked property or witness" }
                    $listedControls = [Collections.Generic.HashSet[string]]::new()
                    foreach ($entry in $entries) {
                        $directory = (Split-Path $entry.path).Replace('\', '/')
                        $matchedMutants = @($mutants["$([IO.Path]::GetFullPath((Join-Path $root $directory)))|$($entry.property)"] | Where-Object { $_ })
                        if (!$matchedMutants.Count) { throw "$id $($entry.property) has no mutant" }
                        if ($class -eq 'Explicit') { $coveredModules += $directory }
                        $moduleName = [IO.Path]::GetFileNameWithoutExtension($entry.path).Split('.')[0]
                        $caseChecks += @{
                            module = $moduleName
                            profile = [IO.Path]::GetFileName($entry.path)
                            property = $entry.property
                            mutants = @($matchedMutants | ForEach-Object { [IO.Path]::GetFileNameWithoutExtension($_) })
                        }
                        $designLines += "- $($entry.property) in [$([IO.Path]::GetFileName($entry.path))](../../$($entry.path.Substring($scopeRoot.Length + 1)))"
                        if ($listedControls.Add($entry.property)) {
                            foreach ($mutant in $matchedMutants) {
                                $designLines += "  - [$([IO.Path]::GetFileName($mutant))](../../$($mutant.Substring($scopeRoot.Length + 1)))"
                            }
                        }
                    }
                    if ($goal) {
                        $paths = @($witnesses[$goal] | Where-Object { $_ })
                        if ($paths.Count -ne 1) { throw "$id must have one witness for $goal" }
                        $path = $paths[0]
                        $witnessDirectory = Split-Path (Split-Path $path)
                        $witnessModel = @(Get-ChildItem $witnessDirectory -Filter '*.cfg' | Where-Object { $_.BaseName -notmatch '\.' })
                        if ($witnessModel.Count -ne 1) { throw "Ambiguous witness model for $id" }
                        $caseWitnesses += @{
                            module = $witnessModel[0].BaseName
                            name = [IO.Path]::GetFileNameWithoutExtension($path)
                            goal = $goal
                        }
                        $coveredModules += (Split-Path (Split-Path $path)).Replace('\', '/')
                        $designLines += "- $goal in [$([IO.Path]::GetFileName($path))](../../$($path.Substring($scopeRoot.Length + 1)))"
                    }
                }
                foreach ($extra in @($extraGoals[$id] | Where-Object { $_ })) {
                    $extraPath = @($witnesses[$extra] | Where-Object { $_ })
                    if ($extraPath.Count -ne 1) { throw "Expected one witness for $id goal $extra" }
                    $extraDirectory = Split-Path (Split-Path $extraPath[0])
                    $extraModel = @(Get-ChildItem $extraDirectory -Filter '*.cfg' | Where-Object BaseName -notmatch '\.')
                    if ($extraModel.Count -ne 1) { throw "Ambiguous module for goal $extra" }
                    $caseWitnesses += @{
                        module = $extraModel[0].BaseName; goal = $extra
                        name = [IO.Path]::GetFileNameWithoutExtension($extraPath[0])
                    }
                    $designLines += "- $extra in [$([IO.Path]::GetFileName($extraPath[0]))](../../$($extraPath[0].Substring($scopeRoot.Length + 1)))"
                }
                if (!$file.BaseName) { throw "Missing rubric directory for $id." }
                $evidencePath = "evidence/$($file.BaseName)/$id.md"
                if ($class -in 'Explicit','Supplemental') {
                    $map += @{
                        id = $id; title = $row.name; class = $class
                        evidence = $evidencePath; checks = $caseChecks; witnesses = $caseWitnesses
                    }
                }
                $idLink = "$id"
                if ($class -ne 'External') {
                    $idLink = "[$id]($evidencePath)"
                    $failure = $designFailures[$id]
                    $verdict = if ($failure) { 'FAIL' } else { 'UNVERIFIED' }
                    $lines = @("# $id $($row.name)", '', "**Status in the original design snapshot** $verdict", '', $reason, '')
                    if ($failure) {
                        $failedRows += [pscustomobject]@{ id = $id; family = $file.Name; functionality = $row.functionality }
                        $lines += @($failure, '')
                    }
                    if ($designLines) {
                        $lines += @('## Design inputs', '', 'Check definitions and mutations are source references. Consult the review for the Actions commit, configuration limits and design failures. Expected failures and witness names declare intended outcomes.', '')
                        $lines += $designLines
                        $lines += ''
                    }
                    $lines += "[Rubric](../../rubrics/$($file.Name))"
                    if ($project -eq 'daemon') {
                        $lines += '[Read the design review](../../DESIGN-REVIEW.md)'
                    } else {
                        $lines += '[Read the daemon design review](../../../../daemon/DESIGN-REVIEW.md)'
                    }
                    if ($class -eq 'Explicit') {
                        $moduleNames = @($entries | Where-Object { $_ } | ForEach-Object { [IO.Path]::GetFileNameWithoutExtension($_.path).Split('.')[0] })
                        if ($goal) {
                            $moduleDirectory = Split-Path (Split-Path $paths[0])
                            $moduleNames += Get-ChildItem $moduleDirectory -Filter '*.cfg' | Where-Object { $_.BaseName -notmatch '\.' } | Select-Object -ExpandProperty BaseName
                        }
                        foreach ($module in ($moduleNames | Sort-Object -Unique)) {
                            $lines += "[Actions results for $module](../../DESIGN-RUN-LATEST.md#$($module.ToLowerInvariant()))"
                        }
                    }
                    if ($class -eq 'Supplemental') {
                        $moduleNames = @($entries | ForEach-Object { [IO.Path]::GetFileNameWithoutExtension($_.path).Split('.')[0] })
                        foreach ($module in ($moduleNames | Sort-Object -Unique)) {
                            $lines += "[Candidate Actions results for $module](../../DESIGN-RUN-LATEST.md#$($module.ToLowerInvariant()))"
                        }
                    }
                    if ($class -in 'Explicit','Supplemental') {
                        $lines += "[Per-record design verdict](../../DESIGN-RESULTS.md#$($id.ToLowerInvariant()))"
                    }
                    if ($id -eq 'CON-006') {
                        $lines += '[Same-revision no-op witness](../../helpers/shared/services/blueprint/witnesses/two_conditional_noops.cfg)'
                    }
                    $trace = @{
                        'CON-006' = 'witness-two_conditional_noops.cex.json'
                        'REC-024' = 'Webhook.resend.cex.json'
                        'RES-020' = 'Webhook.quiet-tail.cex.json'
                    }[$id]
                    if ($trace) {
                        $lines += "[Retained Actions counterexample](assets/$id/$trace)"
                        $jobId = if ($id -eq 'CON-006') { '146155584896' } else { '146155584973' }
                        $lines += "Source commit c590d76806469be418988a37c50a995a3c5fd7b0. [Original Actions job](https://github.com/nabedra/container-apps/actions/runs/47672757853/job/$jobId)"
                    }
                    if ($id -eq 'REC-024' -and (Test-Path "$scopeRoot/evidence/recovery/assets/REC-024/final-source.json")) {
                        $lines += @('[Final current-design counterexample](assets/REC-024/Webhook.final-resend.cex.json)',
                                    '[Final overlap witness under the proposal](assets/REC-024/witness-concurrent_replay.cex.json)',
                                    '[Final Actions source and checksums](assets/REC-024/final-source.json)')
                    }
                    $positiveSource = "$scopeRoot/evidence/correctness/assets/$id/source.json"
                    if ($id -in 'COR-034','COR-097','COR-109' -and (Test-Path $positiveSource)) {
                        $positive = Get-Content $positiveSource -Raw | ConvertFrom-Json
                        $witnessFile = "$scopeRoot/evidence/correctness/assets/$id/$($positive.file)"
                        if ((Get-FileHash $witnessFile -Algorithm SHA256).Hash -ne $positive.sha256) {
                            throw "Witness checksum mismatch for $id."
                        }
                        $lines += @("[Retained final witness](assets/$id/$($positive.file))",
                                    "[Final Actions source and checksum](assets/$id/source.json)")
                    }
                    if ($id -eq 'FT-031' -and $cronFinding) {
                        $lines += @('[Retained Actions counterexample](assets/FT-031/Cron.short-gap-current.cex.json)',
                                    "[Trace source and checksum](assets/FT-031/source.json)",
                                    "Source commit $($cronFinding.commit). [Actions job]($($cronFinding.jobUrl))")
                    }
                    Write-Generated "$scopeRoot/$evidencePath" $lines
                    $pattern = "(?m)^(\| $id \|.*\| )[^|]+( \|)$"
                    if ([regex]::Matches($status, $pattern).Count -ne 1) { throw "Missing or duplicate STATUS row for $id" }
                    $status = [regex]::Replace($status, $pattern, {
                        param($match)
                        $prefix = $match.Groups[1].Value
                        if ($failure) { $prefix = $prefix.Replace('🟠 UNVERIFIED', '🔴 FAIL') }
                        $prefix + "[Design review]($evidencePath)" + $match.Groups[2].Value
                    })
                }
                if ($class -eq 'External') {
                    $ownedLink = [regex]::Escape("[Design review]($evidencePath)")
                    $status = [regex]::Replace($status, "(?m)^(\| $id \|.*\| )$ownedLink( \|)$", {
                        param($match)
                        $match.Groups[1].Value + 'none' + $match.Groups[2].Value
                    })
                }
                $scope += "| $idLink | $($row.name.Replace('|','\|')) | $class | $($reason.Replace('|','\|')) |"
            }
        }
        $expected = if ($project -eq 'daemon') { 384 } else { 62 }
        if (($counts.Values | Measure-Object -Sum).Sum -ne $expected) { throw "$project did not classify $expected records" }
        Write-Generated "$scopeRoot/DESIGN-SCOPE.md" $scope
        if ($failedRows) {
            $count = $failedRows.Count
            $unverified = $expected - $count
            $status = [regex]::Replace($status, "(?m)^\| $expected \| 0 \| \d+ \| \d+ \|$", "| $expected | 0 | $count | $unverified |")
            $status = [regex]::Replace($status, "(?m)^\| \*\*Total\*\* \| \*\*$expected\*\* \| \*\*0\*\* \| \*\*\d+\*\* \| \*\*\d+\*\* \|$", "| **Total** | **$expected** | **0** | **$count** | **$unverified** |")
            foreach ($group in $failedRows | Group-Object functionality) {
                $pattern = "(?m)^\| $([regex]::Escape($group.Name)) \| (\d+) \| 0 \| \d+ \| \d+ \|$"
                $status = [regex]::Replace($status, $pattern, {
                    param($match)
                    $size = [int]$match.Groups[1].Value
                    "| $($group.Name) | $size | 0 | $($group.Count) | $($size - $group.Count) |"
                })
            }
            foreach ($group in $failedRows | Group-Object family) {
                $pattern = "(?m)^(\| \[[^]]+\]\(rubrics/$([regex]::Escape($group.Name))\) \| )(\d+) \| 0 \| \d+ \| \d+ \|$"
                $status = [regex]::Replace($status, $pattern, {
                    param($match)
                    $size = [int]$match.Groups[2].Value
                    "$($match.Groups[1].Value)$size | 0 | $($group.Count) | $($size - $group.Count) |"
                })
            }
        }
        $failedSection = @('## 5. Failed guarantees', '')
        if ($failedRows) {
            $failedSection += @('| Record | Reason |', '| --- | --- |')
            foreach ($failed in $failedRows) {
                $folder = [IO.Path]::GetFileNameWithoutExtension($failed.family)
                $failedSection += "| [$($failed.id)](evidence/$folder/$($failed.id).md) | $($designFailures[$failed.id]) |"
            }
        } else {
            $failedSection += 'No decisive SDK design or implementation failures recorded in this review.'
        }
        $unverified = $expected - $failedRows.Count
        $failedSection += @('', '## 6. Unverified guarantees', '', "$unverified records in section 4 are UNVERIFIED. See the [design scope](DESIGN-SCOPE.md) and each rubric for its missing evidence.", '')
        $status = [regex]::Replace($status, '(?ms)^## 5\. Failed guarantees.*?(?=^## 7\. Acceptance)', {
            ($failedSection -join [char]10) + [char]10
        })
        Write-Generated $statusPath @($status)
        Write-Output ("{0}: {1}" -f $project, (($counts.GetEnumerator() | Sort-Object Name | ForEach-Object { "$($_.Name)=$($_.Value)" }) -join ', '))
    }
    if ($explicit.Count -ne 115 -or @($explicit | Sort-Object -Unique).Count -ne 115) { throw "Expected 115 distinct explicit checks; got $($explicit.Count)" }
    $modules = @($coveredModules | Sort-Object -Unique)
    if ($modules.Count -ne 21) { throw "Expected 21 mapped models; got $($modules.Count)" }
    $unexpected = @($checks.Keys | Where-Object { $_ -notin $allDaemonIds })
    if ($unexpected) { throw "Review unexpected record-tagged properties: $unexpected" }
    if ($MappingOutput) {
        $json = ConvertTo-Json -InputObject @($map | Sort-Object { $_.id }) -Depth 7
        [IO.File]::WriteAllText([IO.Path]::GetFullPath($MappingOutput), $json)
    }
    Write-Output "Validated explicit rubric IDs in $($modules.Count) model directories."
} finally {
    Pop-Location
}
