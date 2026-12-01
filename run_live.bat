@echo off
rem Double-click to run the LIVE MyFundedPerps bot on Windows.
rem Keep this window open. Ctrl+C stops the bot; open positions keep their TP/SL on the server.
rem Never run the bot for the same account on two computers at once.
setlocal EnableExtensions
cd /d "%~dp0"
title perpsbot LIVE

rem ---------------------------------------------------------------- settings
rem Market: NAS100 or BTC. Your account ID is asked for once and saved in account_id.txt.
set "MARKET=NAS100"

rem ---------------------------------------------------------------- 1. Python environment (made once)
if not exist ".venv\Scripts\python.exe" (
    echo Making the Python environment ...
    set "PYEXE="
    where py >nul 2>nul && set "PYEXE=py -3"
    if not defined PYEXE (
        where python >nul 2>nul && set "PYEXE=python"
    )
    if not defined PYEXE (
        echo Python was not found. Install Python 3.12 from https://www.python.org/downloads/
        echo and tick "Add python.exe to PATH" during the install. Then double-click this again.
        goto :end
    )
    call %%PYEXE%% -m venv .venv
    if errorlevel 1 (
        echo Could not make the Python environment.
        goto :end
    )
)
".venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check -r requirements.txt
if errorlevel 1 (
    echo Installing the Python packages failed. Check your internet connection and try again.
    goto :end
)

rem ---------------------------------------------------------------- 2. live key
if not exist "mfp_live_key.txt" (
    echo.
    echo Missing key file: %CD%\mfp_live_key.txt
    echo On the MyFundedPerps site make a LIVE "Read And Trade" API key ^(it starts with fp_live_^),
    echo paste it alone into a text file with that name in this folder, then double-click this again.
    goto :end
)

rem ---------------------------------------------------------------- 3. account ID (asked once)
if not exist "account_id.txt" (
    echo.
    echo Your accounts:
    ".venv\Scripts\python.exe" run_windows.py --live --accounts --account list --confirm-live
    echo.
    echo Copy the long ID at the start of the line of the account to trade, paste it here and press Enter.
    set /p "ACCT=Account ID: "
    call :saveacct
)
set /p ACCT=<account_id.txt
if "%ACCT%"=="" (
    del account_id.txt >nul 2>nul
    echo No account ID saved. Double-click this again.
    goto :end
)

rem ---------------------------------------------------------------- 4. run; restart after a crash
set /a RESTARTS=0
:loop
echo.
echo %date% %time%  starting the LIVE bot: account %ACCT%, market %MARKET%
".venv\Scripts\python.exe" run_windows.py --live --account %ACCT% --confirm-live --market %MARKET%
set "CODE=%errorlevel%"
if not "%CODE%"=="1" goto :stopped
set /a RESTARTS+=1
if %RESTARTS% GTR 20 (
    echo Stopped after 20 restarts.
    goto :stopped
)
echo The bot stopped with an error. Restarting in 60 seconds ^(restart %RESTARTS% of 20^). Close the window to cancel.
timeout /t 60 /nobreak >nul
goto :loop

:stopped
echo.
echo The bot has stopped ^(code %CODE%^). Logs are in mfp_bot\logs\
if "%CODE%"=="2" echo Code 2 = a key, account or price-feed problem: read the lines above.

:end
echo.
pause
exit /b

:saveacct
>account_id.txt echo %ACCT%
exit /b
