#!/usr/bin/env python3
"""Event-driven Gemini PR review.

Posts one COMMENT review on the pull request that triggered the workflow.
Never approves, never requests changes, never merges. Idempotent per head
SHA: a run that finds its own marker for the current head skips posting.

Head binding: the diff is fetched for the exact event head SHA (compare
API, base...head), and before posting the script re-reads the PR and
skips if the head moved while the review was being generated. The posted
review always names the SHA it actually reviewed.

Every external failure (GitHub API, Gemini API, quota exhausted) becomes a
note in the step summary instead of a failed check: this review is advisory
and must never block CI. Missing configuration (environment) does fail the
run, because that is a setup bug worth surfacing.

Environment:
    GH_TOKEN        GitHub token with pull-requests: write on this repo.
    GEMINI_API_KEY  Gemini API key (free tier).
    REPO            owner/name of the repository.
    PR_NUMBER       pull request number.
    HEAD_SHA        head SHA of the pull request.
    MODEL           Gemini model (default gemini-2.5-flash).
    MAX_DIFF_CHARS  diff cap in characters (default 150000; the model context
                    is ~1M tokens, so this is a cost guard, not a limit).
    MAX_OUTPUT_TOKENS  review length cap (default 8192).
    THINKING_BUDGET    thinking tokens (default 2048).
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

GITHUB_API = "https://api.github.com"
GEMINI_API = "https://generativelanguage.googleapis.com/v1beta/models"

MODEL = os.environ.get("MODEL", "gemini-2.5-flash")
MAX_DIFF_CHARS = int(os.environ.get("MAX_DIFF_CHARS", "150000"))
MAX_OUTPUT_TOKENS = int(os.environ.get("MAX_OUTPUT_TOKENS", "8192"))
THINKING_BUDGET = int(os.environ.get("THINKING_BUDGET", "2048"))
LOW_VALUE = (
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock",
    "Cargo.lock", "gradle.lockfile", "Pipfile.lock", ".min.js", ".min.css",
    ".map", ".svg", ".png", ".jpg", ".pdf",
)
MARKER = "gemini-action-review"

SYSTEM_PROMPT = (
    "You are Gemini reviewing a GitHub pull request as a careful teammate. "
    "Review the diff you are given, using the PR description and file list "
    "as context for intent. Look for real defects: logic bugs, missed edge "
    "cases, security issues, leaked secrets or personal data, broken or "
    "missing tests, and mismatches between the description and the code. "
    "Format: one finding per line as '[high|medium|low] file:line - problem "
    "and suggested fix'. Only report issues you can point to in the diff; do "
    "not invent problems. If nothing is wrong, say so in one or two "
    "sentences. End with a one-line coverage statement naming what you "
    "reviewed and anything you could not see. Your review is advisory: it "
    "never approves and never blocks."
)

USER_PROMPT = (
    "Repository: {repo}\nPull request #{number}: {title}\n\n"
    "Description:\n{body}\n\n"
    "Changed files ({nfiles}):\n{files}\n\n"
    "{omitted}"
    "Diff (unified format{truncated}):\n\n{diff}\n\n"
    "Write the review now. Findings first, then the coverage line."
)


class Note(Exception):
    """A failure that must end the run as a note, not a failed check."""


def _http(url, token=None, method="GET", payload=None,
          accept="application/vnd.github+json", timeout=60, log_url=None,
          extra_headers=None):
    """One HTTP call. Returns raw response bytes. Raises Note on any failure."""
    headers = {"Accept": accept, "User-Agent": "gemini-pr-review-action"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if extra_headers:
        headers.update(extra_headers)
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    safe_url = log_url or url
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise Note(f"HTTP {exc.code} from {safe_url}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise Note(f"request to {safe_url} failed: {exc}") from exc


def _github_json(path, token, method="GET", payload=None):
    raw = _http(f"{GITHUB_API}{path}", token=token, method=method, payload=payload)
    try:
        return json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise Note(f"bad JSON from {path}: {exc}") from exc


def fetch_pr(repo, number, token):
    return _github_json(f"/repos/{repo}/pulls/{number}", token)


def fetch_diff_capped(repo, base_sha, head_sha, token, max_chars=MAX_DIFF_CHARS):
    # Diff is fetched for the exact event head SHA via the compare API, so a
    # force-push or a newer commit cannot swap the reviewed content after the
    # run started. The pulls/{n}.diff endpoint always serves the live head
    # and is deliberately not used.
    raw = _http(f"{GITHUB_API}/repos/{repo}/compare/{base_sha}...{head_sha}",
                token=token, accept="application/vnd.github.v3.diff")
    diff = raw.decode("utf-8", "replace")
    if len(diff) <= max_chars:
        return diff, False
    cut = diff[:max_chars]
    last_nl = cut.rfind("\n")
    if last_nl > 0:
        cut = cut[:last_nl + 1]
    return cut, True


def split_diff(diff):
    """Split a unified diff into (path, chunk) per file, in order."""
    out, cur, path = [], [], None
    for line in diff.splitlines(keepends=True):
        if line.startswith("diff --git "):
            if cur:
                out.append((path, "".join(cur)))
            cur = [line]
            path = line.rsplit(" b/", 1)[-1].strip()
        else:
            cur.append(line)
    if cur:
        out.append((path, "".join(cur)))
    return out


def _rank(path):
    p = path or ""
    if p.endswith(LOW_VALUE):
        return 3
    if "/test" in p or p.startswith("test") or "_test." in p:
        return 1
    if p.endswith((".md", ".txt", ".html", ".json")):
        return 2
    return 0


def select_files(diff, max_chars):
    """Pick whole files by priority (source, tests, docs, generated) until
    the cap. Returns (text, files, omitted_paths). Never cuts mid-file
    unless a single file alone exceeds the cap."""
    chunks = split_diff(diff)
    order = sorted(range(len(chunks)), key=lambda i: (_rank(chunks[i][0]), i))
    used, keep, omitted = 0, set(), []
    for i in order:
        path, chunk = chunks[i]
        if _rank(path) == 3:
            omitted.append(path)
            continue
        if used + len(chunk) <= max_chars:
            keep.add(i)
            used += len(chunk)
        elif used == 0:
            nl = chunk[:max_chars].rfind("\n")
            chunks[i] = (path, chunk[:nl + 1] if nl > 0 else chunk[:max_chars])
            keep.add(i)
            used = max_chars
            omitted.append(f"{path} (tail cut)")
        else:
            omitted.append(path)
    text = "".join(chunks[i][1] for i in sorted(keep))
    return text, [c[0] for c in chunks], omitted


def already_reviewed(repo, number, token, head_sha):
    reviews = _github_json(
        f"/repos/{repo}/pulls/{number}/reviews?per_page=100", token)
    tag = f"<!-- {MARKER} sha={head_sha} "
    # Marker counts only from the bot identity this Action posts as; a
    # human-authored comment quoting the marker must not suppress a review.
    return any(
        tag in (r.get("body") or "")
        and (r.get("user") or {}).get("login") == "github-actions[bot]"
        for r in reviews)


def post_comment_review(repo, number, token, body):
    _github_json(f"/repos/{repo}/pulls/{number}/reviews", token,
                 method="POST", payload={"body": body, "event": "COMMENT"})


def gemini_review_text(api_key, prompt, model=MODEL):
    # Key travels in the x-goog-api-key header, never in the URL: query
    # strings leak into logs, proxies and error messages.
    url = f"{GEMINI_API}/{model}:generateContent"
    payload = {
        "system_instruction": {"parts": [{"text": SYSTEM_PROMPT}]},
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.2,
            "maxOutputTokens": MAX_OUTPUT_TOKENS,
            "thinkingConfig": {"thinkingBudget": THINKING_BUDGET},
        },
    }
    raw = _http(url, method="POST", payload=payload,
                accept="application/json",
                extra_headers={"x-goog-api-key": api_key})
    try:
        data = json.loads(raw.decode("utf-8"))
        cand = data["candidates"][0]
        parts = cand["content"]["parts"]
        text = "".join(p.get("text", "") for p in parts).strip()
    except (json.JSONDecodeError, KeyError, IndexError) as exc:
        raise Note(f"unexpected Gemini response shape: {exc}") from exc
    if not text:
        raise Note("Gemini returned an empty review")
    if cand.get("finishReason") == "MAX_TOKENS":
        text += "\n\n_Review output hit the token limit and may be cut off._"
    return text


def format_body(review_text, head_sha, truncated, model=MODEL,
                max_chars=MAX_DIFF_CHARS, omitted=()):
    parts = [
        f"Gemini review (Action): {model} on head {head_sha[:8]}",
        "",
        review_text,
    ]
    if truncated:
        parts += [
            "",
            f"_Diff capped at {max_chars} characters; "
            "this review covers the first part only._",
        ]
    if omitted:
        parts += ["", "_Not reviewed: " + ", ".join(omitted[:20])
                  + (f" and {len(omitted) - 20} more" if len(omitted) > 20
                     else "") + "._"]
    parts += [
        "",
        "---",
        f"<!-- {MARKER} sha={head_sha} model={model} -->",
        "Gemini",
    ]
    return "\n".join(parts)


def note(message):
    print(f"::notice::{message}")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(f"Gemini review: {message}\n")


def run(repo, number, head_sha, token, api_key):
    if already_reviewed(repo, number, token, head_sha):
        note(f"head {head_sha[:8]} already reviewed; skipping")
        return 0
    pr = fetch_pr(repo, number, token)
    title = pr.get("title", "")
    base_sha = (pr.get("base") or {}).get("sha")
    if not base_sha:
        raise Note("PR base SHA unavailable; skipping")
    raw_diff, _ = fetch_diff_capped(repo, base_sha, head_sha, token,
                                    max_chars=10 ** 9)
    if not raw_diff.strip():
        note("empty diff; skipping")
        return 0
    diff, files, omitted = select_files(raw_diff, MAX_DIFF_CHARS)
    if not diff.strip():
        note("only generated or lock files changed; skipping")
        return 0
    truncated = bool(omitted)
    body_txt = (pr.get("body") or "").strip()[:4000] or "(none)"
    omit_txt = ("Files omitted from the diff below (cap or generated): "
                + ", ".join(omitted) + "\n\n") if omitted else ""
    prompt = USER_PROMPT.format(
        repo=repo, number=number, title=title, body=body_txt,
        nfiles=len(files), files="\n".join(f"- {f}" for f in files[:200]),
        omitted=omit_txt,
        truncated=", partial" if truncated else "", diff=diff)
    text = gemini_review_text(api_key, prompt)
    # Head-binding re-check: the event SHA this review names must still be
    # the PR's head before posting. The caller's concurrency group cancels
    # superseded runs, but this check is the last line against posting a
    # review whose marker names a stale head.
    current = (fetch_pr(repo, number, token).get("head") or {}).get("sha")
    if current != head_sha:
        short = current[:8] if current else "unknown"
        note(f"head moved to {short} while reviewing; "
             f"not posting for {head_sha[:8]}")
        return 0
    body = format_body(text, head_sha, False, omitted=omitted)
    post_comment_review(repo, number, token, body)
    note(f"posted COMMENT review on PR #{number} at head {head_sha[:8]}")
    return 0


def main():
    try:
        repo = os.environ["REPO"]
        number = int(os.environ["PR_NUMBER"])
        head_sha = os.environ["HEAD_SHA"]
        token = os.environ["GH_TOKEN"]
        api_key = os.environ["GEMINI_API_KEY"]
    except KeyError as exc:
        print(f"::error::missing required environment variable {exc}")
        return 1
    # Privacy gate: PR diffs leave GitHub for the Gemini API, and the
    # shared free-tier key's terms allow Google to use submitted content.
    # Public repositories only; refuse anything else, including a missing
    # or unreadable visibility flag (fail closed).
    private = os.environ.get("REPO_PRIVATE")
    if private != "false":
        note(f"repository visibility is not public "
             f"({private or 'unknown'}); refusing to send diffs to Gemini")
        return 0
    try:
        return run(repo, number, head_sha, token, api_key)
    except Note as exc:
        note(str(exc))
        return 0


if __name__ == "__main__":
    sys.exit(main())
