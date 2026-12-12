$ErrorActionPreference = 'Stop'
& (Join-Path $PSScriptRoot '../run.ps1') --backup
exit $LASTEXITCODE
