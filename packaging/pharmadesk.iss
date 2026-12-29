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

; ---------------------------------------------------------------------------
; [Code]
; The elevated installer prepares %PROGRAMDATA%\PharmaDesk once, grants
; Modify to BUILTIN\Users and PharmaDeskUsers and writes the .acl-v2 marker so
; the installed application (running as a normal user) never needs icacls.
; ---------------------------------------------------------------------------
[Code]
function RunIcacls(const Params: String; var ResultCode: Integer): Boolean;
begin
  Result := Exec('icacls.exe', Params, '', SW_HIDE, ewWaitUntilTerminated, ResultCode)
            and (ResultCode = 0);
end;

procedure EnsurePharmaDeskUsersGroup;
var
  ResultCode: Integer;
  CurrentUser: String;
begin
  { OD-05: keep the dedicated local group for authorised pharmacy accounts.
    BUILTIN\Users also receives Modify on the data folder because the app
    runs as a normal user on customer machines. }
  Exec('net.exe', 'localgroup PharmaDeskUsers /add /comment:"PharmaDesk data access group"',
    '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  CurrentUser := GetUserNameString;
  if CurrentUser <> '' then
    Exec('net.exe', 'localgroup PharmaDeskUsers "' + CurrentUser + '" /add',
      '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
end;

procedure PreparePharmaDeskDataFolder;
var
  Root: String;
  Params: String;
  ResultCode: Integer;
  MarkerPath: String;
begin
  Root := ExpandConstant('{commonappdata}\PharmaDesk');
  if not ForceDirectories(Root) then
  begin
    MsgBox('تعذر إنشاء مجلد بيانات PharmaDesk:' + #13#10 + Root, mbError, MB_OK);
    Abort;
  end;

  { Root ACL: drop inherited entries once, then grant FullControl to SYSTEM and
    Administrators and Modify to BUILTIN\Users + PharmaDeskUsers. }
  Params := '"' + Root + '" /inheritance:r /grant:r ' +
    '"*S-1-5-18:(OI)(CI)F" "*S-1-5-32-544:(OI)(CI)F" ' +
    '"*S-1-5-32-545:(OI)(CI)M" "PharmaDeskUsers:(OI)(CI)M" /Q';
  if not RunIcacls(Params, ResultCode) then
  begin
    MsgBox('تعذر ضبط أذونات مجلد بيانات PharmaDesk (رمز الخطأ: ' + IntToStr(ResultCode) + ').' + #13#10 + Root, mbError, MB_OK);
    Abort;
  end;

  { Existing trees: grant the same Modify rights recursively.  The root reset
    above is never combined with /T so already-created files keep their ACEs. }
  Params := '"' + Root + '" /grant "*S-1-5-32-545:(OI)(CI)M" "PharmaDeskUsers:(OI)(CI)M" /T /C /Q';
  if not RunIcacls(Params, ResultCode) then
  begin
    MsgBox('تعذر تطبيق أذونات مجلد بيانات PharmaDesk على الملفات الموجودة (رمز الخطأ: ' + IntToStr(ResultCode) + ').' + #13#10 + Root, mbError, MB_OK);
    Abort;
  end;

  { The marker tells the runtime the installer already owns ACL setup. }
  MarkerPath := Root + '\.acl-v2';
  if not SaveStringToFile(MarkerPath, 'acl-v2' + #10, False) then
  begin
    MsgBox('تعذر تسجيل حالة أذونات مجلد بيانات PharmaDesk.' + #13#10 + Root, mbError, MB_OK);
    Abort;
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssInstall then
    EnsurePharmaDeskUsersGroup;
  if CurStep = ssPostInstall then
    PreparePharmaDeskDataFolder;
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
