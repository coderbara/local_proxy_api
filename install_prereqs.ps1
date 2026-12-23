param(
    [switch]$SkipPython,
    [switch]$SkipNode
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"

$PythonVersion = "3.12.10"
$PythonUrl = "https://www.python.org/ftp/python/$PythonVersion/python-$PythonVersion-amd64.exe"
$NodeVersion = "26.15.1"
$NodeUrl = "https://nodejs.org/dist/v$NodeVersion/node-v$NodeVersion-x64.msi"
$TempDir = Join-Path $env:TEMP "proxy_setup"

function Test-IsAdmin {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Update-SessionPath {
    $machinePath = [Environment]::GetEnvironmentVariable("Path", "Machine")
    $userPath = [Environment]::GetEnvironmentVariable("Path", "User")
    if ($null -eq $machinePath) { $machinePath = "" }
    if ($null -eq $userPath) { $userPath = "" }
    $env:Path = "$machinePath;$userPath"

    $npmBin = Join-Path $env:APPDATA "npm"
    $parts = @($env:Path -split ";" | Where-Object { $_ })
    if (($parts -notcontains $npmBin) -and (Test-Path $npmBin)) {
        $env:Path = "$env:Path;$npmBin"
    }
    if (Test-Path $npmBin) {
        $userParts = @($userPath -split ";" | Where-Object { $_ })
        if ($userParts -notcontains $npmBin) {
            $newUserPath = (($userParts + $npmBin) -join ";")
            [Environment]::SetEnvironmentVariable("Path", $newUserPath, "User")
        }
    }
}

if (-not (Test-IsAdmin)) {
    Write-Host "ERROR: run this script from an elevated PowerShell (Run as administrator)."
    exit 1
}

New-Item -ItemType Directory -Force -Path $TempDir | Out-Null
Update-SessionPath

Write-Host "========================================"
Write-Host " Installing prerequisites for modem proxy"
Write-Host "========================================"

# --- Python ---
$pythonExe = "C:\Program Files\Python312\python.exe"
if ($SkipPython) {
    Write-Host "[Python] skipped (-SkipPython)"
} else {
    if (-not (Test-Path $pythonExe)) {
        $pyInstaller = Join-Path $TempDir "python-$PythonVersion-amd64.exe"
        Write-Host "[Python] downloading $PythonUrl ..."
        Invoke-WebRequest -Uri $PythonUrl -OutFile $pyInstaller -UseBasicParsing
        Write-Host "[Python] installing $PythonVersion (all users, add to PATH)..."
        $pyArgs = "/quiet InstallAllUsers=1 PrependPath=1 Include_pip=1 Include_test=0 Shortcuts=0"
        $proc = Start-Process -FilePath $pyInstaller -ArgumentList $pyArgs -Wait -PassThru
        if ($proc.ExitCode -ne 0) {
            Write-Host "ERROR: Python installer exited with code $($proc.ExitCode)"
            exit 1
        }
        Update-SessionPath
    } else {
        Write-Host "[Python] $pythonExe already installed"
    }
    if (-not (Test-Path $pythonExe)) {
        Write-Host "ERROR: $pythonExe not found after installation"
        exit 1
    }
    & $pythonExe --version
    Write-Host "[Python] installing pip packages: flask requests ..."
    & $pythonExe -m pip install --disable-pip-version-check flask requests
    if ($LASTEXITCODE -ne 0) {
        Write-Host "ERROR: pip install failed with code $LASTEXITCODE"
        exit 1
    }
}

# --- Node.js + PM2 ---
if ($SkipNode) {
    Write-Host "[Node] skipped (-SkipNode)"
} else {
    $nodeCmd = Get-Command node.exe -ErrorAction SilentlyContinue
    if ($null -eq $nodeCmd) {
        $nodeMsi = Join-Path $TempDir "node-v$NodeVersion-x64.msi"
        Write-Host "[Node] downloading $NodeUrl ..."
        Invoke-WebRequest -Uri $NodeUrl -OutFile $nodeMsi -UseBasicParsing
        Write-Host "[Node] installing Node.js $NodeVersion ..."
        $msiArgs = "/i `"$nodeMsi`" /qn /norestart"
        $proc = Start-Process -FilePath "msiexec.exe" -ArgumentList $msiArgs -Wait -PassThru
        if (@(0, 3010) -notcontains $proc.ExitCode) {
            Write-Host "ERROR: Node.js MSI exited with code $($proc.ExitCode)"
            exit 1
        }
        Update-SessionPath
    } else {
        Write-Host "[Node] already installed: $($nodeCmd.Source)"
    }

    $nodeCmd = Get-Command node.exe -ErrorAction SilentlyContinue
    $npmCmd = Get-Command npm.cmd -ErrorAction SilentlyContinue
    if ($null -eq $nodeCmd -or $null -eq $npmCmd) {
        Write-Host "ERROR: node/npm not found in PATH after installation"
        exit 1
    }
    & $nodeCmd.Source --version
    Write-Host "[PM2] installing pm2 globally ..."
    & $npmCmd.Source install -g pm2
    if ($LASTEXITCODE -ne 0) {
        Write-Host "ERROR: npm install -g pm2 failed with code $LASTEXITCODE"
        exit 1
    }
    Update-SessionPath
    $pm2Cmd = Get-Command pm2.cmd -ErrorAction SilentlyContinue
    if ($null -eq $pm2Cmd) {
        Write-Host "WARNING: pm2.cmd not found in current PATH; open a new PowerShell window and check 'pm2 -v'."
    } else {
        Write-Host ("[PM2] installed: " + (& $pm2Cmd.Source --version))
    }
}

Write-Host ""
Write-Host "========================================"
Write-Host " Done. Open a NEW PowerShell window so PATH is refreshed."
Write-Host " Then from D:\proxy run:"
Write-Host "   python --version"
Write-Host "   pip --version"
Write-Host "   pm2 -v"
Write-Host "   powershell -ExecutionPolicy Bypass -File D:\proxy\diagnose.py"
Write-Host "========================================"
