$ErrorActionPreference = 'Stop'
$desktop = [Environment]::GetFolderPath('DesktopDirectory')
if (-not $desktop -or -not (Test-Path -LiteralPath $desktop -PathType Container)) {
    throw 'No se pudo localizar el Escritorio de Windows.'
}

$python = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '.venv/Scripts/pythonw.exe')).Path
$application = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot 'desktop.py')).Path
$icon = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot 'memoria.ico')).Path
$destination = Join-Path $desktop 'Memento.lnk'
$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($destination)
$arguments = '"' + $application + '"'
if ((Test-Path -LiteralPath $destination) -and
    ($shortcut.TargetPath -ne $python -or $shortcut.Arguments -ne $arguments)) {
    throw "Ya existe otro acceso directo en $destination."
}

$shortcut.TargetPath = $python
$shortcut.Arguments = $arguments
$shortcut.WorkingDirectory = $PSScriptRoot
$shortcut.IconLocation = "$icon,0"
$shortcut.Description = 'Proyectos, notas y acceso a la memoria compartida'
$shortcut.Save()
$result = $shell.CreateShortcut($destination)
if ($result.TargetPath -ne $python -or $result.Arguments -ne $arguments -or
    $result.IconLocation -notmatch [regex]::Escape($icon)) {
    throw 'No se pudo verificar el acceso directo.'
}
Write-Output $destination
