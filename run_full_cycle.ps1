[CmdletBinding()]
param(
    [ValidateSet('Existing', 'Clone', 'Both')]
    [string]$Mode = 'Clone',
    [ValidateSet('Core', 'Full')]
    [string]$Scope = 'Full',
    [switch]$Apply,
    [switch]$AllowIncidents,
    [string]$DvcStore,
    [string]$PythonExe
)

$ErrorActionPreference = 'Stop'
$Cycle = Join-Path $PSScriptRoot 'scripts\local_cycle.py'
$Options = @('run', '--mode', $Mode.ToLowerInvariant(), '--scope', $Scope.ToLowerInvariant())
if ($Apply) { $Options += '--apply' }
if ($AllowIncidents) { $Options += '--allow-incidents' }
if ($DvcStore) { $Options += @('--store', (Resolve-Path -LiteralPath $DvcStore).Path) }

$LocalPython = Join-Path $HOME 'AppData\Local\Programs\Python\Python312\python.exe'
if (!$PythonExe -and (Test-Path -LiteralPath $LocalPython -PathType Leaf)) {
    $PythonExe = $LocalPython
}
if ($PythonExe) {
    & $PythonExe -B $Cycle @Options
} else {
    & py -3.12 -B $Cycle @Options
}
if ($LASTEXITCODE -ne 0) { throw "Local cycle stopped (exit $LASTEXITCODE)." }
