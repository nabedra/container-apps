[CmdletBinding()]
param([switch]$Verify)

$ErrorActionPreference = 'Stop'
Push-Location (Join-Path $PSScriptRoot '../..')
try {
    $project = 'docs/testing/daemon'
    $source = Import-PowerShellDataFile (Join-Path $PSScriptRoot 'pr1_evidence.psd1')
    $marks = @{ PASS = '🟢 PASS'; FAIL = '🔴 FAIL'; UNVERIFIED = '🟠 UNVERIFIED' }
    $begin = '<!-- Begin PR1 implementation review. -->'
    $end = '<!-- End PR1 implementation review. -->'
    $records = @(foreach ($csv in Get-ChildItem "$project/rubrics" -Filter '*.csv') {
        foreach ($row in Import-Csv $csv.FullName) {
            $row | Add-Member -NotePropertyName rubric -NotePropertyValue $csv.BaseName -PassThru
        }
    })
    $outputs = @{}
    $statusPath = "$project/STATUS.md"
    $status = (Get-Content $statusPath -Raw).Replace([string][char]13,'')
    $lookup = @{}
    foreach ($row in $records) { $lookup[$row.id] = $row }
    $counts = @{}
    $evidencePath = @{}
    foreach ($id in ($source.Records.Keys | Sort-Object)) {
        $decision = $source.Records[$id]
        if (!$lookup.ContainsKey($id) -or !$marks.ContainsKey($decision.Status)) { throw "Invalid record decision $id." }
        $row = $lookup[$id]
        $path = "evidence/$($row.rubric)/$id.md"
        $evidencePath[$id] = $path
        $docPath = "$project/$path"
        $doc = (Get-Content $docPath -Raw).Replace([string][char]13,'')
        $doc = [regex]::Replace($doc, "(?m)^# $id .+$", "# $id $($row.name)")
        $prior = if ($decision.HistoricalStatus) { $decision.HistoricalStatus } else { 'FAIL' }
        $historical = [regex]::new('(?m)^\*\*(?:Full rubric status|Status in the original design snapshot|Status in the PR2 design review)\*\* (PASS|FAIL|UNVERIFIED)$').Replace(
            $doc, "**Status in the PR2 design review** $prior", 1)
        $historical = [regex]::Replace($historical, '(?m)^\[Local three-voter implementation run\]\(assets/RES-020/implementation-run\.txt\)\n?', '')
        $block = @($begin, '', '## PR1 implementation review', '', "**Full rubric status** $($decision.Status)", '')
        foreach ($line in $decision.Evidence) { $block += @($line,'') }
        if ($decision.Missing) { $block += @($decision.Missing,'') }
        $block += $end
        $replacement = ($block -join [char]10)
        $blockPattern = [regex]::Escape($begin) + '(?s:.*?)' + [regex]::Escape($end)
        if ([regex]::Matches($historical,$blockPattern).Count -gt 1) { throw "Duplicate implementation evidence block for $id." }
        if ($historical -match $blockPattern) {
            $outputs[$docPath] = [regex]::Replace($historical,$blockPattern,{ $replacement })
        } else {
            $outputs[$docPath] = $historical.TrimEnd() + [char]10 + [char]10 + $replacement + [char]10
        }
        $managedLinks = [regex]::Escape("[Design review]($path)") + '|' + [regex]::Escape("[PR1 evidence]($path#pr1-implementation-review)")
        $pattern = "(?m)^\| $id \|[^|]*\|[^|]*\|[^|]*\| (?:🟢 PASS|🔴 FAIL|🟠 UNVERIFIED) \| (?:$managedLinks) \|$"
        if ([regex]::Matches($status,$pattern).Count -ne 1) { throw "Expected one status row for $id." }
        $line = "| $id | $($row.type) | $($row.functionality) | $($row.name) | $($marks[$decision.Status]) | [PR1 evidence]($path#pr1-implementation-review) |"
        $status = [regex]::Replace($status,$pattern,{ $line })
    }
    foreach ($match in [regex]::Matches($status,'(?m)^\| ([A-Z]+-\d{3}) \|[^\r\n]*\| (🟢 PASS|🔴 FAIL|🟠 UNVERIFIED) \|')){
        $id = $match.Groups[1].Value
        if ($counts.ContainsKey($id) -or !$lookup.ContainsKey($id)){throw "Unexpected status ID $id."}
        $counts[$id] = ($match.Groups[2].Value -split ' ')[1]
    }
    if ($counts.Count -ne $records.Count){throw 'Status coverage differs from rubric.'}
    function Totals($rows){
        $states = @($rows | ForEach-Object {$counts[$_.id]})
        return @($states.Count, @($states | Where-Object {$_ -eq 'PASS'}).Count, @($states | Where-Object {$_ -eq 'FAIL'}).Count, @($states | Where-Object {$_ -eq 'UNVERIFIED'}).Count)
    }
    $all = Totals $records
    $status = [regex]::Replace($status,'(?m)^\| Commit \| .* \|$',"| Commit | $($source.Commit) (PR1 implementation evidence baseline) |")
    $status = [regex]::Replace($status,'(?m)^\| Branch \| .* \|$',"| Branch | $($source.Branch) |")
    $status = [regex]::Replace($status,'(?m)^\| Reviewed at \| .* \|$','| Reviewed at | 2026-12-06, PR1 implementation review |')
    $status = [regex]::Replace($status,'(?m)^\| 384 \| \d+ \| \d+ \| \d+ \|$',"| $($all -join ' | ') |")
    $boldTotals = @($all | ForEach-Object {"**$_**"}) -join ' | '
    $status = [regex]::Replace($status,'(?m)^\| \*\*Total\*\* \| \*\*384\*\* \| .+$',"| **Total** | $boldTotals |")
    foreach ($group in $records | Group-Object functionality){
        $totals = (Totals $group.Group) -join ' | '
        $pattern = "(?m)^\| $([regex]::Escape($group.Name)) \| \d+ \| \d+ \| \d+ \| \d+ \|$"
        $status = [regex]::Replace($status,$pattern,{ "| $($group.Name) | $totals |" })
    }
    foreach ($group in $records | Group-Object rubric){
        $totals = (Totals $group.Group) -join ' | '
        $pattern = "(?m)^(\| \[[^]]+\]\(rubrics/$([regex]::Escape($group.Name))\.csv\) \| )\d+ \| \d+ \| \d+ \| \d+ \|$"
        $status = [regex]::Replace($status,$pattern,{param($m) $m.Groups[1].Value + "$totals |"})
    }
    $sections = @('## 5. Failed guarantees','')
    $failed = @($records | Where-Object {$counts[$_.id] -eq 'FAIL'})
    if (!$failed){$sections += 'No current failures recorded in this review. [Original design findings](DESIGN-REVIEW.md) remain available for the dated snapshot.'}
    else { foreach ($row in $failed){$sections += "- [$($row.id)](evidence/$($row.rubric)/$($row.id).md)" } }
    $sections += @('','## 6. Unverified guarantees','',"$($all[3]) records remain UNVERIFIED. The PR1 records below have partial evidence.",'')
    foreach ($id in ($source.Records.Keys | Sort-Object)){
        if ($source.Records[$id].Status -ne 'UNVERIFIED'){continue}
        $sections += "- [$id]($($evidencePath[$id])) — $($source.Records[$id].Missing)"
    }
    $sections += ''
    $status = [regex]::Replace($status,'(?ms)^## 5\. Failed guarantees.*?(?=^## 7\. Acceptance)',{($sections -join [char]10) + [char]10})
    $status = $status.Replace('Evidence for a guarantee goes in ' + [char]96 + 'evidence/<rubric>/<ID>.md' + [char]96 + '. None exists yet.','Evidence links in the table identify the review and run for each recorded result.')
    $outputs[$statusPath] = $status
    foreach ($path in $outputs.Keys){
        if ($Verify) {
            if ((Get-Content $path -Raw).Replace([string][char]13,'') -ne $outputs[$path]) {throw "Current evidence output differs: $path."}
        } else {
            [IO.File]::WriteAllText((Resolve-Path $path).Path,$outputs[$path])
        }
    }
    "Daemon full status: $($all[1]) PASS, $($all[2]) FAIL, $($all[3]) UNVERIFIED."
} finally {
    Pop-Location
}
