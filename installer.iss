; PDF 워터마크 제거기 설치 스크립트 (Inno Setup 6)
#define MyAppName "PDF 워터마크 제거기"
#define MyAppVersion "1.0.0"
#define MyAppExe "WatermarkCleaner.exe"

[Setup]
AppId={{7B1E5C52-3F0A-4E43-9C41-5A3B0C8D2E11}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
DefaultDirName={autopf}\WatermarkCleaner
DefaultGroupName={#MyAppName}
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
OutputDir=dist
OutputBaseFilename=WatermarkCleaner_Setup
SetupIconFile=app.ico
UninstallDisplayIcon={app}\{#MyAppExe}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
ArchitecturesInstallIn64BitMode=x64compatible

[Languages]
Name: "korean"; MessagesFile: "compiler:Languages\Korean.isl"

[Tasks]
Name: "desktopicon"; Description: "바탕 화면에 바로 가기 만들기"; GroupDescription: "추가 작업:"
Name: "pdfmenu"; Description: "PDF 파일 우클릭 메뉴에 '워터마크 제거기로 열기' 추가"; GroupDescription: "추가 작업:"; Flags: unchecked

[Files]
Source: "dist\{#MyAppExe}"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExe}"; Tasks: desktopicon

[Registry]
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.pdf\shell\WatermarkCleaner"; ValueType: string; ValueName: ""; ValueData: "워터마크 제거기로 열기"; Flags: uninsdeletekey; Tasks: pdfmenu
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.pdf\shell\WatermarkCleaner"; ValueType: string; ValueName: "Icon"; ValueData: "{app}\{#MyAppExe}"; Tasks: pdfmenu
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.pdf\shell\WatermarkCleaner\command"; ValueType: string; ValueName: ""; ValueData: """{app}\{#MyAppExe}"" ""%1"""; Tasks: pdfmenu

[Run]
Filename: "{app}\{#MyAppExe}"; Description: "지금 실행"; Flags: nowait postinstall skipifsilent
