#!/bin/bash
#
# Install (or update) a Satori neuron.
#
# Installs the `satori` command and starts the neuron through it, with its
# wallet, config, models and data kept on disk in ~/satori/1 so they survive
# every update.
#
# Older versions of this script ran a container named `satori` that kept the
# wallet inside the container. If one exists, its keys (and config, models,
# data) are copied out to ~/satori/1 first, and the old container is stopped and
# renamed, never deleted, so nothing can be lost.
#
# When ~/satori/1 has no wallet and one from before is found elsewhere, nothing
# is changed; SATORI_NEW_WALLET=1 goes on with a new one.
#
# Overridable: SATORI_HOME (default ~/satori), SATORI_INSTALL_DIR (default
# /usr/local/bin), SATORI_LEGACY_CONTAINER (default satori),
# SATORI_WRAPPER_URL (default: the satori script on main).

HOME_SET="${SATORI_HOME:-}"
SATORI_HOME="${SATORI_HOME:-$HOME/satori}"
INSTALL_DIR="${SATORI_INSTALL_DIR:-/usr/local/bin}"
LEGACY="${SATORI_LEGACY_CONTAINER:-satori}"
WRAPPER_URL="${SATORI_WRAPPER_URL:-https://raw.githubusercontent.com/SatoriNetwork/satori-lite/main/satori}"
DATA="$SATORI_HOME/1"

fail() {
    echo ""
    echo "Error: $1"
    exit 1
}

# A word as it can be pasted into a shell
quote() {
    case "$1" in
        *[!A-Za-z0-9_./-]*) printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")" ;;
        *) printf '%s' "$1" ;;
    esac
}

has_keys() {
    ls "$1"/*.yaml &> /dev/null
}

# The alias or the wallet itself (vault.yaml in the old layout)
has_wallet() {
    [ -f "$1/wallet.yaml" ] || [ -f "$1/vault.yaml" ] || [ -f "$1/alias.yaml" ]
}

# True when nothing can be overwritten by copying into $1
is_free() {
    [ ! -e "$1" ] || { [ -r "$1" ] && [ -x "$1" ] && ! ls "$1"/*.yaml* > /dev/null 2>&1; }
}

# Where the container's wallet is: the folder or volume as it was given
# (HostConfig.Binds), or nothing when it is inside the container. A --mount or a
# mounted parent folder shows only under .Mounts.
wallet_of() {
    local wallet=/Satori/Neuron/wallet binds mounts there at line name src
    binds="$(docker inspect -f '{{range .HostConfig.Binds}}{{println .}}{{end}}' "$1")" || return 1
    there="$(printf '%s\n' "$binds" | grep ":${wallet}" | head -n 1)"
    there="${there%%:${wallet}*}"
    if [ -z "$there" ]; then
        mounts="$(docker inspect -f '{{range .Mounts}}{{printf "%s|%s|%s\n" .Destination .Name .Source}}{{end}}' "$1")" || return 1
        for at in "$wallet" /Satori/Neuron /Satori; do
            line="$(printf '%s\n' "$mounts" | grep "^${at}|" | head -n 1)"
            [ -n "$line" ] || continue
            line="${line#*|}"
            name="${line%%|*}"
            src="${line#*|}${wallet#$at}"
            # Docker Desktop may put /host_mnt before the computer's own path
            [ -e "$src" ] || src="${src#/host_mnt}"
            there="${name:-$src}"
            break
        done
    fi
    printf '%s' "$there"
}

# Check Docker
if ! command -v docker &> /dev/null; then
    echo "Docker is not installed. Please install Docker first:"
    echo "  https://docs.docker.com/get-docker/"
    exit 1
fi
if ! docker info &> /dev/null; then
    fail "Docker is not running. Please start Docker."
fi

# What docker says when it fails. A file of this run's own, removed at exit
ERR="$(mktemp)" || fail "could not make a temporary file, so nothing was changed."
trap 'rm -f "$ERR"' EXIT

# A neuron already set up as satori-1 keeps its wallet in the folder it was
# started from. When that is not $DATA (a copy of the repository run with
# ./satori or satori.bat, or a container made by hand), the restart below would
# start it on a new, empty wallet, so stop before changing anything. The bind
# is read as the launcher gave it, the same on every platform.
if docker ps -a --format '{{.Names}}' | grep -qx satori-1; then
    WALLET_HERE="$(cd "$SATORI_HOME" 2> /dev/null && pwd)/1/wallet"
    WALLET_THERE="$(docker inspect -f '{{range .HostConfig.Binds}}{{println .}}{{end}}' satori-1 2> /dev/null \
        | grep ':/Satori/Neuron/wallet' | head -n 1)"
    WALLET_THERE="${WALLET_THERE%%:/Satori/Neuron/wallet*}"
    if [ -z "$WALLET_THERE" ]; then
        MOUNTED="$(wallet_of satori-1)" || fail "could not look at container 'satori-1', so nothing was changed."
        if [ -n "$MOUNTED" ]; then
            fail "the neuron in container 'satori-1' keeps its wallet in $MOUNTED, mounted another way than this script does, not in $DATA/wallet.
Going on would restart it with a different wallet, so nothing was changed."
        fi
        KEPT="satori-1-old-$(date +%Y%m%d%H%M%S)"
        TO="$DATA/wallet"
        is_free "$TO" || TO="$DATA/wallet-from-$KEPT"
        echo ""
        echo "Error: the neuron in container 'satori-1' keeps its wallet in the container itself, not in $DATA/wallet."
        echo "Going on would remove that container and its wallet, so nothing was changed."
        if [ "$TO" = "$DATA/wallet" ]; then
            echo "To copy the wallet out and keep the old container, run:"
        else
            echo "$DATA/wallet already holds other wallet files, so do not copy into it."
            echo "To save the container's wallet to a folder of its own and keep the old container, run:"
        fi
        cat <<EOF
  mkdir -p $(quote "$TO") && \\
  docker cp satori-1:/Satori/Neuron/wallet/. $(quote "$TO/") && \\
  docker stop satori-1 && \\
  docker rename satori-1 $KEPT
Then run this script again.
EOF
        [ "$TO" = "$DATA/wallet" ] || echo "It will use $DATA/wallet, not what was saved in $TO."
        echo "The old container is kept as $KEPT. Do not remove it until your neuron runs with your wallet."
        exit 1
    fi
    if [ "$WALLET_THERE" != "$WALLET_HERE" ]; then
        fail "the neuron in container 'satori-1' keeps its wallet in $WALLET_THERE, not in $DATA/wallet.
Going on would restart it with a new, empty wallet, so nothing was changed.
If you run ./satori or satori.bat from a copy of the repository, update that copy (git pull) and run its restart there.
To install the satori command for that folder instead, run this script again with SATORI_HOME set to the folder that holds 1/."
    fi
fi

# 0 when the container's wallet folder holds a wallet, 1 when it does not, 2
# when that could not be told. Only the names are read; nothing is written.
container_has_wallet() {
    local list status
    list="$(docker cp "$1:/Satori/Neuron/wallet" - 2> "$ERR" | tar -t 2> /dev/null; exit "${PIPESTATUS[0]}")"
    status=$?
    if [ "$status" != 0 ]; then
        grep -q "Could not find" "$ERR" && return 1
        return 2
    fi
    printf '%s\n' "$list" | grep -qE '(^|/)(wallet|vault|alias)\.yaml$'
}

# 0 when every file in the container's wallet folder, spare copies and backups
# too, is byte for byte in $DATA/wallet, 1 when one is not, 2 when there is no
# wallet to compare. Nothing is written or printed from the files.
same_wallet() {
    local list name compared=2
    list="$(docker cp "$1:/Satori/Neuron/wallet" - 2> /dev/null | tar -t 2> /dev/null; exit "${PIPESTATUS[0]}")" || return 2
    while IFS= read -r name; do
        # The names start with the folder's own, and folders end in a slash
        case "$name" in */ | "") continue ;; esac
        name="${name#wallet/}"
        docker cp "$1:/Satori/Neuron/wallet/$name" - 2> /dev/null < /dev/null | tar -xOf - 2> /dev/null \
            | cmp -s - "$DATA/wallet/$name" || return 1
        case "$name" in wallet.yaml | vault.yaml | alias.yaml) compared=0 ;; esac
    done <<< "$list"
    return "$compared"
}

# A wallet from before may be somewhere else. Going on would make a new one, so
# look before changing anything, unless there is one here or one will be rescued
# from the old container below.
FOUND=()
FOUND_COPY=()

# One place a wallet was found: its name, and the command that copies it here
found() {
    FOUND+=("$1")
    FOUND_COPY+=("$2")
}

# Whether satorineuron holds a wallet, and where it is in FOUND when listed
NEURON_HAS=""
NEURON_AT=""

look_in_container() {
    local mounted other
    docker ps -a --format '{{.Names}}' | grep -qx "$1" || return 0
    container_has_wallet "$1"
    case $? in
        0)
            if [ "$1" = satorineuron ]; then
                NEURON_HAS=1
                # Its wallet folder may be one listed already
                mounted="$(wallet_of "$1" 2> /dev/null)"
                for other in "${SEEN[@]}"; do
                    case "$mounted" in /*) [ "$mounted" -ef "$other" ] && return 0 ;; esac
                done
                NEURON_AT="${#FOUND[@]}"
            fi
            found "container '$1'" "docker cp $1:/Satori/Neuron/wallet/. $(quote "$DATA/wallet/")" ;;
        2)
            cat "$ERR"
            fail "could not look for a wallet in container '$1', so nothing was changed.
To go on with a new wallet anyway, run this script again with SATORI_NEW_WALLET=1." ;;
    esac
}

if [ "$SATORI_NEW_WALLET" != 1 ] && ! has_wallet "$DATA/wallet"; then
    LOOK=1
    if docker ps -a --format '{{.Names}}' | grep -qx "$LEGACY" && ! has_keys "$DATA/wallet"; then
        container_has_wallet "$LEGACY"
        case $? in
            0) LOOK=0 ;;
            2)
                cat "$ERR"
                fail "could not look for a wallet in container '$LEGACY', so nothing was changed." ;;
        esac
    fi
    if [ "$LOOK" = 1 ]; then
        SEEN=()
        for DIR in "$HOME/.satori/wallet" "$(pwd)/1/wallet" "$HOME/1/wallet" "$HOME/satori-lite/1/wallet"; do
            [ -d "$DIR" ] && [ ! "$DIR" -ef "$DATA/wallet" ] || continue
            # A folder we cannot read may hold one
            if has_wallet "$DIR" || [ ! -r "$DIR" ] || [ ! -x "$DIR" ]; then
                for OTHER in "${SEEN[@]}"; do
                    [ "$DIR" -ef "$OTHER" ] && continue 2
                done
                SEEN+=("$DIR")
                found "$DIR" "cp -Rp $(quote "$DIR/.") $(quote "$DATA/wallet/")"
            fi
        done
        look_in_container satorineuron
        # With other key files here, the rescue below leaves the old one alone
        has_keys "$DATA/wallet" && [ "$LEGACY" != satorineuron ] && look_in_container "$LEGACY"
    fi
fi

if [ "${#FOUND[@]}" -gt 0 ]; then
    echo ""
    echo "Error: there is no wallet in $DATA/wallet yet, but there is one from before, so nothing was changed."
    # Other key files here are set aside, never copied over
    ASIDE=""
    # A satorineuron left running would be a second neuron on the same keys and
    # port, so it is stopped before any copy
    STOP=""
    REMOVES=""
    if docker ps -a --format '{{.Names}}' | grep -qx satorineuron; then
        if [ "$(docker inspect -f '{{.HostConfig.AutoRemove}}' satorineuron 2> /dev/null)" = false ]; then
            STOP="docker update --restart=no satorineuron && docker stop satorineuron && "
        else
            # Stopping removes one made with --rm, so save its wallet first
            STOP="docker stop satorineuron && "
            if [ -n "$NEURON_HAS" ]; then
                REMOVES="$DATA/wallet-from-satorineuron-$(date +%Y%m%d%H%M%S)"
                STOP="mkdir -p $(quote "$REMOVES") && docker cp satorineuron:/Satori/Neuron/wallet/. $(quote "$REMOVES/") && $STOP"
                [ -z "$NEURON_AT" ] || FOUND_COPY[$NEURON_AT]="cp -Rp $(quote "$REMOVES/.") $(quote "$DATA/wallet/")"
            fi
        fi
    fi
    is_free "$DATA/wallet" || ASIDE="mv $(quote "$DATA/wallet") $(quote "$DATA/wallet-aside-$(date +%Y%m%d%H%M%S)") && "
    I=0
    while [ "$I" -lt "${#FOUND[@]}" ]; do
        echo ""
        echo "Found in ${FOUND[$I]}. To use it, run:"
        echo "  ${STOP}${ASIDE}mkdir -p $(quote "$DATA/wallet") && ${FOUND_COPY[$I]}"
        I=$((I + 1))
    done
    echo ""
    [ "${#FOUND[@]}" -gt 1 ] && echo "Run only the one for the wallet you want."
    [ -z "$REMOVES" ] || echo "The container 'satorineuron' may remove itself when stopped, so its wallet is saved to $REMOVES first."
    echo "Then run this script again."
    echo "To start with a new, empty wallet instead, run:"
    echo "  curl -fsSL https://raw.githubusercontent.com/SatoriNetwork/satori-lite/main/install.sh | ${HOME_SET:+SATORI_HOME=$(quote "$HOME_SET") }SATORI_NEW_WALLET=1 bash"
    exit 1
fi

# Install the satori command
echo "Installing the satori command..."
if [ -w "$INSTALL_DIR" ]; then
    curl -fsSL "$WRAPPER_URL" -o "$INSTALL_DIR/satori" || fail "could not download the satori command."
    chmod +x "$INSTALL_DIR/satori"
else
    sudo curl -fsSL "$WRAPPER_URL" -o "$INSTALL_DIR/satori" || fail "could not download the satori command."
    sudo chmod +x "$INSTALL_DIR/satori"
fi

mkdir -p "$DATA/wallet" "$DATA/config" "$DATA/models" "$DATA/data"

# Said again at the end when the old container must be kept
KEEP=""

# Rescue a neuron from an older install: its wallet lives inside the container
if docker ps -a --format '{{.Names}}' | grep -qx "$LEGACY"; then
    echo "Found a neuron from an older install (container '$LEGACY')."
    if has_keys "$DATA/wallet"; then
        echo "  $DATA/wallet already has keys; not copying over them."
    else
        echo "  Copying its wallet out to $DATA/wallet..."
        if ! docker cp "$LEGACY:/Satori/Neuron/wallet/." "$DATA/wallet/" 2> "$ERR"; then
            if grep -q "Could not find" "$ERR"; then
                echo "  It has no wallet yet; nothing to copy."
            else
                cat "$ERR"
                fail "could not copy the wallet out of '$LEGACY'. Nothing was changed; the old container is untouched."
            fi
        fi
        # The rest is worth keeping too, but the wallet is what matters
        docker cp "$LEGACY:/Satori/Neuron/config/." "$DATA/config/" &> /dev/null
        docker cp "$LEGACY:/Satori/models/." "$DATA/models/" &> /dev/null
        docker cp "$LEGACY:/Satori/Engine/db/." "$DATA/data/" &> /dev/null
        if has_keys "$DATA/wallet"; then
            echo "  Wallet copied: $(ls "$DATA/wallet" | tr '\n' ' ')"
        fi
    fi
    OLD_NAME="${LEGACY}-old-$(date +%Y%m%d%H%M%S)"
    docker stop "$LEGACY" > /dev/null 2>&1
    docker update --restart=no "$LEGACY" > /dev/null 2>&1
    docker rename "$LEGACY" "$OLD_NAME" || fail "could not rename '$LEGACY'. Your wallet is copied to $DATA/wallet."
    echo "  The old container is stopped and kept as '$OLD_NAME'."
    same_wallet "$OLD_NAME"
    case $? in
        0)
            echo "  Its wallet is the same as the one in $DATA/wallet."
            echo "  Once your neuron is running with your wallet, you can remove it: docker rm $OLD_NAME" ;;
        1) KEEP="The wallet folder in the old container '$OLD_NAME' has files that are missing from $DATA/wallet or differ there. Keep it: do not remove it." ;;
        *) KEEP="No wallet in '$OLD_NAME' could be compared with $DATA/wallet. Keep it: do not remove it." ;;
    esac
    [ -z "$KEEP" ] || echo "  $KEEP"
fi

# Start the neuron (pulls the latest image)
echo "Starting the Satori neuron..."
cd "$SATORI_HOME" || fail "could not open $SATORI_HOME"
"$INSTALL_DIR/satori" restart || fail "the neuron did not start. Your files are in $DATA."

echo ""
echo "Satori installed. Your wallet and data are in: $DATA"
echo "Back that folder up; it holds your keys."
if [ -n "$KEEP" ]; then
    echo ""
    echo "$KEEP"
fi
echo ""
echo "Run satori commands from $SATORI_HOME:"
echo "  cd $SATORI_HOME && satori restart   # update now (it also updates daily on its own)"
echo "  cd $SATORI_HOME && satori logs      # follow the logs"
echo "  cd $SATORI_HOME && satori           # open the wallet CLI"
echo ""
echo "Web UI: https://localhost:24601"
