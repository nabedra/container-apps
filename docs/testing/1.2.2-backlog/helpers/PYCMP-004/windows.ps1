# PYCMP-004, the Windows part: portable CPython 3.11 to 3.14 (the nuget.org `python` packages), nothing installed on the system.
#
#   powershell -File windows.ps1 -Work FOLDER -Kit KITFOLDER -Stage setup|venvs|envs|route|e2e|control|export|clean [-Versions 3.11,3.12] [-Offline] [-Rerun] [-Align]
#
# FOLDER is a new work folder (everything this script makes lives in it; `clean` deletes it). KITFOLDER holds the wheels and the
# scripts copied by `run.sh kit` (default: FOLDER\kit). No installer, no registry, no PATH change, no hosts file, no firewall.
# The API key is read with `wsl cat` into the environment of this process only and never written to a file.
#   setup    downloads the four packages over HTTPS, records sha256 and the Authenticode signature of each executable before
#            anything of them runs, and unpacks each into its own folder
#   venvs    new venv per version for the product wheel (venv-V) and the control wheel (cvenv-V); `pip install --no-index --no-deps`
#   envs     envcheck.py in every venv
#   route    one status() call through the route (relay in WSL + the socket redirect), per version
#   e2e      insuite.py (e2e.py + the sys.modules recorder) in the product venvs, one after the other
#            -Offline: only the checks of e2e.py that need no cluster, then one status() attempt (EXPECTATIONS.txt, W3)
#            -Rerun: write the results to FOLDER\out\rerun (a failed part, run again once)
#            -Align: start a run right after a window in which the Avast Web Shield replaced the certificate has ended (EXPECTATIONS.txt, W5)
#   control  the same command in the control venvs
#   export   copies the results to FOLDER\export with the Windows user name, home and work paths replaced by placeholders
param(
    [Parameter(Mandatory = $true)][string]$Work,
    [string]$Kit = "",
    [Parameter(Mandatory = $true)][ValidateSet('setup', 'venvs', 'envs', 'route', 'e2e', 'control', 'export', 'clean')][string]$Stage,
    [string[]]$Versions = @('3.11', '3.12', '3.13', '3.14'),
    [switch]$Offline,
    [switch]$Rerun,
    [switch]$Align,
    [string]$KeyFileWsl = '/home/dev/nca123/live-nca-bl-pycmp004/api_key',
    [string]$Endpoint = 'https://172.31.246.12:7400',
    [string]$Redirect = '172.31.246.12:7400=127.0.0.1:38412',
    [string]$Image = '172.31.246.29:5000/live/busybox:stable'
)
$ErrorActionPreference = 'Stop'
if ($Kit -eq "") { $Kit = Join-Path $Work 'kit' }
$Out = Join-Path $Work 'out'
New-Item -ItemType Directory -Force $Work, $Out, (Join-Path $Out 'control') | Out-Null
$Packages = @{ '3.11' = '3.11.9'; '3.12' = '3.12.10'; '3.13' = '3.13.17'; '3.14' = '3.14.11' }
$Utf8 = New-Object System.Text.UTF8Encoding($false)

function Write-Log([string]$Path, [string]$Text) { [System.IO.File]::AppendAllText($Path, $Text + "`n", $Utf8) }
function Tools([string]$v) { Join-Path (Join-Path $Work "py-$($Packages[$v])") 'tools' }
function VenvPython([string]$dir) { Join-Path (Join-Path (Join-Path $Work $dir) 'Scripts') 'python.exe' }

# Runs a program with raw stdout and stderr captured into $Log; returns the exit code. Times out after $Seconds.
function Invoke-Captured([string]$Exe, [string[]]$Arguments, [string]$Log, [int]$Seconds = 600, [string]$Dir = $Work) {
    $stdout = "$Log.stdout.tmp"; $stderr = "$Log.stderr.tmp"
    $quoted = $Arguments | ForEach-Object { if ($_ -match "\s") { "`"$_`"" } else { $_ } }
    $p = Start-Process -FilePath $Exe -ArgumentList $quoted -WorkingDirectory $Dir -NoNewWindow -PassThru `
        -RedirectStandardOutput $stdout -RedirectStandardError $stderr
    $null = $p.Handle  # keeps the process handle, so that ExitCode is available (Windows PowerShell 5.1)
    if (-not $p.WaitForExit($Seconds * 1000)) { $p.Kill(); Write-Log $Log "TIMEOUT after $Seconds s" }
    $p.WaitForExit()
    $code = $p.ExitCode
    foreach ($f in $stdout, $stderr) {
        if (Test-Path $f) { [System.IO.File]::AppendAllText($Log, ([System.IO.File]::ReadAllText($f) -replace "`r`n", "`n"), $Utf8); Remove-Item $f }
    }
    return $code
}

function Get-RelayIssuer {
    $git = (Get-Command git).Source
    $ssl = Join-Path (Split-Path (Split-Path $git)) 'ucrt64\bin\openssl.exe'
    $port = $Redirect.Split('=')[1].Split(':')[1]
    $saved = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
    $text = ("" | & $ssl s_client -connect "127.0.0.1:$port" 2>&1 | Out-String)
    $ErrorActionPreference = $saved
    $line = ($text -split "`n" | Where-Object { $_ -match '^issuer=' } | Select-Object -First 1)
    if ($line) { return $line.Trim() } else { return 'no certificate' }
}

function Set-RunEnvironment {
    $key = ((& wsl.exe -d Ubuntu -- cat $KeyFileWsl) | Out-String).Trim()
    if ($key.Length -lt 40) { throw "the key could not be read" }
    $env:NCA_API_KEY = $key
    $env:NCA_ENDPOINT = $Endpoint
    $env:NCA_FIXTURE_IMAGE = $Image
    $env:PYCMP4_REDIRECT = $Redirect
    $env:PYCMP5_EXPECTED = Join-Path $Kit 'expected.txt'
    $scratch = Join-Path $Work 'e2e-scratch'
    New-Item -ItemType Directory -Force $scratch, (Join-Path $Work 'neutral') | Out-Null
    $env:PYCMP5_WORK = $scratch
    $env:PYCMP4_MASK = "$Work=<WORK>;$env:USERPROFILE=<WINHOME>;$env:USERNAME=<USER>"
    # openssl for e2e.py's E33 (it runs `openssl` from PATH): the one that ships with the Git installation, appended last.
    $git = (Get-Command git -ErrorAction SilentlyContinue).Source
    if ($git) {
        $ssl = Join-Path (Split-Path (Split-Path $git)) 'ucrt64\bin'
        if (Test-Path (Join-Path $ssl 'openssl.exe')) { $env:PATH = "$env:PATH;$ssl" }
    }
}
function Clear-RunEnvironment {
    foreach ($n in 'NCA_API_KEY', 'NCA_ENDPOINT', 'NCA_FIXTURE_IMAGE', 'PYCMP4_REDIRECT', 'PYCMP5_EXPECTED', 'PYCMP5_WORK', 'PYCMP4_MASK') {
        Remove-Item "Env:$n" -ErrorAction SilentlyContinue
    }
}

switch ($Stage) {
    'setup' {
        $log = Join-Path $Out 'windows-python-packages.txt'
        $dl = Join-Path $Work 'dl'; New-Item -ItemType Directory -Force $dl | Out-Null
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        foreach ($v in $Versions) {
            $pv = $Packages[$v]
            $file = Join-Path $dl "python.$pv.nupkg"
            Invoke-WebRequest -Uri "https://api.nuget.org/v3-flatcontainer/python/$pv/python.$pv.nupkg" -OutFile $file -UseBasicParsing
            $hash = (Get-FileHash $file -Algorithm SHA256).Hash.ToLower()
            Write-Log $log "python $pv  nupkg $((Get-Item $file).Length) bytes  sha256 $hash  from https://api.nuget.org/v3-flatcontainer/python/$pv/python.$pv.nupkg"
            $dest = Join-Path $Work "py-$pv"
            [System.IO.Compression.ZipFile]::ExtractToDirectory($file, $dest)
            $tools = Join-Path $dest 'tools'
            $groups = @{}
            $unsigned = @()
            foreach ($f in Get-ChildItem $tools -Recurse -Include *.exe, *.dll, *.pyd) {
                $s = Get-AuthenticodeSignature $f.FullName
                $who = if ($s.SignerCertificate) { ($s.SignerCertificate.Subject -split ',')[0] } else { '-' }
                $groups["$($s.Status) $who"] = 1 + [int]$groups["$($s.Status) $who"]
                if ($s.Status -ne 'Valid') { $unsigned += $f.FullName.Substring($tools.Length + 1) }
                if ($f.Name -in 'python.exe', 'pythonw.exe', "python$($v.Replace('.', '')).dll") {
                    Write-Log $log ("   {0}  sha256 {1}  Authenticode {2}  signer {3}" -f $f.Name, (Get-FileHash $f.FullName -Algorithm SHA256).Hash.ToLower(), $s.Status, $s.SignerCertificate.Subject)
                    if ($s.Status -ne 'Valid' -or $s.SignerCertificate.Subject -notlike '*Python Software Foundation*') { throw "$($f.Name) of $pv is not signed by the Python Software Foundation" }
                }
            }
            foreach ($g in $groups.Keys | Sort-Object) { Write-Log $log "   $($groups[$g]) files: $g" }
            Write-Log $log "   not signed (not run unless Python loads them): $($unsigned -join ', ')"
        }
    }
    'venvs' {
        foreach ($v in $Versions) {
            foreach ($kind in 'product', 'control') {
                $dir = if ($kind -eq 'control') { "cvenv-$v" } else { "venv-$v" }
                $dest = if ($kind -eq 'control') { Join-Path $Out 'control' } else { $Out }
                $wheel = if ($kind -eq 'control') { (Get-ChildItem (Join-Path $Kit 'control') -Filter *.whl)[0].FullName } else { (Get-ChildItem $Kit -Filter *.whl)[0].FullName }
                $info = Join-Path $dest "python-windows-$v.txt"
                if (Test-Path (Join-Path $Work $dir)) { Remove-Item -Recurse -Force (Join-Path $Work $dir) }
                $python = Join-Path (Tools $v) 'python.exe'
                $code = Invoke-Captured $python @('-I', '-m', 'venv', (Join-Path $Work $dir)) (Join-Path $dest "venv-create-windows-$v.log")
                if ($code -ne 0) { Write-Host "venv $dir failed ($code)"; continue }
                $vp = VenvPython $dir
                [void](Invoke-Captured $vp @('-I', '-c', 'import ssl,sys;print(sys.version.split()[0], ssl.OPENSSL_VERSION, sys.executable)') $info)
                [void](Invoke-Captured $vp @('-I', '-m', 'pip', '--version') $info)
                $log = Join-Path $dest "pip-install-windows-$v.log"
                Write-Log $log "`$ python -I -m pip install --no-index --no-deps --disable-pip-version-check $(Split-Path $wheel -Leaf)   (windows $v, $kind wheel)"
                $code = Invoke-Captured $vp @('-I', '-m', 'pip', 'install', '--no-index', '--no-deps', '--disable-pip-version-check', $wheel) $log
                Write-Log $log "pip exit code $code"
                Write-Host "$kind $v : pip exit code $code"
            }
        }
    }
    'envs' {
        foreach ($v in $Versions) {
            foreach ($kind in 'product', 'control') {
                $dir = if ($kind -eq 'control') { "cvenv-$v" } else { "venv-$v" }
                $dest = if ($kind -eq 'control') { Join-Path $Out 'control' } else { $Out }
                $wheel = if ($kind -eq 'control') { (Get-ChildItem (Join-Path $Kit 'control') -Filter *.whl)[0].FullName } else { (Get-ChildItem $Kit -Filter *.whl)[0].FullName }
                $log = Join-Path $dest "envcheck-run-windows-$v.log"
                $code = Invoke-Captured (VenvPython $dir) @('-I', '-B', '-X', 'utf8', (Join-Path $Kit 'envcheck.py'), '--wheel', $wheel, '--out', (Join-Path $dest "env-windows-$v.json"), '--text', (Join-Path $dest "envtext-windows-$v.txt")) $log
                Write-Host "$kind $v : envcheck exit $code"
            }
        }
    }
    'route' {
        try {
            Set-RunEnvironment
            foreach ($v in $Versions) {
                $log = Join-Path $Out "route-windows-$v.log"
                if (Test-Path $log) { Remove-Item $log }
                $code = Invoke-Captured (VenvPython "venv-$v") @('-I', '-B', '-X', 'utf8', (Join-Path $Kit 'route.py')) $log 120
                Write-Host "route $v exit $code : $((Get-Content $log -Raw).Trim())"
            }
        } finally { Clear-RunEnvironment }
    }
    { $_ -in 'e2e', 'control' } {
        try {
            Set-RunEnvironment
            $control = ($Stage -eq 'control')
            foreach ($v in $Versions) {
                $dir = if ($control) { "cvenv-$v" } else { "venv-$v" }
                $dest = if ($control) { Join-Path $Out 'control' } elseif ($Rerun) { Join-Path $Out 'rerun' } else { $Out }
                New-Item -ItemType Directory -Force $dest | Out-Null
                $log = Join-Path $dest "e2e-windows-$v.log.raw"
                if (Test-Path $log) { Remove-Item $log }
                if (-not $control -and -not $Offline) {
                    # Pre-flight (EXPECTATIONS.txt, W4): who answers a TLS connection to the relay now? Needs the cluster's CA; waits up to 10 minutes.
                    # With -Align (W5) it samples every 3 s and starts right after a window of interception has ended (or after 8 minutes of none).
                    $pre = Join-Path $dest "preflight-windows-$v.txt"
                    $clean = $false; $sawBlock = $false; $deadline = (Get-Date).AddMinutes(10); $last = ''
                    while (-not $clean -and (Get-Date) -lt $deadline) {
                        $issuer = Get-RelayIssuer
                        $now = $issuer -match 'nca cluster CA'
                        $state = if ($now) { 'cluster CA' } else { $issuer }
                        if ($state -ne $last) { Write-Log $pre "$(Get-Date -Format s) $state"; $last = $state }
                        if (-not $Align) { $clean = $now; if (-not $clean) { Start-Sleep 20 } }
                        else {
                            if (-not $now) { $sawBlock = $true }
                            elseif ($sawBlock -or (Get-Date) -gt $deadline.AddMinutes(-2)) { $clean = $true }
                            if (-not $clean) { Start-Sleep 3 }
                        }
                    }
                    Write-Log $pre "$(Get-Date -Format s) start: clean=$clean saw interception window=$sawBlock"
                    if (-not $clean) { Write-Host "$Stage $v SKIPPED: the certificate seen at the relay is not the cluster's"; continue }
                }
                Write-Host "$Stage $v start $(Get-Date -Format s)"
                $runArgs = @('-I', '-B', '-X', 'utf8', (Join-Path $Kit 'insuite.py'), '--e2e', (Join-Path $Kit 'e2e.py'),
                    '--out', (Join-Path $dest "e2e-windows-$v.json"), '--modules', (Join-Path $dest "modules-windows-$v.json"),
                    '--log', (Join-Path $dest "e2e-windows-$v.log"), '--label', "windows-$v", '--redirect', $Redirect)
                if ($Offline -and -not $control) { $runArgs += @('--only', 'E00,E01,E02,E03') }
                $code = Invoke-Captured (VenvPython $dir) $runArgs $log 1500 (Join-Path $Work 'neutral')
                Write-Host "$Stage $v exit $code  $(Get-Date -Format s)"
                Get-Content (Join-Path $dest "e2e-windows-$v.log") | Select-String -Pattern '^(CHECK .* FAIL|COVERAGE|SUMMARY|RECORDER|STATIC|CLASSIFIER)' | ForEach-Object { $_.Line.Substring(0, [Math]::Min(300, $_.Line.Length)) }
            }
        } finally { Clear-RunEnvironment }
    }
    'export' {
        $export = Join-Path $Work 'export'
        if (Test-Path $export) { Remove-Item -Recurse -Force $export }
        New-Item -ItemType Directory -Force $export, (Join-Path $export 'control') | Out-Null
        $pairs = @(@($Work, '<WORK>'), @($env:USERPROFILE, '<WINHOME>'), @($env:USERNAME, '<USER>'))
        foreach ($file in Get-ChildItem $Out -Recurse -File) {
            if ($file.Name -like '*.tmp') { continue }
            $rel = $file.FullName.Substring($Out.Length + 1)
            $target = Join-Path $export $rel
            New-Item -ItemType Directory -Force (Split-Path $target) | Out-Null
            $text = [System.IO.File]::ReadAllText($file.FullName) -replace "`r`n", "`n"
            foreach ($p in $pairs) {
                $slash = $p[0].Replace('\', '/')
                foreach ($form in @($p[0], $slash, $p[0].Replace('\', '\\'), $slash.Replace(' ', '%20'), $p[0].Replace(' ', '%20'))) {
                    $text = [regex]::Replace($text, [regex]::Escape($form), $p[1].Replace('$', '$$'), [System.Text.RegularExpressions.RegexOptions]::IgnoreCase)
                }
            }
            [System.IO.File]::WriteAllText($target, $text, $Utf8)
        }
        Write-Host "exported $((Get-ChildItem $export -Recurse -File | Measure-Object).Count) files"
    }
    'clean' {
        if (Test-Path $Work) { Remove-Item -Recurse -Force $Work }
        Write-Host "work folder exists: $(Test-Path $Work)"
    }
}
