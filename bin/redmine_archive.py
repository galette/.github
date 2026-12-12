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
Build a static, read-only archive of the Galette Redmine.

Every public ticket is read anonymously through the Redmine API and written
as issues/N.html, so that an archive published at the address of the Redmine
keeps answering the /issues/N links spread over commits, the changelog, the
forums and Fider. Notes, field changes, relations and attachments are kept;
the commits that cite a ticket link to GitHub.

    redmine_archive.py --cache CACHE --output SITE \\
        --git /path/to/galette=galette/galette [--attachments]

The API answers are kept in CACHE: a second run only fetches what is missing,
--refresh fetches everything again. Ticket texts are Textile; they are shown
as plain text, with links for URLs, "#N" and "commit:hash".

--git scans the commit messages of a local clone for "#N" references and
links them to the given GitHub repository; it can be given several times.
Only commits older than --before (default: now) are read, since later "#N"
are GitHub numbers.
"""

import argparse
import html
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

SOURCE = "https://bugs.galette.eu"
NEW_TRACKER = "https://github.com/galette/galette/issues"
USER_AGENT = "galette-redmine-archive"
INCLUDE = "journals,attachments,changesets,relations,children"
# GitHub repository of the Redmine projects whose changesets can be linked
REPOSITORIES = {1: "galette/galette"}

CSS = """
:root { color-scheme: light dark; --line: #8884; --soft: #8882; --accent: #b3541e; }
body { font: 16px/1.5 system-ui, sans-serif; max-width: 62rem; margin: 0 auto; padding: 1rem; }
a { color: var(--accent); }
.banner { border: 1px solid var(--line); border-left: .3rem solid var(--accent); padding: .6rem 1rem; margin-bottom: 1.5rem; }
h1 { font-size: 1.5rem; margin: 0 0 .3rem; }
h2 { font-size: 1.15rem; margin: 2rem 0 .5rem; border-bottom: 1px solid var(--line); }
.meta { opacity: .75; font-size: .9rem; }
dl { display: grid; grid-template-columns: max-content 1fr max-content 1fr; gap: .2rem 1rem; }
dt { font-weight: 600; } dd { margin: 0; }
.text { white-space: pre-wrap; overflow-wrap: anywhere; }
.note { border: 1px solid var(--line); border-radius: .3rem; margin: .8rem 0; }
.note > header { background: var(--soft); padding: .3rem .8rem; font-size: .9rem; }
.note > div, .note > ul { margin: .5rem .8rem; }
.note > ul { padding-left: 1.2rem; font-size: .9rem; }
.closed { text-decoration: line-through; }
table { border-collapse: collapse; width: 100%; font-size: .9rem; }
th, td { text-align: left; padding: .25rem .5rem; border-bottom: 1px solid var(--line); vertical-align: top; }
input[type=search] { font: inherit; width: 100%; padding: .4rem; margin: 0 0 1rem; box-sizing: border-box; }
code { font-size: .9em; }
@media (max-width: 40rem) { dl { grid-template-columns: max-content 1fr; } }
"""

FILTER_JS = """
const input = document.querySelector('input[type=search]');
const rows = [...document.querySelectorAll('tbody tr')];
input.addEventListener('input', () => {
  const words = input.value.toLowerCase().split(/\\s+/).filter(Boolean);
  for (const row of rows) {
    const text = row.textContent.toLowerCase();
    row.hidden = !words.every((word) => text.includes(word));
  }
});
"""


def esc(value):
    """HTML-escape any value"""
    return html.escape("" if value is None else str(value), quote=True)


class Redmine:
    """Anonymous, cached reader of the Redmine API"""

    def __init__(self, source, cache, delay, refresh):
        self.source = source.rstrip("/")
        self.cache = cache
        self.delay = delay
        self.refresh = refresh
        os.makedirs(cache, exist_ok=True)

    def fetch(self, url, binary=False):
        """Download an URL of the Redmine, politely"""
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        problem = None
        for attempt in range(4):
            try:
                with urllib.request.urlopen(request, timeout=60) as response:
                    data = response.read()
                time.sleep(self.delay)
                return data if binary else json.loads(data.decode())
            except urllib.error.HTTPError as e:
                if e.code in (403, 404):
                    raise
                problem = e
            except (urllib.error.URLError, TimeoutError) as e:
                problem = e
            time.sleep(5 * (attempt + 1))
        raise RuntimeError(f"{url}: {problem}")

    def get(self, name, path, refresh=None):
        """A JSON answer, from the cache when it is there"""
        target = os.path.join(self.cache, f"{name}.json")
        if not (self.refresh if refresh is None else refresh) and os.path.exists(target):
            with open(target, encoding="utf-8") as handle:
                return json.load(handle)
        data = self.fetch(f"{self.source}/{path}")
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target + ".tmp", "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False)
        os.replace(target + ".tmp", target)
        return data

    def issue_ids(self):
        """Ids of every visible ticket, the list is always read again"""
        ids, offset = [], 0
        while True:
            page = self.fetch(f"{self.source}/issues.json?status_id=*&sort=id&limit=100&offset={offset}")
            ids += [issue["id"] for issue in page["issues"]]
            offset += 100
            if offset >= page["total_count"]:
                return ids

    def issue(self, number):
        """A ticket with its notes, attachments, changesets and relations"""
        return self.get(f"issues/{number}", f"issues/{number}.json?include={INCLUDE}")["issue"]

    def names(self, issues):
        """Names of what the field changes only give the id of"""
        names = {"status_id": {}, "tracker_id": {}, "priority_id": {}, "fixed_version_id": {},
                 "category_id": {}, "assigned_to_id": {}, "project_id": {}}
        for kind, name, path, key in (
            ("status_id", "statuses", "issue_statuses.json", "issue_statuses"),
            ("tracker_id", "trackers", "trackers.json", "trackers"),
            ("priority_id", "priorities", "enumerations/issue_priorities.json", "issue_priorities"),
        ):
            for item in self.get(name, path)[key]:
                names[kind][str(item["id"])] = item["name"]
        for project in self.get("projects", "projects.json?limit=100")["projects"]:
            names["project_id"][str(project["id"])] = project["name"]
            for kind, name, key in (("fixed_version_id", "versions", "versions"),
                                    ("category_id", "issue_categories", "issue_categories")):
                try:
                    items = self.get(f"{name}-{project['id']}", f"projects/{project['id']}/{name}.json")[key]
                except urllib.error.HTTPError:
                    continue
                for item in items:
                    names[kind][str(item["id"])] = item["name"]
        # Users cannot be listed anonymously: take them where they are named
        for issue in issues:
            for user in [issue.get("author"), issue.get("assigned_to")] + [j.get("user") for j in issue.get("journals", [])]:
                if user:
                    names["assigned_to_id"][str(user["id"])] = user["name"]
        return names


def git_references(specs, before):
    """Commits of local clones citing "#N", as {N: [(repository, hash, subject, date)]}"""
    references = {}
    for spec in specs:
        path, _, repository = spec.rpartition("=")
        if not path:
            raise SystemExit(f"--git {spec}: expected PATH=owner/repository")
        log = subprocess.run(
            ["git", "-C", path, "log", "--all", f"--before={before}", "--format=%H%x1f%cs%x1f%s%x1f%b%x1e"],
            check=True, capture_output=True, text=True, errors="replace",
        ).stdout
        for entry in log.split("\x1e"):
            fields = entry.strip("\n").split("\x1f")
            if len(fields) < 4:
                continue
            sha, date, subject, body = fields
            for number in sorted({int(n) for n in re.findall(r"(?<![\w&/])#(\d{3,4})\b", f"{subject}\n{body}")}):
                references.setdefault(number, []).append((repository, sha, subject, date))
    return references


LINKS = re.compile(r"(?P<url>https?://[^\s<>\"]+[^\s<>\".,;:!?)\]'])|(?<![\w&])#(?P<issue>\d+)\b|\bcommit:(?P<commit>[0-9a-f]{7,40})\b")


def rich(text, known, repository):
    """Escaped text with links for URLs, known tickets and commits"""
    out, position = [], 0
    text = (text or "").replace("\r\n", "\n")
    for match in LINKS.finditer(text):
        out.append(esc(text[position:match.start()]))
        position = match.end()
        raw = esc(match.group(0))
        if match.group("url"):
            out.append(f'<a href="{raw}" rel="nofollow noopener">{raw}</a>')
        elif match.group("issue") and int(match.group("issue")) in known:
            out.append(f'<a href="{int(match.group("issue"))}.html">{raw}</a>')
        elif match.group("commit") and repository:
            out.append(f'<a href="https://github.com/{repository}/commit/{match.group("commit")}">{raw}</a>')
        else:
            out.append(raw)
    out.append(esc(text[position:]))
    return "".join(out)


def page(title, body, root, script=""):
    """A whole HTML page"""
    return f"""<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)}</title>
<link rel="stylesheet" href="{root}archive.css">
</head>
<body>
<p class="banner">Archive en lecture seule de l'ancien gestionnaire de tickets de Galette.
Les bogues se signalent désormais sur <a href="{NEW_TRACKER}">GitHub</a>.<br>
Read-only archive of the former Galette bug tracker.
Bugs are now reported on <a href="{NEW_TRACKER}">GitHub</a>.</p>
{body}
{f'<script>{script}</script>' if script else ''}
</body>
</html>
"""


def date(value):
    """Day of an API timestamp"""
    return esc((value or "")[:10])


def change(detail, names):
    """One field change of a note, as text"""
    name, old, new = detail.get("name"), detail.get("old_value"), detail.get("new_value")
    kind = detail.get("property")
    if kind == "attr":
        table = names.get(name, {})
        old, new = table.get(str(old), old), table.get(str(new), new)
        label = name.removesuffix("_id").replace("_", " ")
        if name == "description":
            return "description changed"
    elif kind == "attachment":
        label = "attachment"
    elif kind == "relation":
        label = name
        old, new = (f"#{old}" if old else old), (f"#{new}" if new else new)
    elif kind == "cf":
        label = names.get("custom", {}).get(str(name), f"field {name}")
        table = names["fixed_version_id"] if label == "Version utilisée" else {}
        old, new = table.get(str(old), old), table.get(str(new), new)
    else:
        label = str(name)
    if old in (None, ""):
        return f"{label}: {new}"
    if new in (None, ""):
        return f"{label}: {old} removed"
    return f"{label}: {old} → {new}"


def render_issue(issue, known, names, references, attachments_dir, source):
    """HTML page of a ticket"""
    number = issue["id"]
    repository = REPOSITORIES.get(issue["project"]["id"])
    custom = {}
    for field in issue.get("custom_fields", []):
        value = field.get("value")
        if field["name"] == "Version utilisée":
            value = names["fixed_version_id"].get(str(value), value)
        if value not in (None, "", []):
            custom[field["name"]] = value
    fields = [
        ("Project", issue["project"]["name"]),
        ("Tracker", issue["tracker"]["name"]),
        ("Status", issue["status"]["name"]),
        ("Priority", issue["priority"]["name"]),
        ("Author", issue["author"]["name"]),
        ("Assignee", (issue.get("assigned_to") or {}).get("name")),
        ("Category", (issue.get("category") or {}).get("name")),
        ("Target version", (issue.get("fixed_version") or {}).get("name")),
        ("Created", (issue.get("created_on") or "")[:10]),
        ("Updated", (issue.get("updated_on") or "")[:10]),
        ("Closed", (issue.get("closed_on") or "")[:10]),
    ] + list(custom.items())
    out = [
        f'<p class="meta"><a href="../">All tickets</a></p>',
        f"<h1>{esc(issue['tracker']['name'])} #{number}: {esc(issue['subject'])}</h1>",
        "<dl>" + "".join(f"<dt>{esc(k)}</dt><dd>{esc(v)}</dd>" for k, v in fields if v) + "</dl>",
    ]
    if issue.get("description"):
        out.append(f'<h2>Description</h2><div class="text">{rich(issue["description"], known, repository)}</div>')

    related = []
    parent = (issue.get("parent") or {}).get("id")
    if parent:
        related.append(("parent", parent))
    related += [("child", child["id"]) for child in issue.get("children") or []]
    for relation in issue.get("relations") or []:
        other = relation["issue_to_id"] if relation["issue_id"] == number else relation["issue_id"]
        kind = relation["relation_type"] if relation["issue_id"] == number else f"{relation['relation_type']} (reverse)"
        related.append((kind, other))
    if related:
        out.append("<h2>Related tickets</h2><ul>" + "".join(
            f"<li>{esc(kind)}: " + (f'<a href="{other}.html">#{other}</a>' if other in known else f"#{other}") + "</li>"
            for kind, other in related
        ) + "</ul>")

    if issue.get("attachments"):
        items = []
        for attachment in issue["attachments"]:
            local = os.path.join(attachments_dir, str(attachment["id"]), os.path.basename(attachment["filename"]))
            if os.path.exists(local):
                href = f"../attachments/download/{attachment['id']}/{urllib.parse.quote(os.path.basename(attachment['filename']))}"
            else:
                href = attachment.get("content_url") or f"{source}/attachments/{attachment['id']}"
            items.append(
                f'<li><a href="{esc(href)}">{esc(attachment["filename"])}</a> '
                f'<span class="meta">({attachment.get("filesize", 0) // 1024} KiB, {esc((attachment.get("author") or {}).get("name"))}, '
                f'{date(attachment.get("created_on"))}) {esc(attachment.get("description"))}</span></li>'
            )
        out.append("<h2>Attachments</h2><ul>" + "".join(items) + "</ul>")

    commits = {}
    for changeset in issue.get("changesets") or []:
        commits[changeset["revision"]] = (repository, changeset["revision"], (changeset.get("comments") or "").split("\n")[0],
                                          (changeset.get("committed_on") or "")[:10])
    for reference in references.get(number, []):
        commits.setdefault(reference[1], reference)
    if commits:
        items = []
        for repo, sha, subject, day in sorted(commits.values(), key=lambda c: c[3]):
            link = f'<a href="https://github.com/{repo}/commit/{sha}"><code>{sha[:10]}</code></a>' if repo else f"<code>{esc(sha[:10])}</code>"
            items.append(f'<li>{link} {esc(subject)} <span class="meta">({esc(day)})</span></li>')
        out.append("<h2>Commits</h2><ul>" + "".join(items) + "</ul>")

    journals = [j for j in issue.get("journals") or [] if j.get("notes") or j.get("details")]
    if journals:
        out.append("<h2>History</h2>")
        for journal in journals:
            details = "".join(f"<li>{esc(change(d, names))}</li>" for d in journal.get("details") or [])
            out.append(
                f'<section class="note"><header>{esc((journal.get("user") or {}).get("name"))}, {date(journal.get("created_on"))}</header>'
                + (f"<ul>{details}</ul>" if details else "")
                + (f'<div class="text">{rich(journal["notes"], known, repository)}</div>' if journal.get("notes") else "")
                + "</section>"
            )
    out.append(f'<p class="meta">Original: {esc(source)}/issues/{number}</p>')
    return page(f"#{number}: {issue['subject']} — Galette tickets archive", "\n".join(out), "../")


def render_index(issues):
    """HTML list of every ticket"""
    rows = "".join(
        f'<tr><td><a href="issues/{i["id"]}.html">#{i["id"]}</a></td><td>{esc(i["project"]["name"])}</td>'
        f'<td>{esc(i["tracker"]["name"])}</td><td>{esc(i["status"]["name"])}</td>'
        f'<td{" class=closed" if i["status"].get("is_closed") else ""}>{esc(i["subject"])}</td>'
        f'<td>{esc((i.get("fixed_version") or {}).get("name"))}</td><td>{date(i.get("updated_on"))}</td></tr>'
        for i in sorted(issues, key=lambda i: -i["id"])
    )
    body = (
        f"<h1>Galette tickets archive</h1><p class=\"meta\">{len(issues)} tickets, 2012–2026.</p>"
        '<input type="search" placeholder="Filter / Filtrer…" aria-label="Filter">'
        "<table><thead><tr><th>#</th><th>Project</th><th>Tracker</th><th>Status</th><th>Subject</th>"
        f"<th>Version</th><th>Updated</th></tr></thead><tbody>{rows}</tbody></table>"
    )
    return page("Galette tickets archive", body, "", FILTER_JS)


def write(path, content):
    """Write a text file, creating its directory"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(content)


def main():
    parser = argparse.ArgumentParser(description="Build a static archive of the Galette Redmine")
    parser.add_argument("--source", default=SOURCE, help="Redmine address (default %(default)s)")
    parser.add_argument("--cache", required=True, help="directory keeping the API answers")
    parser.add_argument("--output", required=True, help="directory of the generated site")
    parser.add_argument("--git", action="append", default=[], metavar="PATH=OWNER/REPO",
                        help="local clone whose commits citing #N are linked to that GitHub repository")
    parser.add_argument("--before", default="now", help="only read commits older than that date (default %(default)s)")
    parser.add_argument("--attachments", action="store_true", help="download the attachments into the site")
    parser.add_argument("--refresh", action="store_true", help="fetch every ticket again")
    parser.add_argument("--delay", type=float, default=0.2, help="pause between two requests, in seconds")
    parser.add_argument("--limit", type=int, help="only handle that many tickets (for a trial)")
    args = parser.parse_args()

    redmine = Redmine(args.source, args.cache, args.delay, args.refresh)
    ids = redmine.issue_ids()
    if args.limit:
        ids = ids[:args.limit]
    print(f"{len(ids)} ticket(s) listed")
    issues, failures = [], 0
    for position, number in enumerate(ids, 1):
        try:
            issues.append(redmine.issue(number))
        except Exception as e:  # one unreadable ticket must not lose the others
            print(f"#{number}: {e}", file=sys.stderr)
            failures += 1
        if position % 100 == 0:
            print(f"{position}/{len(ids)} read", flush=True)

    names = redmine.names(issues)
    names["custom"] = {str(f["id"]): f["name"] for i in issues for f in i.get("custom_fields", [])}
    known = {issue["id"] for issue in issues}
    references = git_references(args.git, args.before)

    attachments_dir = os.path.join(args.output, "attachments", "download")
    if args.attachments:
        for issue in issues:
            for attachment in issue.get("attachments") or []:
                target = os.path.join(attachments_dir, str(attachment["id"]), os.path.basename(attachment["filename"]))
                if os.path.exists(target) or not attachment.get("content_url"):
                    continue
                try:
                    data = redmine.fetch(attachment["content_url"], binary=True)
                except Exception as e:
                    print(f"#{issue['id']}: attachment {attachment['id']}: {e}", file=sys.stderr)
                    failures += 1
                    continue
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with open(target, "wb") as handle:
                    handle.write(data)

    for issue in issues:
        write(os.path.join(args.output, "issues", f"{issue['id']}.html"),
              render_issue(issue, known, names, references, attachments_dir, redmine.source))
    write(os.path.join(args.output, "index.html"), render_index(issues))
    write(os.path.join(args.output, "archive.css"), CSS.lstrip())
    # Cloudflare Pages: the other addresses of the Redmine lead to the list
    write(os.path.join(args.output, "_redirects"), "/projects/* / 302\n/issues / 302\n/news/* / 302\n/versions/* / 302\n")
    print(f"{len(issues)} page(s) written to {args.output}")
    if failures:
        print(f"{failures} failure(s)", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
