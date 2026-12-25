[CmdletBinding()]
param([switch]$CheckOnly)

$ErrorActionPreference = 'Stop'
$wsl = Join-Path $env:SystemRoot 'System32\wsl.exe'
if (-not (Test-Path -LiteralPath $wsl)) {
    throw 'Install WSL2 and Ubuntu first. See README.md.'
}
$root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
if ($root -notmatch '^[a-zA-Z]:\\') {
    throw 'P2 requires a local Windows drive mounted under /mnt in WSL.'
}
$linuxRoot = '/mnt/' + $root.Substring(0, 1).ToLowerInvariant() + $root.Substring(2).Replace('\', '/')
$options = @()
if ($CheckOnly) { $options += '--check' }
& $wsl -d Ubuntu --cd $linuxRoot --exec /bin/bash scripts/setup-p2.sh @options
if ($LASTEXITCODE -ne 0) {
    throw 'P2 setup failed. Check wsl -l -v, Ubuntu systemd and the diagnostics above.'
}
