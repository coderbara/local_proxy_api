param(
    [string]$Modem = "",
    [switch]$All,
    [string]$ApiUrl = "http://127.0.0.1:5000",
    [string]$ConfigPath = "",
    [string]$ApiKey = "",
    [int]$SettleSeconds = 10,
    [int]$AfterTimeoutSec = 90,
    [int]$PollIntervalSec = 5,
    [int]$RequestTimeoutSec = 360
)

$ErrorActionPreference = "Stop"

function Short-Text {
    param([string]$Text, [int]$MaxLen = 46)
    if ($null -eq $Text) { return "" }
    if ($Text.Length -le $MaxLen) { return $Text }
    return $Text.Substring(0, $MaxLen - 3) + "..."
}

function Get-ExternalIp {
    param([int]$Port, [string]$Username = "", [string]$Password = "")
    try {
        $params = @{
            Uri = "https://api.ipify.org"
            UseBasicParsing = $true
            TimeoutSec = 15
            Proxy = "http://127.0.0.1:$Port"
        }
        if (-not [string]::IsNullOrEmpty($Username)) {
            $secure = ConvertTo-SecureString -String $Password -AsPlainText -Force
            $params["ProxyCredential"] = New-Object System.Management.Automation.PSCredential($Username, $secure)
        }
        $response = Invoke-WebRequest @params
        return $response.Content.Trim()
    } catch {
        return "failed"
    }
}

function Wait-ExternalIp {
    param(
        [string]$Id,
        [int]$Port,
        [string]$Username = "",
        [string]$Password = "",
        [int]$TimeoutSec = 90,
        [int]$IntervalSec = 5
    )
    $interval = [Math]::Max(1, $IntervalSec)
    $deadline = (Get-Date).AddSeconds([Math]::Max(0, $TimeoutSec))
    $attempt = 0
    while ($true) {
        $attempt++
        $ip = Get-ExternalIp -Port $Port -Username $Username -Password $Password
        if (-not [string]::IsNullOrWhiteSpace($ip) -and $ip -notlike "failed*") {
            return $ip
        }
        if ((Get-Date) -ge $deadline) {
            return "failed"
        }
        Write-Host ("   {0}: internet not ready yet (attempt {1}), retrying in {2}s..." -f $Id, $attempt, $interval)
        Start-Sleep -Seconds $interval
    }
}

Write-Host "========================================"
Write-Host " Modem network switch (multi-modem)"
Write-Host "========================================"
Write-Host ""

# Load proxy credentials from modems.json (the API does not expose passwords).
if ([string]::IsNullOrWhiteSpace($ConfigPath)) {
    $ConfigPath = Join-Path $PSScriptRoot "modems.json"
}
$credById = @{}
if (Test-Path -LiteralPath $ConfigPath) {
    try {
        $cfg = Get-Content -LiteralPath $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
        foreach ($cm in @($cfg.modems)) {
            $cid = [string]$cm.id
            $credById[$cid] = @{ user = [string]$cm.username; pass = [string]$cm.password }
        }
        if ([string]::IsNullOrWhiteSpace($ApiKey) -and $null -ne $cfg.settings) {
            $ApiKey = [string]$cfg.settings.api_key
        }
    } catch {
        Write-Host "WARNING: cannot read credentials from $ConfigPath : $_"
    }
} else {
    Write-Host "WARNING: credentials file not found: $ConfigPath"
}

$apiHeaders = @{}
if (-not [string]::IsNullOrWhiteSpace($ApiKey)) {
    $apiHeaders["X-API-Key"] = $ApiKey
}

function Get-Creds {
    param([string]$Id)
    if ($credById.ContainsKey($Id)) { return $credById[$Id] }
    return @{ user = ""; pass = "" }
}

function Get-ModemLabel {
    param($M)
    if ($null -ne $M.number -and "$($M.number)" -ne "") {
        return ("{0} (#{1})" -f $M.id, $M.number)
    }
    return [string]$M.id
}

try {
    $modemsResponse = Invoke-RestMethod -Uri "$ApiUrl/modems" -TimeoutSec 30 -Headers $apiHeaders
} catch {
    Write-Host "ERROR: cannot reach API at $ApiUrl : $_"
    exit 1
}

$allModems = @($modemsResponse.modems)
if ($allModems.Count -eq 0) {
    Write-Host "ERROR: API returned no modems"
    exit 1
}

if ($All -or $Modem -ieq "all" -or [string]::IsNullOrWhiteSpace($Modem)) {
    $selected = $allModems
} else {
    $wantedRef = $Modem.Trim()
    if ($wantedRef.StartsWith("#")) { $wantedRef = $wantedRef.Substring(1).Trim() }
    $selected = @($allModems | Where-Object {
        $_.id -eq $Modem -or $_.id -eq $wantedRef -or ([string]$_.number -eq $wantedRef)
    })
    if ($selected.Count -eq 0) {
        $available = ($allModems | ForEach-Object { Get-ModemLabel $_ }) -join ", "
        Write-Host "ERROR: modem '$Modem' not found. Available: $available"
        exit 1
    }
}

Write-Host ("Selected: " + (($selected | ForEach-Object { Get-ModemLabel $_ }) -join ", "))
Write-Host ""

Write-Host "1. Getting current external IP via each proxy port..."
$before = @{}
foreach ($m in $selected) {
    $creds = Get-Creds -Id ([string]$m.id)
    $ip = Get-ExternalIp -Port ([int]$m.proxy_port) -Username $creds.user -Password $creds.pass
    $before[$m.id] = $ip
    Write-Host ("   {0} (port {1}): {2}" -f (Get-ModemLabel $m), $m.proxy_port, $ip)
}
Write-Host ""

Write-Host "2. Sending switch request (parallel on API side)..."
$ids = @($selected | ForEach-Object { $_.id })
$body = @{ ids = $ids; mode = "parallel" } | ConvertTo-Json -Depth 4
$switchResponse = $null
try {
    $switchResponse = Invoke-RestMethod -Uri "$ApiUrl/modems/switch_network" -Method Post -ContentType "application/json" -Body $body -Headers $apiHeaders -TimeoutSec $RequestTimeoutSec
} catch {
    Write-Host "   ERROR: switch request failed: $_"
}
Write-Host ""

$resultById = @{}
if ($null -ne $switchResponse) {
    foreach ($r in @($switchResponse.results)) {
        $resultById[$r.id] = $r
    }
} else {
    foreach ($id in $ids) {
        $resultById[$id] = [pscustomobject]@{ success = $false; message = "API request failed" }
    }
}

foreach ($m in $selected) {
    $r = $resultById[$m.id]
    if ($null -eq $r) {
        Write-Host ("   {0}: no result from API" -f (Get-ModemLabel $m))
    } else {
        $state = "FAIL"
        if ($r.success) { $state = "OK" }
        Write-Host ("   {0}: {1} - {2}" -f (Get-ModemLabel $m), $state, $r.message)
    }
}
Write-Host ""

$anySuccess = $false
foreach ($m in $selected) {
    $r = $resultById[$m.id]
    if ($null -ne $r -and $r.success) { $anySuccess = $true }
}

if ($SettleSeconds -gt 0 -and $anySuccess) {
    Write-Host ("3. Waiting {0} seconds for network to settle..." -f $SettleSeconds)
    Start-Sleep -Seconds $SettleSeconds
    Write-Host ""
}

Write-Host ("4. Getting new external IP via each proxy port (retry up to {0}s)..." -f $AfterTimeoutSec)
$after = @{}
foreach ($m in $selected) {
    $creds = Get-Creds -Id ([string]$m.id)
    $ip = Wait-ExternalIp -Id ([string]$m.id) -Port ([int]$m.proxy_port) -Username $creds.user -Password $creds.pass -TimeoutSec $AfterTimeoutSec -IntervalSec $PollIntervalSec
    $after[$m.id] = $ip
    Write-Host ("   {0} (port {1}): {2}" -f (Get-ModemLabel $m), $m.proxy_port, $ip)
}
Write-Host ""

Write-Host "========================================"
Write-Host " RESULT:"
Write-Host "========================================"
Write-Host ""
Write-Host ("{0,-5} {1,-4} {2,-5} {3,-8} {4,-46} {5,-46} {6}" -f "ID", "NUM", "PORT", "SWITCH", "BEFORE", "AFTER", "CHANGED")
Write-Host ("-" * 135)
$changedCount = 0
foreach ($m in $selected) {
    $r = $resultById[$m.id]
    $switchState = "busy"
    if ($null -ne $r) {
        if ($r.success) { $switchState = "OK" } else { $switchState = "FAIL" }
    }
    $oldIp = [string]$before[$m.id]
    $newIp = [string]$after[$m.id]
    $changed = ($oldIp -notlike "failed*") -and ($newIp -notlike "failed*") -and ($oldIp -ne $newIp)
    if ($changed) { $changedCount++ }
    $changedText = "no"
    if ($changed) { $changedText = "yes" }
    $numText = "-"
    if ($null -ne $m.number -and "$($m.number)" -ne "") { $numText = [string]$m.number }
    Write-Host ("{0,-5} {1,-4} {2,-5} {3,-8} {4,-46} {5,-46} {6}" -f $m.id, $numText, $m.proxy_port, $switchState, (Short-Text $oldIp 44), (Short-Text $newIp 44), $changedText)
}
Write-Host ""
Write-Host ("IP changed: {0} of {1} modem(s)" -f $changedCount, $selected.Count)
Write-Host "========================================"
