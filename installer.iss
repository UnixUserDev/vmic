; Author session: ses_d54d7b311ffdALMNVJRR8RVEfu
; Inno Setup script for vmic.
; Build with: "C:\Program Files (x86)\Inno Setup 6\ISCC.exe" installer.iss
; Needs dist\vmic.exe (see build.ps1).

#define MyAppName "vmic"
#define MyAppVersion "1.1.0"
#define MyAppPublisher "OC-Lab"
#define MyAppExeName "vmic.exe"

[Setup]
AppId={{7B2D4A1E-3C5F-4F8A-9E6D-1A2B3C4D5E60}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
VersionInfoVersion=1.1.0.0
VersionInfoCompany={#MyAppPublisher}
VersionInfoDescription=vmic installer
VersionInfoProductName={#MyAppName}
;
DefaultDirName={autopf}\vmic
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=dist
OutputBaseFilename=vmic-setup-{#MyAppVersion}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
ChangesEnvironment=yes
UninstallDisplayName={#MyAppName}

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Files]
Source: "dist\vmic.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "README.md"; DestDir: "{app}"; Flags: ignoreversion onlyifdoesntexist

[Run]
Filename: "{app}\{#MyAppExeName}"; Parameters: "check"; Description: "Run 'vmic check' to verify the installation"; Flags: postinstall shellexec nowait skipifsilent

[Code]
procedure AddToUserPath();
var
  OrigPath, NewPath: string;
begin
  if not RegQueryStringValue(HKEY_CURRENT_USER, 'Environment', 'Path', OrigPath) then
    OrigPath := '';
  if Pos(';' + Uppercase(ExpandConstant('{app}')) + ';', ';' + Uppercase(OrigPath) + ';') > 0 then
  begin
    Log('User PATH already contains ' + ExpandConstant('{app}'));
    exit;
  end;
  if OrigPath <> '' then
    NewPath := ExpandConstant('{app}') + ';' + OrigPath
  else
    NewPath := ExpandConstant('{app}');
  if RegWriteExpandStringValue(HKEY_CURRENT_USER, 'Environment', 'Path', NewPath) then
    Log('Added to user PATH: ' + ExpandConstant('{app}'))
  else
    Log('ERROR: could not write user PATH');
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssPostInstall then
    AddToUserPath();
end;

procedure RemoveFromUserPath();
var
  OrigPath, NewPath, Rest, Part: string;
begin
  if not RegQueryStringValue(HKEY_CURRENT_USER, 'Environment', 'Path', OrigPath) then
    exit;
  NewPath := '';
  Rest := OrigPath;
  while Rest <> '' do
  begin
    if Pos(';', Rest) > 0 then
    begin
      Part := Copy(Rest, 1, Pos(';', Rest) - 1);
      Delete(Rest, 1, Pos(';', Rest));
    end
    else
    begin
      Part := Rest;
      Rest := '';
    end;
    Part := Trim(Part);
    if (Part <> '') and (CompareText(Part, ExpandConstant('{app}')) <> 0) then
    begin
      if NewPath <> '' then
        NewPath := NewPath + ';';
      NewPath := NewPath + Part;
    end;
  end;
  if NewPath <> OrigPath then
    RegWriteExpandStringValue(HKEY_CURRENT_USER, 'Environment', 'Path', NewPath);
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usPostUninstall then
    RemoveFromUserPath();
end;

function InitializeSetup(): Boolean;
begin
  Result := True;
  if not RegKeyExists(HKEY_LOCAL_MACHINE, 'SYSTEM\CurrentControlSet\Services\VBAudioVACMME') then
  begin
    if MsgBox('VB-Audio Virtual Cable driver was not found on this PC.' + #13#10#13#10 +
      'vmic creates virtual microphones/speakers as extra instances of that driver. ' +
      'Please install VB-CABLE from https://vb-audio.com/Cable/ first (as administrator), ' +
      'then re-run this installer.' + #13#10#13#10 + 'Continue anyway?', mbConfirmation, MB_YESNO) = IDNO then
      Result := False;
  end;
end;
