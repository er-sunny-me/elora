$ErrorActionPreference = 'Stop'
$version = '1.4.0'
$arch = [System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture.ToString()
$targets = @{
    X64 = @('x86_64', 'd06458d3780ff3e39816940d863e3e81cb3b5150ce35d9da482b36f0f832dcad')
    Arm64 = @('aarch64', 'acc9a548e0363799fb23db382f8347b2bc8f7942bbd000cd97942ab724658bb7')
}
if (-not $targets.ContainsKey($arch)) { throw "Unsupported Windows architecture: $arch" }
$target, $expected = $targets[$arch]
$archive = "agent-desktop-v$version-$target-pc-windows-msvc.tar.gz"
$tempFile = [IO.Path]::GetTempFileName()
$repoRoot = Split-Path -Parent $PSScriptRoot
$destination = Join-Path $repoRoot ".tools/agent-desktop/$version"
try {
    Invoke-WebRequest "https://github.com/vercel-labs/agent-desktop/releases/download/v$version/$archive" -OutFile $tempFile
    if ((Get-FileHash -LiteralPath $tempFile -Algorithm SHA256).Hash -ne $expected) {
        throw 'Desktop provider checksum mismatch.'
    }
    New-Item -ItemType Directory -Force -Path $destination | Out-Null
    tar -xf $tempFile -C $destination
    if ($LASTEXITCODE -ne 0) { throw 'Desktop provider extraction failed.' }
} finally {
    Remove-Item -LiteralPath $tempFile -Force
}
