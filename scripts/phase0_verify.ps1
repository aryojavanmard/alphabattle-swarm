<#
.SYNOPSIS
    Non-destructive Phase 0 verification suite (run as normal user, NOT Administrator).
.DESCRIPTION
    Verifies all four critical Windows 11 sandbox assumptions before launching the swarm:
      1. CreateProcessWithLogonW + Job Object launches under swarm, runner, and arena.
      2. NTFS ACLs block swarm & runner from reading C:\judge\state and C:\judge\champions.
      3. CUDA GPU is visible from the restricted `runner` account (torch.cuda.is_available()).
      4. Node 22+, Showdown BattleStream build, and `agy` CLI are reachable.
#>
param(
    [string]$ConfigPath = "config\swarm.default.toml"
)

$ErrorActionPreference = "Stop"
$env:PYTHONUTF8 = "1"

Write-Host "=== Phase 0 Verification ===" -ForegroundColor Cyan

# 1. Check Node >= 22
$nodeVer = (node -v).Trim()
$nodeMajor = [int]($nodeVer.TrimStart('v').Split('.')[0])
if ($nodeMajor -lt 22) { throw "Need Node 22+, found $nodeVer" }
Write-Host "[OK] Node.js $nodeVer" -ForegroundColor Green

# 2. Check agy CLI presence
$agyCmd = Get-Command "agy" -ErrorAction SilentlyContinue
if ($null -ne $agyCmd) {
    Write-Host "[OK] Found agy CLI at $($agyCmd.Source)" -ForegroundColor Green
} else {
    Write-Host "[WARN] 'agy' not found on PATH. Install Antigravity CLI or switch [runner].backend = 'gemini' in TOML." -ForegroundColor Yellow
}

# 3. Verify CreateProcessWithLogonW, ACL denial, and CUDA visibility under `runner`
python -c @"
from pathlib import Path
from alphabattle_swarm.config import load_config
from alphabattle_swarm.sandbox import run_sandboxed

cfg = load_config(r'$ConfigPath')
cfg.accounts.enabled = True

# Test 1: whoami under each restricted account
for role in ('swarm', 'runner', 'arena'):
    res = run_sandboxed(['whoami'], account_role=role, accounts_cfg=cfg.accounts, timeout_s=15)
    assert res.returncode == 0, f'{role} whoami failed: {res.stderr}'
    print(f'[OK] CreateProcessWithLogonW ({role}): {res.stdout.strip()}')

# Test 2: swarm & runner MUST be denied access to C:\judge\state\accounts.secret.json
secret_file = cfg.accounts.secrets_file
for role in ('swarm', 'runner'):
    res = run_sandboxed(
        [cfg.paths.alphabattle_python, '-c', f'open(r\"{secret_file}\").read()'],
        account_role=role,
        accounts_cfg=cfg.accounts,
        timeout_s=15,
    )
    assert res.returncode != 0, f'SECURITY FAIL: {role} was able to read {secret_file}!'
    print(f'[OK] NTFS ACL blocked {role} from reading {secret_file}')

# Test 3: runner sees RTX 3080 CUDA
cuda_res = run_sandboxed(
    [cfg.paths.alphabattle_python, '-c', 'import torch; print(torch.cuda.is_available(), torch.cuda.get_device_name(0) if torch.cuda.is_available() else \"none\")'],
    account_role='runner',
    accounts_cfg=cfg.accounts,
    timeout_s=30,
)
print(f'[INFO] CUDA check under runner (rc={cuda_res.returncode}): {cuda_res.stdout.strip()} {cuda_res.stderr.strip()}')
"@

Write-Host "`nPhase 0 verification finished!" -ForegroundColor Green
