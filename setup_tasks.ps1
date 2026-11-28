# Registers three Windows Task Scheduler jobs: price checks at 09:00 and 19:00,
# plus a Telegram inbox check every 10 minutes (so you can add products by chatting).
# Run once from PowerShell inside this folder:  .\setup_tasks.ps1
$ErrorActionPreference = "Stop"
$dir = $PSScriptRoot
$py  = Join-Path $dir ".venv\Scripts\pythonw.exe"   # pythonw = no console window
if (-not (Test-Path $py)) {
    throw "Create the virtualenv first: python -m venv .venv ; .\.venv\Scripts\pip install -r requirements.txt"
}

$action   = New-ScheduledTaskAction -Execute $py -Argument "`"$dir\price_agent.py`"" -WorkingDirectory $dir
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries `
            -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 10) `
            -MultipleInstances IgnoreNew

foreach ($job in @(@{Name="PriceAgent-Morning"; At="09:00"}, @{Name="PriceAgent-Evening"; At="19:00"})) {
    $trigger = New-ScheduledTaskTrigger -Daily -At $job.At
    Register-ScheduledTask -TaskName $job.Name -Action $action -Trigger $trigger `
        -Settings $settings -Description "Price tracking agent" -Force | Out-Null
    Write-Host "Registered $($job.Name) at $($job.At)"
}
# Telegram inbox: a few-second run every 10 minutes, no always-on process.
$inboxAction  = New-ScheduledTaskAction -Execute $py -Argument "`"$dir\price_agent.py`" --inbox" -WorkingDirectory $dir
$inboxTrigger = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 10) `
                -RepetitionDuration (New-TimeSpan -Days 3650)
Register-ScheduledTask -TaskName "PriceAgent-Inbox" -Action $inboxAction -Trigger $inboxTrigger `
    -Settings $settings -Description "Price agent: read Telegram messages" -Force | Out-Null
Write-Host "Registered PriceAgent-Inbox (every 10 minutes)"

Write-Host "Test now with: Start-ScheduledTask -TaskName PriceAgent-Morning ; then check price_agent.log"
