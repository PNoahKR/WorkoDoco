@echo off
setlocal
pushd "%~dp0" || exit /b 1
set "MESSENGER_PROVIDER=kakao"
call "%~dp0mail-agent.cmd" --db ".mail-agent\groupware-test.sqlite3" run --new-only %*
set "workerExit=%errorlevel%"
popd
exit /b %workerExit%
