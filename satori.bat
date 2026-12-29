@echo off
rem This script, for the commands it prints. Read before any shift, which moves
rem %0 too, and with delayed expansion off, which keeps a !
setlocal disabledelayedexpansion
set "SELF=%~f0"
setlocal enabledelayedexpansion

rem Check if Docker is installed
where docker >nul 2>&1
if %errorlevel% neq 0 (
    echo Error: Docker is not installed. Please install Docker first.
    echo Visit: https://docs.docker.com/get-docker/
    exit /b 1
)

rem Check if Docker is running
docker info >nul 2>&1
if %errorlevel% neq 0 (
    echo Error: Docker is not running. Please start Docker and try again.
    exit /b 1
)

rem Production mode - uses Docker image code
set LOCAL_MODE=false
set IMAGE_TAG=latest
set IMAGE=satorinet/satori-lite:%IMAGE_TAG%
set BASE_PORT=24601

rem Automatic updates: one Watchtower container (satori-updater) serves every
rem instance. It checks when it starts and then daily, and recreates only
rem containers labeled com.centurylinklabs.watchtower.enable=true in the scope
rem satori, which this script sets on the neuron container. Whether an instance
rem is updated is kept in the file auto-update in its data folder (on or off):
rem SATORI_AUTO_UPDATE=0 or 1 on a run writes it, with neither the file decides,
rem no file means on. The shared updater is never removed.
set UPDATER_NAME=satori-updater
set UPDATER_IMAGE=nickfedor/watchtower:1.25.1@sha256:9d46211c4dcdb089b8a7e5245feb4be86e5c7c8ea099c13366cbd73db46106b6
set UPDATER_ARGS=--label-enable --scope satori --cleanup --update-on-start --cooldown-delay 6h --interval 86400

if not defined SATORI_RELAY_PUBLIC_BASE_PORT set SATORI_RELAY_PUBLIC_BASE_PORT=7777
if not defined SATORI_RELAY_PRIVATE_BASE_PORT set SATORI_RELAY_PRIVATE_BASE_PORT=7171

rem Parse "local" flag first
set "ARG1=%~1"
if /i "%ARG1%"=="local" (
    set LOCAL_MODE=true
    shift
    set "ARG1=%~1"
)

rem Parse instance number (default: 1)
set INSTANCE=1
set CMD=
if defined ARG1 (
    echo %ARG1%| findstr /r "^[0-9][0-9]*$" >nul 2>&1
    if !errorlevel! equ 0 (
        set INSTANCE=%ARG1%
        set "CMD=%~2"
    ) else (
        set "CMD=%ARG1%"
    )
)

set CONTAINER_NAME=satori-%INSTANCE%
set /a PORT=%BASE_PORT% + %INSTANCE% - 1

if not defined SATORI_RELAY_PUBLIC_PORT set /a SATORI_RELAY_PUBLIC_PORT=%SATORI_RELAY_PUBLIC_BASE_PORT% + %INSTANCE% - 1
if not defined SATORI_RELAY_PRIVATE_PORT set /a SATORI_RELAY_PRIVATE_PORT=%SATORI_RELAY_PRIVATE_BASE_PORT% + %INSTANCE% - 1

set PUBLIC_RELAY_PORT=%SATORI_RELAY_PUBLIC_PORT%
set PRIVATE_RELAY_PORT=%SATORI_RELAY_PRIVATE_PORT%
set "DATA_DIR=%cd%\%INSTANCE%"

rem Help
if "%CMD%"=="--help" goto :help
if "%CMD%"=="-h" goto :help

rem Commands
if "%CMD%"=="start" goto :start
if "%CMD%"=="stop" goto :stop
if "%CMD%"=="restart" goto :restart
if "%CMD%"=="logs" goto :logs
if "%CMD%"=="status" goto :status
if "%CMD%"=="relay-key" goto :relay_key
if "%CMD%"=="" goto :cli
goto :unknown

:create_data_dirs
    if not exist "%DATA_DIR%\config" mkdir "%DATA_DIR%\config"
    if not exist "%DATA_DIR%\wallet" mkdir "%DATA_DIR%\wallet"
    if not exist "%DATA_DIR%\models" mkdir "%DATA_DIR%\models"
    if not exist "%DATA_DIR%\data" mkdir "%DATA_DIR%\data"
    exit /b 0

:create_container
    call :create_data_dirs
    call :resolve_auto_update
    call :resolve_ui_bind
    set "KEYDIR=!DATA_DIR!\wallet"
    call :has_keys
    if not defined HAS_KEYS echo Note: !DATA_DIR!\wallet has no keys, so a new wallet will be made there. If you had a neuron before, its keys are in the folder it ran from.

    if "%LOCAL_MODE%"=="false" (
        echo Pulling latest image...
        docker pull %IMAGE%
        set SATORI_ENV=prod
    ) else (
        echo Using local image: %IMAGE%
        set SATORI_ENV=dev
    )

    if defined SATORI_FORCE_ENV set SATORI_ENV=%SATORI_FORCE_ENV%

    set CENTRAL_URL_ARG=
    if defined SATORI_CENTRAL_URL set CENTRAL_URL_ARG=-e SATORI_CENTRAL_URL=%SATORI_CENTRAL_URL%

    set UI_PUBLISH=%PORT%:%PORT%
    if defined SATORI_UI_BIND set UI_PUBLISH=%SATORI_UI_BIND%:%PORT%:%PORT%

    set API_URL_ARG=
    if defined SATORI_API_URL set API_URL_ARG=-e SATORI_API_URL=%SATORI_API_URL%

    set RELAY_HOST_ARG=
    if defined SATORI_RELAY_PUBLIC_HOST set RELAY_HOST_ARG=-e "SATORI_RELAY_PUBLIC_HOST=!SATORI_RELAY_PUBLIC_HOST!"

    rem The relay ran as nginx and strfry sidecar containers until 040e8dc; their
    rem nginx would hold the public relay port, so they go before the run.
    docker rm -f satori-local-relay-%PORT%-public-nginx satori-local-relay-%PORT%-public-strfry satori-local-relay-%PORT%-private-nginx satori-local-relay-%PORT%-private-strfry >nul 2>&1
    docker network rm satori-local-relay-%PORT%-public-net satori-local-relay-%PORT%-private-net >nul 2>&1

    rem Only a pulled image is updated by the updater, and only when it is on
    set UPDATE_LABEL_ARG=
    if "%LOCAL_MODE%"=="false" if not "%AUTO_UPDATE%"=="0" set UPDATE_LABEL_ARG=--label com.centurylinklabs.watchtower.enable=true --label com.centurylinklabs.watchtower.scope=satori

    docker run -d --name %CONTAINER_NAME% ^
        --restart unless-stopped ^
        %UPDATE_LABEL_ARG% ^
        -p %UI_PUBLISH% ^
        -p %PUBLIC_RELAY_PORT%:%PUBLIC_RELAY_PORT% ^
        -p %PRIVATE_RELAY_PORT%:%PRIVATE_RELAY_PORT% ^
        -e SATORI_UPDATER=1 ^
        -e SATORI_ENV=%SATORI_ENV% ^
        -e SATORI_UI_PORT=%PORT% ^
        -e SATORI_RELAY_PUBLIC_PORT=%PUBLIC_RELAY_PORT% ^
        -e SATORI_RELAY_PRIVATE_PORT=%PRIVATE_RELAY_PORT% ^
        %CENTRAL_URL_ARG% ^
        %API_URL_ARG% ^
        %RELAY_HOST_ARG% ^
        -v "%DATA_DIR%\config:/Satori/Neuron/config" ^
        -v "%DATA_DIR%\wallet:/Satori/Neuron/wallet" ^
        -v "%DATA_DIR%\models:/Satori/models" ^
        -v "%DATA_DIR%\data:/Satori/Engine/db" ^
        %IMAGE%

    if %errorlevel% neq 0 (
        echo Error: Failed to create container. Is Docker running?
        exit /b 1
    )

    call :ensure_updater
    exit /b 0

:resolve_auto_update
    set AUTO_UPDATE=1
    if defined SATORI_AUTO_UPDATE (
        if "%SATORI_AUTO_UPDATE%"=="0" (
            set AUTO_UPDATE=0
            >"%DATA_DIR%\auto-update" echo(off
        ) else (
            >"%DATA_DIR%\auto-update" echo(on
        )
        exit /b 0
    )
    if exist "%DATA_DIR%\auto-update" (
        set "AU_FILE="
        set /p AU_FILE=<"%DATA_DIR%\auto-update"
        if "!AU_FILE!"=="off" set AUTO_UPDATE=0
    )
    exit /b 0

rem The address the web UI port opens on, kept per instance like auto-update, in
rem the file ui-bind in its data folder: SATORI_UI_BIND on a run writes it,
rem without it the file decides, no file means every address. A relay given by
rem the line (SATORI_RELAY_PUBLIC_HOST) makes that file say this computer only,
rem when nothing has said otherwise.
:resolve_ui_bind
    if not defined SATORI_UI_BIND if defined SATORI_RELAY_PUBLIC_HOST if not exist "%DATA_DIR%\ui-bind" set SATORI_UI_BIND=127.0.0.1
    if not defined SATORI_UI_BIND goto :read_ui_bind
    >"%DATA_DIR%\ui-bind" echo %SATORI_UI_BIND%
    exit /b 0
:read_ui_bind
    if exist "%DATA_DIR%\ui-bind" set /p SATORI_UI_BIND=<"%DATA_DIR%\ui-bind"
    exit /b 0

:ensure_updater
    rem A locally built image has nothing to pull
    if "%LOCAL_MODE%"=="true" exit /b 0

    rem Updates off for this instance: the shared updater stays as it is
    if "%AUTO_UPDATE%"=="0" exit /b 0

    set "UPDATER_CONFIG=%UPDATER_IMAGE% %UPDATER_ARGS%"
    docker inspect %UPDATER_NAME% >nul 2>&1
    if !errorlevel! equ 0 (
        set "CUR_CONFIG="
        for /f "delims=" %%L in ('docker inspect -f "{{ index .Config.Labels \"satori.updater.config\" }}" %UPDATER_NAME% 2^>nul') do set "CUR_CONFIG=%%L"
        if "!CUR_CONFIG!"=="!UPDATER_CONFIG!" (
            rem Current: just make sure it is running
            docker start %UPDATER_NAME% >nul 2>&1
            exit /b 0
        )
        rem Made by an older launcher: replace it with the current config
        docker rm -f %UPDATER_NAME% >nul 2>&1
    )

    docker run -d --name %UPDATER_NAME% --restart unless-stopped --label "satori.updater.config=%UPDATER_CONFIG%" -v /var/run/docker.sock:/var/run/docker.sock %UPDATER_IMAGE% %UPDATER_ARGS% >nul 2>&1
    if !errorlevel! equ 0 (
        echo Automatic updates on: %UPDATER_NAME% checks at start and daily ^(SATORI_AUTO_UPDATE=0 turns it off for this instance^)
    ) else (
        echo Warning: could not start the updater %UPDATER_NAME%; run 'satori restart' to update by hand.
    )
    exit /b 0

:has_keys
set "HAS_KEYS="
if exist "!KEYDIR!\wallet.yaml" set HAS_KEYS=1
if exist "!KEYDIR!\vault.yaml" set HAS_KEYS=1
if exist "!KEYDIR!\alias.yaml" set HAS_KEYS=1
exit /b 0

:check_folder
rem cmd drops a ! from a path it puts into a line, and the wallet would be
rem looked for, and made, in another folder
if "%cd%"=="!cd!" exit /b 0
echo Error: this folder has an exclamation mark or a caret in its name, which satori.bat cannot handle:
echo !cd!
echo Nothing was changed. Rename the folder, then run restart from it.
exit /b 1

rem FOUND is set when the container exists. Fails when docker cannot say.
rem Docker's lines end in LF only, which findstr cannot match to the end of.
:find_container
set "FOUND="
set "OUT=!TEMP!\satori-!RANDOM!!RANDOM!.txt"
docker ps -a --format "{{.Names}}" >"!OUT!" || goto :find_failed
for /f "usebackq delims=" %%n in ("!OUT!") do if "%%n"=="!CONTAINER_NAME!" set FOUND=1
del "!OUT!" >nul 2>&1
exit /b 0
:find_failed
del "!OUT!" >nul 2>&1
exit /b 1

rem THERE is where the container's wallet bind comes from, or nothing when it
rem has none, and WINPATH is set when that is a Windows path. Fails when docker
rem cannot say.
:wallet_of
set "THERE="
set "WINPATH="
set "OUT=!TEMP!\satori-!RANDOM!!RANDOM!.txt"
docker inspect -f "{{range .HostConfig.Binds}}{{println .}}{{end}}" !CONTAINER_NAME! >"!OUT!" || goto :find_failed
rem A line is source:destination or source:destination:mode, and a Windows
rem source has a colon after its drive letter. Docker writes UTF-8, so it is
rem read as that: else a folder with an accent reads as one that does not exist.
set "CP="
for /f "tokens=2 delims=:" %%c in ('chcp') do set "CP=%%c"
if defined CP set "CP=!CP: =!"
if defined CP set "CP=!CP:.=!"
chcp 65001 >nul 2>&1
setlocal disabledelayedexpansion
set "SOURCE="
for /f "usebackq tokens=1-3 delims=:" %%a in ("%OUT%") do (
    if "%%b"=="/Satori/Neuron/wallet" set "SOURCE=%%a"
    if "%%c"=="/Satori/Neuron/wallet" set "SOURCE=%%a:%%b"
)
endlocal & set "THERE=%SOURCE%"
if defined CP chcp !CP! >nul 2>&1
del "!OUT!" >nul 2>&1
if not defined THERE exit /b 0
rem Docker Desktop may name C:\x as /run/desktop/mnt/host/c/x and the like
set "REST="
if "!THERE:~0,22!"=="/run/desktop/mnt/host/" set "REST=!THERE:~22!"
if "!THERE:~0,10!"=="/host_mnt/" set "REST=!THERE:~10!"
if "!THERE:~0,10!"=="/mnt/host/" set "REST=!THERE:~10!"
if defined REST if "!REST:~1,1!"=="/" set "THERE=!REST:~0,1!:!REST:~1!"
if "!THERE:~1,2!"==":\" set WINPATH=1
if "!THERE:~1,2!"==":/" set WINPATH=1
if "!THERE:~0,2!"=="\\" set WINPATH=1
if not defined WINPATH exit /b 0
set "THERE=!THERE:/=\!"
rem One backslash where there were two, with delayed expansion off to keep a !
setlocal disabledelayedexpansion
set "FULL=%THERE%"
for %%p in ("%THERE%") do set "FULL=%%~fp"
endlocal & set "THERE=%FULL%"
if "!THERE:~-1!"=="\" if not "!THERE:~-2!"==":\" set "THERE=!THERE:~0,-1!"
exit /b 0

rem Goes before each block of printed commands: they are for cmd only
:say_cmd
echo Run these in Command Prompt (in PowerShell, type cmd first):
exit /b 0

rem Print the commands that run satori.bat again from the folder TARGET
:print_again
echo   cd /d "!TARGET!"
echo   "!SELF!" !AGAIN!
exit /b 0

rem HERE is this folder's wallet, with no doubled slash at a drive root
:set_here
set "HERE=!DATA_DIR!\wallet"
for %%p in ("!HERE!") do set "HERE=%%~fp"
exit /b 0

rem Before the first neuron is made here with no keys: an install older than
rem this script kept its wallet in %APPDATA%\Satori\wallet (satorineuron).
rem FOUND is from :find_container.
:check_old_install
if not "!INSTANCE!"=="1" exit /b 0
if defined FOUND exit /b 0
call :set_here
set "KEYDIR=!HERE!"
call :has_keys
if defined HAS_KEYS exit /b 0
if "!SATORI_NEW_WALLET!"=="1" exit /b 0
if not defined APPDATA exit /b 0
set "OLD=!APPDATA!\Satori\wallet"
set "KEYDIR=!OLD!"
call :has_keys
if not defined HAS_KEYS exit /b 0
set "AGAIN=!CMD!"
if "!LOCAL_MODE!"=="true" set "AGAIN=local !AGAIN!"
echo Error: !HERE! has no keys, but an older Satori neuron left a wallet in !OLD!.
echo A neuron made here would start on a new, empty wallet, so nothing was changed.
echo To use the old wallet, run these one at a time and stop if one fails.
echo If Docker says there is no container satorineuron, go on.
call :say_cmd
echo   docker stop satorineuron
if exist "!HERE!\*.yaml*" echo   move "!HERE!" "!HERE!-aside-!RANDOM!!RANDOM!"
if exist "!HERE!\*.yaml*" echo   mkdir "!HERE!"
if not exist "!HERE!" echo   mkdir "!HERE!"
echo   copy "!OLD!\*" "!HERE!"
set "TARGET=!cd!"
call :print_again
echo To start with a new wallet instead, set SATORI_NEW_WALLET to 1 and run this again.
exit /b 1

rem The bare command makes a container only when there is none
:check_create
call :find_container
if errorlevel 1 goto :cannot_look
if defined FOUND exit /b 0
call :check_folder
if errorlevel 1 exit /b 1
call :check_old_install
if errorlevel 1 exit /b 1
exit /b 0

rem Before docker start: Docker makes a missing wallet folder again, empty, and
rem the neuron would start on a new wallet there
:check_start
call :wallet_of 2>nul
if errorlevel 1 exit /b 0
if not defined WINPATH exit /b 0
if exist "!THERE!" exit /b 0
set "AGAIN=restart"
if not "!INSTANCE!"=="1" set "AGAIN=!INSTANCE! restart"
if "!LOCAL_MODE!"=="true" set "AGAIN=local !AGAIN!"
echo Error: container !CONTAINER_NAME! keeps its wallet in !THERE!, and that folder cannot be found, so nothing was started.
echo If it is on a drive or share that is not connected, connect it and run this again.
echo If you moved it, run this from the folder that holds !INSTANCE!\ now.
call :say_cmd
echo   "!SELF!" !AGAIN!
exit /b 1

rem For a THERE that does not exist: succeeds only when the nearest folder above
rem it that does can be listed, so it is not just hidden from us or on a drive
rem that is not there
:really_gone
setlocal disabledelayedexpansion
set "AT=%THERE%"
:go_up
for %%p in ("%AT%\..") do set "UP=%%~fp"
if /i "%UP%"=="%AT%" exit /b 1
set "AT=%UP%"
if not exist "%AT%" goto :go_up
dir /a "%AT%" >nul 2>&1 || exit /b 1
exit /b 0

rem Before restart stops anything: go on only when the new container will have
rem the wallet of the old one. Otherwise say what to do, with nothing changed.
:check_wallet
call :find_container
if errorlevel 1 goto :cannot_look
if not defined FOUND exit /b 0
call :wallet_of
if errorlevel 1 goto :cannot_look

call :set_here
set "KEPT=!CONTAINER_NAME!-old-!RANDOM!!RANDOM!"
set "AGAIN=restart"
if not "!INSTANCE!"=="1" set "AGAIN=!INSTANCE! restart"
if "!LOCAL_MODE!"=="true" set "AGAIN=local !AGAIN!"
if not defined THERE goto :wallet_inside
if /i "!THERE!"=="!HERE!" exit /b 0

rem A moved folder: the old one is gone and this one has keys. A drive that is
rem not connected or a network share may be back later, so that is not a move.
set "KEYDIR=!HERE!"
call :has_keys
set "HERE_KEYS=!HAS_KEYS!"
if not defined WINPATH goto :wallet_elsewhere
if not defined HERE_KEYS goto :wallet_elsewhere
if "!THERE:~0,2!"=="\\" goto :wallet_elsewhere
if exist "!THERE!" goto :wallet_elsewhere
call :really_gone
if errorlevel 1 goto :wallet_elsewhere
echo The old container kept its wallet in !THERE!, which no longer exists. The new one uses !HERE!.
exit /b 0

:cannot_look
echo Error: could not ask Docker about container !CONTAINER_NAME!, so nothing was changed.
exit /b 1

:wallet_elsewhere
echo Error: container !CONTAINER_NAME! keeps its wallet in !THERE!, not in !HERE!.
echo Restarting from this folder would start the neuron on a different wallet, so nothing was changed.
rem The folder to run from is two up, when the wallet is in its N\wallet
set "FROM="
if "!THERE:~1,1!"==":" for %%p in ("!THERE!\..\..") do set "FROM=%%~fp"
set "KEYDIR=!THERE!"
call :has_keys
if not defined FROM goto :elsewhere_unknown
if not defined HAS_KEYS goto :elsewhere_unknown
if /i not "!FROM!\!INSTANCE!\wallet"=="!THERE!" goto :elsewhere_unknown
echo To restart with the same wallet, run restart from its folder.
call :say_cmd
set "TARGET=!FROM!"
call :print_again
goto :elsewhere_on_purpose
:elsewhere_unknown
if not defined WINPATH goto :elsewhere_on_purpose
if not defined HAS_KEYS goto :elsewhere_missing
if exist "!HERE!\*.yaml*" goto :elsewhere_on_purpose
echo To bring that wallet here and keep the old container, run these one at a time and stop if one fails.
call :say_cmd
echo   docker stop !CONTAINER_NAME!
if not exist "!HERE!" echo   mkdir "!HERE!"
echo   copy "!THERE!\*" "!HERE!"
echo   docker rename !CONTAINER_NAME! !KEPT!
set "TARGET=!cd!"
call :print_again
exit /b 1
:elsewhere_missing
if not exist "!THERE!" echo That folder cannot be found. If you moved it, run restart from the folder that holds !INSTANCE!\ now.
:elsewhere_on_purpose
echo To go on from this folder on purpose and keep the old container, run these one at a time.
call :say_cmd
echo   docker stop !CONTAINER_NAME!
echo   docker rename !CONTAINER_NAME! !KEPT!
set "TARGET=!cd!"
call :print_again
if defined HERE_KEYS echo That starts the neuron with the wallet in !HERE!.
if not defined HERE_KEYS echo That makes a new, empty wallet, because !HERE! has no keys.
exit /b 1

:wallet_inside
echo Error: the wallet of container !CONTAINER_NAME! is inside the container itself, not in a folder on this computer.
echo Restart removes the container, and that wallet would be lost with it, so nothing was changed.
if exist "!HERE!\*.yaml*" goto :inside_own_folder
echo To copy the wallet out, keep the old container and restart, run these one at a time and stop if one fails.
call :say_cmd
if not exist "!HERE!" echo   mkdir "!HERE!"
echo   docker cp !CONTAINER_NAME!:/Satori/Neuron/wallet/. "!HERE!"
echo   docker stop !CONTAINER_NAME!
echo   docker rename !CONTAINER_NAME! !KEPT!
set "TARGET=!cd!"
call :print_again
goto :inside_end
:inside_own_folder
set "FROM=!HERE!-from-!KEPT!"
echo !HERE! already holds wallet files, so do not copy into it.
echo To save the container's wallet to a folder of its own and keep the old container, run these one at a time and stop if one fails.
call :say_cmd
echo   mkdir "!FROM!"
echo   docker cp !CONTAINER_NAME!:/Satori/Neuron/wallet/. "!FROM!"
echo   docker stop !CONTAINER_NAME!
echo   docker rename !CONTAINER_NAME! !KEPT!
echo After that, restart here uses !HERE!,
echo not what was saved in !FROM!.
set "KEYDIR=!HERE!"
call :has_keys
if not defined HAS_KEYS echo !HERE! has no keys, so restart would make a new, empty wallet there.
:inside_end
echo The old container is kept as !KEPT!. Do not remove it until your neuron runs with your wallet.
exit /b 1

:help
echo Satori Neuron
echo.
echo Usage: satori [local] [instance] [command]
echo.
echo Modes:
echo   local       Use local Docker image (SATORI_ENV=dev, no pull)
echo.
echo Environment overrides:
echo   SATORI_FORCE_ENV   Force container SATORI_ENV (e.g. prod)
echo   SATORI_CENTRAL_URL Override central URL
echo   SATORI_API_URL     Alias override for central URL
echo   SATORI_AUTO_UPDATE 0 or 1: turn automatic updates off or on for this instance.
echo                      Remembered in .\^<instance^>\auto-update; without it the file
echo                      decides, and with no file updates are on
echo   SATORI_UI_BIND     Address the web UI port opens on (127.0.0.1: only this
echo                      machine and SSH tunnels reach it). Remembered in
echo                      .\^<instance^>\ui-bind; 0.0.0.0 opens it again
echo   SATORI_RELAY_PUBLIC_HOST
echo                      This computer's public IPv4 address or domain: turns the
echo                      public relay on, once for each new value, and keeps the
echo                      web page on 127.0.0.1 unless SATORI_UI_BIND says otherwise
echo.
echo Managed relay ports:
echo   Public relay  base port: %SATORI_RELAY_PUBLIC_BASE_PORT%
echo   Private relay base port: %SATORI_RELAY_PRIVATE_BASE_PORT%
echo.
echo Instance:
echo   (number)    Instance number (default: 1)
echo.
echo Commands:
echo   (none)      Enter interactive CLI
echo   start       Start the neuron container
echo   stop        Stop the neuron container
echo   restart     Pull the latest image and recreate the neuron container
echo   logs        Show container logs
echo   status      Show container status
echo   relay-key   Show the address the relay is paid at, and its private key
echo   --help      Show this help
echo.
echo Examples:
echo   satori              # Run instance 1 on port 24601 (pulls latest)
echo   satori local        # Run instance 1 with local latest image
echo   satori 2            # Run instance 2 on port 24602
echo   satori local 2      # Run instance 2 with local latest image
echo   satori 2 stop       # Stop instance 2
echo   satori local restart # Restart with local latest image
echo   satori 3 logs       # Show logs for instance 3
echo.
echo Web UI: https://localhost:24601 (24602 for instance 2, ...)
echo.
echo Data persists in: .\^<instance^>\config, wallet, models, data
exit /b 0

:start
call :check_start
if errorlevel 1 exit /b 1
docker start %CONTAINER_NAME%
echo Satori neuron %INSTANCE% started (port %PORT%)
exit /b 0

:stop
docker stop %CONTAINER_NAME% 2>nul
echo Satori neuron %INSTANCE% stopped
exit /b 0

:restart
call :check_folder
if errorlevel 1 exit /b 1
call :check_wallet
if errorlevel 1 exit /b 1
call :check_old_install
if errorlevel 1 exit /b 1
echo Restarting Satori neuron %INSTANCE%...
docker stop %CONTAINER_NAME% 2>nul
docker rm %CONTAINER_NAME% 2>nul
call :create_container
if %errorlevel% neq 0 exit /b 1
echo Satori neuron %INSTANCE% restarted with latest image (port %PORT%)
exit /b 0

:logs
docker logs %CONTAINER_NAME% --tail 100 -f
exit /b 0

:relay_key
docker exec %CONTAINER_NAME% python /Satori/Neuron/relay_key.py
exit /b %errorlevel%

:status
docker ps --format "{{.Names}}" | findstr /r "^%CONTAINER_NAME%$" >nul 2>&1
if %errorlevel% equ 0 (
    echo Satori neuron %INSTANCE% is running (port %PORT%)
    docker ps --filter "name=%CONTAINER_NAME%" --format "Container: {{.Names}}\nStatus: {{.Status}}\nCreated: {{.CreatedAt}}"
) else (
    echo Satori neuron %INSTANCE% is not running
)
exit /b 0

:cli
docker ps --format "{{.Names}}" | findstr /r "^%CONTAINER_NAME%$" >nul 2>&1
if %errorlevel% equ 0 goto :run_cli

call :check_start
if errorlevel 1 goto :cli_refused
call :check_create
if errorlevel 1 goto :cli_refused
echo Satori neuron %INSTANCE% is not running. Starting on port %PORT%...

docker start %CONTAINER_NAME% >nul 2>&1
if %errorlevel% equ 0 (
    timeout /t 2 /nobreak >nul
    goto :run_cli
)

echo Container not found. Creating...
call :create_container
if %errorlevel% neq 0 exit /b 1

timeout /t 2 /nobreak >nul

:run_cli
docker exec -it %CONTAINER_NAME% python /Satori/Neuron/cli.py
exit /b 0

:cli_refused
rem A double click runs the bare command: keep the window open to be read
pause
exit /b 1

:unknown
echo Unknown command: %CMD%
echo Run 'satori --help' for usage
exit /b 1
