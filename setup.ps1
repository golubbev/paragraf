param([switch]$SkipEnv)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
function Invoke-Checked {
    param([string]$Program, [string[]]$Arguments)
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Команда $Program завершилась с кодом $LASTEXITCODE" }
}
if (-not (Test-Path -LiteralPath '.venv/Scripts/python.exe')) {
    if (Get-Command py -ErrorAction SilentlyContinue) {
        Invoke-Checked py @('-3.12', '-m', 'venv', '.venv')
    } else {
        Invoke-Checked python @('-m', 'venv', '.venv')
    }
}
$tzPython = '.venv/Scripts/python.exe'
Invoke-Checked $tzPython @('-c', 'import sys; sys.exit(sys.version_info[:2] != (3, 12))')
& $tzPython -c "import importlib.util,sys; sys.exit(importlib.util.find_spec('pip') is None)"
if ($LASTEXITCODE -ne 0) { Invoke-Checked $tzPython @('-X','utf8','-m','ensurepip') }
Invoke-Checked $tzPython @('-X','utf8','-m', 'pip', 'install', '--quiet','--progress-bar','off','--disable-pip-version-check', '--require-hashes', '--only-binary=:all:', '--no-binary=pyaes', '-r', 'requirements.lock')
if (-not $SkipEnv -and -not (Test-Path -LiteralPath '.env')) {
    Copy-Item -LiteralPath '.env.example' -Destination '.env'
}
[IO.Directory]::CreateDirectory((Join-Path $PSScriptRoot 'data')) | Out-Null
$tzAccount = [System.Security.Principal.WindowsIdentity]::GetCurrent().User
function Set-PrivateAcl {
    param([string]$Path, [switch]$Directory)
    $tzTarget = (Resolve-Path -LiteralPath $Path).Path
    $tzScope = [System.Security.AccessControl.AccessControlSections]::Access
    $tzInheritance = 'None'
    if ($Directory) {
        $tzAcl = [IO.Directory]::GetAccessControl($tzTarget, $tzScope)
        $tzInheritance = 'ContainerInherit, ObjectInherit'
    } else {
        $tzAcl = [IO.File]::GetAccessControl($tzTarget, $tzScope)
    }
    $tzAcl.SetAccessRuleProtection($true, $false)
    foreach ($tzRule in @($tzAcl.Access)) { $tzAcl.RemoveAccessRuleSpecific($tzRule) }
    $tzAcl.SetAccessRule([System.Security.AccessControl.FileSystemAccessRule]::new(
        $tzAccount, 'FullControl', $tzInheritance, 'None', 'Allow'))
    if ($Directory) { [IO.Directory]::SetAccessControl($tzTarget, $tzAcl) }
    else { [IO.File]::SetAccessControl($tzTarget, $tzAcl) }
}
if (Test-Path -LiteralPath '.env') { Set-PrivateAcl -Path '.env' }
Set-PrivateAcl -Path 'data' -Directory
Invoke-Checked $tzPython @('-X','utf8','-m', 'app', '--check')
