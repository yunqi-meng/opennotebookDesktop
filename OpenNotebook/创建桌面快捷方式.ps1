# Creates "Open Notebook" shortcuts on the Desktop and in the Start Menu.
# Paths are resolved from this script's location, so re-run it after moving
# the portable folder.
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Definition
$target = Join-Path $root "OpenNotebook.exe"

if (-not (Test-Path $target)) {
    Write-Host "ERROR: OpenNotebook.exe not found next to this script." -ForegroundColor Red
    exit 1
}

$locations = @(
    [Environment]::GetFolderPath("Desktop"),
    [Environment]::GetFolderPath("Programs")
)

$shell = New-Object -ComObject WScript.Shell
foreach ($dir in $locations) {
    $lnkPath = Join-Path $dir "Open Notebook.lnk"
    $lnk = $shell.CreateShortcut($lnkPath)
    $lnk.TargetPath = $target
    $lnk.WorkingDirectory = $root
    $lnk.IconLocation = "$target,0"
    $lnk.Description = "Open Notebook"
    $lnk.Save()
    Write-Host "Created: $lnkPath"
}
Write-Host ""
Write-Host "Done. You can now pin Open Notebook to the taskbar / Start menu." -ForegroundColor Green
