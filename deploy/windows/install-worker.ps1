# Offline, approved-source install of comex-worker-cli for Windows x64 / CPython 3.12.
# Usage (elevated PowerShell):
#   .\install-worker.ps1 -Wheelhouse C:\ComEx\wheelhouse -CaBundle C:\ComEx\trust\approved-ca-bundle.pem
param(
  [Parameter(Mandatory=$true)][string]$Wheelhouse,
  [string]$CaBundle = "C:\ComEx\trust\approved-ca-bundle.pem",
  [string]$Python = "py -3.12"
)

$ErrorActionPreference = "Stop"
if (-not (Test-Path -LiteralPath $Wheelhouse)) { throw "Wheelhouse not found: $Wheelhouse" }
if (-not (Test-Path -LiteralPath $CaBundle)) { throw "Approved CA bundle not found: $CaBundle" }
$pythonCmd = $Python -split " "
$pythonExe = $pythonCmd[0]
$pythonArgs = @($pythonCmd | Select-Object -Skip 1)

# Hard fail: no public index fallback; hashes are mandatory.
$installArgs = @(
  "-m", "pip", "install", "--disable-pip-version-check", "--no-index",
  "--find-links", $Wheelhouse, "--only-binary=:all:", "--require-hashes",
  "--no-deps", "-r", (Join-Path $PSScriptRoot "..\..\requirements-cli.lock")
)
& $pythonExe @pythonArgs @installArgs
if ($LASTEXITCODE -ne 0) { throw "CLI install failed (public fallback refused)." }
$cliWheel = Get-ChildItem -LiteralPath $Wheelhouse -Filter "comex_worker_cli-*.whl" | Select-Object -First 1
if ($null -eq $cliWheel) { throw "comex-worker-cli wheel not found in wheelhouse." }
$cliHash = (Get-FileHash -LiteralPath $cliWheel.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
$cliRequirement = Join-Path ([IO.Path]::GetTempPath()) ("comex-worker-requirement-" + [Guid]::NewGuid().ToString("N") + ".txt")
try {
  Set-Content -LiteralPath $cliRequirement -Value "comex-worker-cli==0.1.0 --hash=sha256:$cliHash" -Encoding ASCII
  & $pythonExe @pythonArgs -m pip install --disable-pip-version-check --no-index --find-links $Wheelhouse --only-binary=:all: --require-hashes --no-deps -r $cliRequirement
  if ($LASTEXITCODE -ne 0) { throw "comex-worker-cli wheel install failed." }
} finally {
  Remove-Item -LiteralPath $cliRequirement -Force -ErrorAction SilentlyContinue
}
& $pythonExe @pythonArgs -m pip check
if ($LASTEXITCODE -ne 0) { throw "pip check failed." }
& $pythonExe @pythonArgs -c "import comex_worker_cli, httpx; print('imports ok')"
if ($LASTEXITCODE -ne 0) { throw "Import verification failed." }
$scriptsDir = & $pythonExe @pythonArgs -c "import sysconfig; print(sysconfig.get_path('scripts'))"
if ($LASTEXITCODE -ne 0) { throw "Could not locate the selected Python scripts directory." }
$worker = Join-Path $scriptsDir "worker.exe"
if (-not (Test-Path -LiteralPath $worker -PathType Leaf)) { throw "worker is missing from the selected Python scripts directory." }
& $worker --version
if ($LASTEXITCODE -ne 0) { throw "worker --version failed." }
Write-Host "For a fresh shell, add $scriptsDir to PATH or activate the selected environment."
Write-Host "next: worker init --sql-host <sql-fqdn> --sql-database <db> --ca-bundle $CaBundle --apply"
