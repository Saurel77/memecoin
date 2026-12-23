; Installeur Windows de Memebot — fabriqué avec NSIS (makensis memebot.nsi)
; Installe pour l'utilisateur courant, sans droits administrateur :
;   %LOCALAPPDATA%\Programs\Memebot\app     code du bot + réglages + données + mes-cles.txt
; (memebot.pyw est le lanceur : raccourci -> pythonw memebot.pyw)
;   %LOCALAPPDATA%\Programs\Memebot\python  Python privé (téléchargé sur python.org à l'installation)
; Une mise à jour (relancer l'installeur) remplace le code mais garde réglages, profils, clés et données.

Unicode true
!include "MUI2.nsh"
!include "LogicLib.nsh"

!ifndef VERSION
  !define VERSION "dev"
!endif
!define APP "Memebot"
!define UNINST_KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\Memebot"

Name "${APP}"
OutFile "..\dist\Memebot-Setup.exe"
InstallDir "$LOCALAPPDATA\Programs\Memebot"
InstallDirRegKey HKCU "Software\Memebot" "InstallDir"
RequestExecutionLevel user
SetCompressor /SOLID lzma
SetCompressorDictSize 64
BrandingText "Memebot ${VERSION}"
VIProductVersion "1.0.0.0"
VIAddVersionKey "ProductName" "Memebot"
VIAddVersionKey "FileDescription" "Installeur Memebot"
VIAddVersionKey "ProductVersion" "${VERSION}"
VIAddVersionKey "FileVersion" "${VERSION}"
VIAddVersionKey "LegalCopyright" "Memebot"

!define MUI_ICON "memebot.ico"
!define MUI_UNICON "memebot.ico"
!define MUI_ABORTWARNING
!define MUI_WELCOMEPAGE_TITLE "Installer Memebot ${VERSION}"
!define MUI_WELCOMEPAGE_TEXT "Le bot de trading pump.fun, avec son Python et ses réglages de départ. Ensuite il se met à jour tout seul à chaque lancement.$\r$\n$\r$\nDéjà installé sur ce PC ? Ferme d'abord le bot. Tes réglages, tes clés et tes données sont gardés.$\r$\n$\r$\nUne connexion internet est nécessaire (Python est téléchargé sur python.org, environ 10 Mo)."
!define MUI_FINISHPAGE_RUN
!define MUI_FINISHPAGE_RUN_TEXT "Lancer Memebot maintenant"
!define MUI_FINISHPAGE_RUN_FUNCTION LaunchApp

!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "French"

Function LaunchApp
  Exec '"$INSTDIR\python\pythonw.exe" "$INSTDIR\memebot.pyw"'
FunctionEnd

Section "Memebot" SecMain
  SectionIn RO

  ; ---- Le bot tourne encore ? Ses fichiers seraient bloqués ou mélangés. ----
  nsExec::ExecToStack 'powershell.exe -NoProfile -Command "if (Get-NetTCPConnection -LocalPort 8787 -State Listen -ErrorAction SilentlyContinue) { exit 9 }"'
  Pop $0
  Pop $1
  ${If} $0 == 9
    MessageBox MB_ICONEXCLAMATION "Memebot est encore ouvert. Ferme-le, puis relance l'installeur."
    Abort
  ${EndIf}

  ; ---- Code du bot : toujours remplacé ----
  SetOverwrite on
  RMDir /r "$INSTDIR\app\bot"
  RMDir /r "$INSTDIR\app\tools"
  RMDir /r "$INSTDIR\app\lib"
  RMDir /r "$INSTDIR\app\appli"
  SetOutPath "$INSTDIR\app"
  File /r "..\dist\app\*"
  ; une ancienne mise à jour en attente n'a plus de sens après une installation complète
  Delete "$INSTDIR\etat\echange.json"
  Delete "$INSTDIR\etat\precedent.json"
  Delete "$INSTDIR\etat\maj.json"

  ; ---- Réglages de départ : seulement s'ils n'existent pas encore sur ce PC ----
  SetOverwrite off
  File "..\conf\config.yaml"
  SetOutPath "$INSTDIR\app\profils"
  File "..\conf\profils\*"
  SetOverwrite on

  ; ---- Lanceur, icône, script Python ----
  SetOutPath "$INSTDIR"
  File "memebot.pyw"
  File "memebot.ico"
  File "get-python.ps1"
  Delete "$INSTDIR\import-cles.ps1"
  Delete "$INSTDIR\Lancer Memebot.cmd"

  DetailPrint "Installation de Python (python.org)..."
  nsExec::ExecToLog 'powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$INSTDIR\get-python.ps1" -Dest "$INSTDIR\python"'
  Pop $0
  ${If} $0 != 0
    MessageBox MB_ICONSTOP "Python n'a pas pu être installé (code $0).$\r$\nVérifie ta connexion internet puis relance l'installeur."
    Abort
  ${EndIf}

  ; ---- Raccourcis ----
  CreateShortcut "$DESKTOP\Memebot.lnk" "$INSTDIR\python\pythonw.exe" '"$INSTDIR\memebot.pyw"' "$INSTDIR\memebot.ico" 0
  CreateDirectory "$SMPROGRAMS\Memebot"
  CreateShortcut "$SMPROGRAMS\Memebot\Memebot.lnk" "$INSTDIR\python\pythonw.exe" '"$INSTDIR\memebot.pyw"' "$INSTDIR\memebot.ico" 0
  CreateShortcut "$SMPROGRAMS\Memebot\Mes clés.lnk" "notepad.exe" '"$INSTDIR\app\mes-cles.txt"'
  CreateShortcut "$SMPROGRAMS\Memebot\Dossier du bot.lnk" "$INSTDIR\app"
  CreateShortcut "$SMPROGRAMS\Memebot\Désinstaller Memebot.lnk" "$INSTDIR\Desinstaller.exe"
  ; le fichier de clés doit exister pour le raccourci « Mes clés »
  IfFileExists "$INSTDIR\app\mes-cles.txt" +2 0
    CopyFiles /SILENT "$INSTDIR\app\mes-cles.modele.txt" "$INSTDIR\app\mes-cles.txt"

  ; ---- Désinstalleur et entrée « Applications installées » ----
  WriteUninstaller "$INSTDIR\Desinstaller.exe"
  WriteRegStr HKCU "Software\Memebot" "InstallDir" "$INSTDIR"
  WriteRegStr HKCU "${UNINST_KEY}" "DisplayName" "Memebot"
  WriteRegStr HKCU "${UNINST_KEY}" "DisplayVersion" "${VERSION}"
  WriteRegStr HKCU "${UNINST_KEY}" "Publisher" "Memebot"
  WriteRegStr HKCU "${UNINST_KEY}" "DisplayIcon" "$INSTDIR\memebot.ico"
  WriteRegStr HKCU "${UNINST_KEY}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "${UNINST_KEY}" "UninstallString" '"$INSTDIR\Desinstaller.exe"'
  WriteRegDWORD HKCU "${UNINST_KEY}" "NoModify" 1
  WriteRegDWORD HKCU "${UNINST_KEY}" "NoRepair" 1
SectionEnd

Section "Uninstall"
  Delete "$DESKTOP\Memebot.lnk"
  RMDir /r "$SMPROGRAMS\Memebot"
  RMDir /r "$INSTDIR\python"
  RMDir /r "$INSTDIR\precedent"
  RMDir /r "$INSTDIR\fenetre"
  RMDir /r "$INSTDIR\app\lib"
  RMDir /r "$INSTDIR\app\appli"
  RMDir /r "$INSTDIR\app\bot"
  RMDir /r "$INSTDIR\app\tools"
  Delete "$INSTDIR\app\*.py"
  Delete "$INSTDIR\app\VERSION"
  Delete "$INSTDIR\app\requirements.txt"
  Delete "$INSTDIR\app\README.md"
  Delete "$INSTDIR\app\mes-cles.modele.txt"
  Delete "$INSTDIR\memebot.pyw"
  Delete "$INSTDIR\memebot.ico"
  Delete "$INSTDIR\get-python.ps1"
  Delete "$INSTDIR\Desinstaller.exe"
  DeleteRegKey HKCU "${UNINST_KEY}"
  DeleteRegKey HKCU "Software\Memebot"

  MessageBox MB_YESNO|MB_ICONQUESTION|MB_DEFBUTTON2 "Supprimer aussi tes clés, tes réglages et les données du bot sur ce PC ?$\r$\n(Non = ils restent dans $INSTDIR\app)" IDNO keep
    RMDir /r "$INSTDIR\app"
    RMDir /r "$INSTDIR\etat"
    RMDir /r "$INSTDIR\sauvegardes"
    RMDir "$INSTDIR"
  keep:
SectionEnd
