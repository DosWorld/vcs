@echo off
setlocal
set VCS="c:\dev\vcs\vcs-cli.py"
for /f "tokens=2 delims=:." %%c in ('chcp') do set "CP=%%c"
chcp 65001 > nul
python %VCS% %*
set "RC=%ERRORLEVEL%"
chcp %CP% > nul
exit /b %RC%
