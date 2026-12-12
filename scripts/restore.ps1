param([Parameter(Mandatory)][string]$BackupPath)
$ErrorActionPreference = 'Stop'
$tzResolved = (Resolve-Path -LiteralPath $BackupPath).Path
& (Join-Path $PSScriptRoot '../run.ps1') --restore $tzResolved
exit $LASTEXITCODE
