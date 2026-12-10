; Compile only the already-built Windows application, never the source checkout.
#ifndef AppVersion
  #error AppVersion is required
#endif
#ifndef AppSource
  #error AppSource is required
#endif

[Setup]
AppId=com.xiayuluo.assistant.windows
AppName=夏鱼洛
AppVersion={#AppVersion}
AppPublisher=Xiayuluo
LicenseFile=..\assistant\static\pet\LIVE2D-LICENSES.txt
SetupIconFile=..\assistant\static\pet\mao.ico
DefaultDirName={code:DefaultDirectory}
DefaultGroupName=夏鱼洛
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputBaseFilename=Xiayuluo-Setup
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
UninstallDisplayIcon={app}\Xiayuluo.exe
CloseApplications=yes
RestartApplications=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; Flags: checkedonce

[Files]
Source: "{#AppSource}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\夏鱼洛"; Filename: "{app}\Xiayuluo.exe"; WorkingDir: "{app}"; IconFilename: "{app}\mao.ico"; IconIndex: 0
Name: "{autodesktop}\夏鱼洛"; Filename: "{app}\Xiayuluo.exe"; WorkingDir: "{app}"; IconFilename: "{app}\mao.ico"; IconIndex: 0; Tasks: desktopicon

[Run]
Filename: "{app}\Xiayuluo.exe"; Description: "Launch Xiayuluo"; Flags: nowait postinstall skipifsilent

[Code]
function TrainingGetFileAttributes(Path: String): LongWord;
  external 'GetFileAttributesW@kernel32.dll stdcall';

function TrainingAbsolutePath(Path: String): Boolean;
begin
  Result := ((Length(Path) >= 3) and (Copy(Path, 2, 1) = ':') and
    ((Copy(Path, 3, 1) = '\') or (Copy(Path, 3, 1) = '/'))) or
    ((Length(Path) >= 5) and (Copy(Path, 1, 2) = '\\'));
end;

function TrainingNormalizePath(Path: String): String;
begin
  Result := Lowercase(ExpandFileName(Path));
  StringChangeEx(Result, '/', '\', True);
  while (Length(Result) > 3) and (Copy(Result, Length(Result), 1) = '\') do
    Delete(Result, Length(Result), 1);
end;

function TrainingPathsOverlap(First, Second: String): Boolean;
var
  Left, Right: String;
begin
  Left := AddBackslash(TrainingNormalizePath(First));
  Right := AddBackslash(TrainingNormalizePath(Second));
  Result := (Pos(Left, Right) = 1) or (Pos(Right, Left) = 1);
end;

function TrainingHasReparseParent(Path: String): Boolean;
var
  Current, Parent: String;
  Attributes: LongWord;
begin
  Result := False;
  Current := TrainingNormalizePath(Path);
  while Current <> '' do
  begin
    Attributes := TrainingGetFileAttributes(Current);
    if (Attributes <> $FFFFFFFF) and ((Attributes and $400) <> 0) then
    begin
      Result := True;
      Exit;
    end;
    Parent := ExtractFileDir(Current);
    if CompareText(Parent, Current) = 0 then
      Exit;
    Current := Parent;
  end;
end;

procedure RemoveLegacyVoiceAsset(FileName, ExpectedHash: String);
var
  Asset: String;
begin
  Asset := ExpandConstant('{app}\_internal\assistant\character-voice-model\') + FileName;
  try
    if FileExists(Asset) and not TrainingHasReparseParent(Asset) then
      if CompareText(GetSHA256OfFile(Asset), ExpectedHash) = 0 then
        if not DeleteFile(Asset) then
          Log('Could not remove the old bundled voice asset: ' + FileName);
  except
    Log('Could not check the old bundled voice asset: ' + FileName);
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  Directory: String;
begin
  if CurStep <> ssPostInstall then
    Exit;
  Directory := ExpandConstant('{app}\_internal\assistant\character-voice-model');
  if not DirExists(Directory) or TrainingHasReparseParent(Directory) then
    Exit;
  RemoveLegacyVoiceAsset('model.onnx', 'bf30582eb1b012250a35b1a4a80e7dfbcf8485e7bb9de0d95efbbeef0e4ad86d');
  RemoveLegacyVoiceAsset('tokens.txt', 'd18664a7e12bd7ea1022ddaf951e534e136815016c5a809d6b64156bffb4369d');
  RemoveLegacyVoiceAsset('lexicon.txt', '7236884b02435ac5d10cf69b4be40a61b45aa676b5300f0e412f185748fee528');
  RemoveLegacyVoiceAsset('date.fst', 'eb8aa079ae3cb81d8f4404992f39d61a0cb990947512b5b8d1e54d1f6980e718');
  RemoveLegacyVoiceAsset('number.fst', '743f402181fcfebf76cc2f0546b71fa26476e626fbe4e460fb7b4c3a7a8bd5bd');
  RemoveLegacyVoiceAsset('phone.fst', '1ac2b6fa56b1442320c4de7db08353bab8963a2b57f365eebcdd3a2d3562f8d7');
  RemoveLegacyVoiceAsset('LICENSE', '88a50e5a02bbc2a5c2f084dc19da751aa97b1690f5fda76cd8005c8634d1ca70');
  RemoveLegacyVoiceAsset('README.md', 'ae6e44dead53dfdbd5b4a77106226f3118eb910222b46cb5533a3860773fc6c7');
  RemoveDir(Directory);
end;

function TrainingProtectedLocationError(InstallPath, DataPath: String): String;
begin
  Result := '';
  if DataPath = '' then
    Exit;
  if not TrainingAbsolutePath(DataPath) then
    Result := 'The configured Xiayuluo training directory must be an absolute path.'
  else if TrainingHasReparseParent(DataPath) then
    Result := 'The training directory uses a link or junction. Resolve the data location before installing.'
  else if TrainingPathsOverlap(InstallPath, DataPath) then
    Result := 'Application files must stay separate from Xiayuluo configuration and training data. Choose another installation folder.';
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  InstallPath, DataPath: String;
begin
  Result := '';
  InstallPath := WizardDirValue;
  if not TrainingAbsolutePath(InstallPath) then
  begin
    Result := 'Choose an absolute installation folder.';
    Exit;
  end;
  if TrainingHasReparseParent(InstallPath) then
  begin
    Result := 'The installation folder must not use symbolic links or junctions.';
    Exit;
  end;
  if (TrainingGetFileAttributes(AddBackslash(InstallPath) + 'training') <> $FFFFFFFF) or
    (TrainingGetFileAttributes(AddBackslash(InstallPath) + '.vision-learning') <> $FFFFFFFF) or
    (TrainingGetFileAttributes(AddBackslash(InstallPath) + '.training-store.json') <> $FFFFFFFF) then
  begin
    Result := 'This installation folder contains training data. Keep the original data and choose a separate application folder.';
    Exit;
  end;
  Result := TrainingProtectedLocationError(InstallPath, ExpandConstant('{localappdata}\Xiayuluo'));
  if Result <> '' then
    Exit;
  Result := TrainingProtectedLocationError(InstallPath, ExpandConstant('{localappdata}\Xiayuluo\training'));
  if Result <> '' then
    Exit;
  if RegQueryStringValue(HKCU, 'Software\Xiayuluo', 'TrainingDataDir', DataPath) then
  begin
    Result := TrainingProtectedLocationError(InstallPath, DataPath);
    if Result <> '' then
      Exit;
  end;
  DataPath := GetEnv('ASSISTANT_TRAINING_DIR');
  Result := TrainingProtectedLocationError(InstallPath, DataPath);
end;

function DefaultDirectory(Param: String): String;
begin
  if DirExists('E:\') then
    Result := 'E:\Xiayuluo'
  else
    Result := ExpandConstant('{localappdata}\Programs\Xiayuluo');
end;
