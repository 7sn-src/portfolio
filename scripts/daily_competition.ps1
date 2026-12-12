# Daily competition snapshot: download the ranking export through your saved browser session, store it, rebuild the reports.
# Needs a prior `python bot.py --stocktrak-login`. If the download step cannot find the export control it stops with a message:
# export manually and run `python -m competition import-ranking <file>` instead.
Set-Location (Split-Path $PSScriptRoot -Parent)
$py = if (Test-Path .\.venv\Scripts\python.exe) { ".\.venv\Scripts\python.exe" } else { "python" }
& $py -m competition download-ranking
if ($LASTEXITCODE -ne 0) { Write-Host "Download failed (see message above); building the report from the data already stored."; }
& $py -m competition report
