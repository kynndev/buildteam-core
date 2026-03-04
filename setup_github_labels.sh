#!/usr/bin/env bash
# setup_github_labels.sh — One-time script to create GitHub labels for task management.
# Usage: bash setup_github_labels.sh [REPO]
# Example: bash setup_github_labels.sh DinhVanMy/snakeloader-desktop

set -euo pipefail

REPO="${1:-DinhVanMy/snakeloader-desktop}"

echo "Creating labels for repo: $REPO"

# Helper: create label, skip if already exists
create_label() {
    local name="$1" color="$2" desc="$3"
    if gh label create "$name" --color "$color" --description "$desc" -R "$REPO" 2>/dev/null; then
        echo "  ✓ Created: $name"
    else
        echo "  · Exists:  $name"
    fi
}

echo ""
echo "=== Status labels (mutually exclusive) ==="
create_label "status:draft"       "FBCA04" "Plan submitted, awaiting sign-off"
create_label "status:approved"    "0E8A16" "Signed off, ready to implement"
create_label "status:in-progress" "1D76DB" "Bot is actively coding"
create_label "status:review"      "D93F0B" "Code done, awaiting QA review"
create_label "status:blocked"     "B60205" "Blocked by dependency or issue"
create_label "status:human-test"  "8B5CF6" "Gate 3 approved, waiting milestone human test"

echo ""
echo "=== Sign-off labels (additive) ==="
create_label "sign-off:gemini"    "5319E7" "PM (Gemini) approved"
create_label "sign-off:gpt"      "006B75" "Reviewer (GPT) approved"

echo ""
echo "=== Type labels ==="
create_label "type:feature"       "A2EEEF" "New feature"
create_label "type:bugfix"        "D73A4A" "Bug fix"
create_label "type:refactor"      "FEF2C0" "Code refactor"
create_label "type:build-gate"    "E4E669" "Build gate checkpoint"
create_label "type:audit"         "FFA500" "Automated code audit finding"
create_label "type:human-test"    "7057FF" "Consolidated human test issue for milestone"
create_label "type:ship-checklist" "00CED1" "Ship/deploy readiness checklist"
create_label "type:metrics-review" "C5DEF5" "Post-ship metrics review"
create_label "security"           "E11D48" "Security vulnerability"

echo ""
echo "=== Bot assignment labels ==="
create_label "bot:claude"         "BFDADC" "Assigned to Claude"
create_label "bot:copilot"        "D4C5F9" "Assigned to Copilot"

echo ""
echo "=== Priority labels ==="
create_label "priority:high"      "B60205" "High priority"
create_label "priority:normal"    "FBCA04" "Normal priority"
create_label "priority:low"       "0E8A16" "Low priority"

echo ""
echo "=== Phase label ==="
create_label "phase"              "C5DEF5" "Phase tracking"

echo ""
echo "Done! Total: 22 labels created/verified."
echo "Verify: gh label list -R $REPO"
