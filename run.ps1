# Запуск бота: .\run.ps1
# Читает .env рядом, затем запускает bot.py

$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $here

if (Test-Path ".env") {
    Get-Content ".env" -Encoding UTF8 | ForEach-Object {
        $line = $_.Trim()
        if ($line -and -not $line.StartsWith("#") -and $line.Contains("=")) {
            $i = $line.IndexOf("=")
            $k = $line.Substring(0, $i).Trim()
            $v = $line.Substring($i + 1).Trim()
            Set-Item -Path "env:$k" -Value $v
        }
    }
}

Write-Host "Запускаю бота Марии..." -ForegroundColor Cyan
python bot.py
