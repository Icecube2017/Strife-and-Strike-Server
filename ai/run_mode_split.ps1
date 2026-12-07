#requires -Version 7
<#
.SYNOPSIS
Train team-only / ffa-only specialists plus a mixed control, then compare them
per mode on one frozen development suite.

.DESCRIPTION
All variants warm-start from the same shared checkpoint, so the comparison
isolates the episode mix rather than the initialization.  The suite is prepared
once from the shared baseline run, which is also the frozen snapshot opponent.

Run from the repository root.  Training and parallel evaluation write under
ai/runs and ai/reports; if the local sandbox blocks those writes, run this
script in a session with full file access.

.EXAMPLE
./ai/run_mode_split.ps1 -PlanOnly
./ai/run_mode_split.ps1 -Steps 30000 -Workers 4
#>
[CmdletBinding()]
param(
    [int]$Steps = 30000,
    [int]$Workers = 4,
    [string]$BaseConfig = 'ai/generated/curricula/composable-official.json',
    [string]$BaseRun = 'ai/runs/composable-official-1024-v1.1',
    [string]$ConfigDir = 'mode-split/configs',
    [string]$RunRoot = 'ai/runs/mode-split',
    [string]$ReportDir = 'ai/reports/mode-split',
    [string]$Suite = 'mode-split/screening/official-v1',
    [switch]$SkipTraining,
    [switch]$SkipEvaluation,
    [switch]$PlanOnly
)

$ErrorActionPreference = 'Stop'
$repo = (Get-Location).Path
$env:PYTHONPATH = Join-Path $repo 'ai/src'
$shim = Join-Path $repo 'mode-split/shim'
if (Test-Path (Join-Path $shim 'sitecustomize.py')) {
    $env:PYTHONPATH = "$shim;$env:PYTHONPATH"
}

if (-not $PlanOnly) {
    New-Item -ItemType Directory -Force -Path $ReportDir | Out-Null
}

function Invoke-Step {
    param(
        [Parameter(Mandatory)][string]$Name,
        [Parameter(Mandatory)][string[]]$Arguments
    )
    $log = Join-Path $ReportDir "$Name.log"
    Write-Host "==> $Name"
    Write-Host "    python $($Arguments -join ' ')"
    if ($PlanOnly) { return }
    & python @Arguments *> $log
    if ($LASTEXITCODE -ne 0) {
        throw "$Name failed with exit code $LASTEXITCODE; see $log"
    }
}

function Get-LatestModel {
    param([Parameter(Mandatory)][string]$RunPath)
    $latest = Get-Content (Join-Path $RunPath 'latest.json') -Raw | ConvertFrom-Json
    return (Join-Path $RunPath $latest.model)
}

Invoke-Step -Name 'prepare-configs' -Arguments @(
    'ai/mode_split.py', 'prepare',
    '--base-config', $BaseConfig,
    '--base-run', $BaseRun,
    '--out', $ConfigDir,
    '--steps', "$Steps"
)

$manifestPath = Join-Path $ConfigDir 'manifest.json'
if ($PlanOnly -and -not (Test-Path $manifestPath)) {
    $latest = Get-Content (Join-Path $BaseRun 'latest.json') -Raw | ConvertFrom-Json
    $checkpoint = Join-Path $BaseRun $latest.model
} else {
    $checkpoint = (Get-Content $manifestPath -Raw | ConvertFrom-Json).baseCheckpoint
}

if (-not (Test-Path (Join-Path $Suite 'manifest.json'))) {
    Invoke-Step -Name 'prepare-suite' -Arguments @(
        'ai/src/sns_ai/screening.py', 'prepare',
        '--run', $BaseRun,
        '--out', $Suite
    )
}

$variants = @('mode-team', 'mode-ffa', 'mixed-control')
$models = [ordered]@{ baseline = $checkpoint }

if (-not $SkipTraining) {
    foreach ($name in $variants) {
        $out = Join-Path $RunRoot "$name-$Steps"
        if (Test-Path $out) {
            if (-not (Test-Path (Join-Path $out 'latest.json'))) {
                throw "Incomplete run directory has no latest.json: $out; remove it and retry"
            }
            Write-Host "==> skip existing $name run: $out"
            continue
        }
        Invoke-Step -Name "$name-train" -Arguments @(
            '-m', 'sns_ai.train',
            '--config', (Join-Path $ConfigDir "$name.json"),
            '--warm-start', $checkpoint,
            '--steps', "$Steps",
            '--out', $out
        )
    }
}

foreach ($name in $variants) {
    $run = Join-Path $RunRoot "$name-$Steps"
    if (Test-Path (Join-Path $run 'latest.json')) {
        $models["candidate-$name"] = Get-LatestModel $run
    }
}

if (-not $SkipEvaluation) {
    $screen = Join-Path $Suite 'screen.json'
    foreach ($key in @($models.Keys)) {
        $report = Join-Path $ReportDir "$key.json"
        if (Test-Path $report) {
            Write-Host "==> skip existing evaluation: $report"
            continue
        }
        $progress = Join-Path $ReportDir "$key.progress.json"
        if (Test-Path $progress) {
            throw "Evaluation progress exists without a final report: $progress; add --resume or remove it"
        }
        Invoke-Step -Name "$key-eval" -Arguments @(
            '-m', 'sns_ai.evaluate',
            '--model', $models[$key],
            '--opponent-model', $checkpoint,
            '--suite', $screen,
            '--out', $report,
            '--workers', "$Workers",
            '--worker-threads', '1'
        )
    }

    $comparisons = @()
    foreach ($name in $variants) {
        $candidate = Join-Path $ReportDir "candidate-$name.json"
        if (-not (Test-Path $candidate)) { continue }
        $out = Join-Path $ReportDir "$name-comparison.json"
        if (Test-Path $out) {
            $comparisons += $out
            continue
        }
        Invoke-Step -Name "$name-compare" -Arguments @(
            'ai/src/sns_ai/screening.py', 'compare',
            '--suite', $Suite,
            '--stage', 'screen',
            '--candidate', $candidate,
            '--baseline', (Join-Path $ReportDir 'baseline.json'),
            '--opponent', $checkpoint,
            '--out', $out
        )
        $comparisons += $out
    }
    if ($comparisons.Count -gt 0) {
        Invoke-Step -Name 'report' -Arguments (@('ai/mode_split.py', 'report') + $comparisons)
    }
}

Write-Host 'Done. Compare each specialist mode row with the control and check the other mode rows for regression.'
