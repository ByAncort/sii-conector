<#
.SYNOPSIS
  Re-sincroniza src/sii_toolkit con el toolkit de referencia del vault.

.DESCRIPTION
  src/sii_toolkit es una copia VERBATIM de "SII Integrations/_assets/toolkit/sii_toolkit" (mas los
  XSD oficiales). Mantenerla identica permite comparar con el original de un vistazo. Ejecute este
  script despues de corregir algo en el vault, revise el diff y corra los tests.

.EXAMPLE
  ./scripts/sync_toolkit.ps1 -Diff
#>
param(
  [string]$Vault = "$HOME\Documents\Obsidian\SII Integrations\_assets\toolkit",
  [switch]$Diff
)

$ErrorActionPreference = "Stop"
$destino = Join-Path $PSScriptRoot "..\src\sii_toolkit"

if (-not (Test-Path $Vault)) { throw "No se encuentra el toolkit del vault en $Vault" }

if ($Diff) {
  Get-ChildItem (Join-Path $Vault "sii_toolkit") -Filter *.py | ForEach-Object {
    $local = Join-Path $destino $_.Name
    if (-not (Test-Path $local)) { Write-Host "NUEVO   $($_.Name)" -ForegroundColor Yellow; return }
    if ((Get-FileHash $_.FullName).Hash -ne (Get-FileHash $local).Hash) {
      Write-Host "DISTINTO $($_.Name)" -ForegroundColor Red
    } else {
      Write-Host "igual    $($_.Name)" -ForegroundColor DarkGray
    }
  }
  return
}

Copy-Item (Join-Path $Vault "sii_toolkit\*.py") $destino -Force
Copy-Item (Join-Path $Vault "xsd\*.xsd") (Join-Path $destino "xsd") -Force
Write-Host "Toolkit sincronizado. Corra:  .venv\Scripts\python.exe -m pytest -q" -ForegroundColor Green
