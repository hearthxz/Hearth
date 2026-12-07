; Hearth installer (Inno Setup 6). Build with build-installer.bat or the GitHub release workflow.
#ifndef MyAppVersion
  #define MyAppVersion "0.0.0"
#endif

[Setup]
AppId={{7B2E4C1A-5D3F-4E8A-9A61-4E1A27C0B001}
AppName=Hearth
AppVersion={#MyAppVersion}
AppVerName=Hearth {#MyAppVersion}
AppPublisher=Hearth
DefaultDirName={localappdata}\Programs\Hearth
DefaultGroupName=Hearth
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=..\installer-out
OutputBaseFilename=HearthSetup
SetupIconFile=..\assets\icon.ico
UninstallDisplayIcon={app}\Hearth.exe
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
RestartApplications=no
ArchitecturesInstallIn64BitMode=x64compatible
VersionInfoVersion={#MyAppVersion}
VersionInfoCompany=Hearth
VersionInfoDescription=Hearth Setup - Minecraft modpack launcher and home server
VersionInfoProductName=Hearth
VersionInfoProductVersion={#MyAppVersion}
VersionInfoCopyright=Hearth contributors
AppPublisherURL=https://hearth-mc.pages.dev/
AppSupportURL=https://github.com/hearthxz/Hearth/issues

[Tasks]
Name: "desktopicon"; Description: "Create a &desktop shortcut"; GroupDescription: "Shortcuts:"; Flags: checkedonce

[Files]
Source: "..\dist\Hearth\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion

[Icons]
Name: "{autoprograms}\Hearth"; Filename: "{app}\Hearth.exe"
Name: "{autodesktop}\Hearth"; Filename: "{app}\Hearth.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\Hearth.exe"; Description: "Launch Hearth"; Flags: nowait postinstall skipifsilent

[Code]
procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var Dir: String;
begin
  if CurUninstallStep = usPostUninstall then
  begin
    Dir := ExpandConstant('{%USERPROFILE}\.hearth');
    if (not UninstallSilent) and DirExists(Dir) then
      if MsgBox('Also delete your Hearth data (instances, worlds, servers, settings)?'#13#10#13#10'Choose No to keep it for a future install.', mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES then
        DelTree(Dir, True, True, True);
  end;
end;
