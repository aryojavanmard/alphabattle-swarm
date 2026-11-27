<#
.SYNOPSIS
    Phase 0 Windows 11 setup for the AlphaBattle HDE v3 Research Swarm.
    Run ONCE in an elevated (Administrator) Windows PowerShell prompt.

.DESCRIPTION
    1. Creates three restricted standard local Windows accounts: swarm, runner, arena.
    2. Saves their random passwords ONLY in C:\judge\state\accounts.secret.json (Aryo-only ACL).
    3. Creates C:\judge (sealed judge/supervisor/state/champions) and C:\swarm (worktrees/artifacts)
       with strict NTFS ACL isolation enforced by Windows itself.
    4. Clones/updates a local mirror of aryojavanmard/alphabattle into C:\swarm\alphabattle.git.
#>
param(
    [string]$HumanUser = $env:USERNAME,
    [string]$AlphaBattleRepo = "C:\Users\Aryo\alphabattle",
    [string]$JudgeRoot = "C:\judge",
    [string]$SwarmRoot = "C:\swarm"
)

$ErrorActionPreference = "Stop"

# Verify elevated prompt
$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw "Run scripts\phase0_windows_setup.ps1 in an Administrator PowerShell window."
}

function New-StrongPassword {
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    $bytes = New-Object byte[] 24
    $rng.GetBytes($bytes)
    return "Ab!" + [Convert]::ToBase64String($bytes).Replace("/", "A").Replace("+", "b")
}

$accounts = @("swarm", "runner", "arena")
$secrets = @{}

foreach ($acct in $accounts) {
    $pw = New-StrongPassword
    $secPw = ConvertTo-SecureString $pw -AsPlainText -Force
    $existing = Get-LocalUser -Name $acct -ErrorAction SilentlyContinue
    if ($null -eq $existing) {
        Write-Host "Creating restricted local account '$acct'..." -ForegroundColor Cyan
        New-LocalUser -Name $acct -Password $secPw -PasswordNeverExpires -UserMayNotChangePassword -Description "AlphaBattle swarm sandbox ($acct)" | Out-Null
    } else {
        Write-Host "Rotating password for existing local account '$acct'..." -ForegroundColor Yellow
        Set-LocalUser -Name $acct -Password $secPw
    }
    # Ensure NOT in Administrators group
    Remove-LocalGroupMember -Group "Administrators" -Member $acct -ErrorAction SilentlyContinue
    $secrets[$acct] = $pw
}

# Create folder hierarchy
$dirs = @(
    $JudgeRoot,
    "$JudgeRoot\src",
    "$JudgeRoot\state",
    "$JudgeRoot\champions",
    "$JudgeRoot\logs",
    $SwarmRoot,
    "$SwarmRoot\worktrees",
    "$SwarmRoot\artifacts"
)
foreach ($d in $dirs) {
    New-Item -ItemType Directory -Force -Path $d | Out-Null
}

# Helper to lock down ACLs (disable inheritance, strip Users/Everyone)
function Set-StrictAcl {
    param([string]$Path, [string[]]$Grants)
    icacls $Path /inheritance:r | Out-Null
    icacls $Path /grant:r "SYSTEM:(OI)(CI)F" "${HumanUser}:(OI)(CI)F" | Out-Null
    foreach ($g in $Grants) {
        icacls $Path /grant:r $g | Out-Null
    }
}

Write-Host "Applying NTFS ACL isolation..." -ForegroundColor Cyan
# Sealed judge/supervisor/state/logs: Human + SYSTEM ONLY (swarm/runner/arena CANNOT open!)
Set-StrictAcl -Path $JudgeRoot -Grants @()
Set-StrictAcl -Path "$JudgeRoot\src" -Grants @()
Set-StrictAcl -Path "$JudgeRoot\state" -Grants @()
Set-StrictAcl -Path "$JudgeRoot\logs" -Grants @()

# Champions folder: arena needs read/execute during SPRT, swarm & runner get ZERO access!
Set-StrictAcl -Path "$JudgeRoot\champions" -Grants @("arena:(OI)(CI)RX")

# Swarm shared root: swarm edits worktrees, runner executes & writes artifacts
Set-StrictAcl -Path $SwarmRoot -Grants @("swarm:(OI)(CI)RX", "runner:(OI)(CI)RX")
Set-StrictAcl -Path "$SwarmRoot\worktrees" -Grants @("swarm:(OI)(CI)M", "runner:(OI)(CI)RX")
Set-StrictAcl -Path "$SwarmRoot\artifacts" -Grants @("runner:(OI)(CI)M", "swarm:(OI)(CI)RX")

# Write secret passwords inside Human-only C:\judge\state
$secretPath = "$JudgeRoot\state\accounts.secret.json"
($secrets | ConvertTo-Json) | Set-Content -Path $secretPath -Encoding UTF8
icacls $secretPath /inheritance:r /grant:r "SYSTEM:F" "${HumanUser}:F" | Out-Null

# Create local bare mirror of AlphaBattle so worktrees branch cleanly without touching Aryo's checkout
$mirrorPath = "$SwarmRoot\alphabattle.git"
if (Test-Path $AlphaBattleRepo) {
    if (-not (Test-Path $mirrorPath)) {
        Write-Host "Cloning bare mirror of $AlphaBattleRepo -> $mirrorPath ..." -ForegroundColor Cyan
        git clone --bare $AlphaBattleRepo $mirrorPath
    } else {
        Write-Host "Updating bare mirror $mirrorPath ..." -ForegroundColor Cyan
        git -C $mirrorPath fetch origin "+refs/heads/*:refs/heads/*"
    }
    Set-StrictAcl -Path $mirrorPath -Grants @("swarm:(OI)(CI)M", "runner:(OI)(CI)RX")
} else {
    Write-Host "[WARN] $AlphaBattleRepo not found; clone it and run git clone --bare into $mirrorPath later." -ForegroundColor Yellow
}

Write-Host "`nPhase 0 Windows isolation setup complete!" -ForegroundColor Green
Write-Host "Next step (as normal user $HumanUser, non-elevated): .\scripts\phase0_verify.ps1" -ForegroundColor Green
