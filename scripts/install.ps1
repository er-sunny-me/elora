<#
.SYNOPSIS
    One-Click Windows Installer for Elora AI Desktop Assistant.
.DESCRIPTION
    Run directly from PowerShell (online):
      irm https://raw.githubusercontent.com/er-sunny-me/elora/main/scripts/install.ps1 | iex
    Or locally via Install_Elora.bat / scripts\install.ps1.
#>
[CmdletBinding()]
param(
    [string]$InstallDir = "",
    [switch]$NoLaunch,
    [switch]$SkipShortcut
)

$ErrorActionPreference = "Stop"

function Write-Step($msg) {
    Write-Host "[Elora Setup] $msg" -ForegroundColor Cyan
}

function Refresh-SessionPath {
    $machinePath = [Environment]::GetEnvironmentVariable("Path", "Machine")
    $userPath = [Environment]::GetEnvironmentVariable("Path", "User")
    $env:Path = @($machinePath, $userPath) -join ";"
}

function Test-PythonExecutable($exePath, [string[]]$extraArgs = @()) {
    if (-not $exePath) { return $false }
    try {
        $allArgs = @($extraArgs) + @("-c", "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)")
        & $exePath @allArgs *> $null
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    }
}

function Resolve-PythonCommand {
    $candidates = @(
        @{ Exe = "python"; Args = @() },
        @{ Exe = "py"; Args = @("-3.12") },
        @{ Exe = "py"; Args = @("-3.11") },
        @{ Exe = "py"; Args = @("-3.10") },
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
        throw "Python 3.10+ not found and winget is unavailable. Install Python 3.11 from https://www.python.org/downloads/windows/ and re-run."
    }
    Write-Step "Python 3.10+ not found. Installing Python 3.11 via winget..."
    & $winget.Source install --id Python.Python.3.11 -e --silent --accept-package-agreements --accept-source-agreements
    Refresh-SessionPath
    $py = Resolve-PythonCommand
    if (-not $py) {
        throw "Python 3.11 installed, please restart PowerShell once and re-run this command."
    }
    return $py
}

function Ensure-RepoFiles([string]$targetDir) {
    $repoUrl = "https://github.com/er-sunny-me/elora.git"
    $zipUrl = "https://github.com/er-sunny-me/elora/archive/refs/heads/main.zip"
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
        Write-Step "Cloning Elora repository into $targetDir..."
        $tmpClone = Join-Path ([IO.Path]::GetTempPath()) ("elora-clone-" + [Guid]::NewGuid().ToString("N").Substring(0, 8))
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
        Write-Step "Downloading Elora ZIP package into $targetDir..."
        $zipFile = Join-Path ([IO.Path]::GetTempPath()) ("elora-main-" + [Guid]::NewGuid().ToString("N").Substring(0, 8) + ".zip")
        $extractDir = Join-Path ([IO.Path]::GetTempPath()) ("elora-ext-" + [Guid]::NewGuid().ToString("N").Substring(0, 8))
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

function New-EloraShortcut([string]$lnkPath, [string]$targetExe, [string]$argsStr, [string]$workDir, [string]$iconPath) {
    $parent = Split-Path -Parent $lnkPath
    if ($parent -and -not (Test-Path $parent)) { New-Item -ItemType Directory -Force -Path $parent | Out-Null }
    $ws = New-Object -ComObject WScript.Shell
    $sc = $ws.CreateShortcut($lnkPath)
    $sc.TargetPath = $targetExe
    $sc.Arguments = $argsStr
    $sc.WorkingDirectory = $workDir
    $sc.Description = "Elora AI Desktop Assistant"
    if ($iconPath -and (Test-Path $iconPath)) {
        $sc.IconLocation = "$iconPath,0"
    }
    $sc.Save()
}

function Install-EloraMain {
    $target = $InstallDir
    if (-not $target -and $env:ELORA_INSTALL_DIR) { $target = $env:ELORA_INSTALL_DIR }
    if (-not $target -and $PSScriptRoot) {
        $candRoot = Split-Path -Parent $PSScriptRoot
        if ((Test-Path (Join-Path $candRoot "app.py")) -and (Test-Path (Join-Path $candRoot "requirements.txt"))) {
            $target = $candRoot
        }
    }
    if (-not $target) {
        $target = Join-Path $env:LOCALAPPDATA "Elora"
    }

    $skipLaunch = $NoLaunch.IsPresent -or ($env:ELORA_NO_LAUNCH -eq "1")
    $skipLnk = $SkipShortcut.IsPresent -or ($env:ELORA_SKIP_SHORTCUT -eq "1")

    Write-Step "Target directory: $target"
    $pyCmd = Ensure-Python
    Ensure-RepoFiles $target

    $venvDir = Join-Path $target ".venv"
    $venvPython = Join-Path $venvDir "Scripts\python.exe"
    $venvPythonW = Join-Path $venvDir "Scripts\pythonw.exe"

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

    Write-Step "Generating Elora desktop icon..."
    $icoPath = ""
    try {
        Push-Location $target
        $icoOut = & $venvPython -c "from src.integrations.tray_icon import ensure_elora_ico; print(ensure_elora_ico() or '')"
        if ($icoOut -and (Test-Path $icoOut.Trim())) {
            $icoPath = $icoOut.Trim()
        }
    } catch {
    } finally {
        Pop-Location
    }

    if (-not $skipLnk) {
        $launchExe = if (Test-Path $venvPythonW) { $venvPythonW } else { $venvPython }
        $desktopLnk = Join-Path ([Environment]::GetFolderPath("Desktop")) "Elora AI.lnk"
        $programsLnk = Join-Path ([Environment]::GetFolderPath("Programs")) "Elora AI.lnk"
        New-EloraShortcut $desktopLnk $launchExe "app.py --tray" $target $icoPath
        New-EloraShortcut $programsLnk $launchExe "app.py --tray" $target $icoPath
        Write-Step "Created Desktop & Start Menu shortcut: Elora AI"
    }

    Write-Host ""
    Write-Host "Elora AI is installed cleanly at: $target" -ForegroundColor Green
    if (-not $skipLaunch) {
        Write-Step "Launching Elora AI Desktop App (System Tray + Browser Dashboard)..."
        $launchExe = if (Test-Path $venvPythonW) { $venvPythonW } else { $venvPython }
        Start-Process -FilePath $launchExe -ArgumentList "app.py --tray" -WorkingDirectory $target
    }
}

Install-EloraMain
