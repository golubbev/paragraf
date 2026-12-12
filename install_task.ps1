param([string]$TaskName = 'StudyTelegramBot', [pscredential]$Credential)
$ErrorActionPreference = 'Stop'
$tzIdentity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
$tzPrincipal = [System.Security.Principal.WindowsPrincipal]::new($tzIdentity)
if (-not $tzPrincipal.IsInRole([System.Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Регистрация задания при старте Windows требует PowerShell от имени администратора.'
}
$tzRun = Join-Path $PSScriptRoot 'run.ps1'
if (-not (Test-Path -LiteralPath (Join-Path $PSScriptRoot '.venv/Scripts/python.exe'))) { throw 'Сначала запустите setup.ps1' }
$tzArguments = "-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File ""$tzRun"""
$tzAction = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $tzArguments -WorkingDirectory $PSScriptRoot
$tzTrigger = New-ScheduledTaskTrigger -AtStartup
$tzOptions = New-ScheduledTaskSettingsSet -RestartCount 60 -RestartInterval (New-TimeSpan -Minutes 2) -StartWhenAvailable -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
if ($Credential) {
    Register-ScheduledTask -TaskName $TaskName -Action $tzAction -Trigger $tzTrigger -Settings $tzOptions -User $Credential.UserName -Password $Credential.GetNetworkCredential().Password -RunLevel Limited -ErrorAction Stop | Out-Null
} else {
    $tzTaskPrincipal = New-ScheduledTaskPrincipal -UserId $tzIdentity.Name -LogonType S4U -RunLevel Limited
    Register-ScheduledTask -TaskName $TaskName -Action $tzAction -Trigger $tzTrigger -Settings $tzOptions -Principal $tzTaskPrincipal -ErrorAction Stop | Out-Null
}
Get-ScheduledTask -TaskName $TaskName | Select-Object TaskName, State
