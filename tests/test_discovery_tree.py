"""Tests for discovery_tree.py — Discovery Tree engine."""

import json
from unittest.mock import patch

import pytest

from discovery_tree import (
    _count_descendants,
    _gen_id,
    _get_node_path,
    _infer_layer,
    _now,
    _status_icon,
    add_impact_link,
    add_node,
    branch,
    create_tree,
    decide,
    deepen,
    format_node_as_discussion,
    get_branch_detail,
    get_impact_summary,
    get_tree_overview,
    get_tree_summary,
    import_existing_pillars,
    insert_idea,
    load_tree,
    move_node,
    promote,
    prune,
    render_wiki_content,
    revisit,
    save_tree,
    spawn,
    suggest_position,
    update_tree_from_build,
    validate_promote_ready,
)

# === Fixtures ===

@pytest.fixture
def tree():
    """Create a basic tree for testing."""
    return create_tree("PDF Editor", "pdf-editor")


@pytest.fixture
def branched_tree(tree):
    """Tree with two branches under root."""
    ids = branch(tree, tree["root_id"], [
        {"content": "Merge PDFs", "type": "feature"},
        {"content": "Convert", "type": "feature"},
    ])
    return tree, ids


# === TestTreeCreate ===

class TestTreeCreate:
    def test_create_tree_basic(self):
        tree = create_tree("My Product", "my-product")
        assert tree["product_name"] == "My Product"
        assert tree["product_slug"] == "my-product"
        assert tree["root_id"] in tree["nodes"]
        assert tree["active_focus"] is None
        root = tree["nodes"][tree["root_id"]]
        assert root["content"] == "My Product"
        assert root["status"] == "exploring"
        assert root["depth"] == 0
        assert root["layer"] == "idea"

    def test_create_tree_auto_slug(self):
        tree = create_tree("PDF Editor")
        assert tree["product_slug"] == "pdf-editor"


# === TestTreeOperations ===

class TestTreeOperations:
    def test_add_node(self, tree):
        nid = add_node(tree, "Feature A", "feature", tree["root_id"])
        assert nid in tree["nodes"]
        node = tree["nodes"][nid]
        assert node["content"] == "Feature A"
        assert node["type"] == "feature"
        assert node["parent_id"] == tree["root_id"]
        assert node["depth"] == 1
        assert nid in tree["nodes"][tree["root_id"]]["children_ids"]

    def test_add_node_invalid_parent(self, tree):
        with pytest.raises(ValueError, match="not found"):
            add_node(tree, "Orphan", "idea", "nonexistent")

    def test_branch(self, branched_tree):
        tree, ids = branched_tree
        assert len(ids) == 2
        root = tree["nodes"][tree["root_id"]]
        assert len(root["children_ids"]) == 2
        assert tree["nodes"][ids[0]]["content"] == "Merge PDFs"
        assert tree["nodes"][ids[1]]["content"] == "Convert"

    def test_deepen(self, branched_tree):
        tree, ids = branched_tree
        deepen(tree, ids[0], "Competitors: iLovePDF, Adobe")
        assert tree["nodes"][ids[0]]["analysis"] == "Competitors: iLovePDF, Adobe"

    def test_decide(self, branched_tree):
        tree, ids = branched_tree
        options = [
            {"name": "Server", "pros": "Simple", "cons": "Privacy"},
            {"name": "Local", "pros": "Private", "cons": "Complex"},
        ]
        decide(tree, ids[0], "Build local merge", options)
        node = tree["nodes"][ids[0]]
        assert node["status"] == "decided"
        assert node["decision"] == "Build local merge"
        assert len(node["decision_options"]) == 2

    def test_prune(self, branched_tree):
        tree, ids = branched_tree
        prune(tree, ids[1], "Out of scope for MVP")
        node = tree["nodes"][ids[1]]
        assert node["status"] == "pruned"
        assert node["prune_reason"] == "Out of scope for MVP"

    def test_promote_not_ready(self, branched_tree):
        tree, ids = branched_tree
        ok, missing = promote(tree, ids[0])
        assert ok is False
        assert "not_decided" in missing

    def test_promote_ready(self, branched_tree):
        tree, ids = branched_tree
        deepen(tree, ids[0], "Analysis done")
        decide(tree, ids[0], "Go ahead")
        ok, info = promote(tree, ids[0])
        assert ok is True
        assert tree["nodes"][ids[0]]["status"] == "promoted"

    def test_spawn(self, branched_tree):
        tree, ids = branched_tree
        new_id = spawn(tree, ids[0], "Cloud Sync", "Discovered during merge analysis")
        node = tree["nodes"][new_id]
        assert node["content"] == "Cloud Sync"
        assert node["spawn_from"] == ids[0]
        assert "Spawned: Discovered during merge analysis" in node["context_notes"]

    def test_revisit(self, branched_tree):
        tree, ids = branched_tree
        deepen(tree, ids[0], "Analysis")
        decide(tree, ids[0], "Decision")
        revisit(tree, ids[0], "Architecture changed")
        node = tree["nodes"][ids[0]]
        assert node["status"] == "exploring"
        assert "Revisited: Architecture changed" in node["context_notes"]


# === TestInsert ===

class TestInsert:
    def test_insert_idea(self, tree):
        nid = insert_idea(tree, "Dark Mode")
        assert nid in tree["nodes"]
        node = tree["nodes"][nid]
        assert node["content"] == "Dark Mode"
        assert node["parent_id"] == tree["root_id"]

    def test_insert_idea_with_context(self, tree):
        nid = insert_idea(tree, "Dark Mode", "User requested")
        assert "User requested" in tree["nodes"][nid]["context_notes"]

    def test_suggest_position(self, branched_tree):
        tree, ids = branched_tree
        nid = insert_idea(tree, "Merge Settings")
        suggestions = suggest_position(tree, nid)
        # Should suggest "Merge PDFs" node due to keyword overlap on "Merge"
        parent_ids = [s["parent_id"] for s in suggestions]
        assert ids[0] in parent_ids

    def test_move_node(self, branched_tree):
        tree, ids = branched_tree
        child_id = add_node(tree, "Sub-feature", "feature", ids[0])
        move_node(tree, child_id, ids[1])
        assert child_id not in tree["nodes"][ids[0]]["children_ids"]
        assert child_id in tree["nodes"][ids[1]]["children_ids"]
        assert tree["nodes"][child_id]["parent_id"] == ids[1]

    def test_move_root_raises(self, tree):
        with pytest.raises(ValueError, match="Cannot move root"):
            move_node(tree, tree["root_id"], tree["root_id"])

    def test_move_to_self_raises(self, branched_tree):
        tree, ids = branched_tree
        with pytest.raises(ValueError, match="Cannot move node to itself"):
            move_node(tree, ids[0], ids[0])


# === TestImpactAnalysis ===

class TestImpactAnalysis:
    def test_add_impact_link(self, branched_tree):
        tree, ids = branched_tree
        add_impact_link(tree, ids[0], ids[1], "Merge output affects Convert input")
        assert len(tree["nodes"][ids[0]]["impact_links"]) == 1
        assert len(tree["nodes"][ids[1]]["impact_links"]) == 1
        assert tree["nodes"][ids[0]]["impact_links"][0]["node_id"] == ids[1]

    def test_impact_link_bidirectional(self, branched_tree):
        tree, ids = branched_tree
        add_impact_link(tree, ids[0], ids[1], "Test impact")
        link_b = tree["nodes"][ids[1]]["impact_links"][0]
        assert link_b["node_id"] == ids[0]
        assert "Affected by:" in link_b["impact"]

    def test_get_impact_summary(self, branched_tree):
        tree, ids = branched_tree
        third = add_node(tree, "Cloud", "feature", tree["root_id"])
        add_impact_link(tree, ids[0], ids[1], "Impact A-B")
        add_impact_link(tree, ids[1], third, "Impact B-C")
        summary = get_impact_summary(tree, ids[0])
        # Should find both B and C via traversal
        impacted_ids = [s["node_id"] for s in summary]
        assert ids[1] in impacted_ids
        assert third in impacted_ids

    def test_impact_summary_no_cycle(self, branched_tree):
        tree, ids = branched_tree
        add_impact_link(tree, ids[0], ids[1], "Impact")
        # Should not infinite loop
        summary = get_impact_summary(tree, ids[0])
        assert len(summary) >= 1


# === TestMultiLayerPromote ===

class TestMultiLayerPromote:
    def test_not_decided(self, branched_tree):
        tree, ids = branched_tree
        ready, missing = validate_promote_ready(tree, ids[0])
        assert ready is False
        assert "not_decided" in missing

    def test_no_analysis(self, branched_tree):
        tree, ids = branched_tree
        decide(tree, ids[0], "Go")
        ready, missing = validate_promote_ready(tree, ids[0])
        assert ready is False
        assert "no_analysis" in missing

    def test_ready_when_criteria_met(self, branched_tree):
        tree, ids = branched_tree
        deepen(tree, ids[0], "Researched")
        decide(tree, ids[0], "Decided")
        ready, missing = validate_promote_ready(tree, ids[0])
        assert ready is True
        assert missing == []

    def test_has_unexplored_children(self, tree):
        parent_id = add_node(tree, "Parent", "feature", tree["root_id"])
        add_node(tree, "Child", "feature", parent_id)
        deepen(tree, parent_id, "Analysis")
        decide(tree, parent_id, "Decision")
        # Re-set status to decided since decide() already set it
        tree["nodes"][parent_id]["status"] = "decided"
        ready, missing = validate_promote_ready(tree, parent_id)
        assert ready is False
        assert "has_unexplored_children" in missing

    def test_unresolved_impact_deps(self, branched_tree):
        tree, ids = branched_tree
        deepen(tree, ids[0], "Analysis")
        decide(tree, ids[0], "Decision")
        add_impact_link(tree, ids[0], ids[1], "Depends on convert")
        # ids[1] is still exploring
        ready, missing = validate_promote_ready(tree, ids[0])
        assert ready is False
        assert "unresolved_impact_dependencies" in missing

    def test_architecture_layer_needs_options(self):
        tree = create_tree("Test")
        root = tree["root_id"]
        # depth 0 = idea, 1 = strategy, 2 = architecture
        l1 = add_node(tree, "Strategy", "idea", root)
        l2 = add_node(tree, "Arch", "idea", l1)
        assert tree["nodes"][l2]["layer"] == "architecture"
        deepen(tree, l2, "Researched")
        decide(tree, l2, "Decided")
        # Architecture layer needs decision_options
        ready, missing = validate_promote_ready(tree, l2)
        assert ready is False
        assert "no_decision_options" in missing


# === TestViews ===

class TestViews:
    def test_overview(self, branched_tree):
        tree, ids = branched_tree
        overview = get_tree_overview(tree)
        assert "PDF Editor" in overview
        assert "Merge PDFs" in overview
        assert "Convert" in overview

    def test_overview_with_focus(self, branched_tree):
        tree, ids = branched_tree
        tree["active_focus"] = ids[0]
        overview = get_tree_overview(tree)
        assert "FOCUS" in overview

    def test_branch_detail(self, branched_tree):
        tree, ids = branched_tree
        deepen(tree, ids[0], "Analysis text")
        decide(tree, ids[0], "Decision text here")
        detail = get_branch_detail(tree, ids[0])
        assert "Merge PDFs" in detail
        assert "Decision:" in detail

    def test_branch_detail_with_traceability(self, branched_tree):
        tree, ids = branched_tree
        tree["nodes"][ids[0]]["milestone_number"] = 12
        tree["nodes"][ids[0]]["task_numbers"] = [45, 46]
        tree["nodes"][ids[0]]["build_status"] = "in_progress"
        detail = get_branch_detail(tree, ids[0])
        assert "Milestone #12" in detail
        assert "#45" in detail
        assert "#46" in detail

    def test_tree_summary_with_focus(self, branched_tree):
        tree, ids = branched_tree
        tree["active_focus"] = ids[0]
        summary = get_tree_summary(tree)
        assert "Overview" in summary
        assert "Branch:" in summary
        assert "---" in summary

    def test_tree_summary_no_focus(self, branched_tree):
        tree, _ = branched_tree
        summary = get_tree_summary(tree)
        assert "Overview" in summary
        assert "Branch:" not in summary

    def test_status_icons(self):
        assert _status_icon("exploring") == "🔍"
        assert _status_icon("decided") == "✅"
        assert _status_icon("pruned") == "✂️"
        assert _status_icon("unknown") == "❓"


# === TestStorage ===

class TestStorage:
    def test_save_and_load(self, tree, tmp_path):
        filepath = str(tmp_path / "tree.json")
        with patch("discovery_tree.TREE_FILE", filepath):
            save_tree(tree)
            loaded = load_tree(filepath)
            assert loaded is not None
            assert loaded["product_name"] == "PDF Editor"
            assert loaded["root_id"] == tree["root_id"]

    def test_load_nonexistent(self, tmp_path):
        filepath = str(tmp_path / "nonexistent.json")
        loaded = load_tree(filepath)
        assert loaded is None

    def test_load_corrupted(self, tmp_path):
        filepath = str(tmp_path / "bad.json")
        with open(filepath, "w") as f:
            f.write("not json{{{")
        loaded = load_tree(filepath)
        assert loaded is None

    def test_load_invalid_structure(self, tmp_path):
        filepath = str(tmp_path / "invalid.json")
        with open(filepath, "w") as f:
            json.dump({"foo": "bar"}, f)
        loaded = load_tree(filepath)
        assert loaded is None


# === TestHelpers ===

class TestHelpers:
    def test_gen_id_unique(self):
        ids = {_gen_id() for _ in range(100)}
        assert len(ids) == 100

    def test_gen_id_length(self):
        assert len(_gen_id()) == 12

    def test_now_format(self):
        ts = _now()
        assert "T" in ts
        assert "+" in ts or "Z" in ts or "UTC" in ts.upper()

    def test_count_descendants(self, branched_tree):
        tree, ids = branched_tree
        decide(tree, ids[0], "Done")
        counts = _count_descendants(tree, tree["root_id"])
        assert counts["decided"] == 1
        assert counts["exploring"] == 1

    def test_recalculate_depth(self, branched_tree):
        tree, ids = branched_tree
        child = add_node(tree, "Deep", "idea", ids[0])
        assert tree["nodes"][child]["depth"] == 2
        # Move to root level
        move_node(tree, child, tree["root_id"])
        assert tree["nodes"][child]["depth"] == 1

    def test_infer_layer(self):
        assert _infer_layer(0) == "idea"
        assert _infer_layer(1) == "strategy"
        assert _infer_layer(2) == "architecture"
        assert _infer_layer(3) == "feature"
        assert _infer_layer(4) == "spec"
        assert _infer_layer(10) == "spec"

    def test_get_node_path(self, branched_tree):
        tree, ids = branched_tree
        path = _get_node_path(tree, ids[0])
        assert path == ["PDF Editor", "Merge PDFs"]


# === TestGitHubRendering ===

class TestGitHubRendering:
    def test_render_wiki_content(self, branched_tree):
        tree, ids = branched_tree
        decide(tree, ids[0], "Build it")
        prune(tree, ids[1], "Not needed")
        content = render_wiki_content(tree)
        assert "Discovery Tree: PDF Editor" in content
        assert "Pruned Branches" in content
        assert "Not needed" in content

    def test_render_wiki_with_impacts(self, branched_tree):
        tree, ids = branched_tree
        add_impact_link(tree, ids[0], ids[1], "Format dependency")
        content = render_wiki_content(tree)
        assert "Impact Map" in content
        assert "Format dependency" in content

    def test_format_node_as_discussion(self, branched_tree):
        tree, ids = branched_tree
        deepen(tree, ids[0], "Deep analysis here")
        decide(tree, ids[0], "Go for it", [
            {"name": "Option A", "pros": "Fast", "cons": "Risky"},
        ])
        body = format_node_as_discussion(tree, ids[0])
        assert "Discovery Path" in body
        assert "Deep analysis here" in body
        assert "Option A" in body
        assert "Go for it" in body


# === TestBuildPipeline ===

class TestBuildPipeline:
    def test_import_existing_pillars(self, tree):
        pillars = [
            {"content": "Video Downloader", "context": "Core since Phase 1"},
            {"content": "Audio Extractor", "context": "Added Phase 3"},
        ]
        ids = import_existing_pillars(tree, pillars)
        assert len(ids) == 2
        for nid in ids:
            node = tree["nodes"][nid]
            assert node["status"] == "decided"
            assert node["parent_id"] == tree["root_id"]

    @patch("discovery_tree.load_tree")
    @patch("discovery_tree.save_tree")
    def test_update_tree_from_build_closed(self, mock_save, mock_load):
        tree = create_tree("Test")
        nid = add_node(tree, "Feature", "feature", tree["root_id"])
        tree["nodes"][nid]["task_numbers"] = [42]
        tree["nodes"][nid]["status"] = "building"
        mock_load.return_value = tree
        update_tree_from_build(42, "closed")
        assert tree["nodes"][nid]["build_status"] == "completed"
        mock_save.assert_called_once()

    @patch("discovery_tree.load_tree")
    @patch("discovery_tree.save_tree")
    def test_update_tree_from_build_in_progress(self, mock_save, mock_load):
        tree = create_tree("Test")
        nid = add_node(tree, "Feature", "feature", tree["root_id"])
        tree["nodes"][nid]["task_numbers"] = [42]
        mock_load.return_value = tree
        update_tree_from_build(42, "in-progress")
        assert tree["nodes"][nid]["build_status"] == "in_progress"

    @patch("discovery_tree.load_tree")
    @patch("discovery_tree.save_tree")
    def test_update_tree_no_tree(self, mock_save, mock_load):
        mock_load.return_value = None
        update_tree_from_build(42, "closed")
        mock_save.assert_not_called()
