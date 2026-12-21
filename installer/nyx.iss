; Inno Setup script for the Nyx installer. Built by build.ps1:
;   ISCC /DAppVersion=0.2.0 installer\nyx.iss
; Installs per user (no admin prompt), with its own Python, so nothing else is needed.

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif

[Setup]
AppId={{B3E1C7A4-5D2F-4E8B-9A61-7C0F2D4E9B13}
AppName=Nyx
AppVersion={#AppVersion}
AppVerName=Nyx {#AppVersion}
AppPublisher=NyxExtended
AppPublisherURL=https://github.com/zmlsaggg/NyxExtended
AppSupportURL=https://github.com/zmlsaggg/NyxExtended/issues
AppUpdatesURL=https://github.com/zmlsaggg/NyxExtended/releases
PrivilegesRequired=lowest
DefaultDirName={userpf}\Nyx
DisableProgramGroupPage=yes
DisableReadyPage=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
SetupIconFile=nyx.ico
UninstallDisplayIcon={app}\nyx.exe
UninstallDisplayName=Nyx
WizardStyle=modern
Compression=lzma2/ultra64
SolidCompression=yes
LZMAUseSeparateProcess=yes
OutputDir=..\dist
OutputBaseFilename=Nyx-{#AppVersion}-x64-setup

[Files]
Source: "build\Nyx\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{userprograms}\Nyx"; Filename: "{app}\nyx.exe"; IconFilename: "{app}\nyx.ico"

[Tasks]
Name: "startup"; Description: "Start Nyx when I sign in"; Flags: unchecked

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "Nyx"; ValueData: """{app}\nyx.exe"""; Tasks: startup; Flags: uninsdeletevalue

[Run]
Filename: "{app}\nyx.exe"; Description: "Start Nyx (press Ctrl+Space to open it)"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
; Run logs and recordings live in the install folder; they go with it.
Type: filesandordirs; Name: "{app}"

[Code]
var
  KeyPage: TInputQueryWizardPage;
  PermPage: TInputOptionWizardPage;

// Stop only this install's Nyx (and the Python runs it started): other apps may also be called nyx.exe.
procedure StopNyx;
var
  Code: Integer;
  Dir: String;
begin
  Dir := ExpandConstant('{app}');
  // Escape single quotes for the PowerShell string (a user folder can contain one).
  StringChangeEx(Dir, '''', '''''', False);
  Exec(ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'),
    '-NoProfile -Command "Get-Process nyx, python, pythonw -ErrorAction SilentlyContinue | Where-Object { $_.Path -like ''' + Dir + '\*'' } | Stop-Process -Force; Start-Sleep -Milliseconds 300"',
    '', SW_HIDE, ewWaitUntilTerminated, Code);
end;

procedure InitializeWizard;
begin
  KeyPage := CreateInputQueryPage(wpSelectDir, 'Your Gemini API key',
    'Nyx runs on Gemini Live. The key is free, and Nyx stays inside the free tier.',
    'Get a key at aistudio.google.com/apikey and paste it below. It''s kept in Windows Credential Manager, never in a file.' + #13#10 + #13#10 +
    'Already set one up? Leave this empty.');
  KeyPage.Add('Gemini API key:', True);

  PermPage := CreateInputOptionPage(KeyPage.ID, 'Sending, deleting and paying',
    'What should Nyx do before it sends a message, deletes something or pays?',
    'You can change this later: type /settings in the bar.', True, False);
  PermPage.Add('Ask: wait 3 seconds first, so I can stop it (recommended)');
  PermPage.Add('Never: stop and tell me what''s left for me to do');
  PermPage.Add('Go ahead: do it without waiting');
  PermPage.SelectedValueIndex := 0;
end;

function PermValue: String;
begin
  case PermPage.SelectedValueIndex of
    1: Result := 'never';
    2: Result := 'auto';
  else
    Result := 'ask';
  end;
end;

// Put the choice into results\settings.json, keeping anything else already there (an upgrade).
procedure SavePermission;
var
  Path, Rest, Rest2: String;
  S: AnsiString;
  P, Q1, Q2: Integer;
begin
  Path := ExpandConstant('{app}\results\settings.json');
  ForceDirectories(ExtractFileDir(Path));
  // A silent upgrade never saw the page: keep what was chosen before.
  if WizardSilent and LoadStringFromFile(Path, S) and (Pos('"permissions"', S) > 0) then
    Exit;
  if FileExists(Path) and LoadStringFromFile(Path, S) then
  begin
    P := Pos('"permissions"', S);
    if P > 0 then
    begin
      Rest := Copy(S, P + 13, MaxInt);
      Q1 := Pos('"', Rest);
      Rest2 := Copy(Rest, Q1 + 1, MaxInt);
      Q2 := Pos('"', Rest2);
      S := Copy(S, 1, P + 12 + Q1) + PermValue + Copy(Rest2, Q2, MaxInt);
    end
    else if Pos('":', S) > 0 then
      S := '{"permissions": "' + PermValue + '",' + Copy(S, Pos('{', S) + 1, MaxInt)
    else
      S := '{"permissions": "' + PermValue + '"}';
  end
  else
    S := '{"permissions": "' + PermValue + '"}';
  SaveStringToFile(Path, S, False);
end;

// An upgrade starts from the choice already made.
procedure CurPageChanged(CurPageID: Integer);
var
  S: AnsiString;
begin
  if (CurPageID = PermPage.ID) and LoadStringFromFile(WizardDirValue + '\results\settings.json', S) then
  begin
    if Pos('"permissions": "never"', S) > 0 then PermPage.SelectedValueIndex := 1
    else if (Pos('"permissions": "auto"', S) > 0) or (Pos('"permissions": "bypass"', S) > 0) then PermPage.SelectedValueIndex := 2;
  end;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  StopNyx;
  Result := '';
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  Code: Integer;
  Key: String;
begin
  if CurStep = ssPostInstall then
  begin
    Key := Trim(KeyPage.Values[0]);
    if Key <> '' then
      Exec(ExpandConstant('{sys}\cmdkey.exe'), '/generic:Nyx/Gemini /user:gemini /pass:"' + Key + '"', '', SW_HIDE, ewWaitUntilTerminated, Code);
    SavePermission;
  end;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usUninstall then
    StopNyx;
end;
