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
Push the status of the roadmap cards to the Fider posts they are linked to.

A card of the public "Galette Roadmap" project (github.com/orgs/galette/projects/5)
is linked to a Fider post by its "Fider" text field: the post number, "#12",
or the post URL. Only linked cards are read; nothing ever goes from Fider to
the roadmap.

    Roadmap status                Fider status
    Idea, Planned, On hold        planned
    In progress                   started
    Done, Released                completed

Posts that were declined or marked as duplicate are never changed. When a
card is Released, an "Available in Galette X" comment is posted once on the
post, so that its subscribers are told the feature can be used.

Environment:
    ROADMAP_TOKEN   fine-grained token owned by the galette organization,
                    "Projects: read-only" organization permission
    FIDER_API_KEY   API key of a Fider administrator or collaborator
                    (not needed with --dry-run)
    FIDER_URL       Fider instance, defaults to https://ideas.galette.eu

Exits with an error when a token or key is refused, or when a post could
not be updated, so that the workflow run fails visibly.
"""

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request

ORG = "galette"
PROJECT = 5
CORE_REPO = "galette/galette"
ROADMAP_URL = "https://galette.eu/site/roadmap/"
FIDER_FIELD = "Fider"

TARGET_STATUS = {
    "Idea": "planned",
    "Planned": "planned",
    "On hold": "planned",
    "In progress": "started",
    "Done": "completed",
    "Released": "completed",
}
# Moderation decisions taken on Fider: the roadmap does not override them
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
            ... on DraftIssue { title }
            ... on Issue { title }
            ... on PullRequest { title }
          }
          fieldValues(first: 20) {
            nodes {
              ... on ProjectV2ItemFieldSingleSelectValue { name field { ... on ProjectV2FieldCommon { name } } }
              ... on ProjectV2ItemFieldTextValue { text field { ... on ProjectV2FieldCommon { name } } }
            }
          }
        }
      }
    }
  }
}
"""


class AuthError(Exception):
    """A token or an API key was refused"""


def error(message):
    """Report a problem as a GitHub Actions error, or on stderr"""
    print(f"::error title=Fider sync::{message}", file=sys.stderr)


def http(method, url, data=None, token=None):
    """Call a JSON API, return the decoded answer"""
    headers = {"User-Agent": "galette-fider-sync", "Accept": "application/json"}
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
        raise RuntimeError(f"{method} {url}: HTTP {e.code} {detail}") from e
    return json.loads(body) if body.strip() else None


def fetch_cards(token):
    """Roadmap cards that are linked to a Fider post"""
    cards, after = [], None
    while True:
        answer = http(
            "POST",
            "https://api.github.com/graphql",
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
            if node["isArchived"] or not node["content"]:
                continue
            fields = {}
            for value in node["fieldValues"]["nodes"]:
                if value and value.get("field"):
                    fields[value["field"]["name"]] = value.get("name", value.get("text"))
            link = (fields.get(FIDER_FIELD) or "").strip()
            if not link:
                continue
            cards.append({
                "title": node["content"]["title"],
                "status": fields.get("Status"),
                "version": fields.get("Version"),
                "area": fields.get("Area"),
                "link": link,
                "post": post_number(link),
            })
        if not project["items"]["pageInfo"]["hasNextPage"]:
            return cards
        after = project["items"]["pageInfo"]["endCursor"]


def post_number(link):
    """Post number from "12", "#12" or a post URL, None if unreadable"""
    match = re.search(r"/posts/(\d+)", link) or re.fullmatch(r"#?\s*(\d+)", link)
    return int(match.group(1)) if match else None


def is_release(version):
    """A version name that is a real release, not "Later" """
    return bool(version and re.fullmatch(r"\d+(\.\d+)+", version))


def status_text(card):
    """Response shown on the post with its new status"""
    version = card["version"] if is_release(card["version"]) else None
    status = card["status"]
    if status == "Released" and version:
        return f"Available in Galette {version}."
    if status in ("Done", "Released"):
        return f"Done, will be available in Galette {version}." if version else "Done, will be available in the next release."
    if status == "In progress":
        text = f"Work in progress for Galette {version}." if version else "Work in progress."
    else:
        text = f"Planned for Galette {version}." if version and status == "Planned" else "On the Galette roadmap."
    return f"{text} Follow it on {ROADMAP_URL}"


def release_comment(card):
    """Availability comment posted once when a card is Released"""
    text = release_marker(card["version"])
    if card["area"] == "Core":
        text += f": https://github.com/{CORE_REPO}/releases/tag/{card['version']}"
    return text


def release_marker(version):
    """Text whose presence in a comment means the release was announced"""
    return f"Available in Galette {version}"


def sync(cards, fider_url, api_key, dry_run):
    """Apply (or show) the changes, return the number of failures"""
    failures = 0
    prefix = "[dry-run] " if dry_run else ""
    for card in cards:
        name = f"\"{card['title']}\" (Fider {card['link']})"
        if card["post"] is None:
            error(f"{name}: the Fider field is neither a post number nor a post URL")
            failures += 1
            continue
        target = TARGET_STATUS.get(card["status"])
        if target is None:
            print(f"{name}: no status on the roadmap, skipped")
            continue
        base = f"{fider_url}/api/v1/posts/{card['post']}"
        try:
            post = http("GET", base, token=api_key) or {}
            current = post.get("status")
            if current in FROZEN_STATUSES:
                print(f"{name}: post is {current} on Fider, left as is")
                continue
            if current != target:
                text = status_text(card)
                print(f"{prefix}{name}: {current} -> {target} ({text})")
                if not dry_run:
                    http("PUT", f"{base}/status", {"status": target, "text": text}, api_key)
            if card["status"] == "Released":
                if not is_release(card["version"]):
                    error(f"{name}: Released without a release version, no availability comment")
                    failures += 1
                    continue
                marker = release_marker(card["version"])
                comments = http("GET", f"{base}/comments", token=api_key) or []
                if any(marker in (c.get("content") or "") for c in comments):
                    continue
                comment = release_comment(card)
                print(f"{prefix}{name}: comment \"{comment}\"")
                if not dry_run:
                    http("POST", f"{base}/comments", {"content": comment}, api_key)
        except AuthError:
            raise
        except Exception as e:  # one broken post must not stop the others
            error(f"{name}: {e}")
            failures += 1
    return failures


def main():
    parser = argparse.ArgumentParser(description="Push roadmap statuses to the linked Fider posts")
    parser.add_argument("--dry-run", action="store_true", help="show the changes without applying them")
    args = parser.parse_args()

    token = os.environ.get("ROADMAP_TOKEN")
    api_key = os.environ.get("FIDER_API_KEY")
    fider_url = (os.environ.get("FIDER_URL") or "https://ideas.galette.eu").rstrip("/")
    missing = [n for n, v in (("ROADMAP_TOKEN", token), ("FIDER_API_KEY", api_key)) if not v and not (args.dry_run and n == "FIDER_API_KEY")]
    if missing:
        error(f"missing {', '.join(missing)}")
        return 1

    try:
        cards = fetch_cards(token)
        print(f"{len(cards)} roadmap card(s) linked to Fider")
        failures = sync(cards, fider_url, api_key, args.dry_run)
    except AuthError as e:
        error(f"credentials refused, renew the token or the API key: {e}")
        return 1
    if failures:
        error(f"{failures} card(s) could not be synchronized")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
