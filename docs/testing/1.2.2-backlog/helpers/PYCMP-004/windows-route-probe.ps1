# PYCMP-004: who answers a TLS connection made by a Windows process on this laptop?
#
#   powershell -File windows-route-probe.ps1 -Work FOLDER [-RelayPort 38412]
#
# Uses the openssl.exe of the Git installation (appended nowhere, called by path). Three questions, one line of answer each:
#   1. a TLS client on Windows connects to the relay in WSL (127.0.0.1:RelayPort -> a controller): which certificate does it get?
#   2. the same against a TLS server that runs on Windows itself (`openssl s_server` on 127.0.0.1, a throw-away certificate)?
#   3. which program listens on the relay port on the Windows side?
# Changes nothing on the system; the throw-away certificate and the server live in FOLDER\probe and are removed at the end.
param([Parameter(Mandatory = $true)][string]$Work, [int]$RelayPort = 38412)
$ErrorActionPreference = 'Continue'
$git = (Get-Command git).Source
$ssl = Join-Path (Split-Path (Split-Path $git)) 'ucrt64\bin\openssl.exe'
$dir = Join-Path $Work 'probe'
New-Item -ItemType Directory -Force $dir | Out-Null
function Peer([string]$Target) {
    $text = ("" | & $ssl s_client -connect $Target 2>&1 | Out-String)
    $subject = ($text -split "`n" | Where-Object { $_ -match '^subject=' } | Select-Object -First 1)
    $issuer = ($text -split "`n" | Where-Object { $_ -match '^issuer=' } | Select-Object -First 1)
    "  subject: $($subject.Trim())`n  issuer:  $($issuer.Trim())"
}
"1. relay in WSL, seen from Windows: 127.0.0.1:$RelayPort"
Peer "127.0.0.1:$RelayPort"
"2. a TLS server on Windows itself, certificate CN=exp (self-signed), 127.0.0.1:39001"
& $ssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -keyout "$dir\k.pem" -out "$dir\c.pem" -subj "/CN=exp" -days 1 -addext "subjectAltName=IP:127.0.0.1" 2>&1 | Out-Null
$server = Start-Process -FilePath $ssl -ArgumentList @('s_server', '-accept', '127.0.0.1:39001', '-cert', "`"$dir\c.pem`"", '-key', "`"$dir\k.pem`"", '-www', '-quiet') -PassThru -WindowStyle Hidden
Start-Sleep 2
try { Peer "127.0.0.1:39001" } finally { Stop-Process -Id $server.Id -Force }
"3. the Windows process that owns the listening socket on port ${RelayPort}:"
$owner = (Get-NetTCPConnection -LocalPort $RelayPort -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1).OwningProcess
if ($owner) { "  " + (Get-Process -Id $owner).ProcessName } else { "  none" }
"Avast processes running (names only): " + ((Get-Process | Where-Object { $_.ProcessName -match '^(Avast|aswEngSrv|AvastSvc|wsc_proxy)' } | Select-Object -ExpandProperty ProcessName -Unique) -join ', ')
Remove-Item -Recurse -Force $dir
