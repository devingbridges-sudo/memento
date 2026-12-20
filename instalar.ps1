$ErrorActionPreference = 'Stop'

Write-Host '=== Memento Installer ===' -ForegroundColor Cyan

function Find-Python311 {
    $candidates = @(
        @{ Exe = 'py'; Args = @('-3.13') },
        @{ Exe = 'py'; Args = @('-3.12') },
        @{ Exe = 'py'; Args = @('-3.11') },
        @{ Exe = 'py'; Args = @('-3') },
        @{ Exe = 'python'; Args = @() }
    )
    foreach ($cand in $candidates) {
        $cmd = Get-Command $cand.Exe -ErrorAction SilentlyContinue
        if (-not $cmd) { continue }
        try {
            $ver = & $cand.Exe @($cand.Args + @('-c', 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')) 2>$null
            if ($LASTEXITCODE -eq 0 -and $ver -match '^(\d+)\.(\d+)$') {
                $maj = [int]$Matches[1]
                $min = [int]$Matches[2]
                if ($maj -gt 3 -or ($maj -eq 3 -and $min -ge 11)) {
                    return @{ Exe = $cand.Exe; Args = $cand.Args; Version = $ver.Trim() }
                }
            }
        } catch {
            continue
        }
    }
    throw 'Python 3.11 or newer is required in PATH (https://www.python.org/downloads/).'
}

$py = Find-Python311
Write-Host ("Detected Python: {0}" -f $py.Version) -ForegroundColor Green

$venvDir = Join-Path $PSScriptRoot '.venv'
$venvPython = Join-Path $venvDir 'Scripts\python.exe'
$venvPythonw = Join-Path $venvDir 'Scripts\pythonw.exe'

if (-not (Test-Path -LiteralPath $venvPython)) {
    Write-Host 'Creating virtual environment (.venv)...'
    & $py.Exe @($py.Args + @('-m', 'venv', $venvDir))
    if ($LASTEXITCODE -ne 0) { throw 'Failed to create virtual environment.' }
}

Write-Host 'Installing dependencies...'
& $venvPython -m pip install --upgrade --quiet pip
& $venvPython -m pip install -r (Join-Path $PSScriptRoot 'requirements.txt')
if ($LASTEXITCODE -ne 0) { throw 'Failed to install dependencies.' }

Write-Host 'Checking MCP server and SQLite FTS5...'
& $venvPython (Join-Path $PSScriptRoot 'server.py') --desktop --check | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'MCP server verification failed.' }

$shortcutScript = Join-Path $PSScriptRoot 'crear-acceso.ps1'
if (Test-Path -LiteralPath $shortcutScript) {
    try {
        $lnk = & $shortcutScript
        Write-Host ("Desktop shortcut ready: {0}" -f $lnk) -ForegroundColor Green
    } catch {
        Write-Host ("Shortcut warning: {0}" -f $_.Exception.Message) -ForegroundColor Yellow
    }
}

Write-Host ''
Write-Host 'MCP configuration (paste into Antigravity / Claude Code / Codex):' -ForegroundColor Cyan
& $venvPython (Join-Path $PSScriptRoot 'server.py') --desktop --print-config

Write-Host ''
Write-Host 'Tip: English is the default. Switch to Spanish anytime via the EN/ES button in the sidebar or --lang es.' -ForegroundColor DarkGray
Write-Host ''
$answer = Read-Host 'Open Memento now? (Y/n)'
if ([string]::IsNullOrWhiteSpace($answer) -or $answer -match '^[yYsS]') {
    Start-Process -FilePath $venvPythonw -ArgumentList ('"' + (Join-Path $PSScriptRoot 'desktop.py') + '"') -WorkingDirectory $PSScriptRoot
}
