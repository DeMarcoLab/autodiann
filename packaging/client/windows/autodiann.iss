; Inno Setup script for Autodiann (compiled by build_windows.py, which
; passes AppVersion, SourceDir and OutputDir). Per-user install: no admin.

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif
#ifndef SourceDir
  #define SourceDir "..\..\..\build\windows\app"
#endif
#ifndef OutputDir
  #define OutputDir "..\..\..\dist"
#endif

[Setup]
AppId={{6E0C2B9A-5D3F-4C1E-9B7A-AD1A7D0D1A2E}
AppName=Autodiann
AppVersion={#AppVersion}
AppPublisher=DeMarco Lab
AppPublisherURL=https://github.com/DeMarcoLab/autodiann
DefaultDirName={localappdata}\Programs\Autodiann
DefaultGroupName=Autodiann
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir={#OutputDir}
OutputBaseFilename=Autodiann-{#AppVersion}-windows-x64-setup
SetupIconFile={#SourceDir}\autodiann.ico
UninstallDisplayIcon={app}\autodiann.ico
Compression=lzma2
SolidCompression=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
WizardStyle=modern

[Tasks]
Name: "desktopicon"; Description: "Create a &desktop shortcut"; GroupDescription: "Shortcuts:"

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[InstallDelete]
; Drop the previous version's package, so removed files do not linger.
Type: filesandordirs; Name: "{app}\app"

[Icons]
Name: "{userprograms}\Autodiann"; Filename: "{app}\python\pythonw.exe"; Parameters: "-m autodiann_ui --gui"; WorkingDir: "{app}"; IconFilename: "{app}\autodiann.ico"; Comment: "Run and monitor autodiann on your cluster"
Name: "{userdesktop}\Autodiann"; Filename: "{app}\python\pythonw.exe"; Parameters: "-m autodiann_ui --gui"; WorkingDir: "{app}"; IconFilename: "{app}\autodiann.ico"; Tasks: desktopicon

[Run]
Filename: "{app}\python\pythonw.exe"; Parameters: "-m autodiann_ui --gui"; WorkingDir: "{app}"; Description: "Open Autodiann now"; Flags: postinstall nowait skipifsilent

[Code]
// Autodiann logs in to the cluster with Windows' OpenSSH client.
function InitializeSetup(): Boolean;
begin
  Result := True;
  if not FileExists(ExpandConstant('{sys}\OpenSSH\ssh.exe')) then
    MsgBox('Autodiann needs the OpenSSH client, which was not found.' + #13#10 +
           'Install it under Settings > System > Optional features > OpenSSH Client.',
           mbInformation, MB_OK);
end;
