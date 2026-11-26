<#
.SYNOPSIS
Install or upgrade the fleet-mesh agent on this Windows machine.

.DESCRIPTION
Copies agent\ to %USERPROFILE%\.claude\fleet-mesh\app, writes the
%USERPROFILE%\.local\bin\fleet.cmd wrapper, enrols the machine with the hub
(first run only) and registers the scheduled task "fleet-mesh-agent", which
runs the agent at logon as the current user with no console window.

The enrol token is read from $env:FLEETMESH_ENROLL_TOKEN. It is only needed the
first time: re-running upgrades the code and restarts the task without
enrolling again, and then -Hub and -Fingerprint may be left out.

Run it from the repo, on the machine being installed:

    $env:FLEETMESH_ENROLL_TOKEN = '<token>'
    .\deploy\install-agent.ps1 -Hub https://<hub-address>:8640 -Fingerprint <sha256>

-Hub and -Fingerprint default to FLEETMESH_HUB_ADDR and FLEETMESH_FINGERPRINT
in deploy\fleet.env (gitignored; copy deploy\fleet.env.example).

.PARAMETER Hub
The hub's machine API, e.g. https://192.0.2.10:8640.

.PARAMETER Fingerprint
SHA-256 of the hub's TLS certificate (deploy-hub.sh prints it).

.PARAMETER Name
Machine name on the fleet. Default: this computer's hostname, lowercased.

.PARAMETER Python
The python.exe to run the agent with (3.8 or newer). Default: the python on PATH.

.PARAMETER Hooks
Also run "fleet install-hooks", which edits %USERPROFILE%\.claude\settings.json
to enable the mailbox transport. Not needed where ccmsg is installed.

.PARAMETER Reenroll
Enrol again even if this machine already has a token (rotates it).
#>
[CmdletBinding()]
param(
    [string]$Hub = '',
    [string]$Fingerprint = '',
    [string]$Name = '',
    [string]$Python = '',
    [switch]$Hooks,
    [switch]$Reenroll
)

$ErrorActionPreference = 'Stop'
$TaskName = 'fleet-mesh-agent'

function Write-Step([string]$Text) { Write-Host $Text }

# Site settings from deploy\fleet.env (KEY=VALUE lines), used as defaults.
$SiteFile = Join-Path $PSScriptRoot 'fleet.env'
if (Test-Path -LiteralPath $SiteFile) {
    $site = @{}
    foreach ($line in Get-Content -LiteralPath $SiteFile) {
        if ($line -match '^\s*([A-Z_]+)=(.*)$') { $site[$Matches[1]] = $Matches[2].Trim() }
    }
    if (-not $Hub -and $site['FLEETMESH_HUB_ADDR']) { $Hub = 'https://' + $site['FLEETMESH_HUB_ADDR'] + ':8640' }
    if (-not $Fingerprint -and $site['FLEETMESH_FINGERPRINT']) { $Fingerprint = $site['FLEETMESH_FINGERPRINT'] }
}
function Stop-Install([string]$Text) { Write-Host "install-agent: $Text" -ForegroundColor Red; exit 2 }

function Write-AsciiFile([string]$Path, [string[]]$Lines) {
    # Explicit encoding: Windows PowerShell 5.1 would otherwise write UTF-16 or
    # add a BOM, and neither cmd.exe nor Python's source reader wants that.
    [System.IO.File]::WriteAllText($Path, (($Lines -join "`r`n") + "`r`n"), (New-Object System.Text.ASCIIEncoding))
}

# --------------------------------------------------------------------------
Write-Step '[1/6] Checking Python ...'
if (-not $Python) {
    $found = Get-Command python -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $found) { Stop-Install 'no python on PATH; pass -Python <path to python.exe>' }
    $Python = $found.Source
}
if (-not (Test-Path -LiteralPath $Python)) { Stop-Install "python not found at $Python" }

# Ask the interpreter where it really lives: the python on PATH can be a shim or
# a venv launcher, and the task needs the pythonw.exe that sits beside the real one.
$realPython = & $Python -c "import sys; assert sys.version_info >= (3, 8); print(sys.executable)"
if ($LASTEXITCODE -ne 0 -or -not $realPython) { Stop-Install "$Python is not a working Python 3.8 or newer" }
$Python = ([string]$realPython).Trim()
$Pythonw = Join-Path (Split-Path -Parent $Python) 'pythonw.exe'
if (-not (Test-Path -LiteralPath $Pythonw)) { Stop-Install "no pythonw.exe next to $Python" }
Write-Step "  using $Python"

$Source   = Join-Path (Split-Path -Parent $PSScriptRoot) 'agent'
$StateDir = Join-Path $env:USERPROFILE '.claude\fleet-mesh'
$AppDir   = Join-Path $StateDir 'app'
$FleetPy  = Join-Path $AppDir 'fleet.py'
$BinDir   = Join-Path $env:USERPROFILE '.local\bin'
$Wrapper  = Join-Path $BinDir 'fleet.cmd'
$Launcher = Join-Path $StateDir 'agent-task.pyw'
$Config   = Join-Path $StateDir 'config.json'
if (-not (Test-Path -LiteralPath (Join-Path $Source 'fleet.py'))) {
    Stop-Install "cannot find agent\fleet.py beside this script (looked in $Source)"
}

# --------------------------------------------------------------------------
Write-Step "[2/6] Copying the agent to $AppDir ..."
# The running agent would keep executing the old code; stop it first so the
# restart at the end is the only point where versions change.
$existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($existing -and $existing.State -eq 'Running') {
    Stop-ScheduledTask -TaskName $TaskName
    Start-Sleep -Seconds 2
}

# Staged beside the old copy and swapped in, so an upgrade leaves no modules
# behind from the previous version.
$Staging = "$AppDir.new"
$Old     = "$AppDir.old"
New-Item -ItemType Directory -Force -Path $StateDir | Out-Null
foreach ($stale in @($Staging, $Old)) {
    if (Test-Path -LiteralPath $stale) { Remove-Item -LiteralPath $stale -Recurse -Force }
}
Copy-Item -LiteralPath $Source -Destination $Staging -Recurse
Get-ChildItem -LiteralPath $Staging -Recurse -Force -Directory -Filter '__pycache__' |
    Remove-Item -Recurse -Force
if (Test-Path -LiteralPath $AppDir) { Rename-Item -LiteralPath $AppDir -NewName 'app.old' }
Rename-Item -LiteralPath $Staging -NewName 'app'
if (Test-Path -LiteralPath $Old) { Remove-Item -LiteralPath $Old -Recurse -Force }

# --------------------------------------------------------------------------
Write-Step "[3/6] Writing $Wrapper ..."
New-Item -ItemType Directory -Force -Path $BinDir | Out-Null
# The interpreter is written in full: a machine may pin an old Python on PATH for other
# work, and the CLI must keep using the one the agent was installed with.
Write-AsciiFile $Wrapper @(
    '@echo off',
    'rem fleet-mesh CLI. Written by deploy\install-agent.ps1; edits here are overwritten.',
    ('"{0}" "{1}" %*' -f $Python, $FleetPy)
)

# Sessions mostly call the CLI from Git Bash, where a .cmd wrapper re-parses
# quotes and percent signs in a message body. This extensionless twin is a
# real bash script (LF line endings), the same arrangement ccmsg uses.
$BashWrapper = Join-Path $BinDir 'fleet'
$bashLines = @(
    '#!/usr/bin/env bash',
    '# fleet-mesh CLI for Git Bash. Written by deploy/install-agent.ps1; edits here are overwritten.',
    '# Git Bash rewrites any argument that looks like a POSIX path before it',
    '# reaches a Windows program, so a remote --cwd of /home/me/projects, or a',
    '# message body starting with "/", would arrive as C:/Program Files/Git/...',
    '# Local files given to --body-file and friends therefore need Windows paths.',
    'export MSYS_NO_PATHCONV=1',
    ('exec "{0}" "{1}" "$@"' -f ($Python -replace '\\', '/'), ($FleetPy -replace '\\', '/'))
)
[System.IO.File]::WriteAllText($BashWrapper, (($bashLines -join "`n") + "`n"), (New-Object System.Text.ASCIIEncoding))

# Started by Task Scheduler, pythonw.exe has no console and no standard
# streams: sys.stdout and sys.stderr are None, so the agent's log() would fail
# and nothing it says would be kept. This launcher points both at a log file
# before handing over to the normal `fleet agent` entry point.
Write-AsciiFile $Launcher @(
    '# fleet-mesh agent launcher for the scheduled task.',
    '# Written by deploy\install-agent.ps1; edits here are overwritten.',
    'import os',
    'import sys',
    '',
    'here = os.path.dirname(os.path.abspath(__file__))',
    'log = os.path.join(here, "agent.log")',
    'try:',
    '    if os.path.getsize(log) > 1000000:',
    '        os.replace(log, log + ".1")',
    'except OSError:',
    '    pass',
    'sys.stdout = sys.stderr = open(log, "a", buffering=1, encoding="utf-8", errors="replace")',
    'sys.path.insert(0, os.path.join(here, "app"))',
    '',
    'from fleetmesh.cli import main  # noqa: E402',
    '',
    'sys.exit(main(["agent"]))'
)

# --------------------------------------------------------------------------
Write-Step '[4/6] Enrolment ...'
$enrolledHub = ''
if (Test-Path -LiteralPath $Config) {
    try {
        $cfg = Get-Content -LiteralPath $Config -Raw | ConvertFrom-Json
        if ($cfg.hub -and $cfg.token) { $enrolledHub = [string]$cfg.hub }
    } catch {
        $enrolledHub = ''
    }
}
if ($enrolledHub -and -not $Reenroll) {
    Write-Step "  already enrolled with $enrolledHub; keeping its token"
    if ($Hub -and ($Hub.TrimEnd('/') -ne $enrolledHub)) {
        Write-Warning "that is not the -Hub given ($Hub). Pass -Reenroll to switch."
    }
} else {
    if (-not $Hub) { Stop-Install '-Hub is required to enrol' }
    if (-not $Fingerprint) { Stop-Install '-Fingerprint is required to enrol' }
    if (-not $env:FLEETMESH_ENROLL_TOKEN) {
        Stop-Install 'set $env:FLEETMESH_ENROLL_TOKEN first (it is read from the environment so it never appears on a command line)'
    }
    # Sessions call the CLI from Git Bash as well as PowerShell, and a path
    # with backslashes does not survive an unquoted bash command line.
    $cliPath = $BashWrapper -replace '\\', '/'
    $enrolArgs = @($FleetPy, 'enroll', '--hub', $Hub, '--fingerprint', $Fingerprint, '--cli', $cliPath)
    if ($Name) { $enrolArgs += @('--name', $Name.ToLower()) }
    # `fleet enroll` picks the token up from the inherited environment.
    & $Python @enrolArgs
    if ($LASTEXITCODE -ne 0) { Stop-Install 'enrolment failed (see the message above)' }
}

# --------------------------------------------------------------------------
Write-Step "[5/6] Registering and starting the scheduled task '$TaskName' ..."
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$action = New-ScheduledTaskAction -Execute $Pythonw -Argument ('"{0}"' -f $Launcher) -WorkingDirectory $StateDir
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
# Interactive, not "run whether logged on or not": the agent has to live in the
# user's own logon session to see their Claude Code processes, and this way no
# password is stored with the task.
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
# Task Scheduler's defaults would stop the agent after 72 hours and never start
# it on battery. One minute is the shortest restart interval it accepts.
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit (New-TimeSpan -Seconds 0)
try {
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Principal $principal `
        -Settings $settings -Description 'fleet-mesh machine agent (reports Claude Code sessions to the hub)' `
        -Force | Out-Null
} catch {
    Stop-Install ("could not register the scheduled task: {0}`n  If this is 'Access is denied', run this script once from an elevated PowerShell." -f $_.Exception.Message)
}
Start-ScheduledTask -TaskName $TaskName
Start-Sleep -Seconds 3
$state = (Get-ScheduledTask -TaskName $TaskName).State
if ($state -eq 'Running') {
    Write-Step '  ok    the agent task is running'
} else {
    Write-Warning "the task is '$state', not Running. See $StateDir\agent.log"
}

# --------------------------------------------------------------------------
if ($Hooks) {
    Write-Step '[6/6] Installing the mailbox hooks and checking the install ...'
    & $Python $FleetPy install-hooks
    if ($LASTEXITCODE -ne 0) { Stop-Install 'install-hooks failed (see the message above)' }
} else {
    Write-Step '[6/6] Checking the install (hooks not requested) ...'
}
& $Python $FleetPy doctor
$doctorExit = $LASTEXITCODE

Write-Host ''
Write-Host 'Done.'
Write-Host "  CLI       $Wrapper"
Write-Host "  log       $StateDir\agent.log"
Write-Host "  policy    $StateDir\policy.json   (sync-in and spawn are off unless set there)"
Write-Host "  task      Get-ScheduledTask $TaskName | Get-ScheduledTaskInfo"
if (-not $Hooks) {
    Write-Host "If 'transports' above says 'none enabled', mail cannot be delivered here until this is re-run with -Hooks."
}
exit $doctorExit
