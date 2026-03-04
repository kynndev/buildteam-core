import asyncio
import json
import logging
import os
import sys
import time
from datetime import datetime

# Setup logging for the Observer itself
logging.basicConfig(
    format='%(asctime)s [%(name)s] [%(levelname)s] %(message)s',
    level=logging.INFO,
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler("observer.log", mode='a')
    ]
)
logger = logging.getLogger("OBSERVER")

import git_ops
from project_config import (
    ALARM_FILE,
    DATABASE_URL,
    PROJECT_DIR,
    SNAPSHOT_FILE,
)

try:
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine
except ImportError:
    text = None
    create_async_engine = None

sys.path.append(os.path.join(PROJECT_DIR, "backend"))


# Keywords that trigger an alarm
CRITICAL_KEYWORDS = ["ERROR", "CRITICAL", "EXCEPTION", "Traceback", "failed", "UndefinedColumnError", "ConnectionRefusedError"]

# DB Engine
engine = create_async_engine(DATABASE_URL) if DATABASE_URL else None

def _trigger_alarm(source, level, message):
    """Writes an alarm to the shared JSON file."""
    alarm = {
        "timestamp": time.time(),
        "source": source,
        "level": level,
        "message": message,
        "resolved": False
    }
    logger.warning(f"🚨 TRIGGERING ALARM: [{source}] {message[:100]}...")

    try:
        alarms = []
        if os.path.exists(ALARM_FILE):
            with open(ALARM_FILE, "r") as f:
                alarms = json.load(f)

        alarms.append(alarm)
        # Keep only last 20 alarms
        alarms = alarms[-20:]

        with open(ALARM_FILE, "w") as f:
            json.dump(alarms, f, indent=2)
    except Exception as e:
        logger.error(f"Failed to write alarm file: {e}")

async def monitor_backend_logs():
    """Tails the backend logs if possible, or simulates by checking uvicorn output."""
    logger.info("Starting Backend Log Monitor...")
    # NOTE: In this environment, we might not have a direct log file yet
    # We simulate by checking specific files or using a placeholder for now.
    # If uvicorn is running as a process, we might need to redirect its output to a file first.
    pass

async def monitor_relay_health():
    """Periodically checks the database for degraded relays."""
    logger.info("Checking Relay Health via Database...")
    try:
        async with engine.connect() as conn:
            # We use SELECT * to be resilient to missing columns if a migration hasn't run
            result = await conn.execute(text("SELECT * FROM relays"))
            # Get column names to handle missing ones
            cols = result.keys()
            relays = result.fetchall()

            for r in relays:
                # Use a dictionary for easier access
                relay_data = dict(zip(cols, r))
                rid = relay_data.get("id")
                name = relay_data.get("name")
                h_status = relay_data.get("health_status", "unknown")
                status = relay_data.get("status", "online")
                sessions = relay_data.get("active_session_count", 0)

                if status == "online" and h_status in ["offline", "degraded"]:
                    _trigger_alarm("RELAY", "WARNING", f"Relay {name} ({rid}) is {h_status}! Sessions: {sessions}")
    except Exception as e:
        logger.error(f"Relay Health Check failed: {e}")

async def generate_health_snapshot():
    """Generates a comprehensive system-wide health snapshot for AI Audit."""
    logger.info("Generating Health Snapshot...")
    snapshot = {
        "timestamp": time.time(),
        "datetime": datetime.now().isoformat(),
        "relays": [],
        "system_stats": {}
    }

    try:
        async with engine.connect() as conn:
            result = await conn.execute(text("SELECT * FROM relays"))
            cols = result.keys()
            relays = result.fetchall()

            total_sessions = 0
            for r in relays:
                relay_data = dict(zip(cols, r))
                sessions = relay_data.get("active_session_count", 0)
                total_sessions += sessions

                snapshot["relays"].append({
                    "id": relay_data.get("id"),
                    "name": relay_data.get("name"),
                    "country": relay_data.get("country_code"),
                    "status": relay_data.get("status"),
                    "health": relay_data.get("health_status", "unknown"),
                    "load": sessions,
                    "capacity": (relay_data.get("max_users_free") or 50) + (relay_data.get("max_users_premium") or 50),
                    "latency": relay_data.get("latency_ms")
                })

            snapshot["system_stats"]["total_active_sessions"] = total_sessions
            snapshot["system_stats"]["total_relays"] = len(relays)
            snapshot["system_stats"]["online_relays"] = len([r for r in snapshot["relays"] if r["status"] == "online"])

        with open(SNAPSHOT_FILE, "w") as f:
            json.dump(snapshot, f, indent=2)
        logger.info(f"Health Snapshot saved to {SNAPSHOT_FILE}")
    except Exception as e:
        logger.error(f"Snapshot generation failed: {e}")


_gate6_created_milestones = set()  # Dedup for metrics review creation
_gate7_created_milestones = set()  # Dedup for retrospective creation


def _has_label_in_issues(issues: list, label: str) -> bool:
    """Check if any issue in the list has the given label."""
    return any(label in (i.get("labels") or []) for i in issues)


async def check_post_ship_metrics():
    """Check closed milestones needing post-ship review (Gate 6).

    Creates a metrics review issue 7+ days after milestone close.
    Reminds via log at 14+ days if not reviewed.
    """
    try:
        import gh_ops
        import quality_metrics
    except ImportError:
        logger.debug("gh_ops/quality_metrics not available, skipping Gate 6 check")
        return

    try:
        closed = gh_ops.list_milestones(state="closed")
    except Exception as e:
        logger.error(f"Gate 6: Failed to list closed milestones: {e}")
        return

    for ms in closed:
        ms_num = ms.get("number")
        if not ms_num:
            continue

        # Skip if marker present
        if "[skip:metrics-review]" in (ms.get("description") or ""):
            continue

        close_date = gh_ops.get_milestone_close_date(ms_num)
        if not close_date:
            continue

        days_since = (datetime.utcnow() - close_date).days

        # Only process milestones closed 7-30 days ago
        if days_since < 7 or days_since > 30:
            continue

        # Dedup: skip if already created in this session
        if ms_num in _gate6_created_milestones:
            continue

        # Batch fetch issues once per milestone (avoid N+1)
        try:
            ms_issues = gh_ops.list_milestone_issues(ms_num, state="all")
        except Exception:
            ms_issues = []

        if _has_label_in_issues(ms_issues, "type:metrics-review"):
            # Already has review — check if 14+ days (reminder)
            if days_since >= 14:
                logger.info(f"Gate 6: Milestone #{ms_num} metrics review still open after {days_since} days")
            continue

        # Create metrics review issue
        try:
            summary = quality_metrics.generate_milestone_summary(ms_num)
            body = _build_metrics_review_body(ms, summary)
            ok, result = gh_ops.create_metrics_review_issue(
                f"[METRICS] {ms.get('title', f'Milestone #{ms_num}')}",
                body, ms_num,
            )
            if ok:
                logger.info(f"Gate 6: Created metrics review issue for milestone #{ms_num}")
                _gate6_created_milestones.add(ms_num)
                quality_metrics.log_gate6_result(ms_num, "")
            else:
                logger.error(f"Gate 6: Failed to create metrics review: {result}")
        except Exception as e:
            logger.error(f"Gate 6: Error creating metrics review for #{ms_num}: {e}")


def _build_metrics_review_body(milestone: dict, quality_summary: str) -> str:
    """Build the body for a metrics review issue."""
    ms_num = milestone.get("number", "?")
    title = milestone.get("title", "")
    lines = [
        f"## Post-Ship Metrics Review — {title}\n",
        "### Quality Metrics (Auto-generated)",
        quality_summary if quality_summary else "_No quality metrics data available._",
        "",
        "### Manual Metrics (Please fill in)",
        "- [ ] **Usage/Adoption**: [How many users? Active usage?]",
        "- [ ] **User Feedback**: [Any feedback received?]",
        "- [ ] **Errors/Issues**: [Any production errors since ship?]",
        "- [ ] **Performance**: [Any performance changes?]",
        "",
        "### Success Criteria",
        f"_Check Gate 0 Discussion for original success criteria of milestone #{ms_num}._",
        "",
        "---",
        "When review is complete, comment **REVIEWED** to close.",
    ]
    return "\n".join(lines)


async def check_retrospective_trigger():
    """Check if any milestone needs a retrospective (Gate 7).

    Triggers when Gate 6 review is closed or 21+ days after milestone close.
    """
    try:
        import gh_ops
        import quality_metrics
    except ImportError:
        return

    try:
        closed = gh_ops.list_milestones(state="closed")
    except Exception as e:
        logger.error(f"Gate 7: Failed to list closed milestones: {e}")
        return

    for ms in closed:
        ms_num = ms.get("number")
        if not ms_num:
            continue

        if "[skip:retro]" in (ms.get("description") or ""):
            continue

        # Dedup: skip if already created in this session
        if ms_num in _gate7_created_milestones:
            continue

        close_date = gh_ops.get_milestone_close_date(ms_num)
        if not close_date:
            continue

        days_since = (datetime.utcnow() - close_date).days

        # Only process milestones closed 21-60 days ago
        if days_since < 21 or days_since > 60:
            continue

        # Check if retro already exists via metrics log (avoids API call)
        try:
            retro_data = quality_metrics.generate_retrospective_data(ms_num)
            if retro_data.get("retro_already_created"):
                continue
        except Exception as e:
            logger.debug(f"Gate 7: Failed to check retro data for #{ms_num}: {e}")
            continue

        # Check if metrics review exists (reuse issues if already fetched above)
        try:
            ms_issues = gh_ops.list_milestone_issues(ms_num, state="all")
            has_review = _has_label_in_issues(ms_issues, "type:metrics-review")
        except Exception:
            has_review = False
        if days_since < 21 and not has_review:
            continue  # Wait for review or 21 days

        # Create retrospective Discussion (retro_data already computed above)
        try:
            body = _build_retrospective_body(ms, retro_data)
            ok, result = gh_ops.create_retrospective(
                f"[RETRO] {ms.get('title', f'Milestone #{ms_num}')}",
                body,
            )
            if ok:
                logger.info(f"Gate 7: Created retrospective for milestone #{ms_num}")
                _gate7_created_milestones.add(ms_num)
                quality_metrics.log_gate7_result(ms_num, result, retro_data.get("action_item_count", 0))
            else:
                logger.error(f"Gate 7: Failed to create retrospective: {result}")
        except Exception as e:
            logger.error(f"Gate 7: Error creating retrospective for #{ms_num}: {e}")


def _build_retrospective_body(milestone: dict, retro_data: dict) -> str:
    """Build the body for a retrospective Discussion."""
    ms_num = milestone.get("number", "?")
    title = milestone.get("title", "")

    lines = [
        f"# Retrospective — {title} (Milestone #{ms_num})\n",
        "## What Went Well",
    ]

    gate_summary = retro_data.get("gate_summary", {})
    if gate_summary:
        for gate, stats in gate_summary.items():
            if stats.get("total", 0) > 0:
                lines.append(f"- **{gate}**: {stats.get('pass_rate', 0):.0%} pass rate ({stats.get('total', 0)} checks)")
    else:
        lines.append("- _No gate metrics available_")

    lines.extend([
        "",
        "## What Went Poorly",
    ])
    rejections = retro_data.get("rejections", [])
    if rejections:
        for r in rejections[:5]:
            lines.append(f"- #{r.get('issue', '?')}: {r.get('verdict', 'REJECT')} — {r.get('type', 'unknown')}")
    else:
        lines.append("- _No rejections recorded_")

    lines.extend([
        "",
        "## Metrics",
        f"- Total tasks: {retro_data.get('total_tasks', 0)}",
        "",
        "## Action Items",
        "- [ ] _[Add action items based on the above analysis]_",
        "",
        "## Comparison with Previous Milestone",
    ])
    comparison = retro_data.get("comparison", {})
    if comparison:
        lines.append(f"- Previous milestone: #{comparison.get('previous_milestone', '?')}")
        lines.append(f"- Tasks delta: {comparison.get('task_delta', 'N/A')}")
    else:
        lines.append("- _No previous milestone data for comparison_")

    return "\n".join(lines)


async def git_auto_sync():
    """Periodically commit and push changes to git."""
    try:
        ok, detail = await asyncio.to_thread(git_ops.sync_all)
        if "clean" not in detail.lower() and "nothing" not in detail.lower():
            logger.info(f"Git sync: {detail}")
        else:
            logger.debug(f"Git sync: {detail}")
    except Exception as e:
        logger.error(f"Git auto-sync failed: {e}")


async def main_loop():
    logger.info("Production Observer is now active.")
    # Initialize alarm file if not exists
    if not os.path.exists(ALARM_FILE):
        with open(ALARM_FILE, "w") as f:
            json.dump([], f)

    last_snapshot_time = time.time()
    snapshot_interval = 3600 * 24  # Daily snapshot
    last_git_sync_time = time.time()
    git_sync_interval = 600  # 10 minutes
    last_metrics_check = 0  # Gate 6+7: check daily
    while True:
        # Check logs (stub)
        await monitor_backend_logs()

        # Check relay health
        if engine:
            await monitor_relay_health()

        # Periodic snapshot
        if time.time() - last_snapshot_time > snapshot_interval:
            if engine:
                await generate_health_snapshot()
            last_snapshot_time = time.time()

        # Periodic git sync
        if time.time() - last_git_sync_time > git_sync_interval:
            await git_auto_sync()
            last_git_sync_time = time.time()

        # Gate 6 + 7: Post-ship metrics review + retrospective (daily)
        if time.time() - last_metrics_check > 86400:
            try:
                await check_post_ship_metrics()
                await check_retrospective_trigger()
            except Exception as e:
                logger.error(f"Gate 6/7 check failed: {e}", exc_info=True)
            last_metrics_check = time.time()

        await asyncio.sleep(60)

if __name__ == "__main__":
    try:
        asyncio.run(main_loop())
    except KeyboardInterrupt:
        logger.info("Observer stopped by user.")
