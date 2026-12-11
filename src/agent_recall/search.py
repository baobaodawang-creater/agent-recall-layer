#!/usr/bin/env python3
"""Literal multi-keyword search across the archive and raw host transcripts.

    agent-recall-search [--only group1,group2] <keyword> [more keywords ...]

All keywords must appear in a file (AND, case-insensitive, fixed strings). Uses
ripgrep (`rg`) in parallel per configured group and prints matching file paths
only: raw transcripts may contain material excluded from automatic recall, so
content is never printed.
"""
import concurrent.futures
import os
import shutil
import subprocess
import sys

from .config import CONFIG
from .privacy import forbidden, safe_path


def search_group(label, roots, pattern, keywords):
    roots = [str(p) for p in roots if p.exists()]
    if not roots:
        return label, [], False
    command = ['rg', '-l', '-0', '-i', '-F', '--hidden', '--no-ignore', '--threads', '4',
               '-g', pattern, '-g', '!**/subagents/**', '-g', '!**/workflows/**',
               '-g', '!**/*_sidecar.md', '-g', '!**/*.bak*']
    result = subprocess.run(command + ['--', keywords[0], *roots], capture_output=True)
    if result.returncode not in (0, 1):
        return label, [], True
    files = [os.fsdecode(p) for p in result.stdout.split(b'\0') if p and safe_path(os.fsdecode(p))]
    for word in keywords[1:]:
        if not files:
            break
        result = subprocess.run(['rg', '-l', '-0', '-i', '-F', '--', word, *files], capture_output=True)
        if result.returncode not in (0, 1):
            return label, [], True
        files = [os.fsdecode(p) for p in result.stdout.split(b'\0') if p]
    return label, sorted(files), False


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    usage = 'usage: agent-recall-search [--only group1,group2] <keyword> [more keywords ...]'
    args = list(argv)
    only = None
    for i, a in enumerate(list(args)):
        if a.startswith('--only'):
            value = a.split('=', 1)[1] if '=' in a else (args[i + 1] if i + 1 < len(args) else '')
            only = {w.strip().lower() for w in value.split(',') if w.strip()}
            args = [x for j, x in enumerate(args) if j != i and not ('=' not in a and j == i + 1)]
            break
    if not args:
        print(usage)
        return 2
    if shutil.which('rg') is None:
        print('ripgrep (rg) is required but was not found on PATH.', file=sys.stderr)
        return 2
    keywords = sorted(args, key=len, reverse=True)
    if any(forbidden(word) for word in keywords):
        print('This topic is excluded from shared search output.')
        return 0
    groups = CONFIG['search_groups']
    if only is not None:
        groups = [g for g in groups if g[0].lower() in only]
    found, failed = False, False
    with concurrent.futures.ThreadPoolExecutor(max_workers=7) as pool:
        futures = [pool.submit(search_group, label, roots, pat, keywords) for label, roots, pat in groups]
        for future in futures:
            label, paths, error = future.result()
            print('== ' + label)
            failed |= error
            for path in paths:
                found = True
                print('  ' + path)
    if failed:
        print('Some sources could not be read; the search is incomplete.', file=sys.stderr)
        return 2
    if not found:
        print('All sources above were searched; no file contains every keyword.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
