@echo off
setlocal
cd /d "%~dp0"
echo === Step 1/2: build the app ===
call build.bat nopause
if errorlevel 1 goto fail
for /f "tokens=2 delims==" %%v in ('findstr /b "VERSION" common.py') do set V=%%v
set V=%V: =%
set V=%V:"=%
set ISCC=
for %%p in ("%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe" "%ProgramFiles%\Inno Setup 6\ISCC.exe" "%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe") do if exist %%p set ISCC=%%~p
if "%ISCC%"=="" (
  echo.
  echo Inno Setup 6 is needed once to make the installer. Get it free from https://jrsoftware.org/isdl.php
  echo Install it, then run this file again.
  goto fail
)
echo === Step 2/2: make HearthSetup.exe (version %V%) ===
"%ISCC%" /DMyAppVersion=%V% installer\hearth.iss
if errorlevel 1 goto fail
echo.
echo Done: installer-out\HearthSetup.exe
explorer installer-out
goto end
:fail
echo.
echo Something went wrong - see the messages above.
:end
pause
