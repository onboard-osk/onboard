# -*- coding: utf-8 -*-

# Copyright © 2008 Chris Jones <tortoise@tortuga>
# Copyright © 2009-2011 Francesco Fumanti <francesco.fumanti@gmx.net>
# Copyright © 2012 Gerd Kohlberger <lowfi@chello.at>
# Copyright © 2010-2017 marmuta <marmvta@gmail.com>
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

from __future__ import division, print_function, unicode_literals

import time

from Onboard.Version import require_gi_versions
require_gi_versions()
from gi.repository import GObject, GLib, GdkX11, Gdk, Gtk

from Onboard.definitions import DockingMonitor
from Onboard.utils       import Rect
from Onboard.Timer       import CallOnce, Timer
from Onboard.WindowUtils import Orientation, WindowRectPersist, \
                                WindowRectTracker, set_unity_property, \
                                get_monitor_dimensions, \
                                physical_to_monitor_pixel_size
from Onboard import WaylandUtils
from Onboard import WaylandGnomeExtensionUtils
import Onboard.osk as osk

### Logging ###
import logging
_logger = logging.getLogger("KbdWindow")
###############

### Config Singleton ###
from Onboard.Config import Config
config = Config()
########################



class KbdWindowBase:
    """
    Very messy class holds the keyboard widget. The mess is the docked
    window support which is disable because of numerous metacity bugs.
    """
    def __init__(self, keyboard_widget, icp):
        _logger.debug("Entered in __init__")

        self._osk_util   = osk.Util()
        self._osk_struts = osk.Struts()

        self.application = None
        self.keyboard_widget = keyboard_widget
        self.icp = icp

        self.supports_alpha = False

        self._visible = False
        self._sticky = False
        self._iconified = False
        self._maximized = False

        self._screen_resizing = False

        self._docking_enabled = False
        self._docking_edge = None
        self._docking_rect = Rect()
        self._docking_monitor = None
        self._shrink_work_area = False
        self._dock_expand = False
        self._current_struts = None

        self._current_docking_monitor = None
        self._monitor_workarea = {}
        self._monitors = []
        self._signal_handlers = []
        self._surface = None
        self._last_toplevel_state = Gdk.ToplevelState(0)
        self._last_layout_rect = None
        self._native_hint_errors = set()
        self._window_hints_initialized = False
        self._type_hint = None
        self._transparency_css_provider = None
        # Last focused window that is not this keyboard; used to give the
        # caret back after DDE/KWin focuses us on a click (it ignores
        # WM_HINTS input=False for click-to-focus).
        self._last_other_active_window = None

        self._known_window_rects = []
        self._written_window_rects = {}
        self._written_dock_sizes = {}
        self._auto_position_started = False

        self._desktop_switch_count = 0
        self._moved_desktop_switch_count = 0

        # On Wayland we have three ways to make a window that doesn't
        # steal keyboard focus from the application the user is typing
        # into:
        #
        # 1) On KDE Plasma: install a KWin window rule that forces
        #    ``acceptfocus=false`` + ``above=true`` for windows whose
        #    app_id matches "onboard". This keeps the keyboard a regular
        #    GTK toplevel, so it stays draggable and resizable -- the
        #    only Wayland-specific bit is the rule. (vboard's trick.)
        #
        # 2) On GNOME Shell: install a bundled Shell extension
        #    (`onboard@onboard.local`) that does the Mutter equivalent
        #    of the KWin rule -- make_above() + revert-on-focus -- and
        #    keeps the keyboard a regular GTK toplevel (drag + resize).
        #    If install_gnome_extension() fails, the launcher's
        #    auto-XWayland fallback (in `./onboard`) will
        #    already have re-routed the process out of Wayland before
        #    we get here.
        #
        # 3) Other Wayland compositors (Pop_OS, sway, Hyprland,
        #    ...) implementing wlr-layer-shell: fall back to
        #    gtk-layer-shell with ``keyboard-mode=NONE``, anchored
        #    BOTTOM+LEFT+RIGHT so the surface gets a usable size. The
        #    cost is that layer-shell surfaces aren't user-draggable
        #    through the compositor's normal mechanism -- the keyboard
        #    sits anchored to the bottom of the screen.
        self._is_layer_shell = False
        self._uses_kwin_rule = False
        self._uses_gnome_extension = False
        if WaylandUtils.is_wayland():
            if WaylandUtils.is_kde_plasma():
                # Best path for KDE: regular toplevel with KWin rule.
                if WaylandUtils.install_kwin_rule(app_id="onboard"):
                    self._uses_kwin_rule = True
                    _logger.info("Using KWin window rule for keyboard "
                                 "window (drag + resize stay available)")
                else:
                    _logger.warning("KWin rule install failed; falling "
                                    "back to gtk-layer-shell")

            elif WaylandUtils.is_gnome_shell():
                # Best path for GNOME: regular toplevel + bundled
                # Shell extension. If the extension is missing/disabled
                # the launcher's auto-XWayland (Phase A) would already
                # have re-routed us out of Wayland -- so reaching this
                # branch means we are intentionally on native Wayland.
                if WaylandGnomeExtensionUtils.install_gnome_extension():
                    self._uses_gnome_extension = True
                    _logger.info("Using GNOME Shell extension for "
                                 "keyboard window (drag + resize stay "
                                 "available)")
                else:
                    _logger.warning("GNOME Shell extension install/launch "
                                    "failed; no focus protection "
                                    "available -- Onboard will steal "
                                    "keyboard focus on this session. "
                                    "Restart to fallback to XWayland "
                                    "or log out to reload extension.")

            if not (self._uses_kwin_rule or self._uses_gnome_extension):
                self._is_layer_shell = WaylandUtils.init_layer_shell(
                    self, namespace="onboard-keyboard")
                if self._is_layer_shell:
                    _logger.info("Using gtk-layer-shell for keyboard window")
                    if not config.is_docking_enabled():
                        # Anchor BOTTOM + LEFT + RIGHT so the surface
                        # spans the full screen width; without opposite
                        # edges the compositor commits at GTK's initial
                        # ~20x20 natural size and we end up with a tiny
                        # pinned blob.
                        WaylandUtils.set_anchor_bottom(self, expand=True)
                    # Force a sensible minimum height; otherwise the
                    # first surface commit happens before the keyboard
                    # widget has been ``add()``-ed and the compositor
                    # latches a 20px tall surface.
                    try:
                        co = config.window.landscape
                        h = max(int(co.height or 0), 200)
                        self.set_size_request(-1, h)
                    except Exception:
                        self.set_size_request(-1, 250)

        # Never accept keyboard focus. Layer-shell's KeyboardMode.NONE and
        # the KWin rule provide the equivalent behavior on Wayland.
        self.set_focusable(False)
        self.set_can_focus(False)
        self.set_focus_on_click(False)
        Gtk.Window.set_default_icon_name("onboard")
        self.set_icon_name("onboard")
        self.set_title(_("Onboard"))

        # GTK4 replaced the old window-state/configure/visibility signals
        # with GObject properties and surface notifications. Surface signals
        # are connected after realization, when a GdkSurface actually exists.
        self._connect(self, "notify::visible",
                      self._on_visible_notify)
        self._connect(self, "notify::mapped",
                      self._on_mapped_notify)
        self._connect(self, "notify::maximized",
                      self._on_maximized_notify)
        self._connect(self, "notify::display",
                      self._cb_screen_changed)
        self._connect(self, "notify::scale-factor",
                      self._on_scale_factor_notify)
        self._connect(self, "realize", self._cb_realize_event)
        self._connect(self, "unrealize", self._cb_unrealize_event)

        self.detect_window_manager()
        display = self._get_display()
        if display is not None:
            self._display_notify_connected = display
            self._connect(display, "notify::composited",
                          self._on_display_rgba_changed)
            self._connect(display, "notify::rgba",
                          self._on_display_rgba_changed)
        self.check_alpha_support()
        self.update_unrealize_options()

        self.set_child(self.keyboard_widget)
        self._connect_monitors()

        _logger.debug("Leaving __init__")

    def _connect(self, obj, signal, callback):
        """Keep signal ids so a recreated native surface never duplicates them."""
        handler = obj.connect(signal, callback)
        self._signal_handlers.append((obj, handler))
        return handler

    def _disconnect_signals(self):
        for obj, handler in self._signal_handlers:
            try:
                obj.disconnect(handler)
            except (TypeError, RuntimeError):
                pass
        self._signal_handlers = []
        self._surface = None

    def cleanup(self):
        if self._surface is not None and self._surface.get_mapped() and \
           hasattr(self, "clear_struts"):
            self.clear_struts()
        self._disconnect_signals()

    def _get_display(self):
        try:
            return self.get_display()
        except AttributeError:
            return Gdk.Display.get_default()

    def _get_surface(self):
        return self.get_surface() if self.get_realized() else None

    def _get_x11_surface(self):
        surface = self._get_surface()
        if surface is not None and isinstance(surface, GdkX11.X11Surface):
            return surface
        return None

    def _get_native_xid(self):
        surface = self._get_x11_surface()
        return surface.get_xid() if surface is not None else None

    def _set_native_hint(self, method, *args):
        """Apply an X11-only WM hint through the native compatibility layer."""
        if self._is_layer_shell or WaylandUtils.is_wayland():
            return False
        xid = self._get_native_xid()
        if xid is None:
            return False
        function = getattr(self._osk_util, method, None)
        if function is None:
            if method not in self._native_hint_errors:
                self._native_hint_errors.add(method)
                _logger.warning("osk.Util.%s is unavailable; X11 window "
                                "behavior may be incomplete", method)
            return False
        try:
            function(xid, *args)
            return True
        except (TypeError, ValueError, RuntimeError) as e:
            if method not in self._native_hint_errors:
                self._native_hint_errors.add(method)
                _logger.warning("osk.Util.%s failed: %s", method, e)
            return False

    def reset_monitor_workarea(self):
        """Monitor workarea cache; KbdWindow adds the docking rebuild."""
        self._monitor_workarea = {}

    def update_docking_monitor(self):
        """Docking is only implemented in KbdWindow; keep base callbacks safe."""
        return False

    def _on_display_items_changed(self, model, position, removed, added):
        self._connect_monitors()
        self.reset_monitor_workarea()
        self.update_docking_monitor()
        self.check_alpha_support()
        self.queue_draw()

    def _connect_monitors(self):
        display = self._get_display()
        if display is None:
            self._monitors = []
            return
        model = display.get_monitors()
        if getattr(self, "_monitor_model", None) is not model:
            if getattr(self, "_monitor_model", None) is not None:
                for obj, handler in list(self._signal_handlers):
                    if obj is self._monitor_model:
                        obj.disconnect(handler)
                        self._signal_handlers.remove((obj, handler))
            self._monitor_model = model
            self._connect(model, "items-changed",
                          self._on_display_items_changed)

        self._monitors = [model.get_item(i)
                          for i in range(model.get_n_items())]
        # Rebuilding this list is cheap (normally 1-4 monitors) and avoids
        # retaining removed outputs. Old monitor objects are disconnected.
        for obj, handler in list(self._signal_handlers):
            if isinstance(obj, Gdk.Monitor):
                obj.disconnect(handler)
                self._signal_handlers.remove((obj, handler))
        for monitor in self._monitors:
            self._connect(monitor, "notify::geometry",
                          self._on_monitor_geometry_changed)
            self._connect(monitor, "notify::scale-factor",
                          self._on_monitor_geometry_changed)

    def _on_monitor_geometry_changed(self, monitor, pspec):
        self.reset_monitor_workarea()
        self.update_docking_monitor()
        self.queue_draw()

    def _on_display_rgba_changed(self, display, pspec):
        self.check_alpha_support()
        self.queue_draw()

    def _cb_screen_changed(self, widget, pspec=None):
        display = self._get_display()
        if display is not None and \
           getattr(self, "_display_notify_connected", None) is not display:
            self._display_notify_connected = display
            self._connect(display, "notify::composited",
                          self._on_display_rgba_changed)
            self._connect(display, "notify::rgba",
                          self._on_display_rgba_changed)
        self.detect_window_manager()
        self._connect_monitors()
        self.check_alpha_support()
        self.queue_draw()

    def _cb_composited_changed(self, widget):
        self._on_display_rgba_changed(self._get_display(), None)

    def emit_quit_onboard(self):
        self.emit("quit-onboard")

    def detect_window_manager(self):
        """
        Detect the WM and select WM specific behavior.

        Doctests:
        >>> osk_util = osk.Util()
        >>> len(osk_util.get_current_wm_name().lower()) > 0
        True
        """
        wm = config.quirks_name
        if not wm:
            # Returns None on X error BadWindow (LP: 1016980)
            # Keep the same quirks as before in that case.
            wm = self._osk_util.get_current_wm_name()

        if wm:
            config.quirks = None
            for cls in [WMQuirksCompiz, WMQuirksMetacity, WMQuirksMutter]:
                if  wm.lower() in cls.wms:
                    config.quirks = cls()
                    break

        if not config.quirks:
            config.quirks = WMQuirksDefault()

        _logger.debug("window manager: {}".format(wm))
        _logger.debug("quirks selected: {}" \
                                       .format(str(config.quirks.__class__)))
        return True

    def check_alpha_support(self):
        display = self._get_display()
        supports_rgba = bool(display and display.is_rgba())
        composited = bool(display and display.is_composited())
        self.supports_alpha = supports_rgba and \
            (composited or
             config.launched_by == config.LAUNCHER_ARCTICA_GREETER)

        self.keyboard_widget.supports_alpha = self.supports_alpha

        _logger.debug("display changed, supports_alpha={}",
                      self.supports_alpha)

        # GTK4 selects the visual itself. A transparent CSS background on the
        # window and its child replaces set_visual/override_background_color.
        if supports_rgba:
            self.add_css_class("onboard-transparent-window")
            if self._transparency_css_provider is None:
                provider = Gtk.CssProvider()
                provider.load_from_data(
                    b".onboard-transparent-window { "
                    b"background-color: transparent; "
                    b"background-image: none; box-shadow: none; }")
                Gtk.StyleContext.add_provider_for_display(
                    display, provider,
                    Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
                self._transparency_css_provider = provider
        else:
            self.remove_css_class("onboard-transparent-window")
            _logger.info(_("no window transparency available;"
                           " display doesn't support alpha channels"))
        return False

    def _show_first_time(self):
        self.update_window_options()
        self.update_window_scaling_factor(True)
        self.pre_render_keys(*self.get_size())
        self.show()

    def move_resize(self, x, y, w, h):
        if not self.keyboard_widget.is_drag_initiated():
            self.pre_render_keys(w, h)
        super(KbdWindowBase, self).move_resize(x, y, w, h)

    def pre_render_keys(self, w, h):
        self.keyboard_widget.pre_render_keys(self, w, h)

    def get_min_window_size(self):
        min_mm = (50, 20)  # just large enough to grab with a 3 finger gesture
        return physical_to_monitor_pixel_size(self, min_mm, (150, 100))

    def _cb_realize_event(self, *args):
        """Connect to the newly-created GTK4 toplevel and apply native hints."""
        surface = self._get_surface()
        if surface is None:
            return
        self._surface = surface
        self._connect(surface, "notify::state", self._on_toplevel_state_notify)
        self._connect(surface, "layout", self._on_surface_layout)
        self._connect(surface, "notify::mapped", self._on_mapped_notify)
        self._connect(self, "map", self._on_map_apply_hints)
        self._connect(surface, "enter-monitor", self._on_surface_monitor_changed)
        self._connect(surface, "leave-monitor", self._on_surface_monitor_changed)

        if self._is_layer_shell:
            # gtk4-layer-shell initializes the layer surface before realize;
            # anchoring/exclusive zones are updated by the docking code.
            pass
        else:
            self._apply_window_hints()
            self._track_active_window()
            set_unity_property(self)

        if not config.xid_mode:
            if config.is_override_redirect():
                self.set_override_redirect(True)
            self.update_taskbar_hint()
            self.restore_window_rect(startup=True)

        # Gtk.Geometry/Gdk.WindowHints no longer exist. size_request is the
        # GTK4 minimum for both the interactive resize path and touch handles.
        self.set_size_request(*self.get_min_window_size())
        self._on_toplevel_state_notify(surface, None)
        self._on_surface_layout(surface, surface.get_width(),
                                surface.get_height())

        if _logger.isEnabledFor(logging.DEBUG):
            size, size_mm = get_monitor_dimensions(self)
            _logger.debug("realize: monitor dimensions %r pixel, %r mm; "
                          "minimum size %r", size, size_mm,
                          self.get_min_window_size())

    def _apply_window_hints(self):
        self._set_native_hint("set_window_functions",
                              {"resize": True, "move": True,
                               "minimize": True, "close": True,
                               "maximize": False})
        self._set_native_hint("set_override_redirect",
                              bool(config.is_override_redirect()))
        self._set_native_hint("set_window_type_hint",
                              config.quirks.get_window_type_hint(self))
        self._type_hint = config.quirks.get_window_type_hint(self)
        self._set_native_hint("set_accept_focus", False)
        # GTK4 has no focus-on-map API and always writes WM_HINTS
        # input=True while mapping, so a WM would otherwise focus the
        # keyboard and steal the caret from the user's text field. A zero
        # _NET_WM_USER_TIME marks the map as "not user initiated", which
        # Mutter/KWin honour by keeping the current focus.
        self._set_native_hint("set_x_property", "_NET_WM_USER_TIME", 0)
        self._set_native_hint("set_above", True)
        self._window_hints_initialized = True

    def _disconnect_surface_signals(self):
        for obj, handler in list(self._signal_handlers):
            if isinstance(obj, Gdk.Surface):
                obj.disconnect(handler)
                self._signal_handlers.remove((obj, handler))
        self._surface = None

    def _cb_unrealize_event(self, *args):
        self._disconnect_surface_signals()
        self._window_hints_initialized = False
        self.update_unrealize_options()

    def update_unrealize_options(self):
        if not config.xid_mode:
            self.set_decorated(config.window.window_decoration)
            if not self._is_layer_shell:
                self._type_hint = config.quirks.get_window_type_hint(self)
                if self.get_realized():
                    self._set_native_hint("set_window_type_hint",
                                          self._type_hint)

    def update_window_options(self, startup=False):
        if config.xid_mode:
            return

        recreate = False
        if config.window.window_decoration != self.get_decorated():
            recreate = True
        if config.is_override_redirect() != self.get_override_redirect():
            recreate = True
        if not self._is_layer_shell:
            type_hint = config.quirks.get_window_type_hint(self)
            if type_hint != self._type_hint:
                recreate = True

        if recreate and not startup:
            self._recreate_window()
        elif self.get_realized():
            self._apply_window_hints()
        self.update_sticky_state()

    def _recreate_window(self):
        """Recreate only the native surface; keep widget, layout and home rect."""
        _logger.info("recreating native surface - window options changed")
        visible = self.is_visible() if self.get_realized() else None
        rect = self._window_rect.copy() if self._window_rect is not None else None
        if visible is not None:
            self.clear_struts()
            Gtk.Window.set_visible(self, False)
            self.unrealize()
            self._override_redirect = False
            self._window_hints_initialized = False
        self.realize()
        if rect is not None:
            self._window_rect = rect
            self.move_resize(*rect)
        if visible is not None:
            Gtk.Window.set_visible(self, visible)

    def set_override_redirect(self, value):
        """WindowRectTracker compatibility; GTK4 exposes no public OR API."""
        self._override_redirect = bool(value)
        return self._set_native_hint("set_override_redirect",
                                     self._override_redirect)

    def stick(self):
        self._sticky = True
        return self._set_native_hint("set_sticky", True)

    def unstick(self):
        self._sticky = False
        return self._set_native_hint("set_sticky", False)

    def iconify(self):
        # GTK4's Gtk.Window.minimize() is the portable request. The native
        # fallback covers older GTK4/X11 combinations and WM quirks.
        self.minimize()
        self._iconified = True

    def deiconify(self):
        self.unminimize()
        self._iconified = False
        self.present()

    def update_sticky_state(self):
        if not config.xid_mode:
            sticky = config.get_sticky_state()
            if self._sticky != sticky:
                if sticky:
                    self.stick()
                else:
                    self.unstick()
                self._sticky = sticky
            if self.icp:
                self.icp.update_sticky_state()

    def update_taskbar_hint(self):
        config.quirks.update_taskbar_hint(self)

    def _on_surface_layout(self, surface, width, height):
        self.update_window_rect()
        self.update_window_scaling_factor()
        if self._window_rect is not None:
            rect = Rect(self._window_rect.x, self._window_rect.y,
                        width, height)
        else:
            rect = Rect(0, 0, width, height)
        self._last_layout_rect = rect.copy()
        if _logger.isEnabledFor(logging.DEBUG):
            _logger.debug("surface-layout: %s, allocated %sx%s, window %s, "
                          "scaling factor %s", rect,
                          self.get_allocated_width(),
                          self.get_allocated_height(), self.get_rect(),
                          config.window_scaling_factor)

    def _on_configure_event(self, widget=None, event=None):
        """Compatibility entry point; GTK4 callers use _on_surface_layout."""
        surface = self._get_surface()
        if surface is not None:
            self._on_surface_layout(surface, surface.get_width(),
                                    surface.get_height())

    def _on_surface_monitor_changed(self, surface, monitor):
        self.reset_monitor_workarea()
        self.update_docking_monitor()
        self.update_window_scaling_factor()

    def _on_scale_factor_notify(self, widget, pspec):
        self.update_window_scaling_factor()

    def update_window_scaling_factor(self, startup = False):
        """ check for changes to the window-scaling-factor """
        scale = self.get_scale_factor()
        _logger.debug("update_window_scaling_factor: scale {}"
                      .format(scale))

        if not scale is None and \
           config.window_scaling_factor != scale:
            config.window_scaling_factor = scale
            _logger.info("new window-scaling-factor '{}'".format(scale))

            keyboard = self.keyboard_widget.keyboard

            # In override redirect mode the window gets stuck with
            # the old scale -> recreate it
            if config.is_override_redirect() and \
               not startup and \
               not config.xid_mode:
                self._recreate_window()

                # Release pressed keys in case the switch was initiated
                # by Onboard, e.g. with the Return key in the terminal.
                keyboard.release_pressed_keys()

            # invalidate all images and key surfaces
            self.keyboard_widget.invalidate_images()
            keyboard.invalidate_ui()
            keyboard.commit_ui_updates()

    def is_visible(self):
        if not self.get_mapped():
            return False
        return self._visible

    def _on_visible_notify(self, widget, pspec):
        # Gtk.Window.set_visible(True) maps asynchronously. Keep _visible in
        # sync for auto-show and D-Bus even before the map signal arrives.
        self._visible = bool(self.get_visible())

    def _on_mapped_notify(self, widget, pspec=None):
        mapped = self.get_mapped()
        if mapped:
            # GTK writes its own WM_HINTS while mapping; re-apply the
            # accept-focus/user-time hints afterwards so the WM keeps the
            # caret in the user's application and clicks don't focus the
            # keyboard.
            self._apply_window_hints()
        if not mapped:
            self._visible = False
        else:
            self._visible = bool(self.get_visible())

    def set_visible(self, visible):
        # Lazily show the window for smooth startup,
        # in particular with force-to-top mode enabled.
        if not self.get_realized():
            self._show_first_time()

        # Make sure the move button stays visible
        # Do this on hiding the window, because the window position
        # is unreliable when unhiding.
        if not visible and \
           self.can_move_into_view():
            self.move_home_rect_into_view()

        config.quirks.set_visible(self, visible)
        self.on_visibility_changed(visible)

    def on_visibility_changed(self, visible):

        if not visible:
            keyboard = self.keyboard_widget.keyboard
            keyboard.stop_raise_attempts()

        visible_before = self._visible
        self._visible = visible

        if not self._screen_resizing:
            if visible:
                self.set_icp_visible(False)
                self.update_sticky_state()
            else:
                # show the icon palette
                if config.is_icon_palette_in_use():
                    self.set_icp_visible(True)

        # update indicator menu for unity and unity2d
        # not necessary but doesn't hurt in gnome-shell, gnome classic
        if self.application:
            status_icon = self.application.status_icon
            if status_icon:
                status_icon.update_menu_items()

            service = self.application.service_keyboard
            if service:
                service.PropertiesChanged(service.IFACE,
                                          {'Visible': visible}, ['Visible'])

    def set_opacity(self, opacity):
        self.keyboard_widget.set_opacity(opacity)

    def get_opacity(self):
        return self.keyboard_widget.get_opacity()

    def is_maximized(self):
        return self._maximized

    def is_iconified(self):
        # Force-to-top windows are ignored by the window manager
        # and cannot be in iconified state.
        if config.is_force_to_top():
            return False

        return self._iconified

    def set_icp_visible(self, visible):
        """ Show/hide the icon palette """
        if self.icp:
            if visible:
                self.icp.show()
            else:
                self.icp.hide()

    def _cb_visibility_notify(self, widget, event=None):
        self._on_mapped_notify(widget, None)

    def _on_toplevel_state_notify(self, surface, pspec):
        state = surface.get_state()
        old_state = self._last_toplevel_state
        self._last_toplevel_state = state
        _logger.debug("toplevel-state: old=%s, new=%s", old_state, state)

        maximized = bool(state & Gdk.ToplevelState.MAXIMIZED)
        if maximized != self._maximized:
            self._maximized = maximized

        iconified = bool(state & Gdk.ToplevelState.MINIMIZED)
        if iconified != self._iconified:
            self._iconified = iconified
            self._on_iconification_state_changed(iconified)

        sticky = bool(state & Gdk.ToplevelState.STICKY)
        if sticky != self._sticky:
            self._sticky = sticky

    def _on_maximized_notify(self, widget, pspec):
        self._maximized = bool(self.is_maximized())

    def _cb_window_state_event(self, widget, event=None):
        """Compatibility shim for old callers; state now comes from Gdk.Toplevel."""
        surface = self._get_surface()
        if surface is not None:
            self._on_toplevel_state_notify(surface, None)

    def _on_iconification_state_changed(self, iconified):
            visible = not iconified
            was_visible = self.is_visible()

            self.on_visibility_changed(visible)

            # Cancel visibility transitions still in progress
            self.keyboard_widget.transition_visible_to(visible, 0.0)

            if was_visible != visible:
                if visible:
                    # Hiding may have left the window opacity at 0.
                    # Ramp up the opacity when it was unminimized by
                    # clicking the (unity) launcher.
                    self.keyboard_widget.update_transparency()

                # - Unminimizing from unity-2d launcher is a user
                #   triggered unhide -> lock auto-show visible.
                # - Minimizing while locked visible -> unlock
                keyboard = self.keyboard_widget.keyboard
                keyboard.update_auto_show_on_visibility_change(visible)

            return

    def on_transition_done(self, visible_before, visible_now):
        pass

    def do_set_gravity(self, edgeGravity):
        """Legacy gravity API backed by the GTK4 docking implementation."""
        self.edgeGravity = edgeGravity
        config.window.docking_edge = edgeGravity == Gdk.Gravity.SOUTH
        self.update_docking(force_update=True)
        return False

    def do_set_strut(self):
        self._set_docking_struts(True, config.window.docking_edge,
                                 self.get_dock_expand())
        return False

    def can_move_into_view(self):
        return not config.xid_mode and \
           not config.has_window_decoration() and \
           not config.is_docking_enabled()


    def get_orientation_config_object(self):
        return None


class KbdWindow(KbdWindowBase, WindowRectPersist, Gtk.Window):

    # Minimum window size (for resizing in system mode, see handle_motion())
    MINIMUM_SIZE = 20

    home_rect = None

    def __init__(self, keyboard_widget, icp):
        self._last_ignore_configure_time = None
        self._last_configures = []
        self._configure_event_after_id = None
        self._was_visible = False
        self._user_positioning_begin_rect = Rect()
        self._realize_docking_time = None

        Gtk.Window.__init__(self,
                            width_request=self.MINIMUM_SIZE,
                            height_request=self.MINIMUM_SIZE)

        KbdWindowBase.__init__(self, keyboard_widget, icp)

        WindowRectPersist.__init__(self)

        GObject.signal_new("quit-onboard", KbdWindow,
                           GObject.SignalFlags.RUN_LAST,
                           GObject.TYPE_BOOLEAN, ())

        self._auto_position_poll_timer = Timer()

        self.restore_window_rect(startup=True)

        self.connect("map",                     self._on_map_event)
        self.connect("unmap",                   self._on_unmap_event)
        self.connect("close-request", self._on_delete_event)

        self._osk_util.connect_root_property_notify(["_NET_WORKAREA",
                                                     "_NET_CURRENT_DESKTOP",
                                                     "_NET_ACTIVE_WINDOW"],
                                                self._on_root_property_notify)

        once = CallOnce(100).enqueue  # call at most once per 100ms

        rect_changed = lambda x: once(self._on_config_rect_changed)
        config.window.position_notify_add(rect_changed)
        config.window.size_notify_add(rect_changed)

        dock_size_changed = lambda x: once(self._on_config_dock_size_changed)
        config.window.dock_size_notify_add(dock_size_changed)

    def cleanup(self):
        self.stop_auto_positioning()
        if self._configure_event_after_id:
            GLib.source_remove(self._configure_event_after_id)
            self._configure_event_after_id = None
        WindowRectPersist.cleanup(self)
        KbdWindowBase.cleanup(self)
        if self.icp:
            self.icp.cleanup()
            self.icp.destroy()
            self.icp = None

    def _on_root_property_notify(self, property):
        """ Fixme: Exceptions get lost in here."""

        if property == "_NET_WORKAREA":

            if config.is_docking_enabled() and \
               not config.xid_mode:

                # Precise: Unity launcher reacts to work area change and
                # Onboard gets trapped in an endles loop of strut resizing
                # including and excluding the launchers width.
                # ignore workarea changes most likely caused by us.
                if self._realize_docking_time is not None and \
                   time.time() - self._realize_docking_time < 1.0:
                    _logger.info("workarea change ignored - "
                                 "it's too soon after setting struts")
                else:
                    monitor = self.get_docking_monitor()
                    new_area = self.get_monitor_workarea(monitor)
                    area = self._monitor_workarea.get(monitor)
                    if area:
                        # Only check for x changes, y is too dangerous
                        # for now, too easy to get the timing wrong and
                        # end up with double docks.
                        if area.x != new_area.x or \
                        area.w != new_area.w:
                            area.x = new_area.x
                            area.w = new_area.w

                            _logger.info("workarea changed to {}, "
                                        "using {} for docking." \
                                        .format(str(new_area), str(area)))
                            self.update_docking()

        elif property == "_NET_CURRENT_DESKTOP":
            # OpenBox: Make sure to move the keyboard to the new desktop
            #          on the next occasion.
            # Unity:   Never reached (Raring), _NET_CURRENT_DESKTOP isn't
            #          set when switching desktops there. However we do get a
            #          configure event, so the transitioning code moves the
            #          window and it is brought to the current desktop anyway.
            self._desktop_switch_count += 1

        elif property == "_NET_ACTIVE_WINDOW":
            self._track_active_window()

    def _track_active_window(self):
        """Remember the last focused window that isn't the keyboard."""
        if config.xid_mode:
            return
        try:
            active = self._osk_util.get_active_window()
            xid = self._get_native_xid()
            if active and xid and int(active) != int(xid):
                self._last_other_active_window = int(active)
        except (AttributeError, RuntimeError, TypeError, ValueError):
            pass

    def restore_input_focus(self):
        """
        Give the X input focus back to the application the user was typing
        in. DDE/KWin activates the keyboard on click even with WM_HINTS
        input=False, which would otherwise deliver XTest keys to Onboard.
        """
        if config.xid_mode:
            return
        previous = self._last_other_active_window
        if not previous:
            return
        try:
            xid = self._get_native_xid()
            active = self._osk_util.get_active_window()
            if xid and active and int(active) == int(xid):
                self._osk_util.set_input_focus(previous)
        except (AttributeError, RuntimeError, TypeError, ValueError):
            pass

    def _on_map_apply_hints(self, *args):
        """Re-apply WM hints after GTK has written its own during mapping."""
        self._apply_window_hints()

    def _on_map_event(self, user_data):
        # GTK4 rewrites WM_HINTS while mapping the surface, which would
        # overwrite the input hint applied at realize time. Re-apply it so
        # the keyboard never takes keyboard focus away from the target
        # application.
        if self._is_layer_shell or WaylandUtils.is_wayland():
            return
        self._set_native_hint("set_accept_focus", False)
        self._set_native_hint("set_above", True)

    def _on_unmap_event(self, user_data):
        # Turn off struts in case this unmap is in response to
        # changes in window options, force-to-top in particular.
        if config.is_docking_enabled():
            self.clear_struts()

        # untity starts onboard before the desktops
        # workarea has settled, reset it here on hiding,
        # as we know our struts are gone from this point.
        self.reset_monitor_workarea()

    def on_visibility_changed(self, visible):
        if not self._visible and visible and \
           not config.is_docking_enabled() and \
           not config.xid_mode:
            rect = self.get_current_rect()
            if not rect is None: # shouldn't happen, fix this
                self.move_resize(*rect) # sync position
                self.keyboard_widget.sync_transition_position(rect)

        KbdWindowBase.on_visibility_changed(self, visible)

    def _on_config_rect_changed(self):
        """ Gsettings position or size changed """
        if not config.xid_mode and \
           not config.is_docking_enabled():
            orientation = self.get_screen_orientation()
            rect = self.read_window_rect(orientation)

            # Only apply the new rect if it isn't the one we just wrote to
            # gsettings. Someone has to have manually changed the values
            # in gsettings to allow moving the window.
            rects = list(self._written_window_rects.values())
            if not any(rect == r for r in rects):
                self.restore_window_rect()

    def _on_config_dock_size_changed(self):
        """ Gsettings size changed """
        if not config.xid_mode and \
           config.is_docking_enabled():
            size = self.get_dock_size()

            # Only apply the new rect if it isn't the one we just wrote to
            # gsettings. Someone has to have manually changed the values
            # in gsettings to allow moving the window.
            sizes = list(self._written_dock_sizes.values())
            if not any(size == sz for sz in sizes):
                self.restore_window_rect()

    def on_user_positioning_begin(self):
        keyboard = self.keyboard_widget.keyboard

        self.stop_save_position_timer()
        self.stop_auto_positioning()
        keyboard.stop_raise_attempts()
        keyboard.auto_show_lock("user-positioning")

        self._user_positioning_begin_rect = self.get_rect()

    def on_user_positioning_done(self):
        self.update_window_rect()

        # self.detect_docking()
        if config.is_docking_enabled():
            self.write_docking_size(self.get_screen_orientation(),
                                    self.get_size())
            self.update_docking()
        else:
            # Attempt to filter out accidental resize frame clicks to prevent
            # losing the home position without clear user intention.
            proximity = 30
            rh = self.get_home_rect()
            began_near_home = \
                self._user_positioning_begin_rect.inflate(proximity) \
                .intersection(rh) == rh
            moved = self.keyboard_widget.was_moving()
            update_home_position = began_near_home or moved

            self.update_home_rect(update_home_position)

        # Thaw auto show only after a short delay to stop the window
        # from hiding due to spurios focus events after a system resize.
        keyboard = self.keyboard_widget.keyboard
        keyboard.auto_show_lock("user-positioning", 1.0)

    def detect_docking(self):
        if self.keyboard_widget.was_moving():
            config.window.docking_enabled = False

    def _on_surface_layout(self, surface, width, height):
        KbdWindowBase._on_surface_layout(self, surface, width, height)

        if not config.is_docking_enabled():
            # Gtk4 layout replaces configure-event. Queue the user-position
            # classifier until keyboard/layout handlers have run.
            if self._configure_event_after_id:
                GLib.source_remove(self._configure_event_after_id)
            self._configure_event_after_id = GLib.idle_add(
                self._on_configure_event_after, surface)

    def _on_configure_event(self, widget=None, event=None):
        KbdWindowBase._on_configure_event(self, widget, event)

    def _on_configure_event_after(self, widget, event=None):
        self._configure_event_after_id = None
        """
        Run this after KeyboardWidget's layout handler.
        After resizing Keyboard.update_layout() has to be called before
        limit_position() or the window jumps when it was close
        to the opposite screen edge of the resize handle.
        """
        # Configure event due to user positioning?
        result = self._filter_configure_event(self._window_rect)
        if result == 0:
            self.update_home_rect()

            # While moving with the title bar...
            if config.has_window_decoration():

                # stop auto-show from hiding the keyboard
                keyboard = self.keyboard_widget.keyboard
                keyboard.auto_show_lock("configure-event", 1.0)

                # cut off any leftover auto-show repositioning
                self.stop_auto_positioning()

                # keep the window active (LP: #1461823)
                self.keyboard_widget.touch_inactivity_timer()

    def _filter_configure_event(self, rect):
        """
        Returns 0 for detected user positioning/sizing.
        Multiple defenses against false positives, i.e.
        window movement by autoshow, screen rotation, whathaveyou.
        """

        # There is no user positioning in xembed mode.
        if config.xid_mode:
            return -1

        # There is no system provided way to move/resize in
        # force-to-top mode. Solely rely on on_user_positioning_done().
        if config.is_force_to_top():
            return -2

        # There is no user positioning for invisible windows.
        if not self.is_visible():
            return -3

        # There is no user positioning for iconified windows.
        if self.is_iconified():
            return -4

        # There is no user positioning for maximized windows.
        if self.is_maximized():
            return -5

        # Remember past n configure events.
        now = time.time()
        max_events = 4
        self._last_configures = self._last_configures[-(max_events - 1):]

        # Same rect as before?
        if len(self._last_configures) and \
           self._last_configures[-1][0] == rect:
            return 1

        self._last_configures.append([rect, now])

        # Only just started?
        if len(self._last_configures) < max_events:
            return 2

        # Did we just move the window by auto-show?
        if not self._last_ignore_configure_time is None and \
           time.time() - self._last_ignore_configure_time < 0.5:
            return 3

        # Is the new window rect one of our known ones?
        if self.is_known_rect(self._window_rect):
            return 4

        # Dragging the decorated frame doesn't produce continous
        # configure-events anymore as in Oneriric (Precise).
        # Disable all affected checks based on this.
        # The home rect will probably get lost occasionally.
        if not config.has_window_decoration():

            # Less than n configure events in the last x seconds?
            first = self._last_configures[0]
            intervall = now - first[1]
            if intervall > 1.0:
                return 5

            # Is there a jump > threshold in past positions?
            r0 = self._last_configures[-1][0]
            r1 = self._last_configures[-2][0]
            dx = r1.x - r0.x
            dy = r1.y - r0.y
            d2 = dx * dx + dy * dy
            if d2 > 50**2:
                self._last_configures = [] # restart
                return 6

        return 0

    def ignore_configure_events(self):
        self._last_ignore_configure_time = time.time()

    def remember_rect(self, rect):
        """
        Remember the last 3 rectangles of auto-show repositioning.
        Time and order of configure events is somewhat unpredictable,
        so don't rely only on a single remembered rect.
        """
        self._known_window_rects = self._known_window_rects[-3:]
        self._known_window_rects.append(rect)

        # Remembering the rects doesn't help if respositioning outside
        # of the work area in compiz with force-to-top mode disabled.
        # WM corrects window positions to fit into the viewable area.
        # -> add timing based block
        self.ignore_configure_events()

    def get_known_rects(self):
        """
        Return all rects that may have resulted from internal
        window moves, not from user controlled drag operations.
        """
        rects = list(self._known_window_rects)

        co = config.window.landscape
        rects.append(Rect(co.x, co.y, co.width, co.height))

        co = config.window.portrait
        rects.append(Rect(co.x, co.y, co.width, co.height))

        rects.append(self.home_rect)
        return rects

    def is_known_rect(self, rect):
        """
        The home rect should be updated in response to user positiong/resizing.
        However we are unable to detect the end of window movement/resizing
        when window decoration is enabled. Instead we check if the current
        window rect is different from the ones auto-show knows and assume
        the user has changed it in this case.
        """
        return any(rect == r for r in self.get_known_rects())

    def move_home_rect_into_view(self):
        """
        Make sure the home rect is valid, move it if necessary.
        This function may be called even if the window is invisible.
        """
        rect = self._window_rect.copy()
        x, y = rect.x, rect.y
        _x, _y = self.keyboard_widget.limit_position(x, y)
        if _x != x or _y != y:
            self.update_home_rect()

    def update_home_rect(self, update_home_position=True):
        if config.is_docking_enabled():
            return

        # update home rect
        rect = self._window_rect.copy()
        if not update_home_position:
            rh = self.home_rect
            rect.x = rh.x
            rect.y = rh.y

        # Make sure the move button stays visible
        if self.can_move_into_view():
            rect.x, rect.y = self.keyboard_widget.limit_position(rect.x, rect.y)

        self.home_rect = rect.copy()
        self.start_save_position_timer()

        # Make transitions aware of the new position,
        # undoubtedly reached by user positioning.
        # Else, window snaps back to the last transition position.
        self.keyboard_widget.sync_transition_position(rect)

    def get_home_rect(self):
        """
        Get the un-repositioned rect, the one auto-show falls back to
        when there is nowhere else to move.
        """
        if config.is_docking_enabled():
            rect = self.get_dock_rect()
        else:
            rect = self.home_rect
        return rect

    def get_visible_rect(self):
        """
        Returns the rect of the visible window rect with auto-show
        repositioning taken into account.
        """
        home_rect = self.get_home_rect()  # aware of docking
        rect = home_rect

        if config.is_auto_show_enabled():

            r = self.get_repositioned_window_rect(home_rect)
            if not r is None:
                rect = r

        return rect

    def auto_position(self):
        self._auto_position_started = True

        # Leave the first commit to AutoShow._begin_transition()
        self.update_position(False)

        # With docking enabled, when focusing the search entry of a
        # maximized firefox window, it changes position when the work
        # area shrinks and ends up below Onboard.
        # -> periodically update the window position for a little while,
        #    this way slow systems can catch up too eventually (Nexus 7).
        self._poll_auto_position_start_time = time.time()
        start_delay = 0.1
        self._auto_position_poll_timer.start(start_delay,
                                             self._on_auto_position_poll,
                                             start_delay)

    def _on_auto_position_poll(self, delay):
        self.update_position()

        # start another timer for progressively longer intervals
        delay = min(delay * 2.0, 1.0)
        if time.time() + delay < self._poll_auto_position_start_time + 3.0:
            self._auto_position_poll_timer.start(delay,
                                                 self._on_auto_position_poll,
                                                 delay)
            return True
        else:
            return False

    def stop_auto_positioning(self):
        self._auto_position_poll_timer.stop()

    def update_position(self, commit=True):
        home_rect = self.get_home_rect()
        rect = self.get_repositioned_window_rect(home_rect)
        if rect is None:
            # move back home
            rect = home_rect

        if self.get_position() != rect.get_position():
            self.keyboard_widget.transition_position_to(rect.x, rect.y)
            if commit:
                self.keyboard_widget.commit_transition()

    def get_repositioned_window_rect(self, home_rect):
        if config.can_auto_show_reposition():
            clearance = config.auto_show.widget_clearance
            test_clearance = clearance
            move_clearance = clearance
            limit_rects = None  # None: all monitors

            # No test clearance when docking. Make it harder to jump
            # out of the dock, for example for the bottom search box
            # in maximized firefox.
            if config.is_docking_enabled():
                test_clearance = (clearance[0], 0, clearance[2], 0)

                # limit the horizontal freedom to the docking monitor
                area, geom = self.get_docking_monitor_rects()
                limit_rects = [area]

            horizontal, vertical = self.get_repositioning_constraints()
            keyboard = self.keyboard_widget.keyboard
            rect = keyboard.get_auto_show_repositioned_window_rect( \
                                            self.keyboard_widget,
                                            home_rect, limit_rects,
                                            test_clearance, move_clearance,
                                            horizontal, vertical)
        else:
            rect = None

        return rect

    def reposition(self, x, y):
        """
        Move the window from a transition, not meant for user positioning.
        """
        # remember rects to distinguish from user move/resize
        w, h = self.get_size()
        self.remember_rect(Rect(x, y, w, h))

        # In Trusty, Compiz, floating window with force-to-top enabled,
        # this window's configure-event lies about the window position
        # after un-hiding by auto-show, which leads to jumping when
        # moving or resizing afterwards.
        #
        # Test case:
        # 1) Start onboard with auto-show enabled
        # 2) Focus text entry to show the keyboard
        # 3) Move the keyboard
        # 4) Unfocus all text entries to hide the keyboard
        # 5) Focus text entry to show the keyboard
        # 6) Move the keyboard
        #    -> keyboard jumps to the previous position
        #
        # Workaround: force position change to get new, hopefully
        #             correct configure-events
        if self._auto_position_started:
            self._auto_position_started = False
            if config.quirks.must_fix_configure_event():
                self.move(x-1, y)

        self.move(x, y)

    def get_repositioning_constraints(self):
        """
        Return allowed respositioning directions for auto-show.
        """
        if config.is_docking_enabled() and \
           self.get_dock_expand():
            return False, True
        else:
            return True, True

    def get_hidden_rect(self):
        """
        Returns the rect of the hidden window with auto-show
        repositioning taken into account.
        """
        if config.is_docking_enabled():
            return self.get_docking_hideout_rect()
        return self.get_visible_rect()

    def get_current_rect(self):
        """
        Returns the window rect with auto-show
        repositioning taken into account.
        """
        if self.is_visible():
            rect = self.get_visible_rect()
        else:
            rect = self.get_hidden_rect()
        return rect

    def on_restore_window_rect(self, rect):
        """
        Overload for WindowRectPersist.
        """
        if not config.is_docking_enabled():
            # Limit position to screen boundaries, e.g. after resolution change
            if self.can_move_into_view():
                x, y = self.keyboard_widget.limit_position(rect.x, rect.y,
                            visible_rect=Rect(0, 0, rect.w, rect.h))
                rect = rect.copy()
                rect.x, rect.y = x, y
            self.home_rect = rect.copy()

        # check for alternative auto-show position
        r = self.get_current_rect()
        if r != rect:
            # remember our rects to distinguish from user move/resize
            self.remember_rect(r)
            rect = r

        self.keyboard_widget.sync_transition_position(rect)
        return rect

    def on_save_window_rect(self, rect):
        """
        Overload for WindowRectPersist.
        """
        # Ignore <rect> (self._window_rect), it may just be a temporary one
        # set by auto-show. Save the user selected home_rect instead.
        return self.home_rect

    def read_window_rect(self, orientation):
        """
        Read orientation dependent rect.
        Overload for WindowRectPersist.
        """
        if orientation == Orientation.LANDSCAPE:
            co = config.window.landscape
        else:
            co = config.window.portrait

        # limit size due to LP #1633284, gsettings values might be negative
        min_width, min_height = self.get_min_window_size()
        rect = Rect(co.x,
                    co.y,
                    max(co.width, min_width),
                    max(co.height, min_height))
        return rect

    def write_window_rect(self, orientation, rect):
        """
        Write orientation dependent rect.
        Overload for WindowRectPersist.
        """
        # There are separate rects for normal and rotated screen (tablets).
        if orientation == Orientation.LANDSCAPE:
            co = config.window.landscape
        else:
            co = config.window.portrait

        # remember that we wrote this rect to gsettings
        self._written_window_rects[orientation] = rect.copy()

        # write to gsettings and trigger notifications
        co.delay()
        co.x, co.y, co.width, co.height = rect
        co.apply()

    def write_docking_size(self, orientation, size):
        co = self.get_orientation_config_object()
        expand = self.get_dock_expand()

        # remember that we wrote this rect to gsettings
        self._written_dock_sizes[orientation] = tuple(size)

        # write to gsettings and trigger notifications
        co.delay()
        if not expand:
            co.dock_width = size[0]
        co.dock_height = size[1]
        co.apply()

    def get_orientation_config_object(self):
        orientation = self.get_screen_orientation()
        if orientation == Orientation.LANDSCAPE:
            co = config.window.landscape
        else:
            co = config.window.portrait
        return co

    def on_transition_done(self, visible_before, visible_now):
        if visible_now:
            self.assure_on_current_desktop()
            self.update_docking()

    def on_screen_size_changed(self, *args):
        """Monitor rotation, hot-plug or workarea layout change."""
        if _logger.isEnabledFor(logging.DEBUG):
            _logger.debug("on_screen_size_changed: %r", args)

        if config.is_docking_enabled():
            # Can't correctly position the window while struts are active
            # -> turn them off for a moment
            self.clear_struts()

            # Attempt to hide the keyboard now. This won't work that well
            # as the system doesn't refresh the screen anymore until
            # after the rotation.
            self._was_visible = self.is_visible()
            self._screen_resizing = True
            keyboard_widget = self.keyboard_widget
            if keyboard_widget:
                keyboard_widget.transition_visible_to(False, 0.0)
                keyboard_widget.commit_transition()

        WindowRectPersist.on_screen_size_changed(self, *args)

    def on_screen_size_changed_delayed(self, *args):
        if config.is_docking_enabled():
            self._screen_resizing = False
            self.reset_monitor_workarea()

            # The keyboard size may have changed, draw with the new size now,
            # while it's still in the hideout, so we don't have to watch.
            self.restore_window_rect()
            self.keyboard_widget.process_updates()

            keyboard_widget = self.keyboard_widget
            if keyboard_widget and self._was_visible:
                keyboard_widget.transition_visible_to(True, 0.0, 0.4)
                keyboard_widget.commit_transition()
        else:
            self.restore_window_rect()

    def limit_size(self, rect):
        """
        Limits the given window rect to fit on screen.
        """
        if self.keyboard_widget:
            return self.keyboard_widget.limit_size(rect)
        return rect

    def _on_delete_event(self, event, data=None):
        if config.lockdown.disable_quit:
            if self.keyboard_widget:
                return True
        else:
            self.emit_quit_onboard()

    def on_docking_notify(self):
        self.update_docking()
        self.keyboard_widget.update_window_handles()

    def update_docking(self, force_update = False):
        enable = config.is_docking_enabled()
        if enable:
            rect = self.get_dock_rect()
        else:
            rect = Rect()
        shrink = config.window.docking_shrink_workarea
        expand = self.get_dock_expand()
        edge = config.window.docking_edge
        monitor = self.get_docking_monitor(True)

        if self._docking_enabled != enable or \
           (self._docking_enabled and \
            (self._docking_rect != rect or \
             self._shrink_work_area != shrink or \
             self._dock_expand != expand or \
             bool(self._current_struts) != shrink or
             self._docking_monitor != monitor)
           ):
            self._current_docking_monitor = monitor

            self._realize_docking(enable)

            self._shrink_work_area = shrink
            self._dock_expand = expand
            self._docking_edge = edge
            self._docking_monitor = monitor
            self._docking_enabled = enable
            self._docking_rect = rect

    def _realize_docking(self, enable):
        if enable:
            self._set_docking_struts(config.window.docking_shrink_workarea,
                                     config.window.docking_edge,
                                     self.get_dock_expand())
            self.restore_window_rect() # knows about docking
            self._realize_docking_time = time.time()
        else:
            self.restore_window_rect()
            self.clear_struts()
            self._realize_docking_time = None


    def update_docking_monitor(self):
        mon_before = self._current_docking_monitor
        mon_now = self.get_docking_monitor(True)
        self._current_docking_monitor = mon_now
        return mon_before != mon_now

    def clear_struts(self):
        self._set_docking_struts(False)

    def _set_docking_struts(self, enable, edge = None, expand = True):
        if not self.get_realized():
            # no window, no xid
            return

        # Wayland path: replace _NET_WM_STRUT_PARTIAL with layer-shell's
        # exclusive zone. Anchor the surface to the requested edge so the
        # compositor lays it out correctly.
        if self._is_layer_shell:
            if not enable:
                WaylandUtils.set_exclusive_zone(self, 0)
                WaylandUtils.clear_anchors(self)
                if not config.is_docking_enabled():
                    # Back to the floating keyboard: keep the same
                    # bottom/left/right anchoring used at startup, otherwise
                    # the surface stays unanchored and cannot be moved.
                    WaylandUtils.set_anchor_bottom(self, expand=True)
                self._current_struts = None
                return
            rect = self.get_dock_rect()
            if edge:  # Bottom
                WaylandUtils.set_anchor_bottom(self, expand=expand)
            else:     # Top
                WaylandUtils.set_anchor_top(self, expand=expand)
            # gtk-layer-shell's exclusive zone is in surface-local (logical)
            # units, the same units as rect.h; do not scale it.
            WaylandUtils.set_exclusive_zone(self, max(1, int(round(rect.h))))
            self._current_struts = ("layer-shell", rect.h, edge, expand)
            return

        xid = self._get_native_xid()
        if xid is None:
            # Docking struts are X11-only; layer-shell handled above.
            return

        if not enable:
            self._apply_struts(xid, None)
            return

        area, geom = self.get_docking_monitor_rects()

        rect = self.get_dock_rect()
        top_start_x = top_end_x = 0
        bottom_start_x = bottom_end_x = 0

        if edge: # Bottom
            top    = 0
            bottom = geom.h - area.bottom() + rect.h
            #bottom = root.h - area.bottom() + rect.h
            bottom_start_x = rect.left()
            bottom_end_x   = rect.right() - 1
        else:    # Top
            top    = area.top() + rect.h
            bottom = 0
            top_start_x = rect.left()
            top_end_x   = rect.right() - 1


        struts = [0, 0, top, bottom, 0, 0, 0, 0,
                  top_start_x, top_end_x, bottom_start_x, bottom_end_x]

        # osk.Struts expects physical X11 pixels. Scale only at this native
        # boundary; all public docking rectangles remain in GTK logical pixels.
        scale = config.window_scaling_factor or 1.0
        if scale != 1.0:
            struts = [int(round(val * scale)) for val in struts]

        self._apply_struts(xid, struts)

    def _apply_struts(self, xid, struts = None):
        if self._current_struts != struts:
            if struts is None:
                self._osk_struts.clear(xid)
            else:
                self._osk_struts.set(xid, struts)
            self._current_struts = struts

    def get_dock_size(self):
        co = self.get_orientation_config_object()
        return co.dock_width, co.dock_height

    def get_dock_expand(self):
        co = self.get_orientation_config_object()
        return co.dock_expand

    def get_dock_rect(self):
        area, geom = self.get_docking_monitor_rects()
        edge = config.window.docking_edge

        width, height = self.get_dock_size()
        rect = Rect(area.x, 0, area.w, height)
        if edge: # Bottom
            rect.y = area.y + area.h - height
        else:    # Top
            rect.y = area.y

        expand = self.get_dock_expand()
        if expand:
            rect.w = area.w
            rect.x = area.x
        else:
            rect.w = min(width, area.w)
            rect.x = rect.x + (area.w - rect.w) // 2
        return rect

    def get_docking_hideout_rect(self, reference_rect = None):
        """ Where the keyboard goes to hide when it slides off-screen. """
        area, geom = self.get_docking_monitor_rects()
        rect = self.get_dock_rect()
        hideout = rect

        mcx, mcy = geom.get_center()
        if reference_rect:
            cx, cy = reference_rect.get_center()
        else:
            cx, cy = rect.get_center()
        clearance = 10
        if cy > mcy:
            hideout.y = geom.bottom() + clearance  # below Bottom
        else:
            hideout.y = geom.top() - rect.h - clearance # above Top

        return hideout

    def _get_monitors(self):
        display = self._get_display()
        if display is None:
            return []
        model = display.get_monitors()
        return [model.get_item(i) for i in range(model.get_n_items())]

    def _get_primary_monitor_index(self):
        monitors = self._get_monitors()
        if not monitors:
            return 0
        display = self._get_display()
        primary = None
        try:
            primary = display.get_primary_monitor()
        except AttributeError:
            pass
        if primary is not None:
            for i, monitor in enumerate(monitors):
                if monitor == primary:
                    return i
        # GTK4 removed the public primary-monitor property. Prefer the X11
        # backend's primary output when available, then the historical
        # origin monitor, then the first output.
        for i, monitor in enumerate(monitors):
            geometry = monitor.get_geometry()
            if geometry.x == 0 and geometry.y == 0:
                return i
        return 0

    def _get_monitor_index_for_rect(self, rect):
        monitors = self._get_monitors()
        if not monitors:
            return 0
        best = 0
        best_area = -1
        for i, monitor in enumerate(monitors):
            g = monitor.get_geometry()
            intersection = rect.intersection(Rect(g.x, g.y, g.width, g.height))
            area = max(0, intersection.w) * max(0, intersection.h)
            if area > best_area:
                best, best_area = i, area
        return best

    def get_docking_monitor_rects(self):
        monitor = self.get_docking_monitor()
        area = self._monitor_workarea.get(monitor)
        if area is None:
            area = self.update_monitor_workarea(monitor)
        monitors = self._get_monitors()
        if not monitors:
            return area, area.copy()
        monitor = min(max(0, int(monitor)), len(monitors) - 1)
        g = monitors[monitor].get_geometry()
        return area, Rect(g.x, g.y, g.width, g.height)

    def get_docking_monitor(self, force_update=False):
        if self._current_docking_monitor is None or force_update:
            monitors = self._get_monitors()
            docking_monitor = config.window.docking_monitor
            monitor = int(docking_monitor)
            if monitor < 100 and (monitor < 0 or monitor >= len(monitors)):
                docking_monitor = DockingMonitor.PRIMARY

            if docking_monitor == DockingMonitor.ACTIVE:
                monitor = self._get_monitor_at_active_window(self)
            elif docking_monitor == DockingMonitor.PRIMARY:
                monitor = self._get_primary_monitor_index()
            if monitors:
                monitor = min(max(0, int(monitor)), len(monitors) - 1)
            else:
                monitor = 0
        else:
            monitor = self._current_docking_monitor
        return monitor

    def _get_monitor_at_active_window(self, unused_screen=None):
        display = self._get_display()
        if display is None:
            return self._get_primary_monitor_index()
        active_xid = None
        try:
            active_xid = self._osk_util.get_active_window()
        except AttributeError:
            pass
        if active_xid:
            try:
                geometry = self._osk_util.get_window_geometry(active_xid)
                return self._get_monitor_index_for_rect(Rect(*geometry))
            except (AttributeError, TypeError, ValueError, RuntimeError):
                pass
        if self._window_rect is not None:
            return self._get_monitor_index_for_rect(self._window_rect)
        return self._get_primary_monitor_index()

    def reset_monitor_workarea(self):
        self._monitor_workarea = {}

    def update_monitor_workarea(self, monitor):
        area = self.get_monitor_workarea(monitor)
        self._monitor_workarea[monitor] = area
        return area

    def get_monitor_workarea(self, monitor_index):
        monitors = self._get_monitors()
        if not monitors:
            return self.get_rootwin_rect()
        monitor_index = min(max(0, int(monitor_index)), len(monitors) - 1)
        monitor = monitors[monitor_index]
        # Gdk.Monitor.get_workarea() was removed in GTK4, but the X11
        # backend's monitor object still implements it and returns the
        # _NET_WORKAREA-adjusted rectangle in logical pixels. Fall back to
        # the full monitor geometry on compositors without workareas.
        get_workarea = getattr(monitor, "get_workarea", None)
        if get_workarea is not None:
            try:
                wa = get_workarea()
                return Rect(wa.x, wa.y, wa.width, wa.height)
            except (AttributeError, TypeError):
                pass
        g = monitor.get_geometry()
        return Rect(g.x, g.y, g.width, g.height)

    @staticmethod
    def get_rootwin_rect():
        try:
            return Rect(*osk.Util().get_root_geometry())
        except AttributeError:
            display = Gdk.Display.get_default()
            if display is None:
                return Rect()
            model = display.get_monitors()
            rects = []
            for i in range(model.get_n_items()):
                g = model.get_item(i).get_geometry()
                rects.append(Rect(g.x, g.y, g.width, g.height))
            if not rects:
                return Rect()
            return Rect.from_extents(min(r.left() for r in rects),
                                     min(r.top() for r in rects),
                                     max(r.right() for r in rects),
                                     max(r.bottom() for r in rects))

    def assure_on_current_desktop(self):
        if self._moved_desktop_switch_count != self._desktop_switch_count:
            surface = self._get_x11_surface()
            if surface is not None:
                surface.move_to_current_desktop()
                self._moved_desktop_switch_count = self._desktop_switch_count

    def raise_to_top(self):
        if self.is_visible():
            if not self._set_native_hint("raise_window"):
                self.present()


class KbdPlugWindow(KbdWindowBase, WindowRectTracker, Gtk.Window):
    """GTK4 XEmbed client adapter.

    GTK4 removed Gtk.Plug, but an X11 toplevel still has a real XID. This
    class creates that native surface and exposes it through get_id(). The
    XEmbed socket/embedder helper must XReparentWindow the returned XID and
    implement _XEMBED messages/focus forwarding. Keeping that protocol in the
    native helper avoids importing GTK3 and keeps this window a normal GTK4
    widget until it is embedded.
    """
    def __init__(self, keyboard_widget, icp=None):
        Gtk.Window.__init__(self)
        WindowRectTracker.__init__(self)
        KbdWindowBase.__init__(self, keyboard_widget, icp)
        self.set_decorated(False)
        self.set_resizable(False)
        self.realize()
        if self._get_native_xid() is None:
            raise RuntimeError(
                "XEmbed mode requires an X11 GdkSurface in GTK4; "
                "the current display has no native X11 window")
        # Gtk.Plug used to set _XEMBED_INFO implicitly; without it hosts
        # (arctica-greeter, gnome-screensaver) don't treat the window as an
        # XEmbed client. The XEMBED message/focus half is handled by the
        # embedder helper.
        try:
            from Onboard.XEmbed import set_xembed_info
            set_xembed_info(self.get_id(), True)
        except Exception as e:
            _logger.warning("Could not set _XEMBED_INFO: %s", e)
        self.present()

    def _on_configure_event(self, widget=None, event=None):
        KbdWindowBase._on_configure_event(self, widget, event)

    def get_id(self):
        xid = self._get_native_xid()
        if xid is None:
            raise RuntimeError("XEmbed window is not realized on X11")
        return int(xid)

    def get_native_xid(self):
        return self.get_id()

    def get_xembed_socket_xid(self):
        """Integration point for the external XEmbed socket helper.

        Return the socket XID when supplied by the native embedder. None
        means that the caller must still complete XReparentWindow/_XEMBED
        setup; it is deliberately not confused with this window's own XID.
        """
        return getattr(self, "_xembed_socket_xid", None)

    def set_xembed_socket_xid(self, socket_xid):
        self._xembed_socket_xid = int(socket_xid) if socket_xid else None

    def toggle_visible(self):
        self.set_visible(not self.get_visible())

    def is_visible(self):
        # XEmbed visibility is controlled by the embedder after reparenting.
        return bool(self.get_mapped() and self.get_visible())


class WMQuirksDefault:
    """ Miscellaneous window managers, no special quirks """
    wms = ()

    @staticmethod
    def set_visible(window, visible):
        if window.is_iconified():
            if visible and \
               not config.xid_mode:
                window.deiconify()
                window.present()
        else:
            Gtk.Window.set_visible(window, visible)

    @staticmethod
    def update_taskbar_hint(window):
        window._set_native_hint("set_skip_taskbar", True)

    @staticmethod
    def get_window_type_hint(window):
        if config.is_docking_enabled():
            return "dock"
        else:
            return "normal"

    @staticmethod
    def can_set_override_redirect(window):
        # struts fail for override redirect windows in metacity and mutter
        return not config.is_docking_enabled()

    @staticmethod
    def must_fix_configure_event():
        """ does configure-event need fixing? """
        return False

class WMQuirksCompiz(WMQuirksDefault):
    """ Unity with Compiz """
    wms = ("compiz")

    @staticmethod
    def get_window_type_hint(window):
        if config.is_docking_enabled():
            # repel unity MT touch handles with DOCK, but we have OR enabled now
            return "normal"
        else:
            if config.is_force_to_top():
                # NORMAL keeps Onboard on top of fullscreen firefox (LP: 1035578)
                return "normal"
            else:
                if config.window.window_decoration:
                    # Keep showing the minimize button
                    return "normal"
                else:
                    # don't get resized by compiz's grid plugin (LP: 893644)
                    return "utility"

    @staticmethod
    def can_set_override_redirect(window):
        # Can't type into unity dash with keys below dash without
        # override redirect. -> turn it on even when docking. Apparently
        # Compiz can handle struts with OR windows.
        return True

    @staticmethod
    def must_fix_configure_event():
        return config.is_force_to_top() and \
            not config.xid_mode # in Trusty


class WMQuirksMutter(WMQuirksDefault):
    """ Gnome-shell """

    wms = ("mutter", "GNOME Shell".lower())

    @staticmethod
    def set_visible(window, visible):
        if window.is_iconified() and visible:
            # When minimized, Mutter doesn't react when asked to
            # remove WM_STATE_HIDDEN. Once the window was minimized
            # by title bar button it cannot be unhidden by auto-show.
            # The only workaround I found is re-mapping it (Precise).
            window.unmap()
            window.map()

        WMQuirksDefault.set_visible(window, visible)


class WMQuirksMetacity(WMQuirksDefault):
    """ Unity-2d, Gnome Classic """

    wms = ("metacity")

    @staticmethod
    def set_visible(window, visible):
        # Metacity is good at iconifying. Take advantage of that
        # and get onboard minimized to the task list when possible.
        if not config.xid_mode and \
           not config.is_force_to_top() and \
           not config.has_unhide_option():
            if visible:
                window.deiconify()
                window.present()
            else:
                window.iconify()
        else:
            WMQuirksDefault.set_visible(window, visible)

    @staticmethod
    def update_taskbar_hint(window):
        window._set_native_hint("set_skip_taskbar",
                                config.xid_mode or
                                config.is_force_to_top() or
                                config.has_unhide_option())

