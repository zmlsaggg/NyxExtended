# Builds the Nyx installer: dist\Nyx-<version>-x64-setup.exe
#   powershell -ExecutionPolicy Bypass -File installer\build.ps1 [-Version 0.2.0]
# Needs Rust, uv and Inno Setup 6. The installer carries its own Python, so users need nothing else.
param([string]$Version = "0.1.0")
$ErrorActionPreference = "Stop"
$root  = Split-Path $PSScriptRoot -Parent
$build = Join-Path $PSScriptRoot "build"
$stage = Join-Path $build "Nyx"

# Keep the executable's embedded version in sync with the installer/release tag.
$env:NYX_APP_VERSION = $Version

Write-Host "== bar"
cargo build --release --manifest-path (Join-Path $root "bar\Cargo.toml")
if ($LASTEXITCODE) { throw "cargo build failed" }

Write-Host "== python"
if (Test-Path $stage) { Remove-Item $stage -Recurse -Force }
New-Item -ItemType Directory -Force $stage | Out-Null
$uvpy = Join-Path $build "uvpy"
uv python install 3.12 --install-dir $uvpy --no-bin
if ($LASTEXITCODE) { throw "uv python install failed" }
$py = Get-ChildItem $uvpy -Directory -Filter "cpython-3.12*" | Sort-Object Name | Select-Object -Last 1
Copy-Item $py.FullName (Join-Path $stage "python") -Recurse
Remove-Item (Join-Path $stage "python\Lib\EXTERNALLY-MANAGED") -ErrorAction SilentlyContinue
$python = Join-Path $stage "python\python.exe"
uv pip install --python $python --break-system-packages --no-cache -r (Join-Path $root "requirements.txt")
if ($LASTEXITCODE) { throw "pip install failed" }
# Things Nyx never uses: test suites, IDLE, Tk, pip's own cache.
foreach ($d in "Lib\test", "Lib\idlelib", "Lib\tkinter", "Lib\turtledemo", "tcl", "Lib\ensurepip") {
    $p = Join-Path $stage "python\$d"
    if (Test-Path $p) { Remove-Item $p -Recurse -Force }
}
Get-ChildItem (Join-Path $stage "python\Lib\site-packages") -Recurse -Directory |
    Where-Object { $_.Name -in "tests", "__pycache__" } | Remove-Item -Recurse -Force
# OpenCV's video file reader (40 MB; Nyx never opens video files), pip, headers, the pywin32 help.
$sp = Join-Path $stage "python\Lib\site-packages"
foreach ($d in "$sp\cv2\opencv_videoio_ffmpeg*.dll", "$sp\pip", "$sp\pip-*.dist-info", "$sp\PyWin32.chm",
               (Join-Path $stage "python\include"), (Join-Path $stage "python\libs")) {
    Get-Item $d -ErrorAction SilentlyContinue | Remove-Item -Recurse -Force
}

Write-Host "== app"
robocopy (Join-Path $root "nyx") (Join-Path $stage "nyx") /E /XD __pycache__ /XF *.pyc /NFL /NDL /NJH /NJS | Out-Null
Copy-Item (Join-Path $root "bar\target\release\nyx.exe") $stage
Copy-Item (Join-Path $root "README.md") $stage
Copy-Item (Join-Path $PSScriptRoot "nyx.ico") $stage
& $python -m compileall -q -j 0 (Join-Path $stage "nyx") | Out-Null

Write-Host "== check"
& $python -c "import sys; sys.path.insert(0, r'$stage\nyx'); import v2_stream, voice, slip_mcp, brains, realtime_provider, model_policy, no_api_browser; import cv2, numpy, win32gui, winrt.windows.media.ocr, google.genai, mcp, livekit; print('imports ok')"
if ($LASTEXITCODE) { throw "the bundled Python can't import Nyx" }
# Separate processes: soundcard sets a COM mode that makes comtypes/pycaw refuse to import afterwards.
& $python -c "import pycaw.pycaw, psutil, comtypes; print('audio imports ok')"
if ($LASTEXITCODE) { throw "the bundled Python can't import audio deps" }
& $python -c "import soundcard; print('soundcard import ok')"
if ($LASTEXITCODE) { throw "the bundled Python can't import soundcard" }

Write-Host "== installer"
$iscc = @("$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe", "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe") |
    Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $iscc) { throw "Inno Setup 6 not found (winget install JRSoftware.InnoSetup)" }
& $iscc /Q "/DAppVersion=$Version" (Join-Path $PSScriptRoot "nyx.iss")
if ($LASTEXITCODE) { throw "ISCC failed" }
Get-Item (Join-Path $root "dist\Nyx-$Version-x64-setup.exe") | Format-Table Name, @{n="MB"; e={[math]::Round($_.Length / 1MB)}}
