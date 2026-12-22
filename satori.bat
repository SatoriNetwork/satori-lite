@echo off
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
set DATA_DIR=%cd%\%INSTANCE%

rem Help
if "%CMD%"=="--help" goto :help
if "%CMD%"=="-h" goto :help

rem Commands
if "%CMD%"=="start" goto :start
if "%CMD%"=="stop" goto :stop
if "%CMD%"=="restart" goto :restart
if "%CMD%"=="logs" goto :logs
if "%CMD%"=="status" goto :status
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
echo                      machine and SSH tunnels reach it)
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
echo Web UI: http://localhost:24601 (24602 for instance 2, ...)
echo.
echo Data persists in: .\^<instance^>\config, wallet, models, data
exit /b 0

:start
docker start %CONTAINER_NAME%
echo Satori neuron %INSTANCE% started (port %PORT%)
exit /b 0

:stop
docker stop %CONTAINER_NAME% 2>nul
docker rm %CONTAINER_NAME% 2>nul
echo Satori neuron %INSTANCE% stopped and removed
exit /b 0

:restart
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

:unknown
echo Unknown command: %CMD%
echo Run 'satori --help' for usage
exit /b 1
