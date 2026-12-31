<#
.SYNOPSIS
    Installs the Intune read-only MCP server for all users of this PC.

.DESCRIPTION
    Copies the server from the folder this script is in to Program Files, installs its
    packages there and checks that the server starts. Python and every package are checked
    against known checksums.
    An all-users 64-bit Python 3.12 to 3.14 is used if it is itself in Program Files, where
    only administrators can change it. Otherwise the script downloads Python from python.org
    and keeps it as a private copy inside the installation folder.
    Other Python installations are not changed.
    Run it again to update or repair. If an update fails, the previous version is put back.
    Needs internet access to python.org (if Python is missing) and pypi.org.
    The server is added to Claude Code and Claude Desktop for every user who has them. Other
    settings and servers stay as they are.
    Exit codes: 0 = installed, 1 = failed, 2 = installed, but not added to every Claude app.

.NOTES
    Version:        1.0
    Author:         Aaron
    Creation Date:  2026-12-31
    Admin Required: Yes
    Purpose:        Install or update the Intune read-only MCP server

    Change History:
    1.0 - 2026-12-31 - Initial release

.EXAMPLE
    powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Install-IntuneMcp.ps1
    Installs or updates the server. Run it from an administrator prompt.
#>

[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

$productName = 'Intune Read-Only MCP'
$packageName = 'intune_readonly_mcp'
$pythonVersion = '3.14.11'
$pythonUrl = "https://www.python.org/ftp/python/$pythonVersion/python-$pythonVersion-amd64.zip"
$pythonSha256 = '3cc72b5a42e613a1927f9fcf8c595760164fb488ec86db37bda4d6c6f0e75d6e'
$packageIndex = 'https://pypi.org/simple'
$supportedPython = '3.14', '3.13', '3.12'
$sourceItems = $packageName, 'requirements.txt', 'README.md', 'register_claude.py'
$maxAttempts = 5
$retryWaitSeconds = 5
$serverTimeoutSeconds = 60

$script:logFile = $null

function Write-Log {
    param(
        [string]$Message,
        [ValidateSet('INFO', 'WARN', 'ERROR', 'DEBUG')][string]$Level = 'INFO'
    )
    $line = "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] [$Level] $Message"
    Write-Host $line
    if ($script:logFile) {
        try { Add-Content -LiteralPath $script:logFile -Value $line -Encoding UTF8 }
        catch { Write-Host "The log file could not be written: $($_.Exception.Message)" }
    }
}

function Test-Administrator {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    ([Security.Principal.WindowsPrincipal]$identity).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Invoke-WithRetry {
    param([string]$Description, [scriptblock]$Action)
    for ($attempt = 1; $attempt -le $maxAttempts; $attempt++) {
        try {
            Write-Log "$Description (attempt $attempt of $maxAttempts)"
            & $Action
            return
        }
        catch {
            if ($attempt -eq $maxAttempts) { throw }
            Write-Log $_.Exception.Message 'WARN'
            Start-Sleep -Seconds $retryWaitSeconds
        }
    }
}

function Invoke-Program {
    param([string]$Path, [string[]]$Arguments, [string]$Level = 'DEBUG')
    $ErrorActionPreference = 'Continue'
    & $Path @Arguments 2>&1 | ForEach-Object { Write-Log "$_" $Level }
    if ($LASTEXITCODE -ne 0) { throw "$(Split-Path -Path $Path -Leaf) failed with exit code $LASTEXITCODE." }
}

function Find-ProtectedPython {
    param([string]$ProgramFiles)
    foreach ($version in $supportedPython) {
        $folder = [Microsoft.Win32.Registry]::GetValue("HKEY_LOCAL_MACHINE\SOFTWARE\Python\PythonCore\$version\InstallPath", '', $null)
        if (-not $folder) { continue }
        $python = [IO.Path]::GetFullPath((Join-Path $folder 'python.exe'))
        if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { continue }
        if (-not $python.StartsWith("$ProgramFiles\", [StringComparison]::OrdinalIgnoreCase)) {
            Write-Log "Not using $python because it is outside Program Files."
            continue
        }
        try {
            Invoke-Program $python @('-I', '-c', 'import venv, ensurepip')
            return $python
        }
        catch { Write-Log "Not using $python because it is incomplete." 'WARN' }
    }
}

function Install-PrivatePython {
    param([string]$Destination, [string]$DownloadFolder)
    $archive = Join-Path $DownloadFolder 'python.zip'
    Invoke-WithRetry "Downloading Python $pythonVersion" {
        Invoke-WebRequest -Uri $pythonUrl -OutFile $archive -UseBasicParsing -TimeoutSec 300
        if ((Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash -ne $pythonSha256) {
            throw 'The Python download does not have the expected checksum.'
        }
    }
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [IO.Compression.ZipFile]::ExtractToDirectory($archive, $Destination)
    Join-Path $Destination 'python.exe'
}

function Assert-NotRunning {
    param([string]$Folder)
    $running = @(Get-Process | Where-Object { $_.Path -and $_.Path.StartsWith("$Folder\", [StringComparison]::OrdinalIgnoreCase) })
    if ($running) {
        throw "The server is running (process $($running.Id -join ', ')). Close the programs that use it and try again."
    }
}

function Test-Server {
    param([string]$Python, [string]$WorkFolder)
    $request = '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"installer","version":"1.0"}}}'
    $files = @{}
    foreach ($name in 'request', 'reply', 'errors') { $files[$name] = Join-Path $WorkFolder "$name.txt" }
    Set-Content -LiteralPath $files.request -Value $request -Encoding ASCII
    $process = Start-Process -FilePath $Python -ArgumentList "-I -m $packageName" -WorkingDirectory $WorkFolder -NoNewWindow -PassThru `
        -RedirectStandardInput $files.request -RedirectStandardOutput $files.reply -RedirectStandardError $files.errors
    $null = $process.Handle
    if (-not $process.WaitForExit($serverTimeoutSeconds * 1000)) {
        $process.Kill()
        $null = $process.WaitForExit(5000)
        throw "The installed server did not answer within $serverTimeoutSeconds seconds."
    }
    $reply = Get-Content -LiteralPath $files.reply -Raw
    if ($process.ExitCode -ne 0 -or $reply -notmatch '"serverInfo"') {
        throw "The installed server did not start correctly: $reply $(Get-Content -LiteralPath $files.errors -Raw)"
    }
}

function Install-Application {
    param([string]$ProgramFiles, [string]$App)
    $temp = Join-Path $App 'temp'
    $venv = Join-Path $App 'venv'
    $venvPython = Join-Path $venv 'Scripts\python.exe'

    New-Item -ItemType Directory -Path $temp | Out-Null
    $env:TEMP = $temp
    $env:TMP = $temp

    $python = Find-ProtectedPython $ProgramFiles
    if (-not $python) { $python = Install-PrivatePython (Join-Path $App 'python') $temp }
    Write-Log "Using $python"

    Invoke-Program $python @('-I', '-m', 'venv', $venv)
    Invoke-WithRetry 'Installing the packages the server needs' {
        Invoke-Program $venvPython @(
            '-I', '-m', 'pip', '--isolated', '--disable-pip-version-check', '--no-input', 'install', '--no-cache-dir',
            '--index-url', $packageIndex, '--only-binary', ':all:',
            '--require-hashes', '--requirement', (Join-Path $PSScriptRoot 'requirements.txt')
        )
    }
    $package = Join-Path $venv "Lib\site-packages\$packageName"
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot $packageName) -Destination $package -Recurse
    Get-ChildItem -LiteralPath $package -Directory -Recurse -Filter '__pycache__' | Remove-Item -Recurse -Force
    Invoke-Program $venvPython @('-I', '-m', 'compileall', '-q', $package)

    Write-Log 'Checking that the server starts'
    Test-Server $venvPython $temp

    foreach ($item in 'README.md', 'register_claude.py') {
        Copy-Item -LiteralPath (Join-Path $PSScriptRoot $item) -Destination $App
    }
    try { Remove-Item -LiteralPath $temp -Recurse -Force }
    catch { Write-Log "Temporary files could not be removed completely: $($_.Exception.Message)" 'WARN' }
    Invoke-Program (Join-Path ([Environment]::SystemDirectory) 'icacls.exe') @($App, '/reset', '/T', '/Q')
}

if (-not (Test-Administrator)) {
    Write-Log 'Run this script from an administrator prompt. Nothing was changed.' 'ERROR'
    exit 1
}

$exitCode = 1
$replacing = $false
$lock = $null
$savedEnvironment = @{ PSModulePath = $env:PSModulePath }
try {
    $env:PSModulePath = "$PSHOME\Modules"
    if (-not [Environment]::Is64BitProcess) { throw 'Run this script in 64-bit PowerShell on 64-bit Windows.' }
    foreach ($item in $sourceItems) {
        if (-not (Test-Path -LiteralPath (Join-Path $PSScriptRoot $item))) { throw "'$item' is missing next to this script." }
    }

    $programFiles = [Environment]::GetFolderPath('ProgramFiles')
    $root = Join-Path $programFiles $productName
    $app = Join-Path $root 'app'
    $previous = Join-Path $root 'app.previous'
    $marker = Join-Path $app 'installed.txt'
    $logs = Join-Path $root 'Logs'
    New-Item -ItemType Directory -Path $logs -Force | Out-Null
    $script:logFile = Join-Path $logs "Install-IntuneMcp_$(Get-Date -Format 'yyyyMMdd_HHmmss').log"

    try { $lock = [IO.File]::Open((Join-Path $root 'install.lock'), 'OpenOrCreate', 'ReadWrite', 'None') }
    catch { throw "Another installation seems to be running, or another program has install.lock open: $($_.Exception.Message)" }

    Write-Log "Run by $([Security.Principal.WindowsIdentity]::GetCurrent().Name)"
    Write-Log "Source: $PSScriptRoot"
    Write-Log "Destination: $app"

    Get-ChildItem Env: | Where-Object { $_.Name -match '^(PYTHON|PIP_|TEMP$|TMP$)' } | ForEach-Object {
        $savedEnvironment[$_.Name] = $_.Value
        if ($_.Name -notin 'TEMP', 'TMP') { Remove-Item -LiteralPath "Env:$($_.Name)" }
    }
    $env:PIP_CONFIG_FILE = 'nul'
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

    Assert-NotRunning $root
    if ((Test-Path -LiteralPath $app) -and -not (Test-Path -LiteralPath $marker)) {
        Write-Log 'Removing what an interrupted installation left behind.' 'WARN'
        Remove-Item -LiteralPath $app -Recurse -Force
    }
    if (Test-Path -LiteralPath $app) {
        if (Test-Path -LiteralPath $previous) { Remove-Item -LiteralPath $previous -Recurse -Force }
        Move-Item -LiteralPath $app -Destination $previous
    }
    $replacing = $true
    New-Item -ItemType Directory -Path $app | Out-Null
    Install-Application $programFiles $app
    Set-Content -LiteralPath $marker -Value (Get-Date -Format 'yyyy-MM-dd HH:mm:ss') -Encoding ASCII
    $replacing = $false
    $exitCode = 2

    if (Test-Path -LiteralPath $previous) {
        try { Remove-Item -LiteralPath $previous -Recurse -Force }
        catch { Write-Log "The previous version could not be removed completely: $($_.Exception.Message)" 'WARN' }
    }

    $venvPython = Join-Path $app 'venv\Scripts\python.exe'
    Write-Log 'Installed. For other MCP clients, use this configuration:'
    Write-Log (@{ mcpServers = @{ 'intune-readonly' = [ordered]@{ command = $venvPython; args = @('-I', '-m', $packageName) } } } | ConvertTo-Json -Depth 5)

    Write-Log 'Adding the server to Claude Code and Claude Desktop for every user'
    if (Get-Process -Name 'claude' -ErrorAction SilentlyContinue) {
        Write-Log 'Claude is running and may undo this. If the server does not appear in it, close Claude and run this script again.' 'WARN'
    }
    try {
        Invoke-Program $venvPython @('-I', (Join-Path $app 'register_claude.py')) 'INFO'
        $exitCode = 0
        Write-Log 'Done. Start Claude again to use the server.'
    }
    catch { Write-Log 'The server is installed, but not every Claude settings file could be changed. See the lines above.' 'WARN' }
}
catch {
    Write-Log $_.Exception.Message 'ERROR'
    if ($replacing) {
        try {
            if (Test-Path -LiteralPath $app) { Remove-Item -LiteralPath $app -Recurse -Force }
            if (Test-Path -LiteralPath $previous) {
                Move-Item -LiteralPath $previous -Destination $app
                Write-Log 'The previous version was put back.' 'WARN'
            }
        }
        catch { Write-Log "Cleaning up failed. Run the installer again. $($_.Exception.Message)" 'ERROR' }
    }
}
finally {
    if ($lock) { $lock.Dispose() }
    Remove-Item -LiteralPath Env:PIP_CONFIG_FILE -ErrorAction SilentlyContinue
    foreach ($name in $savedEnvironment.Keys) { Set-Item -LiteralPath "Env:$name" -Value $savedEnvironment[$name] }
}
if ($script:logFile) { Write-Host "Log: $($script:logFile)" }
exit $exitCode
