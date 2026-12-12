$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$tzPython = Join-Path $PSScriptRoot '.venv/Scripts/python.exe'
if (-not (Test-Path -LiteralPath $tzPython)) { throw 'Запустите setup.ps1' }
& $tzPython -X utf8 -m app @args
exit $LASTEXITCODE
