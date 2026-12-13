#!/usr/bin/env python3
#
# This file is part of Galette.
#
# Galette is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# Galette is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with Galette. If not, see https://www.gnu.org/licenses/
"""
Keep the ideas of Fider and the issues of galette/galette in step.

Ideas are posted and voted on Fider (https://ideas.galette.eu), where no
GitHub account is needed; they are managed as GitHub issues only. An issue is
linked to a post by the post URL written in its body.

    1. A post that is still open and has no issue gets one, of type Feature.
    2. The votes of the post are copied to the "Votes" field of the issue.
    3. The state of the issue is pushed back to the post:

        Issue                                   Fider status
        open, no milestone                      open
        open, with a milestone                  planned
        open, "In progress" on the roadmap      started
        closed as completed                     completed
        closed as not planned                   declined

    4. An idea nobody supported is closed: when its post is still open, more
       than STALE_DAYS old with at most STALE_VOTES votes (its author votes
       for it), and its issue is open with no milestone, not in progress and
       more than ISSUE_GRACE_DAYS old (an issue created late for an old post,
       e.g. a reopened one, is not closed at once), the issue is closed as not planned, which declines the post.
    5. When the milestone of a completed issue is released, an "Available in
       Galette X" comment is posted once on the post, so that its subscribers
       are told the feature can be used.

Posts that were declined or marked as duplicate on Fider are never changed,
and never get an issue. Closing an issue as duplicate leaves its post alone.

Environment:
    SYNC_TOKEN      fine-grained token owned by the galette organization:
                    "Issues: read and write" on galette/galette, "Projects:
                    read-only" organization permission. With --dry-run, any
                    token able to read public data will do.
    FIDER_API_KEY   API key of a Fider administrator or collaborator
                    (not needed with --dry-run)
    FIDER_URL       Fider instance, defaults to https://ideas.galette.eu
    VOTES_FIELD_ID  numeric id of the "Votes" organization issue field;
                    looked up by name when empty
    SYNC_REPO       repository of the issues, defaults to galette/galette

Exits with an error when a token or key is refused, or when a post or an
issue could not be updated, so that the workflow run fails visibly.
"""

import argparse
import datetime
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

ORG = "galette"
PROJECT = 5
REPO = os.environ.get("SYNC_REPO") or "galette/galette"
API = "https://api.github.com"
API_VERSION = "2026-03-10"
ISSUE_TYPE = "Feature"
VOTES_FIELD = "Votes"
IN_PROGRESS = "In progress"

# Ideas without support: older than STALE_DAYS, at most STALE_VOTES votes
STALE_DAYS = 365
STALE_VOTES = 1
ISSUE_GRACE_DAYS = 30

# Posts that are still worth an issue
LIVE_STATUSES = {"open", "planned", "started"}
# Moderation decisions taken on Fider: issues do not override them
FROZEN_STATUSES = {"declined", "duplicate"}

QUERY = """
query($org: String!, $number: Int!, $after: String) {
  organization(login: $org) {
    projectV2(number: $number) {
      items(first: 100, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes {
          isArchived
          content {
            ... on Issue { number repository { nameWithOwner } }
          }
          fieldValueByName(name: "Status") {
            ... on ProjectV2ItemFieldSingleSelectValue { name }
          }
        }
      }
    }
  }
}
"""


class AuthError(Exception):
    """A token or an API key was refused"""


class HttpError(RuntimeError):
    """An API answered with an error"""

    def __init__(self, message, code):
        super().__init__(message)
        self.code = code


def error(message):
    """Report a problem as a GitHub Actions error, or on stderr"""
    print(f"::error title=Fider sync::{message}", file=sys.stderr)


def http(method, url, data=None, token=None):
    """Call a JSON API, return the decoded answer"""
    headers = {"User-Agent": "galette-fider-sync", "Accept": "application/json"}
    if url.startswith(API):
        headers["X-GitHub-Api-Version"] = API_VERSION
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if data is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(data).encode()
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            body = response.read().decode()
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:200]
        # Fider answers 400 "API Key is invalid" for an unknown key
        if e.code in (401, 403) or (e.code == 400 and "API Key" in detail):
            raise AuthError(f"{method} {url}: HTTP {e.code} {detail}") from e
        raise HttpError(f"{method} {url}: HTTP {e.code} {detail}", e.code) from e
    return json.loads(body) if body.strip() else None


def fetch_posts(fider_url, api_key):
    """Every Fider post, by number"""
    limit = 1000
    posts = http("GET", f"{fider_url}/api/v1/posts?view=all&limit={limit}", token=api_key) or []
    if len(posts) >= limit:
        raise RuntimeError(f"{limit} posts or more on Fider: the listing must be paginated")
    return {post["number"]: post for post in posts}


def fetch_issues(token, fider_url):
    """Issues of the repository that are linked to a Fider post"""
    issues, page = [], 1
    while True:
        batch = http("GET", f"{API}/repos/{REPO}/issues?state=all&per_page=100&page={page}", token=token) or []
        for item in batch:
            if "pull_request" in item:
                continue
            post = linked_post(item.get("body") or "", fider_url)
            if post is None:
                continue
            values = {v["issue_field_name"]: v.get("value") for v in item.get("issue_field_values") or []}
            issues.append({
                "number": item["number"],
                "title": item["title"],
                "url": item["html_url"],
                "state": item["state"],
                "reason": item.get("state_reason"),
                "created": item["created_at"],
                "version": (item.get("milestone") or {}).get("title"),
                "votes": values.get(VOTES_FIELD),
                "post": post,
            })
        if len(batch) < 100:
            return issues
        page += 1


def fetch_in_progress(token):
    """Numbers of the issues that are "In progress" on the roadmap"""
    numbers, after = set(), None
    while True:
        answer = http(
            "POST",
            f"{API}/graphql",
            {"query": QUERY, "variables": {"org": ORG, "number": PROJECT, "after": after}},
            token,
        ) or {}
        if answer.get("errors"):
            messages = "; ".join(e.get("message", "?") for e in answer["errors"])
            raise AuthError(f"cannot read the roadmap project: {messages}")
        project = answer["data"]["organization"]["projectV2"]
        if project is None:
            raise AuthError("the roadmap project is not visible with this token")
        for node in project["items"]["nodes"]:
            content, status = node["content"], node["fieldValueByName"]
            if node["isArchived"] or not content or not status:
                continue
            if content["repository"]["nameWithOwner"] == REPO and status["name"] == IN_PROGRESS:
                numbers.add(content["number"])
        if not project["items"]["pageInfo"]["hasNextPage"]:
            return numbers
        after = project["items"]["pageInfo"]["endCursor"]


def votes_field_id(token):
    """Id of the "Votes" issue field, None when the organization has none"""
    configured = os.environ.get("VOTES_FIELD_ID")
    if configured:
        return int(configured)
    for field in http("GET", f"{API}/orgs/{ORG}/issue-fields", token=token) or []:
        if field["name"] == VOTES_FIELD:
            return field["id"]
    return None


def linked_post(body, fider_url):
    """Number of the first post of that Fider instance linked in an issue body"""
    host = urllib.parse.urlsplit(fider_url).netloc
    match = re.search(re.escape(host) + r"/posts/\d+", body)
    return post_number(match.group(0)) if match else None


def post_number(link):
    """Post number from "12", "#12" or a text holding a post URL, None if unreadable"""
    match = re.search(r"/posts/(\d+)", link) or re.fullmatch(r"#?\s*(\d+)", link)
    return int(match.group(1)) if match else None


def is_release(version):
    """A version name that is a real release, not "Later" """
    return bool(version and re.fullmatch(r"\d+(\.\d+)+", version))


def is_released(version, token, cache):
    """Whether that version has a published GitHub release"""
    if version not in cache:
        try:
            release = http("GET", f"{API}/repos/{REPO}/releases/tags/{urllib.parse.quote(version)}", token=token) or {}
            cache[version] = not release.get("draft") and not release.get("prerelease")
        except HttpError as e:
            if e.code != 404:
                raise
            cache[version] = False
    return cache[version]


def target_status(issue, in_progress):
    """Fider status an issue stands for, None when the post is left alone"""
    if issue["state"] == "open":
        if issue["number"] in in_progress:
            return "started"
        return "planned" if issue["version"] else "open"
    return {"completed": "completed", "not_planned": "declined"}.get(issue["reason"])


def status_text(issue, target, released):
    """Response shown on the post with its new status"""
    version = issue["version"] if is_release(issue["version"]) else None
    if target == "completed":
        if version and released:
            return f"Available in Galette {version}."
        return f"Done, will be available in Galette {version}." if version else "Done, will be available in the next release."
    if target == "declined":
        if issue.get("stale"):
            return (
                f"No one supported this idea in more than a year, it is closed. "
                f"Feel free to suggest it again if you still need it. See {issue['url']}"
            )
        return f"Not planned, see {issue['url']}"
    if target == "started":
        text = f"Work in progress for Galette {version}." if version else "Work in progress."
    elif target == "planned":
        text = f"Planned for Galette {version}." if version else "Planned."
    else:
        text = "Not scheduled yet."
    return f"{text} Follow it on {issue['url']}"


def release_comment(issue):
    """Availability comment posted once when the milestone of an issue is released"""
    return f"{release_marker(issue['version'])}: https://github.com/{REPO}/releases/tag/{issue['version']}"


def release_marker(version):
    """Text whose presence in a comment means the release was announced"""
    return f"Available in Galette {version}"


def issue_body(post, fider_url):
    """Body of the issue created for a post"""
    # A post is written by anyone: its mentions must not notify GitHub accounts
    description = re.sub(r"@(?=\w)", "@\u200b", (post.get("description") or "").strip())
    quoted = "\n".join(f"> {line}".rstrip() for line in description.splitlines())
    link = f"{fider_url}/posts/{post['number']}/{post['slug']}"
    parts = [f"Idea: {link}", f"Suggested by {post['user']['name']}. Votes and discussion with users take place on the idea itself."]
    if quoted:
        parts.append(quoted)
    return "\n\n".join(parts)


def create_issues(posts, issues, fider_url, token, dry_run):
    """Create (or show) an issue for each live post without one, return the number of failures"""
    failures = 0
    prefix = "[dry-run] " if dry_run else ""
    linked = {issue["post"] for issue in issues}
    for number in sorted(posts):
        post = posts[number]
        if number in linked or post["status"] not in LIVE_STATUSES or post.get("isApproved") is False:
            continue
        print(f"{prefix}post {number} \"{post['title']}\": issue to create ({post['votesCount']} vote(s))")
        if dry_run:
            continue
        try:
            created = http(
                "POST",
                f"{API}/repos/{REPO}/issues",
                {"title": post["title"], "body": issue_body(post, fider_url), "type": ISSUE_TYPE},
                token,
            )
            print(f"post {number}: created {created['html_url']}")
            issues.append({
                "number": created["number"],
                "title": created["title"],
                "url": created["html_url"],
                "state": "open",
                "reason": None,
                "created": created["created_at"],
                "version": None,
                "votes": None,
                "post": number,
            })
        except AuthError:
            raise
        except Exception as e:  # one broken post must not stop the others
            error(f"post {number}: {e}")
            failures += 1
    return failures


def is_stale(issue, post, in_progress, now):
    """Whether an idea had no support for long and was not taken up"""
    if issue["state"] != "open" or issue["version"] or issue["number"] in in_progress:
        return False
    if post["status"] != "open" or post["votesCount"] > STALE_VOTES:
        return False
    if now - parse_date(issue["created"]) <= datetime.timedelta(days=ISSUE_GRACE_DAYS):
        return False
    return now - parse_date(post["createdAt"]) > datetime.timedelta(days=STALE_DAYS)


def parse_date(text):
    """Aware datetime from an ISO 8601 date of GitHub or Fider"""
    return datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))


def close_stale(posts, issues, in_progress, token, dry_run, now=None):
    """Close (or show) the issues of ideas nobody supported, return the number of failures"""
    failures = 0
    prefix = "[dry-run] " if dry_run else ""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    for issue in sorted(issues, key=lambda i: i["number"]):
        post = posts.get(issue["post"])
        if post is None or not is_stale(issue, post, in_progress, now):
            continue
        print(
            f"{prefix}#{issue['number']} \"{issue['title']}\" (post {issue['post']}): "
            f"{post['votesCount']} vote(s) since {post['createdAt'][:10]}, closed as not planned"
        )
        issue.update(state="closed", reason="not_planned", stale=True)
        if dry_run:
            continue
        try:
            http(
                "POST",
                f"{API}/repos/{REPO}/issues/{issue['number']}/comments",
                {"body": (
                    f"No one supported this idea in more than {STALE_DAYS} days "
                    f"({post['votesCount']} vote(s), its author's included), closing it."
                )},
                token,
            )
            http("PATCH", f"{API}/repos/{REPO}/issues/{issue['number']}", {"state": "closed", "state_reason": "not_planned"}, token)
        except AuthError:
            raise
        except Exception as e:  # one broken issue must not stop the others
            error(f"#{issue['number']}: {e}")
            issue.update(state="open", reason=None, stale=False)
            failures += 1
    return failures


def sync(posts, issues, in_progress, field_id, fider_url, token, api_key, dry_run):
    """Apply (or show) votes, statuses and release comments, return the number of failures"""
    failures = 0
    prefix = "[dry-run] " if dry_run else ""
    releases = {}
    seen = {}
    for issue in sorted(issues, key=lambda i: i["number"]):
        name = f"#{issue['number']} \"{issue['title']}\" (post {issue['post']})"
        post = posts.get(issue["post"])
        if post is None:
            error(f"{name}: no such post on Fider")
            failures += 1
            continue
        if issue["post"] in seen:
            error(f"{name}: post already linked to #{seen[issue['post']]}, ignored")
            failures += 1
            continue
        seen[issue["post"]] = issue["number"]
        base = f"{fider_url}/api/v1/posts/{issue['post']}"
        try:
            votes = post["votesCount"]
            if field_id is not None and issue["votes"] != votes:
                print(f"{prefix}{name}: votes {issue['votes']} -> {votes}")
                if not dry_run:
                    http(
                        "POST",
                        f"{API}/repos/{REPO}/issues/{issue['number']}/issue-field-values",
                        {"issue_field_values": [{"field_id": field_id, "value": votes}]},
                        token,
                    )

            current = post["status"]
            if current in FROZEN_STATUSES:
                print(f"{name}: post is {current} on Fider, left as is")
                continue
            target = target_status(issue, in_progress)
            if target is None:
                print(f"{name}: closed as {issue['reason']}, post left as is")
                continue
            released = (
                target == "completed"
                and is_release(issue["version"])
                and is_released(issue["version"], token, releases)
            )
            if current != target:
                text = status_text(issue, target, released)
                print(f"{prefix}{name}: {current} -> {target} ({text})")
                if not dry_run:
                    http("PUT", f"{base}/status", {"status": target, "text": text}, api_key)
            if released:
                marker = release_marker(issue["version"])
                comments = http("GET", f"{base}/comments", token=api_key) or []
                if any(marker in (c.get("content") or "") for c in comments):
                    continue
                comment = release_comment(issue)
                print(f"{prefix}{name}: comment \"{comment}\"")
                if not dry_run:
                    http("POST", f"{base}/comments", {"content": comment}, api_key)
        except AuthError:
            raise
        except Exception as e:  # one broken issue must not stop the others
            error(f"{name}: {e}")
            failures += 1
    return failures


def main():
    parser = argparse.ArgumentParser(description="Keep Fider posts and GitHub issues in step")
    parser.add_argument("--dry-run", action="store_true", help="show the changes without applying them")
    args = parser.parse_args()

    token = os.environ.get("SYNC_TOKEN")
    api_key = os.environ.get("FIDER_API_KEY")
    fider_url = (os.environ.get("FIDER_URL") or "https://ideas.galette.eu").rstrip("/")
    missing = [n for n, v in (("SYNC_TOKEN", token), ("FIDER_API_KEY", api_key)) if not v and not (args.dry_run and n == "FIDER_API_KEY")]
    if missing:
        error(f"missing {', '.join(missing)}")
        return 1

    try:
        posts = fetch_posts(fider_url, api_key)
        issues = fetch_issues(token, fider_url)
        in_progress = fetch_in_progress(token)
        field_id = votes_field_id(token)
        print(f"{len(posts)} post(s) on Fider, {len(issues)} issue(s) linked to one")
        if field_id is None:
            print(f"no \"{VOTES_FIELD}\" issue field in the organization, votes are not copied")
        failures = create_issues(posts, issues, fider_url, token, args.dry_run)
        failures += close_stale(posts, issues, in_progress, token, args.dry_run)
        failures += sync(posts, issues, in_progress, field_id, fider_url, token, api_key, args.dry_run)
    except AuthError as e:
        error(f"credentials refused, renew the token or the API key: {e}")
        return 1
    if failures:
        error(f"{failures} change(s) could not be applied")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
