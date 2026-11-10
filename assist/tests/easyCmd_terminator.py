#!/usr/bin/env python3
"""Real GTK3/VTE integration using an offscreen window and synthetic history.

Run with /usr/bin/python3 (gi and Terminator must be installed). DISPLAY must
be available. Never reads or changes the desktop clipboard or user history.
"""
import importlib.util
import os
from pathlib import Path
import shlex
import signal
import tempfile
import time
from types import SimpleNamespace
import uuid

import gi
gi.require_version('Gtk', '3.0')
gi.require_version('Gdk', '3.0')
gi.require_version('Vte', '2.91')
from gi.repository import Gdk, GLib, Gtk, Vte

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('easycmd_region', ROOT / 'easyCmd_terminator.py')
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)


def pump(seconds=.06):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        while Gtk.events_pending():
            Gtk.main_iteration_do(False)
        time.sleep(.002)


def wait(predicate, timeout=3):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        pump(.01)
        if predicate():
            return
    raise AssertionError('timed out waiting for VTE/zsh')


def main():
    assert Gtk.init_check()[0], 'A GTK display is required'
    with tempfile.TemporaryDirectory(prefix='easyCmd-vte-') as directory:
        home = Path(directory)
        runtime = home / 'run'
        runtime.mkdir(mode=0o700)
        exchange = runtime / 'easycmd-mouse-v1'
        exchange.mkdir(mode=0o700)
        prefix = ''
        if os.environ.get('EASYCMD_TEST_OMZ'):
            prefix = f'''ZSH={shlex.quote(str(Path.home()/'.oh-my-zsh'))}
ZSH_CACHE_DIR=$HOME/cache
ZSH_COMPDUMP=$HOME/zcompdump
DISABLE_AUTO_UPDATE=true
zstyle ':omz:update' mode disabled
ZSH_THEME=ys
plugins=(git vi-mode zsh-autosuggestions zsh-syntax-highlighting)
source $ZSH/oh-my-zsh.sh
'''
        (home / '.zshrc').write_text(prefix + r'''
HISTFILE=$HOME/history
HISTSIZE=10000
SAVEHIST=0
PROMPT='ec> '
''' + ('bindkey -v\n' if prefix else 'bindkey -e\n') + r'''
record() { print -r -- "$*" >> $HOME/executed; }
for n in {01..15}; do print -s -- "record PICK-$n"; done
print -s -- 'record 中文-PICK'
source ''' + shlex.quote(str(ROOT / 'easyCmd.zsh')) + r'''
probe() { print -r -- "$BUFFER" > $HOME/buffer; print -r -- "$_easyCmd_mouse_enabled" > $HOME/mode; }
zle -N probe
bindkey '^Xb' probe
_ready() { : > $HOME/ready; }
add-zle-hook-widget line-init _ready
''')
        window = Gtk.OffscreenWindow()
        vte = Vte.Terminal()
        window.add(vte)
        window.set_default_size(902, 542)
        window.show_all()
        pump()
        identity = uuid.uuid4()
        env = [f'HOME={home}', f'ZDOTDIR={home}', f'XDG_RUNTIME_DIR={runtime}',
               f'TERMINATOR_UUID={identity.urn}', 'TERM=xterm-256color', 'LC_ALL=C.UTF-8']
        ok, pid = vte.spawn_sync(Vte.PtyFlags.DEFAULT, str(home), ['/usr/bin/zsh', '-d', '-i'],
                                 env, GLib.SpawnFlags.DEFAULT, None, None)
        assert ok
        terminal = SimpleNamespace(uuid=identity, get_vte=lambda: vte)
        region = bridge.MenuRegion(terminal, exchange, bridge.pty_identity(vte))
        sent = []
        original_send = region.send
        def send(cell, release=False):
            sent.append((cell, release))
            original_send(cell, release)
        region.send = send

        def feed(text):
            vte.feed_child(text.encode())
            pump()

        def probe():
            (home / 'buffer').unlink(missing_ok=True)
            feed('\x18b')
            wait(lambda: (home / 'buffer').exists())
            return (home / 'buffer').read_text().rstrip('\n')

        def event(x, y, button=1, state=0, kind=Gdk.EventType.BUTTON_PRESS):
            padding = vte.get_style_context().get_padding(Gtk.StateFlags.NORMAL)
            return SimpleNamespace(x=padding.left + (x-.5)*vte.get_char_width(),
                                   y=padding.top + (y-.5)*vte.get_char_height(),
                                   button=button, state=state, type=kind)

        def menu_cell(index=0):
            metadata = region.read_menu()
            assert metadata is not None, 'valid bridge metadata missing'
            top = int(vte.get_vadjustment().get_value())
            for y in range(1, vte.get_row_count()+1):
                if region.row_text(top+y-1, vte.get_column_count()) == metadata[-1][index]:
                    return event(5, y)
            raise AssertionError('rendered menu missing')

        def click(e):
            assert region.on_press(vte, e)
            pump()
            assert region.on_release(vte, e)
            pump()

        try:
            wait(lambda: (home / 'ready').exists())
            feed('PICK')
            wait(lambda: region.read_menu() is not None)
            assert probe() == 'PICK'
            assert (home / 'mode').read_text().strip() == '2'
            first = menu_cell()
            metadata = region.read_menu()
            assert region.hit(first, metadata)
            print('PASS VTE sees exact menu; zsh uses region mode', flush=True)

            start = len(sent)
            assert not region.on_press(vte, event(5, 1))
            assert not region.on_release(vte, event(5, 1))
            for button in (2, 3):
                assert not region.on_press(vte, event(5, int(first.y / vte.get_char_height())+1, button))
            shifted = menu_cell()
            shifted.state = Gdk.ModifierType.SHIFT_MASK
            assert not region.on_press(vte, shifted)
            assert len(sent) == start
            print('PASS outside clicks, right/middle buttons and Shift selection stay native', flush=True)

            click(first)
            expected = 'record 中文-PICK'
            assert probe() == expected
            assert not (home / 'executed').exists()
            print('PASS one click fills a Unicode command without executing', flush=True)

            # Native bracketed paste remains editable even with the menu visible.
            vte.paste_text('X')
            pump()
            assert probe() == expected + 'X'
            feed('\x15PICK')
            first = menu_cell()
            assert region.on_press(vte, first)
            pump()
            assert region.on_release(vte, event(5, 1))
            pump()
            assert probe() == 'PICK'
            assert sent[-1] == ((0, 0), True)
            print('PASS paste preserved; dragging out cancels the held menu click', flush=True)

            first = menu_cell()
            click(first)
            first = menu_cell()
            assert region.on_press(vte, first)
            duplicate = menu_cell()
            duplicate.type = Gdk.EventType._2BUTTON_PRESS
            start = len(sent)
            assert region.on_press(vte, duplicate)
            assert len(sent) == start
            pump()
            assert region.on_release(vte, first)
            wait(lambda: (home / 'executed').exists())
            assert (home / 'executed').read_text().splitlines() == ['中文-PICK']
            wait(lambda: not region.menu.exists())
            print('PASS double click executes exactly once; accepting input clears the region', flush=True)

            feed('PICK')
            wait(lambda: region.read_menu() is not None)
            first = menu_cell()
            valid = region.menu.read_bytes()
            region.menu.write_bytes(b'incomplete')
            assert not region.on_press(vte, first)
            region.menu.write_bytes(valid.replace(region.token.encode(), b'0'*32))
            assert not region.on_press(vte, first)
            region.menu.write_bytes(valid)
            old = region.read_menu()
            assert old
            window.set_default_size(722, 452)
            window.resize(722, 452)
            pump(.2)
            assert (vte.get_column_count(), vte.get_row_count()) != old[3:5], 'offscreen resize was not applied'
            assert region.hit(first, old) is None
            # ZLE may reuse POSTDISPLAY during SIGWINCH; only a freshly composed
            # menu is clickable. A harmless probe requests its regular redraw.
            probe()
            wait(lambda: region.read_menu() is not None)
            assert region.hit(menu_cell(), region.read_menu())
            print('PASS partial/stale metadata ignored; resize validates the new menu', flush=True)

            feed('\x07')
            wait(lambda: not region.menu.exists())
            assert not region.on_press(vte, first)
            print('PASS dismissal immediately returns all clicks to the terminal', flush=True)
        finally:
            region.close()
            assert not region.ready.exists() and not region.menu.exists()
            os.kill(pid, signal.SIGKILL)
            pump()
            window.destroy()


if __name__ == '__main__':
    main()
