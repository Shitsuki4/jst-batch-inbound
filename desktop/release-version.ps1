param([string]$Version = "")

$ErrorActionPreference = "Stop"
$project = Join-Path $PSScriptRoot "src\Receiving.Native.csproj"
$nodes = @(Select-Xml -LiteralPath $project -XPath "/Project/PropertyGroup/Version")
if ($nodes.Count -ne 1) {
    throw "Expected exactly one project <Version>, found $($nodes.Count)"
}
$projectVersion = $nodes[0].Node.InnerText.Trim()
if ($projectVersion -cnotmatch '^[0-9]+\.[0-9]+\.[0-9]+\z') {
    throw "Project version must be MAJOR.MINOR.PATCH: $projectVersion"
}
if ($Version -and $Version -cne $projectVersion) {
    throw "Requested version $Version does not match project version $projectVersion"
}
$projectVersion
