#!/bin/bash
#
# Satori-Lite Multi-Architecture Docker Build Script
# ===================================================
# Builds Docker images for both amd64 (Windows/Intel) and arm64 (Apple Silicon)
#
# Usage:
#   ./build.sh                  # Build :latest locally
#   ./build.sh dev              # Build :dev locally
#   ./build.sh push             # Push :latest to Docker Hub
#   ./build.sh push dev         # Push :dev to Docker Hub
#   ./build.sh push latest dev  # Push multiple tags
#   ./build.sh push all         # Same as push (kept so the old habit still works)
#
# Pushing :latest also points :slim, satorinet/satorineuron:latest and
# satorinet/satorineuron:p2p at it (copies, no build of their own), so a
# container that follows any of those names updates with every release.
#

set -e

# Configuration
IMAGE_NAME="satorinet/satori-lite"
PLATFORMS="linux/amd64,linux/arm64"
BUILDER_NAME="multiarch"

# Colors
GREEN='\033[0;32m'
BLUE='\033[0;34m'
YELLOW='\033[1;33m'
NC='\033[0m'

echo -e "${BLUE}======================================${NC}"
echo -e "${BLUE}  Satori-Lite Multi-Arch Build${NC}"
echo -e "${BLUE}======================================${NC}"

# Ensure buildx builder exists
if ! docker buildx inspect "$BUILDER_NAME" >/dev/null 2>&1; then
    echo -e "${GREEN}[INFO]${NC} Creating buildx builder '$BUILDER_NAME'..."
    docker buildx create --name "$BUILDER_NAME" --use
else
    docker buildx use "$BUILDER_NAME"
fi

# Parse arguments
PUSH_MODE=false
TAGS=""
TAG_LIST=""

if [ "$1" = "push" ]; then
    PUSH_MODE=true
    shift
    # "all" is the same as push now (:slim is a copy of :latest); the word is
    # still taken so it is never read as a tag
    if [ "$1" = "all" ]; then
        shift
    fi
fi

# Get tags from remaining arguments, default to 'latest'
if [ $# -eq 0 ]; then
    TAGS="-t ${IMAGE_NAME}:latest"
    TAG_LIST="latest"
    TAG_LIST_WORDS="latest"
else
    TAG_LIST_WORDS="$*"
    for tag in "$@"; do
        TAGS="$TAGS -t ${IMAGE_NAME}:$tag"
        [ -n "$TAG_LIST" ] && TAG_LIST="$TAG_LIST, $tag" || TAG_LIST="$tag"
    done
fi

# Releasing :latest needs both repos on a clean,
# pushed main, so an unreviewed or unpushed tree never reaches every neuron.
PUSHES_LATEST=false
if [ "$PUSH_MODE" = true ]; then
    for tag in $TAG_LIST_WORDS; do [ "$tag" = "latest" ] && PUSHES_LATEST=true; done
    if [ "$PUSHES_LATEST" = true ]; then
        PROBLEMS=""
        for repo in . ../satorilib; do
            name="$(cd "$repo" 2>/dev/null && pwd || echo "$repo")"
            if ! git -C "$repo" rev-parse --git-dir >/dev/null 2>&1; then
                PROBLEMS="${PROBLEMS}  ${name}: not a git repository\n"
                continue
            fi
            branch="$(git -C "$repo" rev-parse --abbrev-ref HEAD 2>/dev/null)"
            [ "$branch" = "main" ] || PROBLEMS="${PROBLEMS}  ${name}: on branch '${branch}', not main\n"
            [ -z "$(git -C "$repo" status --porcelain 2>/dev/null)" ] || PROBLEMS="${PROBLEMS}  ${name}: has uncommitted or untracked changes\n"
            if git -C "$repo" fetch origin >/dev/null 2>&1; then
                [ "$(git -C "$repo" rev-parse HEAD 2>/dev/null)" = "$(git -C "$repo" rev-parse origin/main 2>/dev/null)" ] \
                    || PROBLEMS="${PROBLEMS}  ${name}: HEAD is not origin/main\n"
            else
                PROBLEMS="${PROBLEMS}  ${name}: git fetch failed, cannot compare with origin/main\n"
            fi
        done
        if [ -n "$PROBLEMS" ]; then
            echo "Refusing to push :latest:" >&2
            printf "%b" "$PROBLEMS" >&2
            exit 1
        fi
    fi
fi

if [ "$PUSH_MODE" = true ]; then
    echo -e "${GREEN}[INFO]${NC} Mode: Build and PUSH"
    echo -e "${GREEN}[INFO]${NC} Platforms: $PLATFORMS"
else
    echo -e "${YELLOW}[INFO]${NC} Mode: Local build only"
fi
echo -e "${GREEN}[INFO]${NC} Tags: $TAG_LIST"

# Build (satorilib is provided as a named build context so the Dockerfile can COPY --from=satorilib)
CACHE_ARG=""
[ "${NO_CACHE:-0}" = "1" ] && CACHE_ARG="--no-cache"

if [ "$PUSH_MODE" = true ]; then
    docker buildx build \
        --platform "$PLATFORMS" \
        --build-context satorilib=../satorilib \
        $CACHE_ARG \
        $TAGS \
        --push \
        .
else
    echo -e "${YELLOW}[INFO]${NC} Loading into local Docker (current platform only)..."
    docker buildx build \
        --build-context satorilib=../satorilib \
        $CACHE_ARG \
        $TAGS \
        --load \
        .
fi

echo ""
echo -e "${GREEN}======================================${NC}"
echo -e "${GREEN}  Build Complete!${NC}"
echo -e "${GREEN}======================================${NC}"
echo ""

# The names other than :latest that containers may follow are copies of it, so
# they update with every release: :slim (its own smaller build until that build
# became :latest) and the satorineuron names old installs use.
COPIES="${IMAGE_NAME}:slim satorinet/satorineuron:latest satorinet/satorineuron:p2p"
if [ "$PUSHES_LATEST" = true ]; then
    for copy in $COPIES; do
        echo -e "${GREEN}[INFO]${NC} Pointing ${copy} at ${IMAGE_NAME}:latest..."
        docker buildx imagetools create -t "$copy" "${IMAGE_NAME}:latest"
    done
fi

if [ "$PUSH_MODE" = true ]; then
    echo "Pushed to Docker Hub:"
    for tag in $TAG_LIST_WORDS; do
        echo "  - ${IMAGE_NAME}:$tag"
    done
    if [ "$PUSHES_LATEST" = true ]; then
        for copy in $COPIES; do
            echo "  - $copy (a copy of :latest)"
        done
    fi
    echo ""
    echo "Supported platforms:"
    echo "  - linux/amd64 (Windows, Intel Macs, Linux)"
    echo "  - linux/arm64 (Apple Silicon, ARM servers)"
else
    echo "Built locally: ${IMAGE_NAME}:${TAG_LIST}"
    echo ""
    echo -e "${YELLOW}To push to Docker Hub:${NC}"
    echo "  ./build.sh push             # Push :latest"
    echo "  ./build.sh push dev         # Push :dev"
    echo "  ./build.sh push latest dev  # Push multiple tags"
    echo "  (pushing :latest also points :slim and the satorineuron names at it)"
fi
