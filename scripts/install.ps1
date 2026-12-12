<#
.SYNOPSIS
    One-Click Windows Installer for Rose AI Desktop Assistant.
.DESCRIPTION
    Run directly from PowerShell (online):
      irm https://raw.githubusercontent.com/er-sunny-me/rose-pc/main/scripts/install.ps1 | iex
    Or locally via Install_Rose.bat / scripts\install.ps1.
#>
[CmdletBinding()]
param(
    [string]$InstallDir = "",
    [switch]$NoLaunch,
    [switch]$SkipShortcut
)

$ErrorActionPreference = "Stop"

function Write-Step($msg) {
    Write-Host "[Rose Setup] $msg" -ForegroundColor Cyan
}

function Refresh-SessionPath {
    $machinePath = [Environment]::GetEnvironmentVariable("Path", "Machine")
    $userPath = [Environment]::GetEnvironmentVariable("Path", "User")
    $env:Path = @($machinePath, $userPath) -join ";"
}

function Test-PythonExecutable($exePath, [string[]]$extraArgs = @()) {
    if (-not $exePath) { return $false }
    try {
        # Rose's dependencies (onnxruntime, numpy) ship wheels for 3.10-3.12 only.
        # A newer system Python (3.13+) must NOT be picked, or pip install fails.
        $allArgs = @($extraArgs) + @("-c", "import sys; raise SystemExit(0 if (3, 10) <= sys.version_info < (3, 13) else 1)")
        & $exePath @allArgs *> $null
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    }
}

function Resolve-PythonCommand {
    # Prefer an explicitly compatible version first: plain "python" may be a
    # too-new release (3.13+) even when a compatible one is also installed.
    $candidates = @(
        @{ Exe = "py"; Args = @("-3.12") },
        @{ Exe = "py"; Args = @("-3.11") },
        @{ Exe = "py"; Args = @("-3.10") },
        @{ Exe = "python"; Args = @() },
        @{ Exe = "py"; Args = @("-3") }
    )
    foreach ($c in $candidates) {
        $cmd = Get-Command $c.Exe -ErrorAction SilentlyContinue
        if ($cmd -and ($cmd.Source -notlike "*\WindowsApps\*") -and (Test-PythonExecutable $cmd.Source $c.Args)) {
            return @{ Exe = $cmd.Source; Args = $c.Args }
        }
    }
    $localPyDirs = @(
        (Join-Path $env:LOCALAPPDATA "Programs\Python\Python312\python.exe"),
        (Join-Path $env:LOCALAPPDATA "Programs\Python\Python311\python.exe"),
        (Join-Path $env:LOCALAPPDATA "Programs\Python\Python310\python.exe"),
        "C:\Program Files\Python312\python.exe",
        "C:\Program Files\Python311\python.exe"
    )
    foreach ($p in $localPyDirs) {
        if ((Test-Path $p) -and (Test-PythonExecutable $p)) {
            return @{ Exe = $p; Args = @() }
        }
    }
    return $null
}

function Ensure-Python {
    $py = Resolve-PythonCommand
    if ($py) { return $py }
    $winget = Get-Command winget -ErrorAction SilentlyContinue
    if (-not $winget) {
        throw "No compatible Python (3.10-3.12) found and winget is unavailable. Install Python 3.12 from https://www.python.org/downloads/windows/ and re-run."
    }
    # Side-by-side install: the user's existing Python is left untouched;
    # Rose's .venv is built from this compatible one.
    Write-Step "No compatible Python (3.10-3.12) found. Installing Python 3.12 alongside your existing Python via winget..."
    & $winget.Source install --id Python.Python.3.12 -e --silent --accept-package-agreements --accept-source-agreements
    Refresh-SessionPath
    $py = Resolve-PythonCommand
    if (-not $py) {
        throw "Python 3.12 installed, please restart PowerShell once and re-run this command."
    }
    return $py
}

function Ensure-RepoFiles([string]$targetDir) {
    $repoUrl = "https://github.com/er-sunny-me/rose-pc.git"
    $zipUrl = "https://github.com/er-sunny-me/rose-pc/archive/refs/heads/main.zip"
    if ((Test-Path (Join-Path $targetDir "app.py")) -and (Test-Path (Join-Path $targetDir "requirements.txt"))) {
        if (Test-Path (Join-Path $targetDir ".git")) {
            $gitCmd = Get-Command git -ErrorAction SilentlyContinue
            if ($gitCmd) {
                $dirty = & $gitCmd.Source -C $targetDir status --porcelain
                if (-not $dirty) {
                    Write-Step "Updating existing repository at $targetDir..."
                    & $gitCmd.Source -C $targetDir pull --ff-only origin main
                } else {
                    Write-Step "Existing repo at $targetDir has local edits; keeping local files."
                }
            }
        }
        return
    }

    New-Item -ItemType Directory -Force -Path $targetDir | Out-Null
    $gitCmd = Get-Command git -ErrorAction SilentlyContinue
    if (-not $gitCmd) {
        $winget = Get-Command winget -ErrorAction SilentlyContinue
        if ($winget) {
            Write-Step "Installing Git via winget..."
            try {
                & $winget.Source install --id Git.Git -e --silent --accept-package-agreements --accept-source-agreements
                Refresh-SessionPath
                $gitCmd = Get-Command git -ErrorAction SilentlyContinue
            } catch { }
        }
    }

    if ($gitCmd) {
        Write-Step "Cloning Rose repository into $targetDir..."
        $tmpClone = Join-Path ([IO.Path]::GetTempPath()) ("rose-clone-" + [Guid]::NewGuid().ToString("N").Substring(0, 8))
        try {
            & $gitCmd.Source clone --depth 1 $repoUrl $tmpClone
            if ($LASTEXITCODE -ne 0) { throw "git clone failed ($LASTEXITCODE)" }
            Copy-Item -Path (Join-Path $tmpClone "*") -Destination $targetDir -Recurse -Force
            if (Test-Path (Join-Path $tmpClone ".git")) {
                Copy-Item -Path (Join-Path $tmpClone ".git") -Destination $targetDir -Recurse -Force
            }
            if (Test-Path (Join-Path $tmpClone ".env.example")) {
                Copy-Item -Path (Join-Path $tmpClone ".env.example") -Destination $targetDir -Force
            }
            if (Test-Path (Join-Path $tmpClone ".gitignore")) {
                Copy-Item -Path (Join-Path $tmpClone ".gitignore") -Destination $targetDir -Force
            }
        } finally {
            if (Test-Path $tmpClone) { Remove-Item -Recurse -Force $tmpClone -ErrorAction SilentlyContinue }
        }
    } else {
        Write-Step "Downloading Rose ZIP package into $targetDir..."
        $zipFile = Join-Path ([IO.Path]::GetTempPath()) ("rose-main-" + [Guid]::NewGuid().ToString("N").Substring(0, 8) + ".zip")
        $extractDir = Join-Path ([IO.Path]::GetTempPath()) ("rose-ext-" + [Guid]::NewGuid().ToString("N").Substring(0, 8))
        try {
            Invoke-WebRequest -Uri $zipUrl -OutFile $zipFile -UseBasicParsing
            Expand-Archive -Path $zipFile -DestinationPath $extractDir -Force
            $inner = Get-ChildItem $extractDir -Directory | Select-Object -First 1
            if (-not $inner) { throw "Downloaded archive was empty." }
            Copy-Item -Path (Join-Path $inner.FullName "*") -Destination $targetDir -Recurse -Force
            if (Test-Path (Join-Path $inner.FullName ".env.example")) {
                Copy-Item -Path (Join-Path $inner.FullName ".env.example") -Destination $targetDir -Force
            }
        } finally {
            Remove-Item -Force $zipFile -ErrorAction SilentlyContinue
            Remove-Item -Recurse -Force $extractDir -ErrorAction SilentlyContinue
        }
    }
}

function New-RoseShortcut([string]$lnkPath, [string]$targetExe, [string]$argsStr, [string]$workDir, [string]$iconPath) {
    $parent = Split-Path -Parent $lnkPath
    if ($parent -and -not (Test-Path $parent)) { New-Item -ItemType Directory -Force -Path $parent | Out-Null }
    $ws = New-Object -ComObject WScript.Shell
    $sc = $ws.CreateShortcut($lnkPath)
    $sc.TargetPath = $targetExe
    $sc.Arguments = $argsStr
    $sc.WorkingDirectory = $workDir
    $sc.Description = "Rose AI Desktop Assistant"
    if ($iconPath -and (Test-Path $iconPath)) {
        $sc.IconLocation = "$iconPath,0"
    }
    $sc.Save()
}

function Install-RoseCommand([string]$target, [string]$venvPython) {
    # Global `rose` command (X, 12 Dec 2026): a tiny rose.cmd shim in
    # %LOCALAPPDATA%\Rose\bin + that folder on the USER Path (no admin).
    # `rose` = GUI, `rose gui` = GUI, `rose chat` = terminal chat.
    # Re-running the installer rewrites the shim (update-safe) and the
    # Path entry is added only once.
    $binDir = Join-Path $env:LOCALAPPDATA "Rose\bin"
    New-Item -ItemType Directory -Force -Path $binDir | Out-Null
    $shim = Join-Path $binDir "rose.cmd"
    $appPy = Join-Path $target "app.py"
    $content = "@echo off`r`n`"$venvPython`" `"$appPy`" %*`r`n"
    Set-Content -Path $shim -Value $content -Encoding ASCII -NoNewline
    $userPath = [Environment]::GetEnvironmentVariable("Path", "User")
    $parts = @()
    if ($userPath) { $parts = $userPath -split ";" | Where-Object { $_ } }
    if ($parts -notcontains $binDir) {
        [Environment]::SetEnvironmentVariable("Path", (($parts + $binDir) -join ";"), "User")
    }
    if (($env:Path -split ";") -notcontains $binDir) { $env:Path = "$env:Path;$binDir" }
    Write-Step "Global command ready: rose (GUI) / rose gui / rose chat - open a NEW terminal to use it."
}

function Install-RoseMain {
    $target = $InstallDir
    if (-not $target -and $env:ROSE_INSTALL_DIR) { $target = $env:ROSE_INSTALL_DIR }
    if (-not $target -and $PSScriptRoot) {
        $candRoot = Split-Path -Parent $PSScriptRoot
        if ((Test-Path (Join-Path $candRoot "app.py")) -and (Test-Path (Join-Path $candRoot "requirements.txt"))) {
            $target = $candRoot
        }
    }
    if (-not $target) {
        $target = Join-Path $env:LOCALAPPDATA "Rose"
    }

    $skipLaunch = $NoLaunch.IsPresent -or ($env:ROSE_NO_LAUNCH -eq "1")
    $skipLnk = $SkipShortcut.IsPresent -or ($env:ROSE_SKIP_SHORTCUT -eq "1")

    Write-Step "Target directory: $target"
    $pyCmd = Ensure-Python
    Ensure-RepoFiles $target

    $venvDir = Join-Path $target ".venv"
    $venvPython = Join-Path $venvDir "Scripts\python.exe"
    $venvPythonW = Join-Path $venvDir "Scripts\pythonw.exe"

    if ((Test-Path $venvPython) -and (-not (Test-PythonExecutable $venvPython))) {
        # An earlier run may have built .venv from an incompatible Python
        # (e.g. 3.13+); pip would keep failing inside it. Rebuild it.
        Write-Step "Existing .venv uses an incompatible Python. Rebuilding it..."
        Remove-Item -Recurse -Force $venvDir
    }
    if (-not (Test-Path $venvPython)) {
        Write-Step "Creating Python virtual environment (.venv)..."
        $mkArgs = @($pyCmd.Args) + @("-m", "venv", $venvDir)
        & $pyCmd.Exe @mkArgs
        if ($LASTEXITCODE -ne 0) { throw "Failed to create virtual environment." }
    }

    Write-Step "Installing / verifying Python dependencies..."
    & $venvPython -m pip install --upgrade pip --quiet
    & $venvPython -m pip install -r (Join-Path $target "requirements.txt")
    if ($LASTEXITCODE -ne 0) { throw "pip install failed." }

    $webDist = Join-Path $target "web\dist\index.html"
    if (-not (Test-Path $webDist)) {
        $npm = Get-Command npm -ErrorAction SilentlyContinue
        if ($npm) {
            Write-Step "Building Web UI bundle..."
            Push-Location (Join-Path $target "web")
            try {
                if (-not (Test-Path "node_modules")) { & $npm.Source install }
                & $npm.Source run build
            } finally {
                Pop-Location
            }
        } else {
            Write-Warning "web\dist\index.html missing and npm not found. Install Node.js or pull pre-built web/dist."
        }
    } else {
        Write-Step "Pre-built Web UI found (Node.js not required)."
    }

    $envFile = Join-Path $target ".env"
    $envExample = Join-Path $target ".env.example"
    if ((-not (Test-Path $envFile)) -and (Test-Path $envExample)) {
        Copy-Item $envExample $envFile
        Write-Step "Created .env template (add GEMINI_API_KEY in Settings on first launch)."
    }

    Write-Step "Generating Rose desktop icon..."
    $icoPath = ""
    try {
        Push-Location $target
        $icoOut = & $venvPython -c "from src.integrations.tray_icon import ensure_rose_ico; print(ensure_rose_ico() or '')"
        if ($icoOut -and (Test-Path $icoOut.Trim())) {
            $icoPath = $icoOut.Trim()
        }
    } catch {
    } finally {
        Pop-Location
    }

    if (-not $skipLnk) {
        $launchExe = if (Test-Path $venvPythonW) { $venvPythonW } else { $venvPython }
        $desktopLnk = Join-Path ([Environment]::GetFolderPath("Desktop")) "Rose AI.lnk"
        $programsLnk = Join-Path ([Environment]::GetFolderPath("Programs")) "Rose AI.lnk"
        New-RoseShortcut $desktopLnk $launchExe "app.py --tray" $target $icoPath
        New-RoseShortcut $programsLnk $launchExe "app.py --tray" $target $icoPath
        Write-Step "Created Desktop & Start Menu shortcut: Rose AI"
    }

    Install-RoseCommand $target $venvPython

    Write-Host ""
    Write-Host "Rose AI is installed cleanly at: $target" -ForegroundColor Green
    if (-not $skipLaunch) {
        Write-Step "Launching Rose AI Desktop App (System Tray + Browser Dashboard)..."
        $launchExe = if (Test-Path $venvPythonW) { $venvPythonW } else { $venvPython }
        Start-Process -FilePath $launchExe -ArgumentList "app.py --tray" -WorkingDirectory $target
    }
}

Install-RoseMain
