[CmdletBinding()]
param(
    [switch]$Apply,
    [string]$PythonExe
)

$ErrorActionPreference = 'Stop'
$Cycle = Join-Path $PSScriptRoot 'scripts\local_cycle.py'
$Options = @('cleanup')
if ($Apply) { $Options += '--apply' }

$LocalPython = Join-Path $HOME 'AppData\Local\Programs\Python\Python312\python.exe'
if (!$PythonExe -and (Test-Path -LiteralPath $LocalPython -PathType Leaf)) {
    $PythonExe = $LocalPython
}
if ($PythonExe) {
    & $PythonExe -B $Cycle @Options
} else {
    & py -3.12 -B $Cycle @Options
}
if ($LASTEXITCODE -ne 0) { throw "Cleanup stopped (exit $LASTEXITCODE)." }
