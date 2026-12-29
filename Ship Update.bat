@echo off
setlocal EnableExtensions
title Fleet Manager Pro - Ship Update
rem Work from outside the release folder: it gets renamed at the end, and Windows won't rename a folder in use.
set "DEV=%~dp0"
cd /d "%~dp0..\.."

echo ============================================================
echo   Fleet Manager Pro - ship this version to EVERYONE
echo ============================================================
echo.
for /f "usebackq delims=" %%V in ("%DEV%Fleet Manager Pro\VERSION") do set "VER=%%V"
echo  Version to ship:  %VER%
echo.
echo  This builds Fleet Manager Pro once, publishes it as an update for
echo  everyone, makes the installer and packs the zip for the cloud server.
echo  Then it publishes the release notes: a GitHub release with the download,
echo  and a post on Discord. Push this version's source to GitHub first.
echo  It takes about 10 minutes.
echo.
echo  BEFORE you run this: bump  Fleet Manager Pro\VERSION  and run the tests,
echo  otherwise nobody is offered the update.
echo.

where python >nul 2>nul
if errorlevel 1 (
    echo  ! Python isn't installed or isn't on PATH. Install Python, then try again.
    goto :end
)

rem What's new, one feature per line: each line is a bullet point in the release notes.
set "NOTESFILE=%TEMP%\fmp-ship-notes-%RANDOM%.txt"
type nul > "%NOTESFILE%"
echo  What's new, shown to everyone: type ONE FEATURE PER LINE and press Enter
echo  after each. Press Enter on an empty line when you're done.
:askline
set "LINE="
set /p "LINE=   - "
if not defined LINE goto :asked
setlocal EnableDelayedExpansion
>>"!NOTESFILE!" echo(!LINE!
endlocal
goto :askline
:asked
echo.
rem One block, so it's read before the folder, and this file with it, is renamed.
(
    python "%DEV%Ship Update.py" --notes-file "%NOTESFILE%" && for /d %%D in ("Fleet Manager Pro RC *") do if exist "%%~fD\Build Output" start "" explorer "%%~fD\Build Output"
    del "%NOTESFILE%" >nul 2>nul
    echo.
    pause
    exit /b
)

:end
echo.
pause
endlocal
