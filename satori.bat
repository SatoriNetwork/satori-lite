@echo off
setlocal enabledelayedexpansion

:: Check if Docker is installed
where docker >nul 2>&1
if %errorlevel% neq 0 (
    echo Error: Docker is not installed. Please install Docker first.
    echo Visit: https://docs.docker.com/get-docker/
    exit /b 1
)

:: Check if Docker is running
docker info >nul 2>&1
if %errorlevel% neq 0 (
    echo Error: Docker is not running. Please start Docker and try again.
    exit /b 1
)

:: Production mode - uses Docker image code
set LOCAL_MODE=false
set IMAGE_TAG=latest
set IMAGE=satorinet/satori-lite:%IMAGE_TAG%
set BASE_PORT=24601

:: Automatic updates: one Watchtower container (satori-updater) serves every
:: instance. It checks daily and recreates only containers labeled
:: com.centurylinklabs.watchtower.enable=true. SATORI_AUTO_UPDATE=0 turns it off.
if not defined SATORI_AUTO_UPDATE set SATORI_AUTO_UPDATE=1
set UPDATER_NAME=satori-updater
set UPDATER_IMAGE=nickfedor/watchtower:1.25.1
set UPDATER_ARGS=--label-enable --cleanup --interval 86400

if not defined SATORI_RELAY_PUBLIC_BASE_PORT set SATORI_RELAY_PUBLIC_BASE_PORT=7777
if not defined SATORI_RELAY_PRIVATE_BASE_PORT set SATORI_RELAY_PRIVATE_BASE_PORT=7171

:: Parse "local" flag first
set "ARG1=%~1"
if /i "%ARG1%"=="local" (
    set LOCAL_MODE=true
    shift
    set "ARG1=%~1"
)

:: Parse instance number (default: 1)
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

:: Help
if "%CMD%"=="--help" goto :help
if "%CMD%"=="-h" goto :help

:: Commands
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

    :: The relay ran as nginx and strfry sidecar containers until 040e8dc; their
    :: nginx would hold the public relay port, so they go before the run.
    docker rm -f satori-local-relay-%PORT%-public-nginx satori-local-relay-%PORT%-public-strfry satori-local-relay-%PORT%-private-nginx satori-local-relay-%PORT%-private-strfry >nul 2>&1
    docker network rm satori-local-relay-%PORT%-public-net satori-local-relay-%PORT%-private-net >nul 2>&1

    :: Only a pulled image is updated by the updater, and only when it is on
    set UPDATE_LABEL_ARG=
    if "%LOCAL_MODE%"=="false" if not "%SATORI_AUTO_UPDATE%"=="0" set UPDATE_LABEL_ARG=--label com.centurylinklabs.watchtower.enable=true

    docker run -d --name %CONTAINER_NAME% ^
        --restart unless-stopped ^
        %UPDATE_LABEL_ARG% ^
        -p %UI_PUBLISH% ^
        -p %PUBLIC_RELAY_PORT%:%PUBLIC_RELAY_PORT% ^
        -p %PRIVATE_RELAY_PORT%:%PRIVATE_RELAY_PORT% ^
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

:ensure_updater
    :: A locally built image has nothing to pull
    if "%LOCAL_MODE%"=="true" exit /b 0

    if "%SATORI_AUTO_UPDATE%"=="0" (
        docker inspect %UPDATER_NAME% >nul 2>&1
        if !errorlevel! equ 0 (
            docker rm -f %UPDATER_NAME% >nul 2>&1
            echo Automatic updates are off: removed %UPDATER_NAME%
        )
        exit /b 0
    )

    docker inspect %UPDATER_NAME% >nul 2>&1
    if !errorlevel! equ 0 (
        :: Already there: leave it, but start it if it is stopped
        docker start %UPDATER_NAME% >nul 2>&1
        exit /b 0
    )

    docker run -d --name %UPDATER_NAME% --restart unless-stopped -v /var/run/docker.sock:/var/run/docker.sock %UPDATER_IMAGE% %UPDATER_ARGS% >nul 2>&1
    if !errorlevel! equ 0 (
        echo Automatic updates on: %UPDATER_NAME% checks daily ^(SATORI_AUTO_UPDATE=0 turns it off^)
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
echo   SATORI_AUTO_UPDATE Set to 0 to turn off daily automatic updates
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
