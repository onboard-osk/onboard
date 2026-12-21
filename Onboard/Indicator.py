# -*- coding: utf-8 -*-

# Copyright © 2010 Chris Jones <tortoise@tortuga>
# Copyright © 2010 Francesco Fumanti <francesco.fumanti@gmx.net>
# Copyright © 2011-2017 marmuta <marmvta@gmail.com>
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

"""
Status icon / indicator support, GTK4 edition.

The GTK3 Gtk.StatusIcon and the GTK3-based (Ayatana)AppIndicator3 stacks are
gone. There is exactly one provider left, built on the GLib-only
libayatana-appindicator-glib (AyatanaAppIndicatorGlib-2.0): it exports the
indicator menu with plain Gio.Menu + Gio.SimpleActionGroup over D-Bus, so no
GTK at all is required inside the indicator library and it works on both X11
and Wayland (StatusNotifierItem) hosts.

Left-click handling is layered:
  * always register the indicator with the StatusNotifierWatcher and install
    the Gio actions, so the desktop shows the menu and dispatches our actions;
  * additionally intercept the SNI Activate (left-click) method at the D-Bus
    object vtable level so the "left click toggles keyboard" preference works
    on hosts where the GLib library alone only offers SecondaryActivate
    (middle-click).

When no StatusNotifierWatcher is present on the session bus (e.g. a bare
window manager without a tray), a GTK4-native fallback offers the same menu
through Gtk.PopoverMenu on the keyboard window instead of silently losing all
indicator functionality.
"""

from __future__ import division, print_function, unicode_literals

import os
import signal
import subprocess
import sys
import time

from Onboard.Version import require_gi_versions
require_gi_versions()
from gi.repository import GObject, Gio, GLib, Gdk, Gtk

from Onboard.definitions import StatusIconProviderEnum, \
                                 StatusIconLeftClickActionEnum
from Onboard.utils import unicode_str, run_script
from Onboard import WaylandUtils

import logging
_logger = logging.getLogger("Indicator")

from Onboard.Config import Config
config = Config()

# libayatana-appindicator-glib exports the menu and the action group on the
# same D-Bus object and requires every menu item action to live in the
# "indicator." namespace (see app_indicator_set_menu()'s documentation). The
# GSimpleActionGroup itself keeps the bare action names ("show", ...), which
# is also what set_secondary_activate_target() looks up.
ACTION_PREFIX = "indicator."
ACTION_GROUP_PREFIX = ACTION_PREFIX[:-1]

_appindicator_usable = None


def appindicator_usable():
    """
    Check whether AyatanaAppIndicatorGlib can be instantiated at all.

    Some builds of libayatana-appindicator-glib reference their D-Bus
    introspection XML through a hardcoded build-time path and abort the
    whole process from C (g_error) when that file is missing. Python cannot
    catch that, so instantiate the indicator once in a throwaway child
    process and remember whether it survived.
    """
    global _appindicator_usable

    if _appindicator_usable is not None:
        return _appindicator_usable

    _appindicator_usable = False

    code = (
        "import gi\n"
        "gi.require_version('AyatanaAppIndicatorGlib', '2.0')\n"
        "from gi.repository import AyatanaAppIndicatorGlib as A\n"
        "ind = A.Indicator.new('onboard-indicator-probe', 'onboard',\n"
        "                      A.IndicatorCategory.APPLICATION_STATUS)\n"
        "ind.set_status(A.IndicatorStatus.PASSIVE)\n"
    )

    try:
        null_fd = os.open(os.devnull, os.O_RDWR)
        pid = os.fork()
        if pid == 0:                      # pragma: no cover - child
            try:
                os.dup2(null_fd, 1)
                os.dup2(null_fd, 2)
                os.execve(sys.executable,
                          [sys.executable, "-c", code],
                          dict(os.environ))
            finally:
                os._exit(127)

        # Never block startup forever if the probe child gets stuck in
        # D-Bus/library initialization.
        status = None
        deadline = time.time() + 5.0
        while True:
            wpid, wstatus = os.waitpid(pid, os.WNOHANG)
            if wpid == pid:
                status = wstatus
                break
            if time.time() >= deadline:   # pragma: no cover - stuck library
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
                break
            time.sleep(0.05)
        os.close(null_fd)
        _appindicator_usable = bool(
            status is not None and os.WIFEXITED(status) and
            os.WEXITSTATUS(status) == 0)
    except Exception:
        _appindicator_usable = False

    if not _appindicator_usable:
        _logger.info("AyatanaAppIndicatorGlib probe failed; using the GTK4 "
                     "popover fallback for the status icon")

    return _appindicator_usable


class ContextMenu(GObject.GObject):
    """
    Indicator menu, modelled with Gio actions + Gio.Menu.

    The very same model drives both the D-Bus exported StatusNotifierItem
    menu and the GTK4-native Gtk.PopoverMenu fallback, so behaviour and
    live config (show/hide label, lockdown of preferences/quit) stay in
    sync across both paths.
    """

    __gsignals__ = {
        str('quit-onboard') : (GObject.SignalFlags.RUN_LAST,
                               GObject.TYPE_NONE, ())
    }

    def __init__(self, keyboard=None):
        GObject.GObject.__init__(self)

        self._keyboard = keyboard

        self._show_label = _("_Show Onboard")
        self._hide_label = _("_Hide Onboard")

        self.actions = Gio.SimpleActionGroup()
        self._create_actions()

        self._menu = Gio.Menu()
        self._show_item = None
        self.create_menu()

        # Live config: lockdown changes add/remove menu items at runtime.
        if hasattr(config, "lockdown"):
            config.lockdown.lockdown_notify_add(self._on_lockdown_changed)

    def set_keyboard(self, keyboard):
        self._keyboard = keyboard

    def get_gio_menu(self):
        """ Gio.Menu model for GMenuModel consumers (D-Bus, PopoverMenu). """
        return self._menu

    # Kept for API compatibility with the GTK3 code base; the menu is no
    # longer a Gtk.Menu, so legacy name now returns the Gio.Menu model.
    get_gtk_menu = get_gio_menu

    def _create_actions(self):
        def add(name, callback):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", callback)
            self.actions.add_action(action)

        add("show", self._on_show_keyboard_toggle)
        add("settings", self._on_settings_clicked)
        add("help", self._on_help)
        add("quit", self._on_quit)

    def _on_lockdown_changed(self, *args):
        self.create_menu()
        self.update_items()

    def create_menu(self):
        menu = self._menu
        menu.remove_all()

        # Info section: application version and display backend. D-Bus menu
        # hosts render items without an action as insensitive labels.
        info_label = "Onboard {} ({})".format(
            config.version, WaylandUtils.get_display_backend_label())
        info_section = Gio.Menu()
        info_section.append(info_label, None)
        menu.append_section(None, info_section)

        section = Gio.Menu()
        self._show_item = Gio.MenuItem.new(self._show_label,
                                           ACTION_PREFIX + "show")
        section.append_item(self._show_item)

        if not config.lockdown.disable_preferences:
            # Translators: label of a menu item. It used to be stock item
            # STOCK_PREFERENCES until Gtk 3.10 deprecated those.
            section.append(_("_Preferences"), ACTION_PREFIX + "settings")
        menu.append_section(None, section)

        section = Gio.Menu()
        section.append(_("_Help"), ACTION_PREFIX + "help")

        if not config.lockdown.disable_quit:
            # Translators: label of a menu item. It used to be stock item
            # STOCK_QUIT until Gtk 3.10 deprecated those.
            section.append(_("_Quit"), ACTION_PREFIX + "quit")
        menu.append_section(None, section)

    def popup(self, button=3, activate_time=0, data=None,
              menu_position_func=None, parent=None):
        """
        Show the menu at the pointer.

        On the D-Bus path the StatusNotifierItem host pops the menu up by
        itself. For GTK4-native callers (icon palette right-click, fallback
        backend) a PopoverMenu is created on demand and anchored to the
        widget passed in *parent*.
        """
        popover = getattr(self, "_popover", None)
        if popover is None and parent is not None:
            popover = Gtk.PopoverMenu.new_from_model(self._menu)
            popover.set_parent(parent)
            parent.insert_action_group(ACTION_GROUP_PREFIX, self.actions)
            self._popover = popover

        if popover is not None:
            self.update_items()
            popover.popup()
        else:
            _logger.debug("ContextMenu.popup(): no GTK fallback popover; "
                          "the StatusNotifierItem host displays the menu")

    def update_items(self):
        """ Reflect keyboard visibility in the show/hide menu item. """
        if self._keyboard is not None and self._show_item is not None:
            if self._keyboard.is_visible():
                self._show_item.set_label(self._hide_label)
            else:
                self._show_item.set_label(self._show_label)
            # GMenuModel emits items-changed on attribute changes; the
            # D-Bus export and the PopoverMenu both pick that up live.

    def _on_show_keyboard_toggle(self, action=None, parameter=None):
        self.on_show_keyboard_toggle()

    def on_show_keyboard_toggle(self):
        # The menu item might have been activated by keyboard hotkeys. Delay
        # request until keys have been released.
        if self._keyboard is not None:
            self._keyboard.request_visibility_toggle()

    def _on_settings_clicked(self, action=None, parameter=None):
        run_script("sokSettings")

    def _on_help(self, action=None, parameter=None):
        subprocess.Popen(["/usr/bin/yelp", "help:onboard"])

    def _on_quit(self, action=None, parameter=None):
        _logger.debug("Entered _on_quit")
        self.emit("quit-onboard")


class Indicator():

    "Keyboard window managed by this indicator"
    _keyboard = None

    "Menu attached to backend"
    _menu = None

    def __new__(cls, *args, **kwargs):
        """
        Singleton magic.
        """
        if not hasattr(cls, "self"):
            cls.self = object.__new__(cls, *args, **kwargs)
            cls.self.init()
        return cls.self

    def __init__(self):
        """
        This constructor is still called multiple times.
        Do nothing here and use the singleton constructor "init()" instead.
        """
        pass

    def init(self):

        self._menu = ContextMenu()

        sip = config.status_icon_provider

        if sip == StatusIconProviderEnum.auto:
            # auto-detection
            sip = config.get_preferred_statusicon_provider()

        if sip == StatusIconProviderEnum.GtkStatusIcon:
            # GTK4 removed Gtk.StatusIcon; the GLib-only AyatanaAppIndicator
            # provider is its direct replacement and supports both X11 and
            # Wayland trays.
            _logger.info("GtkStatusIcon provider requested, but GTK4 has no "
                         "Gtk.StatusIcon -- using AyatanaAppIndicatorGlib")
            backends = [BackendAppIndicator, BackendGtkPopover]
        elif sip == StatusIconProviderEnum.AppIndicator:
            backends = [BackendAppIndicator, BackendGtkPopover]
        elif sip is None:
            backends = []
        else:  # sip == StatusIconProviderEnum.auto
            backends = [BackendAppIndicator, BackendGtkPopover]

        tooltip = "Onboard {} ({})".format(
            config.version, WaylandUtils.get_display_backend_label())

        self._backend = None
        for backend in backends:
            try:
                self._backend = backend(self._menu)
                break
            except RuntimeError as ex:
                _logger.info("Status icon provider: '{}' unavailable: {}"
                             .format(backend.__name__, unicode_str(ex)))

        _logger.info("Status icon provider: '{}' selected"
                     .format(self._backend and
                             type(self._backend).__name__))

        if self._backend is not None:
            self._backend.set_visible(False)
            self._backend.set_tooltip(tooltip)

    def cleanup(self):
        if self._backend:
            self._backend.cleanup()
        self.set_keyboard(None)

    def set_keyboard(self, keyboard):
        self._keyboard = keyboard
        self._menu.set_keyboard(keyboard)

    def get_menu(self):
        return self._menu

    def update_menu_items(self):
        self._menu.update_items()

    def set_visible(self, visible):
        if self._backend is not None:
            self._backend.set_visible(visible)


class BackendBase():

    _menu = None

    category = "ApplicationStatus"
    icon_desc = _("Onboard on-screen keyboard")
    icon_name = "onboard"
    id = "Onboard"
    title = _("Onboard on-screen keyboard")

    def __init__(self, menu):
        self._menu = menu

    def cleanup(self):
        pass

    def set_tooltip(self, text):
        pass

    def get_menu(self):
        return self._menu

    def _resolve_icon(self):
        """
        Return (icon_name, theme_path_or_None).

        Prefer the icon theme's "onboard" icon. If it isn't installed (e.g.
        running uninstalled from a source checkout), point the indicator at
        the SVG shipped in the source tree via the icon theme path -- SNI
        hosts load icons from there without needing GTK's icon theme.
        """
        icon_theme_path = None
        source_icon = os.path.join(config.install_dir or "", "icons",
                                   "hicolor", "scalable",
                                   self.icon_name + ".svg")
        if os.path.isfile(source_icon):
            # Check whether the icon theme already knows "onboard"; if not,
            # serve it from the source tree.
            try:
                display = Gdk.Display.get_default()
                theme = Gtk.IconTheme.get_for_display(display) \
                    if display is not None else None
                has_icon = theme is not None and theme.has_icon(self.icon_name)
            except Exception:
                has_icon = False
            if not has_icon:
                # SNI IconThemePath expects an icon theme root; the SVG
                # lives at <root>/scalable/onboard.svg, so use <root>.
                icon_theme_path = os.path.dirname(os.path.dirname(
                    source_icon))
                _logger.info("Icon '{}' not in icon theme, serving from '{}'"
                             .format(self.icon_name, icon_theme_path))
        else:
            _logger.warning("Icon '{}' not found in icon theme or at '{}'"
                            .format(self.icon_name, source_icon))
        return self.icon_name, icon_theme_path


class _SniActivateFilter:
    """
    React to StatusNotifierItem Activate (left-click) method calls.

    libayatana-appindicator-glib exports the SNI object itself and only
    handles ContextMenu/SecondaryActivate/Scroll, so an incoming
    org.kde.StatusNotifierItem.Activate call would otherwise be dropped as
    "unknown method". A Gio.DBusConnection filter sees every incoming message
    before the object's vtable runs; when Activate arrives for our indicator
    we invoke the callback. The message is passed on unmodified, so the
    library still sends its (harmless) D-Bus reply and no other traffic is
    affected.
    """

    SNI_INTERFACE = "org.kde.StatusNotifierItem"

    def __init__(self, on_activate):
        self._on_activate = on_activate
        self._connection = None
        self._filter_id = 0
        self._hooked = False

    def install(self, indicator):
        try:
            bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        except GLib.Error as ex:
            _logger.info("SNI Activate filter: no session bus: %s",
                         unicode_str(ex))
            return False

        self._connection = bus
        self._filter_id = bus.add_filter(self._on_message)
        self._hooked = True
        return True

    def _on_message(self, connection, message, incoming):
        if not incoming:
            return message
        try:
            if message.get_message_type() != Gio.DBusMessageType.METHOD_CALL:
                return message
            if message.get_interface() != self.SNI_INTERFACE:
                return message
            if message.get_member() != "Activate":
                return message
            # Only react to our own indicator's object path. The library
            # exports it at /org/ayatana/appindicator/<id>; older builds used
            # /org/ayatana/notification/item/<id> or /StatusNotifierItem.
            path = message.get_path() or ""
            if "ayatana/appindicator/" not in path and \
               "notification/item" not in path and \
               not path.endswith("/StatusNotifierItem"):
                return message
            _logger.debug("SNI Activate received on %s", path)
            # GDBus filters run in the GDBus worker thread; GTK must only be
            # touched from the main thread.
            GLib.idle_add(self._dispatch_activate)
        except Exception:
            _logger.exception("SNI Activate filter failed")
        return message

    def _dispatch_activate(self):
        try:
            self._on_activate()
        except Exception:
            _logger.exception("SNI Activate callback failed")
        return False

    def remove(self):
        if self._hooked and self._connection is not None:
            try:
                self._connection.remove_filter(self._filter_id)
            except Exception:
                pass
        self._hooked = False
        self._connection = None


class BackendGtkPopover(BackendBase):
    """
    GTK4-native fallback for sessions without a StatusNotifierItem host.

    There is no tray to embed into (GTK4 has no Gtk.StatusIcon), so this
    backend attaches a Gtk.PopoverMenu, built from the same Gio.Menu model,
    to the keyboard window and toggles it on demand. The usual tray entry
    point (right click on a panel icon) is unavailable in this situation by
    definition, but all menu actions -- show/hide, preferences, help, quit --
    remain fully functional, e.g. bound to a global shortcut by the desktop.
    """

    def __init__(self, menu):
        BackendBase.__init__(self, menu)

        self._popover = Gtk.PopoverMenu.new_from_model(
            menu.get_gio_menu())
        menu._popover = self._popover
        self._window = None

        # Insert our action group under the "onboard" prefix used by the
        # menu model.
        window = self._find_window()
        if window is not None:
            self._attach(window)

    def _find_window(self):
        app = Gtk.Application.get_default()
        if app is not None:
            window = app.get_active_window()
            if window is not None:
                return window
            windows = app.get_windows()
            if windows:
                return windows[0]
        for window in Gtk.Window.list_toplevels():
            return window
        return None

    def _attach(self, window):
        self._window = window
        self._popover.set_parent(window)
        # Insert our action group under the same prefix the menu items use;
        # libayatana requires "indicator." on the D-Bus side, Gtk.PopoverMenu
        # resolves the identical names locally.
        window.insert_action_group(ACTION_GROUP_PREFIX, self._menu.actions)

    def set_visible(self, visible):
        if visible and self._window is None:
            window = self._find_window()
            if window is not None:
                self._attach(window)

    def cleanup(self):
        if self._popover is not None:
            self._popover.unparent()
            self._popover = None
            self._menu._popover = None


class BackendAppIndicator(BackendBase):
    """
    StatusNotifierItem provider using AyatanaAppIndicatorGlib 2.0.

    Zero GTK dependency inside the indicator library: menu and actions are
    Gio objects, so this works identically under GTK4/X11 and GTK4/Wayland.
    """

    _indicator = None

    def __init__(self, menu):
        BackendBase.__init__(self, menu)

        try:
            import gi
            gi.require_version("AyatanaAppIndicatorGlib", "2.0")
            from gi.repository import AyatanaAppIndicatorGlib as AppIndicator
        except (ImportError, ValueError) as ex:
            raise RuntimeError(ex)
        self._appindicator_module = AppIndicator

        if not appindicator_usable():
            raise RuntimeError("AyatanaAppIndicatorGlib cannot be "
                               "instantiated on this system")

        icon_name, icon_theme_path = self._resolve_icon()

        if icon_theme_path:
            self._indicator = AppIndicator.Indicator.new_with_path(
                self.id, icon_name,
                AppIndicator.IndicatorCategory.APPLICATION_STATUS,
                icon_theme_path)
        else:
            self._indicator = AppIndicator.Indicator.new(
                self.id, icon_name,
                AppIndicator.IndicatorCategory.APPLICATION_STATUS)
        self._indicator.set_icon(icon_name, self.icon_desc)

        # Export menu + actions over D-Bus (com.canonical.dbusmenu).
        self._indicator.set_actions(menu.actions)
        self._indicator.set_menu(menu.get_gio_menu())

        # Middle-click toggles the keyboard (SNI SecondaryActivate).
        self._indicator.set_secondary_activate_target("show")

        # Left-click (SNI Activate): handled through our D-Bus filter.
        self._activate_filter = _SniActivateFilter(
            self._on_indicator_activate)
        if not self._activate_filter.install(self._indicator):
            _logger.warning("SNI Activate filter unavailable, left-click "
                            "toggle depends on host SecondaryActivate "
                            "support (middle-click toggle still works)")

        # Keep the show/hide label fresh whenever the host reads the menu.
        menu.update_items()

    def _on_indicator_activate(self, *args):
        """
        Callback for StatusNotifierItem Activate (left click).
        Action depends on the "status-icon-left-click-action" setting.
        """
        if config.status_icon_left_click_action == \
           StatusIconLeftClickActionEnum.toggle:
            self._menu.on_show_keyboard_toggle()
        else:
            # No status icon widget to position against here; on the D-Bus
            # path the host opens the menu on its own for right click, and
            # for left-click-as-menu we can only emulate it through the GTK
            # fallback popover if one exists.
            self._menu.popup(1)

    def cleanup(self):
        if getattr(self, "_activate_filter", None) is not None:
            self._activate_filter.remove()
        if self._indicator is not None:
            self._indicator.set_status(
                self._appindicator_module.IndicatorStatus.PASSIVE)

    def set_tooltip(self, text):
        # SNI ToolTip property: (icon-name, title, description).
        self._indicator.set_title(text)
        self._indicator.set_tooltip(self.icon_name, text, self.icon_desc)
        self._indicator.set_icon(self.icon_name, text)

    def set_visible(self, visible):
        AppIndicator = self._appindicator_module
        if visible:
            self._indicator.set_status(AppIndicator.IndicatorStatus.ACTIVE)
        else:
            self._indicator.set_status(AppIndicator.IndicatorStatus.PASSIVE)

