@echo off
setlocal
cd /d "%~dp0"
for /f "tokens=2 delims==" %%v in ('findstr /b "VERSION" common.py') do set V=%%v
set V=%V: =%
set V=%V:"=%
echo Releasing Hearth v%V%  (make sure CHANGELOG.md has a section for it)
choice /m "Continue"
if errorlevel 2 goto :eof
git add -A
git commit -m "Hearth %V%"
git tag v%V%
git push origin HEAD --tags
echo.
echo Pushed. GitHub now builds HearthSetup.exe and publishes the release (a few minutes).
echo Everyone with Hearth will be asked to update next time they open it.
pause
