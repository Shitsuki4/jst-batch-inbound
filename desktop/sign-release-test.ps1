$ErrorActionPreference = 'Stop'

$root = Join-Path ([System.IO.Path]::GetTempPath()) ('receiving-signing-test-' + [Guid]::NewGuid().ToString('N'))
$version = '4.1.12'
$names = @(
    "ReceivingAssistant-$version-Offline-Setup.exe",
    "ReceivingAssistant-Deps-$version-Setup.exe",
    "ReceivingAssistant-$version-Upgrade-Setup.exe"
)
$directories = @(
    (Join-Path $root 'installer'),
    (Join-Path $root 'deps-installer'),
    (Join-Path $root 'upgrade-installer')
)

try {
    $workflowPath = Join-Path $PSScriptRoot '..\.github\workflows\build-desktop-exe.yml'
    $workflow = [System.IO.File]::ReadAllText([System.IO.Path]::GetFullPath($workflowPath))
    $signStart = $workflow.IndexOf("`n  sign:", [System.StringComparison]::Ordinal)
    $releaseStart = $workflow.IndexOf("`n  release:", [System.StringComparison]::Ordinal)
    if ($signStart -lt 0 -or $releaseStart -le $signStart) { throw 'Signing job boundaries were not found in the workflow' }
    $beforeSign = $workflow.Substring(0, $signStart)
    $signJob = $workflow.Substring($signStart, $releaseStart - $signStart)
    $releaseJob = $workflow.Substring($releaseStart)
    if ($beforeSign -match 'secrets\.WINDOWS_SIGNING_PFX_(BASE64|PASSWORD)') {
        throw 'Signing secrets are referenced outside the isolated signing job'
    }
    foreach ($marker in @(
        "needs.build.outputs.release_tag != ''",
        "vars.WINDOWS_SIGNING_ENABLED == 'true'",
        'environment: windows-signing',
        'github.ref_type == ''tag''',
        'github.event_name == ''workflow_dispatch''',
        'WINDOWS_SIGNING_PUBLISHER: ${{ vars.WINDOWS_SIGNING_PUBLISHER }}',
        'release-assets/runtime-requirements.json',
        'WINDOWS_SIGNING_PFX_BASE64: ${{ secrets.WINDOWS_SIGNING_PFX_BASE64 }}',
        'WINDOWS_SIGNING_PFX_PASSWORD: ${{ secrets.WINDOWS_SIGNING_PFX_PASSWORD }}'
    )) {
        if (-not $signJob.Contains($marker)) { throw "Signing workflow requirement missing: $marker" }
    }
    if ($signJob -notmatch '(?m)^        env:\r?\n          WINDOWS_SIGNING_PFX_BASE64:') {
        throw 'PFX materialization secret is not step-scoped'
    }
    if ($signJob -notmatch '(?m)^        env:\r?\n          WINDOWS_SIGNING_PFX_PASSWORD:') {
        throw 'PFX password is not step-scoped'
    }
    foreach ($marker in @(
        'verify_sha256_entry "ReceivingAssistant-Deps-$APP_VERSION-Setup.exe"',
        'verify_sha256_entry "ReceivingAssistant-$APP_VERSION-Offline-Setup.exe"',
        'verify_sha256_entry "ReceivingAssistant-$APP_VERSION-Upgrade-Setup.exe"'
    )) {
        if (-not $releaseJob.Contains($marker)) { throw "Final release hash verification missing: $marker" }
    }
    Write-Host 'PASS: workflow gates signing and scopes credentials to signing steps'

    foreach ($directory in $directories) {
        New-Item -ItemType Directory -Path $directory -Force | Out-Null
    }
    $filePaths = @()
    for ($index = 0; $index -lt $names.Count; $index++) {
        $path = Join-Path $directories[$index] $names[$index]
        [System.IO.File]::WriteAllBytes($path, [System.Text.Encoding]::ASCII.GetBytes("isolated test payload: $($names[$index])`n"))
        $filePaths += $path
    }

    $manifest = ($names | ForEach-Object { ('0' * 64) + "  $_" }) -join "`r`n"
    $manifestPath = Join-Path $root 'SHA256SUMS.txt'
    [System.IO.File]::WriteAllText($manifestPath, $manifest + "`r`n", [System.Text.ASCIIEncoding]::new())

    function global:Get-AuthenticodeSignature {
        param([string]$LiteralPath)
        [pscustomobject]@{
            Status = 'Valid'
            StatusMessage = 'isolated test stub'
            SignerCertificate = [pscustomobject]@{ Subject = 'CN=Isolated Test Publisher' }
            TimeStamperCertificate = [pscustomobject]@{ Subject = 'CN=Isolated Test Timestamp' }
        }
    }

    & (Join-Path $PSScriptRoot 'sign-release.ps1') -ReleaseRoot $root -Version $version
    $report = Get-Content -Raw -LiteralPath (Join-Path $root 'release-signing-report.json') | ConvertFrom-Json
    if ($report.mode -ne 'verified-only' -or $report.installers.Count -ne 3) {
        throw 'VerifyOnly report did not describe all three installers'
    }
    foreach ($index in 0..2) {
        $hash = (Get-FileHash -Algorithm SHA256 -LiteralPath $filePaths[$index]).Hash.ToLowerInvariant()
        $line = [System.IO.File]::ReadAllLines($manifestPath) | Where-Object { $_ -ceq "$hash  $($names[$index])" }
        if (@($line).Count -ne 1) { throw "Final manifest hash check failed for $($names[$index])" }
    }
    Write-Host 'PASS: VerifyOnly validates all three isolated installers and regenerates final hashes'

    $publisherError = $null
    try {
        & (Join-Path $PSScriptRoot 'sign-release.ps1') -ReleaseRoot $root -Version $version -ExpectedPublisher 'Untrusted Publisher' 2>&1 | Out-Null
    } catch { $publisherError = $_.Exception.Message }
    if (-not $publisherError -or $publisherError -notmatch 'Unexpected signer') {
        throw "Expected publisher subject restriction was not enforced: $publisherError"
    }
    Write-Host 'PASS: publisher subject mismatch is rejected'

    $certificatePath = Join-Path $root 'isolated-test-placeholder.pfx'
    [System.IO.File]::WriteAllText($certificatePath, 'not a real certificate')
    $env:RECEIVING_SIGN_TEST_PASSWORD = 'isolated-test-only'
    $signingError = $null
    try {
        & (Join-Path $PSScriptRoot 'sign-release.ps1') -ReleaseRoot $root -Version $version -Mode Sign -EnableSigning -CertificatePath $certificatePath -CertificatePasswordEnv 'RECEIVING_SIGN_TEST_PASSWORD' 2>&1 | Out-Null
    } catch { $signingError = $_.Exception.Message }
    if (-not $signingError -or $signingError -notmatch 'ExpectedPublisher') {
        throw "Signing without an explicit trusted publisher was not rejected: $signingError"
    }
    Write-Host 'PASS: signing requires an explicit trusted publisher'
} finally {
    Remove-Item Function:\Get-AuthenticodeSignature -Force -ErrorAction SilentlyContinue
    Remove-Item Env:\RECEIVING_SIGN_TEST_PASSWORD -ErrorAction SilentlyContinue
    foreach ($path in @($filePaths)) {
        if ($path) { Remove-Item -LiteralPath $path -Force -ErrorAction SilentlyContinue }
    }
    foreach ($path in @($manifestPath, (Join-Path $root 'release-signing-report.json'), (Join-Path $root 'isolated-test-placeholder.pfx'))) {
        if ($path) { Remove-Item -LiteralPath $path -Force -ErrorAction SilentlyContinue }
    }
    foreach ($directory in $directories) {
        Remove-Item -LiteralPath $directory -Force -ErrorAction SilentlyContinue
    }
    Remove-Item -LiteralPath $root -Force -ErrorAction SilentlyContinue
}
