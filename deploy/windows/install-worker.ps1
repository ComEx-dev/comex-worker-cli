# Offline, approved-source install of comex-worker-cli for Windows x64 / CPython 3.12.
# Usage (elevated PowerShell):
#   .\install-worker.ps1 -Wheelhouse C:\ComEx\wheelhouse -CaBundle C:\ComEx\trust\approved-ca-bundle.pem
#   .\install-worker.ps1 -Wheelhouse C:\ComEx\wheelhouse -Python "C:\Program Files\Python312\python.exe"
param(
  [Parameter(Mandatory=$true)][string]$Wheelhouse,
  [string]$CaBundle = "C:\ComEx\trust\approved-ca-bundle.pem",
  [string]$Python = "py -3.12"
)

$ErrorActionPreference = "Stop"
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) { throw "Run this installer from an elevated PowerShell session." }
$osArch = [Environment]::GetEnvironmentVariable("PROCESSOR_ARCHITEW6432")
if (-not $osArch) { $osArch = [Environment]::GetEnvironmentVariable("PROCESSOR_ARCHITECTURE") }
if ((-not [Environment]::Is64BitOperatingSystem) -or ($osArch -ne "AMD64")) { throw "Windows x64 (AMD64) is required." }

if (-not (Test-Path -LiteralPath $Wheelhouse -PathType Container)) { throw "Wheelhouse not found: $Wheelhouse" }
$Wheelhouse = (Resolve-Path -LiteralPath $Wheelhouse).ProviderPath
if (-not (Test-Path -LiteralPath $CaBundle -PathType Leaf)) { throw "Approved CA bundle not found: $CaBundle" }

$pythonExe = $Python
$pythonArgs = @()
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
  $parts = @($Python.Trim() -split "\s+" | Where-Object { $_ })
  if ($parts.Count -eq 0) { throw "Python executable is required." }
  $pythonCommand = Get-Command $parts[0] -ErrorAction SilentlyContinue
  if ($null -eq $pythonCommand) { throw "Python executable not found: $Python" }
  $pythonExe = $pythonCommand.Source
  $pythonArgs = @($parts | Select-Object -Skip 1)
}
& $pythonExe @pythonArgs -c "import platform, sys; raise SystemExit(0 if sys.version_info[:2] == (3, 12) and sys.maxsize > 2**32 and platform.machine().lower() == 'amd64' else 1)"
if ($LASTEXITCODE -ne 0) { throw "64-bit CPython 3.12 for x64 is required." }
$scriptsDir = (& $pythonExe @pythonArgs -c "import sysconfig; print(sysconfig.get_path('scripts'))" | Out-String).Trim()
if (($LASTEXITCODE -ne 0) -or (-not $scriptsDir)) { throw "Could not locate the selected Python scripts directory." }

foreach ($pipVar in @(Get-ChildItem Env: | Where-Object { $_.Name -like "PIP_*" })) {
  [Environment]::SetEnvironmentVariable($pipVar.Name, $null, "Process")
}
$env:PIP_CONFIG_FILE = "nul"

& $pythonExe @pythonArgs -c "import platform, sys; print('python ' + platform.python_version() + ' ' + sys.executable)"
if ($LASTEXITCODE -ne 0) { throw "Could not record the Python version." }
& $pythonExe @pythonArgs -m pip --version
if ($LASTEXITCODE -ne 0) { throw "Could not record the pip version." }

$manifestPath = Join-Path $Wheelhouse "manifest.json"
if (-not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) { throw "Wheelhouse manifest.json is required to pin expected wheel hashes." }
$manifest = Get-Content -Raw -LiteralPath $manifestPath | ConvertFrom-Json
if ($manifest.schema -ne 1) { throw "Wheelhouse manifest.json schema must be 1." }
if ($manifest.platform -ne "win_amd64") { throw "Wheelhouse manifest platform must be win_amd64." }
$manifestFiles = @{}
$cliWheel = $null
$cliVersion = $null
foreach ($entry in @($manifest.files)) {
  if ($null -eq $entry -or -not $entry.file -or -not $entry.sha256) { throw "Wheelhouse manifest.json has an invalid entry." }
  $fileName = [IO.Path]::GetFileName([string]$entry.file)
  if ($fileName -ne [string]$entry.file) { throw "Wheelhouse manifest entry has an unexpected path: $($entry.file)" }
  $path = Join-Path $Wheelhouse $fileName
  if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { throw "Wheelhouse file is missing: $fileName" }
  $actualHash = (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash.ToLowerInvariant()
  if ($actualHash -ne ([string]$entry.sha256).ToLowerInvariant()) { throw "SHA256 mismatch for $fileName." }
  if ($manifestFiles.ContainsKey($fileName)) { throw "Duplicate manifest entry for $fileName." }
  $manifestFiles[$fileName] = $actualHash
  if ([string]$entry.name -eq "comex-worker-cli") {
    if ($null -ne $cliWheel) { throw "Wheelhouse manifest has more than one comex-worker-cli wheel." }
    if ($fileName -notmatch '^comex_worker_cli-([^-]+)-.*\.whl$') { throw "Unexpected comex-worker-cli wheel filename: $fileName" }
    $cliWheel = $path
    $cliVersion = [string]$entry.version
    if ($cliVersion -ne $Matches[1]) { throw "Wheelhouse manifest version does not match $fileName." }
  }
}
foreach ($wheelFile in @(Get-ChildItem -LiteralPath $Wheelhouse -Filter "*.whl" -File)) {
  if (-not $manifestFiles.ContainsKey($wheelFile.Name)) { throw "Unlisted wheel in wheelhouse: $($wheelFile.Name)" }
}
if ($null -eq $cliWheel -or -not $cliVersion) { throw "Wheelhouse manifest is missing the comex-worker-cli wheel." }
$cliFileName = [IO.Path]::GetFileName($cliWheel)
$cliHash = $manifestFiles[$cliFileName]

$installArgs = @(
  "-m", "pip", "install", "--isolated", "--disable-pip-version-check", "--no-index",
  "--find-links", $Wheelhouse, "--only-binary=:all:", "--require-hashes",
  "--no-deps", "-r", (Join-Path $PSScriptRoot "..\..\requirements-cli.lock")
)
& $pythonExe @pythonArgs @installArgs
if ($LASTEXITCODE -ne 0) { throw "CLI install failed (public fallback refused)." }
$cliRequirement = Join-Path ([IO.Path]::GetTempPath()) ("comex-worker-requirement-" + [Guid]::NewGuid().ToString("N") + ".txt")
try {
  Set-Content -LiteralPath $cliRequirement -Value "comex-worker-cli==$cliVersion --hash=sha256:$cliHash" -Encoding ASCII
  & $pythonExe @pythonArgs -m pip install --isolated --disable-pip-version-check --no-index --find-links $Wheelhouse --only-binary=:all: --require-hashes --no-deps -r $cliRequirement
  if ($LASTEXITCODE -ne 0) { throw "comex-worker-cli wheel install failed." }
} finally {
  Remove-Item -LiteralPath $cliRequirement -Force -ErrorAction SilentlyContinue
}
& $pythonExe @pythonArgs -m pip check --isolated
if ($LASTEXITCODE -ne 0) { throw "pip check failed." }
& $pythonExe @pythonArgs -c "import comex_worker_cli, httpx; print('imports ok')"
if ($LASTEXITCODE -ne 0) { throw "Import verification failed." }

$machinePath = [Environment]::GetEnvironmentVariable("Path", "Machine")
$pathEntries = @($machinePath -split ";" | Where-Object { $_ -and $_.Trim() })
$normalizedScripts = $scriptsDir.TrimEnd("\")
$hasScripts = $false
foreach ($entry in $pathEntries) {
  if ($entry.TrimEnd("\").ToLowerInvariant() -eq $normalizedScripts.ToLowerInvariant()) { $hasScripts = $true }
}
if (-not $hasScripts) {
  $machinePath = if ($machinePath) { $machinePath.TrimEnd(";") + ";" + $scriptsDir } else { $scriptsDir }
  [Environment]::SetEnvironmentVariable("Path", $machinePath, "Machine")
}
[Environment]::SetEnvironmentVariable("COMEX_WORKER_WHEELHOUSE", $Wheelhouse, "Machine")
$env:COMEX_WORKER_WHEELHOUSE = $Wheelhouse

$env:COMEX_VERIFY_SCRIPTS_DIR = $scriptsDir
$env:COMEX_VERIFY_VERSION = $cliVersion
$verify = @'
$ErrorActionPreference = "Stop"
$env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [Environment]::GetEnvironmentVariable("Path", "User")
$expectedDir = $env:COMEX_VERIFY_SCRIPTS_DIR
$expectedVersion = "worker " + $env:COMEX_VERIFY_VERSION
foreach ($name in @("worker", "comex-worker")) {
  $cmd = Get-Command $name -ErrorAction Stop
  $expected = Join-Path $expectedDir ($name + ".exe")
  if ([IO.Path]::GetFullPath($cmd.Source) -ne [IO.Path]::GetFullPath($expected)) {
    throw "$name resolved to $($cmd.Source), expected $expected."
  }
  $raw = & $cmd.Source --version
  if ($LASTEXITCODE -ne 0) { throw "$name --version failed." }
  $output = ($raw | Out-String).Trim()
  if ($output -ne $expectedVersion) { throw "$name --version returned '$output'." }
  Write-Output $output
}
'@
$verifyPath = Join-Path ([IO.Path]::GetTempPath()) ("comex-worker-verify-" + [Guid]::NewGuid().ToString("N") + ".ps1")
try {
  Set-Content -LiteralPath $verifyPath -Value $verify -Encoding ASCII
  & powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $verifyPath
  if ($LASTEXITCODE -ne 0) { throw "Fresh-shell verification of worker and comex-worker failed." }
} finally {
  Remove-Item -LiteralPath $verifyPath -Force -ErrorAction SilentlyContinue
}
Write-Host "COMEX_WORKER_WHEELHOUSE=$Wheelhouse"
Write-Host "next: worker init --sql-host <sql-fqdn> --sql-database <db> --ca-bundle $CaBundle --apply"
