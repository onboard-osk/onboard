#!/bin/bash
# Description:
# This script automatically builds Debian (.deb) packages for Onboard.
#
# It performs the following steps:
#   1. Installs the required system and build dependencies.
#   2. Determines the Onboard version from setup.py.
#   3. Cleans previous build files.
#   4. Exports the committed source (git archive HEAD) into a tarball and
#      unpacks it in a temporary directory. Uncommitted changes and ignored
#      build leftovers (.pybuild/, in-tree *.so, ...) never reach the package.
#   5. Builds the Debian packages.
#   6. Moves the generated files to the "./build/debs" directory.
#
# Note: Run this script from the Onboard source directory and it requires sudo privileges.
#
# Author: Lukas Gottschall

# Get the absolute path of the script's directory
SCRIPT_PATH="$(cd -- "$(dirname "$0")" >/dev/null 2>&1; pwd -P)"
OUTPUT_DIR="$SCRIPT_PATH/build/debs"
# Define base dependencies
REQUIRED_DEPENDENCIES="python3 dpkg-dev tar wget build-essential debhelper git"

# The package is built from the committed state only. Refuse to run outside
# a git checkout and warn loudly if the working tree differs from HEAD.
if ! git -C "$SCRIPT_PATH" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    echo "Error: $SCRIPT_PATH is not a git checkout; build_debs.sh packages HEAD via git archive."
    exit 1
fi
if [[ -n "$(git -C "$SCRIPT_PATH" status --porcelain --untracked-files=no)" ]]; then
    echo "WARNING: uncommitted changes in the working tree are NOT included in the package:"
    git -C "$SCRIPT_PATH" status --short --untracked-files=no
    if [[ "${ALLOW_DIRTY:-}" != "1" ]]; then
        echo "Commit them first, or set ALLOW_DIRTY=1 to build HEAD anyway."
        exit 1
    fi
fi


while ! sudo -n true 2>/dev/null; do
    echo "This script requires sudo privileges."
    if ! sudo -v; then
        echo "Please provide your password to continue."
    fi
done

# Move to the script's directory
cd "$SCRIPT_PATH" || exit 1

# Install necessary dependencies
echo "Installing required dependencies..."

if ! sudo apt-get update; then
    echo "Error: Failed to update apt repossitory."
    exit 1
fi

if ! sudo apt-get install -y $REQUIRED_DEPENDENCIES; then
    echo "Error: Failed to install required dependencies."
    exit 1
fi

# Install build dependencies
echo "Installing build dependencies..."
if ! sudo apt-get build-dep -y .; then
    echo "Error: Failed to install build dependencies."
    exit 1
fi

# --- Get the current version from changelog ---
ONBOARD_VERSION=$(dpkg-parsechangelog -S Version)

# Extract upstream part (without the -revision) for the tarball
UPSTREAM_VERSION="${ONBOARD_VERSION%-*}"

if [[ -z "$ONBOARD_VERSION" ]]; then
    echo "Error: Could not determine Onboard version."
    exit 1
fi

echo "Clean as root via setup.py"

sudo python3 setup.py clean

echo "Building Onboard debs for version: $ONBOARD_VERSION"


# Build the Debian package
echo "Clean dpkg-buildpackage..."
if ! dpkg-buildpackage -T clean; then
    echo "Error: Failed to clean the Debian package."
    exit 1
fi

# Prepare build directory
BUILD_PATH=$(mktemp -d /tmp/onboard_deb_build_XXXXX)
echo "Create temporary build directory: $BUILD_PATH"
mkdir -p "$BUILD_PATH"
cd "$BUILD_PATH"

# Create the tarball from the committed state and unpack it
TARBALL_NAME="onboard_${UPSTREAM_VERSION}.orig.tar.gz"
COMMIT=$(git -C "$SCRIPT_PATH" rev-parse --short HEAD)
echo "Creating tarball $BUILD_PATH/$TARBALL_NAME from commit $COMMIT"
if ! git -C "$SCRIPT_PATH" archive --format=tar.gz \
        --prefix="onboard-${ONBOARD_VERSION}/" \
        -o "$BUILD_PATH/$TARBALL_NAME" HEAD; then
    echo "Error: git archive failed."
    rm -Rf "$BUILD_PATH"
    exit 1
fi
tar -xzf "$TARBALL_NAME"

cd "$BUILD_PATH/onboard-${ONBOARD_VERSION}"

# Build the Debian package
echo "Building Debian package..."
if ! dpkg-buildpackage -us -uc; then
    echo "Error: Failed to build the Debian package."
    echo "Delete $BUILD_PATH"
    rm -Rf "$BUILD_PATH"
    exit 1
fi

mkdir -p "$OUTPUT_DIR"
echo "Copy files to $OUTPUT_DIR"
cd "$BUILD_PATH"
for FILE in *; do
    if [ "$(basename "$FILE")" != "onboard-${ONBOARD_VERSION}" ]; then
        mv "$FILE" "$OUTPUT_DIR"
    fi
done
echo "Delete $BUILD_PATH"
rm -Rf "$BUILD_PATH"

# Move to the parent directory
cd "$OUTPUT_DIR" || exit 1

# Generate the metadata file Packages for the repository
echo "Generating metadata file Packages..."
printf "gnome-shell-extension-onboard optional misc\nonboard optional utils\nonboard-common optional utils\nonboard-data optional utils\n" > override
if ! dpkg-scanpackages . override > Packages; then
    echo "Error: Failed to generate Packages."
    exit 1
fi

# Final message
echo "Onboard $ONBOARD_VERSION Debian packages successfully built and saved in: $OUTPUT_DIR"
