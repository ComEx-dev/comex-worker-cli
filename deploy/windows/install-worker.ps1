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
& $pythonExe @pythonArgs -m pip install --disable-pip-version-check --no-index --find-links $Wheelhouse --only-binary=:all: --require-hashes --no-deps "comex-worker-cli==0.1.0"
if ($LASTEXITCODE -ne 0) { throw "comex-worker-cli wheel install failed." }
& $pythonExe @pythonArgs -m pip check
if ($LASTEXITCODE -ne 0) { throw "pip check failed." }
& $pythonExe @pythonArgs -c "import comex_worker_cli, httpx; print('imports ok')"
if ($LASTEXITCODE -ne 0) { throw "Import verification failed." }
$worker = Get-Command worker -ErrorAction SilentlyContinue
if ($null -eq $worker) { throw "worker is not on PATH in this shell." }
worker --version
if ($LASTEXITCODE -ne 0) { throw "worker --version failed." }
Write-Host "next: worker init --sql-host <sql-fqdn> --sql-database <db> --ca-bundle $CaBundle --apply"
