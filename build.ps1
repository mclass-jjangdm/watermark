# PDF 워터마크 제거기 빌드: exe(PyInstaller) -> 설치 파일(Inno Setup)
# 사용법: powershell -ExecutionPolicy Bypass -File build.ps1
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
$env:PYTHONIOENCODING = "utf-8"

Write-Host "[1/4] 의존 패키지 설치"
python -m pip install --quiet -r requirements.txt pyinstaller

Write-Host "[2/4] 아이콘 생성"
python make_icon.py

Write-Host "[3/4] 실행 파일(exe) 빌드"
# 실행 중인 앱이 exe를 잡고 있으면 덮어쓰기에 실패하고 예전 exe가 그대로 남으므로 먼저 끄고 지운다
Get-Process WatermarkCleaner -ErrorAction SilentlyContinue | Stop-Process -Force
Remove-Item "dist\WatermarkCleaner.exe" -Force -ErrorAction SilentlyContinue
python -m PyInstaller --noconfirm --clean --onefile --windowed `
    --name WatermarkCleaner --icon app.ico `
    --version-file version_info.txt `
    --exclude-module onnxruntime --exclude-module numpy --exclude-module matplotlib `
    --exclude-module pandas --exclude-module scipy --exclude-module IPython `
    app.py
if ($LASTEXITCODE -ne 0 -or -not (Test-Path "dist\WatermarkCleaner.exe")) { throw "exe 빌드 실패" }
if ((Get-Item "dist\WatermarkCleaner.exe").LastWriteTime -lt (Get-Item "engine.py").LastWriteTime) {
    throw "dist\WatermarkCleaner.exe 가 최신 소스보다 오래되었습니다."
}

Write-Host "[4/4] 설치 파일 빌드"
$iscc = @(
    "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe",
    "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
    "$env:ProgramFiles\Inno Setup 6\ISCC.exe"
) | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $iscc) { throw "Inno Setup 6가 필요합니다: winget install JRSoftware.InnoSetup" }
& $iscc installer.iss
Write-Host "완료: dist\WatermarkCleaner_Setup.exe"
