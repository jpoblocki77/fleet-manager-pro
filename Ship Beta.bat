@echo off
setlocal EnableExtensions
title Fleet Manager Pro - Ship Beta
rem Work from outside the release folder: it gets renamed at the end, and Windows won't rename a folder in use.
set "DEV=%~dp0"
cd /d "%~dp0..\.."

echo ============================================================
echo   Fleet Manager Pro - ship this version to the BETA TESTERS only
echo ============================================================
echo.
for /f "usebackq delims=" %%V in ("%DEV%Fleet Manager Pro\VERSION") do set "VER=%%V"
echo  Version to ship:  %VER%
echo.
echo  This builds Fleet Manager Pro once, publishes it as an update for the
echo  beta testers only, makes the beta Setup and packs the beta zip for the
echo  cloud server. Then it publishes the release notes on GitHub, where
echo  everyone can read them, and rebuilds Website.zip from the website's pages.
echo  The public channel and the website's download are not touched.
echo  It takes about 10 minutes.
echo.
echo  BEFORE you run this: bump  Fleet Manager Pro\VERSION  and run the tests,
echo  otherwise no tester is offered the update.
echo.

where python >nul 2>nul
if errorlevel 1 (
    echo  ! Python isn't installed or isn't on PATH. Install Python, then try again.
    goto :end
)

rem What's new, one feature per line: each line is a bullet point in the release notes.
set "NOTESFILE=%TEMP%\fmp-beta-notes-%RANDOM%.txt"
type nul > "%NOTESFILE%"
echo  What's new, shown to the beta testers: type ONE FEATURE PER LINE and press Enter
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
    python "%DEV%Ship Update.py" --beta --notes-file "%NOTESFILE%" && for /d %%D in ("Fleet Manager Pro RC *") do if exist "%%~fD\Build Output" start "" explorer "%%~fD\Build Output"
    del "%NOTESFILE%" >nul 2>nul
    echo.
    pause
    exit /b
)

:end
echo.
pause
endlocal
