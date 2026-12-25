param(
    [string]$ConfigPath = ""
)

$ErrorActionPreference = "SilentlyContinue"

if ([string]::IsNullOrWhiteSpace($ConfigPath)) {
    $ConfigPath = Join-Path $PSScriptRoot "modems.json"
}

function Get-DeviceLocation {
    param([string]$InstanceId)
    try {
        $prop = Get-PnpDeviceProperty -InstanceId $InstanceId -KeyName "DEVPKEY_Device_LocationInfo" -ErrorAction SilentlyContinue
        if ($null -ne $prop -and $null -ne $prop.Data) { return [string]$prop.Data }
    } catch {}
    return "-"
}

Write-Host "=== 1. USB network adapters (Huawei HiLink / RNDIS, incl. hidden) ==="
$adapters = @(Get-NetAdapter -IncludeHidden | Where-Object { $_.PnPDeviceID -like "USB\*" -or $_.InterfaceDescription -match "NDIS|HUAWEI|HiLink" })
$rows = @()
foreach ($a in $adapters) {
    $ips = @(Get-NetIPAddress -InterfaceIndex $a.ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue |
        Where-Object { $_.IPAddress -notlike "169.254.*" } |
        ForEach-Object { $_.IPAddress })
    $ipText = ($ips -join ",")
    $id = "-"
    $sticker = "-"
    foreach ($ip in $ips) {
        if ($ip -match '^192\.168\.(\d+)\.100$') {
            $n = [int]$Matches[1] - 8
            if ($n -ge 1 -and $n -le 20) {
                $id = ("m{0:D2}" -f $n)
                $sticker = [string]$Matches[1]
            }
        }
    }
    $pnp = Get-PnpDevice -InstanceId $a.PnPDeviceID -ErrorAction SilentlyContinue
    $problem = "-"
    if ($null -ne $pnp) { $problem = [string]$pnp.Problem }
    $rows += [pscustomobject]@{
        STICKER = $sticker
        ID = $id
        Name = [string]$a.Name
        Status = [string]$a.Status
        IfIndex = $a.ifIndex
        IPv4 = $ipText
        Problem = $problem
        Location = (Get-DeviceLocation $a.PnPDeviceID)
        MacAddress = [string]$a.MacAddress
    }
}
$rows | Sort-Object @{ Expression = { if ($_.ID -eq "-") { "zzz" } else { $_.ID } } }, Name | Format-Table -AutoSize
$withIpCount = @($rows | Where-Object { $_.IPv4 -ne "" }).Count
Write-Host ("USB network adapters listed: {0}; with IPv4: {1}" -f $rows.Count, $withIpCount)
Write-Host ""

Write-Host "=== 2. Configured modems without IPv4 adapter address ==="
if (Test-Path -LiteralPath $ConfigPath) {
    try {
        $cfg = Get-Content -LiteralPath $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
        $allIps = @($rows | ForEach-Object { $_.IPv4 -split "," } | Where-Object { $_ })
        $missing = @()
        foreach ($m in @($cfg.modems)) {
            $ipObj = [string]$m.modem_ip
            $prefix = ($ipObj.Split(".")[0..2] -join ".")
            $expectedIp = "$prefix.100"
            if ($allIps -notcontains $expectedIp) {
                $stickerValue = "-"
                if ($null -ne $m.number -and "$($m.number)" -ne "") {
                    $stickerValue = [string]$m.number
                } else {
                    $parts = $ipObj.Split(".")
                    if ($parts.Length -eq 4) { $stickerValue = $parts[2] }
                }
                $missing += [pscustomobject]@{
                    STICKER = $stickerValue
                    ID = [string]$m.id
                    Gateway = $ipObj
                    ExpectedIP = $expectedIp
                    ExpectedIMEI = [string]$m.expected_imei
                    ProxyPort = $m.proxy_port
                }
            }
        }
        if ($missing.Count -eq 0) {
            Write-Host "All configured modem subnets have a USB adapter with IPv4 address."
        } else {
            $missing | Format-Table -AutoSize
        }
    } catch {
        Write-Host "Cannot read config: $_"
    }
} else {
    Write-Host "Config not found: $ConfigPath"
}
Write-Host ""

Write-Host "=== 3. Problem USB / network devices (Problem != CM_PROB_NONE) ==="
$problemDevices = @(Get-PnpDevice -PresentOnly | Where-Object {
    $_.Problem -ne "CM_PROB_NONE" -and (
        $_.Class -eq "USB" -or $_.Class -eq "Net" -or $_.Class -eq "Ports" -or $_.Class -eq "USBDevice"
    )
})
if ($problemDevices.Count -eq 0) {
    Write-Host "No problem USB/network devices reported."
} else {
    $problemRows = foreach ($d in $problemDevices) {
        [pscustomobject]@{
            Status = [string]$d.Status
            Class = [string]$d.Class
            FriendlyName = [string]$d.FriendlyName
            Problem = [string]$d.Problem
            ProblemDescription = [string]$d.ProblemDescription
            Location = (Get-DeviceLocation $d.InstanceId)
            InstanceId = [string]$d.InstanceId
        }
    }
    $problemRows | Sort-Object Class, FriendlyName | Format-Table -AutoSize
}
Write-Host ""

Write-Host "=== 4. Huawei USB device summary ==="
$huaweiDevices = @(Get-PnpDevice -PresentOnly | Where-Object {
    $_.InstanceId -like "*VID_12D1*" -or $_.FriendlyName -match "HUAWEI|Huawei|E3372"
})
$locations = @($huaweiDevices | ForEach-Object { Get-DeviceLocation $_.InstanceId } | Where-Object { $_ -and $_ -ne "-" } | Sort-Object -Unique)
Write-Host ("Huawei USB device nodes: {0}; distinct USB locations: {1}" -f $huaweiDevices.Count, $locations.Count)
if ($locations.Count -gt 0) {
    Write-Host ("Locations: " + ($locations -join "; "))
}
echo ""
