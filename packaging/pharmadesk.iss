; PharmaDesk Windows installer (Inno Setup 6)
; Application files only.  Pharmacy data lives in %PROGRAMDATA%\PharmaDesk and
; is deliberately NOT listed in the uninstall-delete section or touched by it.

#define AppName "PharmaDesk"
#define AppVersion "0.1.0"
#define AppPublisher "MS PharmaDesk"
#define AppExeName "PharmaDesk.exe"
#define BuildDir "..\.build\pyinstaller\PharmaDesk"

[Setup]
AppId={{B8E1D6C2-9F4A-4C1D-8A6E-3D5B7C9E1F42}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher={#AppPublisher}
VersionInfoVersion=0.1.0.0
VersionInfoCompany=MS PharmaDesk
VersionInfoDescription=PharmaDesk - Arabic pharmacy management
VersionInfoProductName=MS PharmaDesk
VersionInfoProductVersion=0.1.0
; Per-machine installation (owner decision, OD-41).  Elevation is required
; once during setup; the installed application itself runs as the normal user.
DefaultDirName={pf}\PharmaDesk
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
DisableDirPage=yes
PrivilegesRequired=admin
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=..\.build\installer
OutputBaseFilename=PharmaDesk-Setup-{#AppVersion}
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
UninstallDisplayIcon={app}\{#AppExeName}
UninstallDisplayName={#AppName} {#AppVersion}
CloseApplications=yes
RestartApplications=no
AppMutex=Local\PharmaDeskLauncher

[Languages]
Name: "arabic"; MessagesFile: "compiler:Languages\Arabic.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "{#BuildDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{commonprograms}\{#AppName}\{#AppName}"; Filename: "{app}\{#AppExeName}"; WorkingDir: "{app}"
Name: "{commondesktop}\{#AppName}"; Filename: "{app}\{#AppExeName}"; Tasks: desktopicon

; No launch section: an elevated installer must not start the application with
; administrator rights.  The user starts PharmaDesk from the Start Menu.

; Intentionally no uninstall-delete section: the uninstaller removes only the
; files it installed under {app}.  %PROGRAMDATA%\PharmaDesk is never deleted.

[Code]
procedure EnsurePharmaDeskUsersGroup;
var
  ResultCode: Integer;
  CurrentUser: String;
begin
  { OD-05: create dedicated local group for authorised pharmacy accounts so }
  { BUILTIN\Users does not receive Modify rights on %PROGRAMDATA%\PharmaDesk. }
  Exec('net.exe', 'localgroup PharmaDeskUsers /add /comment:"PharmaDesk data access group"',
    '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  CurrentUser := GetUserNameString;
  if CurrentUser <> '' then
    Exec('net.exe', 'localgroup PharmaDeskUsers "' + CurrentUser + '" /add',
      '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssInstall then
    EnsurePharmaDeskUsersGroup;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if (CurUninstallStep = usPostUninstall) and (not WizardSilent) then
    MsgBox(
      'تم إزالة برنامج PharmaDesk.' + #13#10 +
      'تم الاحتفاظ ببيانات الصيدلية في:' + #13#10 +
      ExpandConstant('{commonappdata}\PharmaDesk'),
      mbInformation, MB_OK);
end;
