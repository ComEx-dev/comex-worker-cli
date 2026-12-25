$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$releaseBase = "https://github.com/ComEx-dev/comex-worker-cli/releases/latest/download"
$wheelhouseStore = Join-Path $env:ProgramFiles "ComEx\wheelhouse"
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) { throw "Run this installer from an elevated PowerShell session." }
$osArch = [Environment]::GetEnvironmentVariable("PROCESSOR_ARCHITEW6432")
if (-not $osArch) { $osArch = [Environment]::GetEnvironmentVariable("PROCESSOR_ARCHITECTURE") }
if ((-not [Environment]::Is64BitOperatingSystem) -or ($osArch -ne "AMD64")) { throw "Windows x64 (AMD64) is required." }
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$pythonArgs = @("-3.12")
& py @pythonArgs -c "import platform, sys; raise SystemExit(0 if sys.version_info[:2] == (3, 12) and sys.maxsize > 2**32 and platform.machine().lower() == 'amd64' else 1)"
if ($LASTEXITCODE -ne 0) { throw "64-bit CPython 3.12 for x64 is required (py -3.12)." }
$scriptsDir = (& py @pythonArgs -c "import sysconfig; print(sysconfig.get_path('scripts'))" | Out-String).Trim()
if (($LASTEXITCODE -ne 0) -or (-not $scriptsDir)) { throw "Could not locate the selected Python scripts directory." }

foreach ($pipVar in @(Get-ChildItem Env: | Where-Object { $_.Name -like "PIP_*" })) {
  [Environment]::SetEnvironmentVariable($pipVar.Name, $null, "Process")
}
$env:PIP_CONFIG_FILE = "nul"

& py @pythonArgs -c "import platform, sys; print('python ' + platform.python_version() + ' ' + sys.executable)"
if ($LASTEXITCODE -ne 0) { throw "Could not record the Python version." }
& py @pythonArgs -m pip --version
if ($LASTEXITCODE -ne 0) { throw "Could not record the pip version." }

$temp = Join-Path ([IO.Path]::GetTempPath()) ("comex-worker-" + [Guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $temp | Out-Null
try {
  $sumsPath = Join-Path $temp "SHA256SUMS"
  Invoke-WebRequest -UseBasicParsing -Uri "$releaseBase/SHA256SUMS" -OutFile $sumsPath
  $expected = @{}
  foreach ($line in Get-Content -LiteralPath $sumsPath) {
    $parts = $line.Trim() -split "\s+", 2
    if ($parts.Count -eq 2) { $expected[$parts[1].TrimStart("*")] = $parts[0].ToLowerInvariant() }
  }
  foreach ($name in @("wheelhouse.zip", "requirements-cli.lock")) {
    if (-not $expected.ContainsKey($name)) { throw "Release SHA256SUMS is missing $name." }
    $path = Join-Path $temp $name
    Invoke-WebRequest -UseBasicParsing -Uri "$releaseBase/$name" -OutFile $path
    if ((Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash.ToLowerInvariant() -ne $expected[$name]) {
      throw "SHA256 mismatch for $name."
    }
  }

  $wheelhouse = Join-Path $temp "wheelhouse"
  Expand-Archive -LiteralPath (Join-Path $temp "wheelhouse.zip") -DestinationPath $wheelhouse -Force
  $wheel = Get-ChildItem -LiteralPath $wheelhouse -Filter "comex_worker_cli-*.whl" | Select-Object -First 1
  if ($null -eq $wheel) { throw "Wheelhouse is missing the comex-worker-cli wheel." }
  if ($wheel.Name -notmatch '^comex_worker_cli-([^-]+)-.*\.whl$') { throw "Unexpected wheel filename: $($wheel.Name)" }
  $version = $Matches[1]
  if (-not $expected.ContainsKey($wheel.Name)) { throw "Release SHA256SUMS is missing $($wheel.Name)." }
  $wheelHash = (Get-FileHash -LiteralPath $wheel.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
  if ($wheelHash -ne $expected[$wheel.Name]) { throw "SHA256 mismatch for $($wheel.Name)." }
  $cliRequirement = Join-Path $temp "cli-requirement.txt"
  Set-Content -LiteralPath $cliRequirement -Value "comex-worker-cli==$version --hash=sha256:$wheelHash" -Encoding ASCII

  & py @pythonArgs -m pip install --isolated --disable-pip-version-check --no-index --find-links $wheelhouse --only-binary=:all: --require-hashes --no-deps -r (Join-Path $temp "requirements-cli.lock")
  if ($LASTEXITCODE -ne 0) { throw "CLI dependency install failed." }
  & py @pythonArgs -m pip install --isolated --disable-pip-version-check --no-index --find-links $wheelhouse --only-binary=:all: --require-hashes --no-deps -r $cliRequirement
  if ($LASTEXITCODE -ne 0) { throw "comex-worker-cli wheel install failed." }
  & py @pythonArgs -m pip check --isolated
  if ($LASTEXITCODE -ne 0) { throw "pip check failed." }
  & py @pythonArgs -c "import comex_worker_cli, httpx; print('imports ok')"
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

  if (Test-Path -LiteralPath $wheelhouseStore) { Remove-Item -LiteralPath $wheelhouseStore -Recurse -Force }
  New-Item -ItemType Directory -Path $wheelhouseStore -Force | Out-Null
  Get-ChildItem -LiteralPath $wheelhouse -Force | ForEach-Object {
    Copy-Item -LiteralPath $_.FullName -Destination $wheelhouseStore -Recurse -Force
  }
  & icacls.exe $wheelhouseStore /inheritance:r /grant:r "*S-1-5-32-544:(OI)(CI)F" "*S-1-5-32-545:(OI)(CI)RX" "*S-1-5-18:(OI)(CI)F" | Out-Null
  if ($LASTEXITCODE -ne 0) { throw "Could not restrict ACLs on $wheelhouseStore." }
  [Environment]::SetEnvironmentVariable("COMEX_WORKER_WHEELHOUSE", $wheelhouseStore, "Machine")
  $env:COMEX_WORKER_WHEELHOUSE = $wheelhouseStore

  $env:COMEX_VERIFY_SCRIPTS_DIR = $scriptsDir
  $env:COMEX_VERIFY_VERSION = $version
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
  $verifyPath = Join-Path $temp "verify-shell.ps1"
  Set-Content -LiteralPath $verifyPath -Value $verify -Encoding ASCII
  & powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $verifyPath
  if ($LASTEXITCODE -ne 0) { throw "Fresh-shell verification of worker and comex-worker failed." }
} finally {
  Remove-Item -LiteralPath $temp -Recurse -Force -ErrorAction SilentlyContinue
}
