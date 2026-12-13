; Inno Setup script for MSI Mystic Light Bridge for Home Assistant
; Build with: iscc /DMyAppVersion=1.0.0 installer\MSI-Mystic-Light-Bridge.iss

#ifndef MyAppVersion
  #define MyAppVersion "1.0.0"
#endif

#define MyAppName "MSI Mystic Light Bridge"
#define MyAppPublisher "var-gr"
#define MyAppURL "https://github.com/var-gr/ha-mystic-light"
#define MyAppExeName "MSI-Mystic-Light-Bridge.exe"

[Setup]
AppId={{7E70C1A4-5F31-4B89-9D24-8A4C72E1B901}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}/issues
AppUpdatesURL={#MyAppURL}/releases
DefaultDirName={autopf}\MSI Mystic Light Bridge
DefaultGroupName={#MyAppName}
AllowNoIcons=yes
LicenseFile=..\LICENSE
OutputDir=..\release
OutputBaseFilename=MSI-Mystic-Light-Bridge-Setup-v{#MyAppVersion}
SetupIconFile=..\bridge\assets\icon_active.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=admin
CloseApplications=yes
RestartApplications=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "service"; Description: "Install Windows Background Service (recommended — no admin prompts needed later)"; GroupDescription: "Service & Hardware:"; Flags: checkedonce
Name: "firewall"; Description: "Allow TCP port 7420 in Windows Firewall (Private/Domain LAN for Home Assistant)"; GroupDescription: "Service & Hardware:"; Flags: checkedonce
Name: "pawnio"; Description: "Install signed PawnIO 2.x driver (enables direct DDR5/DDR4 RGB RAM sync)"; GroupDescription: "Service & Hardware:"; Flags: checkedonce
Name: "autostart"; Description: "Start System Tray App automatically when signing in to Windows"; GroupDescription: "Shortcuts & Startup:"; Flags: checkedonce
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Shortcuts & Startup:"; Flags: unchecked

[Files]
Source: "..\dist\MSI-Mystic-Light-Bridge.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\dist\MSI-Mystic-Light-Bridge.exe"; DestDir: "{app}"; DestName: "MSI-Mystic-Light-Bridge-Service.exe"; Flags: ignoreversion
Source: "setup_service.ps1"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\README.md"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\LICENSE"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{group}\Open Settings & API Keys"; Filename: "{app}\{#MyAppExeName}"; Parameters: "--open-settings"
Name: "{group}\Uninstall {#MyAppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "MSIMysticLightBridge"; ValueData: """{app}\{#MyAppExeName}"""; Flags: uninsdeletevalue; Tasks: autostart

[Run]
Filename: "powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -File ""{app}\setup_service.ps1"" -Action install -InstallDir ""{app}"" -InstallService -AddFirewall -InstallPawnIO"; StatusMsg: "Installing Windows Service, Firewall rule, and PawnIO RAM driver..."; Flags: runhidden waituntilterminated; Tasks: service firewall pawnio
Filename: "powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -File ""{app}\setup_service.ps1"" -Action install -InstallDir ""{app}"" -InstallService -AddFirewall"; StatusMsg: "Installing Windows Service and Firewall rule..."; Flags: runhidden waituntilterminated; Tasks: service firewall and not pawnio
Filename: "powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -File ""{app}\setup_service.ps1"" -Action install -InstallDir ""{app}"" -InstallService -InstallPawnIO"; StatusMsg: "Installing Windows Service and PawnIO RAM driver..."; Flags: runhidden waituntilterminated; Tasks: service pawnio and not firewall
Filename: "powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -File ""{app}\setup_service.ps1"" -Action install -InstallDir ""{app}"" -InstallService"; StatusMsg: "Installing Windows Service..."; Flags: runhidden waituntilterminated; Tasks: service and not firewall and not pawnio
Filename: "powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -File ""{app}\setup_service.ps1"" -Action install -InstallDir ""{app}"" -AddFirewall"; StatusMsg: "Configuring Windows Firewall..."; Flags: runhidden waituntilterminated; Tasks: firewall and not service
Filename: "{app}\{#MyAppExeName}"; Parameters: "--open-settings"; Description: "Launch {#MyAppName} and open Settings & API Keys"; Flags: nowait postinstall skipifsilent runasoriginaluser

[UninstallRun]
Filename: "powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -File ""{app}\setup_service.ps1"" -Action uninstall -InstallDir ""{app}"""; Flags: runhidden waituntilterminated; RunOnceId: "UninstallMSIMysticLightService"
