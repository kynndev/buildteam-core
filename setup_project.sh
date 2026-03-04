#!/usr/bin/env bash
#
# setup_project.sh — Interactive setup for AI Bot Team on a new project.
#
# Usage:
#   cd /path/to/your-project/tools/buildteam
#   ./setup_project.sh
#
# This script:
#   1. Asks for project identity and bot credentials
#   2. Generates project.conf and .env
#   3. Creates memory/ directory structure
#   4. Generates rules.md and other docs from templates
#   5. Optionally creates a macOS LaunchAgent plist
#

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TEMPLATE_DIR="$SCRIPT_DIR/templates"
# Project root is 2 levels up from tools/buildteam/
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

echo "============================================"
echo "  AI Bot Team — Project Setup Wizard"
echo "============================================"
echo ""
echo "Project root detected: $PROJECT_ROOT"
echo ""

# --- Helper ---
ask() {
    local prompt="$1"
    local default="$2"
    local var_name="$3"
    if [ -n "$default" ]; then
        read -rp "$prompt [$default]: " value
        value="${value:-$default}"
    else
        read -rp "$prompt: " value
    fi
    eval "$var_name=\"$value\""
}

# =============================================
# 1. Project Identity
# =============================================
echo "--- Project Identity ---"
ask "Project name (e.g. SSvid App)" "" PROJECT_NAME
ask "Project slug (e.g. ssvid)" "" PROJECT_SLUG
ask "Website (e.g. ssvid.net)" "" PROJECT_WEBSITE
ask "Tagline (e.g. app tải video số 1 thế giới)" "" PROJECT_TAGLINE
ask "Description" "$PROJECT_NAME" PROJECT_DESCRIPTION
ask "Product philosophy" "Go big or go home" PRODUCT_PHILOSOPHY
echo ""

# =============================================
# 2. Founder Info
# =============================================
echo "--- Founder Info ---"
ask "Founder username" "kynndev" FOUNDER_NAME
ask "Founder display name (e.g. Anh Minh)" "Boss" FOUNDER_DISPLAY_NAME
echo ""

# =============================================
# 3. Bot Usernames
# =============================================
echo "--- Bot Usernames (Telegram) ---"
ask "Claude bot username (e.g. @ClaudeMyBot)" "" CLAUDE_USERNAME
ask "Gemini bot username (e.g. @GeminiMyBot)" "" GEMINI_USERNAME
ask "GPT bot username (e.g. @GptMyBot)" "" GPT_USERNAME
echo ""

# =============================================
# 4. Secrets
# =============================================
echo "--- Bot Tokens (from @BotFather) ---"
ask "Claude bot token" "" CLAUDE_BOT_TOKEN
ask "Gemini bot token" "" GEMINI_BOT_TOKEN
ask "GPT bot token (leave empty to skip)" "" GPT_BOT_TOKEN
echo ""

echo "--- Telegram IDs ---"
ask "Telegram Group ID" "0" TELEGRAM_GROUP_ID
ask "Telegram User ID (Founder)" "0" TELEGRAM_USER_ID
echo ""

echo "--- API Keys ---"
ask "Gemini API key" "" GEMINI_API_KEY
echo ""

# =============================================
# 5. Generate project.conf
# =============================================
echo "Generating project.conf..."
cat > "$SCRIPT_DIR/project.conf" <<CONF
[project]
name = $PROJECT_NAME
slug = $PROJECT_SLUG
website = $PROJECT_WEBSITE
tagline = $PROJECT_TAGLINE
description = $PROJECT_DESCRIPTION
product_philosophy = $PRODUCT_PHILOSOPHY

[founder]
name = $FOUNDER_NAME
display_name = $FOUNDER_DISPLAY_NAME

[bots]
claude_username = $CLAUDE_USERNAME
gemini_username = $GEMINI_USERNAME
gpt_username = $GPT_USERNAME

[infrastructure]
database_url =
CONF
echo "  -> project.conf created"

# =============================================
# 6. Generate .env
# =============================================
echo "Generating .env..."
cat > "$SCRIPT_DIR/.env" <<ENV
PROJECT_DIR="$PROJECT_ROOT"
TELEGRAM_GROUP_ID=$TELEGRAM_GROUP_ID
TELEGRAM_USER_ID=$TELEGRAM_USER_ID
CLAUDE_BOT_TOKEN="$CLAUDE_BOT_TOKEN"
GEMINI_BOT_TOKEN="$GEMINI_BOT_TOKEN"
GPT_BOT_TOKEN="$GPT_BOT_TOKEN"
ENV
echo "  -> .env created"

# =============================================
# 7. Create memory/ directory structure
# =============================================
echo "Creating memory/ directories..."
mkdir -p "$PROJECT_ROOT/memory/claude"
mkdir -p "$PROJECT_ROOT/memory/gemini"
echo "  -> memory/claude/ and memory/gemini/ created"

# =============================================
# 8. Save Gemini API key
# =============================================
if [ -n "$GEMINI_API_KEY" ]; then
    echo "GEMINI_API_KEY=$GEMINI_API_KEY" >> "$BRIDGE_DIR/.env"
    echo "  -> GEMINI_API_KEY added to .env"
fi

# =============================================
# 9. Generate files from templates
# =============================================
replace_placeholders() {
    local input="$1"
    local output="$2"
    sed \
        -e "s|{{PROJECT_NAME}}|$PROJECT_NAME|g" \
        -e "s|{{PROJECT_SLUG}}|$PROJECT_SLUG|g" \
        -e "s|{{PROJECT_WEBSITE}}|$PROJECT_WEBSITE|g" \
        -e "s|{{PROJECT_TAGLINE}}|$PROJECT_TAGLINE|g" \
        -e "s|{{PROJECT_DESCRIPTION}}|$PROJECT_DESCRIPTION|g" \
        -e "s|{{PRODUCT_PHILOSOPHY}}|$PRODUCT_PHILOSOPHY|g" \
        -e "s|{{FOUNDER_NAME}}|$FOUNDER_NAME|g" \
        -e "s|{{FOUNDER_DISPLAY_NAME}}|$FOUNDER_DISPLAY_NAME|g" \
        -e "s|{{CLAUDE_USERNAME}}|$CLAUDE_USERNAME|g" \
        -e "s|{{GEMINI_USERNAME}}|$GEMINI_USERNAME|g" \
        -e "s|{{GPT_USERNAME}}|$GPT_USERNAME|g" \
        "$input" > "$output"
}

echo "Generating rules and docs from templates..."

if [ -f "$TEMPLATE_DIR/claude_rules.md.template" ]; then
    replace_placeholders "$TEMPLATE_DIR/claude_rules.md.template" "$PROJECT_ROOT/memory/claude/rules.md"
    echo "  -> memory/claude/rules.md"
fi

# Tiered rules: core (per-request) + process (on-demand)
if [ -f "$TEMPLATE_DIR/claude_rules_core.md.template" ]; then
    replace_placeholders "$TEMPLATE_DIR/claude_rules_core.md.template" "$PROJECT_ROOT/memory/claude/rules_core.md"
    echo "  -> memory/claude/rules_core.md"
fi
if [ -f "$TEMPLATE_DIR/claude_rules_process.md.template" ]; then
    replace_placeholders "$TEMPLATE_DIR/claude_rules_process.md.template" "$PROJECT_ROOT/memory/claude/rules_process.md"
    echo "  -> memory/claude/rules_process.md"
fi

if [ -f "$TEMPLATE_DIR/gemini_rules.md.template" ]; then
    replace_placeholders "$TEMPLATE_DIR/gemini_rules.md.template" "$PROJECT_ROOT/memory/gemini/rules.md"
    echo "  -> memory/gemini/rules.md"
fi

if [ -f "$TEMPLATE_DIR/gemini_rules_core.md.template" ]; then
    replace_placeholders "$TEMPLATE_DIR/gemini_rules_core.md.template" "$PROJECT_ROOT/memory/gemini/rules_core.md"
    echo "  -> memory/gemini/rules_core.md"
fi
if [ -f "$TEMPLATE_DIR/gemini_rules_process.md.template" ]; then
    replace_placeholders "$TEMPLATE_DIR/gemini_rules_process.md.template" "$PROJECT_ROOT/memory/gemini/rules_process.md"
    echo "  -> memory/gemini/rules_process.md"
fi

if [ -f "$TEMPLATE_DIR/store_guidelines.md.template" ]; then
    replace_placeholders "$TEMPLATE_DIR/store_guidelines.md.template" "$PROJECT_ROOT/memory/store_guidelines.md"
    echo "  -> memory/store_guidelines.md"
fi

if [ -f "$TEMPLATE_DIR/current_phase.md.template" ]; then
    replace_placeholders "$TEMPLATE_DIR/current_phase.md.template" "$PROJECT_ROOT/memory/current_phase.md"
    echo "  -> memory/current_phase.md"
fi

if [ -f "$TEMPLATE_DIR/master_roadmap.md.template" ]; then
    replace_placeholders "$TEMPLATE_DIR/master_roadmap.md.template" "$PROJECT_ROOT/memory/master_roadmap.md"
    echo "  -> memory/master_roadmap.md"
fi

# Create empty system_knowledge.md for Gemini and Claude
if [ ! -f "$PROJECT_ROOT/memory/gemini/system_knowledge.md" ]; then
    echo "# System Knowledge — $PROJECT_NAME" > "$PROJECT_ROOT/memory/gemini/system_knowledge.md"
    echo "  -> memory/gemini/system_knowledge.md"
fi

if [ ! -f "$PROJECT_ROOT/memory/claude/system_knowledge.md" ]; then
    echo "# System Knowledge — $PROJECT_NAME" > "$PROJECT_ROOT/memory/claude/system_knowledge.md"
    echo "  -> memory/claude/system_knowledge.md"
fi

# =============================================
# 10. Optional: macOS LaunchAgent
# =============================================
read -rp "Create macOS LaunchAgent plist? (y/N): " CREATE_PLIST
if [[ "$CREATE_PLIST" =~ ^[Yy]$ ]]; then
    PLIST_LABEL="com.${PROJECT_SLUG}.teambots"
    PLIST_FILE="$SCRIPT_DIR/${PLIST_LABEL}.plist"

    cat > "$PLIST_FILE" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>$PLIST_LABEL</string>
    <key>ProgramArguments</key>
    <array>
        <string>/bin/bash</string>
        <string>$SCRIPT_DIR/start_team.sh</string>
    </array>
    <key>WorkingDirectory</key>
    <string>$SCRIPT_DIR</string>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <false/>
    <key>StandardOutPath</key>
    <string>$SCRIPT_DIR/launchd_stdout.log</string>
    <key>StandardErrorPath</key>
    <string>$SCRIPT_DIR/launchd_stderr.log</string>
</dict>
</plist>
PLIST

    echo "  -> $PLIST_FILE created"
    echo ""
    echo "To install the LaunchAgent:"
    echo "  cp $PLIST_FILE ~/Library/LaunchAgents/"
    echo "  launchctl load ~/Library/LaunchAgents/$PLIST_LABEL.plist"
fi

echo ""
echo "============================================"
echo "  Setup Complete!"
echo "============================================"
echo ""
echo "Project: $PROJECT_NAME"
echo "Directory: $PROJECT_ROOT"
echo ""
echo "Next steps:"
echo "  1. (Optional) Customize memory/claude/rules.md and memory/gemini/rules.md"
echo "  2. Start the bot team:"
echo "     cd $SCRIPT_DIR && ./start_team.sh"
echo ""
