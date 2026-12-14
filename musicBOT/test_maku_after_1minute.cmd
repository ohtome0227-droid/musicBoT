@echo off
setlocal
call "%~dp0start_maku_music_bot.cmd" --test-schedule %*
exit /b %ERRORLEVEL%
