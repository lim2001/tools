#!/usr/bin/env python3
"""Check matching against an independent greedy reference; no user history needed."""
import os
from pathlib import Path
import random
import shlex
import subprocess
import tempfile
import time

PLUGIN = Path(__file__).resolve().parents[1] / 'easyCmd.zsh'


def reference(history, query, fuzzy_max=4, loose_limit=40, min_len=2):
    query = query.strip()
    if not query or any(ord(c) < 32 or ord(c) == 127 for c in query):
        return []
    result, checked, loose = [], 0, 0
    for candidate in history:
        positions, start = [], 0
        for char in query:
            pos = candidate.find(char, start)
            if pos < 0:
                break
            positions.append(pos)
            start = pos + 1
        else:
            if len(query.split()) > 1 or query in candidate:
                result.append(candidate)
            elif len(query) >= min_len and loose < fuzzy_max:
                checked += 1
                if checked <= loose_limit and positions[-1] - positions[0] + 1 <= len(query) + 3:
                    result.append(candidate)
                    loose += 1
    return result


def check(history, queries, settings=(4, 40, 2), timeout=15):
    fuzzy_max, loose_limit, min_len = settings
    quote = shlex.quote
    script = f'''
source {quote(str(PLUGIN))}
EASYCMD_FUZZY_MAX={fuzzy_max}
EASYCMD_LOOSE_LIMIT={loose_limit}
EASYCMD_FUZZY_MIN_LEN={min_len}
_easyCmd_cache=({' '.join(map(quote, history))})
typeset -a queries=({' '.join(map(quote, queries))})
typeset -A indices
typeset -a result
for ((i=1;i<=${{#_easyCmd_cache}};++i)); do indices[${{_easyCmd_cache[i]}}]=$i; done
for query in "${{queries[@]}}"; do
  _easyCmd_build "$query"
  result=()
  for candidate in "${{_easyCmd_result[@]}}"; do result+=(${{indices[$candidate]}}); done
  print -r -- "${{(j:,:)result}}"
done
'''
    with tempfile.TemporaryDirectory(prefix='easyCmd-match-') as tmp:
        path = Path(tmp) / 'test.zsh'
        path.write_text(script)
        start = time.monotonic()
        proc = subprocess.run(['zsh', '-dfi', str(path)], capture_output=True, text=True,
                              env={'HOME': tmp, 'ZDOTDIR': tmp, 'PATH': os.defpath,
                                   'TERM': 'xterm-256color', 'LC_ALL': 'C.UTF-8'},
                              timeout=timeout, check=True)
        elapsed = time.monotonic() - start
    assert not proc.stderr, proc.stderr
    rows = proc.stdout.splitlines()
    assert len(rows) == len(queries), (len(rows), len(queries))
    for query, row in zip(queries, rows):
        actual = [history[int(i)-1] for i in row.split(',') if i]
        expected = reference(history, query, *settings)
        assert actual == expected, (query, actual, expected)
    return elapsed


def main():
    rng = random.Random(3109)
    alphabet = 'ab []^!-\\*?()#~|$中文🙂'
    queries = ['', 'a', 'ab', 'a b', '[]', 'a[', 'a]', '你好', '中 文', 'a**b',
               '  ab  ', '\t', 'a\nb', 'a\x7fb'] + list(alphabet)
    history = ['ab-latest', 'a-long-gap-b', 'aXb', 'a*b', 'ab-oldest',
               '你好 世界', '你 好', 'a$()b', '\\[', '\\]', '\\*', '\\?', '\\^']
    history += [''.join(rng.choices(alphabet, k=24)) for _ in range(250)]
    queries += [''.join(rng.choices(alphabet, k=rng.randint(1, 6))) for _ in range(350)]
    # Include successful mixed literal queries, not only random non-matches.
    queries += [c[2:7] for c in history[13:]]
    history = list(dict.fromkeys(history))
    count = 0
    for settings in [(4, 40, 2), (0, 40, 2), (2, 1, 2), (4, 0, 2), (8, 80, 4)]:
        check(history, queries, settings)
        count += len(queries)
    # Repeated query letters formerly made wildcard matching backtrack heavily.
    # Keep exact, loose and non-matches together, including a missing final letter.
    repeated = ['a' * 600 + 'b', 'aX' * 300 + 'b', 'b' + 'a' * 600]
    repeated += [str(i) + 'a' * 600 + 'c' for i in range(2500)]
    elapsed = check(repeated, ['a' * 30 + 'b', 'a' * 30 + 'z'], timeout=5)
    print(f'PASS {count + 2} reference comparisons; repeated-letter stress {elapsed:.3f}s')


if __name__ == '__main__':
    main()
