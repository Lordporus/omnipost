# scripts/setup_scheduler.ps1
# Sets up Windows Scheduled Tasks for 100% unattended, silent OmniPost operation.
# Run from an elevated or standard PowerShell console.

$PythonExe = (Get-Command python).Source
$PythonWExe = Join-Path (Split-Path $PythonExe -Parent) "pythonw.exe"
if (-not (Test-Path $PythonWExe)) {
    $PythonWCmd = Get-Command pythonw -ErrorAction SilentlyContinue
    if ($PythonWCmd) {
        $PythonWExe = $PythonWCmd.Source
    } else {
        $PythonWExe = $PythonExe
    }
}

$RootPath = (Get-Item $PSScriptRoot).Parent.FullName
$OmnipostMarker = Join-Path $RootPath "omnipost.py"
$WorkDir = if (Test-Path $OmnipostMarker) { $RootPath } else { Join-Path $env:USERPROFILE ".omnipost" }
if (-not (Test-Path $WorkDir)) { New-Item -ItemType Directory -Force -Path $WorkDir | Out-Null }

Write-Host "Configuring OmniPost Silent Scheduled Tasks..." -ForegroundColor Cyan
Write-Host "PythonW: $PythonWExe"
Write-Host "WorkDir: $WorkDir"

# Explicit settings: silent execution, never wake laptop, skip missed slots when off/sleeping
$TaskSettings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$TaskSettings.WakeToRun = $false
$TaskSettings.StartWhenAvailable = $false

# Clean up legacy 17:00 daily slot if present
Unregister-ScheduledTask -TaskName "OmniPost-Slot-1700" -Confirm:$false -ErrorAction SilentlyContinue

# 1. Daily Morning Radar -> Telegram (Runs daily at 09:30 AM)
$RadarAction = New-ScheduledTaskAction -Execute $PythonWExe -Argument "-m omnipost.cli radar --per-platform 5 --limit 20 --max-age-days 3 --telegram" -WorkingDirectory $WorkDir
$RadarTrigger = New-ScheduledTaskTrigger -Daily -At "09:30"
Register-ScheduledTask -TaskName "OmniPost-DailyRadar" -Action $RadarAction -Trigger $RadarTrigger -Settings $TaskSettings -Description "Scans X, LinkedIn, Threads, and Bluesky for AI/automation leads and reply opportunities and sends a morning digest to Telegram" -Force

# 2. Daily Pipeline Task (Runs daily at 11:00 AM)
$DailyAction = New-ScheduledTaskAction -Execute $PythonWExe -Argument "-m scripts.pipeline" -WorkingDirectory $WorkDir
$DailyTrigger = New-ScheduledTaskTrigger -Daily -At "11:00"
Register-ScheduledTask -TaskName "OmniPost-DailyPipeline" -Action $DailyAction -Trigger $DailyTrigger -Settings $TaskSettings -Description "Silently harvests and prepares daily multi-platform content for OmniPost" -Force

# 3. Two Higher-Craft Daily Publishing Slots (13:00, 21:30)
$Slots = @("13:00", "21:30")
foreach ($Slot in $Slots) {
    $SlotTag = $Slot.Replace(":", "")
    $TaskName = "OmniPost-Slot-$SlotTag"
    $SlotAction = New-ScheduledTaskAction -Execute $PythonWExe -Argument "-m omnipost.cli post --slot $Slot" -WorkingDirectory $WorkDir
    $SlotTrigger = New-ScheduledTaskTrigger -Daily -At $Slot
    Register-ScheduledTask -TaskName $TaskName -Action $SlotAction -Trigger $SlotTrigger -Settings $TaskSettings -Description "Silently executes OmniPost $Slot slot across X, Bluesky, LinkedIn, and Threads" -Force
}

# 4. Weekly LinkedIn Poll Draft (Wednesdays at 17:00)
$PollAction = New-ScheduledTaskAction -Execute $PythonWExe -Argument "-m omnipost.cli poll --telegram" -WorkingDirectory $WorkDir
$PollTrigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Wednesday -At "17:00"
Register-ScheduledTask -TaskName "OmniPost-WeeklyPoll" -Action $PollAction -Trigger $PollTrigger -Settings $TaskSettings -Description "Generates the weekly 4-option LinkedIn Poll draft and sends it to Telegram for review" -Force

Write-Host "Silent scheduled tasks registered successfully!" -ForegroundColor Green
Write-Host "1. OmniPost-DailyRadar (Daily at 09:30)"
Write-Host "2. OmniPost-DailyPipeline (Daily at 11:00)"
foreach ($Slot in $Slots) {
    $SlotTag = $Slot.Replace(":", "")
    Write-Host "3. OmniPost-Slot-$SlotTag (Daily at $Slot)"
}
Write-Host "4. OmniPost-WeeklyPoll (Wednesdays at 17:00)"
