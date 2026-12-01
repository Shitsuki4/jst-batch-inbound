[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$ReleaseRoot,

    [Parameter(Mandatory = $true)]
    [ValidatePattern('^[0-9]+\.[0-9]+\.[0-9]+$')]
    [string]$Version,

    [ValidateSet('Sign', 'VerifyOnly')]
    [string]$Mode = 'VerifyOnly',

    # This switch is deliberately separate from -Mode Sign. A local or PR caller
    # must not be able to turn an ordinary verification into a signing operation
    # by accident.
    [switch]$EnableSigning,

    [string]$CertificatePath = '',
    [string]$CertificatePasswordEnv = 'RELEASE_SIGNING_PFX_PASSWORD',
    [string]$SignTool = '',
    [string]$TimestampUrl = 'https://timestamp.digicert.com',
    [string]$ExpectedPublisher = '',
    [string]$ReportPath = ''
)

$ErrorActionPreference = 'Stop'

function Resolve-ExistingFile {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Description
    )

    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        throw "$Description was not found: $Path"
    }
    return (Resolve-Path -LiteralPath $Path).Path
}

function Resolve-InstallerFiles {
    param([Parameter(Mandatory = $true)][string]$Root)

    $names = @(
        "ReceivingAssistant-$Version-Offline-Setup.exe",
        "ReceivingAssistant-Deps-$Version-Setup.exe",
        "ReceivingAssistant-$Version-Upgrade-Setup.exe"
    )
    $result = [ordered]@{}
    foreach ($name in $names) {
        $matches = @(Get-ChildItem -LiteralPath $Root -Recurse -File -Filter $name -ErrorAction Stop |
            Where-Object { $_.Name -ceq $name })
        if ($matches.Count -ne 1) {
            throw "Expected exactly one release installer named '$name' below $Root, found $($matches.Count)"
        }
        $result[$name] = $matches[0].FullName
    }
    return $result
}

function Resolve-SignToolPath {
    param([string]$Requested)

    if ($Requested) {
        return Resolve-ExistingFile -Path $Requested -Description 'signtool.exe'
    }

    $command = Get-Command signtool.exe -ErrorAction SilentlyContinue
    if ($command) {
        return $command.Source
    }

    $kitRoots = @(
        (Join-Path ${env:ProgramFiles(x86)} 'Windows Kits\10\bin'),
        (Join-Path $env:ProgramFiles 'Windows Kits\10\bin')
    ) | Where-Object { $_ }
    $candidate = $kitRoots |
        Where-Object { Test-Path -LiteralPath $_ -PathType Container } |
        ForEach-Object { Get-ChildItem -LiteralPath $_ -Recurse -File -Filter signtool.exe -ErrorAction SilentlyContinue } |
        Sort-Object FullName -Descending |
        Select-Object -First 1
    if (-not $candidate) {
        throw 'signtool.exe was not found on PATH or in the Windows 10 SDK'
    }
    return $candidate.FullName
}

function Get-SignatureInfo {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Name
    )

    $signature = Get-AuthenticodeSignature -LiteralPath $Path
    if ($signature.Status -ne 'Valid') {
        throw "Authenticode verification failed for ${Name}: status=$($signature.Status), statusMessage=$($signature.StatusMessage)"
    }
    if (-not $signature.SignerCertificate) {
        throw "Authenticode verification produced no signer certificate for $Name"
    }
    if (-not $signature.TimeStamperCertificate) {
        throw "Authenticode signature has no trusted timestamp for $Name"
    }

    $subject = $signature.SignerCertificate.Subject
    if ($ExpectedPublisher -and -not [string]::Equals($subject, $ExpectedPublisher, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "Unexpected signer for ${Name}: '$subject' does not match the configured publisher subject"
    }

    return [ordered]@{
        file = $Name
        status = [string]$signature.Status
        signer = $subject
        timestampSigner = $signature.TimeStamperCertificate.Subject
        sha256 = (Get-FileHash -Algorithm SHA256 -LiteralPath $Path).Hash.ToLowerInvariant()
    }
}

function Update-FinalManifest {
    param(
        [Parameter(Mandatory = $true)][string]$Root,
        [Parameter(Mandatory = $true)][System.Collections.IDictionary]$Files,
        [Parameter(Mandatory = $true)][string]$ManifestPath
    )

    if (-not (Test-Path -LiteralPath $ManifestPath -PathType Leaf)) {
        throw "SHA256 manifest was not found: $ManifestPath"
    }

    $raw = [System.IO.File]::ReadAllText($ManifestPath)
    $newline = if ($raw.Contains("`r`n")) { "`r`n" } else { "`n" }
    $lines = [System.Collections.Generic.List[string]]::new()
    foreach ($line in ($raw -split "`r?`n")) {
        if ($line -ne '' -or $raw.EndsWith("`n") -eq $false) {
            $lines.Add($line)
        }
    }

    foreach ($name in $Files.Keys) {
        $actual = (Get-FileHash -Algorithm SHA256 -LiteralPath $Files[$name]).Hash.ToLowerInvariant()
        $escapedName = [regex]::Escape($name)
        $indices = @(
            for ($i = 0; $i -lt $lines.Count; $i++) {
                if ($lines[$i] -match "^[0-9a-fA-F]{64}  $escapedName$") { $i }
            }
        )
        if ($indices.Count -ne 1) {
            throw "SHA256 manifest must contain exactly one entry for $name, found $($indices.Count)"
        }
        $lines[$indices[0]] = "$actual  $name"
    }

    $text = ($lines -join $newline) + $newline
    [System.IO.File]::WriteAllText($ManifestPath, $text, [System.Text.ASCIIEncoding]::new())

    foreach ($name in $Files.Keys) {
        $expected = (Get-FileHash -Algorithm SHA256 -LiteralPath $Files[$name]).Hash.ToLowerInvariant()
        $entry = [System.IO.File]::ReadAllLines($ManifestPath) |
            Where-Object { $_ -eq "$expected  $name" }
        if (@($entry).Count -ne 1) {
            throw "Final SHA256 manifest verification failed for $name"
        }
    }
}

if (-not (Test-Path -LiteralPath $ReleaseRoot -PathType Container)) {
    throw "Release asset directory was not found: $ReleaseRoot"
}
$ReleaseRoot = (Resolve-Path -LiteralPath $ReleaseRoot).Path
if (-not $ReportPath) {
    $ReportPath = Join-Path $ReleaseRoot 'release-signing-report.json'
} elseif (-not [System.IO.Path]::IsPathRooted($ReportPath)) {
    $ReportPath = Join-Path $ReleaseRoot $ReportPath
}
$ReportPath = [System.IO.Path]::GetFullPath($ReportPath)
$manifestPath = Join-Path $ReleaseRoot 'SHA256SUMS.txt'
$files = Resolve-InstallerFiles -Root $ReleaseRoot

if ($Mode -eq 'Sign') {
    if (-not $EnableSigning) {
        throw 'Signing is disabled. A protected release job must pass -EnableSigning explicitly.'
    }
    $CertificatePath = Resolve-ExistingFile -Path $CertificatePath -Description 'signing certificate'
    if ([string]::IsNullOrWhiteSpace($TimestampUrl) -or $TimestampUrl -notmatch '^https://') {
        throw 'TimestampUrl must be an HTTPS URL'
    }
    if ([string]::IsNullOrWhiteSpace($ExpectedPublisher)) {
        throw 'ExpectedPublisher must identify the trusted release publisher before signing'
    }
    $password = [Environment]::GetEnvironmentVariable($CertificatePasswordEnv)
    if ([string]::IsNullOrEmpty($password)) {
        throw "Signing password environment variable '$CertificatePasswordEnv' is empty"
    }
    $signToolPath = Resolve-SignToolPath -Requested $SignTool

    foreach ($name in $files.Keys) {
        Write-Host "Signing $name"
        $signArgs = @(
            'sign',
            '/fd', 'SHA256',
            '/td', 'SHA256',
            '/tr', $TimestampUrl,
            '/f', $CertificatePath,
            '/p', $password,
            '/d', "收货小助手 $Version",
            $files[$name]
        )
        & $signToolPath @signArgs
        if ($LASTEXITCODE -ne 0) {
            throw "signtool.exe failed for $name with exit code $LASTEXITCODE"
        }
    }
}

$signatureInfo = [System.Collections.Generic.List[object]]::new()
foreach ($name in $files.Keys) {
    Write-Host "Verifying Authenticode signature: $name"
    $signatureInfo.Add((Get-SignatureInfo -Path $files[$name] -Name $name))
}

# Signatures change the installer bytes. Always rewrite and then re-read the
# final manifest only after all three signatures have passed verification.
Update-FinalManifest -Root $ReleaseRoot -Files $files -ManifestPath $manifestPath

$report = [ordered]@{
    schema = 1
    version = $Version
    mode = if ($Mode -eq 'Sign') { 'signed' } else { 'verified-only' }
    timestampUrl = if ($Mode -eq 'Sign') { $TimestampUrl } else { $null }
    installers = @($signatureInfo)
}
[System.IO.File]::WriteAllText(
    $ReportPath,
    (($report | ConvertTo-Json -Depth 8) + "`r`n"),
    [System.Text.UTF8Encoding]::new($false))

Write-Host "Verified $($files.Count) release installers and regenerated $manifestPath"
