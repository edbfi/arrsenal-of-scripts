#!/usr/bin/env bash
#
# -----------------------------------------------------------------------------
# server-backup-script.sh
#
# A minimalist, automated backup script that uses tar, gzip, and OpenSSL
# for encryption and compression. Optional Docker Compose stop/start management,
# with logs and backup retention.
#
# Usage:
#   ./server-backup-script.sh [options]
#     -h, --help        Show help message
#     -d, --dry-run     Perform a dry run (logging only; no backup/removals)
#     -p, --password    Prompt for encryption password at runtime
#
# Cron Example:
#   0 2 * * * /usr/local/bin/server-backup-script.sh
#
# To unpack a backup:
#   openssl enc -aes-256-cbc -pbkdf2 -md sha256 -d \
#     -in YYYY-MM-DD-HH-mm-ss_backup.tar.gz.enc \
#     -pass pass:"YOUR_BACKUP_PASSWORD" \
#   | tar -xzv -C /path/to/extraction/directory
#
# -----------------------------------------------------------------------------

set -o pipefail

# -----------------------------------------------------------------------------
# Configuration
# -----------------------------------------------------------------------------

# --- Backup Ownership --------------------------------------------------------
BACKUP_USER="backupuser"
BACKUP_GROUP="backupgroup"

# --- Paths -------------------------------------------------------------------
BACKUP_ROOT_DIR="/data/backups"
LOG_ROOT_DIR="/var/log/server-backup-script"

# --- Retention --------------------------------------------------------------
RETENTION_COUNT_BACKUPS=5
RETENTION_COUNT_LOGS=7

# --- Encryption & Compression -----------------------------------------------
BACKUP_PASSWORD=""          # Provide via --password if empty
BACKUP_COMPRESSION_LEVEL=3  # 1=fast/less, 9=slow/more for gzip
# NOTE: We will use `gzip -${BACKUP_COMPRESSION_LEVEL}` for compression,
#       and OpenSSL for encryption (AES-256-CBC).

# --- Docker Management Delays -----------------------------------------------
DOCKER_STOP_TIMEOUT=2
DOCKER_START_DELAY=30

# --- Docker Management Settings ---------------------------------------------
DOCKER_ENABLE_STOP_BEFORE_BACKUP=true
DOCKER_ENABLE_START_AFTER_BACKUP=false
DOCKER_SHUTDOWN_METHOD="stop"  # "stop" or "down"

# --- Log Filename -----------------------------------------------------------
LOG_FILENAME="backupScript"

# --- Backup Sources & Docker Compose Files -----------------------------------
BACKUP_DIRS=(
    "/etc/logrotate.d"
    "/path/to/user/config"
    "/path/to/ssh/config"
    "/path/to/scripts"
    "/path/to/docker/stacks"
    "/path/to/data/scripts"
    "/path/to/docker/appdata"
    "/etc/fail2ban"
    "/etc/ssh"
    "/var/lib/docker/volumes"
)

DOCKER_COMPOSE_FILES_STOP=(
    "/path/to/stacks/proxy/compose.yaml"
    "/path/to/stacks/tools/compose.yaml"
    "/path/to/stacks/indexer/compose.yaml"
    "/path/to/stacks/media/compose.yaml"
    "/path/to/stacks/utilities/compose.yaml"
    "/path/to/stacks/mediaserver/compose.yaml"
)

DOCKER_COMPOSE_FILES_START=(
    "/path/to/stacks/proxy/compose.yaml"
    "/path/to/stacks/tools/compose.yaml"
    "/path/to/stacks/indexer/compose.yaml"
    "/path/to/stacks/media/compose.yaml"
    "/path/to/stacks/utilities/compose.yaml"
    "/path/to/stacks/mediaserver/compose.yaml"
)


# -----------------------------------------------------------------------------
# Functions
# -----------------------------------------------------------------------------

print_usage() {
    cat <<EOF
Usage: $(basename "$0") [options]

Options:
  -h, --help       Show help message
  -d, --dry-run    Perform a dry run (logging only; no backups or removals)
  -p, --password   Prompt for encryption password at runtime
EOF
}

log() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"
}

error_exit() {
    log "ERROR: $*"
    exit 1
}

# Stop if a path can't be right, such as the /path/to/... examples.
check_paths() {
    [[ "$BACKUP_ROOT_DIR" == /* ]] || error_exit "BACKUP_ROOT_DIR must be an absolute path."
    local paths=("${BACKUP_DIRS[@]}") path
    [ "$DOCKER_ENABLE_STOP_BEFORE_BACKUP" = true ] && paths+=("${DOCKER_COMPOSE_FILES_STOP[@]}")
    [ "$DOCKER_ENABLE_START_AFTER_BACKUP" = true ] && paths+=("${DOCKER_COMPOSE_FILES_START[@]}")
    for path in "${paths[@]}"; do
        case "$path" in
            /path/to/*) error_exit "'$path' is an example. Edit the configuration at the top of $0 first." ;;
        esac
    done
}

verify_user_group() {
    id -u "$BACKUP_USER" >/dev/null 2>&1 || error_exit "User '$BACKUP_USER' not found"
    getent group "$BACKUP_GROUP" >/dev/null 2>&1 || error_exit "Group '$BACKUP_GROUP' not found"
}

check_dependencies() {
    # Updated dependencies to remove '7z' and add 'tar', 'openssl', 'gzip'
    local deps=("tar" "gzip" "openssl" "sort" "cut" "xargs" "find" "mkdir" "tee" "rm" "date" "tail" "mv")
    for dep in "${deps[@]}"; do
        command -v "$dep" &>/dev/null || error_exit "Missing dependency: $dep"
    done

    if [ "$DOCKER_ENABLE_STOP_BEFORE_BACKUP" = true ] || [ "$DOCKER_ENABLE_START_AFTER_BACKUP" = true ]; then
        command -v docker &>/dev/null || error_exit "Docker not found (disable Docker steps or install Docker)."
    fi
}

check_root() {
    [ "$EUID" -eq 0 ] || error_exit "Please run as root."
}

already_running_check() {
    if pidof -x "$(basename "$0")" -o %PPID &>/dev/null; then
        error_exit "Script is already running."
    fi
}

rotate_logs() {
    if ! [[ "$RETENTION_COUNT_LOGS" =~ ^(0|[1-9][0-9]{0,8})$ ]]; then
        log "Warning: RETENTION_COUNT_LOGS must be a number of at most 9 digits; keeping all logs."
        return 0
    fi

    # Paths end in a NUL character, so they can contain spaces and newlines
    find "$LOG_ROOT_DIR" -type f -name "*-backupScript.log" -printf '%T@ %p\0' \
        | sort -znr \
        | tail -zn "+$((RETENTION_COUNT_LOGS + 1))" \
        | cut -zd ' ' -f 2- \
        | if $DRY_RUN; then xargs -0r printf 'Would delete old log: %s\n'; else xargs -0r rm --; fi
}

# Delete the oldest backups so that RETENTION_COUNT_BACKUPS remain, counting the
# new one. Only matches the names this script gives its backups, which sort by date.
rotate_backups() {
    if ! [[ "$RETENTION_COUNT_BACKUPS" =~ ^[1-9][0-9]*$ ]]; then
        log "Warning: RETENTION_COUNT_BACKUPS must be 1 or more; keeping all backups."
        return 0
    fi

    # The trailing slash makes find follow BACKUP_ROOT_DIR if it is a symlink.
    find "$BACKUP_ROOT_DIR/" -maxdepth 1 -type f -regextype posix-extended \
        -regex '.*/[0-9]{4}(-[0-9]{2}){5}_backup\.tar\.gz\.enc' \
        ! -name "$(basename "$FINAL_FILE")" -printf '%f\n' \
        | LC_ALL=C sort -r \
        | tail -n "+$RETENTION_COUNT_BACKUPS" \
        | while IFS= read -r name; do
            if $DRY_RUN; then
                log "Would delete old backup: $name"
            else
                log "Deleting old backup: $name"
                rm -f -- "$BACKUP_ROOT_DIR/$name" || log "Warning: could not delete $name"
            fi
        done
}

stop_docker_services() {
    log "Stopping Docker services..."
    for file in "${DOCKER_COMPOSE_FILES_STOP[@]}"; do
        if [ -f "$file" ]; then
            log "Shutting down using '$DOCKER_SHUTDOWN_METHOD': $file"
            if   [ "$DOCKER_SHUTDOWN_METHOD" = "stop" ]; then
                docker compose -f "$file" stop || log "Warning: stop failed on $file"
            elif [ "$DOCKER_SHUTDOWN_METHOD" = "down" ]; then
                docker compose -f "$file" down || log "Warning: down failed on $file"
            else
                log "Unknown DOCKER_SHUTDOWN_METHOD: $DOCKER_SHUTDOWN_METHOD"
            fi
            sleep "$DOCKER_STOP_TIMEOUT"
        else
            log "Warning: $file not found; skipping."
        fi
    done

    if [ "$DOCKER_SHUTDOWN_METHOD" = "stop" ]; then
        log "Ensuring all containers are stopped..."
        [ -n "$(docker ps -q)" ] && docker stop $(docker ps -q) || log "No running containers."
    fi
}

start_docker_services() {
    log "Starting Docker services..."
    for file in "${DOCKER_COMPOSE_FILES_START[@]}"; do
        if [ -f "$file" ]; then
            log "Starting services from $file"
            docker compose -f "$file" up -d
            sleep "$DOCKER_START_DELAY"
        else
            log "Warning: $file not found; skipping."
        fi
    done
}

create_backup() {
    [ -z "$BACKUP_PASSWORD" ] && error_exit "No backup password set."
    cd / || error_exit "Failed to change to root directory"

    # Debug line: show which directories will be backed up
    log "DEBUG: BACKUP_DIRS expanded to: ${BACKUP_DIRS[*]}"

    local max_retries=3
    local retry_count=0
    local success=false

    while [ $retry_count -lt $max_retries ] && [ "$success" = false ]; do
        log "Backup attempt $((retry_count + 1))/$max_retries"

        # Create a tar archive, pipe through gzip, then encrypt with OpenSSL
        # The final output is a single encrypted file with ".tar.gz.enc"
        tar -cf - "${BACKUP_DIRS[@]}" \
            | gzip -"$BACKUP_COMPRESSION_LEVEL" \
            | openssl enc -aes-256-cbc -md sha256 -pass pass:"$BACKUP_PASSWORD" -pbkdf2 \
                -out "$BACKUP_FILE"
        local codes=("${PIPESTATUS[@]}")

        # tar returns 1 if a file changed while it was read, and 2 if it failed
        if [ "${codes[0]}" -le 1 ] && [ "${codes[1]}" -eq 0 ] && [ "${codes[2]}" -eq 0 ]; then
            if [ "${codes[0]}" -eq 0 ]; then
                log "Backup completed successfully."
            else
                log "Backup completed with warnings: files changed while they were read."
                BACKUP_HAD_WARNINGS=true
            fi
            success=true
        else
            log "tar/gzip/openssl returned codes: ${codes[*]}"
            retry_count=$((retry_count + 1))
            [ $retry_count -lt $max_retries ] && log "Retrying in 30s..." && sleep 30
        fi
    done

    [ "$success" = true ] || return 1
    return 0
}

verify_backup() {
    log "Verifying backup integrity..."

    # Decrypt the file, decompress, and test the tar archive
    if openssl enc -aes-256-cbc -md sha256 -d -pass pass:"$BACKUP_PASSWORD" -pbkdf2 -in "$BACKUP_FILE" \
        | gzip -d \
        | tar -tf - >/dev/null
    then
        log " Backup verification successful - archive integrity confirmed"
        return 0
    else
        log " Backup verification failed - archive may be corrupted"
        return 1
    fi
}

set_permissions() {
    chown "${BACKUP_USER}:${BACKUP_GROUP}" "$BACKUP_FILE" || error_exit "Chown failed on backup file"
    chmod 600 "$BACKUP_FILE" || error_exit "Chmod failed on backup file"
    chown "${BACKUP_USER}:${BACKUP_GROUP}" "$BACKUP_ROOT_DIR" || error_exit "Chown failed on backup directory"
}


# -----------------------------------------------------------------------------
# Main
# -----------------------------------------------------------------------------

DRY_RUN=false
PROMPT_PASSWORD=false
BACKUP_HAD_WARNINGS=false

while [[ $# -gt 0 ]]; do
    case $1 in
        -h|--help)
            print_usage
            exit 0
            ;;
        -d|--dry-run)
            DRY_RUN=true
            ;;
        -p|--password)
            PROMPT_PASSWORD=true
            ;;
        *)
            print_usage
            exit 1
            ;;
    esac
    shift
done

check_paths
check_root
check_dependencies
verify_user_group
already_running_check

if [ "$PROMPT_PASSWORD" = true ] && [ -z "$BACKUP_PASSWORD" ]; then
    read -s -p "Enter backup password: " BACKUP_PASSWORD
    echo
fi

mkdir -p "$LOG_ROOT_DIR"

# Build the full log file name using LOG_FILENAME plus date/time prefix.
LOG_FILE="$LOG_ROOT_DIR/$(date '+%Y-%m-%d_%H-%M-%S')-${LOG_FILENAME}.log"

exec > >(tee -a "$LOG_FILE") 2>&1

$DRY_RUN && log "DRY RUN: No backup or removal actions will be performed."

rotate_logs

log "Starting backup @ $(date '+%Y-%m-%d %H:%M:%S')"
mkdir -p "$BACKUP_ROOT_DIR" || error_exit "Failed to create $BACKUP_ROOT_DIR"

# Extension updated from .7z to .tar.gz.enc
FINAL_FILE="$BACKUP_ROOT_DIR/$(date '+%Y-%m-%d-%H-%M-%S')_backup.tar.gz.enc"
# Renamed once verified, so an unfinished backup never counts as one to keep.
BACKUP_FILE="$FINAL_FILE.partial"
for existing in "${FINAL_FILE%.tar.gz.enc}"*; do
    [ ! -e "$existing" ] || error_exit "A backup with this date and time already exists: $existing"
done

log "Stopping services (if enabled)..."
if ! $DRY_RUN && [ "$DOCKER_ENABLE_STOP_BEFORE_BACKUP" = true ]; then
    stop_docker_services
fi

log "Creating backup..."
if ! $DRY_RUN; then
    if ! create_backup; then
        log "Backup failed."
        if [ "$DOCKER_ENABLE_START_AFTER_BACKUP" = true ]; then
            log "Attempting to start services..."
            start_docker_services
        fi
        exit 1
    fi
fi

if ! $DRY_RUN; then
    if ! verify_backup; then
        log "Backup verification failed."
        [ "$DOCKER_ENABLE_START_AFTER_BACKUP" = true ] && start_docker_services
        exit 1
    fi

    log "Setting permissions..."
    set_permissions
    # Give it a name that rotate_backups never matches, as files may be missing or damaged.
    [ "$BACKUP_HAD_WARNINGS" = true ] && FINAL_FILE="${FINAL_FILE%.tar.gz.enc}_warnings.tar.gz.enc"
    if ! mv -- "$BACKUP_FILE" "$FINAL_FILE"; then
        log "Failed to rename $BACKUP_FILE"
        [ "$DOCKER_ENABLE_START_AFTER_BACKUP" = true ] && start_docker_services
        exit 1
    fi
fi

if [ "$BACKUP_HAD_WARNINGS" = true ]; then
    log "Keeping all old backups: files changed during the backup, so the new one may have damaged copies of them."
else
    log "Cleaning old backups..."
    rotate_backups || log "Warning: cleaning old backups failed."
fi

log "Starting services (if enabled)..."
if ! $DRY_RUN && [ "$DOCKER_ENABLE_START_AFTER_BACKUP" = true ]; then
    start_docker_services
fi

log "Backup completed @ $(date '+%Y-%m-%d %H:%M:%S')."
if ! $DRY_RUN; then log "Backup file: $FINAL_FILE"; fi
exit 0
