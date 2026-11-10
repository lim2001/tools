"""Terminator GTK3 bridge: route only easyCmd menu left clicks to zsh.

Install beside other user plugins in ~/.config/terminator/plugins, then enable
EasyCmdMouseRegion in Terminator Preferences > Plugins. Requires easyCmd v32.
No mouse motion is sent to the shell; native selection, menus and scrolling
remain available. Runtime files contain only the current rendered menu.
"""
import fcntl
import os
from pathlib import Path
import secrets
import stat
import struct

import gi
gi.require_version('Gtk', '3.0')
gi.require_version('Gdk', '3.0')
gi.require_version('Vte', '2.91')
from gi.repository import Gdk, GLib, Gtk, Vte
import terminatorlib.plugin as plugin
from terminatorlib.terminator import Terminator

AVAILABLE = ['EasyCmdMouseRegion']
TIOCGPTN = 0x80045430  # Linux PTY master -> slave index.
MODIFIERS = (Gdk.ModifierType.SHIFT_MASK | Gdk.ModifierType.CONTROL_MASK |
             Gdk.ModifierType.MOD1_MASK | Gdk.ModifierType.SUPER_MASK)


def pty_identity(vte):
    pty = vte.get_pty()
    if pty is None:
        return None
    fd = pty.get_fd()
    try:
        number = struct.unpack('I', fcntl.ioctl(fd, TIOCGPTN, bytes(4)))[0]
        return fd, number
    except OSError:
        return None


class MenuRegion:
    def __init__(self, terminal, directory, identity):
        self.terminal = terminal
        self.vte = terminal.get_vte()
        self.identity = identity
        uuid = str(terminal.uuid).removeprefix('urn:uuid:')
        if not uuid or any(c not in '0123456789abcdefABCDEF-' for c in uuid):
            raise ValueError('invalid terminal UUID')
        self.base = directory / f'{uuid}-{identity[1]}'
        self.ready = self.base.with_suffix('.ready')
        self.menu = self.base.with_suffix('.menu')
        self.token = secrets.token_hex(16)
        self.pressed = None
        self.handlers = [
            self.vte.connect('button-press-event', self.on_press),
            self.vte.connect('button-release-event', self.on_release),
        ]
        tmp = self.base.with_suffix('.ready.tmp')
        tmp.write_text(f'{os.getpid()} {self.token}\n')
        os.replace(tmp, self.ready)

    def close(self):
        for handler in self.handlers:
            self.vte.disconnect(handler)
        self.handlers.clear()
        try:
            if self.ready.read_text().split() == [str(os.getpid()), self.token]:
                self.ready.unlink(missing_ok=True)
                self.menu.unlink(missing_ok=True)
        except OSError:
            pass
        self.pressed = None

    def read_menu(self):
        """Treat missing, stale, partial or foreign metadata as a native click."""
        try:
            with self.menu.open('rb') as stream:
                meta = os.fstat(stream.fileno())
                if meta.st_uid != os.getuid() or meta.st_size > 128 * 1024:
                    return None
                fields = stream.read(128 * 1024 + 1).split(b'\0')
            if len(fields) != 7 or fields[-1] or fields[0] != b'1':
                return None
            if fields[1].decode('ascii') != self.token:
                return None
            pid, cols, rows = map(int, fields[2:5])
            if pid <= 0 or not (8 <= cols <= 10000 and 1 <= rows <= 10000):
                return None
            if (cols, rows) != (self.vte.get_column_count(), self.vte.get_row_count()):
                return None
            if pty_identity(self.vte) != self.identity:
                return None
            if os.readlink(f'/proc/{pid}/fd/0') != f'/dev/pts/{self.identity[1]}':
                return None
            if os.getpgid(pid) != os.tcgetpgrp(self.identity[0]):
                return None
            lines = tuple(line.rstrip(' ') for line in fields[5].decode('utf-8').split('\n'))
            if not (1 <= len(lines) <= 20) or not all(lines):
                return None
            return (meta.st_ino, meta.st_mtime_ns, pid, cols, rows, lines)
        except (OSError, ValueError, UnicodeError):
            return None

    def cell(self, event):
        padding = self.vte.get_style_context().get_padding(Gtk.StateFlags.NORMAL)
        width, height = self.vte.get_char_width(), self.vte.get_char_height()
        if width <= 0 or height <= 0:
            return None
        x = int((event.x - padding.left) // width)
        y = int((event.y - padding.top) // height)
        if not (0 <= x < self.vte.get_column_count() - 1 and 0 <= y < self.vte.get_row_count()):
            return None
        return x + 1, y + 1

    def row_text(self, row, cols):
        if hasattr(self.vte, 'get_text_range_format'):
            result = self.vte.get_text_range_format(Vte.Format.TEXT, row, 0, row, cols - 1)
            text = result[0] if isinstance(result, tuple) else result
        else:
            text = self.vte.get_text_range(row, 0, row, cols - 1, None)[0]
        return (text or '').rstrip('\n').rstrip(' ')

    def hit(self, event, metadata):
        cell = self.cell(event)
        if cell is None:
            return None
        adjustment = self.vte.get_vadjustment()
        top = adjustment.get_value()
        # Scrolled-back copies of old menus must never be interactive.
        if abs(top - max(0, adjustment.get_upper() - adjustment.get_page_size())) > 0.5:
            return None
        _, _, _, cols, rows, lines = metadata
        absolute = int(top) + cell[1] - 1
        try:
            index = lines.index(self.row_text(absolute, cols))
        except ValueError:
            return None
        first = absolute - index
        cursor_row = self.vte.get_cursor_position()[1]
        if first <= cursor_row or first + len(lines) > int(top) + rows:
            return None
        if any(self.row_text(first + i, cols) != line for i, line in enumerate(lines)):
            return None
        # The shell may have published a different menu while GTK read the rows.
        if self.read_menu() != metadata:
            return None
        return cell

    def send(self, cell, release=False):
        self.vte.feed_child(f'\x1b[<0;{cell[0]};{cell[1]}{"m" if release else "M"}'.encode())

    def on_press(self, _vte, event):
        if event.button != 1 or event.state & MODIFIERS:
            return False
        # GTK additionally emits 2BUTTON_PRESS/3BUTTON_PRESS. zsh already
        # recognizes pairs of real press/release events; never send duplicates.
        if event.type != Gdk.EventType.BUTTON_PRESS:
            return self.pressed is not None
        self.pressed = None
        metadata = self.read_menu()
        if metadata is None:
            return False
        cell = self.hit(event, metadata)
        if cell is None:
            return False
        self.vte.grab_focus()
        self.vte.unselect_all()
        self.pressed = metadata
        self.send(cell)
        return True

    def on_release(self, _vte, event):
        if event.button != 1 or self.pressed is None:
            return False
        pressed, self.pressed = self.pressed, None
        metadata = self.read_menu()
        if metadata == pressed:
            cell = None if event.state & MODIFIERS else self.hit(event, metadata)
            self.send(cell or (0, 0), release=True)
        # A native drag which began outside the menu never enters this branch.
        return True


class EasyCmdMouseRegion(plugin.Plugin):
    capabilities = ['easycmd_mouse_region']

    def __init__(self):
        self.watched = {}
        self.timer = None
        self.directory = None
        runtime = os.environ.get('XDG_RUNTIME_DIR')
        if not runtime:
            return
        directory = Path(runtime) / 'easycmd-mouse-v1'
        directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            return
        directory.chmod(0o700)
        self.directory = directory
        self.update_watched()
        # New tabs/splits are discovered locally; no subprocesses or shell polls.
        self.timer = GLib.timeout_add(250, self.update_watched)

    def update_watched(self):
        terminals = list(Terminator().terminals)
        for terminal, region in list(self.watched.items()):
            if terminal not in terminals or pty_identity(region.vte) != region.identity:
                region.close()
                del self.watched[terminal]
        for terminal in terminals:
            if terminal in self.watched or not getattr(terminal, 'vte', None):
                continue
            identity = pty_identity(terminal.get_vte())
            if identity is not None:
                self.watched[terminal] = MenuRegion(terminal, self.directory, identity)
        return True

    def unload(self):
        if self.timer is not None:
            GLib.source_remove(self.timer)
            self.timer = None
        for region in self.watched.values():
            region.close()
        self.watched.clear()
