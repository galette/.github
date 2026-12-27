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
    watch   mail about pull requests left open without any verdict

The content of a pull request is not trusted: "check" only reads it as data,
from git objects, and needs neither token nor secret. msgfmt compiles both
sides, then the MO files are compared: what is checked is what users get.
"""

import argparse
import fnmatch
import json
import os
import re
import smtplib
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
MARKER = re.compile(r'<!-- weblate-merge: ([a-z-]+) -->')
SUBJECT = '[Galette Weblate]'

STATES = {
    'failed': 'the check of translations has failed',
    'review': 'translations need a look before merging',
    'refused': 'GitHub refused the merge',
    'error': 'the workflow broke down',
    'stalled': 'no verdict, the workflow may not run any more',
}

MAX_SIZE = 5 * 1024 * 1024
MAX_REASONS = 30

TAG = re.compile(r'<\s*[/!?]?\s*[a-z][^<>]*>?', re.I)
ENTITY = re.compile(r'&(?:#x?[0-9a-f]+|lt|gt|quot|apos|colon|tab|newline|sol|lpar|rpar);?', re.I)
LINK = re.compile(
    r'(?:[a-z][a-z0-9+.-]*:)?//[^\s"\'<>()]+'
    r'|\b(?:javascript|vbscript|data|mailto|tel):[^\s"\'<>()]+'
    r'|\bwww\.[^\s"\'<>()]+'
    r'|[\w.+-]+@[\w-]+(?:\.[\w-]+)+'
    r'|\b(?:[a-z0-9-]+\.)+(?:com|net|org|info|biz|io|co|eu|fr|de|es|it|ru|uk|br|pt|si|se|no|top|xyz|site|online|shop|app|dev)\b',
    re.I
)


class CheckError(Exception):
    """Something that forbids the merge"""


# --- translations

def run_git(git_dir, *args):
    return subprocess.run(
        ['git', '--git-dir', git_dir, *args], check=True, capture_output=True, timeout=120
    ).stdout


def compile_po(content, *options):
    """Compile a PO file, and get its messages: {(context +) source: translation}"""
    with tempfile.TemporaryDirectory() as tmp:
        target = os.path.join(tmp, 'messages.mo')
        done = subprocess.run(
            ['msgfmt', *options, '-o', target, '-'], input=content, capture_output=True, timeout=120,
            env={**os.environ, 'LC_ALL': 'C.UTF-8', 'LANGUAGE': 'C'}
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
    messages.pop('', None)
    return messages


def pot_sources(content):
    """Source strings of a POT file"""
    filled = subprocess.run(['msgen', '-'], input=content, capture_output=True, timeout=120, check=True)
    return set(compile_po(filled.stdout))


def added_markup(source, translation):
    """Tags, entities and links of a translation its source string does not have"""
    source = source.split('\x04')[-1]
    found = set()
    for pattern in (TAG, ENTITY, LINK):
        def items(text, pattern=pattern):
            found = (re.sub(r'\s+', ' ', match.group(0)).lower() for match in pattern.finditer(text))
            # <br/> is the same as <br>, and a link may end a sentence
            return {re.sub(r' ?/>$', '>', item).rstrip('.,;:!? ') for item in found}
        found |= items(translation) - items(source)
    return sorted(found)


def excerpt(text, length=80):
    """One printable line, for reports"""
    text = text.split('\x04')[-1].replace('\x00', ' / ')
    text = ''.join(char if char.isprintable() else ' ' for char in text).replace('`', "'")
    return text if len(text) <= length else text[:length - 1] + '…'


def find_pot(git_dir, base, path):
    """POT file of a PO file, as it is on the base: galette_fr.po -> galette.pot"""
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


def read_blob(git_dir, blob):
    if int(run_git(git_dir, 'cat-file', '-s', blob)) > MAX_SIZE:
        raise CheckError('file is too big')
    return run_git(git_dir, 'cat-file', 'blob', blob)


def check_translations(git_dir, base, head, pattern, limits):
    """Verdict on the changes between two commits: ok, review or failed"""
    failures, reviews = [], []
    counts = Counter(new=0, rewritten=0, unfuzzied=0)
    files = list(changed_files(git_dir, base, head))
    if not files:
        failures.append('No change found.')

    pots = {}
    for status, mode, old, new, path in files:
        name = excerpt(path, 120)
        # fnmatch "*" goes through "/"
        if not fnmatch.fnmatchcase(path, pattern) or path.count('/') != pattern.count('/'):
            failures.append(f'{name}: not a translation file.')
            continue
        if status not in ('A', 'M') or mode != '100644':
            failures.append(f'{name}: removed, or not a regular file any more.')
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
            pots[pot] = pot_sources(run_git(git_dir, 'cat-file', 'blob', f'{base}:{pot}'))

        for source, text in after.items():
            if before.get(source) == text:
                continue
            counts['rewritten' if source in before else 'new'] += 1
            if fuzzy.get(source) == text:
                counts['unfuzzied'] += 1
            if source not in pots[pot]:
                reviews.append(f'{name}: unknown source string "{excerpt(source)}".')
            markup = added_markup(source, text)
            if markup:
                reviews.append(
                    f'{name}: {excerpt(", ".join(markup), 200)} added in the translation of "{excerpt(source)}".'
                )
        # erased while the source string is still there
        counts['rewritten'] += sum(1 for source in before if source not in after and source in pots[pot])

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
        compared = api(f"repos/{args.repository}/compare/{pull['base']['sha']}...{head}?per_page=1")
        fork = compared['merge_base_commit']['sha']
        with tempfile.TemporaryDirectory() as git_dir:
            subprocess.run(['git', 'init', '--quiet', '--bare', git_dir], check=True)
            # objects only: nothing of the pull request is ever checked out
            run_git(
                git_dir, 'fetch', '--quiet', '--depth=1', '--no-tags',
                f'https://github.com/{args.repository}.git', fork, head
            )
            result = check_translations(git_dir, fork, head, args.path, limits_of(args))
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
    for attempt in range(4):
        # GitHub takes a while to know a pull request can be merged
        time.sleep(5 if attempt == 0 else 15)
        try:
            api(f'{pull_path}/merge', 'PUT', sha=args.sha, merge_method=args.method)
            summary(f'Merged at {args.sha}.')
            output(result='merged')
            return
        except GitHubError as error:
            message = str(error)
            print(message, file=sys.stderr)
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
    """Last state written by the workflow, with its comment; anybody can write a marker"""
    for comment in reversed(comments):
        found = MARKER.search(comment['body'] or '')
        if found and comment['user'] and comment['user']['login'] == COMMENTER:
            return found.group(1), comment['id']
    return None, None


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
        f'The Weblate pull request #{number} of {repository} has not been merged: {STATES[state]}.\n\n'
        f'https://github.com/{repository}/pull/{number}\n\n'
        + (f'{reasons}\n\n' if reasons else '')
        + (f'Run: {run_url}\n\n' if run_url else '')
        + 'No other mail will be sent as long as the state is the same.\n'
    )
    port = int(os.environ.get('SMTP_PORT') or 465)
    if port == 465:
        server = smtplib.SMTP_SSL(os.environ['SMTP_HOST'], port, timeout=30)
    else:
        server = smtplib.SMTP(os.environ['SMTP_HOST'], port, timeout=30)
    with server:
        if port != 465:
            server.starttls()
        server.login(os.environ['SMTP_USER'], os.environ['SMTP_PASSWORD'])
        server.send_message(message)


def notify(args, number, state, reasons):
    """Mail, then keep the state: a mail that failed is tried again next time"""
    comments = api(f'repos/{args.repository}/issues/{number}/comments?per_page=100', paginate=True)
    previous, comment = last_state(comments)
    if previous == state:
        print(f'#{number} is still "{state}", no mail.')
        return
    if args.dry_run:
        summary(f'Dry run: a mail would be sent for #{number}, "{state}".')
        return
    send_mail(args.repository, number, state, reasons, args.run_url)
    body = f'<!-- weblate-merge: {state} -->\nNot merged automatically: {STATES[state]}.'
    if reasons:
        body += f'\n\n```\n{reasons}\n```'
    if comment:
        api(f'repos/{args.repository}/issues/comments/{comment}', 'PATCH', body=body)
    else:
        api(f'repos/{args.repository}/issues/{number}/comments', 'POST', body=body)
    summary(f'Mail sent for #{number}, "{state}".')


def command_notify(args):
    state = {'failed': 'failed', 'review': 'review', 'ok': 'refused'}.get(args.verdict, 'error')
    if state == 'refused' and args.result != 'refused':
        # approval or merge step broken
        state = 'error'
    if api(f'repos/{args.repository}/pulls/{args.number}')['state'] != 'open':
        print('Not open any more, no mail.')
        return
    reasons = json.loads(os.environ.get('REASONS') or '""')
    notify(args, args.number, state, reasons)


def command_watch(args):
    limit = datetime.now(timezone.utc) - timedelta(hours=args.hours)
    owner = args.repository.split('/')[0]
    pulls = api(
        f'repos/{args.repository}/pulls?state=open&per_page=100&head={owner}:{args.branch}', paginate=True
    )
    for pull in pulls:
        if pull['user']['login'] != AUTHOR or datetime.fromisoformat(pull['created_at']) > limit:
            continue
        comments = api(f"repos/{args.repository}/issues/{pull['number']}/comments?per_page=100", paginate=True)
        # any state means that a mail has been sent already
        if last_state(comments)[0] is None:
            notify(args, pull['number'], 'stalled', '')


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

    sub = command('notify', command_notify)
    sub.add_argument('--verdict', default='')
    sub.add_argument('--result', default='')
    sub.add_argument('--run-url', default='')
    sub.add_argument('--dry-run', action='store_true')

    sub = command('watch', command_watch, number=False)
    sub.add_argument('--branch', required=True)
    sub.add_argument('--hours', type=int, default=24)
    sub.add_argument('--run-url', default='')
    sub.add_argument('--dry-run', action='store_true')

    args = parser.parse_args()
    args.function(args)


if __name__ == '__main__':
    main()
