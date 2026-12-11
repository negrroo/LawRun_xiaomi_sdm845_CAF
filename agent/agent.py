#!/usr/bin/env python3
"""LawRun GitHub agent, piece 1.

Reads one task (issue, /agent comment, or manual input), works with a small
tool set against an OpenAI-compatible API (NVIDIA NIM by default), and leaves
file changes in the checkout. The workflow turns them into a PR.

Access is ALLOWLIST-based: the agent can only list/read/search/write paths in
ALLOWED. .github, .git and the agent's own code are unreachable by design.
"""
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

API_URL = "https://integrate.api.nvidia.com/v1/chat/completions"
API_KEY = os.environ.get("NVIDIA_NIM_API_KEY", "")
GH_TOKEN = os.environ.get("GH_TOKEN", "")
MODEL = os.environ.get("AGENT_MODEL") or "z-ai/glm-5.3-flash"
MAX_ROUNDS = 60
MAX_FILE_BYTES = 200 * 1024
EXT_FILE_BYTES = 100 * 1024
EXT_READS_MAX = 10
PATCH_BYTES = 150 * 1024
PATCH_READS_MAX = 5
OUT_DIR = os.environ.get("RUNNER_TEMP") or "/tmp"

# Paths the agent may list, read, search and write. Entries ending in "/"
# match by prefix; other entries match exactly. Everything else (including
# .github/, agent/ and .git/) is refused.
ALLOWED = (
    "arch/",
    "block/",
    "crypto/",
    "Documentation/",
    "drivers/",
    "firmware/",
    "fs/",
    "include/",
    "init/",
    "ipc/",
    "kernel/",
    "lib/",
    "mm/",
    "net/",
    "samples/",
    "scripts/",
    "security/",
    "sound/",
    "techpack/",
    "tools/",
    "usr/",
    "virt/",
    "Makefile",
    "Kbuild",
    "Kconfig",
    "Android.mk",
    "AndroidKernel.mk",
    "README",
)
# Hard refusals even inside the tree: signing material and infra.
DENIED = ("certs/", "verity_dev_keys.x509", ".github/", "agent/")

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.realpath(
    subprocess.run(["git", "rev-parse", "--show-toplevel"],
                   capture_output=True, text=True).stdout.strip() or os.getcwd())


def run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=120)


def allowed(path):
    """Allowlist check on the RESOLVED path: must stay inside the checkout
    (no symlink escapes, no ..) and match an ALLOWED prefix."""
    p = (path or "").lstrip("./")
    if not p or p.startswith("/") or ".." in p.split("/"):
        return False
    real = os.path.realpath(os.path.join(ROOT, p))
    if real != ROOT and not real.startswith(ROOT + os.sep):
        return False
    rel = os.path.relpath(real, ROOT)
    if rel.startswith(".."):
        return False
    for d in DENIED:
        if rel == d.rstrip("/") or rel.startswith(d):
            return False
    for a in ALLOWED:
        if a.endswith("/") and rel.startswith(a):
            return True
        if rel == a:
            return True
    return False


def list_files(path="."):
    files = [f for f in run(["git", "ls-files"]).stdout.splitlines()
             if allowed(f)]
    if path not in (".", ""):
        files = [f for f in files if f.startswith(path.rstrip("/") + "/")]
    return "\n".join(files[:2000]) or "(no files)"


def read_file(path):
    if not allowed(path):
        return "BLOCKED: path outside the allowlist"
    try:
        with open(path, "rb") as f:
            data = f.read(MAX_FILE_BYTES)
        return data.decode("utf-8", "replace") or "(empty file)"
    except Exception as e:
        return f"ERROR: {e}"


def write_file(path, content):
    if not allowed(path):
        return "BLOCKED: path outside the allowlist"
    if len(content.encode()) > MAX_FILE_BYTES:
        return "BLOCKED: file too large"
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(path, "w") as f:
        f.write(content)
    return f"WROTE {path} ({len(content)} bytes)"


def search_files(query):
    r = run(["git", "grep", "-n", "-I", "--", query] + [a for a in ALLOWED])
    lines = (r.stdout or "").splitlines()[:100]
    return "\n".join(lines) or "(no matches)"


_ext_reads = 0


def _gh_api(path):
    req = urllib.request.Request(
        "https://api.github.com" + path,
        headers={
            "Authorization": "Bearer " + GH_TOKEN,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        })
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read())


def search_github(query):
    """Bounded GitHub search: up to 5 repos and 10 code hits."""
    if not GH_TOKEN:
        return "ERROR: no GitHub token in this run"
    q = (query or "").strip()[:200]
    if not q:
        return "ERROR: empty query"
    import urllib.parse
    enc = urllib.parse.quote(q)
    out = []
    try:
        repos = _gh_api(f"/search/repositories?q={enc}&per_page=5")
        for r in repos.get("items", [])[:5]:
            out.append("repo: %s | stars %s | %s | %s" % (
                r["full_name"], r.get("stargazers_count"),
                (r.get("description") or "")[:120], r["html_url"]))
    except Exception as e:
        out.append(f"repo search ERROR: {e}")
    try:
        code = _gh_api(f"/search/code?q={enc}&per_page=10")
        for c in code.get("items", [])[:10]:
            out.append("code: %s : %s" % (c["repository"]["full_name"], c["path"]))
    except Exception as e:
        out.append(f"code search ERROR: {e}")
    return "\n".join(out) or "(no results)"


def read_github_file(repo, path):
    """Read one text file from any public GitHub repo (budget-capped)."""
    global _ext_reads
    if not GH_TOKEN:
        return "ERROR: no GitHub token in this run"
    import re
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo or ""):
        return "BLOCKED: bad repo name"
    p = (path or "").lstrip("/")
    if not p or ".." in p.split("/") or len(p) > 300:
        return "BLOCKED: bad path"
    if _ext_reads >= EXT_READS_MAX:
        return "BLOCKED: external read budget used up (10 per run)"
    _ext_reads += 1
    try:
        import base64
        item = _gh_api(f"/repos/{repo}/contents/{p}")
        if item.get("type") != "file":
            return "NOT A FILE (use the path of a file)"
        if item.get("size", 0) > EXT_FILE_BYTES:
            return "BLOCKED: file too large"
        data = base64.b64decode(item["content"])
        return data.decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return f"ERROR: HTTP {e.code}"
    except Exception as e:
        return f"ERROR: {e}"


_patch_reads = 0


def fetch_commit_patch(repo, sha):
    """Fetch one commit's patch from a public GitHub repo (bounded)."""
    global _patch_reads
    if not GH_TOKEN:
        return "ERROR: no GitHub token in this run"
    import re
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo or ""):
        return "BLOCKED: bad repo name"
    if not re.fullmatch(r"[0-9a-fA-F]{7,40}", sha or ""):
        return "BLOCKED: bad sha"
    if _patch_reads >= PATCH_READS_MAX:
        return "BLOCKED: patch fetch budget used up (5 per run)"
    _patch_reads += 1
    req = urllib.request.Request(
        "https://api.github.com/repos/%s/commits/%s" % (repo, sha),
        headers={
            "Authorization": "Bearer " + GH_TOKEN,
            "Accept": "application/vnd.github.patch",
            "X-GitHub-Api-Version": "2022-11-28",
        })
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = resp.read(PATCH_BYTES + 1)
        if len(data) > PATCH_BYTES:
            return "BLOCKED: patch too large; apply the change by hand with read_file/write_file instead"
        return data.decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return f"ERROR: HTTP {e.code}"
    except Exception as e:
        return f"ERROR: {e}"


TOOLS = [
    {"type": "function", "function": {
        "name": "list_files",
        "description": "List tracked files the agent may touch, optionally under a subdirectory",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "subdirectory, default whole allowlist"}}}}},
    {"type": "function", "function": {
        "name": "read_file",
        "description": "Read a file inside the allowlist",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"}}, "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "write_file",
        "description": "Write a file (full content) inside the allowlist",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"}, "content": {"type": "string"}},
            "required": ["path", "content"]}}},
    {"type": "function", "function": {
        "name": "search_files",
        "description": "Search file contents (git grep), allowlisted paths only",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string"}}, "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "search_github",
        "description": "Search all of GitHub for repositories and code (read-only, capped results)",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string"}}, "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "read_github_file",
        "description": "Read one file from a public GitHub repo (10 reads per run)",
        "parameters": {"type": "object", "properties": {
            "repo": {"type": "string", "description": "owner/name"},
            "path": {"type": "string"}}, "required": ["repo", "path"]}}},
    {"type": "function", "function": {
        "name": "fetch_commit_patch",
        "description": "Fetch a commit's full patch from a public GitHub repo to port it (5 fetches per run)",
        "parameters": {"type": "object", "properties": {
            "repo": {"type": "string", "description": "owner/name"},
            "sha": {"type": "string", "description": "commit sha"}}, "required": ["repo", "sha"]}}},
    {"type": "function", "function": {
        "name": "done",
        "description": "Finish: report what you did",
        "parameters": {"type": "object", "properties": {
            "summary": {"type": "string"}, "files": {"type": "string"},
            "risks": {"type": "string"}, "test": {"type": "string"}},
            "required": ["summary"]}}},
]

FUNCS = {"list_files": list_files, "read_file": read_file,
         "write_file": write_file, "search_files": search_files,
         "search_github": search_github, "read_github_file": read_github_file,
         "fetch_commit_patch": fetch_commit_patch}


def call_api(messages):
    body = {"model": MODEL, "messages": messages, "tools": TOOLS,
            "max_tokens": 8192}
    payload = json.dumps(body).encode()
    last_err = None
    for attempt in range(5):
        req = urllib.request.Request(
            API_URL, data=payload,
            headers={"Authorization": "Bearer " + API_KEY,
                     "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=300) as resp:
                data = json.loads(resp.read())
            return data["choices"][0]["message"]
        except urllib.error.HTTPError as e:
            print("API error", e.code, e.read()[:500], file=sys.stderr)
            if e.code in (408, 409, 425, 429) or 500 <= e.code < 600:
                last_err = e
            else:
                sys.exit(1)
        except (TimeoutError, ConnectionError, urllib.error.URLError,
                json.JSONDecodeError) as e:
            print("API transient error:", repr(e), file=sys.stderr)
            last_err = e
        wait = min(20 * (attempt + 1), 90)
        print("retrying in %ds (attempt %d/5)" % (wait, attempt + 2),
              file=sys.stderr)
        time.sleep(wait)
    print("API failed after 5 attempts:", repr(last_err), file=sys.stderr)
    sys.exit(1)


def get_task():
    manual = os.environ.get("MANUAL_TASK", "").strip()
    if manual:
        return manual.splitlines()[0][:60], "Task from a manual run:\n\n" + manual
    num = os.environ.get("ISSUE_NUMBER", "").strip()
    repo = os.environ["GITHUB_REPOSITORY"]
    r = run(["gh", "api", f"repos/{repo}/issues/{num}"])
    issue = json.loads(r.stdout)
    title = (issue.get("title") or "task")[:60]
    text = f"Issue #{num}: {issue.get('title')}\n\n{issue.get('body') or ''}"
    comment = os.environ.get("COMMENT_BODY", "").strip()
    if comment:
        text += "\n\nInstruction comment:\n" + comment
    return title, text


def main():
    if not API_KEY:
        sys.exit("NVIDIA_NIM_API_KEY is not set")
    title, task = get_task()
    with open(os.path.join(HERE, "prompt.md")) as f:
        prompt = f.read()
    messages = [{"role": "system", "content": prompt},
                {"role": "user", "content": task}]
    final = None
    for rnd in range(MAX_ROUNDS):
        left = MAX_ROUNDS - rnd
        if left == 10:
            messages.append({"role": "user", "content": (
                "You have 10 rounds left. Stop searching now: implement the "
                "best candidate you already found, or call done() explaining "
                "the blocker. Do not start new searches.")})
        msg = call_api(messages)
        messages.append({k: msg[k] for k in ("role", "content", "tool_calls")
                         if msg.get(k)})
        calls = msg.get("tool_calls") or []
        print("round %d/%d: %s" % (rnd + 1, MAX_ROUNDS,
              ", ".join(c["function"]["name"] for c in calls) or "no tools"),
              flush=True)
        if not calls:
            final = {"summary": msg.get("content") or "(no summary)",
                     "files": "", "risks": "not given", "test": "not given"}
            break
        for tc in calls:
            name = tc["function"]["name"]
            try:
                args = json.loads(tc["function"].get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            brief = ", ".join("%s=%s" % (k, str(v)[:80]) for k, v in args.items())
            print("  %s(%s)" % (name, brief[:200]), flush=True)
            if name == "done":
                final = args
                break
            fn = FUNCS.get(name)
            result = fn(**args) if fn else "ERROR: unknown tool"
            print("  -> %s" % str(result)[:200].replace("\n", " "),
                  flush=True)
            messages.append({"role": "tool", "tool_call_id": tc["id"],
                             "content": str(result)[:100000]})
        if final:
            break
    if not final:
        final = {"summary": "Stopped after %d rounds without done()." % MAX_ROUNDS,
                 "files": "", "risks": "incomplete run", "test": "not given"}
    summary = (
        "## Agent summary\n\n{summary}\n\n### Files changed\n{files}\n\n"
        "### Risks\n{risks}\n\n### What to test\n{test}\n\n"
        "*untested - needs his device test*\n\n"
        "---\nModel: `{model}` (NVIDIA NIM free tier)"
    ).format(summary=final.get("summary", ""), files=final.get("files", ""),
             risks=final.get("risks", ""), test=final.get("test", ""),
             model=MODEL)
    with open(os.path.join(OUT_DIR, "agent_summary.md"), "w") as f:
        f.write(summary)
    with open(os.path.join(OUT_DIR, "agent_title.txt"), "w") as f:
        f.write(title)
    print(summary)


if __name__ == "__main__":
    main()
