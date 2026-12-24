$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$releaseBase = "https://github.com/ComEx-dev/comex-worker-cli/releases/latest/download"
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) { throw "Run this installer from an elevated PowerShell session." }
if (-not [Environment]::Is64BitOperatingSystem) { throw "Windows x64 is required." }
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$pythonArgs = @("-3.12")
& py @pythonArgs -c "import sys; raise SystemExit(0 if sys.version_info[:2] == (3, 12) and sys.maxsize > 2**32 else 1)"
if ($LASTEXITCODE -ne 0) { throw "64-bit CPython 3.12 is required (py -3.12)." }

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
  $wheelHash = (Get-FileHash -LiteralPath $wheel.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
  $cliRequirement = Join-Path $temp "cli-requirement.txt"
  Set-Content -LiteralPath $cliRequirement -Value "comex-worker-cli==$version --hash=sha256:$wheelHash" -Encoding ASCII

  & py @pythonArgs -m pip install --disable-pip-version-check --no-index --find-links $wheelhouse --only-binary=:all: --require-hashes --no-deps -r (Join-Path $temp "requirements-cli.lock")
  if ($LASTEXITCODE -ne 0) { throw "CLI dependency install failed." }
  & py @pythonArgs -m pip install --disable-pip-version-check --no-index --find-links $wheelhouse --only-binary=:all: --require-hashes --no-deps -r $cliRequirement
  if ($LASTEXITCODE -ne 0) { throw "comex-worker-cli wheel install failed." }
  & py @pythonArgs -m pip check
  if ($LASTEXITCODE -ne 0) { throw "pip check failed." }
  & py @pythonArgs -c "import comex_worker_cli, httpx; print('imports ok')"
  if ($LASTEXITCODE -ne 0) { throw "Import verification failed." }
  $worker = Get-Command worker -ErrorAction SilentlyContinue
  if ($null -eq $worker) { throw "worker is not on PATH in this shell." }
  & worker --version
  if ($LASTEXITCODE -ne 0) { throw "worker --version failed." }
} finally {
  Remove-Item -LiteralPath $temp -Recurse -Force -ErrorAction SilentlyContinue
}
