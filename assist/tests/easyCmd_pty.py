#!/usr/bin/env python3
"""PTY acceptance for easyCmd (requires Python 3, pyte, zsh and oh-my-zsh).

Run: python3 assist/tests/easyCmd_pty.py
Optional: --omz /path/to/oh-my-zsh --plugin /path/to/easyCmd.zsh
Use --double-click-only for double-click cases, --mouse-only for all mouse cases,
--focused for native keys/Enter,
and --history-only for empty-input menus and PageUp/PageDown.
Use --preview-only for gray previews and 10-to-20-row expansion,
or --preserve-only for editing existing input after arrow navigation.
Use --ranking-only for time-first matching and recent-command promotion.
Use --async-only for background refresh and input preservation regressions.
Each child uses an empty environment, a fresh HOME and a private plugin copy.
Only synthetic history is loaded. The PTY and terminal emulator share dimensions.
CPR replies come from the emulator's cursor, with separate no-response cases.
For xterm-generated clicks, pass --xterm-headless /path/to/@xterm/headless.
Raw terminal bytes, screen snapshots and results are kept in /tmp.
"""
import argparse
import base64
import subprocess
from types import SimpleNamespace
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pty
import re
import select
import shutil
import shlex
import signal
import struct
import sys
import tempfile
import termios
import time
import traceback

import pyte
from pyte.graphics import FG_BG_256

HOVER_BG = FG_BG_256[23]
HOVER_FG = FG_BG_256[255]
HOVER_MATCH = FG_BG_256[157]

def contrast(fg, bg):
    def luminance(color):
        rgb = [int(color[i:i+2], 16) / 255 for i in (0, 2, 4)]
        return sum(w * (v / 12.92 if v <= .04045 else ((v + .055) / 1.055) ** 2.4)
                   for w, v in zip((.2126, .7152, .0722), rgb))
    low, high = sorted((luminance(fg), luminance(bg)))
    return (high + .05) / (low + .05)

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--plugin', type=Path, default=Path(__file__).resolve().parents[1] / 'easyCmd.zsh')
parser.add_argument('--omz', type=Path, default=Path.home() / '.oh-my-zsh')
parser.add_argument('--double-click-only', action='store_true', help='only double-click execution regressions')
parser.add_argument('--ranking-only', action='store_true', help='only recency ranking regressions')
parser.add_argument('--async-only', action='store_true', help='only background history refresh regressions')
parser.add_argument('--case', help='only edge cases whose name contains this text')
parser.add_argument('--preserve-only', action='store_true', help='only original input preservation regressions')
parser.add_argument('--preview-only', action='store_true', help='only gray preview and 10-to-20 row expansion cases')
parser.add_argument('--scroll-only', action='store_true', help='only scrolling and live input selection cases')
parser.add_argument('--history-only', action='store_true', help='only empty-input menu and PageUp/PageDown cases')
parser.add_argument('--mouse-only', action='store_true', help='only automatic mouse regressions')
parser.add_argument('--xterm-headless', type=Path, help='optional installed @xterm/headless directory')
parser.add_argument('--focused', action='store_true', help='only native key and Enter selection regressions')
args = parser.parse_args()
PLUGIN = str(args.plugin.resolve())
OMZ = str(args.omz.resolve())
if not Path(OMZ, 'oh-my-zsh.sh').is_file():
    parser.error('--omz must point to oh-my-zsh with vi-mode, autosuggestions and syntax-highlighting')
ARTIFACTS = Path(tempfile.mkdtemp(prefix='easyCmd-pty-'))
print('Evidence: ' + str(ARTIFACTS), flush=True)

class TerminalScreen(pyte.Screen):
    def report_device_status(self, mode, **kwargs):
        if mode == 6 and kwargs.get('private'):
            self.write_process_input(f'\x1b[?{self.cursor.y+1};{self.cursor.x+1}R')
        else:
            super().report_device_status(mode)


class Xterm:
    def __init__(self, cols, rows):
        self.proc = subprocess.Popen(['node', str(Path(__file__).with_name('easyCmd_xterm.cjs')),
                                      str(args.xterm_headless.resolve())],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.state = self.call(op='init', cols=cols, rows=rows)

    def call(self, **request):
        self.proc.stdin.write(json.dumps(request)+'\n')
        self.proc.stdin.flush()
        result=json.loads(self.proc.stdout.readline())
        assert 'error' not in result,result
        self.state=result
        return result

    def close(self):
        self.proc.stdin.close()
        self.proc.wait(timeout=3)


class XtermScreen:
    # Use xterm's own screen and colors as the source of truth: its resize/reflow
    # behavior differs from pyte, so combining one engine's mouse rows with the
    # other's display would produce misleading acceptance results.
    palette = ('black','red','green','brown','blue','magenta','cyan','white',
               'brightblack','brightred','brightgreen','brightbrown',
               'brightblue','brightmagenta','brightcyan','brightwhite')
    blank = pyte.Screen(1,1).default_char

    def update(self, state):
        self.display = state['lines']
        self.cursor = SimpleNamespace(y=state['cursor'][0], x=state['cursor'][1], hidden=state['hidden'])
        self.mode = set()
        if state['mouse'] != 'none': self.mode.add(1000 << 5)
        if state['encoding'] == 'SGR': self.mode.add(1006 << 5)
        def color(n):
            return 'default' if n < 0 else self.palette[n] if n < 16 else FG_BG_256[n] if n < 256 else f'{n:06x}'
        self.buffer = {y: {x: self.blank._replace(data=c[0],fg=color(c[1]),bg=color(c[2]))
                           for x,c in enumerate(row)} for y,row in enumerate(state['cells'])}

    def resize(self, rows, cols):
        pass  # The bridge resizes the actual terminal and returns the resulting screen.


class Session:
    def __init__(self, rc, cols=100, rows=24, plugin=None, cpr=True, terminal_env=None):
        self.home = Path(tempfile.mkdtemp(prefix="case-", dir=ARTIFACTS))
        (self.home / ".zshrc").write_text(rc + r"""
# Wait for ZLE, not a fixed startup delay: Ctrl-C must never interrupt .zshrc.
for map in main viins vicmd; do bindkey -L -M $map > $HOME/$map.before; done
autoload -Uz add-zle-hook-widget
_ec_test_ready() { : > $HOME/ready; }
add-zle-hook-widget line-init _ec_test_ready
""")
        if plugin:
            shutil.copyfile(plugin, self.home / 'easyCmd.zsh')
        self.cols, self.rows = cols, rows
        self.screen = TerminalScreen(cols, rows)
        self.stream = pyte.ByteStream(self.screen)
        self.raw = bytearray()
        self.xterm = Xterm(cols, rows) if args.xterm_headless else None
        self.cpr = cpr
        if self.xterm:
            self.screen = XtermScreen()
            self.screen.update(self.xterm.state)
        pid, fd = pty.fork()
        if pid == 0:
            fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
            env = {"HOME": str(self.home), "ZDOTDIR": str(self.home),
                   "PATH": "/usr/local/bin:/usr/bin:/bin", "TERM": "xterm-256color",
                   "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "SHELL": "/usr/bin/zsh"}
            env.update(terminal_env or {})
            os.execve("/usr/bin/zsh", ["zsh", "-d", "-i"], env)
        self.pid, self.fd = pid, fd
        self.replies = []
        if cpr and not self.xterm:
            self.screen.write_process_input = self.reply
        deadline = time.monotonic() + 10
        while not (self.home/'ready').exists():
            self.read(.05)
            if time.monotonic() > deadline:
                self.close()
                raise AssertionError('shell did not finish initializing')
        self.read(.1)

    def reply(self, data):
        self.replies.append(data)
        os.write(self.fd, data.encode())

    def read(self, duration=.2):
        start = len(self.raw)
        deadline = time.monotonic() + duration
        while time.monotonic() < deadline:
            if select.select([self.fd], [], [], max(0, deadline-time.monotonic()))[0]:
                try:
                    data = os.read(self.fd, 65536)
                except OSError as e:
                    if e.errno == errno.EIO:
                        break
                    raise
                if not data:
                    break
                self.raw.extend(data)
                if not self.xterm:
                    self.stream.feed(data)
                if self.xterm:
                    state=self.xterm.call(op='write',data=base64.b64encode(data).decode())
                    self.screen.update(state)
                    for reply in state['data']:
                        if self.cpr:
                            self.reply(reply)
        return bytes(self.raw[start:])

    def send(self, data, delay=.2):
        os.write(self.fd, data.encode() if isinstance(data, str) else data)
        return self.read(delay)

    def mouse(self, button=0, x=4, y=1, release=False, delay=.2):
        if self.xterm:
            state=self.xterm.call(op='mouse',button=button,x=x,y=y,release=release)
            assert state['sent'] and state['data'], 'terminal did not forward the physical click'
            for data in state['data']:
                os.write(self.fd, data.encode())
        else:
            assert 1000 << 5 in self.screen.mode and 1006 << 5 in self.screen.mode
            os.write(self.fd, f"\x1b[<{button};{x};{y}{'m' if release else 'M'}".encode())
        return self.read(delay)

    def snapshot(self, label):
        result = {"label": label, "cursor": [self.screen.cursor.y, self.screen.cursor.x],
                  "lines": self.screen.display,
                  "cursor_line_foregrounds": [self.screen.buffer[self.screen.cursor.y][x].fg for x in range(self.cols)],
                  "selection_styles": sorted({(cell.fg, cell.bg)
                                              for row in self.screen.buffer.values()
                                              for cell in row.values() if cell.bg == HOVER_BG}),
                  "selected_rows": [y for y in range(self.rows)
                                if any(self.screen.buffer[y][x].bg == HOVER_BG for x in range(self.cols))]}
        (self.home / (label + ".json")).write_text(json.dumps(result, ensure_ascii=False, indent=2))
        return result

    def resize(self, cols, rows):
        self.cols, self.rows = cols, rows
        self.screen.resize(rows, cols)
        if self.xterm:
            self.screen.update(self.xterm.call(op='resize',cols=cols,rows=rows))
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        os.kill(self.pid, signal.SIGWINCH)
        self.read(.3)

    def close(self):
        (self.home / "terminal.raw").write_bytes(self.raw)
        os.kill(self.pid, signal.SIGTERM)
        os.close(self.fd)
        os.waitpid(self.pid, 0)
        if self.xterm:
            self.xterm.close()



BASE = r'''
HISTFILE=$HOME/history
HISTSIZE=10000
SAVEHIST=0
KEYTIMEOUT=10
autoload -Uz compinit
compinit -d $HOME/zcompdump
zmodload zsh/complist
zstyle ':completion:*' menu select
record() { print -r -- "$*" >> $HOME/executed; }
for n in {01..15}; do print -s -- "record MANUAL-$n"; done
for n in {01..15}; do print -s -- "echo sample-$n"; done
print -s -- 'echo 中文测试'
print -s -- 'echo 中文百分号%测试'
print -s -- 'echo aVeryLongHistoricalArgumentWithNoSpacesToTestWrapping01234567890123456789012345678901234567890123456789012345678901234567890123456789'
mkdir -p $HOME/completion
touch $HOME/completion/alpha $HOME/completion/alpine
cd $HOME/completion
probe() {
  print -r -- "$POSTDISPLAY" > $HOME/postdisplay
  print -r -- "$CURSOR" "$KEYMAP" "$_easyCmd_hover" "${#_easyCmd_shown}" "$COLUMNS" "$LINES" > $HOME/state
  print -rl -- "${region_highlight[@]}" > $HOME/highlights
  bindkey -L -M main > $HOME/main.after
  bindkey -L -M viins > $HOME/viins.after
  bindkey -L -M vicmd > $HOME/vicmd.after
  print -r -- "$BUFFER" > $HOME/buffer
}
zle -N _ec_probe probe
bindkey -M main '^X?' _ec_probe
bindkey -M viins '^X?' _ec_probe
bindkey -M vicmd '^X?' _ec_probe
bindkey -L -M main > $HOME/main.before
bindkey -L -M viins > $HOME/viins.before
bindkey -L -M vicmd > $HOME/vicmd.before
source $HOME/easyCmd.zsh
'''


def config(mode, extra='', *, native_prompt=False):
    if mode == 'omz':
        start = f'''ZSH={shlex.quote(OMZ)}
ZSH_CACHE_DIR=$HOME/cache
ZSH_COMPDUMP=$HOME/zcompdump
DISABLE_AUTO_UPDATE=true
zstyle ':omz:update' mode disabled
ZSH_THEME=ys
plugins=(git vi-mode zsh-autosuggestions zsh-syntax-highlighting)
source $ZSH/oh-my-zsh.sh
'''
    else:
        start = 'bindkey -' + ('v' if mode == 'vi' else 'e') + '\n'
    return start + BASE + ("\n" if native_prompt else "\nPROMPT='hf> '\nRPROMPT=''\n") + extra


def probe(s):
    target=s.home/'buffer'
    previous=target.stat().st_mtime_ns if target.exists() else 0
    s.send(b'\x18?', .005)
    deadline=time.monotonic()+3
    while time.monotonic()<deadline:
        if target.exists() and target.stat().st_mtime_ns>previous:
            s.read(.15)
            return target.read_text().removesuffix('\n')
        s.read(.005)
    raise AssertionError('probe timed out')


def listed(s):
    return [(y, line.rstrip()) for y, line in enumerate(s.screen.display) if re.match(r'^(?: [0-9]|[1-9]\d) ', line)]


def clean(s, data):
    # In native menu-select the first Ctrl-C cancels completion, restoring the
    # original input. Wait for an actual new ZLE line before typing the next case.
    ready = s.home / 'ready'
    previous = ready.stat().st_mtime_ns
    s.send(b'\x03', .08)
    if ready.stat().st_mtime_ns == previous:
        s.send(b'\x03', .08)
    deadline = time.monotonic() + 3
    while ready.stat().st_mtime_ns == previous:
        assert time.monotonic() < deadline, 'Ctrl-C did not start a fresh input line'
        s.read(.02)
    s.send(data, .15)


def check_hover(s, idx):
    rows = listed(s)
    assert len(rows) == 10, rows
    selected = [y for y in range(s.rows) if any(c.bg == HOVER_BG for c in s.screen.buffer[y].values())]
    assert selected == [rows[idx-1][0]], (idx, selected, rows)
    y = selected[0]
    cells = [s.screen.buffer[y][x] for x in range(len(rows[idx-1][1]))]
    glyphs = [cell for cell in cells if cell.data.strip()]
    assert {cell.fg for cell in glyphs} == {HOVER_FG, HOVER_MATCH}, glyphs
    assert all(contrast(cell.fg, cell.bg) >= 4.5 for cell in glyphs), 'low contrast selected text'
    assert all(s.screen.buffer[row][x].bg == 'default'
               for row, _ in rows if row != y for x in range(s.cols-1)), 'stale selection background'
    assert all(s.screen.buffer[y][x].bg == HOVER_BG for x in range(s.cols-1)), 'hover not full width'


def exercise(mode, cols):
    s = Session(config(mode), cols=cols, plugin=PLUGIN)
    checks = []
    try:
        assert not re.search(rb'(command not found|read-only|bad pattern|parse error|maximum nested|incompatible keymap)', s.raw), bytes(s.raw)
        s.send('record MANUAL')
        assert probe(s) == 'record MANUAL'
        state = (s.home/'state').read_text().split()
        assert state[-2:] == [str(cols), '24'], state
        checks.append('pty and pyte dimensions agree; no first printable key lost')
        assert not s.snapshot('unselected')['selected_rows']
        s.send(b'\x1b[B', .12)
        check_hover(s, 1)
        before = listed(s)
        cursor = (s.screen.cursor.y, s.screen.cursor.x)
        for idx, key in [(2,b'\x1b[B'),(3,b'\x1b[B'),(2,b'\x1b[A'),(1,b'\x1b[A')]:
            raw = s.send(key, .12)
            check_hover(s, idx)
            assert listed(s) == before, 'candidate list moved before scrolling was needed'
            expected = before[idx-1][1][3:]
            assert probe(s) == 'record MANUAL'
            assert (s.screen.cursor.y, s.screen.cursor.x) == cursor
            assert s.screen.display[s.screen.cursor.y].rstrip() == 'hf> '+expected
            assert s.screen.buffer[s.screen.cursor.y][4+len('record MANUAL')].fg in ('brightblack','808080')
            assert b'\x1b[2J' not in raw and b'\n' not in raw, 'hover cleared/scrolled screen'
        s.snapshot('hover')
        checks.append('CSI arrows preview gray suffix while preserving typed BUFFER and cursor; stable list and readable selection')
        for key, idx in [(b'\x1bOB',2),(b'\x1bOA',1)]:
            s.send(key, .12)
            check_hover(s, idx)
        checks.append('SS3 arrows')
        rows = listed(s)
        assert all(s.screen.buffer[rows[1][0]][x].fg == 'green' for x in range(3,9))
        checks.append('matching characters green')
        executed = rows[2][1][3:].removeprefix('record ') + '\n'
        s.send(b'\x1b[B'*2 + b'\r')
        assert (s.home/'executed').read_text() == executed, (s.home/'executed').read_text()
        assert not listed(s) and not s.snapshot('entered')['selected_rows']
        checks.append('Enter after explicit selection fills and executes selected item exactly once')
        s.send('record MANUAL\r')
        executed += 'MANUAL\n'
        assert (s.home/'executed').read_text() == executed
        assert not listed(s)
        checks.append('Enter without selection still executes typed BUFFER')
        for key, idx in [(b'\t',2),(b'\x1b[C',2),(b'\x1bOC',2)]:
            clean(s, 'record MANUAL')
            expected = listed(s)[idx-1][1][3:]
            s.send(b'\x1b[B'*2, .08)
            s.send(key, .12)
            assert probe(s) == expected, (key, expected, (s.home/'buffer').read_text())
            assert not listed(s)
            assert (s.home/'executed').read_text() == executed
        checks.append('Tab/right fill exact full item, cursor at end, never execute')
        clean(s, 'echo')
        s.send(b'\x07')
        assert probe(s) == 'echo' and not listed(s)
        s.send(' s')
        assert listed(s)
        checks.append('Ctrl-G closes; normal input resumes')
        clean(s, 'echo')
        s.send(b'\x03')
        assert probe(s) == '' and not listed(s)
        s.send('echo s')
        assert listed(s)
        checks.append('Ctrl-C resets and next prompt works')
        clean(s, 'cat al')
        s.send(b'\t\t', .3)
        snap=s.snapshot('completion')
        assert 'alpha' in '\n'.join(snap['lines']) and 'alpine' in '\n'.join(snap['lines']), snap
        s.send(b'\x1b[B\t', .15)
        checks.append('native completion menu and selection')
        clean(s, 'echo')
        s.send(b'\x07')
        if mode == 'omz':
            rawpost=(s.home/'postdisplay')
            buf=probe(s)
            post=rawpost.read_text().removesuffix('\n')
            assert post and '\n' not in post, (buf,post)
            text='\n'.join(s.screen.display)
            assert 'sample-' in text or 'aVeryLong' in text or '中文' in text, text
            s.snapshot('suggestion')
            checks.append('autosuggestion survives list and dismissal')
        clean(s, 'zzzzNoMatch')
        assert not listed(s)
        assert probe(s)=='zzzzNoMatch'
        checks.append('no match leaves no residue')
        clean(s, 'echo 中文')
        assert len(listed(s)) >= 1
        s.snapshot('unicode')
        checks.append('wide characters')
        clean(s, 'echo aVeryLong')
        assert len(listed(s)) == 1
        assert listed(s)[0][1].endswith('…')
        s.send(b'\x1b[B\t')
        assert len(probe(s)) > cols
        checks.append('long candidate clipped by cells; acceptance keeps complete command')
        if mode != 'emacs':
            clean(s, 'echo')
            s.send(b'\x1b', .25)
            assert not listed(s), listed(s)
            assert probe(s) == 'echo'
            assert (s.home/'state').read_text().split()[1] == 'vicmd'
            s.send('iX')
            assert 'X' in probe(s)
            checks.append('Esc retains vi-cmd-mode; i returns to insertion')
        probe(s)
        for keymap in ('main','viins','vicmd'):
            assert (s.home/(keymap+'.before')).read_bytes() == (s.home/(keymap+'.after')).read_bytes(), keymap
        checks.append('main/viins/vicmd bindings byte-for-byte unchanged')
        clean(s, 'record MANUA\x1b[B\t')
        assert probe(s).startswith('record MANUAL')
        assert (s.home/'executed').read_text() == executed
        checks.append('burst input + arrow + Tab uses current query')
        assert b'\x1b[6n' not in s.raw and b'\x1b[?6n' not in s.raw
        assert not re.search(rb'(command not found|read-only|bad pattern|parse error|maximum nested|incompatible keymap)', s.raw)
        checks.append('no DSR, errors, or stray list text in BUFFER')
        return {'mode': mode, 'size': [cols,24], 'pass': True, 'checks': checks, 'artifacts': str(s.home)}
    except Exception as e:
        s.snapshot('FAILED')
        return {'mode': mode, 'size': [cols,24], 'pass': False, 'error': traceback.format_exc(), 'checks': checks, 'artifacts': str(s.home)}
    finally:
        s.close()



matrix=[]
for mode in (() if args.focused or args.mouse_only or args.history_only or args.scroll_only or args.preview_only or args.preserve_only or args.ranking_only or args.double_click_only or args.async_only or args.case else ('vi','emacs','omz')):
    for cols in (80,100):
        result=exercise(mode,cols)
        matrix.append(result)
        print(('PASS' if result['pass'] else 'FAIL') + f' {mode} {cols}x24', flush=True)

edge_results=[]
def run(name, mode, extra, test, cols=100, rows=24, cpr=True, native_prompt=False, terminal_env=None):
    if args.case and args.case not in name:
        return
    if args.async_only and not name.startswith('async:'):
        return
    if args.double_click_only and not name.startswith('mouse: double'):
        return
    if args.ranking_only and not name.startswith('ranking:'):
        return
    if args.preserve_only and not name.startswith('preview: preserve'):
        return
    if args.preview_only and not name.startswith('preview:'):
        return
    if args.scroll_only and not name.startswith('scroll:'):
        return
    if args.history_only and not name.startswith('history keys:'):
        return
    if args.mouse_only and not name.startswith('mouse:'):
        return
    if args.focused and not name.startswith(('native keys:', 'Enter selection:')):
        return
    s=Session(config(mode,extra,native_prompt=native_prompt), cols=cols, rows=rows, plugin=PLUGIN, cpr=cpr, terminal_env=terminal_env)
    try:
        detail=test(s)
        assert not re.search(rb'(command not found|read-only|bad pattern|parse error|maximum nested|incompatible keymap)', s.raw)
        edge_results.append(dict(name=name,passed=True,detail=detail,artifacts=str(s.home)))
    except Exception:
        s.snapshot('FAILED')
        edge_results.append(dict(name=name,passed=False,error=traceback.format_exc(),artifacts=str(s.home)))
    finally:s.close()
    print(('PASS' if edge_results[-1]['passed'] else 'FAIL') + ' ' + name, flush=True)

def empty(s):
    s.send('record');assert not listed(s)
    assert probe(s)=='record'
    s.send(b'\x07');assert not listed(s)
run('empty history','vi','fc -p $HOME/empty 0\n',empty)

def fifteen(s):
    s.send('record MANUAL');assert len(listed(s))==10
    s.send(b'\x1b[A');assert s.snapshot('top-stop')['selected_rows']==[listed(s)[0][0]]
    s.send(b'\x1b[B'*20)
    assert len(listed(s))==15 and listed(s)[-1][1].startswith('14 ')
    assert probe(s)=='record MANUAL'
    assert s.snapshot('bottom-stop')['selected_rows']==[listed(s)[-1][0]]
run('15 results start with ten, expand to configured limit, and stop at ends','omz','EASYCMD_MAX_SHOW=15\n',fifteen)

def resize(s):
    s.send('record MANUAL');assert len(listed(s))==10
    s.send(b'\x1b[B')
    for cols,rows in ((80,24),(40,12),(25,8),(100,24)):
        s.resize(cols,rows)
        s.send(b'\x1b[B')
        b=probe(s)
        assert 0 < len(listed(s)) <= min(10,rows-4), listed(s)
        selected=s.snapshot(f'resize-{cols}x{rows}')['selected_rows']
        assert len(selected)==1,selected
        assert b=='record MANUAL' and s.screen.cursor.x==4+len(b)
        assert s.screen.display[s.screen.cursor.y].rstrip()[4:]==s.screen.display[selected[0]].rstrip()[3:]
        assert all(s.screen.buffer[selected[0]][x].bg==HOVER_BG for x in range(cols-1))
run('terminal resize','omz','',resize)

def edit(s):
    s.send('echo sample');s.send(b'\x1b[D\x1b[DX')
    b=probe(s);assert b=='echo sampXle',b
    assert int((s.home/'state').read_text().split()[0])==10
    s.send(b'\x7f');assert probe(s)=='echo sample'
    clean(s,'\x1b[200~record MANUAL\x1b[201~')
    assert probe(s)=='record MANUAL'
    assert listed(s)
run('middle editing and bracketed paste','omz','',edit)

def original_accept(s):
    s.send('echo sample')
    s.send(b'\x05')  # OMZ end-of-line accepts its grey suggestion.
    b=probe(s)
    assert b=='echo sample-15',repr(b)
    assert '\n' not in b and '01 ' not in b
run('autosuggestion end-of-line never accepts list text','omz','',original_accept)

def theme(s):
    s.send('record MANUAL');assert len(listed(s))==10
    before=listed(s);cur=s.screen.cursor.y
    for key in (b'\x1b[B',b'\x1b[B',b'\x1b[A',b'\x1b[A'):
        raw=s.send(key);assert listed(s)==before
        assert s.screen.cursor.y==cur
        assert b'\n' not in raw
    s.snapshot('ys-theme')
    s.send(b'\x03');assert not listed(s)
run('real ys multiline coloured prompt','omz',f'source {shlex.quote(OMZ + "/themes/ys.zsh-theme")}\n',theme)

def syntax(s):
    s.send('echo sample')
    y=s.screen.cursor.y
    assert s.screen.buffer[y][4].fg=='green',s.screen.buffer[y][4]
    suggestion=[s.screen.buffer[y][x] for x in range(15,18)]
    assert any(c.fg in ('brightblack','808080') for c in suggestion),suggestion
    s.snapshot('syntax-and-grey')
run('syntax green command and grey suggestion alongside list','omz','',syntax)

def burst_enter(s):
    s.send('record MANUAL\x1b[B\x1b[B\r')
    assert (s.home/'executed').read_text()=='MANUAL-14\n'
    assert not listed(s)
run('burst query + two arrows + Enter','omz','',burst_enter)

def special(s):
    s.send('echo *');rows=listed(s)
    assert len(rows)==1 and 'literal*star' in rows[0][1],rows
    s.send(b'\x1b0');assert b'no matches found: literal*star' in s.raw and probe(s)==''
    clean(s,'echo percent');assert '100%' in listed(s)[0][1]
    s.send(b'\x1b0');assert b'\rpercent100%\r\n' in s.raw and probe(s)==''
run('literal glob and percent','vi',"print -s -- 'echo literal*star'\nprint -s -- 'echo percent100%'\n",special)

def macro(s):
    s.send(b'\x1b1')
    assert probe(s)=='MACRO',repr(probe(s))
run('native Alt macro when list absent','vi',"bindkey -M main -s '\\e1' 'MACRO'\n",macro)

def bottom(s):
    s.send('record MANUAL')
    assert len(listed(s))==10
    before=listed(s);cur=s.screen.cursor.y
    for key in (b'\x1b[B',b'\x1b[B',b'\x1b[A'):
        raw=s.send(key);assert listed(s)==before
        assert s.screen.cursor.y==cur
        assert b'\n' not in raw
    s.snapshot('bottom')
run('prompt at bottom, stable after list allocation','vi',"repeat 25 print -- retained-output\n",bottom)

def perf(s):
    timings=[]
    for char in 'git fet':
        start=time.monotonic()
        s.send(char,.005)
        query='git fet'[:len(timings)+1]
        assert probe(s)==query
        deadline=start+3
        while time.monotonic()<deadline:
            rows=listed(s)
            if len(rows)==10 and s.screen.buffer[rows[1][0]][2+len(query.rstrip())].fg=='green':
                break
            s.read(.005)
        assert len(listed(s))==10
        elapsed=(time.monotonic()-start)*1000
        timings.append(round(elapsed,2))
        assert elapsed<500,(char,elapsed)
    assert probe(s)=='git fet'
    return {'history':2200,'per_key_ms':timings,'max_ms':max(timings)}
run('2200 histories typing latency','omz',r'''
fc -p $HOME/perfhistory 5000
for n in {0001..2200}; do print -s -- "git fetch repo-$n --branch feature-$n"; done
''',perf)

NATIVE_HISTORY = r'''
print -s -- 'record PRIORITY'
print -s -- 'record PRIORITY-s'
print -s -- 'record PRIORITY-medium'
print -s -- 'record PRIORITY-most-recent-long'
print -s -- 'record --new PRIORITY'
print -s -- 'cat alphabet-from-history'
'''
NATIVE_TAB = "bindkey -M main '^I' autosuggest-accept\nbindkey -L -M main > $HOME/main.before\n"

def native_suggestion(s):
    """Grey history is deliberately different from the highest-ranked list item."""
    expected='record PRIORITY-most-recent-long'
    before='record PRIORITY'
    # The baseline runs the same rc with an empty plugin file.
    empty_plugin=ARTIFACTS/'disabled.zsh'
    empty_plugin.write_text('')
    baseline=Session(config('omz', NATIVE_HISTORY+NATIVE_TAB), cols=s.cols, plugin=empty_plugin)
    observations=[]
    try:
        for key in (b'\t', b'\x1b[C', b'\x1bOC'):
            clean(baseline,before)
            clean(s,before)
            assert listed(s)[0][1][3:]=='record --new PRIORITY'
            # Before the key, the editable row and grey suggestion match the baseline.
            assert s.screen.display[s.screen.cursor.y]==baseline.screen.display[baseline.screen.cursor.y]
            snapshot=s.snapshot('native-before-'+key.hex())
            assert s.screen.buffer[s.screen.cursor.y][4+len(before)].fg in ('brightblack','808080')
            baseline.send(key)
            s.send(key)
            actual=probe(s)
            original=probe(baseline)
            assert actual==original==expected,(key,actual,original)
            assert '\n' not in actual and '01 ' not in actual
            assert int((s.home/'state').read_text().split()[0])==len(expected)
            assert (s.home/'main.before').read_bytes()==(s.home/'main.after').read_bytes()
            assert not (s.home/'executed').exists()
            observations.append({'key':key.hex(),'baseline':original,'with_plugin':actual,
                                 'list_first':'record --new PRIORITY','grey':expected})
        return observations
    finally:
        baseline.close()

for cols in (80,100):
    run(f'native keys: grey Tab and CSI/SS3 right match baseline at {cols} columns',
        'omz',NATIVE_HISTORY+NATIVE_TAB,native_suggestion,cols=cols)

def native_completion_with_history(s):
    s.send('cat al')
    assert listed(s)[0][1][3:]=='cat alphabet-from-history'
    s.send(b'\t\t',.3)
    assert probe(s)=='cat alp'
    assert not listed(s)
    snapshot=s.snapshot('native-completion-with-history')
    visible='\n'.join(snapshot['lines'])
    assert 'alpha' in visible and 'alpine' in visible,visible
    assert not (s.home/'executed').exists()
run('native keys: Tab opens native completion even with matching history',
    'omz',NATIVE_HISTORY,native_completion_with_history)

def native_menu_arrows(s):
    s.send('cat native-file-')
    ready = (s.home/'ready').stat().st_mtime_ns
    s.send(b'\t\t\t', .4)
    first = s.screen.display[s.screen.cursor.y]
    assert 'native-file-' in first
    s.send(b'\x1b[B')
    second = s.screen.display[s.screen.cursor.y]
    assert second != first, (first, second)
    s.send(b'\x1b[A')
    assert s.screen.display[s.screen.cursor.y] == first
    s.send(b'\r')
    assert (s.home/'ready').stat().st_mtime_ns == ready, 'completion Enter executed the command'
    assert re.fullmatch(r'cat native-file-\d\d-long-name\s*', probe(s)), probe(s)
    assert not listed(s)
    clean(s, 'record MANUAL')
    assert probe(s) == 'record MANUAL' and listed(s)
run('native keys: completion menu arrows select files and Enter only accepts completion',
    'omz', 'touch native-file-{01..24}-long-name\n', native_menu_arrows)

def explicit_selection(s):
    query='record PRIORITY'
    grey=query+'-most-recent-long'
    for key in (b'\t',b'\x1b[C',b'\x1bOC'):
        clean(s,query)
        expected=listed(s)[2][1][3:]
        assert expected==query+'-medium' and expected!=grey
        s.send(b'\x1b[B'*3)
        s.send(key)
        assert probe(s)==expected
        assert not listed(s) and not (s.home/'executed').exists()
    # Moving the input cursor cancels list ownership, even without changing BUFFER.
    clean(s,query)
    s.send(b'\x1b[B\x1b[D\x1b[C')
    assert probe(s)==query
    assert int((s.home/'state').read_text().split()[0])==len(query)
    s.send(b'\x1b[C')
    assert probe(s)==grey
    # Typing edits the original input; dismissal also restores native gray acceptance.
    for sequence in (b'\x1b[B-',b'\x1b[B\x07'):
        clean(s,query)
        s.send(sequence)
        s.send(b'\t')
        assert probe(s)==grey
    clean(s,query)
    s.send(b'\x1b[BX\x7f')
    assert probe(s)==query and listed(s)
    s.send(b'\t')
    assert probe(s)==grey
    clean(s,query)
    s.send(b'\x1b0')
    assert probe(s)=='' and not listed(s)
    assert (s.home/'executed').read_text()=='--new PRIORITY\n'
run('native keys: explicit selection, cursor movement, edit, dismissal and Alt-0',
    'omz',NATIVE_HISTORY+NATIVE_TAB,explicit_selection)

CD_HISTORY = r'''
mkdir -p $HOME/completion/disk/{a,b,c,d,e,f,g,h,rk3588,zzzzzzzzzz}
for name in zzzzzzzzzz rk3588 h g f e d c b a; do print -s -- "cd disk/$name"; done
_ec_cd_changed() { print -r -- "$PWD" >> $HOME/directories; }
_ec_command_accepted() { print -r -- "$1" >> $HOME/accepted-commands; }
add-zsh-hook chpwd _ec_cd_changed
add-zsh-hook preexec _ec_command_accepted
_ec_original_enter() { print -r -- "$BUFFER" >> $HOME/accept-widget; zle .accept-line; }
zle -N _ec_original_enter
bindkey -M main '^M' _ec_original_enter
bindkey -M main '^J' _ec_original_enter
bindkey -L -M main > $HOME/main.before
'''

def cd_selected(s, enter=b'\r'):
    s.send('cd disk')
    rows=listed(s)
    assert len(rows)==10 and rows[8][1]==' 8 cd disk/rk3588',rows
    s.send(b'\x1b[B'*9)
    assert probe(s)=='cd disk'  # Keep the typed prefix until explicitly accepted.
    selected=s.snapshot('selected-item-8')
    assert selected['selected_rows']==[rows[8][0]],selected
    s.send(enter,.3)
    expected=str(s.home/'completion/disk/rk3588')
    actual=(s.home/'directories').read_text().splitlines()
    assert actual==[expected],actual
    assert (s.home/'accepted-commands').read_text()=='cd disk/rk3588\n'
    assert (s.home/'accept-widget').read_text()=='cd disk/rk3588\n'
    assert not listed(s) and probe(s)==''
    assert (s.home/'main.before').read_bytes()==(s.home/'main.after').read_bytes()
    s.snapshot('entered-selected-directory')
    return {'typed':'cd disk','selected':9,'executed':'cd disk/rk3588',
            'cwd':actual[0],'original_enter_calls':1,'enter_bytes':enter.hex()}

for cols in (80,100):
    run(f'Enter selection: cd disk item 8 executes rk3588 at {cols} columns',
        'omz',CD_HISTORY,cd_selected,cols=cols)
run('Enter selection: Ctrl-J preserves original accept widget',
    'omz',CD_HISTORY,lambda s:cd_selected(s,b'\n'))

def cd_initial_selection(s, use_down):
    s.send('cd di')
    rows = listed(s)
    assert rows[0][1] == ' 0 cd disk', rows
    assert not s.snapshot('cd-di-unselected')['selected_rows']
    if use_down:
        s.send(b'\x1b[B')
        assert s.snapshot('cd-di-selected')['selected_rows'] == [rows[0][0]]
        assert probe(s) == 'cd di'
    s.send(b'\r')
    expected = 'cd disk' if use_down else 'cd di'
    assert (s.home/'accepted-commands').read_text() == expected + '\n'
    assert (s.home/'directories').exists() == use_down


for use_down in (False, True):
    run(f'Enter selection: cd di with Down={use_down}',
        'omz', CD_HISTORY+"\nprint -s -- 'cd disk'\n", lambda s: cd_initial_selection(s, use_down))


def alt_numbers(s):
    for rank in range(10):
        clean(s, 'record MANUAL')
        rows = listed(s)
        assert [line[:3] for _, line in rows] == [f'{n:2d} ' for n in range(10)]
        command = rows[rank][1][3:]
        s.send(b'\x1b'+str(rank).encode())
        target = s.home/'executed'
        assert target.read_text() == command.removeprefix('record ') + '\n'
        assert probe(s) == '' and not listed(s)
        target.unlink()
    clean(s, 'record MANUAL-01')
    assert len(listed(s)) == 1
    s.send(b'\x1b9')
    assert probe(s) == 'record MANUAL-01'
    s.send('2')
    assert probe(s) == 'record MANUAL-012'
    assert not (s.home/'executed').exists()


run('Enter selection: Alt-0 through Alt-9 execute aligned visible rows once',
    'omz', '', alt_numbers)


def enter_without_selection(s):
    executed=''
    cases=(b'',b'\x1b[BX\x7f',b'\x1b[B\x1b[D\x1b[C',b'\x1b[B\x07')
    for sequence in cases:
        clean(s,'record MANUAL')
        expected='record MANUAL'
        s.send(sequence+b'\r')
        if expected: executed+=expected.removeprefix('record ')+'\n'
        assert (s.home/'executed').read_text()==executed,(sequence,(s.home/'executed').read_text())
        assert not listed(s)
    return {'cases':['no selection','cancelled edit','cursor movement','Ctrl-G'],
            'executed':executed.splitlines()}
run('Enter selection: default and dismissed/edited choices execute only typed input',
    'omz','',enter_without_selection)


def mouse_report(button=0, x=4, y=11, release=False):
    return f'\x1b[<{button};{x};{y}' + ('m' if release else 'M')


def mouse_rows(s, query='record MANUAL'):
    clean(s, query)
    rows=listed(s)
    assert rows and 1000 << 5 in s.screen.mode and 1006 << 5 in s.screen.mode
    assert b'\x1b[?1049h' not in s.raw, 'must use the existing dropdown, no separate panel'
    if s.xterm:
        actual=[(y,line.rstrip()) for y,line in enumerate(s.xterm.state['lines']) if re.match(r'^(?: [0-9]|[1-9]\d) ',line)]
        assert actual==rows,(actual,rows)
        assert s.xterm.state['mouse']=='vt200'
    return rows


def mouse_closed(s):
    assert 1000 << 5 not in s.screen.mode and 1006 << 5 not in s.screen.mode
    assert not s.screen.cursor.hidden
    if s.xterm:
        assert s.xterm.state['mouse']=='none'


def mouse_filled(s, command, entries=None):
    assert probe(s)==command and listed(s)
    assert 1000 << 5 in s.screen.mode and 1006 << 5 in s.screen.mode
    if s.xterm:
        assert s.xterm.state['mouse']=='vt200'
    if entries is not None:
        assert [text for _,text in listed(s)]==[text for _,text in entries], 'click changed candidates/order'
    assert int((s.home/'state').read_text().split()[0])==len(command)
    for name in ('executed','directories','accepted-commands','accept-widget'):
        assert not (s.home/name).exists(), 'click executed instead of filling: '+name


def mouse_cd(s):
    rows=mouse_rows(s, 'cd disk')
    y=rows[8][0]+1
    assert rows[8][1]==' 8 cd disk/rk3588'
    before=s.snapshot('direct-click-before')
    caret=before['cursor']
    painted=s.mouse(y=y)
    press=s.snapshot('direct-click-press')
    assert press['selected_rows']==[y-1],press
    assert all(s.screen.buffer[y-1][x].bg==HOVER_BG for x in range(s.cols-1))
    assert press['lines']==before['lines'] and press['cursor']==caret, 'click moved text or input cursor'
    assert b'\x1b[2J' not in painted
    assert not (s.home/'accepted-commands').exists()
    s.mouse(y=y,release=True,delay=.3)
    mouse_filled(s, 'cd disk/rk3588', rows)
    s.snapshot('direct-click-filled-not-executed')
    # A separate later click still only fills; a deliberate fast double click executes.
    s.read(.45)
    s.send(mouse_report(y=y)+mouse_report(y=y,release=True))
    mouse_filled(s, 'cd disk/rk3588', rows)
    # A mistaken first choice can be corrected using the original numbered menu.
    for idx in (2,9):
        current=listed(s)
        row=current[idx-1][0]+1
        s.mouse(y=row);s.mouse(y=row,release=True)
        mouse_filled(s, rows[idx-1][1][3:], rows)
        assert s.snapshot(f'reselected-{idx:02d}')['selected_rows']==[row-1]
        first_row=listed(s)[0][0]
        assert all(s.screen.buffer[first_row][x].fg=='green' for x in range(3,10))
    s.send(b'\r',.3)
    mouse_closed(s)
    assert (s.home/'directories').read_text()==str(s.home/'completion/disk/rk3588')+'\n'
    assert (s.home/'accepted-commands').read_text()=='cd disk/rk3588\n'
    assert (s.home/'accept-widget').read_text()=='cd disk/rk3588\n'
    assert probe(s)=='' and not listed(s)
    for keymap in ('main','viins','vicmd'):
        assert (s.home/f'{keymap}.before').read_bytes()==(s.home/f'{keymap}.after').read_bytes()
    s.send(mouse_report(y=y)+mouse_report(y=y,release=True))
    assert probe(s)==''
    assert (s.home/'accepted-commands').read_text()=='cd disk/rk3588\n'
    s.snapshot('direct-click-executed')
    return {'automatic_mouse':True,'item_8_screen_row':y,'executed':'cd disk/rk3588',
            'click_only_filled':True,'clicks':[9,2,9],'candidates_kept':True,
            'original_enter_calls_after_Enter':1,'terminal_replies':s.replies}

for mode, cols, prior in (('vi',80,0),('emacs',100,6),('omz',80,40),('omz',100,0)):
    extra=CD_HISTORY
    if prior: extra+=f'for n in {{1..{prior}}}; do print -r -- prior-output; done\n'
    run(f'mouse: click fills item 8, Enter executes, {mode}, {cols} columns, {prior} prior lines',mode,extra,mouse_cd,cols=cols)
run('mouse: click fills item 8 with multiline colored Chinese prompt','omz',CD_HISTORY+r'''
PROMPT=$'%F{blue}中文提示符：第一行%f\n%F{green}第二行%f > '
RPROMPT='%F{yellow}右侧%f'
''',mouse_cd,cols=80)


def mouse_cancel(s):
    for key in (b'\x07',b'\x03'):
        rows=mouse_rows(s)
        y=rows[8][0]+1
        s.mouse(y=y)
        s.send(key)
        mouse_closed(s)
        s.send(mouse_report(y=y,release=True))
        assert probe(s)==('' if key==b'\x03' else 'record MANUAL')
        assert not (s.home/'executed').exists()
    rows=mouse_rows(s)
    s.mouse(y=rows[8][0]+1)
    s.send(b'\x1b',.3)
    mouse_closed(s)
    s.send('i')
    assert probe(s)=='record MANUAL'
    assert listed(s)
    s.snapshot('direct-click-cancelled')
run('mouse: Ctrl-G/Ctrl-C/Esc release mouse and preserve vi editing','omz','',mouse_cancel)


def mouse_resize(s):
    for cols,rows in ((80,24),(40,12),(100,24)):
        entries=mouse_rows(s)
        y=entries[min(8,len(entries)-1)][0]+1
        s.mouse(y=y)
        s.resize(cols,rows)
        s.send(mouse_report(y=y,release=True))
        assert probe(s)=='record MANUAL'
        assert (s.home/'state').read_text().split()[-2:]==[str(cols),str(rows)]
        assert not (s.home/'executed').exists()
        assert not s.snapshot(f'auto-resize-{cols}-{rows}')['selected_rows']
    entries=listed(s)
    y=entries[2][0]+1
    expected=entries[2][1][3:].removeprefix('record ')
    s.mouse(y=y);s.mouse(y=y,release=True)
    mouse_filled(s, 'record '+expected, entries)
    s.send(b'\r')
    assert (s.home/'executed').read_text()==expected+'\n'
    mouse_closed(s)
run('mouse: resizing cancels stale click and new coordinates still fill','omz','',mouse_resize)


def mouse_invalid(s):
    rows=mouse_rows(s)
    y=rows[8][0]+1
    cases=[mouse_report(y=y,release=True),
           mouse_report(y=y)+mouse_report(y=y-1,release=True)+mouse_report(y=y,release=True),
           mouse_report(y=rows[0][0])+mouse_report(y=rows[0][0],release=True),
           mouse_report(y=24)+mouse_report(y=24,release=True),
           mouse_report(x=0,y=y)+mouse_report(x=0,y=y,release=True)]
    for button in (1,2,4,8,16,32,64,65):
        cases.append(mouse_report(button,y=y)+mouse_report(button,y=y,release=True))
    cases += [f'\x1b[<999999999999999999999;4;{y}M'+mouse_report(y=y,release=True),
              '\x1b[<0;4;garbageM'+mouse_report(y=y,release=True)]
    for data in cases:
        s.send(data,.15)
        assert not (s.home/'executed').exists(),repr(data)
        assert probe(s)=='record MANUAL',repr(data)
    s.send('\x1b[<0;',.1);s.send(f'4;{y}M',.2)
    s.send('\x1b[<0;4;',.1);s.send(f'{y}m',.3)
    mouse_filled(s, 'record MANUAL-07', rows)
    s.send(b'\r')
    assert (s.home/'executed').read_text()=='MANUAL-07\n'
    mouse_closed(s)
    return {'ignored_inputs':len(cases),'fragmented_click_fills_only':True,'Enter_executes_once':True}
run('mouse: invalid/outside/modified/non-left events never execute or insert reports','omz','',mouse_invalid)


def mouse_edit(s):
    for edit in (b'X\x7f',b'\x1b[B',b'\x1b[D\x1b[C'):
        rows=mouse_rows(s)
        y=rows[8][0]+1
        s.mouse(y=y)
        s.send(edit+mouse_report(y=y,release=True).encode())
        assert not (s.home/'executed').exists()
        assert probe(s)=='record MANUAL'
    rows=mouse_rows(s)
    y=rows[8][0]+1
    s.mouse(y=y)
    payload=mouse_report(y=y)+mouse_report(y=y,release=True)
    s.send('\x1b[200~'+payload+'\x1b[201~',.3)
    assert not (s.home/'executed').exists()
    s.send(b'\x03')
    mouse_closed(s)
run('mouse: edit/cursor/arrow and bracketed paste cancel held click','omz','',mouse_edit)


def mouse_native(s):
    query='record PRIORITY'
    for key in (b'\t',b'\x1b[C',b'\x1bOC'):
        mouse_rows(s,query)
        queries=s.raw.count(b'\x1b[?6n')
        s.send(key)
        assert probe(s)==query+'-most-recent-long'
        assert s.raw.count(b'\x1b[?6n')==queries, 'typing queried cursor position'
        rows=mouse_rows(s,query)
        y=rows[1][0]+1
        s.mouse(y=y)
        s.send(key)
        assert probe(s)==query+'-most-recent-long'
        s.send(mouse_report(y=y,release=True))
        assert not (s.home/'executed').exists()
run('mouse: automatic capture leaves gray Tab and right untouched','omz',NATIVE_HISTORY+NATIVE_TAB,mouse_native)


def mouse_completion(s):
    mouse_rows(s,'cat al')
    s.send(b'\t\t',.3)
    mouse_closed(s)
    assert probe(s)=='cat alp'
    visible='\n'.join(s.screen.display)
    assert 'alpha' in visible and 'alpine' in visible
    s.snapshot('auto-mouse-native-completion')
run('mouse: native completion releases capture automatically','omz',NATIVE_HISTORY,mouse_completion)


def mouse_empty(s):
    s.send('nonexistent-history-command')
    mouse_closed(s)
    assert probe(s)=='nonexistent-history-command'
    assert b'\x1b[?1000h' not in s.raw and b'\x1b[?6n' not in s.raw
run('mouse: empty history never captures mouse or queries position','vi','fc -p $HOME/empty 0\n',mouse_empty)


def mouse_unicode(s):
    rows=mouse_rows(s,'record 中文')
    assert len(rows)==1 and rows[0][1].endswith('…')
    y=rows[0][0]+1
    s.mouse(x=40,y=y);s.mouse(x=40,y=y,release=True)
    mouse_filled(s, 'record 中文'+'宽'*100, rows)
    s.send(b'\r')
    assert (s.home/'executed').read_text()=='中文'+'宽'*100+'\n'
    mouse_closed(s)
run('mouse: clipped Unicode row fills full command, then Enter executes','omz',"print -s -- 'record 中文"+'宽'*100+"'\n",mouse_unicode,cols=80)


def mouse_wrapped(s):
    query='record '+'wide'*28
    clean(s,query)
    assert probe(s)==query
    rows=listed(s)
    y=rows[2][0]+1
    s.send(b'\x1b[D'*60,.1)
    assert probe(s)==query
    before=s.snapshot('wrapped-middle-before')
    s.mouse(y=y)
    after=s.snapshot('wrapped-middle-press')
    assert before['lines']==after['lines'] and before['cursor']==after['cursor']
    s.mouse(y=y,release=True)
    mouse_filled(s, query+'-08', rows)
    s.send(b'\r')
    assert (s.home/'executed').read_text()=='wide'*28+'-08\n'
    mouse_closed(s)
run('mouse: wrapped input, wrapped gray suffix and cursor in middle','omz',
    "for n in {01..10}; do print -s -- 'record "+'wide'*28+"-'$n; done\n",mouse_wrapped,cols=80)


def mouse_no_response(s):
    rows=mouse_rows(s)
    y=rows[8][0]+1
    start=time.monotonic()
    s.mouse(y=y,delay=.6)
    assert time.monotonic()-start<1
    s.mouse(y=y,release=True)
    assert not (s.home/'executed').exists()
    assert probe(s)=='record MANUAL'
    s.send('\x1b[?2;1R')  # A late private report is consumed, never inserted.
    assert probe(s)=='record MANUAL'
    # Keyboard input while waiting is replayed in order.
    s.mouse(y=y,delay=.02)
    s.send('X\x7f',.6)
    assert probe(s)=='record MANUAL'
    s.mouse(y=y,delay=.02)
    s.send(b'\x1b',.6)
    mouse_closed(s)
    s.send('\x1b[?2;1R'+mouse_report(y=y,release=True))
    s.send('i')
    assert probe(s)=='record MANUAL'
    s.send(b'\x07')
    mouse_closed(s)
    s.send(b'\r')
    assert (s.home/'executed').read_text()=='MANUAL\n'
run('mouse: no terminal position reply never guesses, leaks text or swallows keys','omz','',mouse_no_response,cpr=False)



def mouse_function_key(s):
    mouse_rows(s)
    s.send(b'\x1b[1;2R')
    assert (s.home/'function-key').read_text()=='called\n'
    assert probe(s)=='record MANUAL'
    assert not s.replies
run('mouse: private cursor replies do not override Shift-F3', 'omz', r'''
_ec_function_key() { print -r -- called > $HOME/function-key; }
zle -N _ec_function_key
bindkey -M main '\e[1;2R' _ec_function_key
''',mouse_function_key)


def mouse_fill_then_edit(s):
    entries=mouse_rows(s)
    y=entries[8][0]+1
    command=entries[8][1][3:]
    s.mouse(y=y);s.mouse(y=y,release=True)
    mouse_filled(s,command,entries)
    s.send('-EDITED')
    assert probe(s)==command+'-EDITED' and not (s.home/'executed').exists()
    assert not listed(s), 'typing must leave the preserved menu and run a new search'
    s.send(b'\r')
    assert (s.home/'executed').read_text()==command.removeprefix('record ')+'-EDITED\n'
run('mouse: filled command remains editable and Enter executes edited input','omz','',mouse_fill_then_edit)


def mouse_fill_then_cancel(s):
    entries=mouse_rows(s)
    y=entries[8][0]+1
    s.mouse(y=y);s.mouse(y=y,release=True)
    mouse_filled(s,entries[8][1][3:],entries)
    s.send(b'\x03')
    assert probe(s)=='' and not (s.home/'executed').exists()
    mouse_closed(s)
run('mouse: Ctrl-C cancels filled command without executing','omz','',mouse_fill_then_cancel)


def mouse_reselect_then_enter(s):
    entries=mouse_rows(s)
    for idx in (9,2):
        y=listed(s)[idx-1][0]+1
        s.mouse(y=y);s.mouse(y=y,release=True)
        mouse_filled(s,entries[idx-1][1][3:],entries)
    s.send(b'\r')
    assert (s.home/'executed').read_text()==entries[1][1][3:].removeprefix('record ')+'\n'
    mouse_closed(s)
    assert probe(s)=='' and not listed(s)
run('mouse: second choice replaces first, Enter executes only second choice','omz','',mouse_reselect_then_enter)


def mouse_preserved_dismiss(s):
    entries=mouse_rows(s)
    y=entries[8][0]+1
    s.mouse(y=y);s.mouse(y=y,release=True)
    command=entries[8][1][3:]
    mouse_filled(s,command,entries)
    s.send(b'\x07')
    mouse_closed(s)
    assert probe(s)==command and not listed(s)
    s.send(mouse_report(y=y)+mouse_report(y=y,release=True))
    assert probe(s)==command and not (s.home/'executed').exists()
    s.send(b'\r')
    assert (s.home/'executed').read_text()==command.removeprefix('record ')+'\n'
run('mouse: Ctrl-G explicitly closes preserved list and keeps filled command','omz','',mouse_preserved_dismiss)


def mouse_preserved_keyboard(s):
    entries=mouse_rows(s)
    y=entries[8][0]+1
    s.mouse(y=y);s.mouse(y=y,release=True)
    mouse_filled(s,entries[8][1][3:],entries)
    s.send(b'\x1b[A\r')
    assert (s.home/'executed').read_text()==entries[7][1][3:].removeprefix('record ')+'\n'
    mouse_closed(s)
run('mouse: preserved menu still supports arrow selection and Enter','omz','',mouse_preserved_keyboard)

# Double clicks are tested without sending a probe between clicks: a probe is a
# keyboard widget, so it must break the same click sequence as any real key.
def click_fast(s, y, x=4):
    s.mouse(x=x,y=y,delay=.03)
    s.mouse(x=x,y=y,release=True,delay=.03)

def double_cd(s):
    entries=mouse_rows(s,'cd disk')
    y=entries[8][0]+1
    click_fast(s,y)
    assert not (s.home/'accepted-commands').exists()
    assert [text for _,text in listed(s)]==[text for _,text in entries]
    s.snapshot('double-first-click-filled-menu-kept')
    s.mouse(x=5,y=y,delay=.03)
    assert not (s.home/'accepted-commands').exists(), 'second press executed before release'
    s.mouse(x=5,y=y,release=True,delay=.25)
    assert (s.home/'directories').read_text()==str(s.home/'completion/disk/rk3588')+'\n'
    assert (s.home/'accepted-commands').read_text()=='cd disk/rk3588\n'
    assert (s.home/'accept-widget').read_text()=='cd disk/rk3588\n'
    mouse_closed(s)
    assert probe(s)=='' and not listed(s)
    for keymap in ('main','viins','vicmd'):
        assert (s.home/f'{keymap}.before').read_bytes()==(s.home/f'{keymap}.after').read_bytes()
    # Late reports at the former row must not repeat the accepted command.
    s.send(mouse_report(y=y)+mouse_report(y=y,release=True))
    assert probe(s)=='' and (s.home/'accepted-commands').read_text()=='cd disk/rk3588\n'
    s.snapshot('double-executed-once')
    return {'command':'cd disk/rk3588','original_enter_calls':1,'first_click_kept_menu':True}
for mode,cols in (('vi',80),('emacs',100),('omz',80),('omz',100)):
    run(f'mouse: double click item 8 executes through original Enter exactly once, {mode}, {cols}',
        mode,CD_HISTORY,double_cd,cols=cols)

DOUBLE_HISTORY="fc -p $HOME/double-history 100\nprint -s -- 'record CLICK'\n"
def double_slow(s):
    y=mouse_rows(s,'record')[0][0]+1
    click_fast(s,y)
    s.read(.45)
    click_fast(s,y)
    mouse_filled(s,'record CLICK')
    s.send(b'\r')
    assert (s.home/'executed').read_text()=='CLICK\n'
run('mouse: double timeout leaves two single clicks and Enter executes once','omz',DOUBLE_HISTORY,double_slow)

def double_reselect(s):
    entries=mouse_rows(s)
    first=entries[8][0]+1
    second=entries[1][0]+1
    click_fast(s,first)
    click_fast(s,second)
    assert not (s.home/'executed').exists(), 'different row counted as a double click'
    assert listed(s)==entries
    click_fast(s,second)
    assert (s.home/'executed').read_text()==entries[1][1][3:].removeprefix('record ')+'\n'
    assert probe(s)=='' and not listed(s)
run('mouse: double requires same command; changing rows fills before a new double can execute','omz','',double_reselect)

def double_burst(s):
    y=mouse_rows(s,'record')[0][0]+1
    packet=mouse_report(y=y)+mouse_report(y=y,release=True)
    s.send(packet*3,.5)
    assert (s.home/'executed').read_text()=='CLICK\n'
    assert probe(s)=='' and not listed(s)
    mouse_closed(s)
run('mouse: double and third queued click execute once, with no mouse text leaking','omz',DOUBLE_HISTORY,double_burst)

def double_keys(s):
    for key in (b'X\x7f',b'\x1b[D\x1b[C',b'\x1b[B\x1b[A',b'\x07\x1b[B',b'\x03record'):
        y=mouse_rows(s,'record')[0][0]+1
        click_fast(s,y)
        s.send(key,.06)
        assert listed(s), (key,s.screen.display)
        click_fast(s,listed(s)[0][0]+1)
        assert not (s.home/'executed').exists(),key
        assert probe(s)=='record CLICK'
run('mouse: double is cancelled by editing, cursor movement, arrows, dismissal and Ctrl-C',
    'omz',DOUBLE_HISTORY+'EASYCMD_DOUBLE_CLICK_MS=2000\n',double_keys)

def double_resize(s):
    y=mouse_rows(s,'record')[0][0]+1
    click_fast(s,y)
    s.resize(80,24)
    click_fast(s,listed(s)[0][0]+1)
    mouse_filled(s,'record CLICK')
run('mouse: double is cancelled by terminal resize even within the configured interval',
    'omz',DOUBLE_HISTORY+'EASYCMD_DOUBLE_CLICK_MS=2000\n',double_resize)

def double_invalid(s):
    for kind in ('right','outside','release','drag','far','hold'):
        y=mouse_rows(s,'record')[0][0]+1
        click_fast(s,y)
        if kind=='right': s.send(mouse_report(button=2,y=y)+mouse_report(button=2,y=y,release=True),.03)
        elif kind=='outside': s.send(mouse_report(y=24)+mouse_report(y=24,release=True),.03)
        elif kind=='release': s.send(mouse_report(y=y,release=True),.03)
        elif kind=='drag':
            s.mouse(y=y,delay=.03);s.mouse(y=y,x=15,release=True,delay=.03)
        elif kind=='far': click_fast(s,y,x=15)
        else:
            s.mouse(y=y,delay=.45)
            s.mouse(y=y,release=True,delay=.03)
        assert not (s.home/'executed').exists(),kind
        if kind in ('right','outside','release','drag','hold'):
            click_fast(s,y)
            assert not (s.home/'executed').exists(),kind
        assert probe(s)=='record CLICK'
run('mouse: double rejects invalid events, stray releases, wide pointer movement and long presses',
    'omz',DOUBLE_HISTORY,double_invalid)

def double_disabled(s):
    y=mouse_rows(s,'record')[0][0]+1
    click_fast(s,y);click_fast(s,y)
    mouse_filled(s,'record CLICK')
    s.send(b'\r')
    assert (s.home/'executed').read_text()=='CLICK\n'
run('mouse: double can be disabled while single click and Enter still work',
    'omz',DOUBLE_HISTORY+'EASYCMD_DOUBLE_CLICK_MS=0\n',double_disabled)

def double_recent(s):
    s.send(b'\x1b[B')
    entries=listed(s)
    y=entries[0][0]+1
    click_fast(s,y);click_fast(s,y)
    assert (s.home/'executed').read_text()=='CLICK\n'
    assert probe(s)=='' and not listed(s)
run('mouse: double works in empty-input recent history menu','omz',DOUBLE_HISTORY,double_recent)

def double_scrolled(s):
    s.send('record DOUBLE')
    s.send(b'\x1b[B'*25)
    entries=listed(s)
    assert len(entries)==20 and entries[0][1].startswith(' 5 '),entries
    y=entries[4][0]+1
    command=entries[4][1][3:]
    click_fast(s,y);click_fast(s,y)
    assert (s.home/'executed').read_text()==command.removeprefix('record ')+'\n'
    assert probe(s)=='' and not listed(s)
run('mouse: double executes the correct full command after expansion and scrolling',
    'omz','fc -p $HOME/double-scroll 100\nfor n in {01..35}; do print -s -- "record DOUBLE-$n"; done\n',double_scrolled)

def double_no_response(s):
    y=mouse_rows(s,'record')[0][0]+1
    packet=mouse_report(y=y)+mouse_report(y=y,release=True)
    s.send(packet*2,1.1)
    assert probe(s)=='record' and not (s.home/'executed').exists()
run('mouse: double never guesses a command when terminal position replies are unavailable',
    'omz',DOUBLE_HISTORY,double_no_response,cpr=False)

RECENT_COMMANDS = [f'record RECENT-{n:02d}' for n in range(1, 15)] + ['record RECENT-most-recent-long-15']
RECENT_HISTORY = 'fc -p $HOME/recent-history 100\n' + ''.join(
    'print -s -- ' + shlex.quote(cmd) + '\n' for cmd in RECENT_COMMANDS)

def recent_rows(s, expected=None):
    expected = expected or list(reversed(RECENT_COMMANDS))[:10]
    rows = listed(s)
    assert [line[3:] for _, line in rows] == expected, rows
    # No fuzzy query exists: neither selected nor unselected rows inherit green hits.
    for y, line in rows:
        for x in range(len(line)):
            cell = s.screen.buffer[y][x]
            assert cell.fg == (HOVER_FG if cell.bg == HOVER_BG else 'default'), cell
    return rows

def recent_selected(s, index, expected=None):
    rows = recent_rows(s, expected)
    assert s.snapshot(f'recent-selected-{index}')['selected_rows'] == [rows[index-1][0]]
    assert all(s.screen.buffer[rows[index-1][0]][x].bg == HOVER_BG for x in range(s.cols-1))

def recent_menu(s):
    assert probe(s) == '' and not listed(s)
    mouse_closed(s)
    for opening in (b'\x1b[A', b'\x1b[B', b'\x1bOA', b'\x1bOB'):
        clean(s, '')
        s.send(opening)
        assert probe(s) == ''
        recent_selected(s, 1)
        before = listed(s)
        cursor_row = s.screen.cursor.y
        for key, index in ((b'\x1b[B', 2), (b'\x1bOA', 1), (b'\x1b[A', 1), (b'\x1bOB', 2)):
            raw = s.send(key)
            recent_selected(s, index)
            assert listed(s) == before
            assert s.screen.cursor.y == cursor_row
            assert b'\n' not in raw and b'\x1b[2J' not in raw
            assert probe(s) == ''
        s.send(b'\x07')
        assert probe(s) == '' and not listed(s)
        mouse_closed(s)
    clean(s, '')
    s.send(b'\x1b[B\x1b[B\r')
    assert (s.home/'executed').read_text() == 'RECENT-14\n'
    assert probe(s) == '' and not listed(s)
    s.send(b'\r')
    assert (s.home/'executed').read_text() == 'RECENT-14\n'
    for keymap in ('main', 'viins', 'vicmd'):
        assert (s.home/(keymap+'.before')).read_bytes() == (s.home/(keymap+'.after')).read_bytes()
    return {'order': 'newest first', 'first_arrow_selects': 1, 'typing_required': False}

for mode in ('vi', 'emacs', 'omz'):
    for cols in (80, 100):
        run(f'history keys: empty arrows show recent history, {mode}, {cols} columns',
            mode, RECENT_HISTORY, recent_menu, cols=cols)

def ssh_arrows(s):
    s.send('record MANUAL')
    original = listed(s)
    assert len(original) == 10
    for key, index in [(b'\x1bB', 0), (b'\x1b[1B', 1), (b'\x1b[1A', 0),
                       (b'\x1bOB', 1), (b'\x1bA', 0), (b'\x1b[B', 1)]:
        s.send(key)
        assert probe(s) == 'record MANUAL', 'arrow fell through to native history'
        assert listed(s) == original
        assert s.snapshot(f'ssh-arrow-{index}')['selected_rows'] == [original[index][0]]
    s.send(b'\x1b[5~')
    assert probe(s) == 'record MANUAL-15' and not listed(s)


# Exercise a terminal which advertises arrow sequences beyond the common CSI/SS3 forms.
if shutil.which('tic') and (not args.case or args.case in 'native keys: SSH terminal arrows navigate the easyCmd menu'):
    ssh_terminfo = ARTIFACTS/'ssh-terminfo'
    ssh_terminfo.mkdir()
    subprocess.run(['tic', '-o', str(ssh_terminfo), '/dev/stdin'],
                   input=r"""easycmd-ssh|easyCmd SSH test terminal,
    kcuu1=\EA, kcud1=\EB, use=xterm-256color,
""", text=True, check=True)
    run('native keys: SSH terminal arrows navigate the easyCmd menu',
        'omz', 'print -rs -- \'record MANUAL-15\'\n', ssh_arrows, terminal_env={
            'TERM': 'easycmd-ssh', 'TERMINFO': str(ssh_terminfo), 'SSH_TTY': '/dev/pts/test'})


def recent_right(s):
    for key in (b'\x1b[C', b'\x1bOC'):
        clean(s, '')
        s.send(key)
        recent_selected(s, 1)
        assert probe(s) == ''
        row = s.screen.cursor.y
        assert s.screen.display[row].rstrip() == 'hf> ' + RECENT_COMMANDS[-1]
        assert s.screen.cursor.x == len('hf> ')
        assert s.screen.buffer[row][s.screen.cursor.x].fg in ('brightblack', '808080')
        s.send(b'\x07')
        assert probe(s) == '' and not listed(s)
        s.send(key)
        recent_selected(s, 1)
        s.send(key)
        assert probe(s) == RECENT_COMMANDS[-1] and not listed(s)
        assert not (s.home/'executed').exists()
    clean(s, '')
    s.send(b'\x1b[C')
    s.send('X')
    assert probe(s) == 'X' and not listed(s)
    return {'checks': ['CSI and SS3 Right preview the newest history on empty input',
                       'Ctrl-G allows reopening', 'second Right fills without execution',
                       'typing starts from the empty buffer']}


for mode in ('vi', 'emacs', 'omz'):
    run(f'history keys: empty Right opens recent history, {mode}',
        mode, RECENT_HISTORY, recent_right)


def recent_transitions(s):
    s.send(b'\x1b[A')
    recent_selected(s, 1)
    s.send('\x15record RECENT')
    assert probe(s) == 'record RECENT'
    assert listed(s)[0][1][3:] == RECENT_COMMANDS[-1], listed(s)
    assert s.screen.buffer[listed(s)[1][0]][3].fg == 'green'
    s.send(b'\x15')
    assert probe(s) == '' and not listed(s)
    s.send(b'\x1b[B')
    recent_selected(s, 1)
    s.send(b'X\x7f')
    assert probe(s) == '' and not listed(s)
    s.send(b'\x1b[A\t')
    assert probe(s) == RECENT_COMMANDS[-1] and not listed(s)
    assert not (s.home/'executed').exists()
    clean(s, 'zzzzNoMatch')
    for key in (b'\x1b[A', b'\x1b[B', b'\x1bOA', b'\x1bOB'):
        s.send(key)
        assert probe(s) == 'zzzzNoMatch' and not listed(s)
    clean(s, '')
    s.send(b'\x1b[A\x07\x1b[B')
    assert probe(s) == '' and len(listed(s)) == 10
    s.send(b'\x03')
    assert probe(s) == '' and not listed(s)
    mouse_closed(s)
    s.send(b'\x1b[A')
    recent_selected(s, 1)
    s.send(b'\x1b', .3)
    assert probe(s) == '' and not listed(s)
    mouse_closed(s)
    s.send('i')
    assert probe(s) == '' and not listed(s)
    s.send(b'\x1b[B')
    assert probe(s) == '' and len(listed(s)) == 10
run('history keys: edit changes recent menu to fuzzy search; empty/no match never recalls native history',
    'omz', RECENT_HISTORY, recent_transitions)

def history_pages(s, mode):
    empty_plugin = ARTIFACTS/'history-disabled.zsh'
    empty_plugin.write_text('')
    baseline = Session(config(mode, RECENT_HISTORY + "bindkey -M main '\\e[A' up-history\nbindkey -M main '\\e[B' down-history\n"),
                       cols=s.cols, plugin=empty_plugin)
    observations = []
    try:
        for query in ('', 'record RECENT'):
            clean(s, query)
            clean(baseline, query)
            restored=query
            if query:
                s.send(b'\x1b[B')  # A fuzzy selection must not steal PageUp.
                restored=probe(s)
                clean(baseline, restored)
            for page, original in ((b'\x1b[5~', b'\x1b[A'),)*3 + ((b'\x1b[6~', b'\x1b[B'),)*3:
                s.send(page)
                baseline.send(original)
                actual, expected = probe(s), probe(baseline)
                assert actual == expected, (page, actual, expected)
                assert not listed(s), 'PageUp/PageDown unexpectedly reopened fuzzy results'
                mouse_closed(s)
                observations.append(actual)
            assert probe(s) == restored
        assert not (s.home/'executed').exists()
        return observations
    finally:
        baseline.close()
for mode in ('vi', 'emacs', 'omz'):
    run(f'history keys: PageUp/PageDown match native history navigation, {mode}',
        mode, RECENT_HISTORY, lambda s, mode=mode: history_pages(s, mode))

def recent_mouse(s):
    s.send(b'\x1b[A')
    entries = recent_rows(s)
    for idx in (9, 2):
        y = listed(s)[idx-1][0] + 1
        s.mouse(y=y); s.mouse(y=y, release=True)
        mouse_filled(s, entries[idx-1][1][3:], entries)
        recent_selected(s, idx)
    s.send(b'\r')
    assert (s.home/'executed').read_text() == 'RECENT-14\n'
    assert probe(s) == '' and not listed(s)
    mouse_closed(s)
run('history keys: mouse can choose twice from preserved recent history; Enter executes last choice',
    'omz', RECENT_HISTORY, recent_mouse)

def recent_pages_after_mouse(s):
    s.send(b'\x1b[A')
    entries = recent_rows(s)
    y = entries[8][0] + 1
    s.mouse(y=y); s.mouse(y=y, release=True)
    mouse_filled(s, entries[8][1][3:], entries)
    s.send(b'\x1b[5~')
    assert probe(s) == RECENT_COMMANDS[-1] and not listed(s)
    s.send(b'\x1b[6~')
    assert probe(s) == entries[8][1][3:] and not listed(s)
    mouse_closed(s)
    assert not (s.home/'executed').exists()
run('history keys: PageUp/PageDown close pinned mouse menu and restore the input',
    'omz', RECENT_HISTORY, recent_pages_after_mouse)

def recent_empty(s):
    for key in (b'\x1b[A', b'\x1b[B', b'\x1bOA', b'\x1bOB', b'\x1b[C', b'\x1bOC', b'\x1b[5~', b'\x1b[6~'):
        s.send(key)
        assert probe(s) == '' and not listed(s)
        mouse_closed(s)
run('history keys: empty history leaves empty input and no menu',
    'omz', 'fc -p $HOME/no-history 100\n', recent_empty)

def recent_disabled(s):
    for key in (b'\x1b[A', b'\x1b[B', b'\x1b[C'):
        s.send(key)
        assert probe(s) == '' and not listed(s)
        mouse_closed(s)
    s.send(b'\x1b[5~')
    assert probe(s) == RECENT_COMMANDS[-1] and not listed(s)
run('history keys: max_show zero disables menu but keeps PageUp history available',
    'omz', RECENT_HISTORY + 'EASYCMD_MAX_SHOW=0\n', recent_disabled)

def recent_filtered(s):
    s.send(b'\x1b[A')
    recent_selected(s, 1)
    assert len(listed(s)) == 10
run('history keys: recent order deduplicates, filters ignored commands and caps window at ten',
    'omz', RECENT_HISTORY + "EASYCMD_MAX_SHOW=15\nprint -s -- 'record RECENT-most-recent-long-15'\nprint -s -- 'shl'\n", recent_filtered)

SCROLL_COMMANDS = [f'record SCROLL-{n:02d}' for n in range(1, 36)]
SCROLL_HISTORY = 'fc -p $HOME/scroll-history 200\n' + ''.join(
    'print -s -- ' + shlex.quote(cmd) + '\n' for cmd in SCROLL_COMMANDS)

def scroll_state(s, index, first, commands=SCROLL_COMMANDS, fuzzy=False, committed=False):
    rows = listed(s)
    expected = list(reversed(commands))
    assert len(rows) == 20, rows
    assert [int(line[:2]) for _, line in rows] == list(range(first-1, first+19)), rows
    assert [line[3:] for _, line in rows] == expected[first-1:first+19], rows
    actual = expected[index-1] if committed else ('record SCROLL' if fuzzy else '')
    assert probe(s) == actual
    y = rows[index-first][0]
    shot = s.snapshot(f'scroll-{index}-from-{first}')
    assert shot['selected_rows'] == [y], shot
    assert all(s.screen.buffer[y][x].bg == HOVER_BG for x in range(s.cols-1))
    assert s.screen.cursor.x == 4 + len(actual)
    assert s.screen.display[s.screen.cursor.y].rstrip() == 'hf> '+expected[index-1]
    if fuzzy:
        assert s.screen.buffer[y][3].fg == HOVER_MATCH
        other = rows[0 if y != rows[0][0] else 1][0]
        assert s.screen.buffer[other][3].fg == 'green'
    else:
        assert all(s.screen.buffer[y][x].fg == HOVER_FG for x in range(len(rows[index-first][1])))
    return rows

def scroll_fuzzy(s):
    s.send('record SCROLL')
    assert probe(s) == 'record SCROLL'
    original = listed(s)
    s.send(b'\x1b[B'*11)
    scroll_state(s, 11, 1, fuzzy=True)
    # Preview does not replace the original query or reduce its candidates.
    assert listed(s)[:10] == original
    s.send(b'\x1b[B'*30)
    scroll_state(s, 35, 16, fuzzy=True)
    s.send(b'\x1b[A'*40)
    scroll_state(s, 1, 1, fuzzy=True)
    s.send('-EDITED')
    assert probe(s) == 'record SCROLL-EDITED' and not listed(s)
    s.send(b'\r')
    assert (s.home/'executed').read_text() == 'SCROLL-EDITED\n'
run('scroll: fuzzy query stays fixed while navigating; editing searches again',
    'omz', SCROLL_HISTORY, scroll_fuzzy)

def scroll_mouse_alt(s):
    s.send(b'\x1b[B'*12)
    entries = scroll_state(s, 12, 1)
    for relative in (7, 2):
        row = listed(s)[relative-1][0]+1
        s.mouse(y=row); s.mouse(y=row,release=True)
        scroll_state(s, relative, 1, committed=True)
        assert listed(s) == entries
        assert not (s.home/'executed').exists()
    s.send(b'\x1b[B'*19)
    rows = listed(s)
    assert len(rows) == 20 and rows[0][1].startswith(' 1 '), rows
    s.send(b'\x1b0')
    assert probe(s) == '' and not listed(s)
    assert (s.home/'executed').read_text() == rows[0][1][3:].removeprefix('record ') + '\n'
run('scroll: mouse reselects visible commands and Alt-0 executes first visible row',
    'omz', SCROLL_HISTORY, scroll_mouse_alt)

def scroll_history_keys(s):
    s.send(b'\x1b[B'*12)
    scroll_state(s, 12, 1)
    s.send(b'\x07')
    assert probe(s) == '' and not listed(s)
    mouse_closed(s)
    s.send(b'\x1b[5~')
    assert probe(s) == 'record SCROLL-35' and not listed(s)
    s.send(b'\x1b[6~')
    assert probe(s) == '' and not listed(s)
    s.send(b'\x03')
    assert probe(s) == '' and not listed(s)
    assert not (s.home/'executed').exists()
run('scroll: Ctrl-G clears preview, PageUp/PageDown still navigate native history, Ctrl-C cancels',
    'omz', SCROLL_HISTORY, scroll_history_keys)

def scroll_beyond_ranking_budget(s):
    commands = [f'record SCROLL-{n:02d}' for n in range(1, 91)]
    s.send('record SCROLL')
    s.send(b'\x1b[B'*85)
    scroll_state(s, 85, 66, commands, fuzzy=True)
    assert not (s.home/'executed').exists()
run('scroll: fuzzy results continue beyond the scoring batch without losing matches',
    'omz', 'fc -p $HOME/scroll-budget 200\nfor n in {01..90}; do print -s -- "record SCROLL-$n"; done\n',
    scroll_beyond_ranking_budget)

def scroll_long(s):
    command = 'record '+ '中文路径'*20
    s.send(b'\x1b[B')
    assert probe(s) == ''
    rows = listed(s)
    assert len(rows) == 5 and rows[0][1].endswith('…'), rows
    visible=''.join(s.screen.display[y].rstrip() for y in range(s.screen.cursor.y,rows[0][0]))
    assert visible == 'hf> '+command, visible
    assert s.snapshot('long-live-input')['selected_rows'] == [rows[0][0]]
    s.send(b'\x1b[B'*11)
    assert probe(s) == ''
    assert s.screen.display[s.screen.cursor.y].rstrip()=='hf> record SCROLL-25'
    assert [int(line[:2]) for _,line in listed(s)] == list(range(7,12))
    assert s.snapshot('short-after-long')['selected_rows'] == [listed(s)[-1][0]]
    assert not (s.home/'executed').exists()
    s.send(b'\x03')
    assert probe(s) == '' and not listed(s)
run('scroll: gray preview keeps full Unicode command and honors smaller window size',
    'omz', SCROLL_HISTORY + "EASYCMD_MAX_SHOW=5\nprint -s -- 'record "+'中文路径'*20+"'\n", scroll_long, cols=80)

def ghost(s, command, typed='', cursor=None):
    cursor = len(typed) if cursor is None else cursor
    assert probe(s) == typed, 'preview changed the editable BUFFER'
    assert int((s.home/'state').read_text().split()[0]) == cursor
    y = s.screen.cursor.y
    assert s.screen.cursor.x == 4+cursor
    suffix = command[len(typed):] if command.startswith(typed) else ''
    assert s.screen.display[y].rstrip() == ('hf> '+typed+suffix).rstrip()
    assert all(s.screen.buffer[y][x].fg in ('brightblack','808080')
               for x in range(4+len(typed),4+len(typed+suffix))), 'preview is not gray'

def preview_state(s, index, first, count, typed=''):
    rows = listed(s)
    assert len(rows) == count, rows
    assert [int(line[:2]) for _,line in rows] == list(range(first-1,first+count-1))
    assert [line[3:] for _,line in rows] == list(reversed(SCROLL_COMMANDS))[first-1:first+count-1]
    ghost(s,SCROLL_COMMANDS[-index],typed)
    y = rows[index-first][0]
    assert s.snapshot(f'gray-{index}-rows-{count}')['selected_rows'] == [y]
    assert all(s.screen.buffer[y][x].bg == HOVER_BG for x in range(s.cols-1))

def preview_expand(s):
    assert probe(s)=='' and not listed(s)
    s.send(b'\x1b[B')
    preview_state(s,1,1,10)
    s.send(b'\x1b[A')
    preview_state(s,1,1,10)
    s.send(b'\x1b[B'*9)
    preview_state(s,10,1,10)
    s.send(b'\x1b[B')
    preview_state(s,11,1,20)
    s.send(b'\x1b[B'*9)
    preview_state(s,20,1,20)
    raw=s.send(b'\x1b[B')
    preview_state(s,21,2,20)
    assert b'\x1b[2J' not in raw and b'\n' not in raw
    s.send(b'\x1b[A'*30)
    preview_state(s,1,1,20)
    s.send(b'\x1b[B'*40)
    preview_state(s,35,16,20)
    assert not (s.home/'executed').exists()
    # A new manually typed command starts at column zero, and only it executes.
    s.send('record MANUAL')
    assert probe(s)=='record MANUAL' and not listed(s)
    s.send(b'\r')
    assert (s.home/'executed').read_text()=='MANUAL\n'

for mode in ('vi','emacs','omz'):
    for cols in (80,100):
        run(f'preview: gray text is not input; 10 to 20 rows then scroll; {mode}, {cols}',
            mode,SCROLL_HISTORY,preview_expand,cols=cols)
run('preview: expanding at the terminal bottom preserves a usable gray input line',
    'omz',SCROLL_HISTORY+'repeat 40 print -- retained-output\n',preview_expand,cols=80)

def preview_fuzzy(s):
    s.send('SCROLL')  # Substring queries stay editable beside a separate gray preview.
    assert probe(s)=='SCROLL'
    s.send(b'\x1b[B'*11)
    preview_state(s,11,1,20,typed='SCROLL')
    assert s.screen.buffer[listed(s)[0][0]][10].fg=='green'
    s.send('-')
    assert probe(s)=='SCROLL-' and len(listed(s))==10
    assert [int(line[:2]) for _,line in listed(s)]==list(range(10))
    s.send(b'\x15record SCROLL')
    assert probe(s)=='record SCROLL'
    assert s.screen.buffer[s.screen.cursor.y][4].fg=='green', 'syntax color was replaced by stale preview gray'
    s.send(b'\r')
    assert (s.home/'executed').read_text()=='SCROLL\n'
run('preview: non-prefix query remains editable; typing extends it and collapses to ten',
    'omz',SCROLL_HISTORY,preview_fuzzy)

def preview_accept(s):
    for key in (b'\t',b'\x1b[C',b'\x1bOC'):
        clean(s,'')
        s.send(b'\x1b[B'*12)
        preview_state(s,12,1,20)
        s.send(key)
        assert probe(s)=='record SCROLL-24' and not listed(s)
        assert not (s.home/'executed').exists()
    clean(s,'')
    s.send(b'\x1b[B'*12+b'\r')
    assert (s.home/'executed').read_text()=='SCROLL-24\n'
    assert probe(s)=='' and not listed(s)
run('preview: Tab/right fill only, Enter accepts and executes selected command once',
    'omz',SCROLL_HISTORY,preview_accept)

def preview_cancel(s):
    for key in (b'\x07',b'\x03',b'\x15',b'\x7f',b'\x1b'):
        clean(s,'')
        s.send(b'\x1b[B'*12)
        preview_state(s,12,1,20)
        s.send(key,.3)
        assert probe(s)=='' and not listed(s)
        mouse_closed(s)
        if key==b'\x1b':
            s.send('i')
            assert probe(s)=='' and not listed(s)
        s.send(b'\r')
        assert not (s.home/'executed').exists(), key
    clean(s,'')
    s.send(b'\x1b[B\x06')  # A native forward-char must never consume our POSTDISPLAY.
    assert probe(s)==''
    s.send('record MANUAL\r')
    assert (s.home/'executed').read_text()=='MANUAL\n'
run('preview: dismiss, cancel, clear, delete and Esc never accept fake input',
    'omz',SCROLL_HISTORY+"bindkey -M main '^F' forward-char\n",preview_cancel)

def preview_mouse(s):
    s.send(b'\x1b[B'*11)
    preview_state(s,11,1,20)
    entries=listed(s)
    for index in (15,5):
        y=listed(s)[index-1][0]+1
        s.mouse(y=y);s.mouse(y=y,release=True)
        mouse_filled(s,SCROLL_COMMANDS[-index],entries)
        assert s.screen.display[s.screen.cursor.y].rstrip()=='hf> '+SCROLL_COMMANDS[-index]
    s.send(b'\r')
    assert (s.home/'executed').read_text()=='SCROLL-31\n'
run('preview: clicking still fills real input and keeps expanded menu for another choice',
    'omz',SCROLL_HISTORY,preview_mouse)

def preview_pages(s):
    s.send(b'\x1b[B'*12)
    preview_state(s,12,1,20)
    s.send(b'\x1b[5~')
    assert probe(s)=='record SCROLL-35' and not listed(s)
    s.send(b'\x1b[6~')
    assert probe(s)=='' and not listed(s)
    assert not (s.home/'executed').exists()
run('preview: PageUp/PageDown keep native history independent of preview',
    'omz',SCROLL_HISTORY,preview_pages)

def preview_short_terminal(s):
    s.send(b'\x1b[B'*21)
    rows=listed(s)
    assert 0<len(rows)<=s.rows-4
    assert rows[-1][1].startswith('20 ')
    ghost(s,SCROLL_COMMANDS[-21])
    assert s.snapshot('short-terminal-preview')['selected_rows']==[rows[-1][0]]
run('preview: short terminals fit the available height instead of overflowing twenty rows',
    'omz',SCROLL_HISTORY,preview_short_terminal,rows=12)


def preserve_typed(s):
    query='record SCROLL'
    s.send(query)
    original=listed(s)
    for key,index in ((b'\x1b[B',1),(b'\x1b[B',2),(b'\x1b[B',3),(b'\x1b[A',2),(b'\x1bOA',1),(b'\x1bOB',2)):
        s.send(key)
        ghost(s,SCROLL_COMMANDS[-index],query)
        assert listed(s)==original
    s.snapshot('typed-prefix-with-gray-suffix')
    s.send('-EDITED')
    assert probe(s)==query+'-EDITED' and not listed(s)
    s.send(b'\r')
    assert (s.home/'executed').read_text()=='SCROLL-EDITED\n'
    # Burst typing still preserves the prefix when intermediate redraws are skipped.
    clean(s,query+'\x1b[B-X')
    assert probe(s)==query+'-X'
    # Backspace edits the real prefix; deleting/retyping cannot silently accept preview.
    clean(s,query)
    s.send(b'\x1b[B\x7f')
    assert probe(s)=='record SCROL'
    s.send('L\r')
    assert (s.home/'executed').read_text()=='SCROLL-EDITED\nSCROLL\n'
    for keymap in ('main','viins','vicmd'):
        assert (s.home/(keymap+'.before')).read_bytes()==(s.home/(keymap+'.after')).read_bytes()
    return {'typed':query,'continued_input':query+'-EDITED','executed':['SCROLL-EDITED','SCROLL']}
for mode in ('vi','emacs','omz'):
    run(f'preview: preserve typed prefix and cursor when typing, deleting or bursting, {mode}',
        mode,SCROLL_HISTORY,preserve_typed)

def preserve_cd(s):
    s.send('cd disk')
    s.send(b'\x1b[B'*9)
    ghost(s,'cd disk/rk3588','cd disk')
    s.snapshot('cd-disk-original-prefix')
    s.send('/rk')
    assert probe(s)=='cd disk/rk'
    assert int((s.home/'state').read_text().split()[0])==len('cd disk/rk')
    assert not (s.home/'directories').exists()
    s.send(b'\x1b[A\t')
    assert probe(s)=='cd disk/rk3588' and not listed(s)
    assert not (s.home/'directories').exists()
    s.send(b'\r')
    assert (s.home/'accepted-commands').read_text()=='cd disk/rk3588\n'
    assert (s.home/'accept-widget').read_text()=='cd disk/rk3588\n'
for cols in (80,100):
    run(f'preview: preserve cd disk while browsing item 8 then typing /rk, {cols} columns',
        'omz',CD_HISTORY,preserve_cd,cols=cols)

def preserve_edit_cursor(s):
    query='record SCROLL'
    s.send(query)
    s.send(b'\x1b[D'*3)
    s.send(b'\x1b[B')
    ghost(s,SCROLL_COMMANDS[-1],query,cursor=len(query)-3)
    s.send('X')
    assert probe(s)=='record SCRXOLL'
    # Bracketed paste is applied to the preserved buffer, never to the candidate.
    clean(s,query)
    s.send(b'\x1b[B\x1b[200~-PASTED\x1b[201~')
    assert probe(s)==query+'-PASTED'
    s.send(b'\r')
    assert (s.home/'executed').read_text()=='SCROLL-PASTED\n'
run('preview: preserve insertion point and bracketed paste after selection',
    'omz',SCROLL_HISTORY,preserve_edit_cursor)

def preserve_dismiss(s):
    query='record SCROLL'
    for key in (b'\x07',b'\x1b'):
        clean(s,query)
        s.send(b'\x1b[B')
        s.send(key,.3)
        assert probe(s)==query and not listed(s)
        if key==b'\x1b': s.send('a')
        s.send('-MANUAL\r')
    assert (s.home/'executed').read_text()=='SCROLL-MANUAL\nSCROLL-MANUAL\n'
    # An explicit clear really clears user input as well as the preview.
    clean(s,query)
    s.send(b'\x1b[B\x15')
    assert probe(s)=='' and not listed(s)
    s.send('record FRESH\r')
    assert (s.home/'executed').read_text().endswith('FRESH\n')
run('preview: preserve user input on Ctrl-G and Esc, explicit clear starts fresh',
    'omz',SCROLL_HISTORY,preserve_dismiss)

def preserve_gray_acceptance(s):
    query='record PRIORITY'
    grey=query+'-most-recent-long'
    for seq in (b'\x1b[B\x07',b'\x1b[B\x1b[D\x1b[C',b'\x1b[BX\x7f'):
        clean(s,query)
        s.send(seq)
        row, column = s.screen.cursor.y, s.screen.cursor.x
        if seq.endswith(b'\x07'):
            suffix = grey[len(query):]
            assert s.screen.display[row][column:column+len(suffix)] == suffix
            assert all(s.screen.buffer[row][x].fg in ('brightblack', '808080')
                       for x in range(column, column+len(suffix))), 'dismissal lost native gray styling'
        assert probe(s)==query
        s.send(b'\t')
        assert probe(s)==grey, 'native suggestion must not be replaced by the hovered item'
    assert not (s.home/'executed').exists()
run('preview: preserve native gray suggestion acceptance after dismissal or editing',
    'omz',NATIVE_HISTORY+NATIVE_TAB,preserve_gray_acceptance)

def clear_directory_suffix(s):
    s.send('cd di')
    assert 'cd disk/rk3588' in s.screen.display[s.screen.cursor.y]
    assert listed(s)
    # The final deletion still sees another key waiting in the input queue.
    s.send(b'\x7f'*6)
    assert not listed(s)
    assert s.screen.display[s.screen.cursor.y].rstrip() == 'hf>'
    assert probe(s) == ''
    s.send(b'\x1b[C')
    assert listed(s)[0][1] == ' 0 cd disk/rk3588'
    assert s.screen.display[s.screen.cursor.y].rstrip() == 'hf> cd disk/rk3588'
    assert probe(s) == ''


run('preview: queued backspaces clear a stale directory suggestion on empty input',
    'omz', "mkdir -p disk/rk3588\nprint -rs -- 'cd disk/rk3588'\n", clear_directory_suffix)


def preserve_mouse(s):
    s.send('record SCROLL')
    s.send(b'\x1b[B'*11)
    preview_state(s,11,1,20,typed='record SCROLL')
    rows=listed(s)
    for idx in (15,5):
        y=listed(s)[idx-1][0]+1
        s.mouse(y=y);s.mouse(y=y,release=True)
        mouse_filled(s,SCROLL_COMMANDS[-idx],rows)
    # Clicking commits actual input; subsequent arrow preview must also retain it.
    s.send(b'\x1b[B')
    ghost(s,SCROLL_COMMANDS[-6],SCROLL_COMMANDS[-5])
    s.send('-EDITED\r')
    assert (s.home/'executed').read_text()=='SCROLL-31-EDITED\n'
run('preview: preserve clicked input during later arrow navigation; mouse can reselect',
    'omz',SCROLL_HISTORY,preserve_mouse)

def directory_preview(s):
    s.send('cd ')
    s.send(b'\x1b[B')
    ghost(s, 'cd disk', 'cd ')
    s.send(b'\x1b[B')
    ghost(s, 'builtin cd disk', 'cd ')
    assert s.snapshot('directory-non-prefix')['selected_rows'] == [listed(s)[1][0]]
    s.send(b'\t')
    assert probe(s) == 'builtin cd disk' and not listed(s)


run('preview: cd shows only a true suffix and non-prefix stays in the menu',
    'omz', "fc -p $HOME/cd-preview-history 100\nmkdir disk\n"
    "print -rs -- 'builtin cd disk'\nprint -rs -- 'cd disk'\n", directory_preview)


def preserve_unicode(s):
    s.send('中文')
    s.send(b'\x1b[B')
    assert probe(s)=='中文'
    assert int((s.home/'state').read_text().split()[0])==2
    assert s.screen.cursor.x==8
    assert s.screen.display[s.screen.cursor.y].rstrip() == 'hf> 中文'
    assert s.snapshot('unicode-selection')['selected_rows'] == [listed(s)[0][0]]
    s.snapshot('unicode-query-with-separate-gray-preview')
    s.send('路径')
    assert probe(s)=='中文路径'
    # Selection is still the full command, not the displayed annotation.
    s.send(b'\x1b[A\r')
    assert (s.home/'executed').read_text()=='中文路径一\n'
run('preview: preserve Unicode non-prefix query without mixing preview into input',
    'omz',"fc -p $HOME/unicode-history 100\nprint -s -- 'record 中文路径二'\nprint -s -- 'record 中文路径一'\n",preserve_unicode)


# All accepted matches use last-use order, without length penalties or usage counts.
RANK_PREFIX='record RANK'
RANK_LATEST=RANK_PREFIX+'-newest-with-longer-path-and-options-than-the-older-commands'
RANK_COMMANDS=[RANK_PREFIX+f'-{n:02d}' for n in range(1,16)]+[RANK_LATEST]
RANK_HISTORY='fc -p $HOME/rank-history 200\n'+''.join('print -s -- '+shlex.quote(c)+'\n' for c in RANK_COMMANDS)

def rank_prefix(s):
    s.send(RANK_PREFIX)
    rows=listed(s)
    assert rows[0][1][3:]==RANK_LATEST,rows
    assert [line[3:] for _,line in rows]==list(reversed(RANK_COMMANDS))[:10]
    assert probe(s)==RANK_PREFIX
    s.snapshot('newest-long-command-first')
    s.send(b'\x1b[A')
    ghost(s,RANK_LATEST,RANK_PREFIX)
    s.send('-MANUAL\r')
    assert (s.home/'executed').read_text()=='RANK-MANUAL\n'
    return {'query':RANK_PREFIX,'first':RANK_LATEST,'recency':'newest first despite longer command'}
for mode in ('vi','emacs','omz'):
    run(f'ranking: recent longer prefix match moves from below first page to first, {mode}',mode,RANK_HISTORY,rank_prefix)

def rank_boundary(s):
    s.send('NEEDLE')
    latest='record --with-a-long-option NEEDLE-new'
    assert listed(s)[0][1][3:]==latest,listed(s)
    s.send(b'\x1b[A')
    ghost(s,latest,'NEEDLE')
    s.send(b'\t')
    assert probe(s)==latest and not listed(s)
    assert not (s.home/'executed').exists()
run('ranking: recent word-boundary match ignores match position',
    'omz',"fc -p $HOME/rank-boundary 100\nprint -s -- 'record NEEDLE-old'\nprint -s -- 'record --with-a-long-option NEEDLE-new'\n",rank_boundary)

def rank_abbreviation(s):
    s.send('g f')
    assert listed(s)[0][1][3:]=='git fetch recent-repo-with-longer-options',listed(s)
    s.send(b'\x1b[A\t')
    assert probe(s)=='git fetch recent-repo-with-longer-options' and not listed(s)
run('ranking: recent abbreviation match uses last-use order',
    'omz',"fc -p $HOME/rank-abbrev 100\nprint -s -- 'git fetch a'\nprint -s -- 'git fetch recent-repo-with-longer-options'\n",rank_abbreviation)

def rank_levels(s):
    s.send('record TIER')
    assert [line[3:] for _,line in listed(s)][:3]==[
        "echo 'record TIER-recent-substring'",'record TIER-older-prefix','record TIER'],listed(s)
run('ranking: recent substring precedes older prefix and exact matches',
    'omz',"fc -p $HOME/rank-tiers 100\nprint -s -- 'record TIER'\nprint -s -- 'record TIER-older-prefix'\nprint -s -- \"echo 'record TIER-recent-substring'\"\n",rank_levels)

def rank_reuse(s):
    command='record RERUN-longer-command'
    s.send('record RERUN')
    assert listed(s)[0][1][3:]=='record RERUN-b'
    clean(s,command+'\r')
    assert (s.home/'executed').read_text()=='RERUN-longer-command\n'
    s.send('record RERUN')
    rows=listed(s)
    assert rows[0][1][3:]==command and len(rows)==3,rows
    s.snapshot('reexecuted-command-promoted-once')
    s.send(b'\x1b[B\x1b[A')
    assert listed(s)==rows and probe(s)=='record RERUN'
    assert (s.home/'executed').read_text()=='RERUN-longer-command\n'
run('ranking: executing an older command promotes it without duplicates or navigation changes',
    'omz',"fc -p $HOME/rank-rerun 100\nprint -s -- 'record RERUN-longer-command'\nprint -s -- 'record RERUN-a'\nprint -s -- 'record RERUN-b'\n",rank_reuse)

def rank_recent(s):
    s.send(RANK_PREFIX)
    assert listed(s)[0][1][3:]==RANK_LATEST
    clean(s,'')
    s.send(b'\x1b[B')
    assert listed(s)[0][1][3:]==RANK_LATEST
run('ranking: fuzzy and empty-input menus share the same last-use order',
    'omz',RANK_HISTORY,rank_recent)

def rank_short(s):
    s.send('ec')
    assert listed(s)[0][1][3:]=='echo newest-longer-command',listed(s)
run('ranking: two-character query uses the same recency preference',
    'omz',"fc -p $HOME/rank-short 100\nprint -s -- 'echo a'\nprint -s -- 'echo newest-longer-command'\n",rank_short)

# Each query demonstrates a newer non-prefix match beating an older prefix.
for query, latest in [('g f', 'git fetch recent'), ('ab', 'record aXb'), ('ABC', 'record xABC-tail')]:
    def rank_cross_kind(s, query=query, latest=latest):
        s.send(query)
        assert [line[3:] for _,line in listed(s)]==[latest,query+'-older'],listed(s)
        s.send(b'\x1b[A\t')
        assert probe(s)==latest and not (s.home/'executed').exists()
    history='fc -p $HOME/cross-kind 100\n'+''.join('print -s -- '+shlex.quote(c)+'\n' for c in (query+'-older',latest))
    run('ranking: newer abbreviation, subsequence or substring wins over prefix: '+query,
        'omz',history,rank_cross_kind)

# The short command lies between two long commands: neither long nor short gets a bonus.
LONG_COMMANDS=['record LONG-old-'+('a'*1200),'record LONG-short','record LONG-new-'+('b'*2400)]
LONG_HISTORY='fc -p $HOME/long-rank 100\n'+''.join('print -s -- '+shlex.quote(c)+'\n' for c in LONG_COMMANDS)
def rank_long(s):
    for index in (1,2,3):
        # A non-prefix query keeps the native 2400-character gray suggestion
        # from filling the entire screen before the menu can be shown.
        clean(s,'LONG')
        s.send(('\x1b'+str(index)).encode())
        assert probe(s)==LONG_COMMANDS[-index],index
        assert not (s.home/'executed').exists()
    return {'lengths_in_order':[len(c) for c in reversed(LONG_COMMANDS)],'rule':'last use, independent of length'}
run('ranking: 2400-character and 1200-character commands are equal to short commands',
    'omz',LONG_HISTORY,rank_long)

# Matching still rejects loose noise and caps only non-contiguous single-token matches.
def rank_filter(s):
    s.send('ab')
    expected=['record a'+str(i)+'b' for i in range(6,2,-1)]+['record ab-old']
    assert [line[3:] for _,line in listed(s)]==expected,listed(s)
    s.snapshot('recent-fuzzy-cap-and-noise-filter')
run('ranking: time-first order retains compact-subsequence cap and noise filtering',
    'omz','fc -p $HOME/filter-rank 100\n'+''.join('print -s -- '+shlex.quote(c)+'\n' for c in
        ['record ab-old']+['record a'+str(i)+'b' for i in range(1,7)]+['record a-too-many-characters-b']),rank_filter)

# User-entered metacharacters are literal text, not a shell pattern.
def rank_literal(s):
    s.send('a[')
    assert [line[3:] for _,line in listed(s)]==['record newer-a[','a[-older'],listed(s)
run('ranking: literal pattern characters keep recent-first matching',
    'omz',"fc -p $HOME/literal-rank 100\nprint -s -- 'a[-older'\nprint -s -- 'record newer-a['\nprint -s -- 'record irrelevant-aX'\n",rank_literal)

ASYNC_PROBE = r'''
functions[_ec_original_probe]=$functions[probe]
probe() {
  _ec_original_probe
  print -rl -- "${#_easyCmd_cache}" "$_easyCmd_cache_revision" "$_easyCmd_refresh_fd" "$_easyCmd_refresh_generation" > $HOME/async-state
  print -rl -- "${_easyCmd_cache[@]}" > $HOME/cache-contents
}
functions[_ec_original_redraw]=$functions[_easyCmd_refresh_redraw]
_easyCmd_refresh_redraw() {
  print -r -- "$_easyCmd_cache_revision" > $HOME/cache-ready
  _ec_original_redraw
}
functions[_ec_original_refresh]=$functions[_easyCmd_refresh]
_easyCmd_refresh() {
  print -r -- "$sysparams[pid]" >> $HOME/workers
  (( ${EC_TEST_DELAY:-0} )) && sleep "$EC_TEST_DELAY"
  _ec_original_refresh
}
_ec_request_new() {
  print -s -- 'record MANUAL-NEW'
  _easyCmd_refresh_request
}
zle -N _ec_request_new
bindkey -M main '^Xr' _ec_request_new
bindkey -M viins '^Xr' _ec_request_new
'''


def async_wait(s, revision=1):
    deadline = time.monotonic() + 5
    target = s.home / 'cache-ready'
    while not target.exists() or int(target.read_text()) < revision:
        assert time.monotonic() < deadline, 'background cache did not finish'
        s.read(.02)
    s.read(.05)


def async_typing(s):
    s.send('record MANUAL', .02)
    started = time.monotonic()
    assert probe(s) == 'record MANUAL'
    assert time.monotonic() - started < .55, 'input waited for background work'
    assert (s.home/'async-state').read_text().splitlines()[1] == '0'
    async_wait(s)
    assert probe(s) == 'record MANUAL'
    assert listed(s), 'completed cache must refresh the unchanged query'
    assert not (s.home/'executed').exists()
    assert b'bad file descriptor' not in s.raw.lower()


run('async: delayed first refresh accepts typing before history is ready',
    'omz', ASYNC_PROBE+'\nEC_TEST_DELAY=0.8\n', async_typing)


def async_superseded(s):
    s.send(b'\x18r\x18r', .02)
    assert probe(s) == ''
    assert (s.home/'async-state').read_text().splitlines()[1] == '0'
    async_wait(s)
    probe(s)
    state = (s.home/'async-state').read_text().splitlines()
    assert state[1] == '1', 'an obsolete snapshot was published'
    assert state[2] == '', 'completed descriptor leaked'
    assert (s.home/'cache-contents').read_text().splitlines()[0] == 'record MANUAL-NEW'
    assert len((s.home/'workers').read_text().splitlines()) == 2, 'requests were not coalesced'


run('async: overlapping requests publish only the latest history snapshot',
    'omz', ASYNC_PROBE+'\nEC_TEST_DELAY=0.6\n', async_superseded)


def async_selection(s):
    async_wait(s)
    s.send('record MANUAL', .05)
    s.send(b'\x18r', .02)
    s.send(b'\x1b[B', .05)
    typed = probe(s)
    old_result = listed(s)
    old_selection = s.snapshot('selected-before-refresh')['selected_rows']
    selected_command = next(line[3:] for row, line in old_result if row == old_selection[0])
    async_wait(s, 2)
    assert probe(s) == typed
    assert listed(s) == old_result
    assert s.snapshot('selected-after-refresh')['selected_rows'] == old_selection
    assert (s.home/'cache-contents').read_text().splitlines()[0] == 'record MANUAL-NEW'
    s.send(b'\t', .05)
    assert probe(s) == selected_command
    assert not (s.home/'executed').exists()


run('async: new cache preserves the selected item and Tab accepts that same item',
    'omz', ASYNC_PROBE+'\nEC_TEST_DELAY=0.6\n', async_selection)


PARTIAL_REFRESH = r'''
_ec_partial_refresh() {
  _easyCmd_refresh_close
  (( ++_easyCmd_refresh_generation ))
  _easyCmd_refresh_started=$_easyCmd_refresh_generation
  exec {_easyCmd_refresh_fd}< <(print -rn -- 'incomplete snapshot'; sleep 0.3)
  zle -F "$_easyCmd_refresh_fd" _easyCmd_refresh_ready
}
zle -N _ec_partial_refresh
bindkey -M main '^Xp' _ec_partial_refresh
bindkey -M viins '^Xp' _ec_partial_refresh
_ec_stderr() { print -u2 -- 'ASYNC_STDERR_ALIVE'; }
zle -N _ec_stderr
bindkey -M main '^Xe' _ec_stderr
bindkey -M viins '^Xe' _ec_stderr
'''


def async_partial(s):
    async_wait(s)
    probe(s)
    previous = (s.home/'cache-contents').read_bytes()
    s.send(b'\x18p', .01)
    s.send('record MANUAL', .01)
    assert probe(s) == 'record MANUAL'
    s.read(.35)
    assert probe(s) == 'record MANUAL'
    assert (s.home/'cache-contents').read_bytes() == previous
    state = (s.home/'async-state').read_text().splitlines()
    assert state[1:3] == ['1', ''], 'truncated output was committed or descriptor leaked'
    s.send(b'\x18e', .05)
    assert b'ASYNC_STDERR_ALIVE' in s.raw, 'cleanup redirected shell stderr'


run('async: partial output never blocks typing or replaces a complete cache',
    'omz', ASYNC_PROBE+PARTIAL_REFRESH, async_partial)


def async_interrupt(s):
    for _ in range(4):
        s.send(b'\x03', .04)
    s.send('record MANUAL', .02)
    assert probe(s) == 'record MANUAL'
    async_wait(s)
    assert probe(s) == 'record MANUAL'
    assert listed(s)
    assert not (s.home/'executed').exists()
    assert (s.home/'async-state').read_text().splitlines()[2] == ''


run('async: repeated Ctrl-C recovers and leaves no active cache descriptor',
    'omz', ASYNC_PROBE+'\nEC_TEST_DELAY=0.6\n', async_interrupt)


def async_commands(s):
    for index in range(4):
        s.send(f'record FAST-{index}\r', .04)
    async_wait(s)
    assert (s.home/'executed').read_text().splitlines() == [f'FAST-{i}' for i in range(4)]
    assert probe(s) == ''
    assert (s.home/'async-state').read_text().splitlines()[2] == ''
    s.read(.7)
    workers = (s.home/'workers').read_text().splitlines()
    assert all(not Path('/proc', pid).exists() for pid in workers), 'background worker leaked'
    assert not re.search(rb'(write error|bad file descriptor)', s.raw.lower())


run('async: rapid commands execute once and canceled workers exit',
    'omz', ASYNC_PROBE+'\nEC_TEST_DELAY=0.6\n', async_commands)


LARGE_ASYNC_HISTORY = r'''
fc -p $HOME/large-async-history 10000
for n in {1..2500}; do print -s -- "record item-$n-${(l:80::x:)}"; done
print -s -- 'record 中文 $HOME $(false) `false` [a]*? \\ tail  '
print -s -- 'record duplicate'
print -s -- 'record duplicate'
print -s -- $'record multiline\nnot-a-separate-command'
_ec_original_refresh
print -rl -- "${_easyCmd_cache[@]}" > $HOME/expected-cache
_easyCmd_cache=()
'''


def async_large(s):
    async_wait(s)
    probe(s)
    expected = (s.home/'expected-cache').read_bytes()
    assert len(expected) > 65536
    assert (s.home/'cache-contents').read_bytes() == expected, 'pipe changed historical text or order'
    assert not (s.home/'executed').exists()
    assert (s.home/'async-state').read_text().splitlines()[2] == ''


run('async: multi-chunk pipe preserves Unicode, literal shell text and exact ordering',
    'omz', ASYNC_PROBE+LARGE_ASYNC_HISTORY, async_large)


def async_fallback(s):
    assert probe(s) == ''
    assert int((s.home/'async-state').read_text().splitlines()[0]) > 0
    s.send('record MANUAL', .05)
    assert listed(s)


run('async: missing system module keeps synchronous history functionality',
    'vi', ASYNC_PROBE+'\n_easyCmd_async_available=0\n', async_fallback)

DIM_MENU = r'''
EASYCMD_COLOR_TEXT=fg=246
EASYCMD_COLOR_MATCH=fg=#5f9f5f
EASYCMD_COLOR_HOVER=bg=235,fg=246
EASYCMD_COLOR_HOVER_MATCH=fg=#5f9f5f
_ec_gray_redraw() {
  # Model an autosuggestion highlight extending over the old POSTDISPLAY menu.
  region_highlight+=("${#BUFFER} 100000 fg=8")
  _easyCmd_compose
  _easyCmd_refresh_request
  zle -R
}
zle -N _ec_gray_redraw
bindkey -M main '^Xg' _ec_gray_redraw
bindkey -M viins '^Xg' _ec_gray_redraw
'''


def dim_menu(s):
    body, match, background = FG_BG_256[246], '5f9f5f', FG_BG_256[235]

    def palette(selected):
        rows = listed(s)
        assert len(rows) == 10, rows
        result = []
        for index, (y, text) in enumerate(rows, 1):
            colors = [s.screen.buffer[y][x].fg for x in range(len(text))]
            assert {c for c, ch in zip(colors, text) if ch != ' '} == {body, match}, (index, colors)
            assert all(s.screen.buffer[y][x].bg == (background if index == selected else 'default')
                       for x in range(s.cols-1)), 'stale or inconsistent selection background'
            result.append(colors)
        return result

    s.send('record MANUAL', .005)
    deadline = time.monotonic() + 3
    while len(listed(s)) != 10:
        assert time.monotonic() < deadline, 'menu did not appear'
        s.read(.005)
    first = palette(0)
    s.snapshot('dim-first-appearance')
    s.read(.4)  # Let autosuggestion/history callbacks finish.
    assert palette(0) == first
    s.send(b'\x18g', .2)
    assert palette(0) == first, 'overlapping suggestion highlight changed menu brightness'
    s.snapshot('dim-after-refresh')
    for index, key in [(1, b'\x1b[B'), (2, b'\x1b[B'), (1, b'\x1b[A')]:
        s.send(key, .08)
        assert palette(index) == first, 'navigation changed text color'
    assert probe(s) == 'record MANUAL'
    s.send('X', .1)
    assert probe(s) == 'record MANUALX' and not listed(s)
    return {'text': body, 'match': match, 'background': background,
            'checks': ['first appearance', 'idle callbacks', 'overlapping gray suggestion',
                       'background history refresh', 'navigation', 'editing preserves real input']}


for dim_cols in (80, 100):
    run(f'menu colors: fixed dim text through redraws at {dim_cols} columns',
        'omz', DIM_MENU, dim_menu, cols=dim_cols)

NATIVE_PROMPT_MENU = DIM_MENU + r'''
fc -p $HOME/native-prompt-history 100
for n in {01..25}; do print -rs -- "cd dir-$n"; done
mkdir -p dir-{01..25}
# Inspect live POSTDISPLAY before the normal widget wrapper detaches the menu.
_ec_live_menu_probe() {
  print -r -- "$POSTDISPLAY" > $HOME/live-postdisplay
  print -r -- "$BUFFER" > $HOME/live-buffer
  print -rl -- "${region_highlight[@]}" > $HOME/live-highlights
}
zle -N easyCmd-test-live-menu _ec_live_menu_probe
_ec_bind_live_menu_probe() { bindkey -M "$KEYMAP" '^X!' easyCmd-test-live-menu; }
add-zle-hook-widget line-init _ec_bind_live_menu_probe
'''


def native_prompt_menu(s):
    # Keep ys and vi-mode's actual right prompt. Its keymap hook synchronously
    # runs reset-prompt; replacing RPROMPT with '' hid the duplicate-menu bug.
    s.send('print -l -- filler-{01..30}\r', .3)

    def one_menu(count, first=0):
        rows = listed(s)
        numbers = [int(text[:2]) for _, text in rows]
        assert numbers == list(range(first, first+count)), ('duplicate/stale screen menu', numbers)
        for y, text in rows:
            assert {s.screen.buffer[y][x].fg for x, ch in enumerate(text) if ch != ' '} == {
                FG_BG_256[246], '5f9f5f'}, ('menu brightness changed', text)
        s.send(b'\x18!', .03)
        post = (s.home/'live-postdisplay').read_text()
        assert len(re.findall(r'(?m)^(?: [0-9]|[1-9]\d) ', post)) == count, ('duplicate POSTDISPLAY menu', post)
        highlights = (s.home/'live-highlights').read_text().splitlines()
        owned = [entry for entry in highlights if 'memo=easyCmd' in entry]
        assert len(owned) == len(set(owned)), 'redraw accumulated duplicate highlights'

    for ch in 'cd ':
        s.send(ch, .2)
        one_menu(10)
    s.read(.3)
    one_menu(10)
    s.snapshot('one-cd-menu-with-native-ys-and-vi-right-prompt')
    assert (s.home/'live-buffer').read_text() == 'cd \n'
    s.send(b'\x1b[B'*11, .15)
    one_menu(min(20, s.rows-4))
    s.send(b'\x07', .1)
    assert not listed(s), 'dismissal left a menu behind'
    assert probe(s) == 'cd '
    s.send(b'\x03', .15)
    assert not listed(s), 'Ctrl-C left old menu rows'
    for ch in 'cd ':s.send(ch, .15)
    one_menu(10)
    s.send(b'\x1b', .2)
    assert not listed(s), 'vi command mode left a menu behind'
    s.send('i', .1)
    one_menu(10)
    return {'checks': ['actual ys prompt and vi-mode right prompt', 'paced cd input',
                       'one menu in screen and live POSTDISPLAY', 'fixed dim text',
                       'no duplicate highlights', 'expansion', 'Ctrl-G', 'Ctrl-C', 'Esc and insert mode']}


for native_cols in (80, 100):
    run(f'native prompt: one menu through vi-mode redraw at {native_cols} columns',
        'omz', NATIVE_PROMPT_MENU, native_prompt_menu, cols=native_cols, rows=30, native_prompt=True)

PROMPT_COUNTER = r'''
VI_MODE_RESET_PROMPT_ON_MODE_CHANGE=true
_ec_count_prompt() { print -r -- refresh >> $HOME/prompt-refreshes; }
PROMPT='$(_ec_count_prompt)hf> '
'''


def prompt_work(s):
    def count():
        return len((s.home/'prompt-refreshes').read_text().splitlines())
    before = count()
    for key in ('r', 'e', 'c', '\x7f'):
        s.send(key, .08)
    assert probe(s) == 're'
    assert count() == before, 'ordinary typing/backspace reran the whole prompt'
    s.send(b'\x1b', .2)
    assert count() > before, 'actual vi command-mode transition did not refresh'
    before = count()
    s.send('i', .1)
    assert count() > before, 'actual insert-mode transition did not refresh'


run('native prompt: edits skip redundant prompt work but real vi transitions refresh',
    'omz', PROMPT_COUNTER, prompt_work)

COMPAT_STATE = r'''
FUNCNEST=80
typeset -gi _ec_other_redraw_calls=0
_ec_other_redraw() { (( ++_ec_other_redraw_calls )); return 0; }
add-zle-hook-widget line-pre-redraw _ec_other_redraw
_ec_compat_probe() {
  print -rl -- "$KEYMAP" "$VI_KEYMAP" "$REGION_ACTIVE" "$BUFFER" "$_ec_other_redraw_calls" "$FUNCNEST" > $HOME/compat-state
}
zle -N easyCmd-test-compat _ec_compat_probe
_ec_compat_bind() {
  local map
  for map in easyCmd-map-main easyCmd-map-viins easyCmd-map-vicmd; do
    bindkey -M "$map" '^X!' easyCmd-test-compat 2>/dev/null
  done
  return 0
}
add-zle-hook-widget line-pre-redraw _ec_compat_bind
'''


def compat_state(s):
    s.send(b'\x18!', .05)
    assert b'maximum nested' not in s.raw, 'hook dispatcher recursively called itself'
    state = (s.home/'compat-state').read_text().splitlines()
    assert state[5] == '80', 'compatibility code changed FUNCNEST'
    assert int(state[4]) > 0, 'another registered redraw hook was discarded'
    return state


def compat_typing(s):
    for ch in 'ls':s.send(ch, .07)
    assert compat_state(s)[3] == 'ls'
    clean(s, 'record MANUAL')
    assert len(listed(s)) == 10
    s.send(b'\x1b[B', .1)
    assert compat_state(s)[3] == 'record MANUAL'
    s.send(b'\x07', .1)
    assert not listed(s)
    state = compat_state(s)
    assert state[3] == 'record MANUAL'
    assert not state[1].startswith('easyCmd-map-'), 'private keymap leaked into vi prompt'
    # Repeated loading must not recreate the dispatcher cycle or wrap vi hooks again.
    for _ in range(2):
        clean(s, 'source $HOME/easyCmd.zsh')
        s.send(b'\r', .3)
        s.send('ls', .1)
        assert compat_state(s)[3] == 'ls'
    assert 'easyCmd-map-' not in '\n'.join(s.screen.display)
    assert not re.search(rb'(read-only|bad pattern|parse error|maximum nested)', s.raw)
    return {'checks': ['paced ls input', 'history menu', 'native gray suggestion',
                       'other hooks retained', 'FUNCNEST unchanged', 'repeated source', 'native vi indicator']}


run('compat: current vi redraw with legacy syntax highlighting does not recurse',
    'omz', COMPAT_STATE, compat_typing, native_prompt=True)


def compat_visual(s):
    s.send('echo hello', .15)
    for key, mode, region, shape in [(b'\x1b', 'vicmd', '0', b'2'),
                                     ('v', 'visual', '1', b'4'),
                                     ('v', 'vicmd', '0', b'2'),
                                     ('i', None, '0', b'6')]:
        s.send(key, .2)
        state = compat_state(s)
        assert state[1] == mode if mode else state[1] in ('main', 'viins')
        assert state[2] == region, state
        assert re.findall(rb'\x1b\[(\d+) q', s.raw)[-1] == shape, 'wrong native vi cursor shape'
        assert state[3] == 'echo hello'
    return {'checks': ['Esc enters normal mode', 'v enters visual selection',
                       'v restores normal cursor', 'i restores insert cursor', 'input unchanged']}


run('compat: visual selection and cursor restoration keep new vi-mode behavior',
    'omz', COMPAT_STATE+r'''
VI_MODE_SET_CURSOR=true
VI_MODE_CURSOR_NORMAL=2
VI_MODE_CURSOR_INSERT=6
VI_MODE_CURSOR_VISUAL=4
''', compat_visual, native_prompt=True)


report = {
    'plugin': PLUGIN,
    'selection_palette': {'background': HOVER_BG, 'text': HOVER_FG, 'match': HOVER_MATCH,
                          'text_contrast': contrast(HOVER_FG, HOVER_BG),
                          'match_contrast': contrast(HOVER_MATCH, HOVER_BG)},
    'terminal': str(args.xterm_headless) if args.xterm_headless else 'pyte with CPR replies',
    'sha256': hashlib.sha256(Path(PLUGIN).read_bytes()).hexdigest(),
    'matrix': matrix,
    'edges': edge_results,
}
(ARTIFACTS / 'results.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
passed = all(r['pass'] for r in matrix) and all(r['passed'] for r in edge_results)
print(f"{'PASS' if passed else 'FAIL'}: {len(matrix)} configurations, {len(edge_results)} edge cases; {ARTIFACTS / 'results.json'}")
if not passed:
    for r in matrix + edge_results:
        if 'error' in r:
            print(r['error'])
sys.exit(not passed)
