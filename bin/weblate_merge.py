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
Merge the pull requests of Weblate when their translations are fine.

Used by the weblate-merge.yml and weblate-watch.yml reusable workflows:

    check   compare the PO files of a pull request with those of its base
    merge   approve the checked commit, and merge that commit only
    notify  mail when a pull request is left open, once per state
    watch   mail about pull requests left open without any verdict, and about
            merged ones the base branch fails since

The content of a pull request is not trusted: "check" only reads it as data,
from git objects, with tools that are given neither token nor secret. msgfmt
compiles both sides, then the MO files are compared: what is checked is what
users get.
"""

import argparse
import json
import os
import re
import smtplib
import ssl
import struct
import subprocess
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid

AUTHOR = 'hosted-weblate[bot]'
# states are kept in a comment of the pull request, by the workflow token
COMMENTER = 'github-actions[bot]'
MARKER = re.compile(r'<!-- weblate-merge: ([a-z]+) ([0-9a-f]{40}) -->')
SUBJECT = '[Galette Weblate]'

STATES = {
    'failed': 'not merged, the check of translations has failed',
    'review': 'not merged, translations need a look before',
    'refused': 'not merged, GitHub refused it',
    'error': 'not merged, the workflow broke down',
    'stalled': 'not merged, no verdict: the workflow may not run any more',
    'broken': 'merged, but the base branch fails since',
}

MAX_SIZE = 5 * 1024 * 1024
MAX_REASONS = 30

# lengths are bounded: a very long word must not take ages
TAG = re.compile(r'<(?:!|\?|/?[a-z])[^<>]*>?', re.I)
ENTITY = re.compile(r'&(?:#x?[0-9a-f]+|lt|gt|quot|apos|colon|tab|newline|sol|lpar|rpar);?', re.I)
LINK = re.compile(
    # up to the next space, whatever is in: quotes and brackets may hide another host
    r'(?:\b[a-z][a-z0-9+.-]{0,30}:)?//[^\s<>]+'
    r'|\b(?:javascript|vbscript|data|mailto|tel):[^\s<>]+'
    # anything like a domain name, with neither scheme nor "www": evil.example/path
    r'|(?<![^\W_])(?:[^\W_][\w-]{0,62}[.。．｡]){1,10}[^\W\d_]{2,}\b(?:/[^\s<>]*)?',
    re.I
)

# characters as spreadsheets escape them: "_x000D_" is a carriage return
SPREADSHEET_ESCAPE = re.compile(r'_x[0-9a-f]{4}_', re.I)

# what GitHub answers to a merge; anything else is an actual refusal
PENDING_CHECK = re.compile(r'status checks? .*\b(?:expected|in progress|pending|queued|waiting)\b', re.I)

# headers Weblate and gettext change all the time; others decide how the file is read
FREE_HEADERS = {
    'project-id-version', 'report-msgid-bugs-to', 'pot-creation-date', 'po-revision-date',
    'last-translator', 'language-team', 'x-generator',
}


# as Sphinx does
NESTED_PO = re.compile(r'((?:[^/]+/)*)[^/]+/LC_MESSAGES/(.+)\.po', re.S)


class CheckError(Exception):
    """Something that forbids the merge"""


# --- translations

def run_git(git_dir, *args):
    return subprocess.run(
        ['git', '--git-dir', git_dir, *args], check=True, capture_output=True, timeout=120, env=clean_env()
    ).stdout


def clean_env():
    """Environment of the tools that read the pull request: no token, messages in English"""
    kept = {key: value for key, value in os.environ.items() if key in ('PATH', 'HOME', 'TMPDIR')}
    return {**kept, 'LC_ALL': 'C.UTF-8', 'LANGUAGE': 'C'}


def compile_po(content, *options):
    """Compile a PO file, and get its messages: {(context +) source: translation}"""
    with tempfile.TemporaryDirectory() as tmp:
        target = os.path.join(tmp, 'messages.mo')
        done = subprocess.run(
            ['msgfmt', *options, '-o', target, '-'], input=content, capture_output=True, timeout=120,
            env=clean_env()
        )
        if done.returncode != 0:
            # warnings on headers would hide the error
            errors = [
                line for line in done.stderr.decode('utf-8', 'replace').splitlines()
                if line.strip() and 'warning:' not in line
            ]
            raise CheckError(' '.join(errors)[:1000] or 'msgfmt failed')
        if not os.path.exists(target):
            return {}
        with open(target, 'rb') as file:
            data = file.read()
    return read_mo(data)


def read_mo(data):
    # msgfmt writes nothing at all without any message
    if not data:
        return {}
    magic, _, count, sources, targets = struct.unpack_from('<5I', data)
    if magic != 0x950412DE:
        raise CheckError('unexpected MO file')
    messages = {}
    for index in range(count):
        length, start = struct.unpack_from('<2I', data, sources + 8 * index)
        source = data[start:start + length].decode('utf-8')
        length, start = struct.unpack_from('<2I', data, targets + 8 * index)
        messages[source] = data[start:start + length].decode('utf-8')
    return messages


def pot_sources(content):
    """Source strings of a POT file"""
    filled = subprocess.run(
        ['msgen', '-'], input=content, capture_output=True, timeout=120, check=True, env=clean_env()
    )
    return set(compile_po(filled.stdout)) - {''}


def valid_sources(content, pot):
    """
    Source strings whose translation is fine with the format flags of the POT file

    The flags of the PO file cannot be relied on: without them, msgfmt does
    not compare the placeholders of a translation with those of its source.
    msgmerge takes them from the POT file, and marks wrong translations as
    fuzzy: they are not in the MO file any more.
    """
    with tempfile.TemporaryDirectory() as tmp:
        paths = [os.path.join(tmp, name) for name in ('messages.po', 'messages.pot')]
        for path, data in zip(paths, (content, pot)):
            with open(path, 'wb') as file:
                file.write(data)
        merged = subprocess.run(
            ['msgmerge', '--quiet', '--no-fuzzy-matching', '-o', '-', *paths],
            capture_output=True, timeout=120, env=clean_env()
        )
    if merged.returncode != 0:
        raise CheckError(merged.stderr.decode('utf-8', 'replace').strip()[:1000] or 'msgmerge failed')
    return set(compile_po(merged.stdout, '--check'))


def changed_headers(before, after):
    """Names of the headers that decide how the file is read, and have changed"""
    def headers(messages):
        # every value: which one is used, when a header is repeated, depends on the reader
        values = {}
        for line in messages.get('', '').splitlines():
            name, _, value = line.partition(':')
            if name.strip():
                values.setdefault(name.strip().lower(), []).append(' '.join(value.split()))
        return values
    old, new = headers(before), headers(after)
    return sorted(
        name for name in old.keys() | new.keys()
        if name not in FREE_HEADERS and old.get(name) != new.get(name)
    )


def added_markup(source, translation):
    """Tags, entities and links of a translation its source string does not have"""
    source = source.split('\x04')[-1]
    found = set()
    for pattern in (TAG, ENTITY, LINK):
        def items(text, pattern=pattern):
            found = (re.sub(r'\s+', ' ', match.group(0)) for match in pattern.finditer(text))
            # <br/> is the same as <br>, and a link may end a sentence or a quotation
            found = (re.sub(r' ?/>$', '>', item).rstrip('.,;:!? )"\'»“”’') for item in found)
            # case matters in a link
            return {item.lower() if pattern is ENTITY else item for item in found}
        found |= items(translation) - items(source)
    return sorted(found)


def excerpt(text, length=80):
    """One printable line, for reports"""
    text = text.split('\x04')[-1].replace('\x00', ' / ')
    text = ''.join(char if char.isprintable() else ' ' for char in text).replace('`', "'")
    return text if len(text) <= length else text[:length - 1] + '…'


def find_pot(git_dir, base, path):
    """
    POT file of a PO file, as it is on the base

    galette_fr.po -> galette.pot, or fr/LC_MESSAGES/some/page.po -> some/page.pot
    """
    nested = NESTED_PO.fullmatch(path)
    if nested:
        pot = f'{nested.group(1)}{nested.group(2)}.pot'
        return pot if run_git(git_dir, 'ls-tree', '--name-only', '-z', base, pot) else None
    directory, name = os.path.split(path)
    listing = run_git(git_dir, 'ls-tree', '--name-only', '-z', base, directory + '/' if directory else '.')
    pots = [
        pot for pot in listing.decode().split('\0')
        if pot.endswith('.pot') and name.startswith(os.path.basename(pot)[:-4] + '_')
    ]
    return max(pots, key=len, default=None)


def changed_files(git_dir, base, head):
    """Changes between two commits: (status, mode, old blob, new blob, path)"""
    raw = run_git(git_dir, 'diff', '--raw', '--no-renames', '--no-abbrev', '-z', base, head).decode()
    fields = raw.split('\0')[:-1]
    for meta, path in zip(fields[::2], fields[1::2]):
        _, mode, old, new, status = meta.lstrip(':').split(' ')
        yield status, mode, old, new, path


def repeated_headers(messages):
    names = [line.partition(':')[0].strip().lower() for line in messages.get('', '').splitlines()]
    return sorted({name for name in names if name and names.count(name) > 1})


def path_matches(path, pattern):
    """As a shell does: "*" stays in a directory, "**/" is any number of them"""
    parts = {'**/': '(?:[^/]+/)*', '*': '[^/]*'}
    regex = ''.join(parts.get(part, re.escape(part)) for part in re.split(r'(\*\*/|\*)', pattern))
    return re.fullmatch(regex, path) is not None


def refused_change(status, mode, path, pattern):
    """Why a change is not one of a translation, if it is not"""
    name = excerpt(path, 120)
    if not path_matches(path, pattern):
        return f'{name}: not a translation file.'
    if status not in ('A', 'M') or mode != '100644':
        return f'{name}: removed, or not a regular file any more.'
    return None


def read_blob(git_dir, blob):
    if int(run_git(git_dir, 'cat-file', '-s', blob)) > MAX_SIZE:
        raise CheckError('file is too big')
    return run_git(git_dir, 'cat-file', 'blob', blob)


def both_changed(git_dir, fork, head, tip):
    """Files changed on both sides since the fork point"""
    ours, theirs = ({change[4] for change in changed_files(git_dir, fork, side)} for side in (head, tip))
    return sorted(ours & theirs)


def check_translations(git_dir, base, head, pattern, limits):
    """Verdict on the changes between two commits: ok, review or failed"""
    failures, reviews = [], []
    counts = Counter(new=0, rewritten=0, unfuzzied=0)
    files = list(changed_files(git_dir, base, head))
    if not files:
        failures.append('No change found.')

    # commits are kept by the merge: what one adds and another removes would stay in history
    for line in run_git(git_dir, 'rev-list', '--reverse', '--parents', f'{base}..{head}').decode().splitlines():
        commit, *parents = line.split()
        if len(parents) != 1:
            failures.append(f'{commit[:9]}: merge commit.')
            continue
        for status, mode, _, _, path in changed_files(git_dir, parents[0], commit):
            reason = refused_change(status, mode, path, pattern)
            if reason:
                failures.append(f'{commit[:9]}: {reason}')

    pots = {}
    for status, mode, old, new, path in files:
        name = excerpt(path, 120)
        if refused_change(status, mode, path, pattern):
            # told with its commit
            continue

        try:
            content = read_blob(git_dir, new)
            after = compile_po(content, '--check')
        except (CheckError, UnicodeDecodeError) as error:
            failures.append(f'{name}: {excerpt(str(error), 500)}')
            continue

        before, fuzzy = {}, {}
        if status == 'M':
            previous = read_blob(git_dir, old)
            before = compile_po(previous)
            fuzzy = {
                source: text for source, text in compile_po(previous, '--use-fuzzy').items()
                if source not in before
            }

        pot = find_pot(git_dir, base, path)
        if pot is None:
            failures.append(f'{name}: no POT file on the base branch.')
            continue
        if pot not in pots:
            template = run_git(git_dir, 'cat-file', 'blob', f'{base}:{pot}')
            pots[pot] = (template, pot_sources(template))
        template, sources = pots[pot]
        try:
            valid = valid_sources(content, template)
        except CheckError as error:
            failures.append(f'{name}: {excerpt(str(error), 500)}')
            continue
        failures += [
            f'{name}: wrong placeholders in the translation of "{excerpt(source)}".'
            for source in after if source in sources and source not in valid
        ]

        headers = changed_headers(before, after) if status == 'M' else repeated_headers(after)
        if headers:
            reviews.append(f'{name}: changed or repeated headers ({excerpt(", ".join(headers), 200)}).')

        for source, text in after.items():
            if source == '' or before.get(source) == text:
                continue
            counts['rewritten' if source in before else 'new'] += 1
            if fuzzy.get(source) == text:
                counts['unfuzzied'] += 1
            if source not in sources:
                reviews.append(f'{name}: unknown source string "{excerpt(source)}".')
            escapes = set(SPREADSHEET_ESCAPE.findall(text)) - set(SPREADSHEET_ESCAPE.findall(source))
            if escapes:
                failures.append(
                    f'{name}: {excerpt(", ".join(sorted(escapes)), 200)} left by a spreadsheet '
                    f'in the translation of "{excerpt(source)}".'
                )
            markup = added_markup(source, text)
            if markup:
                reviews.append(
                    f'{name}: {excerpt(", ".join(markup), 200)} added in the translation of "{excerpt(source)}".'
                )
        # erased while the source string is still there
        counts['rewritten'] += sum(1 for source in before if source not in after and source in sources)

    labels = {
        'new': 'new translations',
        'rewritten': 'existing translations changed or erased',
        'unfuzzied': 'translations to check accepted as they were',
    }
    for key, limit in limits.items():
        if counts[key] > limit:
            reviews.insert(0, f'{counts[key]} {labels[key]} (limit: {limit}).')

    verdict = 'failed' if failures else 'review' if reviews else 'ok'
    return {'verdict': verdict, 'reasons': failures + reviews, 'counts': dict(counts), 'files': len(files)}


# --- GitHub

class GitHubError(Exception):
    def __init__(self, message, status=0):
        super().__init__(message)
        self.status = status


def api(path, method='GET', paginate=False, **fields):
    """Call the GitHub API with gh, that takes its token from GH_TOKEN"""
    command = ['gh', 'api', path, '--method', method]
    if paginate:
        command += ['--paginate', '--slurp']
    if fields:
        command += ['--input', '-']
    done = subprocess.run(
        command, input=json.dumps(fields) if fields else None, capture_output=True, text=True, timeout=120
    )
    if done.returncode != 0:
        status = re.search(r'\(HTTP (\d+)\)', done.stderr)
        raise GitHubError(done.stderr.strip()[:500], int(status.group(1)) if status else 0)
    result = json.loads(done.stdout) if done.stdout.strip() else None
    return [item for page in result for item in page] if paginate else result


def output(**values):
    """Set the outputs of the step"""
    target = os.environ.get('GITHUB_OUTPUT')
    text = ''.join(f'{key}={value}\n' for key, value in values.items())
    if target:
        with open(target, 'a', encoding='utf-8') as file:
            file.write(text)
    print(text, end='')


def summary(text):
    target = os.environ.get('GITHUB_STEP_SUMMARY')
    if target:
        with open(target, 'a', encoding='utf-8') as file:
            file.write(text + '\n')
    print(text)


def report(reasons):
    """Reasons as a code block: they quote translations, that are not trusted"""
    lines = reasons[:MAX_REASONS]
    if len(reasons) > MAX_REASONS:
        lines = lines + [f'… and {len(reasons) - MAX_REASONS} more.']
    return '\n'.join(line.replace('`', "'") for line in lines)


def check_origin(pull, repository, base, branch):
    """What is wrong with the origin of a pull request"""
    reasons = []
    if pull['user']['login'] != AUTHOR:
        reasons.append('Not opened by Weblate.')
    if (pull['head']['repo'] or {}).get('full_name') != repository or pull['head']['ref'] != branch:
        reasons.append(f'Not from the {branch} branch of {repository}.')
    if pull['base']['ref'] != base:
        reasons.append(f'Not opened against {base}.')
    return reasons


def command_check(args):
    pull = api(f'repos/{args.repository}/pulls/{args.number}')
    if pull['state'] != 'open':
        output(verdict='closed')
        return
    head = pull['head']['sha']
    result = {'verdict': 'failed', 'reasons': check_origin(pull, args.repository, args.base, args.branch), 'counts': {}}
    if not result['reasons']:
        # the base commit of the pull request only follows pushes on its own branch
        tip = api(f'repos/{args.repository}/commits/{args.base}')['sha']
        compared = api(f'repos/{args.repository}/compare/{tip}...{head}?per_page=1')
        fork = compared['merge_base_commit']['sha']
        with tempfile.TemporaryDirectory() as git_dir:
            subprocess.run(['git', 'init', '--quiet', '--bare', git_dir], check=True)
            # objects only: nothing of the pull request is ever checked out
            run_git(
                git_dir, 'fetch', '--quiet', f"--depth={compared['ahead_by'] + 1}", '--no-tags',
                f'https://github.com/{args.repository}.git', head
            )
            run_git(
                git_dir, 'fetch', '--quiet', '--depth=1', '--no-tags',
                f'https://github.com/{args.repository}.git', tip
            )
            result = check_translations(git_dir, fork, head, args.path, limits_of(args))
            moved = both_changed(git_dir, fork, head, tip)
            if moved:
                # what the merge would give has not been checked
                result['reasons'] += [f'{excerpt(path, 120)}: also changed on {args.base} since.' for path in moved]
                if result['verdict'] == 'ok':
                    result['verdict'] = 'review'
    summary(
        f"### Weblate pull request #{args.number}: {result['verdict']}\n\n"
        f"Commit {head}, {json.dumps(result['counts'])}\n\n```\n{report(result['reasons'])}\n```"
    )
    output(sha=head, verdict=result['verdict'], reasons=json.dumps(report(result['reasons'])))


def command_merge(args):
    """Approve the checked commit and merge it; the rules of the branch still apply"""
    pull_path = f'repos/{args.repository}/pulls/{args.number}'
    reviews = api(f'{pull_path}/reviews?per_page=100', paginate=True)
    if not any(
        review['user'] and review['user']['login'] == args.reviewer
        and review['state'] == 'APPROVED' and review['commit_id'] == args.sha
        for review in reviews
    ):
        api(f'{pull_path}/reviews', 'POST', event='APPROVE', commit_id=args.sha)

    message = ''
    attempts, waited = 0, 0
    while attempts < 4 and waited < args.wait * 60:
        # GitHub takes a while to know a pull request can be merged
        delay = 15 if message else 5
        time.sleep(delay)
        waited += delay
        try:
            api(f'{pull_path}/merge', 'PUT', sha=args.sha, merge_method=args.method)
            summary(f'Merged at {args.sha}.')
            output(result='merged')
            return
        except GitHubError as error:
            message = str(error)
            print(message, file=sys.stderr)
        # a check the branch requires may still run: try again until it ends
        if not PENDING_CHECK.search(message):
            attempts += 1
        pull = api(pull_path)
        if pull['state'] != 'open' or pull['head']['sha'] != args.sha:
            # closed, or pushed again: the next run takes care of it
            summary('The pull request has changed since the check, nothing merged.')
            output(result='superseded')
            return
    summary(f'Merge refused: {excerpt(message, 300)}')
    output(result='refused', reasons=json.dumps(excerpt(message, 300)))


# --- mails

def last_state(comments):
    """Last state written by the workflow: state, commit, comment. Anybody can write a marker"""
    for comment in reversed(comments):
        found = MARKER.search(comment['body'] or '')
        if found and comment['user'] and comment['user']['login'] == COMMENTER:
            return found.group(1), found.group(2), comment
    return None, None, None


def send_mail(repository, number, state, reasons, run_url):
    missing = [name for name in ('SMTP_HOST', 'SMTP_USER', 'SMTP_PASSWORD', 'MAIL_TO') if not os.environ.get(name)]
    if missing:
        raise SystemExit(f"No mail sent, missing secrets: {', '.join(missing)}")
    message = EmailMessage()
    sender = os.environ.get('MAIL_FROM') or os.environ['SMTP_USER']
    message['From'] = formataddr(('Galette Weblate', sender))
    message['To'] = os.environ['MAIL_TO']
    message['Subject'] = f"{SUBJECT} {repository.split('/')[-1]} #{number}: {STATES[state]}"
    message['Date'] = formatdate()
    message['Message-ID'] = make_msgid(domain=sender.rpartition('@')[2])
    message['Auto-Submitted'] = 'auto-generated'
    message.set_content(
        f'Weblate pull request #{number} of {repository}: {STATES[state]}.\n\n'
        f'https://github.com/{repository}/pull/{number}\n\n'
        + (f'{reasons}\n\n' if reasons else '')
        + (f'Run: {run_url}\n\n' if run_url else '')
        + 'No other mail will be sent as long as the state is the same.\n'
    )
    port = int(os.environ.get('SMTP_PORT') or 465)
    # smtplib checks no certificate by itself
    context = ssl.create_default_context()
    if port == 465:
        server = smtplib.SMTP_SSL(os.environ['SMTP_HOST'], port, timeout=30, context=context)
    else:
        server = smtplib.SMTP(os.environ['SMTP_HOST'], port, timeout=30)
    with server:
        if port != 465:
            server.starttls(context=context)
        server.login(os.environ['SMTP_USER'], os.environ['SMTP_PASSWORD'])
        server.send_message(message)


def notify(args, number, state, sha, reasons):
    """
    Mail when the state changes, and keep it with the checked commit

    The comment always tells about the last commit, even without a new mail.
    It is written after the mail: a mail that failed is tried again next time.
    """
    comments = api(f'repos/{args.repository}/issues/{number}/comments?per_page=100', paginate=True)
    previous, _, comment = last_state(comments)
    body = f'<!-- weblate-merge: {state} {sha} -->\n{STATES[state][0].upper()}{STATES[state][1:]} ({sha[:9]}).'
    if reasons:
        body += f'\n\n```\n{reasons}\n```'

    if args.dry_run:
        done = 'no new mail' if previous == state else 'a mail would be sent'
        summary(f'Dry run: {done} for #{number}, "{state}".')
        return
    if previous == state:
        summary(f'#{number} is still "{state}", no mail.')
    else:
        send_mail(args.repository, number, state, reasons, args.run_url)
        summary(f'Mail sent for #{number}, "{state}".')
    if comment is None:
        api(f'repos/{args.repository}/issues/{number}/comments', 'POST', body=body)
    elif comment['body'] != body:
        api(f"repos/{args.repository}/issues/comments/{comment['id']}", 'PATCH', body=body)


def command_notify(args):
    state = {'failed': 'failed', 'review': 'review', 'ok': 'refused'}.get(args.verdict, 'error')
    if state == 'refused' and args.result != 'refused':
        # approval or merge step broken
        state = 'error'
    pull = api(f'repos/{args.repository}/pulls/{args.number}')
    if pull['state'] != 'open':
        print('Not open any more, no mail.')
        return
    reasons = json.loads(os.environ.get('REASONS') or '""')
    # no checked commit when the check broke down
    notify(args, args.number, state, args.sha or pull['head']['sha'], reasons)


def last_push(repository, branch):
    pushes = api(f'repos/{repository}/activity?ref=refs/heads/{branch}&per_page=1')
    return datetime.fromisoformat(pushes[0]['timestamp']) if pushes else None


def next_run(args, workflow, since):
    """First run of a workflow that went to its end on the base branch since a date"""
    path = (
        f'repos/{args.repository}/actions/workflows/{workflow}/runs'
        f'?event=push&branch={args.base}&created=%3E%3D{since}&per_page=100'
    )
    # last runs come first: start from the last page
    page = max(1, -(-api(path)['total_count'] // 100))
    while page > 0:
        for run in reversed(api(f'{path}&page={page}')['workflow_runs']):
            if run['conclusion'] not in (None, 'cancelled'):
                return run
        page -= 1
    return None


def base_runs(args, pull):
    """
    Runs of the base branch that tell about a merged pull request

    A run cancelled by the next push is replaced with the first one of the same
    workflow that went to its end since.
    """
    path = f"repos/{args.repository}/actions/runs?event=push&per_page=100&head_sha={pull['merge_commit_sha']}"
    runs = [run for run in api(path)['workflow_runs'] if run['head_branch'] == args.base]
    cancelled = {run['workflow_id'] for run in runs if run['conclusion'] == 'cancelled'}
    found = {run['workflow_id']: run for run in runs if run['conclusion'] not in (None, 'cancelled')}
    for workflow in cancelled - found.keys():
        run = next_run(args, workflow, pull['merged_at'])
        if run:
            found[workflow] = run
    return list(found.values())


def watch_merged(args, owner):
    """
    Mail about the merged pull requests whose merge commit fails on the base branch

    Tests read some translations, and nobody is told about the runs of a push
    made by an application.
    """
    limit = datetime.now(timezone.utc) - timedelta(days=args.merged_days)
    pulls = api(
        f'repos/{args.repository}/pulls?state=closed&base={args.base}&head={owner}:{args.branch}'
        '&sort=updated&direction=desc&per_page=50'
    )
    merged = [
        pull for pull in pulls
        if pull['user']['login'] == AUTHOR and pull['merged_at']
        and datetime.fromisoformat(pull['merged_at']) >= limit
    ]
    # last merged first: a run several pull requests share is told once, on the closest one
    told = set()
    for pull in sorted(merged, key=lambda pull: pull['merged_at'], reverse=True):
        failed = [
            run for run in base_runs(args, pull)
            if run['conclusion'] in ('failure', 'timed_out', 'startup_failure') and run['id'] not in told
        ]
        if failed:
            told |= {run['id'] for run in failed}
            reasons = report([f"{run['name']}: {run['html_url']}" for run in failed])
            notify(args, pull['number'], 'broken', pull['merge_commit_sha'], reasons)


def command_watch(args):
    limit = datetime.now(timezone.utc) - timedelta(hours=args.hours)
    owner = args.repository.split('/')[0]
    pulls = api(
        f'repos/{args.repository}/pulls?state=open&per_page=100&head={owner}:{args.branch}', paginate=True
    )
    for pull in pulls:
        if pull['user']['login'] != AUTHOR:
            continue
        comments = api(f"repos/{args.repository}/issues/{pull['number']}/comments?per_page=100", paginate=True)
        head = pull['head']['sha']
        if last_state(comments)[1] == head:
            # this commit has its verdict
            continue
        pushed = last_push(args.repository, args.branch) or datetime.fromisoformat(pull['created_at'])
        if pushed <= limit:
            notify(args, pull['number'], 'stalled', head, '')

    watch_merged(args, owner)


def limits_of(args):
    return {'new': args.max_new, 'rewritten': args.max_rewritten, 'unfuzzied': args.max_unfuzzied}


def main():
    parser = argparse.ArgumentParser(description='Merge the pull requests of Weblate')
    commands = parser.add_subparsers(required=True)

    def command(name, function, number=True):
        sub = commands.add_parser(name)
        sub.set_defaults(function=function)
        sub.add_argument('--repository', required=True)
        if number:
            sub.add_argument('--number', type=int, required=True)
        return sub

    sub = command('check', command_check)
    sub.add_argument('--branch', required=True)
    sub.add_argument('--base', required=True)
    sub.add_argument('--path', required=True)
    sub.add_argument('--max-new', type=int, required=True)
    sub.add_argument('--max-rewritten', type=int, required=True)
    sub.add_argument('--max-unfuzzied', type=int, required=True)

    sub = command('merge', command_merge)
    sub.add_argument('--sha', required=True)
    sub.add_argument('--reviewer', required=True)
    sub.add_argument('--method', default='rebase', choices=['rebase', 'squash'])
    sub.add_argument('--wait', type=int, default=20, help='minutes to wait for the required checks')

    sub = command('notify', command_notify)
    sub.add_argument('--verdict', default='')
    sub.add_argument('--sha', default='')
    sub.add_argument('--result', default='')
    sub.add_argument('--run-url', default='')
    sub.add_argument('--dry-run', action='store_true')

    sub = command('watch', command_watch, number=False)
    sub.add_argument('--branch', required=True)
    sub.add_argument('--base', default='develop')
    sub.add_argument('--hours', type=int, default=24)
    sub.add_argument('--merged-days', type=int, default=7)
    sub.add_argument('--run-url', default='')
    sub.add_argument('--dry-run', action='store_true')

    args = parser.parse_args()
    args.function(args)


if __name__ == '__main__':
    main()
