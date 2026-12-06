#!/usr/bin/env python3
"""Write chsrc's selected mirrors to config.yaml in the current directory."""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

GROUP = re.compile(r"consists of the following (\d+) sub dishes")
ALIAS = re.compile(r"[\w.+-]+(?:/[\w.+-]+)*", re.ASCII)
SOURCE = re.compile(r"^[ \t]*(\S+)[ \t]+(?:[^\r\n]*?[ \t]+)?(https?://\S+)", re.M)
WINNER = re.compile(r"^\s*URL of above source:\s*(https?://\S+)\s*$", re.M)
ROW = re.compile(r"^\s*-\s+(.+?)\s+\[(?:accurate|rough)\]\s+\.\.\.\s+(\d+(?:\.\d+)?)\s+[KMGT]?Byte/s\s*$", re.M)
FILTER = '~m "^(GET|HEAD)$" & !~hq "^(authorization|proxy-authorization|cookie):"'


def log(message):
    print(message, file=sys.stderr)


def run(command, target, env):
    p = subprocess.run(['chsrc', command, '-en', '-no-color', target],
                       env=env, text=True, capture_output=True, timeout=600)
    if p.returncode:
        raise ValueError((p.stderr or p.stdout).strip() or f'exit {p.returncode}')
    return p.stdout + '\n' + p.stderr


def group_members(output):
    match = GROUP.search(output)
    if not match:
        return None
    # chsrc measure prints one slash-separated alias list per child.
    lines = [s.strip() for s in output[match.end():].splitlines()[1:] if s.strip()]
    n = int(match.group(1))
    if len(lines) < n or not all(ALIAS.fullmatch(s) for s in lines[:n]):
        raise ValueError('cannot parse chsrc group members')
    return [s.split('/')[0] for s in lines[:n]]


def probe_speed(url, env):
    result = subprocess.run(
        ['curl', '-q', '-s', '--proto', '=https', '--max-time', '5',
         '--range', '0-65535', '--max-filesize', '1048576', '-o', os.devnull,
         '-w', '%{http_code} %{speed_download}', '--', url],
        env=env, text=True, capture_output=True, timeout=6,
    )
    status, _, speed = result.stdout.partition(' ')
    return float(speed) if result.returncode == 0 and status in ('200', '206') else 0


def select(target, env):
    try:
        output = run('measure', target, env)
    except ValueError as error:
        if 'No curl, unable to measure speed' not in str(error):
            raise
        log(f'{target}: chsrc cannot launch curl; probing listed HTTPS URLs directly')
        output = None
    children = group_members(output) if output is not None else None
    if children is not None:
        return children, None
    sources = SOURCE.findall(run('list', target, env))
    upstream = {url for code, url in sources if code == 'upstream'}
    if len(upstream) != 1:
        raise ValueError('missing or ambiguous upstream URL')
    source = upstream.pop()
    if output is None:
        speeds = {}
        for _, url in sources:
            if url not in speeds and base(url)[0] == 'https':
                speeds[url] = probe_speed(url, env)
        dest = max(speeds, key=speeds.get, default=None)
        if dest is None or speeds[dest] <= 0:
            raise ValueError('no listed HTTPS URL passed the direct probe')
    else:
        winner = WINNER.search(output)
        if not winner:
            raise ValueError('no selected mirror URL in chsrc measure output')
        dest = winner.group(1)
    if source.rstrip('/') == dest.rstrip('/'):
        return [], (source, source)
    if output is None:
        return [], (source, dest)
    # chsrc may rank HTTP error responses by speed; require a successful,
    # positive-speed result for the selected provider, not just any provider.
    name = re.search(r'^\s*FASTEST mirror site:\s*(.+?)\s*$', output, re.M)
    if not name:
        name = re.search(r'^\s*NOTICE\s+mirror site:\s*(.+?)\s+is\s+', output, re.M)
    if not name or not any(n.strip() == name.group(1).strip() and float(v) > 0
                           for n, v in ROW.findall(output)):
        raise ValueError('selected mirror has no confirmed successful speed result')
    # Verify the winner was actually one of the listed source URLs.
    if not any(url == dest for _, url in sources):
        raise ValueError('selected URL is not in source list')
    return [], (source, dest)


def base(url):
    p = urlsplit(url)
    if (p.scheme not in ('http', 'https') or not p.hostname or p.username is not None
            or p.password is not None or p.query or p.fragment or '\\' in url
            or any(c.isspace() for c in url)):
        raise ValueError(f'unsupported base URL: {url}')
    return p.scheme, p.netloc.lower(), p.path.rstrip('/')


def make_rule(source, dest):
    scheme, host, path = base(source)
    ds, dh, dp = base(dest)
    if ds != 'https':
        raise ValueError('refusing a non-HTTPS mirror')
    # Only match the actual source host and path, never a similar hostname.
    regex = r'^https?://' + re.escape(host + path) + r'(?=/|[?#]|$)'
    replacement = f'{ds}://{dh}{dp}'
    parts = (FILTER, regex, replacement)
    delimiter = next((c for c in ';@!%' if all(c not in s for s in parts)), None)
    if delimiter is None:
        raise ValueError('no safe map_remote delimiter')
    return host + path, delimiter + delimiter.join(parts)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('targets', nargs='+', help='chsrc target names')
    args = parser.parse_args()
    if not shutil.which('chsrc') or not shutil.which('curl'):
        parser.error('chsrc and curl must be installed')
    env = {k: v for k, v in os.environ.items()
           if k.lower() not in {'http_proxy', 'https_proxy', 'all_proxy', 'no_proxy'}}
    queue = list(args.targets)
    seen, rules, conflicts = set(), {}, set()
    comments = []
    failed = False
    while queue:
        target = queue.pop(0)
        if target in seen:
            continue
        seen.add(target)
        try:
            log(f'Measuring {target} ...')
            children, mapping = select(target, env)
            queue[0:0] = children
            if mapping is None:
                continue
            if mapping[0] == mapping[1]:
                message = f'{" ".join(target.splitlines())}: upstream won, leaving unchanged'
                log(message)
                comments.append(f'# {message}')
                continue
            key, rule = make_rule(*mapping)
            if key in conflicts or (key in rules and rules[key] != rule):
                rules.pop(key, None)
                conflicts.add(key)
                raise ValueError(f'conflicting mirrors for {key}; rule omitted')
            rules[key] = rule
            log(f'{target}: {mapping[0]} -> {mapping[1]}')
        except (ValueError, subprocess.TimeoutExpired, OSError) as error:
            log(f'{target}: skipped: {error}')
            failed = True
    if not rules and not comments:
        log('No measurement results; config.yaml was not changed')
        return 1
    lines = comments + ['map_remote:' if rules else 'map_remote: []']
    for key in sorted(rules, key=lambda k: (-len(k), k)):
        lines.append('  - ' + json.dumps(rules[key], ensure_ascii=False))
    try:
        with TemporaryDirectory(dir='.') as directory:
            config = Path(directory) / 'config.yaml'
            config.write_text('\n'.join(lines) + '\n', encoding='utf-8')
            config.replace('config.yaml')
    except OSError as error:
        log(f'Cannot write config.yaml: {error}')
        return 1
    log('Wrote config.yaml')
    return int(failed)


if __name__ == '__main__':
    sys.exit(main())
