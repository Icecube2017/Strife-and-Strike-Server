@echo off
setlocal
call "%~dp0run.bat" close-rooms %*
exit /b %errorlevel%
