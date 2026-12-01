param(
    [Parameter(Mandatory = $true)][string]$OutputRoot,
    [ValidateSet("Portable", "Offline", "Upgrade", "Deps")][string]$PackageKind = "Portable",
    [string]$Version = "",
    [ValidatePattern('^[a-z0-9-]+$')][string]$Runtime = "win-x64",
    [switch]$VerifyOnly
)

# Render the bundled documentation from project-owned templates. Verification is
# read-only and compares every template with the files actually in the payload.
$ErrorActionPreference = "Stop"
$Version = & (Join-Path $PSScriptRoot "release-version.ps1") -Version $Version
$source = Join-Path $PSScriptRoot "installer\docs"
if ($PackageKind -eq "Deps") { $source = Join-Path $PSScriptRoot "installer\deps-docs" }
$source = (Resolve-Path -LiteralPath $source).Path
$output = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputRoot)
if ($output.TrimEnd('\') -eq $source.TrimEnd('\')) {
    throw "Documentation output must not overwrite the source templates"
}

# Reject documentation for a different binary package before writing anything.
$buildInfo = Join-Path $output "BUILD-INFO.txt"
if (Test-Path -LiteralPath $buildInfo -PathType Leaf) {
    $info = Get-Content -LiteralPath $buildInfo -Raw -Encoding UTF8
    $versions = [regex]::Matches($info, '(?m)^Version=([^\r\n]+)\r?$')
    if ($versions.Count -ne 1 -or $versions[0].Groups[1].Value -cne $Version) {
        throw "BUILD-INFO.txt version does not match project version $Version"
    }
    $runtimes = [regex]::Matches($info, '(?m)^Runtime=([^\r\n]+)\r?$')
    if ($runtimes.Count -ne 1 -or $runtimes[0].Groups[1].Value -cne $Runtime) {
        throw "BUILD-INFO.txt runtime does not match $Runtime"
    }
} elseif ($VerifyOnly -and $PackageKind -ne "Deps") {
    throw "Required package BUILD-INFO.txt is missing: $buildInfo"
}

$templates = @(Get-ChildItem -LiteralPath $source -File)
if ($templates.Count -eq 0) { throw "No documentation templates found: $source" }
$rendered = @()
foreach ($template in $templates) {
    $text = [System.IO.File]::ReadAllText($template.FullName, [System.Text.Encoding]::UTF8)
    $text = $text.Replace("{{APP_VERSION}}", $Version).Replace("{{PACKAGE_KIND}}", $PackageKind).Replace("{{RUNTIME}}", $Runtime)
    if ($text -match '\{\{[A-Z_]+\}\}') { throw "Unresolved documentation token in $($template.Name): $($Matches[0])" }
    $rendered += @{ Path = (Join-Path $output $template.Name); Text = $text }
}

if (-not $VerifyOnly) {
    New-Item -ItemType Directory -Force -Path $output | Out-Null
    foreach ($item in $rendered) {
        [System.IO.File]::WriteAllText($item.Path, $item.Text, [System.Text.UTF8Encoding]::new($false))
    }
}
foreach ($item in $rendered) {
    if (-not (Test-Path -LiteralPath $item.Path -PathType Leaf)) { throw "Required package document is missing: $($item.Path)" }
    $actual = [System.IO.File]::ReadAllText($item.Path, [System.Text.Encoding]::UTF8)
    if ($actual.Replace("`r`n", "`n") -cne $item.Text.Replace("`r`n", "`n")) {
        throw "Package document does not match project version $Version and $PackageKind template: $($item.Path)"
    }
}
Write-Host "Package documentation verified: $PackageKind $Version ($($rendered.Count) files)"
