"""
test_writer.py — GPT-powered test case generator for TDD workflow.

Flow: Gemini defines task → GPT writes tests → Gemini reviews → Claude implements.
GPT writes tests from acceptance criteria so that Claude (the implementer)
does NOT write its own tests — separation of concerns.

Usage:
    from test_writer import generate_tests_for_task
    ok, result = generate_tests_for_task(issue_number=42)
"""

import logging
import os
import re

from openai import OpenAI

from project_config import OPENAI_API_KEY, PROJECT_DIR

logger = logging.getLogger("TEST-WRITER")

# Use smart model for high-quality test generation
TEST_WRITER_MODEL = "gpt-4o"

_client = None


def _get_client() -> OpenAI:
    """Lazy-init OpenAI client."""
    global _client
    if _client is None:
        if not OPENAI_API_KEY:
            raise RuntimeError("OPENAI_API_KEY not set — cannot generate tests")
        _client = OpenAI(api_key=OPENAI_API_KEY)
    return _client


def _read_source_files(file_paths: list) -> str:
    """Read source files and return concatenated content with headers."""
    parts = []
    for fpath in file_paths:
        # Resolve relative to PROJECT_DIR
        full = os.path.join(PROJECT_DIR, fpath) if not os.path.isabs(fpath) else fpath
        if not os.path.isfile(full):
            parts.append(f"--- {fpath} (NOT FOUND) ---\n")
            continue
        try:
            with open(full, "r") as f:
                content = f.read()
            # Truncate very large files
            if len(content) > 15000:
                content = content[:15000] + "\n\n... [TRUNCATED — file too large]"
            parts.append(f"--- {fpath} ---\n{content}\n")
        except Exception as e:
            parts.append(f"--- {fpath} (ERROR: {e}) ---\n")
    return "\n".join(parts)


def _extract_file_paths(issue_body: str) -> list:
    """Extract file paths mentioned in issue body."""
    paths = []
    # Match common patterns: `file.py`, file.py, Files: file.py
    for match in re.finditer(r'`?([a-zA-Z0-9_/\-]+\.(?:py|js|ts|dart|rs|go))`?', issue_body):
        path = match.group(1)
        if path not in paths:
            paths.append(path)
    return paths


def _extract_acceptance_criteria(issue_body: str) -> str:
    """Extract the acceptance criteria section from issue body."""
    body_lower = issue_body.lower()
    keywords = ["acceptance criteria", "acceptance", "tiêu chí",
                "test scenario", "test case", "test:", "tests:"]
    start = -1
    for kw in keywords:
        idx = body_lower.find(kw)
        if idx >= 0:
            start = idx
            break
    if start < 0:
        return ""
    # Take from section start to next ## header or end of body
    section = issue_body[start:]
    next_header = re.search(r'\n##\s', section[10:])
    if next_header:
        section = section[:next_header.start() + 10]
    return section.strip()


def _read_test_conventions() -> str:
    """Read conftest.py and one test file to understand conventions."""
    parts = []
    conftest = os.path.join(PROJECT_DIR, "tests", "conftest.py")
    if os.path.isfile(conftest):
        with open(conftest) as f:
            parts.append(f"--- tests/conftest.py ---\n{f.read()}\n")

    # Find one existing test file as example
    test_dir = os.path.join(PROJECT_DIR, "tests")
    if os.path.isdir(test_dir):
        for fname in sorted(os.listdir(test_dir)):
            if fname.startswith("test_") and fname.endswith(".py"):
                with open(os.path.join(test_dir, fname)) as f:
                    content = f.read()
                if len(content) > 5000:
                    content = content[:5000] + "\n... [TRUNCATED]"
                parts.append(f"--- tests/{fname} (example) ---\n{content}\n")
                break
    return "\n".join(parts)


def generate_tests(
    acceptance_criteria: str,
    source_context: str = "",
    test_conventions: str = "",
    target_file: str = "",
) -> str:
    """Call GPT API to generate test cases from acceptance criteria.

    Args:
        acceptance_criteria: The acceptance criteria / test scenarios text.
        source_context: Relevant source code for context.
        test_conventions: Existing test patterns to follow.
        target_file: Name of the file being tested (for naming the test file).

    Returns:
        Generated test code as a string.
    """
    client = _get_client()

    system_prompt = (
        "You are a senior QA engineer writing pytest test cases.\n\n"
        "RULES:\n"
        "1. Write tests based STRICTLY on the acceptance criteria provided. Do not add extra tests.\n"
        "2. Each acceptance criterion → at least 1 test function.\n"
        "3. Test BOTH happy path AND error/edge cases as specified in criteria.\n"
        "4. Use specific assertions (assertEqual, assertRaises, etc.), NEVER just 'assert True'.\n"
        "5. Follow the project's existing test conventions (class-based, fixtures, naming).\n"
        "6. Use unittest.mock for external dependencies (API calls, file I/O, network).\n"
        "7. Output ONLY the test code. No explanations, no markdown fences.\n"
        "8. Every test must have a clear docstring explaining what it verifies.\n"
    )

    user_prompt = f"## Acceptance Criteria\n{acceptance_criteria}\n\n"
    if target_file:
        user_prompt += f"## Target File\n{target_file}\n\n"
    if source_context:
        user_prompt += f"## Source Code (for context — understand interfaces, signatures, dependencies)\n{source_context}\n\n"
    if test_conventions:
        user_prompt += f"## Project Test Conventions (follow this style)\n{test_conventions}\n\n"
    user_prompt += (
        "## Task\n"
        "Write pytest test cases that cover ALL acceptance criteria above.\n"
        "The implementation does NOT exist yet — you are writing tests FIRST (TDD).\n"
        "Mock external dependencies. Use the project's existing test patterns."
    )

    response = client.chat.completions.create(
        model=TEST_WRITER_MODEL,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        temperature=0.2,
        max_tokens=8192,
    )

    test_code = response.choices[0].message.content.strip()
    # Strip markdown fences if GPT wraps output
    if test_code.startswith("```"):
        test_code = re.sub(r'^```\w*\n', '', test_code)
        test_code = re.sub(r'\n```$', '', test_code)
    return test_code


def generate_tests_for_task(issue_number: int) -> tuple:
    """Generate tests for a GitHub task issue.

    Reads the issue body, extracts acceptance criteria and source file references,
    then calls GPT to generate test code.

    Args:
        issue_number: GitHub issue number.

    Returns:
        (success: bool, result: str) — result is test code on success, error message on failure.
    """
    import gh_ops

    # 1. Read issue
    issue = gh_ops.get_issue(issue_number)
    if not issue:
        return False, f"Failed to read issue #{issue_number}"

    body = issue.get("body", "") or ""
    title = issue.get("title", "")

    # 2. Extract acceptance criteria
    criteria = _extract_acceptance_criteria(body)
    if not criteria:
        return False, f"Issue #{issue_number} has no acceptance criteria section"

    # 3. Extract and read source files
    file_paths = _extract_file_paths(body)
    source_context = _read_source_files(file_paths) if file_paths else ""

    # 4. Read test conventions
    test_conventions = _read_test_conventions()

    # 5. Determine target file for test naming
    target_file = file_paths[0] if file_paths else ""

    # 6. Generate tests
    logger.info(f"Generating tests for #{issue_number} ({title}) — "
                f"criteria: {len(criteria)} chars, source files: {file_paths}")
    try:
        test_code = generate_tests(
            acceptance_criteria=criteria,
            source_context=source_context,
            test_conventions=test_conventions,
            target_file=target_file,
        )
    except Exception as e:
        logger.error(f"GPT test generation failed for #{issue_number}: {e}")
        return False, f"GPT API error: {e}"

    if not test_code or len(test_code) < 50:
        return False, "GPT returned empty or too short test code"

    # 7. Post tests as issue comment
    comment = (
        "## 🧪 Auto-Generated Test Cases (by GPT)\n\n"
        "```python\n"
        f"{test_code}\n"
        "```\n\n"
        "**Gemini**: Review test cases trước khi Claude implement.\n"
        "**Claude**: Implement code để pass tests này. KHÔNG sửa test code."
    )
    ok_comment, detail = gh_ops.add_comment(issue_number, comment)
    if not ok_comment:
        logger.warning(f"Failed to post test comment on #{issue_number}: {detail}")
        # Still return test code even if comment fails
        return True, test_code

    logger.info(f"Tests generated and posted on #{issue_number} ({len(test_code)} chars)")
    return True, test_code
