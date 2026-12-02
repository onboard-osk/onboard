#!/usr/bin/python3

# Copyright © 2015-2017 marmuta <marmvta@gmail.com>
#
# This file is part of Onboard.
#
# Onboard is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 3 of the License, or
# (at your option) any later version.
#
# Onboard is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program. If not, see <http://www.gnu.org/licenses/>.

import os
import sys
import time
import tempfile
import re
import subprocess
import unittest
from contextlib import contextmanager, ExitStack

import dbus
from dbus.mainloop.glib import DBusGMainLoop

from Onboard.Version import require_gi_versions
require_gi_versions()
from gi.repository import GLib, Gtk

from Onboard.utils import Rect
from Onboard.LanguageSupport import LanguageDB
from Onboard.definitions import Handle


DBUS_NAME = "org.onboard.Onboard"
DBUS_PATH  = "/org/onboard/Onboard/Keyboard"
DBUS_IFACE = "org.onboard.Onboard.Keyboard"

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
DEFAULT_LOCALE = "en_US.UTF-8"
STARTUP_TIMEOUT = 20.0
SHUTDOWN_TIMEOUT = 5.0


class _TestGUIBase(unittest.TestCase):

    class OnboardRemoteInstance:
        def __init__(self, p, bus):
            self.process = p
            self._bus = bus
            self._keyboard = None
            self._keys = []

        def get_keyboard(self):
            if self._keyboard is None:
                proxy = self._bus.get_object(DBUS_NAME, DBUS_PATH)
                self._keyboard = dbus.Interface(proxy, DBUS_IFACE)
            return self._keyboard

        def get_keys(self):
            # Refresh on every call so layer changes cannot leave stale labels.
            self._keys = []
            keyboard = self.get_keyboard()
            for id, extents, labels, states in keyboard.GetKeyState():
                key = type("Key", (), {})()
                key.id = id
                key.labels = labels
                key.screen_rect = Rect(*extents)
                for name, value in states.items():
                    setattr(key, name, value)
                self._keys.append(key)

            return self._keys

        def char_to_key_id(self, char):
            if char == " ":
                return "SPCE"
            for key in self.get_keys():
                if char in key.labels.values():
                    return key.id
            else:
                raise ValueError("unknown character '{}'".format(char))
            return ""

        def get_key(self, key_id):
            """ Center of key in screen coordinates """
            for key in self.get_keys():
                if key.id == key_id:
                    return key
            else:
                raise ValueError("unknown key_id '{}'".format(key_id))
            return None

        def get_key_center(self, key_id):
            """ Center of key in screen coordinates """
            key = self.get_key(key_id)
            x, y = key.screen_rect.get_center()
            return int(x), int(y)

    class TextWindow:
        """Little GTK4 window with an entry to capture Onboard's typing."""

        def __init__(self):
            self.loop = GLib.MainLoop()
            self.win = Gtk.Window()
            self.win.set_title("Onboard test input")
            self.win.set_default_size(300, 50)
            self.win.connect("close-request", self._on_close_request)
            self.entry = Gtk.Entry()
            self.win.set_child(self.entry)
            self._running = True
            self._closed = False
            self._text = ""
            self.win.present()
            self.entry.grab_focus()
            self._wait_until_mapped()

        def _on_close_request(self, *_args):
            self._running = False
            self.loop.quit()
            return False

        def _wait_until_mapped(self):
            deadline = time.monotonic() + STARTUP_TIMEOUT
            while not self.win.get_mapped() and time.monotonic() < deadline:
                self.process_events()
                time.sleep(0.01)
            self.process_events()

        def close(self):
            if not self._closed:
                self._text = self.entry.get_text()
                self._closed = True
                self._running = False
                self.process_events()
                self.loop.quit()
                self.win.close()
                self.process_events()
                self.win.destroy()
                self.process_events()
            return self._text

        def process_events(self):
            while self.loop.get_context().iteration(False):
                pass

        def run_loop(self):
            while self._running:
                self.loop.get_context().iteration()

    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory(prefix="test_onboard_")
        self._dir = self._tmp_dir.name
        self._user_dir = os.path.join(self._dir, "onboard")
        self._model_dir = os.path.join(self._user_dir, "models")
        self._config_home = os.path.join(self._dir, "config")
        self._cache_home = os.path.join(self._dir, "cache")
        self._schema_dir = os.path.join(self._dir, "schemas")
        os.makedirs(os.path.join(self._config_home, "dconf"), exist_ok=True)
        os.makedirs(self._cache_home, exist_ok=True)
        os.makedirs(self._schema_dir, exist_ok=True)

        # Compile the schema from this checkout, not whichever Onboard version
        # happens to be installed on the host.
        schema_env = dict(os.environ, LC_ALL="C", LANG="C")
        subprocess.check_call([
            "glib-compile-schemas",
            "--targetdir=" + self._schema_dir,
            os.path.join(PROJECT_ROOT, "data"),
        ], env=schema_env)

        # Use a fresh dconf database below the temporary XDG config home. The
        # fixed database name is safe because every test has its own home.
        self._dconf_db_name = "onboard_test"
        self._dconf_db_fn = os.path.join(self._config_home, "dconf",
                                         self._dconf_db_name)
        self._dconf_profile_fn = os.path.join(self._dir, "dconf_profile")
        self._write_file(self._dconf_profile_fn,
                         ["user-db:" + self._dconf_db_name])
        self._previous_dbus_session_bus_address = \
            os.environ.get("DBUS_SESSION_BUS_ADDRESS")
        bus_env = self._command_env()
        bus_env.pop("DBUS_SESSION_BUS_ADDRESS", None)
        self._dbus_daemon = subprocess.Popen(
            ["dbus-daemon", "--session", "--nofork", "--print-address=1"],
            env=bus_env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True)
        self._dbus_session_bus_address = \
            self._dbus_daemon.stdout.readline().strip()
        if not self._dbus_session_bus_address:
            self._dbus_daemon.terminate()
            self._dbus_daemon.wait(timeout=SHUTDOWN_TIMEOUT)
            raise RuntimeError("failed to start the test D-Bus session")
        os.environ["DBUS_SESSION_BUS_ADDRESS"] = \
            self._dbus_session_bus_address

        self._dconf_reset()  # clear everything
        self._bus = dbus.bus.BusConnection(
            self._dbus_session_bus_address,
            mainloop=DBusGMainLoop())

    def tearDown(self):
        if getattr(self, "_bus", None):
            self._bus.close()
        if self._previous_dbus_session_bus_address is None:
            os.environ.pop("DBUS_SESSION_BUS_ADDRESS", None)
        else:
            os.environ["DBUS_SESSION_BUS_ADDRESS"] = \
                self._previous_dbus_session_bus_address
        if getattr(self, "_dbus_daemon", None):
            if self._dbus_daemon.poll() is None:
                self._dbus_daemon.terminate()
                self._dbus_daemon.wait(timeout=SHUTDOWN_TIMEOUT)
            if self._dbus_daemon.stdout:
                self._dbus_daemon.stdout.close()
        if os.path.exists(self._dconf_db_fn):
            os.remove(self._dconf_db_fn)
        self._tmp_dir.cleanup()

    def _command_env(self, overrides=None):
        """Return the isolated environment shared by apps and test helpers."""
        env = dict(os.environ)
        env.pop("LANGUAGE", None)
        env.update({
            "DCONF_PROFILE": self._dconf_profile_fn,
            "GSETTINGS_BACKEND": "dconf",
            "GSETTINGS_SCHEMA_DIR": self._schema_dir,
            "XDG_DATA_HOME": self._dir,
            "XDG_CONFIG_HOME": self._config_home,
            "XDG_CACHE_HOME": self._cache_home,
            "LANG": DEFAULT_LOCALE,
            "LC_ALL": DEFAULT_LOCALE,
            # Geometry and pointer helpers intentionally test the X11 path.
            "GDK_BACKEND": "x11",
            "NO_AT_BRIDGE": "1",
        })
        overrides = overrides or {}
        if "LANG" in overrides and "LC_ALL" not in overrides:
            env["LC_ALL"] = overrides["LANG"]
        env.update(overrides)
        return env

    def assertRectInRange(self, r_result, r_expect, tolerance=0):
        for attr in Rect.attributes:
            with self.subTest(attribute=attr):
                expected = getattr(r_expect, attr)
                result = getattr(r_result, attr)
                self.assertInRange(result,
                                   expected - tolerance,
                                   expected + tolerance,
                                   "Rect." + attr)

    def assertInRange(self, value, begin, end, variable):
        self.assertTrue(begin <= value <= end,
                    "{}={} not in range {}..{}"
                    .format(variable, value, begin, end))

    def _key_center(self, rwin, key_id):
        frame = 5
        rkb = rwin.copy()

        # word suggestion row visible?
        if self._gsettings_get(
                "org.onboard.typing-assistance.word-suggestions", "enabled"):
            hws = (rwin.h - 2 * frame) / 6
            rkb.y += hws
            rkb.h -= hws

        h_key = (rkb.h - 2 * frame) / 5
        w_key = h_key

        if key_id == "move":
            x = rkb.right() - w_key / 2
            y = rkb.y + frame + 1.5 * h_key

        if key_id == "layer1":
            x = rkb.right() - w_key / 2
            y = rkb.y + frame + 3.5 * h_key

        if key_id == "NMLK":
            x = rkb.x + rkb.w * 0.7
            y = rkb.y + frame + 0.5 * h_key

        return int(x), int(y)

    def _get_window_rect(self):
        return self._get_window_landscape_rect()

    def _set_window_rect(self, r):
        self._set_window_landscape_rect(r)

    def _get_window_landscape_rect(self):
        return Rect(
            self._gsettings_get("org.onboard.window.landscape", "x"),
            self._gsettings_get("org.onboard.window.landscape", "y"),
            self._gsettings_get("org.onboard.window.landscape", "width"),
            self._gsettings_get("org.onboard.window.landscape", "height"))

    def _set_window_landscape_rect(self, r):
        self._gsettings_set("org.onboard.window.landscape", "x", r.x)
        self._gsettings_set("org.onboard.window.landscape", "y", r.y)
        self._gsettings_set("org.onboard.window.landscape", "width", r.w)
        self._gsettings_set("org.onboard.window.landscape", "height", r.h)

    def _get_window_portrait_rect(self):
        return Rect(
            self._gsettings_get("org.onboard.window.portrait", "x"),
            self._gsettings_get("org.onboard.window.portrait", "y"),
            self._gsettings_get("org.onboard.window.portrait", "width"),
            self._gsettings_get("org.onboard.window.portrait", "height"))

    def _set_window_portrait_rect(self, r):
        self._gsettings_set("org.onboard.window.portrait", "x", r.x)
        self._gsettings_set("org.onboard.window.portrait", "y", r.y)
        self._gsettings_set("org.onboard.window.portrait", "width", r.w)
        self._gsettings_set("org.onboard.window.portrait", "height", r.h)

    def _get_native_window_rect(self, process, title=None):
        """Read an application's visible X11 geometry through xdotool."""
        deadline = time.monotonic() + STARTUP_TIMEOUT
        env = self._command_env({"LC_ALL": "C", "LANG": "C"})
        while time.monotonic() < deadline:
            result = subprocess.run(
                ["xdotool", "search", "--onlyvisible", "--pid",
                 str(process.pid)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, env=env)
            window_ids = result.stdout.split()
            if title is not None:
                window_ids = [xid for xid in window_ids
                              if subprocess.check_output(
                                  ["xdotool", "getwindowname", xid],
                                  text=True, env=env).strip() == title]
            if len(window_ids) == 1:
                geometry = subprocess.check_output(
                    ["xdotool", "getwindowgeometry", "--shell",
                     window_ids[0]], text=True, env=env)
                values = dict(re.findall(r"^(X|Y|WIDTH|HEIGHT)=([0-9]+)$",
                                         geometry, re.MULTILINE))
                if len(values) == 4:
                    return Rect(int(values["X"]), int(values["Y"]),
                                int(values["WIDTH"]), int(values["HEIGHT"]))
            if process.poll() is not None:
                break
            time.sleep(0.05)
        self.fail("expected one visible native window for pid {}{}; got {}"
                  .format(process.pid,
                          " titled {!r}".format(title) if title else "",
                          window_ids))

    def _get_icon_palette_rect(self):
        return self._get_icon_palette_landscape_rect()

    def _set_icon_palette_rect(self, r):
        self._set_window_landscape_rect(r)

    def _get_icon_palette_landscape_rect(self):
        schema = "org.onboard.icon-palette.landscape"
        return Rect(
            self._gsettings_get(schema, "x"),
            self._gsettings_get(schema, "y"),
            self._gsettings_get(schema, "width"),
            self._gsettings_get(schema, "height"))

    def _set_icon_palette_landscape_rect(self, r):
        schema = "org.onboard.icon-palette.landscape"
        self._gsettings_set(schema, "x", r.x)
        self._gsettings_set(schema, "y", r.y)
        self._gsettings_set(schema, "width", r.w)
        self._gsettings_set(schema, "height", r.h)

    def _get_icon_palette_portrait_rect(self):
        schema = "org.onboard.icon-palette.portrait"
        return Rect(
            self._gsettings_get(schema, "x"),
            self._gsettings_get(schema, "y"),
            self._gsettings_get(schema, "width"),
            self._gsettings_get(schema, "height"))

    def _set_icon_palette_portrait_rect(self, r):
        schema = "org.onboard.icon-palette.portrait"
        self._gsettings_set(schema, "x", r.x)
        self._gsettings_set(schema, "y", r.y)
        self._gsettings_set(schema, "width", r.w)
        self._gsettings_set(schema, "height", r.h)

    def _enable_major_features(self, auto_show=True):
        # turn major features on
        self._gsettings_set("org.onboard.auto-show", "enabled", auto_show)
        self._gsettings_set("org.onboard.typing-assistance.word-suggestions",
                            "enabled", True)
        self._gsettings_set("org.onboard.icon-palette", "in-use", True)

        # no dialog on startup
        self._gsettings_set("org.gnome.desktop.interface",
                            "toolkit-accessibility", True)
    def _use_system_defaults(self, use):
        self._gsettings_set("org.onboard", "use-system-defaults", use)


    def _mouse_sweep(self, x0, y0, x1, y1, step=5):
        xd = x1 - x0
        yd = y1 - y0
        n = max(1, int(max(abs(xd), abs(yd)) / step))
        for i in range(n):
            scale = i / (n - 1) if n > 1 else 1.0
            x = x0 + xd * scale
            y = y0 + yd * scale
            self._xte("mousemove", int(x), int(y))
            # time.sleep(0.1)

        # The last motion event seems to be only sent for the core
        # pointer device. -> Trigger a redundant motion event with the last
        # position to make sure there is an event coming from the XTest
        # slave device too. Else handles won't move all the way in the
        # move/resize tests.
        self._xte("mousemove", int(x1), int(y1))

    def _click_string(self, remote_instance, s):
        for c in s:
            key_id = remote_instance.char_to_key_id(c)
            x, y = remote_instance.get_key_center(key_id)
            self._xte("mousemove", x, y)
            self._xte("mouseclick", 1)
            time.sleep(0.3)

    def _click_key(self, remote_instance, key_id):
        x, y = remote_instance.get_key_center(key_id)
        self._xte("mousemove", x, y)
        self._xte("mouseclick", 1)
        time.sleep(0.3)

    @contextmanager
    def _run_onboard(self, params=None, env=None,
                     capture_output=False, print_output=False):
        if self._bus.name_has_owner(DBUS_NAME):
            self.fail("{} is already owned by another process".format(DBUS_NAME))
        command = os.path.join(PROJECT_ROOT, "onboard")
        with self._run_onboard_script(command, params, env,
                                      capture_output, print_output) as p:
            self._wait_name_owner_changed(self._bus, DBUS_NAME, p,
                                          STARTUP_TIMEOUT)
            self._wait_process_delay(p, 1.0)
            instance = self.OnboardRemoteInstance(p, self._bus)
            yield instance

    @contextmanager
    def _run_onboard_settings(self, params=None, env=None,
                              capture_output=False, print_output=False,
                              delay=2.0):
        command = os.path.join(PROJECT_ROOT, "onboard-settings")
        with self._run_onboard_script(command, params, env,
                                      capture_output, print_output) as p:
            self._wait_process_delay(p, delay)
            yield p

    @contextmanager
    def _run_onboard_script(self, command, params=None, _env=None,
                            capture_output=False, print_output=False):
        if capture_output and print_output:
            raise ValueError("choose either capture_output or print_output")

        cmd_line = [command] + list(params or [])
        env = self._command_env(_env)
        p = None
        with ExitStack() as output_files:
            if capture_output:
                stdout_file = output_files.enter_context(tempfile.TemporaryFile(
                    mode="w+t", encoding="UTF-8"))
                stderr_file = output_files.enter_context(tempfile.TemporaryFile(
                    mode="w+t", encoding="UTF-8"))
                stdout_opt, stderr_opt = stdout_file, stderr_file
            elif print_output:
                stdout_file = output_files.enter_context(tempfile.TemporaryFile(
                    mode="w+t", encoding="UTF-8"))
                stderr_file = None
                stdout_opt, stderr_opt = stdout_file, subprocess.STDOUT
            else:
                stdout_file = stderr_file = None
                stdout_opt = stderr_opt = None

            try:
                p = subprocess.Popen(
                    cmd_line, env=env, cwd=PROJECT_ROOT,
                    stdin=subprocess.DEVNULL,
                    stdout=stdout_opt, stderr=stderr_opt,
                    close_fds=True, universal_newlines=True)
                yield p
            finally:
                if p is not None:
                    self._stop_process(p)
                    if capture_output:
                        p.stdout_lines = self._read_output_lines(stdout_file)
                        p.stderr_lines = self._read_output_lines(stderr_file)
                    elif print_output:
                        # Keep the old diagnostic filtering for downstream
                        # warnings that do not affect settings startup.
                        blacklist = [
                            "is deprecated and shouldn't be used anymore",
                            "builder.add_from_file",
                            "GtkDialog mapped without a transient parent",
                        ]
                        for line in self._read_output_lines(stdout_file):
                            if line and not any(s in line for s in blacklist):
                                print("stderr:", line, file=sys.stderr)

    @staticmethod
    def _stop_process(process):
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=SHUTDOWN_TIMEOUT)
            except subprocess.TimeoutExpired:
                process.kill()
        try:
            process.wait(timeout=SHUTDOWN_TIMEOUT)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=SHUTDOWN_TIMEOUT)

    @staticmethod
    def _read_output_lines(output_file):
        output_file.flush()
        output_file.seek(0)
        return output_file.read().splitlines()

    @staticmethod
    def _wait_process_delay(process, delay):
        deadline = time.monotonic() + delay
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError(
                    "{} exited during startup with status {}".format(
                        process.args[0], process.returncode))
            time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
        if process.poll() is not None:
            raise RuntimeError("{} exited with status {}".format(
                process.args[0], process.returncode))

    def _system_gsettings_set(self, schema, key, value):
        # Simulate system-wide desktop settings in the same isolated database
        # seen by Onboard; never modify the developer's real session.
        self._gsettings_set(schema, key, value)

    def _gsettings_set(self, schema, key, value):
        env = self._command_env({"LC_ALL": "C", "LANG": "C"})
        self._gsettings_set_with_env(schema, key, value, env)

    def _gsettings_set_with_env(self, schema, key, value, env):
        if value is True:
            valstr = "true"
        elif value is False:
            valstr = "false"
        else:
            valstr = str(value)

        subprocess.check_call(["gsettings", "set", schema, key, valstr],
                              env=env)

    def _system_gsettings_get(self, schema, key):
        return self._gsettings_get(schema, key)

    def _gsettings_get(self, schema, key):
        env = self._command_env({"LC_ALL": "C", "LANG": "C"})
        return self._gsettings_get_with_env(schema, key, env)

    def _gsettings_get_with_env(self, schema, key, env):
        valstr = subprocess.check_output(
            ["gsettings", "get", schema, key], env=env)
        valstr = valstr.decode("UTF-8").strip()
        if valstr == "true":
            value = True
        elif valstr == "false":
            value = False
        else:
            try:
                value = int(valstr)
            except ValueError:
                try:
                    value = float(valstr)
                except ValueError:
                    value = valstr
        return value

    def _dconf_reset(self):
        env = self._command_env({"LC_ALL": "C", "LANG": "C"})
        subprocess.check_call(["dconf", "reset", "-f", "/"], env=env)

    def _xte(self, *params):
        """Compatibility shim using xdotool's XTest operations."""
        operation = str(params[0])
        args = [str(p) for p in params[1:]]
        commands = {
            "mousemove": "mousemove",
            "mouseclick": "click",
            "mousedown": "mousedown",
            "mouseup": "mouseup",
            "key": "key",
        }
        if operation not in commands:
            raise ValueError("unsupported pointer/key operation: " + operation)
        command = ["xdotool", commands[operation]] + args
        subprocess.check_call(
            command, env=self._command_env({"LC_ALL": "C", "LANG": "C"}))

    def _get_numlock_state(self):
        output = subprocess.check_output(
            ["xset", "q"], env=self._command_env(
                {"LC_ALL": "C", "LANG": "C"})).decode("UTF-8")
        # xset may print all LED indicators on one line, e.g.
        # "00: Caps Lock: off 01: Num Lock: off 02: Scroll Lock: off".
        match = re.search(r"\b01:\s*Num Lock:\s*(on|off)\b",
                          output, re.MULTILINE)
        self.assertIsNotNone(match, "xset did not report the Num Lock state")
        return match.group(1) == "on"

    def _set_numlock_state(self, on):
        # xset can read the XKB indicator but 'xset led' only changes the
        # physical LED. Generate a real Num_Lock key press to change the latch.
        deadline = time.monotonic() + SHUTDOWN_TIMEOUT
        while self._get_numlock_state() != bool(on):
            self._xte("key", "Num_Lock")
            time.sleep(0.1)
            if time.monotonic() >= deadline:
                self.fail("failed to set Num Lock to {}".format(bool(on)))

    def _rotate_screen(self, rotation):
        output = subprocess.check_output(
            ['/bin/bash', '-c', 'xrandr | grep primary | cut -d" " -f1'])
        output = output.decode().replace("\n", "")
        if rotation == "landscape":
            subprocess.check_call(
                ['xrandr', "--output", output, "--rotate", "normal"])
        elif rotation == "portrait":
            subprocess.check_call(
                ['xrandr', "--output", output, "--rotate", "left"])

    @staticmethod
    def _wait_name_owner_changed(bus, name, process=None,
                                 timeout=STARTUP_TIMEOUT):
        loop = GLib.MainLoop()
        state = {"error": None}

        def on_name_owner_changed(changed_name, old, new):
            if changed_name == name and not old and new:
                loop.quit()

        def check_ready():
            if bus.name_has_owner(name):
                loop.quit()
            elif process is not None and process.poll() is not None:
                state["error"] = (
                    "{} exited before exporting {} (status {})".format(
                        process.args[0], name, process.returncode))
                loop.quit()
            elif time.monotonic() >= deadline:
                state["error"] = "timed out waiting for D-Bus name " + name
                loop.quit()
            return True

        receiver = bus.add_signal_receiver(
            on_name_owner_changed, "NameOwnerChanged",
            dbus.BUS_DAEMON_IFACE, arg0=name)
        deadline = time.monotonic() + timeout
        source_id = GLib.timeout_add(50, check_ready)
        try:
            check_ready()
            if not bus.name_has_owner(name) and state["error"] is None:
                loop.run()
        finally:
            GLib.Source.remove(source_id)
            bus.remove_signal_receiver(receiver)
        if state["error"]:
            raise RuntimeError(state["error"])

    @staticmethod
    def get_config_home(file=None):
        """
        User specific config directory.
        """
        path = os.environ.get("XDG_CONFIG_HOME")
        if path and not os.path.isabs(path):
            path = None

        if not path:
            path = os.path.join(os.path.expanduser("~"), ".config")

        if file:
            path = os.path.join(path, file)

        return path

    @staticmethod
    def _write_file(fn, lines):
        with open(fn, mode="w", encoding="UTF-8") as f:
            for line in lines:
                f.write(line + "\n")

    @staticmethod
    def _touch(fn, size):
        with open(fn, mode="w") as f:
            if size:
                f.write("*" * size)


class TestWindowHandling(_TestGUIBase):

    def test_keyboard_moving_remembered_after_restart(self):
        self._disable_docking()

        r = self._get_window_rect()
        dx = 100
        dy = 200
        with self._run_onboard() as instance:
            x, y = self._key_center(r, "move")
            self._xte("mousemove", x, y)
            self._xte("mousedown", 1)
            time.sleep(0.5)
            self._mouse_sweep(x, y, x + dx, y + dy)
            time.sleep(0.5)
            self._xte("mouseup", 1)
            time.sleep(0.5)
            native_rect = self._get_native_window_rect(
                instance.process, title="Onboard")

        k = 20  # ignore a few lost pixels due to drag threshold and xte moving
        r_expect = r.offset(dx, dy)
        r_result = self._get_window_rect()
        self.assertRectInRange(native_rect, r_expect, k)
        self.assertRectInRange(native_rect, r_result, 1)
        self.assertEqual(r_expect.get_size(), r_result.get_size())
        self.assertTrue(r_expect.x - k <= r_result.x <= r_expect.x,
                        "expected={} result={}".format(r_expect.x, r_result.x))
        self.assertTrue(r_expect.y - k <= r_result.y <= r_expect.y,
                        "expected={} result={}".format(r_expect.y, r_result.y))

        # rect must not change after next restart
        with self._run_onboard():
            pass
        self.assertEqual(str(r_result), str(self._get_window_rect()))

        # rect must not change after another restart
        with self._run_onboard():
            pass
        self.assertEqual(str(r_result), str(self._get_window_rect()))

    def test_keyboard_resizing_remembered_after_restart(self):
        self._disable_docking()

        r = self._get_window_rect()
        dx = 100
        dy = 200
        dx_handle = 5
        dy_handle = 5
        with self._run_onboard() as instance:
            x, y = r.right() - dx_handle, r.bottom() - dy_handle
            self._xte("mousemove", x, y)
            self._xte("mousedown", 1)
            time.sleep(0.5)
            self._mouse_sweep(x, y, x + dx, y + dy)
            time.sleep(0.5)
            self._xte("mouseup", 1)
            time.sleep(0.5)
            native_rect = self._get_native_window_rect(
                instance.process, title="Onboard")

        k = 20  # ignore a few lost pixels due to drag threshold and xte moving
        r_expect = r.copy()
        r_expect.w = r.w + dx
        r_expect.h = r.h + dy
        r_result = self._get_window_rect()
        self.assertRectInRange(native_rect, r_expect, k)
        self.assertRectInRange(native_rect, r_result, 1)

        self.assertEqual(r_expect.left_top(), r_result.left_top())
        self.assertTrue(r_expect.w - k <= r_result.w <= r_expect.w,
                        "expected={} result={}".format(r_expect.w, r_result.w))
        self.assertTrue(r_expect.h - k <= r_result.h <= r_expect.h,
                        "expected={} result={}".format(r_expect.h, r_result.h))

        # rect must not change after next restart
        with self._run_onboard():
            pass
        self.assertEqual(str(r_result), str(self._get_window_rect()))

        # rect must not change after another restart
        with self._run_onboard():
            pass
        self.assertEqual(str(r_result), str(self._get_window_rect()))

    def test_icon_palette_moving_remembered_after_restart(self):
        self._gsettings_set("org.onboard", "start-minimized", True)
        self._gsettings_set("org.onboard.icon-palette", "in-use", True)

        r = self._get_icon_palette_rect()
        dx = 100
        dy = 200
        with self._run_onboard() as instance:
            x, y = (int(val) for val in r.get_center())
            self._xte("mousemove", x, y)
            self._xte("mousedown", 1)
            time.sleep(0.5)
            self._mouse_sweep(x, y, x + dx, y + dy)
            time.sleep(0.5)
            self._xte("mouseup", 1)
            time.sleep(0.5)
            native_rect = self._get_native_window_rect(instance.process)

        k = 10  # ignore a few lost pixels due to drag threshold and xte moving
        r_expect = r.offset(dx, dy)
        r_result = self._get_icon_palette_rect()
        self.assertRectInRange(native_rect, r_expect, k)
        self.assertRectInRange(native_rect, r_result, 1)
        self.assertEqual(r_expect.get_size(), r_result.get_size())
        self.assertTrue(r_expect.x - k <= r_result.x <= r_expect.x,
                        "expected={} result={}".format(r_expect.x, r_result.x))
        self.assertTrue(r_expect.y - k <= r_result.y <= r_expect.y,
                        "expected={} result={}".format(r_expect.y, r_result.y))

        # rect must not change after next restart
        with self._run_onboard():
            pass
        self.assertEqual(str(r_result), str(self._get_icon_palette_rect()))

        # rect must not change after another restart
        with self._run_onboard():
            pass
        self.assertEqual(str(r_result), str(self._get_icon_palette_rect()))

    def test_icon_palette_resizing_remembered_after_restart(self):
        self._gsettings_set("org.onboard", "start-minimized", True)
        self._gsettings_set("org.onboard.icon-palette", "in-use", True)

        r = self._get_icon_palette_rect()
        dx = 100
        dy = 200
        dx_handle = 5
        dy_handle = 5
        with self._run_onboard() as instance:
            x, y = r.right() - dx_handle, r.bottom() - dy_handle
            self._xte("mousemove", x, y)
            self._xte("mousedown", 1)
            time.sleep(0.5)
            self._mouse_sweep(x, y, x + dx, y + dy)
            time.sleep(0.5)
            self._xte("mouseup", 1)
            time.sleep(0.5)
            native_rect = self._get_native_window_rect(instance.process)

        k = 10  # ignore a few lost pixels due to drag threshold and xte moving
        r_expect = r.copy()
        r_expect.w = r.w + dx
        r_expect.h = r.h + dy
        r_result = self._get_icon_palette_rect()
        self.assertRectInRange(native_rect, r_expect, k)
        self.assertRectInRange(native_rect, r_result, 1)

        self.assertEqual(r_expect.left_top(), r_result.left_top())
        self.assertTrue(r_expect.w - k <= r_result.w <= r_expect.w,
                        "expected={} result={}".format(r_expect.w, r_result.w))
        self.assertTrue(r_expect.h - k <= r_result.h <= r_expect.h,
                        "expected={} result={}".format(r_expect.h, r_result.h))

        # rect must not change after next restart
        with self._run_onboard():
            pass
        self.assertEqual(str(r_result), str(self._get_icon_palette_rect()))

        # rect must not change after another restart
        with self._run_onboard():
            pass
        self.assertEqual(str(r_result), str(self._get_icon_palette_rect()))

    @unittest.skip("unfinished")
    def test_screen_rotation(self):
        self._enable_major_features()
        self._gsettings_set("org.onboard.icon-palette", "in-use", True)
        self._gsettings_set("org.onboard.icon-palette.landscape", "x", 600)
        self._gsettings_set("org.onboard.icon-palette.landscape", "y", 200)
        self._gsettings_set("org.onboard.window.landscape", "x", 200)
        self._gsettings_set("org.onboard.window.landscape", "y", 300)

        self._gsettings_set("org.onboard.window.portrait", "x", 200)
        self._gsettings_set("org.onboard.window.portrait", "y", 600)

        self._rotate_screen("landscape")

        dx = 100
        dy = 100
        tolerance = 15
        r_before_landscape = self._get_window_landscape_rect()
        r_before_portrait = self._get_window_portrait_rect()
        with self._run_onboard():
            self._move_handle_rel(Handle.NORTH_WEST, r_before_landscape,
                                  dx, dy)
            self._move_handle_rel(Handle.SOUTH_EAST, r_before_landscape,
                                  dx, dy)
            time.sleep(1.0)

            self._rotate_screen("portrait")
            time.sleep(5)

            self._move_handle_rel(Handle.NORTH_WEST, r_before_portrait, dx, dy)
            self._move_handle_rel(Handle.SOUTH_EAST, r_before_portrait, dx, dy)
            time.sleep(1.0)

            self._rotate_screen("landscape")
            time.sleep(5)

        time.sleep(0.5)

        # print (r, file=sys.stderr)
        # print (r.inflate(dx, dy), file=sys.stderr)
        # print (self._get_window_landscape_rect(), file=sys.stderr)
        self.assertRectInRange(self._get_window_landscape_rect(),
                               r_before_landscape.inflate(dx, dy), tolerance)
        self.assertRectInRange(self._get_window_portrait_rect(),
                               r_before_portrait.inflate(dx, dy), tolerance)

    def test_icon_palette_resizing(self):
        self._gsettings_set("org.onboard", "start-minimized", True)
        self._gsettings_set("org.onboard.icon-palette", "in-use", True)
        self._gsettings_set("org.onboard.icon-palette.landscape", "x", 300)
        self._gsettings_set("org.onboard.icon-palette.landscape", "y", 300)
        self._test_window_resizing(self._get_icon_palette_rect,
                                   self._set_icon_palette_rect)

    def test_keyboard_window_resizing(self):
        self._disable_docking()

        self._gsettings_set("org.onboard.window.landscape", "x", 300)
        self._gsettings_set("org.onboard.window.landscape", "y", 300)
        self._test_window_resizing(self._get_window_rect,
                                   self._set_window_rect)

    def _test_window_resizing(self, get_window_rect, set_window_rect):
        dx = 100
        dy = 100
        tolerance = 15  # there's some loss due to drag-threshold and others
        r_default = get_window_rect()

        with self.subTest(comment="corners1"):
            set_window_rect(r_default)

            r = get_window_rect()
            with self._run_onboard():
                self._move_handle_rel(Handle.NORTH_WEST, r, dx, dy)
                self._move_handle_rel(Handle.SOUTH_EAST, r, dx, dy)

            self.assertRectInRange(get_window_rect(),
                                r.inflate(dx, dy), tolerance)

            r = get_window_rect()
            with self._run_onboard():
                self._move_handle_rel(Handle.NORTH_WEST, r, -dx, -dy)
                self._move_handle_rel(Handle.SOUTH_EAST, r, -dx, -dy)

            self.assertRectInRange(get_window_rect(),
                                r.deflate(dx, dy), tolerance)

        with self.subTest(comment="corners2"):
            set_window_rect(r_default)

            r = get_window_rect()
            with self._run_onboard():
                self._move_handle_rel(Handle.SOUTH_WEST, r, dx, dy)
                self._move_handle_rel(Handle.NORTH_EAST, r, dx, dy)

            self.assertRectInRange(get_window_rect(),
                                r.inflate(dx, dy), tolerance)

            r = get_window_rect()
            with self._run_onboard():
                self._move_handle_rel(Handle.SOUTH_WEST, r, -dx, -dy)
                self._move_handle_rel(Handle.NORTH_EAST, r, -dx, -dy)

            self.assertRectInRange(get_window_rect(),
                                r.deflate(dx, dy), tolerance)

        with self.subTest(comment="edges"):
            set_window_rect(r_default)
            r = get_window_rect()
            with self._run_onboard():
                self._move_handle_rel(Handle.NORTH, r, dx, dy)
                self._move_handle_rel(Handle.EAST, r, dx, dy)
                self._move_handle_rel(Handle.SOUTH, r, dx, dy)
                self._move_handle_rel(Handle.WEST, r, dx, dy)

            self.assertRectInRange(get_window_rect(),
                                r.inflate(dx, dy), tolerance)

            r = get_window_rect()
            with self._run_onboard():
                self._move_handle_rel(Handle.NORTH, r, -dx, -dy)
                self._move_handle_rel(Handle.EAST, r, -dx, -dy)
                self._move_handle_rel(Handle.SOUTH, r, -dx, -dy)
                self._move_handle_rel(Handle.WEST, r, -dx, -dy)

            self.assertRectInRange(get_window_rect(),
                                r.deflate(dx, dy), tolerance)

    def _move_handle_rel(self, handle, r, dx, dy):
        x0, y0, x1, y1 = self._get_handle_move_vector(handle, r, dx, dy)
        self._xte("mousemove", x0, y0)
        self._xte("mousedown", 1)
        time.sleep(0.3)
        self._mouse_sweep(x0, y0, x1, y1)
        self._xte("mouseup", 1)
        time.sleep(0.3)

    def _get_handle_move_vector(self, handle, r, dx, dy):
        handle_offset = 4
        if handle in [Handle.NORTH,
                      Handle.NORTH_WEST,
                      Handle.NORTH_EAST]:
            y0 = r.y + handle_offset
            y1 = y0 - dy
        if handle in [Handle.WEST,
                      Handle.NORTH_WEST,
                      Handle.SOUTH_WEST]:
            x0 = r.x + handle_offset
            x1 = x0 - dx
        if handle in [Handle.EAST,
                      Handle.NORTH_EAST,
                      Handle.SOUTH_EAST]:
            x0 = r.right() - handle_offset
            x1 = x0 + dx
        if handle in [Handle.SOUTH,
                      Handle.SOUTH_WEST,
                      Handle.SOUTH_EAST]:
            y0 = r.bottom() - handle_offset
            y1 = y0 + dy

        if handle in [Handle.NORTH,
                      Handle.SOUTH]:
            x0 = int(r.get_center()[0])
            x1 = x0
        if handle in [Handle.WEST,
                      Handle.EAST]:
            y0 = int(r.get_center()[1])
            y1 = y0

        return x0, y0, x1, y1

    def _disable_docking(self):
        with self._run_onboard():   # apply system defaults -> docking enabled
            pass
        self._gsettings_set("org.onboard.window", "docking-enabled", False)


class TestKeys(_TestGUIBase):

    def test_typing(self):
        self._enable_major_features(auto_show=False)
        self._use_system_defaults(False)
        self._gsettings_set("org.onboard", "layout", "Small")

        tw = self.TextWindow()
        try:
            with self._run_onboard() as instance:
                tw.entry.grab_focus()
                self._click_string(instance, "abc ")
                tw.process_events()
            text = tw.close()
        finally:
            text = tw.close()
        self.assertEqual(text, "abc ")

    @unittest.skip("freezes too easily")
    def test_modifier_unlatching(self):
        tests = (
            [
                "Small",
                "[LFSH]abc ",
                "Abc "
            ],
            [
                "Compact",
                "[LFSH]abc [RTSH]def",
                "Abc Def"
            ],
            [
                "Full Keyboard",
                "[LFSH]abc [RTSH]def",
                "Abc Def"
            ],
            [
                "Phone",
                "[LFSH]abc ",
                "Abc "
            ],
            [
                "Grid",
                "[LFSH]abc ",
                "Abc "
            ],
        )

        self._enable_major_features(auto_show=False)
        self._use_system_defaults(False)

        for layout, challenge, expectation in tests:
            self._gsettings_set("org.onboard", "layout", layout)
            with self.subTest(layout=layout, challenge=challenge):
                tw = self.TextWindow()
                with self._run_onboard() as instance:
                    groups = [m.groups() for m
                              in re.finditer(r"(?: \[ ([^\]]*) ) |"
                                             r"(?: \] ([^\[]*) )",
                                             challenge, re.VERBOSE)]
                    for key_id, text in groups:
                        if key_id:
                            self._click_key(instance, key_id)
                        else:
                            self._click_string(instance, text)
                        tw.process_events()

                text = tw.close()
                time.sleep(0.5)
                self.assertEqual(text, expectation)

    def test_numlock_state_on_exit(self):
        self._enable_major_features()

        tests = [
            [
                "NMLK off state must be preserved after exit",  # comment
                0.0,     # sticky_key_release_delay 0.0=off, !=0 = kiosk mode
                False,   # NMLK state before start
                False,   # toggle NMLK key at runtime
                False,   # NMLK state after exit
            ],
            [
                "NMLK on state must be preserved after exit",
                0.0, True, False, True,
            ],
            [
                "NMLK toggled on must still be on after exit",
                0.0, False, True, True,
            ],
            [
                "NMLK toggled off must still be off after exit",
                0.0, True, True, False,
            ],
            # Currently, if sticky_key_release_delay is != 0.0 we assume we're
            # running in a kiosk setting and reset NMLK after the delay as
            # well as on exit.
            [
                "NMLK toggled on in kiosk mode reverts to off after exit",
                5.0, False, True, False,
            ],
        ]

        old_state = self._get_numlock_state()

        try:
            for comment, skrd, active_before, toggle, active_after in tests:
                self._set_numlock_state(active_before)
                self._gsettings_set("org.onboard.keyboard",
                                    "sticky-key-release-delay", skrd)

                with self._run_onboard() as instance:
                    if toggle:
                        self._click_key(instance, "layer1")
                        self._click_key(instance, "NMLK")
                    else:
                        time.sleep(1)

                if not toggle:  # run twice only the first two times
                    with self._run_onboard():
                        time.sleep(1)

                self.assertEqual(self._get_numlock_state(), active_after,
                                 comment)
        finally:
            self._set_numlock_state(old_state)


class TestMisc(_TestGUIBase):

    def test_valid_test_environment(self):
        # Write a non-default value first so dconf creates its database.
        self._gsettings_set("org.onboard", "use-system-defaults", False)
        self._gsettings_set("org.onboard", "use-system-defaults", True)
        self.assertEqual(
            self._gsettings_get("org.onboard", "use-system-defaults"),
            True)
        self.assertTrue(os.path.exists(self._dconf_db_fn))

        # database must be reset to defaults
        self.assertEqual(str(self._get_window_rect()),
                         str(Rect(100, 50, 700, 205)))

    def test_startup_with_c_locale(self):
        self._enable_major_features()

        with self._run_onboard(env={"LANG": "C"}):
            pass

        with self._run_onboard_settings(env={"LANG": "C"},
                                        print_output=True):
            pass

    @staticmethod
    def _get_languages():
        return LanguageDB.get_main_languages()

    def test_startup_with_various_languages_onboard(self):
        self._enable_major_features()

        languages = self._get_languages()
        for language in languages:
            with self.subTest(language=language):
                with self._run_onboard(env={"LANGUAGE": language}):
                    pass

    def test_startup_with_various_languages_onboard_settings(self):
        self._enable_major_features()

        languages = self._get_languages()

        # run onboard-settings for all languages
        k = 4  # max parallel languages
        for i in range(0, len(languages), k):
            langs = languages[i:i + k]
            with self.subTest(languages=langs):
                with ExitStack() as stack:
                    for language in langs:
                        stack.enter_context(
                            self._run_onboard_settings(
                                env={"LANGUAGE": language},
                                print_output=True,
                                delay=0.5))
                    time.sleep(2)

    #@unittest.skip("doesn't clean up very well")
    def test_gnome_high_contrast_themes(self):
        self._enable_major_features()

        # make sure system theme tracking is enabled, should be default
        self.assertTrue(self._gsettings_get("org.onboard",
                                            "system-theme-tracking-enabled"))

        default_gtk_theme = "Ambiance"  # default in Vivid is Adwaita?
        default_onboard_theme = "Nightshade"  # default in Vivid is Adwaita?
        # system_theme, onboard_theme
        contrast_themes = [
            ["HighContrast", "HighContrast"],                # Gtk
            ["HighContrastInverse", "HighContrastInverse"],  # Gtk
            ["LowContrast", "LowContrast"],                  # Gtk
            ["ContrastHighInverse", "HighContrastInverse"],  # MATE
        ]

        # save current gsettings state
        old_theme = self._system_gsettings_get("org.gnome.desktop.interface",
                                               "gtk-theme")

        # set normal theme for startup
        self._system_gsettings_set("org.gnome.desktop.interface",
                                   "gtk-theme", default_gtk_theme)

        # run onboard and switch through gtk-themes
        with self._run_onboard(params=["-d", "info"],
                               capture_output=True) as instance:
            time.sleep(2)
            for system_theme, onboard_theme in contrast_themes:
                self._system_gsettings_set("org.gnome.desktop.interface",
                                           "gtk-theme", system_theme)
                time.sleep(3)

            self._system_gsettings_set("org.gnome.desktop.interface",
                                       "gtk-theme", default_gtk_theme)
            time.sleep(3)

        # process debug output
        lines = [line for line in instance.process.stderr_lines
                 if "Loading theme" in line]
        self.assertEqual(len(lines), len(contrast_themes) + 2)
        self.assertIn(default_onboard_theme, lines[0])
        for i, (system_theme, onboard_theme) in enumerate(contrast_themes):
            self.assertIn(onboard_theme + ".theme", lines[i + 1])
        self.assertIn(default_onboard_theme, lines[-1])

        # undo our gsettings changes
        self._system_gsettings_set("org.gnome.desktop.interface",
                                   "gtk-theme", old_theme)

    def test_running_in_live_cd_environment(self):
        # make sure icon palatte is off (default)
        self.assertFalse(
            self._gsettings_get("org.onboard.icon-palette", "in-use"))

        # make sure status icon is on (default)
        self.assertTrue(
            self._gsettings_get("org.onboard", "show-status-icon"))

        with self._run_onboard(params=["-d", "debug"],
                               env={"RUNNING_UNDER_GDM": "1"},
                               capture_output=True) as instance:
            pass

        # preferences key must have become inaccessible
        lines = [line for line in instance.process.stderr_lines
                 if "RectKey('settings').visible" in line]
        self.assertTrue(
            len(lines) >= 1 and all("False" in line for line in lines))
        self.assertTrue(
            len(lines) >= 1 and not any("True" in line for line in lines))

        # icon palette must be on
        self.assertTrue(
            self._gsettings_get("org.onboard.icon-palette", "in-use"))

        # status icon must be off
        self.assertFalse(
            self._gsettings_get("org.onboard", "show-status-icon"))


class TestNoSetup(unittest.TestCase):

    def test_apt_cache_unmet_onboard(self):
        result = subprocess.check_output(["apt-cache", "unmet", "onboard"])
        result = result.decode("UTF-8")
        self.assertEqual(result, "")

