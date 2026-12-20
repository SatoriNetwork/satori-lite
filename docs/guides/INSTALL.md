# Satori Lite Installation

## Prerequisites

- Docker installed and running
- macOS, Linux, or Windows (WSL2)

## Quick Install

```bash
curl -fsSL https://raw.githubusercontent.com/SatoriNetwork/satori-lite/main/install.sh | bash
```

This will:
1. Pull the Satori Lite Docker image
2. Install the `satori` command
3. Start the Satori neuron

## Manual Installation

### 1. Pull the Docker image

```bash
docker pull satorinet/neuron:latest
```

### 2. Start the neuron

```bash
docker run -d --name satori \
    -v satori-data:/Satori/Neuron/data \
    satorinet/neuron:latest
```

### 3. Install the CLI command

```bash
sudo curl -fsSL https://raw.githubusercontent.com/SatoriNetwork/satori-lite/main/satori -o /usr/local/bin/satori
sudo chmod +x /usr/local/bin/satori
```

## Usage

### Enter the CLI

```bash
satori
```

### CLI Commands

Once in the CLI, you can use:

| Command | Description |
|---------|-------------|
| `/status` | Show neuron status |
| `/balance` | Show the wallet's or the alias's balance |
| `/streams` | Show stream assignments |
| `/neuron-logs` | Show recent logs |
| `/pause` | Pause the engine |
| `/unpause` | Resume the engine |
| `/stake` | Check stake status |
| `/pool` | Show pool status |
| `/clear` | Clear the screen |
| `/help` | Show all commands |
| `/exit` | Exit CLI (neuron keeps running) |

### Exit the CLI

Type `/exit` or press `Ctrl+C` to exit the CLI. The neuron continues running in the background.

## Managing the Container

### Stop the neuron

```bash
docker stop satori
```

### Start the neuron

```bash
docker start satori
```

### View logs

```bash
docker logs satori
```

### Remove the neuron

```bash
docker stop satori
docker rm satori
```

### Remove all data

```bash
docker volume rm satori-data
```

## Updating

Neurons installed with `install.sh` or the `satori` command update themselves:
`satori` starts one small updater container, `satori-updater`
([Watchtower](https://github.com/nicholas-fedor/watchtower), the maintained
fork), which checks once a day for a new image. When there is one it pulls it,
recreates the neuron with the same name, ports, settings and data folders, and
removes the old image. It only touches containers `satori` labeled for it, and
one updater serves every instance. To update at once, run `satori restart`. To
turn automatic updates off, run `SATORI_AUTO_UPDATE=0 satori restart` (this
removes the updater and the label); `satori restart` without it turns them back
on. Local mode (`satori local`) never auto-updates. To follow a different tag
(for example a `stable` one), set `SATORI_IMAGE_TAG` when you run `satori`.

To update a container you started by hand, as in the manual steps above:

```bash
docker stop satori
docker rm satori
docker pull satorinet/neuron:latest
docker run -d --name satori \
    -v satori-data:/Satori/Neuron/data \
    satorinet/neuron:latest
```

## Troubleshooting

### Container not running

```bash
# Check if container exists
docker ps -a | grep satori

# Start if stopped
docker start satori

# Or recreate if missing
docker run -d --name satori \
    -v satori-data:/Satori/Neuron/data \
    satorinet/neuron:latest
```

### Cannot connect to CLI

```bash
# Check container is running
docker ps | grep satori

# Check container logs
docker logs satori --tail 50
```

### Reset everything

```bash
docker stop satori
docker rm satori
docker volume rm satori-data
# Then reinstall
```
