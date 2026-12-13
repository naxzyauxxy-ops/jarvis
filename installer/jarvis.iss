; Inno Setup script — per-user install (no admin rights), Start-menu shortcut, optional autostart.
#ifndef AppVersion
  #define AppVersion "1.0.0"
#endif

[Setup]
AppId={{6B7D1C2E-4A8F-4E0B-9D7A-1F3C5E9A2B44}
AppName=J.A.R.V.I.S.
AppVersion={#AppVersion}
AppPublisher=JARVIS Assistant
DefaultDirName={localappdata}\Programs\JARVIS
DefaultGroupName=J.A.R.V.I.S.
PrivilegesRequired=lowest
OutputDir=Output
OutputBaseFilename=JARVIS-Setup-{#AppVersion}
SetupIconFile=..\assets\jarvis.ico
UninstallDisplayIcon={app}\JARVIS.exe
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=yes

[Tasks]
Name: "autostart"; Description: "Start J.A.R.V.I.S. when I sign in to Windows"; GroupDescription: "Startup:"
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Shortcuts:"; Flags: unchecked

[Files]
Source: "..\dist\JARVIS\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\J.A.R.V.I.S."; Filename: "{app}\JARVIS.exe"
Name: "{group}\Uninstall J.A.R.V.I.S."; Filename: "{uninstallexe}"
Name: "{userdesktop}\J.A.R.V.I.S."; Filename: "{app}\JARVIS.exe"; Tasks: desktopicon

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "JARVIS"; \
  ValueData: """{app}\JARVIS.exe"" --minimized"; Flags: uninsdeletevalue; Tasks: autostart

[Run]
Filename: "{app}\JARVIS.exe"; Description: "Launch J.A.R.V.I.S."; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "{cmd}"; Parameters: "/C taskkill /IM JARVIS.exe /F"; Flags: runhidden; RunOnceId: "KillJarvis"
