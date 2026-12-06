[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$ArtifactDirectory,
    [Parameter(Mandatory)][string]$Commit,
    [Parameter(Mandatory)][string]$RunUrl,
    [string]$RunMetadata,
    [string]$JobLogSummaryDirectory,
    [string]$RecordMapping,
    [string]$RecordOutputPath,
    [Parameter(Mandatory)][string]$OutputPath
)

$ErrorActionPreference = 'Stop'
if ($Commit -notmatch '^[0-9a-f]{40}$') { throw 'Supply the full model commit SHA.' }
$directory = (Resolve-Path $ArtifactDirectory).Path
$jobs = @{}
$workflowStatus = 'Workflow outcome not supplied'
if ($RunMetadata) {
    $metadata = Get-Content -LiteralPath $RunMetadata -Raw | ConvertFrom-Json
    if ($metadata.headSha -ne $Commit -or $metadata.url -ne $RunUrl) { throw 'Run metadata SHA or URL mismatch.' }
    $workflowStatus = "Workflow $($metadata.status): $($metadata.conclusion)"
    foreach ($job in $metadata.jobs) {
        if ($job.name -match '^spec (.+)/([^/]+)$') { $jobs[$Matches[2]] = $job }
    }
}

$available = @{}
foreach ($file in Get-ChildItem -LiteralPath $directory -Recurse -Filter 'summary.json' | Sort-Object FullName) {
    $part = ([IO.Path]::GetRelativePath($directory, $file.FullName) -split '[/\\]')
    if ($part.Count -ne 4) { throw "Expected <family>/<protocol>/<model>/summary.json: $($file.FullName)" }
    $module = $part[2]
    $report = Get-Content -LiteralPath $file.FullName -Raw | ConvertFrom-Json
    if (($report.tla.spec -split '/')[-1] -notin $module, "MC$module") { throw "Summary model mismatch: $module" }
    if ($available.ContainsKey($module)) { throw "Duplicate report for $module" }
    $available[$module] = @{ report = $report; artifact = "daemon-tla-$($part[0])-$($part[1])-$module" }
}

if ($JobLogSummaryDirectory) {
    foreach ($file in Get-ChildItem -LiteralPath $JobLogSummaryDirectory -Filter '*.json') {
        $module = $file.BaseName
        if ($available.ContainsKey($module)) { continue }
        $log = Get-Content -LiteralPath $file.FullName -Raw | ConvertFrom-Json
        if ($log.commit -ne $Commit -or $log.jobUrl -ne $jobs[$module].url) { throw "Job log source mismatch: $module" }
        if (($log.summary.tla.spec -split '/')[-1] -ne $module) { throw "Job log module mismatch: $module" }
        $available[$module] = @{ report = $log.summary; artifact = 'Exact job log summary'; jobLog = $true }
    }
}
# Read expected inputs from the reviewed commit, not the current checkout.
Push-Location (Join-Path $PSScriptRoot '../..')
try {
    $gitFiles = @(git ls-tree -r --name-only $Commit docs/testing/daemon/helpers/shared)
    if ($LASTEXITCODE -ne 0) { throw "Could not read the reviewed tree at $Commit" }
} finally {
    Pop-Location
}
$expected = @($gitFiles | ForEach-Object {
    if ($_ -match '^docs/testing/daemon/helpers/shared/[^/]+/[^/]+/([^/.]+)\.cfg$') {
        $module = $Matches[1]
        if (($_ -replace '\.cfg$', '.tla') -in $gitFiles) { $module }
    }
} | Sort-Object -Unique)
$missing = @($expected | Where-Object { !$available.ContainsKey($_) })
$extra = @($available.Keys | Where-Object { $_ -notin $expected })
if (!$expected.Count -or $extra) { throw "Unexpected source-module inventory; independent summaries: $extra" }

function Value($number) {
    if ($null -eq $number) { return '—' }
    return $number
}

function Cell([string]$text) {
    return ($text -replace '[\r\n]+', ' ').Replace('|', '\|')
}

$lines = @(
    '# PR2 Actions design evidence', '',
    "Run for commit $Commit. $workflowStatus. [GitHub Actions]($RunUrl)", '',
    "Retrieved $($available.Count) of $($expected.Count) module summaries from artifacts or exact job logs. Absent summaries have no result here. The runner's verdict applies to the settings listed in the module artifact, including each configured fault budget and INIT or SPECIFICATION.",
    '', '| Module | Runner verdict | Executed | Failed | Actions job | Artifact name |',
    '| --- | --- | ---: | ---: | --- | --- |'
)
foreach ($module in $expected) {
    $item = $available[$module]
    $job = $jobs[$module]
    $jobLink = if ($job.url) { "[$($job.status) $($job.conclusion)]($($job.url))" } else { "[Workflow]($RunUrl)" }
    if (!$item) {
        $lines += "| $module | Summary unavailable | — | — | $jobLink | — |"
        continue
    }
    $report = $item.report
    $lines += "| [$module](#$($module.ToLowerInvariant())) | $($report.verdict) | $($report.executed) | $($report.failed) | $jobLink | $($item.artifact) |"
}

foreach ($module in $expected | Where-Object { $available.ContainsKey($_) }) {
    $report = $available[$module].report
    $job = $jobs[$module]
    $lines += @('', "## $module", '', "Runner budget $($report.tla.budget_s) seconds per profile. Mode $($report.tla.mode).", '')
    if ($job.url) { $lines += @("[Exact job]($($job.url))", '') }
    $lines += @('| Profile | Result | Distinct states | Depth | Queue remaining | Seconds | Detail |',
                 '| --- | --- | ---: | ---: | ---: | ---: | --- |')
    foreach ($run in $report.tla.runs) {
        $lines += "| $($run.cfg) | $($run.verdict) | $(Value $run.distinct_states) | $(Value $run.depth) | $(Value $run.states_left) | $(Value $run.duration_s) | $(Cell $run.detail) |"
    }
    if ($report.tla.mutants.Count) {
        $lines += @('', '| Mutant | Expected | Observed | Control | Counts | Trace states | Detail |',
                     '| --- | --- | --- | --- | --- | ---: | --- |')
        foreach ($mutant in $report.tla.mutants) {
            $lines += "| $($mutant.name) | $($mutant.expect) | $($mutant.observed) | $($mutant.control) | $($mutant.ok) | $(Value $mutant.cex_length) | $(Cell $mutant.detail) |"
        }
    }
    if ($report.tla.witnesses.Count) {
        $lines += @('', '| Witness | Goal | Observed | Verdict | Trace states | Trace file |',
                     '| --- | --- | --- | --- | ---: | --- |')
        foreach ($witness in $report.tla.witnesses) {
            $lines += "| $($witness.name) | $($witness.goal) | $($witness.observed) | $($witness.verdict) | $(Value $witness.trace_length) | $($witness.trace) |"
        }
    }
    if ($report.tla.uncovered.Count) {
        $lines += @('', "Uncovered baseline actions: $($report.tla.uncovered -join ', ').")
    }
    if ($report.tla.unmutated.Count) {
        $lines += @('', "Properties with a declared mutation exemption: $($report.tla.unmutated -join ', ').")
    }
    foreach ($skipped in $report.not_run) {
        $lines += @('', "- $($skipped.id). $($skipped.reason)")
    }
    $lines += @('', '<details>', '<summary>Baseline and witness settings</summary>', '')
    if ($available[$module].jobLog) {
        $lines += 'The exact job log supplies compact settings. Detailed definitions remain in the artifact.', ''
        foreach ($setting in $report.tla.settings) { $lines += "- $(Cell $setting)" }
    }
    foreach ($setting in @($report.settings) | Where-Object { $_.cfg -and !$_.expect }) {
        $configuration = @($setting.specification) + @($setting.constants | Where-Object { $_ -notmatch '^(\w+) = \1$' })
        foreach ($key in 'constraints','action_constraints','view','symmetry','overrides') {
            if ($setting.$key.Count) { $configuration += "$key=$($setting.$key -join ', ')" }
        }
        $configuration = @($configuration | Where-Object { $_ })
        if ($configuration.Count) { $lines += "- $($setting.cfg). $(Cell ($configuration -join '; '))" }
        if ($setting.definitions) { foreach ($definition in $setting.definitions.PSObject.Properties) { $lines += "  - $($definition.Name). $(Cell ($definition.Value -join ' '))" } }
    }
    $lines += @('', '</details>')
}
foreach ($module in $missing) {
    $job = $jobs[$module]
    $link = if ($job.url) { $job.url } else { $RunUrl }
    $lines += @('', "## $module", '', "Summary unavailable. [Actions]($link)")
}
[IO.File]::WriteAllLines([IO.Path]::GetFullPath($OutputPath), [string[]]$lines)
if ($missing.Count) { Write-Output "Rendered $($available.Count) module summaries. Missing: $($missing -join ', ')." } else { Write-Output "Rendered all $($available.Count) module summaries." }

if ($RecordMapping -or $RecordOutputPath) {
    if (!$RecordMapping -or !$RecordOutputPath) { throw 'Supply both -RecordMapping and -RecordOutputPath.' }
    $criteria = Import-PowerShellDataFile (Join-Path $PSScriptRoot 'daemon_design_criteria.psd1')
    $records = @(Get-Content -LiteralPath $RecordMapping -Raw | ConvertFrom-Json)
    if (@($records.id | Sort-Object -Unique).Count -ne 119) { throw 'Expected 119 unique design decisions.' }
    $recordIds = @($records.id)
    $assessedIds = @($criteria.Fit.Keys) + @($criteria.Gap.Keys)
    if (@($assessedIds | Sort-Object -Unique).Count -ne $assessedIds.Count) { throw 'Conflicting judgments in Fit and Gap.' }
    $unassessed = @($recordIds | Where-Object { $_ -notin $assessedIds })
    $extraneous = @($assessedIds | Where-Object { $_ -notin $recordIds })
    if ($unassessed -or $extraneous) { throw "Design judgment mismatch. Missing $unassessed. Extra $extraneous." }

    Push-Location (Join-Path $PSScriptRoot '../..')
    try {
        $changed = @(git diff --name-only $Commit -- docs/testing/daemon/helpers/shared)
        if ($LASTEXITCODE -ne 0) { throw "Could not compare source against $Commit." }
        $changed += @(git ls-files --others --exclude-standard -- docs/testing/daemon/helpers/shared)
    } finally {
        Pop-Location
    }

    function BaselineOutcome($inputCheck) {
        $report = $available[$inputCheck.module].report
        $result = @($report.tla.runs | Where-Object cfg -eq $inputCheck.profile | Select-Object -First 1)
        if (!$result) { return @{ ok = $false; evidence = "$($inputCheck.profile) [$($inputCheck.property)] has no result" } }
        $run = $result[0]
        $ok = $run.verdict -eq 'pass' -and $null -ne $run.states_left -and $run.states_left -eq 0
        $description = "$($inputCheck.profile) [$($inputCheck.property)] $($run.verdict), $(Value $run.states_left) left"
        if ($run.detail) { $description += " ($($run.detail))" }
        return @{ ok = $ok; evidence = $description; detail = $run.detail; verdict = $run.verdict }
    }

    function MutationOutcome($inputCheck, $mutantName) {
        $report = $available[$inputCheck.module].report
        $result = @($report.tla.mutants | Where-Object name -eq $mutantName | Select-Object -First 1)
        if (!$result) { return @{ ok = $false; evidence = "$mutantName missing" } }
        $mutant = $result[0]
        $ok = $mutant.ok -eq $true -and $mutant.observed -eq $inputCheck.property -and $mutant.expect -eq $inputCheck.property -and $mutant.control
        $description = if ($ok) {
            "$mutantName caught by $($mutant.observed) ($($mutant.cex_length) states), control $($mutant.control) passed"
        } else {
            $observed = if ($mutant.observed) { $mutant.observed } else { 'no counted violation' }
            "$mutantName expected $($inputCheck.property), observed $observed, control $($mutant.control). $($mutant.detail)".TrimEnd()
        }
        return @{ ok = $ok; evidence = $description }
    }

    function WitnessOutcome($inputWitness, [bool]$needsNegative) {
        $report = $available[$inputWitness.module].report
        $result = @($report.tla.witnesses | Where-Object name -eq $inputWitness.name | Select-Object -First 1)
        if (!$result) { return @{ ok = $false; evidence = "$($inputWitness.name) [$($inputWitness.goal)] missing" } }
        $witness = $result[0]
        $ok = $witness.verdict -eq 'pass' -and $witness.goal -eq $inputWitness.goal -and $witness.observed -eq "Not$($inputWitness.goal)" -and $witness.trace_length -gt 0
        $description = "$($witness.name) [$($witness.goal)] $($witness.verdict), $(Value $witness.trace_length) states"
        if ($needsNegative) {
            $negative = $witness.negative_control
            $blocked = $negative.verdict -eq 'pass' -and $null -ne $negative.states_left -and $negative.states_left -eq 0
            $ok = $ok -and $blocked
            $description += if ($negative) { ", $($negative.mutant) blocked-goal control $($negative.verdict), $(Value $negative.states_left) left" } else { ', matched blocked-goal control missing' }
        }
        return @{ ok = $ok; evidence = $description }
    }

    $title = @(
        '# Per-record design verdicts', '',
        '**Design not accepted. Implementation approval is pending.**', '',
        "TLC settings and results in this report come from commit $Commit. [Exact Actions workflow]($RunUrl)", '',
        'The current-design column applies only to the formal clause. PASS requires an audited match to the criterion, exhaustion, the named negative controls, and requested witnesses. UNVERIFIED identifies a semantic gap, unavailable or stale evidence, or a failed check whose trace does not establish a current-design violation. The proposed column concerns only the stated bounded candidate profile. Full rubric statuses include all mandatory simulator, live and performance evidence. [Full statuses](STATUS.md)', '',
        '| Record | Current design | Proposed design | Baseline and witness results | Mutants and matched controls | Scope decision |',
        '| --- | --- | --- | --- | --- | --- |'
    )
    $counts = @{ PASS = 0; FAIL = 0; UNVERIFIED = 0 }
    $byClass = @{
        Explicit = @{ PASS = 0; FAIL = 0; UNVERIFIED = 0; proposalPass = 0; proposalUnverified = 0 }
        Supplemental = @{ PASS = 0; FAIL = 0; UNVERIFIED = 0; proposalPass = 0; proposalUnverified = 0 }
    }
    $body = foreach ($record in $records) {
        $id = $record.id
        $fit = $criteria.Fit[$id]
        $gap = $criteria.Gap[$id]
        $models = @($record.checks.module) + @($record.witnesses.module) | Where-Object { $_ } | Sort-Object -Unique
        # Map profiles to their actual source directories, including new profiles
        # that are visible in the checkout but absent from the pinned run.
        $outOfDate = @($models | Where-Object {
            $module = $_
            $moduleFile = $gitFiles | Where-Object { $_ -match "/$([regex]::Escape($module))\.tla$" } | Select-Object -First 1
            if (!$moduleFile) { $true } else {
                $folder = (Split-Path $moduleFile -Parent).Replace('\','/')
                @($changed | Where-Object { $_.StartsWith("$folder/") -and $_ -match '\.(tla|cfg)$' }).Count -gt 0
            }
        }).Count -gt 0
        $proposedProfiles = @($criteria.Proposals[$id] | Where-Object { $_ })
        if ($record.class -eq 'Supplemental') { $proposedProfiles = @($record.checks.profile) }
        $baselineResults = @($record.checks | ForEach-Object { BaselineOutcome $_ })
        $proposalResults = @($record.checks | Where-Object { $_.profile -in $proposedProfiles } | ForEach-Object { BaselineOutcome $_ })
        $witnessResults = @($record.witnesses | ForEach-Object { WitnessOutcome $_ ($id -eq 'COR-034') })
        $mutationResults = @($record.checks | Group-Object module,property | ForEach-Object {
            $check = $_.Group[0]
            foreach ($mutant in $check.mutants) { MutationOutcome $check $mutant }
        })
        $bad = @((@($baselineResults) + @($mutationResults) + @($witnessResults)) | Where-Object { !$_.ok })
        $current = 'UNVERIFIED'
        $decision = if ($gap) { $gap } else { $fit }
        if ($outOfDate) { $decision += ' The available run uses earlier model inputs.' }
        if ($id -in $criteria.HistoricalFailures) {
            $current = 'FAIL'
            $decision += ' See the retained original Actions trace in the evidence record.'
        } elseif ($id -eq 'FT-031' -and @($baselineResults | Where-Object { $_.verdict -in 'fail','temporal' -and $_.evidence -match '^Cron.short-gap-current\.cfg' -and $_.detail -match 'FT031_DueOccurrenceEventuallyRecorded' }).Count) {
            $current = 'FAIL'
        } elseif ($record.class -eq 'Explicit' -and $fit -and !$bad.Count -and !$outOfDate) {
            $current = 'PASS'
        }
        $proposed = '—'
        if ($proposedProfiles.Count) {
            $proposed = 'UNVERIFIED'
            $remaining = @((@($proposalResults) + @($mutationResults) + @($witnessResults)) | Where-Object { !$_.ok })
            if (!$outOfDate -and $proposalResults.Count -and !$remaining.Count) {
                $proposed = 'PASS (bounded profile)'
            }
        }
        $counts[$current]++
        $group = $byClass[$record.class]
        $group[$current]++
        if ($proposed -eq 'PASS (bounded profile)') { $group.proposalPass++ }
        if ($proposed -eq 'UNVERIFIED') { $group.proposalUnverified++ }
        $summary = (@($baselineResults.evidence) + @($witnessResults.evidence) | Where-Object { $_ }) -join '<br>'
        $mutations = @($mutationResults.evidence) -join '<br>'
        $jobLinks = @($models | ForEach-Object {
            if ($jobs[$_].url) { "[$_]($($jobs[$_].url))" } else { "[$_]($RunUrl)" }
        }) -join ', '
        "| <a id=""$($id.ToLowerInvariant())""></a>[$id]($($record.evidence)) | $current | $proposed | $(Cell $summary)<br>$jobLinks | $(Cell $mutations) | $(Cell $decision) |"
    }
    $totals = "$($counts.PASS) PASS, $($counts.FAIL) FAIL and $($counts.UNVERIFIED) UNVERIFIED design clauses or supplemental obligations."
    $classSummary = @(
        '| Scope | Current PASS | Current FAIL | Current UNVERIFIED | Proposed bounded PASS | Proposed UNVERIFIED |',
        '| --- | ---: | ---: | ---: | ---: | ---: |'
    )
    foreach ($class in 'Explicit','Supplemental') {
        $group = $byClass[$class]
        $classSummary += "| $class | $($group.PASS) | $($group.FAIL) | $($group.UNVERIFIED) | $($group.proposalPass) | $($group.proposalUnverified) |"
    }
    [IO.File]::WriteAllLines([IO.Path]::GetFullPath($RecordOutputPath), [string[]](@($title[0..7]) + @($totals,'') + $classSummary + @('') + @($title[8..($title.Count-1)]) + $body))
}
