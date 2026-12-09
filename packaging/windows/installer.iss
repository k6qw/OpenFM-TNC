; Inno Setup script for the OpenFM-TNC Windows installer.
; Build with: ISCC /DAppVersion=1.0.0 packaging\windows\installer.iss
; after PyInstaller has produced dist\openfm-tnc\.
; SPDX-License-Identifier: GPL-3.0-or-later

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif

[Setup]
AppId={{DCDE7330-81A2-4D7E-91A9-D2F2EBA907F1}
AppName=OpenFM-TNC
AppVersion={#AppVersion}
AppVerName=OpenFM-TNC {#AppVersion}
AppPublisher=The OpenFM-TNC contributors
AppPublisherURL=https://github.com/K6QW/OpenFM-TNC
DefaultDirName={autopf}\OpenFM-TNC
DefaultGroupName=OpenFM-TNC
LicenseFile=..\..\LICENSE
OutputDir=..\..\dist
OutputBaseFilename=OpenFM-TNC-{#AppVersion}-windows-x64-setup
Compression=lzma2
SolidCompression=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
UninstallDisplayIcon={app}\openfm-tnc.exe
WizardStyle=modern

[Files]
Source: "..\..\dist\openfm-tnc\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\..\README.md"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\..\LICENSE"; DestDir: "{app}"; DestName: "LICENSE.txt"; Flags: ignoreversion

[Icons]
Name: "{group}\OpenFM-TNC"; Filename: "{cmd}"; Parameters: "/k ""{app}\openfm-tnc.exe"" -v"; WorkingDir: "{app}"
Name: "{group}\OpenFM-TNC command prompt"; Filename: "{cmd}"; Parameters: "/k openfm-tnc.exe --help"; WorkingDir: "{app}"
Name: "{group}\List sound devices"; Filename: "{cmd}"; Parameters: "/k ""{app}\openfm-tnc.exe"" --list-devices"; WorkingDir: "{app}"
Name: "{group}\README"; Filename: "{app}\README.md"
Name: "{group}\Uninstall OpenFM-TNC"; Filename: "{uninstallexe}"
