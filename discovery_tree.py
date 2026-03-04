"""Discovery Tree — Collaborative thinking system for product discovery.

A tree-structured model where AI analyzes + proposes, Human decides.
Supports multi-level views, ad-hoc insert, multi-layer planning,
impact analysis, traceability, and GitHub sync.
"""

import logging
import os
import uuid
from datetime import datetime, timezone

from bot_commons import _atomic_write_json, _safe_read_json
from project_config import STATE_DIR

logger = logging.getLogger(__name__)

# --- Constants ---

TREE_FILE = os.path.join(STATE_DIR, "discovery_tree.json")

LAYER_ORDER = ["idea", "strategy", "architecture", "feature", "spec"]

LAYER_CRITERIA = {
    "idea": ["analysis"],
    "strategy": ["analysis", "decision"],
    "architecture": ["analysis", "decision", "decision_options"],
    "feature": ["analysis", "decision"],
    "spec": ["analysis", "decision"],
}

STATUS_ICONS = {
    "exploring": "🔍", "decided": "✅", "pruned": "✂️",
    "promoted": "🚀", "building": "🔨", "shipped": "📦",
}


# --- Helpers ---

def _gen_id():
    return uuid.uuid4().hex[:12]


def _now():
    return datetime.now(timezone.utc).isoformat()


def _status_icon(status):
    return STATUS_ICONS.get(status, "❓")


def _infer_layer(depth):
    """Infer layer from depth. Deeper = more specific."""
    if depth < len(LAYER_ORDER):
        return LAYER_ORDER[depth]
    return "spec"


def _recalculate_depth(tree, node_id, depth=None):
    """Recalculate depth for a node and all descendants."""
    node = tree["nodes"][node_id]
    if depth is None:
        parent = tree["nodes"].get(node["parent_id"])
        depth = (parent["depth"] + 1) if parent else 0
    node["depth"] = depth
    node["layer"] = _infer_layer(depth)
    for cid in node["children_ids"]:
        _recalculate_depth(tree, cid, depth + 1)


def _count_descendants(tree, node_id):
    """Count descendants by status."""
    counts = {s: 0 for s in STATUS_ICONS}
    def _walk(nid):
        for cid in tree["nodes"][nid]["children_ids"]:
            st = tree["nodes"][cid]["status"]
            counts[st] = counts.get(st, 0) + 1
            _walk(cid)
    _walk(node_id)
    return counts


def _get_node_path(tree, node_id):
    """Get path from root to node as list of content strings."""
    path = []
    nid = node_id
    while nid:
        node = tree["nodes"].get(nid)
        if not node:
            break
        path.append(node["content"])
        nid = node["parent_id"]
    path.reverse()
    return path


# --- Data Model ---

def _make_node(content, node_type="idea", parent_id=None, depth=0):
    """Create a new tree node."""
    return {
        "id": _gen_id(),
        "content": content,
        "type": node_type,
        "status": "exploring",
        "parent_id": parent_id,
        "children_ids": [],
        # Analysis & Decision
        "analysis": "",
        "decision": "",
        "decision_options": [],
        # Multi-layer planning
        "depth": depth,
        "layer": _infer_layer(depth),
        # Impact links
        "impact_links": [],
        # Traceability
        "milestone_number": None,
        "task_numbers": [],
        "build_status": None,
        # GitHub integration
        "discussion_url": None,
        "github_synced": False,
        # Metadata
        "spawn_from": None,
        "prune_reason": None,
        "priority": "medium",
        "context_notes": [],
        "created_at": _now(),
        "updated_at": _now(),
    }


# --- Core Operations ---

def create_tree(product_name, product_slug=None):
    """Create a new Discovery Tree for a product."""
    if not product_slug:
        product_slug = product_name.lower().replace(" ", "-")
    root = _make_node(product_name, "idea", depth=0)
    root_id = root["id"]
    return {
        "product_name": product_name,
        "product_slug": product_slug,
        "root_id": root_id,
        "nodes": {root_id: root},
        "active_focus": None,
        "cross_references": [],
        "created_at": _now(),
        "updated_at": _now(),
    }


def add_node(tree, content, node_type, parent_id):
    """Add a child node under parent_id. Returns node_id."""
    parent = tree["nodes"].get(parent_id)
    if not parent:
        raise ValueError(f"Parent node {parent_id} not found")
    node = _make_node(content, node_type, parent_id, parent["depth"] + 1)
    node_id = node["id"]
    tree["nodes"][node_id] = node
    parent["children_ids"].append(node_id)
    tree["updated_at"] = _now()
    return node_id


def branch(tree, parent_id, children):
    """Create multiple child branches. children = [{"content":..,"type":..}].
    Returns list of created node IDs."""
    ids = []
    for child in children:
        nid = add_node(
            tree,
            child["content"],
            child.get("type", "idea"),
            parent_id,
        )
        ids.append(nid)
    return ids


def deepen(tree, node_id, analysis):
    """Add research/analysis findings to a node."""
    node = tree["nodes"][node_id]
    node["analysis"] = analysis
    node["updated_at"] = _now()
    tree["updated_at"] = _now()


def decide(tree, node_id, decision, options=None):
    """Record a decision with rationale and compared options."""
    node = tree["nodes"][node_id]
    node["decision"] = decision
    if options:
        node["decision_options"] = options
    node["status"] = "decided"
    node["updated_at"] = _now()
    tree["updated_at"] = _now()


def prune(tree, node_id, reason):
    """Prune a branch — mark as out-of-scope."""
    node = tree["nodes"][node_id]
    node["status"] = "pruned"
    node["prune_reason"] = reason
    node["updated_at"] = _now()
    tree["updated_at"] = _now()


def promote(tree, node_id):
    """Promote a node to build pipeline. Validates first.
    Returns (success, missing_or_info)."""
    ready, missing = validate_promote_ready(tree, node_id)
    if not ready:
        return False, missing
    node = tree["nodes"][node_id]
    node["status"] = "promoted"
    node["updated_at"] = _now()
    tree["updated_at"] = _now()
    return True, "promoted"


def spawn(tree, from_node_id, content, insight=""):
    """Spawn a new idea discovered during research on another node.
    Returns new node_id."""
    parent_id = tree["nodes"][from_node_id]["parent_id"] or tree["root_id"]
    node_id = add_node(tree, content, "idea", parent_id)
    tree["nodes"][node_id]["spawn_from"] = from_node_id
    if insight:
        tree["nodes"][node_id]["context_notes"].append(f"Spawned: {insight}")
    return node_id


def revisit(tree, node_id, reason):
    """Reopen a decided/promoted node for re-exploration."""
    node = tree["nodes"][node_id]
    node["status"] = "exploring"
    node["context_notes"].append(f"Revisited: {reason}")
    node["updated_at"] = _now()
    tree["updated_at"] = _now()


# --- Insert (Req #2) ---

def insert_idea(tree, content, context=""):
    """Insert an ad-hoc idea. Returns node_id (placed under root by default)."""
    node_id = add_node(tree, content, "idea", tree["root_id"])
    if context:
        tree["nodes"][node_id]["context_notes"].append(context)
    return node_id


def suggest_position(tree, node_id):
    """Analyze tree and suggest where a node belongs.
    Returns list of suggestions: [{"parent_id":..,"parent_content":..,"reason":..}]"""
    node = tree["nodes"][node_id]
    suggestions = []
    # Simple keyword overlap matching
    node_words = set(node["content"].lower().split()) - {"the", "a", "an", "and", "or", "for", "to", "of", "in", "is"}
    for nid, n in tree["nodes"].items():
        if nid == node_id or n["status"] == "pruned":
            continue
        n_words = set(n["content"].lower().split()) - {"the", "a", "an", "and", "or", "for", "to", "of", "in", "is"}
        overlap = node_words & n_words
        if overlap:
            suggestions.append({
                "parent_id": nid,
                "parent_content": n["content"],
                "reason": f"Shared keywords: {', '.join(sorted(overlap))}",
            })
    return suggestions


def move_node(tree, node_id, new_parent_id):
    """Move a node to a different parent."""
    node = tree["nodes"][node_id]
    if node_id == tree["root_id"]:
        raise ValueError("Cannot move root node")
    if new_parent_id == node_id:
        raise ValueError("Cannot move node to itself")
    old_parent_id = node["parent_id"]
    # Remove from old parent
    if old_parent_id and old_parent_id in tree["nodes"]:
        children = tree["nodes"][old_parent_id]["children_ids"]
        if node_id in children:
            children.remove(node_id)
    # Add to new parent
    node["parent_id"] = new_parent_id
    tree["nodes"][new_parent_id]["children_ids"].append(node_id)
    _recalculate_depth(tree, node_id)
    node["updated_at"] = _now()
    tree["updated_at"] = _now()


# --- Impact Analysis (Req #4) ---

def add_impact_link(tree, from_node, to_node, impact_description):
    """Link two nodes that affect each other (bidirectional)."""
    tree["nodes"][from_node]["impact_links"].append({
        "node_id": to_node,
        "impact": impact_description,
    })
    tree["nodes"][to_node]["impact_links"].append({
        "node_id": from_node,
        "impact": f"Affected by: {impact_description}",
    })
    tree["updated_at"] = _now()


def get_impact_summary(tree, node_id):
    """Get all nodes impacted by this node (direct + indirect via traversal)."""
    visited = set()
    impacts = []

    def _traverse(nid):
        if nid in visited:
            return
        visited.add(nid)
        for link in tree["nodes"][nid].get("impact_links", []):
            target = link["node_id"]
            if target in visited or target not in tree["nodes"]:
                continue
            impacts.append({
                "node_id": target,
                "node_content": tree["nodes"][target]["content"],
                "impact": link["impact"],
            })
            _traverse(target)

    _traverse(node_id)
    return impacts


# --- Multi-layer Promote Validation (Req #3) ---

def validate_promote_ready(tree, node_id):
    """Validate if a node is ready to promote to build.
    Returns (is_ready, missing_criteria)."""
    node = tree["nodes"][node_id]
    missing = []

    if node["status"] != "decided":
        missing.append("not_decided")

    # Check layer-specific criteria
    layer = node.get("layer", "feature")
    for criterion in LAYER_CRITERIA.get(layer, []):
        if not node.get(criterion):
            missing.append(f"no_{criterion}")

    # Nodes with exploring children should break down further first
    exploring_children = [
        c for c in node["children_ids"]
        if tree["nodes"][c]["status"] == "exploring"
    ]
    if exploring_children:
        missing.append("has_unexplored_children")

    # Check impact links — all linked nodes should be resolved
    unresolved = [
        link for link in node.get("impact_links", [])
        if link["node_id"] in tree["nodes"]
        and tree["nodes"][link["node_id"]]["status"] == "exploring"
    ]
    if unresolved:
        missing.append("unresolved_impact_dependencies")

    return (len(missing) == 0, missing)


# --- Views (Req #1 + #5) ---

def get_tree_overview(tree):
    """Bird's-eye view — only depth 0-2, with stats per branch."""
    lines = [f"# {tree['product_name']} — Overview\n"]

    def _render(node_id, depth=0, max_depth=2):
        if depth > max_depth:
            return
        node = tree["nodes"][node_id]
        indent = "  " * depth
        icon = _status_icon(node["status"])
        stats = _count_descendants(tree, node_id)
        stat_parts = []
        if stats.get("decided"): stat_parts.append(f"{stats['decided']}✅")
        if stats.get("exploring"): stat_parts.append(f"{stats['exploring']}🔍")
        if stats.get("promoted"): stat_parts.append(f"{stats['promoted']}🚀")
        if stats.get("building"): stat_parts.append(f"{stats['building']}🔨")
        if stats.get("shipped"): stat_parts.append(f"{stats['shipped']}📦")
        stat_str = f" [{' '.join(stat_parts)}]" if stat_parts else ""
        focus = " ← FOCUS" if tree.get("active_focus") == node_id else ""
        lines.append(f"{indent}- {icon} {node['content']}{stat_str}{focus}")
        for cid in node["children_ids"]:
            _render(cid, depth + 1, max_depth)

    _render(tree["root_id"])
    return "\n".join(lines)


def get_branch_detail(tree, node_id):
    """Focused view — full depth of a specific branch with build status."""
    lines = [f"# Branch: {tree['nodes'][node_id]['content']}\n"]

    def _render(nid, depth=0):
        node = tree["nodes"][nid]
        indent = "  " * depth
        icon = _status_icon(node["status"])
        # Build traceability
        build_info = ""
        if node.get("milestone_number"):
            build_info += f" → Milestone #{node['milestone_number']}"
        if node.get("task_numbers"):
            tasks = ", ".join(f"#{t}" for t in node["task_numbers"])
            build_info += f" → Tasks: {tasks}"
        if node.get("build_status"):
            build_info += f" [{node['build_status']}]"
        # Impact links count
        impact_count = len(node.get("impact_links", []))
        impact_str = f" ⚡{impact_count} impacts" if impact_count else ""
        lines.append(f"{indent}- {icon} {node['content']}{build_info}{impact_str}")
        if node.get("decision"):
            lines.append(f"{indent}  Decision: {node['decision'][:80]}")
        for cid in node["children_ids"]:
            _render(cid, depth + 1)

    _render(node_id)

    # Impact summary at bottom
    impacts = get_impact_summary(tree, node_id)
    if impacts:
        lines.append(f"\n### Cross-impacts ({len(impacts)}):")
        for imp in impacts:
            lines.append(f"- ⚡ {imp['node_content']}: {imp['impact']}")

    return "\n".join(lines)


def get_tree_summary(tree):
    """Full summary: overview + active focus detail. For context injection."""
    overview = get_tree_overview(tree)
    focus_id = tree.get("active_focus")
    if focus_id and focus_id in tree["nodes"]:
        detail = get_branch_detail(tree, focus_id)
        return f"{overview}\n\n---\n{detail}"
    return overview


# --- GitHub Sync (Req #6) ---

def render_wiki_content(tree):
    """Render tree as full wiki page content."""
    lines = [
        f"# Discovery Tree: {tree['product_name']}",
        f"_Last updated: {tree['updated_at']}_\n",
    ]

    # Overview section
    lines.append("## Overview")
    def _render_overview(nid, depth=0):
        node = tree["nodes"][nid]
        if node["status"] == "pruned":
            return
        indent = "  " * depth
        icon = _status_icon(node["status"])
        stats = _count_descendants(tree, nid)
        stat_parts = []
        for key, ic in [("decided","✅"),("exploring","🔍"),("promoted","🚀"),("building","🔨"),("shipped","📦")]:
            if stats.get(key): stat_parts.append(f"{stats[key]}{ic}")
        stat_str = f" [{' '.join(stat_parts)}]" if stat_parts else ""
        focus = " ← FOCUS" if tree.get("active_focus") == nid else ""
        lines.append(f"{indent}- {icon} {node['content']}{stat_str}{focus}")
        for cid in node["children_ids"]:
            _render_overview(cid, depth + 1)
    _render_overview(tree["root_id"])

    # Branch details for nodes with decisions
    for nid, node in tree["nodes"].items():
        if node.get("decision") and node["status"] != "pruned":
            lines.append(f"\n## Branch: {node['content']}")
            lines.append(f"- **Status**: {node['status']}")
            lines.append(f"- **Decision**: {node['decision']}")
            if node.get("decision_options"):
                lines.append("- **Options compared**:")
                for opt in node["decision_options"]:
                    lines.append(f"  - {opt.get('name','?')}: ✅ {opt.get('pros','')} | ❌ {opt.get('cons','')}")
            if node.get("milestone_number"):
                lines.append(f"- **Milestone**: #{node['milestone_number']}")

    # Pruned branches
    pruned = [n for n in tree["nodes"].values() if n["status"] == "pruned"]
    if pruned:
        lines.append("\n## Pruned Branches")
        for node in pruned:
            lines.append(f"- ✂️ {node['content']} — Reason: {node.get('prune_reason', 'N/A')}")

    # Impact map
    impact_pairs = set()
    for nid, node in tree["nodes"].items():
        for link in node.get("impact_links", []):
            pair = tuple(sorted([nid, link["node_id"]]))
            if pair not in impact_pairs:
                impact_pairs.add(pair)
    if impact_pairs:
        lines.append("\n## Impact Map")
        lines.append("| Node A | ← impacts → | Node B | Description |")
        lines.append("|--------|-------------|--------|-------------|")
        for a, b in impact_pairs:
            na = tree["nodes"].get(a, {})
            nb = tree["nodes"].get(b, {})
            # Find description from a's impact links
            desc = ""
            for link in na.get("impact_links", []):
                if link["node_id"] == b:
                    desc = link["impact"]
                    break
            lines.append(f"| {na.get('content','?')} | ↔ | {nb.get('content','?')} | {desc} |")

    return "\n".join(lines)


def sync_tree_to_github(tree):
    """Sync tree as GitHub Wiki page. Returns (success, message)."""
    try:
        from gh_ops import update_wiki_page
        content = render_wiki_content(tree)
        title = f"Discovery-Tree-{tree['product_slug']}"
        return update_wiki_page(title, content)
    except ImportError:
        logger.warning("gh_ops.update_wiki_page not available")
        return False, "update_wiki_page not available"
    except Exception as e:
        logger.error(f"sync_tree_to_github error: {e}")
        return False, str(e)


def format_node_as_discussion(tree, node_id):
    """Format a node's analysis as GitHub Discussion body."""
    node = tree["nodes"][node_id]
    path = " → ".join(_get_node_path(tree, node_id))
    lines = [
        f"## Discovery Path\n`{path}`\n",
        f"**Type**: {node['type']} | **Layer**: {node.get('layer','')} | **Status**: {node['status']}\n",
    ]
    if node.get("analysis"):
        lines.append(f"## Analysis\n{node['analysis']}\n")
    if node.get("decision_options"):
        lines.append("## Options Compared")
        for opt in node["decision_options"]:
            lines.append(f"### {opt.get('name','Option')}")
            lines.append(f"- ✅ Pros: {opt.get('pros','')}")
            lines.append(f"- ❌ Cons: {opt.get('cons','')}")
        lines.append("")
    if node.get("decision"):
        lines.append(f"## Decision\n{node['decision']}\n")
    # Impact links
    if node.get("impact_links"):
        lines.append("## Impact Links")
        for link in node["impact_links"]:
            target = tree["nodes"].get(link["node_id"], {})
            lines.append(f"- ⚡ {target.get('content','?')}: {link['impact']}")
    return "\n".join(lines)


def sync_node_to_discussion(tree, node_id):
    """Create/update GitHub Discussion for a node's analysis.
    Returns (success, url_or_error)."""
    try:
        from gh_ops import create_product_idea
        node = tree["nodes"][node_id]
        title = f"[Discovery] {node['content']}"
        body = format_node_as_discussion(tree, node_id)
        ok, result = create_product_idea(title, body)
        if ok:
            node["discussion_url"] = result
            node["github_synced"] = True
            node["updated_at"] = _now()
        return ok, result
    except Exception as e:
        logger.error(f"sync_node_to_discussion error: {e}")
        return False, str(e)


# --- Tree ↔ Build Pipeline (Req #5) ---

def promote_to_milestone(tree, node_id):
    """Promote node → create milestone + tasks from decided children.
    Returns {"success": bool, "milestone": int, "tasks": [int]}."""
    ready, missing = validate_promote_ready(tree, node_id)
    if not ready:
        return {"success": False, "error": f"Not ready: {', '.join(missing)}"}

    try:
        from gh_ops import create_milestone, create_task_issue
    except ImportError:
        return {"success": False, "error": "gh_ops not available"}

    node = tree["nodes"][node_id]
    path = " → ".join(_get_node_path(tree, node_id))

    # Create milestone
    description = (
        f"**Discovery Path**: {path}\n\n"
        f"**Decision**: {node.get('decision', 'N/A')}\n\n"
    )
    if node.get("decision_options"):
        description += "**Options compared**:\n"
        for opt in node["decision_options"]:
            description += f"- {opt.get('name','?')}: ✅ {opt.get('pros','')} | ❌ {opt.get('cons','')}\n"

    ok, ms_result = create_milestone(node["content"], description)
    if not ok:
        return {"success": False, "error": f"Milestone creation failed: {ms_result}"}

    ms_num = ms_result
    node["milestone_number"] = ms_num
    node["status"] = "building"

    # Create tasks from decided children
    tasks = []
    for cid in node["children_ids"]:
        child = tree["nodes"][cid]
        if child["status"] == "decided":
            body = (
                f"**Discovery context**: {child.get('analysis', 'N/A')}\n\n"
                f"**Decision**: {child.get('decision', 'N/A')}\n\n"
                f"## Acceptance Criteria\n- [ ] Implements: {child['content']}\n"
            )
            ok, issue_num = create_task_issue(
                f"Task: {child['content']}", body, ms_num,
                labels=["type:task"], skip_validation=True,
            )
            if ok:
                child["task_numbers"].append(issue_num)
                child["status"] = "building"
                child["build_status"] = "planned"
                tasks.append(issue_num)

    save_tree(tree)
    return {"success": True, "milestone": ms_num, "tasks": tasks}


def update_tree_from_build(issue_number, new_status):
    """When a task changes status, update the corresponding tree node."""
    tree = load_tree()
    if not tree:
        return
    for nid, node in tree["nodes"].items():
        if issue_number in node.get("task_numbers", []):
            if new_status == "closed":
                node["build_status"] = "completed"
                # Check if all sibling tasks are done
                parent_id = node.get("parent_id")
                if parent_id and parent_id in tree["nodes"]:
                    parent = tree["nodes"][parent_id]
                    if _all_children_completed(tree, parent_id):
                        parent["status"] = "shipped"
            elif new_status == "in-progress":
                node["build_status"] = "in_progress"
            node["updated_at"] = _now()
            break
    save_tree(tree)


def _all_children_completed(tree, node_id):
    """Check if all children with task_numbers have build_status=completed."""
    node = tree["nodes"][node_id]
    children_with_tasks = [
        cid for cid in node["children_ids"]
        if tree["nodes"][cid].get("task_numbers")
    ]
    if not children_with_tasks:
        return False
    return all(
        tree["nodes"][cid].get("build_status") == "completed"
        for cid in children_with_tasks
    )


def import_existing_pillars(tree, pillars):
    """Import existing product features as decided nodes.
    pillars = [{"content": "...", "context": "..."}]
    Returns list of created node IDs."""
    ids = []
    for pillar in pillars:
        nid = add_node(tree, pillar["content"], "feature", tree["root_id"])
        node = tree["nodes"][nid]
        node["status"] = "decided"
        node["decision"] = pillar.get("context", "Existing feature")
        node["analysis"] = pillar.get("context", "")
        ids.append(nid)
    tree["updated_at"] = _now()
    return ids


# --- Storage ---

def save_tree(tree):
    """Save tree to disk atomically."""
    _atomic_write_json(TREE_FILE, tree)
    logger.info(f"Discovery tree saved: {tree['product_name']}")


def load_tree(filepath=None):
    """Load tree from disk. Returns None if not found."""
    path = filepath or TREE_FILE
    data = _safe_read_json(path, default=None)
    if not data:
        return None
    # Validate basic structure
    if "nodes" not in data or "root_id" not in data:
        logger.warning(f"Invalid tree file: {path}")
        return None
    return data
