@echo off
setlocal enabledelayedexpansion

rem deploy.bat - build + cai dat/cap nhat/go BotasaurusService tren Windows,
rem thay cho vua chay tay pyinstaller vua chay tay tung lenh sc.exe.
rem Chi can may da cai san Python (co lenh "python" trong PATH) - deploy.bat
rem tu tao .venv va cai dependencies (pip install -r requirements.txt) neu thieu,
rem khong can lam tay, khong can activate venv.
rem
rem Cach dung (chay Command Prompt / PowerShell voi quyen Administrator, hoac
rem chuot phai file nay -> Run as administrator):
rem   deploy.bat install     -> build + copy dist\BotasaurusService vao SERVICE_DIR, tao + start service (lan dau)
rem   deploy.bat update      -> build lai, stop service, copy de build moi, start lai (cap nhat code)
rem   deploy.bat start
rem   deploy.bat stop
rem   deploy.bat remove      -> stop + xoa service (khong xoa SERVICE_DIR)
rem Khong truyen tham so (vd double-click file) = mac dinh "install".

set "SERVICE_NAME=BotasaurusService"
set "SERVICE_DIR=C:\Services\BotasaurusService"
set "SCRIPT_DIR=%~dp0"
set "DIST_DIR=%SCRIPT_DIR%dist\BotasaurusService"
set "PYINSTALLER=%SCRIPT_DIR%.venv\Scripts\pyinstaller.exe"
set "ACTION=%~1"

if "%ACTION%"=="" set "ACTION=install"

net session >nul 2>&1
if not %errorlevel%==0 (
    echo [ERROR] Phai chay deploy.bat voi quyen Administrator ^(chuot phai -^> Run as administrator^).
    goto :done
)

if /i "%ACTION%"=="install" call :install & goto :done
if /i "%ACTION%"=="update" call :update & goto :done
if /i "%ACTION%"=="start" call :start & goto :done
if /i "%ACTION%"=="stop" call :stop & goto :done
if /i "%ACTION%"=="remove" call :remove & goto :done

echo Usage: deploy.bat [install^|update^|start^|stop^|remove]
goto :done

:ensure_venv
if exist "%SCRIPT_DIR%.venv\Scripts\python.exe" goto :ensure_deps
where python >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Khong tim thay "python" trong PATH. Cai Python roi chay lai deploy.bat.
    exit /b 1
)
echo Chua thay .venv, tao moi ...
python -m venv "%SCRIPT_DIR%.venv"
if errorlevel 1 (
    echo [ERROR] Tao .venv that bai.
    exit /b 1
)
:ensure_deps
if exist "%PYINSTALLER%" goto :eof
echo Cai dependencies vao .venv ^(pip install -r requirements.txt^) ...
"%SCRIPT_DIR%.venv\Scripts\pip.exe" install -r "%SCRIPT_DIR%requirements.txt"
if errorlevel 1 (
    echo [ERROR] pip install -r requirements.txt that bai.
    exit /b 1
)
goto :eof

:build
call :ensure_venv
echo Build BotasaurusService bang PyInstaller ...
pushd "%SCRIPT_DIR%"
"%PYINSTALLER%" --noconfirm windows_service.spec
set "BUILD_ERR=%errorlevel%"
popd
if not "%BUILD_ERR%"=="0" (
    echo [ERROR] pyinstaller build that bai.
    exit /b 1
)
goto :eof

:copy_build
if not exist "%DIST_DIR%\%SERVICE_NAME%.exe" (
    echo [ERROR] Khong thay %DIST_DIR%\%SERVICE_NAME%.exe sau khi build.
    exit /b 1
)
echo Copy build tu "%DIST_DIR%" sang "%SERVICE_DIR%" ...
robocopy "%DIST_DIR%" "%SERVICE_DIR%" /MIR /NFL /NDL /NJH >nul
if %errorlevel% geq 8 (
    echo [ERROR] robocopy that bai voi exit code %errorlevel%.
    exit /b 1
)
goto :eof

:install
call :build
call :copy_build
sc.exe query %SERVICE_NAME% >nul 2>&1
if %errorlevel%==0 (
    echo Service %SERVICE_NAME% da ton tai, bo qua create.
) else (
    sc.exe create %SERVICE_NAME% binPath= "%SERVICE_DIR%\%SERVICE_NAME%.exe" start= auto DisplayName= "Botasaurus Scraping API"
    sc.exe description %SERVICE_NAME% "FastAPI service bypass Cloudflare cho HRM (download/json)."
    sc.exe failure %SERVICE_NAME% reset= 86400 actions= restart/5000/restart/5000/restart/5000
)
call :start
goto :eof

:update
call :build
call :stop
call :copy_build
call :start
goto :eof

:start
sc.exe start %SERVICE_NAME%
goto :eof

:stop
sc.exe query %SERVICE_NAME% | findstr /C:"STATE" | findstr /C:"STOPPED" >nul
if %errorlevel%==0 goto :eof
sc.exe query %SERVICE_NAME% >nul 2>&1
if not %errorlevel%==0 goto :eof
sc.exe stop %SERVICE_NAME%
rem sc.exe stop la bat dong bo - cho service thuc su STOPPED (toi da ~15s, khop
rem voi SvcStop() join thread timeout=10s trong windows_service.py) truoc khi
rem robocopy de tranh loi "file in use" khi copy de BotasaurusService.exe.
set "WAIT_COUNT=0"
:wait_stopped
sc.exe query %SERVICE_NAME% | findstr /C:"STATE" | findstr /C:"STOPPED" >nul
if %errorlevel%==0 goto :eof
set /a WAIT_COUNT+=1
if %WAIT_COUNT% geq 15 (
    echo [WARN] %SERVICE_NAME% chua STOPPED sau 15s, van tiep tuc copy.
    goto :eof
)
timeout /t 1 /nobreak >nul
goto :wait_stopped

:remove
call :stop
sc.exe delete %SERVICE_NAME%
goto :eof

:done
echo.
pause
