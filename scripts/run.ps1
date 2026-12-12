# Runs the bot and restarts it if it crashes. Stops on configuration errors (exit code 2).
Set-Location (Split-Path $PSScriptRoot -Parent)
while ($true) {
    & .\.venv\Scripts\python.exe bot.py
    if ($LASTEXITCODE -eq 2) { Write-Host "Configuration error - fix .env and start again."; break }
    if ($LASTEXITCODE -eq 0) { break }
    Write-Host "Bot exited with code $LASTEXITCODE; restarting in 15s..."
    Start-Sleep -Seconds 15
}
