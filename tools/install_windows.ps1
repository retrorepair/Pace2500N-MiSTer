# Installs or updates Pace Channel Builder for the current Windows user. No admin rights needed.
# An existing installation is updated where it is; settings, line-ups and media are not touched.
param([string]$Target, [switch]$NoStart)
$ErrorActionPreference = 'Stop'
$source = Join-Path $PSScriptRoot 'PaceChannelBuilder'
$exe = 'PaceChannelBuilder.exe'
if (-not (Test-Path -LiteralPath (Join-Path $source $exe))) { throw 'Extract the whole ZIP first, then run the installer from the extracted folder.' }
$shell = New-Object -ComObject WScript.Shell
$links = @((Join-Path ([Environment]::GetFolderPath('Desktop')) 'Pace Channel Builder.lnk'),
           (Join-Path ([Environment]::GetFolderPath('Programs')) 'Pace Channel Builder.lnk'))
if (-not $Target) {
    foreach ($link in $links) {
        if (Test-Path -LiteralPath $link) {
            $old = $shell.CreateShortcut($link).TargetPath
            if ($old -and (Split-Path $old -Leaf) -eq $exe -and (Test-Path -LiteralPath $old)) { $Target = Split-Path $old; break }
        }
    }
}
if (-not $Target) { $Target = Join-Path $env:LOCALAPPDATA 'Programs\Pace Channel Builder' }
$Target = [IO.Path]::GetFullPath($Target)
if ($Target.TrimEnd('\') -eq [IO.Path]::GetFullPath($source).TrimEnd('\')) { throw 'Choose a folder other than the extracted one.' }
Write-Host "Installing to $Target"
$app = Join-Path $Target $exe
Get-Process PaceChannelBuilder -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $app } | ForEach-Object {
    Write-Host 'Closing the running copy (line-ups are already saved)...'
    & taskkill.exe /PID $_.Id /T /F | Out-Null
    $_.WaitForExit(10000) | Out-Null
}
New-Item -ItemType Directory -Force -Path $Target | Out-Null
# Program folders are mirrored so nothing from an older version is left behind.
foreach ($part in '_internal', 'tools') {
    & robocopy.exe (Join-Path $source $part) (Join-Path $Target $part) /MIR /XJ /R:5 /W:1 /NFL /NDL /NJH /NJS /NP | Out-Null
    if ($LASTEXITCODE -ge 8) { throw "Could not copy $part to $Target" }
}
Copy-Item -LiteralPath (Join-Path $source $exe) -Destination $app -Force
foreach ($link in $links) {
    $l = $shell.CreateShortcut($link)
    $l.TargetPath = $app; $l.WorkingDirectory = $Target; $l.IconLocation = "$app,0"; $l.Arguments = ''
    $l.Save()
}
# The app registers itself to start with Windows (Settings can turn that off).
if (-not $NoStart) { Start-Process -FilePath $app -WorkingDirectory $Target }
Write-Host 'Installed. It starts with Windows and stays on the taskbar. If Windows Firewall asks, choose Allow.'
exit 0
