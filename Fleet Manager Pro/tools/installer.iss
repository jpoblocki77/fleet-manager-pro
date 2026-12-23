; Fleet Manager Pro - one-file installer for one buyer's copy. Compiled by "Build Installer.py" (defines: FmpSrc, FmpVer, FmpNum, FmpOut).
; Per user, no admin: the program updates itself and keeps its data folder next to the .exe, so the folder must be writable.
[Setup]
AppId={{7C0B1B0E-5B0D-4C1E-9D0B-6B7F3A52F3D1}
AppName=Fleet Manager Pro
AppVersion={#FmpVer}
AppVerName=Fleet Manager Pro {#FmpVer}
AppPublisher=Jeff Poblocki
AppPublisherURL=http://fleetmanager.servehttp.com:8080/
AppSupportURL=http://fleetmanager.servehttp.com:8080/faq.html
AppCopyright=Copyright (c) 2026 Jeff Poblocki. All rights reserved.
VersionInfoVersion={#FmpNum}
VersionInfoProductVersion={#FmpNum}
VersionInfoCompany=Jeff Poblocki
VersionInfoProductName=Fleet Manager Pro
VersionInfoDescription=Fleet Manager Pro Setup
VersionInfoCopyright=Copyright (c) 2026 Jeff Poblocki. All rights reserved.
DefaultDirName={localappdata}\Programs\Fleet Manager Pro
DisableProgramGroupPage=yes
DefaultGroupName=Fleet Manager Pro
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
LicenseFile={#FmpSrc}\Licence Agreement.txt
OutputDir={#FmpOut}
OutputBaseFilename=Fleet Manager Pro Setup
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
; force: the Auto start watcher has no window, so it can't be asked to close and kept the .exe locked ("Setup was
; unable to automatically close all applications"). Only programs using files in this folder are closed; the app
; starts the watcher again when it opens.
CloseApplications=force
UninstallDisplayIcon={app}\Fleet Manager Pro.exe

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"

[Files]
; never ship or touch a data folder: an existing company is left exactly as it is
Source: "{#FmpSrc}\*"; DestDir: "{app}"; Excludes: "\data,\data\*"; Flags: recursesubdirs ignoreversion

[InstallDelete]
; retired in 2.0.9: Let other PCs in (Drivers > Connect a driver) does this from the normal start
Type: files; Name: "{group}\Fleet Manager Pro (LAN).lnk"
Type: files; Name: "{app}\Start Fleet Manager Pro (LAN).bat"

[Icons]
Name: "{group}\Fleet Manager Pro"; Filename: "{app}\Fleet Manager Pro.exe"; WorkingDir: "{app}"
Name: "{group}\Installation Guide"; Filename: "{app}\Installation Guide.pdf"
Name: "{group}\Your Data (read me)"; Filename: "{app}\READ ME - Your Data.txt"
Name: "{userdesktop}\Fleet Manager Pro"; Filename: "{app}\Fleet Manager Pro.exe"; WorkingDir: "{app}"; Tasks: desktopicon

[Registry]
; Settings > Auto start adds this start-up entry; uninstalling removes it (nothing is created at install)
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: none; ValueName: "Fleet Manager Pro Auto Start"; Flags: uninsdeletevalue dontcreatekey

[Run]
Filename: "{app}\Fleet Manager Pro.exe"; WorkingDir: "{app}"; Description: "Start Fleet Manager Pro"; Flags: nowait postinstall skipifsilent
; uninstalling removes every program file, including ones in-app updates added; the data folder (company, licence)
; stays unless the Owner says Yes to the question in [Code] below (never on a silent uninstall)

[Code]
// Only clean up a folder that is ours: someone who installed into, say, D:\Games keeps everything else in it.
function IsOurFolder(Dir: String): Boolean;
begin
  Result := CompareText(ExtractFileName(RemoveBackslashUnlessRoot(Dir)), 'Fleet Manager Pro') = 0;
end;

// Everything left in the program folder except data\ (files from in-app updates, logs, leftovers). The uninstaller's
// own unins*.* files are left for it to remove itself.
procedure DeleteProgramLeftovers(Dir: String);
var
  F: TFindRec;
  P: String;
begin
  if FindFirst(AddBackslash(Dir) + '*', F) then
  try
    repeat
      P := AddBackslash(Dir) + F.Name;
      if (F.Name <> '.') and (F.Name <> '..') and (CompareText(F.Name, 'data') <> 0)
         and (CompareText(Copy(F.Name, 1, 5), 'unins') <> 0) then
      begin
        if (F.Attributes and FILE_ATTRIBUTE_DIRECTORY) <> 0 then
          DelTree(P, True, True, True)
        else
          DeleteFile(P);
      end;
    until not FindNext(F);
  finally
    FindClose(F);
  end;
end;

// Close every Fleet Manager Pro running from THIS folder first (the window, the Auto start watcher, the tray):
// a running copy keeps its .exe and the database locked, and locked files were left behind. Copies run from any
// other folder are not touched.
// Settings > Auto start adds "Fleet Manager Pro Auto Start" to Windows' start-up list; once this copy is gone it
// would point at nothing, so it goes too, but only when it points into this folder (not another copy's).
procedure DeleteAutoStartEntry(App: String);
var
  V: String;
begin
  if RegQueryStringValue(HKCU, 'Software\Microsoft\Windows\CurrentVersion\Run', 'Fleet Manager Pro Auto Start', V) and
     (Pos(Lowercase(AddBackslash(App)), Lowercase(V)) > 0) then
    RegDeleteValue(HKCU, 'Software\Microsoft\Windows\CurrentVersion\Run', 'Fleet Manager Pro Auto Start');
end;

function InitializeUninstall(): Boolean;
var
  App, Q: String;
  R: Integer;
begin
  Result := True;
  App := ExpandConstant('{app}');
  if not IsOurFolder(App) then Exit;
  Q := AddBackslash(App);
  StringChangeEx(Q, '''', '''''', True);   // a ' in the path is doubled for PowerShell's '...' string
  // The uninstaller is a 32-bit program, so this is the 32-bit PowerShell, where Get-Process can't see a 64-bit
  // program's path: ask WMI (Win32_Process.ExecutablePath), which can. That includes the auto start watcher.
  Exec(ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'),
       '-NoProfile -NonInteractive -WindowStyle Hidden -Command "Get-CimInstance Win32_Process | Where-Object { $_.ExecutablePath -and $_.ExecutablePath.StartsWith(''' +
       Q + ''', [StringComparison]::OrdinalIgnoreCase) } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"',
       '', SW_HIDE, ewWaitUntilTerminated, R);
  Sleep(1500);   // give Windows a moment to let go of the files
  DeleteAutoStartEntry(App);
end;

// The "Start ATS / ETS2 with Fleet Manager Pro" files Settings can put on the Desktop point at this folder, so they
// go too (only those exact names).
procedure DeleteDesktopStartFiles();
begin
  DeleteFile(ExpandConstant('{userdesktop}\Start ATS with Fleet Manager Pro.bat'));
  DeleteFile(ExpandConstant('{userdesktop}\Start ETS2 with Fleet Manager Pro.bat'));
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  App, Data: String;
begin
  App := ExpandConstant('{app}');
  // once the uninstaller has removed its own files: take away the folder itself if nothing is left in it
  if (CurUninstallStep = usDone) and IsOurFolder(App) then RemoveDir(App);
  if CurUninstallStep <> usPostUninstall then Exit;
  if (not DirExists(App)) or (not IsOurFolder(App)) then Exit;
  DeleteProgramLeftovers(App);
  DeleteDesktopStartFiles();
  Data := AddBackslash(App) + 'data';
  // asked, never assumed: No is the default button, and a silent uninstall always keeps the data
  if DirExists(Data) and (not UninstallSilent) then
    if MsgBox('Also delete your Fleet Manager Pro company data?' + #13#10#13#10 +
              'This removes the company database, its backups, the licence and all settings in:' + #13#10 + Data + #13#10#13#10 +
              'This can''t be undone. Choose No to keep it, so reinstalling brings your company back.' + #13#10 +
              '(Off-site backup copies in other folders are not touched.)',
              mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES then
      DelTree(Data, True, True, True);
end;
