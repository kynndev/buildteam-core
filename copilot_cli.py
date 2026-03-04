#!/usr/bin/env python3
"""
Copilot CLI — Interactive AI assistant powered by GitHub Models (GPT-4o).
Works like Claude Code but uses GPT-4o with tool calling.

Usage:
  python3 copilot_cli.py              # Interactive REPL
  python3 copilot_cli.py "your prompt" # One-shot mode
"""

import asyncio
import json
import os
import readline
import subprocess
import sys
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).parent / ".env")

from openai import AsyncOpenAI

# --- Config ---
GITHUB_COPILOT_TOKEN = os.getenv("GITHUB_COPILOT_TOKEN", "")
PROJECT_DIR = os.getenv("PROJECT_DIR", str(Path(__file__).resolve().parent.parent.parent))
MODEL = "gpt-4o"
MAX_TOOL_ITERATIONS = 30

client = AsyncOpenAI(
    api_key=GITHUB_COPILOT_TOKEN,
    base_url="https://models.inference.ai.azure.com",
)

# --- Colors ---
RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"
GREEN = "\033[32m"
CYAN = "\033[36m"
YELLOW = "\033[33m"
RED = "\033[31m"
MAGENTA = "\033[35m"
BLUE = "\033[34m"


# --- Tool Functions ---

def _resolve_path(path: str) -> str:
    if os.path.isabs(path):
        return os.path.abspath(path)
    return os.path.abspath(os.path.join(PROJECT_DIR, path.lstrip("/")))


def list_dir(path: str) -> str:
    try:
        abs_path = _resolve_path(path)
        items = os.listdir(abs_path)
        output = []
        for item in sorted(items):
            item_path = os.path.join(abs_path, item)
            suffix = "/" if os.path.isdir(item_path) else ""
            output.append(f"{item}{suffix}")
        return "\n".join(output) if output else "Directory is empty."
    except Exception as e:
        return f"Error: {e}"


def read_file(path: str, offset: int = 0, limit: int = 0) -> str:
    try:
        abs_path = _resolve_path(path)
        with open(abs_path, "r") as f:
            lines = f.readlines()
        if offset > 0:
            lines = lines[offset:]
        if limit > 0:
            lines = lines[:limit]
        content = "".join(lines)
        if len(content) > 100000:
            return content[:100000] + f"\n\n... [TRUNCATED — {len(content)} chars total]"
        return content
    except Exception as e:
        return f"Error: {e}"


def write_file(path: str, content: str, append: bool = False) -> str:
    try:
        abs_path = _resolve_path(path)
        os.makedirs(os.path.dirname(abs_path), exist_ok=True)
        mode = "a" if append else "w"
        with open(abs_path, mode) as f:
            f.write(content)
        return f"OK: {'Appended' if append else 'Wrote'} {len(content)} chars to {abs_path}"
    except Exception as e:
        return f"Error: {e}"


def run_command(command: str) -> str:
    try:
        from bot_commons import validate_command
        allowed, reason = validate_command(command)
        if not allowed:
            return f"⛔ Command blocked: {reason}"
    except ImportError:
        pass  # standalone mode — skip validation
    try:
        result = subprocess.run(
            command, shell=True, cwd=PROJECT_DIR,
            capture_output=True, text=True, timeout=300
        )
        output = result.stdout + result.stderr
        if len(output) > 80000:
            output = output[:80000] + "\n\n... [TRUNCATED]"
        return output if output else "(no output)"
    except subprocess.TimeoutExpired:
        return "Error: Command timed out after 300s."
    except Exception as e:
        return f"Error: {e}"


def grep_search(query: str, path: str = ".", include: str = "") -> str:
    try:
        abs_path = _resolve_path(path)
        cmd = ["grep", "-r", "-n", "--color=never"]
        if include:
            for ext in include.split(","):
                cmd.extend(["--include", ext.strip()])
        else:
            for ext in ["*.py", "*.dart", "*.rs", "*.md", "*.yaml", "*.json",
                         "*.toml", "*.sh", "*.conf", "*.txt", "*.tsx", "*.ts", "*.js"]:
                cmd.extend(["--include", ext])
        cmd.extend(["--exclude-dir=.git", "--exclude-dir=build",
                     "--exclude-dir=.dart_tool", "--exclude-dir=node_modules"])
        cmd.extend([query, abs_path])
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        output = result.stdout if result.stdout else "No matches found."
        if len(output) > 50000:
            output = output[:50000] + "\n\n... [TRUNCATED]"
        return output
    except Exception as e:
        return f"Error: {e}"


def edit_file(path: str, old_string: str, new_string: str) -> str:
    """Replace exact string in a file."""
    try:
        abs_path = _resolve_path(path)
        with open(abs_path, "r") as f:
            content = f.read()
        count = content.count(old_string)
        if count == 0:
            return f"Error: old_string not found in {abs_path}"
        if count > 1:
            return f"Error: old_string found {count} times — must be unique. Provide more context."
        new_content = content.replace(old_string, new_string, 1)
        with open(abs_path, "w") as f:
            f.write(new_content)
        return f"OK: Replaced in {abs_path} ({len(old_string)} chars -> {len(new_string)} chars)"
    except Exception as e:
        return f"Error: {e}"


# --- Tool Schema ---
TOOLS_SCHEMA = [
    {"type": "function", "function": {"name": "list_dir", "description": "Lists contents of a directory.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string", "description": "Directory path (relative to project root or absolute)"}}, "required": ["path"]}}},
    {"type": "function", "function": {"name": "read_file", "description": "Reads content of a file.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "offset": {"type": "integer", "description": "Line offset (0-based)"}, "limit": {"type": "integer", "description": "Max lines to read"}}, "required": ["path"]}}},
    {"type": "function", "function": {"name": "write_file", "description": "Writes content to a file. Set append=true to append.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}, "append": {"type": "boolean"}}, "required": ["path", "content"]}}},
    {"type": "function", "function": {"name": "edit_file", "description": "Replace exact string in a file. old_string must be unique.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "old_string": {"type": "string"}, "new_string": {"type": "string"}}, "required": ["path", "old_string", "new_string"]}}},
    {"type": "function", "function": {"name": "run_command", "description": "Executes a bash command in the project directory.",
        "parameters": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}}},
    {"type": "function", "function": {"name": "grep_search", "description": "Searches for regex pattern recursively in files.",
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}, "path": {"type": "string", "description": "Search root (default: project root)"}, "include": {"type": "string", "description": "Comma-separated globs, e.g. '*.dart,*.py'"}}, "required": ["query"]}}},
]

TOOL_FUNCTIONS = {
    "list_dir": list_dir,
    "read_file": read_file,
    "write_file": write_file,
    "edit_file": edit_file,
    "run_command": run_command,
    "grep_search": grep_search,
}


# --- System Prompt ---
SYSTEM_PROMPT = f"""You are Copilot — an AI coding assistant running in CLI mode.
You have full access to the project at: {PROJECT_DIR}

Your tools: list_dir, read_file, write_file, edit_file, run_command, grep_search.

Rules:
- Read files BEFORE modifying them. Understand existing code first.
- Use edit_file for precise edits (old_string must be unique in the file).
- Use write_file only for new files or full rewrites.
- Be concise. Show what you did, not what you plan to do.
- When debugging: trace -> read code -> fix precisely -> verify.
- Run tests/builds after making changes to verify correctness.
- Answer in the same language the user uses.
"""


# --- Agent Loop ---

async def agent_loop(messages: list) -> str:
    """Run the agent with tool calling until a text response is produced."""
    for iteration in range(MAX_TOOL_ITERATIONS):
        response = await client.chat.completions.create(
            model=MODEL,
            messages=messages,
            tools=TOOLS_SCHEMA,
            tool_choice="auto",
            temperature=0.3,
            max_tokens=16384,
        )
        choice = response.choices[0]

        # Tool calls
        if choice.finish_reason == "tool_calls" or choice.message.tool_calls:
            messages.append(choice.message)
            for tc in choice.message.tool_calls:
                fn_name = tc.function.name
                try:
                    fn_args = json.loads(tc.function.arguments)
                except json.JSONDecodeError:
                    fn_args = {}

                # Display tool call
                args_display = _format_tool_args(fn_name, fn_args)
                print(f"  {DIM}{CYAN}> {fn_name}{RESET}{DIM}({args_display}){RESET}")

                func = TOOL_FUNCTIONS.get(fn_name)
                if func:
                    try:
                        result = await asyncio.to_thread(func, **fn_args)
                    except Exception as e:
                        result = f"Error: {e}"
                else:
                    result = f"Unknown tool: {fn_name}"

                # Show brief result
                result_str = str(result)
                result_preview = result_str[:150].replace("\n", " ")
                if len(result_str) > 150:
                    result_preview += "..."
                print(f"    {DIM}{result_preview}{RESET}")

                messages.append({
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": result_str[:30000],
                })
            continue

        # Text response
        return choice.message.content or ""

    # Exhausted iterations
    messages.append({"role": "user", "content": "Summarize your findings and give a final response."})
    response = await client.chat.completions.create(
        model=MODEL, messages=messages, temperature=0.3, max_tokens=16384,
    )
    return response.choices[0].message.content or ""


def _format_tool_args(fn_name: str, args: dict) -> str:
    """Format tool args for display."""
    if fn_name == "read_file":
        return args.get("path", "")
    if fn_name == "list_dir":
        return args.get("path", "")
    if fn_name == "run_command":
        cmd = args.get("command", "")
        return cmd[:80] + ("..." if len(cmd) > 80 else "")
    if fn_name == "grep_search":
        q = args.get("query", "")
        p = args.get("path", ".")
        return f'"{q}" in {p}'
    if fn_name == "write_file":
        p = args.get("path", "")
        c = args.get("content", "")
        return f'{p} [{len(c)} chars]'
    if fn_name == "edit_file":
        p = args.get("path", "")
        return p
    parts = []
    for k, v in args.items():
        sv = str(v)
        if len(sv) > 40:
            sv = sv[:40] + "..."
        parts.append(f"{k}={sv}")
    return ", ".join(parts)


# --- REPL ---

def print_banner():
    print(f"""
{BOLD}{MAGENTA}  Copilot CLI{RESET} {DIM}(GPT-4o via GitHub Models){RESET}
{DIM}  Project: {PROJECT_DIR}
  Type your request. Commands: /clear, /model, /exit{RESET}
""")


async def main():
    if not GITHUB_COPILOT_TOKEN:
        print(f"{RED}Error: GITHUB_COPILOT_TOKEN not set in .env{RESET}")
        sys.exit(1)

    # One-shot mode
    if len(sys.argv) > 1:
        prompt = " ".join(sys.argv[1:])
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ]
        try:
            response = await agent_loop(messages)
            print(response)
        except Exception as e:
            print(f"{RED}Error: {e}{RESET}")
        return

    # Interactive REPL
    print_banner()
    messages = [{"role": "system", "content": SYSTEM_PROMPT}]

    # Enable readline history
    histfile = Path(__file__).parent / ".copilot_cli_history"
    try:
        readline.read_history_file(histfile)
    except FileNotFoundError:
        pass
    readline.set_history_length(500)

    while True:
        try:
            user_input = input(f"{BOLD}{GREEN}> {RESET}").strip()
        except (EOFError, KeyboardInterrupt):
            print(f"\n{DIM}Bye!{RESET}")
            break

        if not user_input:
            continue

        # Commands
        if user_input == "/exit" or user_input == "/quit":
            print(f"{DIM}Bye!{RESET}")
            break
        if user_input == "/clear":
            messages = [{"role": "system", "content": SYSTEM_PROMPT}]
            print(f"{DIM}Conversation cleared.{RESET}")
            continue
        if user_input == "/model":
            global MODEL
            print(f"{DIM}Current model: {MODEL}{RESET}")
            new_model = input(f"{DIM}New model (enter to keep): {RESET}").strip()
            if new_model:
                MODEL = new_model
                print(f"{DIM}Switched to {MODEL}{RESET}")
            continue
        if user_input == "/help":
            print(f"""{DIM}Commands:
  /clear  — Clear conversation history
  /model  — Switch model
  /exit   — Quit
  Ctrl+C  — Cancel / Quit{RESET}""")
            continue

        messages.append({"role": "user", "content": user_input})

        try:
            print()
            response = await agent_loop(messages)
            messages.append({"role": "assistant", "content": response})
            print(f"\n{response}\n")
        except KeyboardInterrupt:
            print(f"\n{YELLOW}Cancelled.{RESET}\n")
            # Remove the pending user message if agent didn't respond
            if messages[-1]["role"] == "user":
                messages.pop()
        except Exception as e:
            print(f"\n{RED}Error: {e}{RESET}\n")

    # Save readline history
    try:
        readline.write_history_file(histfile)
    except Exception:
        pass


if __name__ == "__main__":
    asyncio.run(main())
