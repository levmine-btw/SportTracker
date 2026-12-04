[CmdletBinding()]
param(
    [string]$ProjectRoot = (Split-Path -Parent (Split-Path -Parent $PSScriptRoot)),
    [string]$TaskUser = [Security.Principal.WindowsIdentity]::GetCurrent().Name,
    [switch]$ExportOnly,
    [string]$OutputDirectory
)
$ErrorActionPreference = 'Stop'
$ProjectRoot = (Resolve-Path -LiteralPath $ProjectRoot).Path
$python = Join-Path $ProjectRoot '.venv\Scripts\python.exe'
$pythonw = Join-Path $ProjectRoot '.venv\Scripts\pythonw.exe'
$entryScript = Join-Path $ProjectRoot 'scripts\windows\run.pyw'
foreach ($required in @($python, $pythonw, $entryScript)) {
    if (-not (Test-Path -LiteralPath $required -PathType Leaf)) { throw "Missing project file: $required" }
}
$hours = & $python -m sporttracker --root $ProjectRoot interval
if ($LASTEXITCODE -ne 0 -or $hours -notmatch '^(?:[1-9]|1[0-9]|2[0-4])$') { throw 'Invalid check interval' }
if (-not $OutputDirectory) { $OutputDirectory = Join-Path $ProjectRoot 'data\tasks' }
New-Item -ItemType Directory -Path $OutputDirectory -Force | Out-Null
$commandXml = [Security.SecurityElement]::Escape($pythonw)
$rootXml = [Security.SecurityElement]::Escape($ProjectRoot)
$userXml = [Security.SecurityElement]::Escape($TaskUser)
$scriptXml = [Security.SecurityElement]::Escape($entryScript)

foreach ($action in @('bot', 'scan')) {
    $name = if ($action -eq 'bot') { 'SportTracker-Bot' } else { 'SportTracker-Scan' }
    $trigger = '<BootTrigger><Enabled>true</Enabled><Delay>PT30S</Delay></BootTrigger>'
    $executionLimit = 'PT0S'
    $multipleInstances = if ($action -eq 'scan') { 'Queue' } else { 'IgnoreNew' }
    $restartInterval = 'PT2M'
    if ($action -eq 'scan') {
      $wakeQuery = @'
<QueryList>
  <Query Id="0" Path="System">
    <Select Path="System">*[System[Provider[@Name='Microsoft-Windows-Power-Troubleshooter'] and EventID=1]]</Select>
    <Select Path="System">*[System[Provider[@Name='Microsoft-Windows-Kernel-Power'] and EventID=507]]</Select>
  </Query>
</QueryList>
'@
        $subscriptionXml = [Security.SecurityElement]::Escape($wakeQuery)
        $trigger = @"
<BootTrigger><Repetition><Interval>PT$($hours)H</Interval><StopAtDurationEnd>false</StopAtDurationEnd></Repetition><Enabled>true</Enabled><Delay>PT1M</Delay></BootTrigger>
<EventTrigger><Enabled>true</Enabled><Subscription>$subscriptionXml</Subscription><Delay>PT1M</Delay></EventTrigger>
"@
        $executionLimit = 'PT90M'
        $restartInterval = 'PT10M'
    }
    $content = @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>SportTracker $action</Description></RegistrationInfo>
  <Triggers>$trigger</Triggers>
  <Principals><Principal id="SportTracker"><UserId>$userXml</UserId><LogonType>Password</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>$multipleInstances</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Hidden>true</Hidden>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>$executionLimit</ExecutionTimeLimit>
    <RestartOnFailure><Interval>$restartInterval</Interval><Count>3</Count></RestartOnFailure>
  </Settings>
  <Actions Context="SportTracker">
    <Exec><Command>$commandXml</Command><Arguments>&quot;$scriptXml&quot; $action</Arguments><WorkingDirectory>$rootXml</WorkingDirectory></Exec>
  </Actions>
</Task>
"@
    $content | Set-Content -LiteralPath (Join-Path $OutputDirectory "$name.xml") -Encoding Unicode
}
if ($ExportOnly) { return }

$principal = [Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Run PowerShell as administrator to register boot tasks.'
}
$credential = Get-Credential -UserName $TaskUser -Message 'Account for unattended SportTracker tasks'
if ($null -eq $credential) { throw 'Task credentials were not provided.' }
foreach ($name in @('SportTracker-Bot', 'SportTracker-Scan')) {
    $xml = Get-Content -Raw -LiteralPath (Join-Path $OutputDirectory "$name.xml")
    Register-ScheduledTask -TaskName $name -Xml $xml -User $credential.UserName -Password ($credential.GetNetworkCredential().Password) -Force | Out-Null
}
