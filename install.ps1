# install.ps1 - fetch hub-cluster on Windows and print the next command.
#   irm https://raw.githubusercontent.com/ServerReset/hub-cluster/main/install.ps1 | iex
$ErrorActionPreference = "Stop"
$repo = if ($env:HUB_REPO) { $env:HUB_REPO } else { "ServerReset/hub-cluster" }
$dest = if ($env:HUB_DEST) { $env:HUB_DEST } else { "C:\hub-cluster" }
$zip = Join-Path $env:TEMP "hub-cluster.zip"
$tmp = Join-Path $env:TEMP "hub-cluster-src"

Write-Host "== downloading $repo"
Invoke-WebRequest -UseBasicParsing "https://github.com/$repo/archive/refs/heads/main.zip" -OutFile $zip
if (Test-Path $tmp) { Remove-Item -Recurse -Force $tmp }
Expand-Archive -Path $zip -DestinationPath $tmp -Force
$src = Get-ChildItem $tmp -Directory | Select-Object -First 1
if (-not $src) { throw "download failed" }
if (Test-Path $dest) { Remove-Item -Recurse -Force $dest }
New-Item -ItemType Directory -Force -Path $dest | Out-Null
Copy-Item "$($src.FullName)\*" $dest -Recurse -Force

$py = Get-Command python -ErrorAction SilentlyContinue
if (-not $py) {
    Write-Host "Python 3 is required: https://www.python.org/downloads/windows/"
} else {
    Write-Host "== installed to $dest"
    Write-Host ""
    Write-Host "Next:"
    Write-Host "  python $dest\hub.py provision --list"
    Write-Host "  python $dest\hub.py provision --disk N --yes --board rpi4-64 --static-ip 192.168.86.102/24 --gw 192.168.86.1 --dns 192.168.86.216 --pubkey C:\hub-cluster\pi4-authorized_keys"
    [Environment]::SetEnvironmentVariable("Path", $env:Path + ";$dest", "User")
}
