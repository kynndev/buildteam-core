#!/usr/bin/env bash
#
# link_core.sh — Creates symlinks from a project's buildteam/ to buildteam-core/.
#
# Usage:
#   cd /path/to/project/tools/buildteam
#   /path/to/buildteam-core/link_core.sh
#
# Or:
#   ./link_core.sh /path/to/project/tools/buildteam
#

set -euo pipefail

CORE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET_DIR="${1:-$(pwd)}"

if [ ! -d "$TARGET_DIR" ]; then
    echo "ERROR: Target directory does not exist: $TARGET_DIR"
    exit 1
fi

if [ ! -f "$TARGET_DIR/project.conf" ]; then
    echo "ERROR: No project.conf found in $TARGET_DIR — is this a buildteam directory?"
    exit 1
fi

# Shared files to symlink
SHARED_FILES=(
    bot_commons.py
    project_config.py
    claude_bot.py
    gemini_bot.py
    gpt_bot.py
    copilot_bot.py
    copilot_cli.py
    gemini_cli.py
    gh_ops.py
    git_ops.py
    router.py
    puller_service.py
    bot_watcher.py
    observer.py
    bot.py
    requirements.txt
    start_team.sh
    restart_bot.sh
    setup_github_labels.sh
    setup_project.sh
    discovery_tree.py
    pyproject.toml
    quality_gate.py
)

echo "Linking $TARGET_DIR -> $CORE_DIR"
echo ""

created=0
skipped=0
backed_up=0

for file in "${SHARED_FILES[@]}"; do
    src="$CORE_DIR/$file"
    dst="$TARGET_DIR/$file"

    if [ ! -f "$src" ]; then
        echo "  SKIP (not in core): $file"
        ((skipped++))
        continue
    fi

    if [ -L "$dst" ]; then
        # Already a symlink — check if it points to the right place
        current_target=$(readlink "$dst")
        if [ "$current_target" = "$src" ]; then
            echo "  OK (already linked): $file"
            ((skipped++))
            continue
        fi
        # Wrong target — remove and re-link
        rm "$dst"
    elif [ -f "$dst" ]; then
        # Regular file exists — back up before replacing
        mv "$dst" "$dst.bak"
        echo "  BACKUP: $file -> $file.bak"
        ((backed_up++))
    fi

    ln -s "$src" "$dst"
    echo "  LINKED: $file -> core"
    ((created++))
done

# Symlink directories (tests/, templates/)
for dir_name in tests templates; do
    dir_src="$CORE_DIR/$dir_name"
    dir_dst="$TARGET_DIR/$dir_name"
    if [ -d "$dir_src" ]; then
        if [ -L "$dir_dst" ]; then
            current_target=$(readlink "$dir_dst")
            if [ "$current_target" = "$dir_src" ]; then
                echo "  OK (already linked): $dir_name/"
            else
                rm "$dir_dst"
                ln -s "$dir_src" "$dir_dst"
                echo "  LINKED: $dir_name/ -> core"
                ((created++))
            fi
        elif [ -d "$dir_dst" ]; then
            mv "$dir_dst" "$dir_dst.bak"
            ln -s "$dir_src" "$dir_dst"
            echo "  BACKUP: $dir_name/ -> $dir_name.bak/"
            echo "  LINKED: $dir_name/ -> core"
            ((backed_up++))
            ((created++))
        else
            ln -s "$dir_src" "$dir_dst"
            echo "  LINKED: $dir_name/ -> core"
            ((created++))
        fi
    fi
done

echo ""
echo "Done: $created linked, $skipped skipped, $backed_up backed up"
