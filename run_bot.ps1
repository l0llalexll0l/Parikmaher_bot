# Держит бота запущенным: если процесс упал — поднимает через 5 секунд.
# Запуск: powershell -ExecutionPolicy Bypass -File run_bot.ps1
$ErrorActionPreference = "Continue"
Set-Location $PSScriptRoot
$env:PYTHONIOENCODING = "utf-8"

while ($true) {
    $stamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    Add-Content -Path "watchdog.log" -Value "$stamp start bot.py" -Encoding UTF8

    $p = Start-Process -FilePath "python" -ArgumentList "bot.py" `
        -RedirectStandardOutput "bot.log" -RedirectStandardError "bot.err.log" `
        -NoNewWindow -Wait -PassThru

    $stamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    Add-Content -Path "watchdog.log" -Value "$stamp bot exited (code $($p.ExitCode)), restart in 5s" -Encoding UTF8
    Start-Sleep -Seconds 5
}
