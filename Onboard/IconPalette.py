# -*- coding: utf-8 -*-

# Copyright © 2008-2009 Francesco Fumanti <francesco.fumanti@gmx.net>
# Copyright © 2009 Chris Jones <tortoise@tortuga>
# Copyright © 2011 Gerd Kohlberger <lowfi@chello.at>
# Copyright © 2011-2016 marmuta <marmvta@gmail.com>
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

from Onboard.Version import require_gi_versions
require_gi_versions()
from gi.repository import GObject, Gdk, GLib, Gtk

import cairo

from Onboard.utils       import Rect, roundrect_arc, Fade
from Onboard.Timer       import CallOnce, Timer
from Onboard.WindowUtils import (WindowManipulator, WindowRectPersist,
                                 Orientation, set_unity_property,
                                 get_native_xid, DwellProgress)
from Onboard.TouchInput  import InputSequence, GtkInputEvent
from Onboard.KeyGtk      import RectKey
from Onboard.Indicator   import ContextMenu
from Onboard            import WaylandUtils
import Onboard.osk as osk

import logging
_logger = logging.getLogger("IconPalette")

from Onboard.Config import Config
config = Config()


class IconPalette(WindowRectPersist, WindowManipulator, Gtk.Window):
    """
    Class that creates a movable and resizable floating window without
    decorations. The window shows the icon of onboard scaled to fit to the
    window and a resize grip that honors the desktop theme in use.

    Onboard offers an option to the user to make the window appear
    whenever the user hides the onscreen keyboard. The user can then
    click on the window to hide it and make the onscreen keyboard
    reappear.
    """

    __gsignals__ = {
        str('activated') : (GObject.SignalFlags.RUN_LAST,
                            GObject.TYPE_NONE, ())
    }

    """ Minimum size of the IconPalette """
    MINIMUM_SIZE = 20

    OPACITY = 0.75

    _layout_view = None

    def __init__(self, keyboard):
        self._visible = False
        self._force_to_top = False
        self._last_pos = None

        self._dwell_progress = DwellProgress()
        self._dwell_begin_timer = None
        self._dwell_timer = None
        self._no_more_dwelling = False

        self._menu = ContextMenu(keyboard)

        Gtk.Window.__init__(
            self, decorated=False, focusable=False,
            width_request=self.MINIMUM_SIZE,
            height_request=self.MINIMUM_SIZE)
        self._osk_util = osk.Util()
        self._wm_present_cache = None

        WindowRectPersist.__init__(self)
        WindowManipulator.__init__(self)

        # Keep the palette as a regular draggable toplevel on Wayland.
        self._is_layer_shell = False

        self.drawing_area = Gtk.DrawingArea()
        self.set_child(self.drawing_area)
        self.drawing_area.set_draw_func(self._on_draw)
        self.drawing_area.connect("resize", self._on_resize)

        # GTK4 chooses the window visual. A transparent CSS background lets
        # the Cairo draw function provide the palette's translucent surface.
        display = self.get_display()
        if display and display.is_rgba():
            css_class = "onboard-icon-palette-transparent"
            self.add_css_class(css_class)
            self.drawing_area.add_css_class(css_class)
            provider = Gtk.CssProvider()
            provider.load_from_data(
                b".onboard-icon-palette-transparent { "
                b"background-color: transparent; background-image: none; "
                b"box-shadow: none; }")
            Gtk.StyleContext.add_provider_for_display(
                display, provider,
                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
            self._transparency_css_provider = provider

        # GTK4 input controllers replace the removed event masks and signals.
        self._pointer_device = None
        self._pointer_button = Gdk.BUTTON_PRIMARY
        self._pointer_start_point = None
        self._pointer_start_time = 0
        self._native_drag_started = False

        click = Gtk.GestureClick()
        click.set_button(0)
        click.set_propagation_phase(Gtk.PropagationPhase.TARGET)
        click.connect("pressed", self._on_click_pressed)
        click.connect("released", self._on_click_released)
        click.connect("cancel", self._on_click_cancel)
        self.drawing_area.add_controller(click)

        motion = Gtk.EventControllerMotion()
        motion.set_propagation_phase(Gtk.PropagationPhase.TARGET)
        motion.connect("motion", self._on_pointer_motion)
        motion.connect("enter", self._on_mouse_enter)
        motion.connect("leave", self._on_mouse_leave)
        self.drawing_area.add_controller(motion)

        self.connect("realize", self._on_realize_event)
        self.connect("map", self._on_map_event)

        # default coordinates of the iconpalette on the screen
        self.set_min_window_size(self.MINIMUM_SIZE, self.MINIMUM_SIZE)
        # no flashing on left screen edge in unity
        # self.set_default_size(1, 1)
        self.restore_window_rect()

        # Realize the window. Test changes to this in all supported
        # environments. It's all too easy to have the icp not show up reliably.
        self.update_window_options()
        self.hide()

        once = CallOnce(100).enqueue  # call at most once per 100ms
        config.icp.position_notify_add(
            lambda x: once(self._on_config_rect_changed))
        config.icp.size_notify_add(
            lambda x: once(self._on_config_rect_changed))
        config.icp.window_handles_notify_add(
            lambda x: self.update_window_handles())

        self.update_sticky_state()
        self.update_window_handles()

    def cleanup(self):
        WindowRectPersist.cleanup(self)

    def set_layout_view(self, view):
        self._layout_view = view
        self.queue_draw()

    def get_color_scheme(self):
        if self._layout_view:
            return self._layout_view.get_color_scheme()
        return None

    def get_menu(self):
        return self._menu

    def _on_resize(self, drawing_area, width, height):
        self._refresh_window_rect()

    def _refresh_window_rect(self):
        if WaylandUtils.is_wayland():
            # GTK4 Wayland does not expose the toplevel origin, but the drawing
            # area's allocated size is available for resize persistence.
            rect = self.get_rect()
            if rect is not None:
                rect.w = self.get_allocated_width()
                rect.h = self.get_allocated_height()
                return
        self.update_window_rect()

    def on_drag_initiated(self):
        self.stop_save_position_timer()
        self._stop_dwelling()

    def on_drag_done(self):
        self._refresh_window_rect()
        self.start_save_position_timer()
        self._no_more_dwelling = True

    def _on_realize_event(self, user_data):
        """Apply native hints after GTK4 creates the surface."""
        set_unity_property(self)
        if config.is_force_to_top() and not self._is_layer_shell:
            # Override-redirect is X11-only and unnecessary when layer-shell
            # already pins us to Layer.TOP.
            self.set_override_redirect(True)

        self._set_native_hint("set_above", True)
        self._set_native_hint("set_sticky", config.get_sticky_state())
        self._set_native_hint("set_skip_taskbar", True)
        self._set_native_hint("set_accept_focus", False)
        self._set_native_hint("set_window_type_hint",
                              self._get_window_type_hint())
        self.restore_window_rect(True)

    def _on_map_event(self, user_data):
        # GTK4 rewrites WM_HINTS while mapping; re-apply the input hint
        # so the palette never takes keyboard focus.
        if WaylandUtils.is_wayland():
            return
        self._set_native_hint("set_accept_focus", False)
        self._set_native_hint("set_above", True)

    def _set_native_hint(self, method, *args):
        """Apply an X11-only window hint through Onboard's native helper."""
        if WaylandUtils.is_wayland():
            return False
        xid = get_native_xid(self)
        function = getattr(self._osk_util, method, None) if xid else None
        if function is None:
            return False
        try:
            function(xid, *args)
            return True
        except (RuntimeError, TypeError, ValueError) as error:
            _logger.debug("failed to apply X11 hint %s: %s", method, error)
            return False

    def _get_window_type_hint(self):
        return "normal" if config.is_force_to_top() else "utility"

    def update_window_options(self, startup=False):
        if not config.xid_mode:   # not when embedding

            # (re-)create the gdk window?
            force_to_top = config.is_force_to_top()

            if self._force_to_top != force_to_top:
                self._force_to_top = force_to_top

                visible = self._visible  # visible before?

                if self.get_realized():  # not starting up?
                    self.hide()
                    self.unrealize()

                self.realize()

                if visible:
                    self.show()

    def update_sticky_state(self):
        if not config.xid_mode:
            self._set_native_hint("set_sticky", config.get_sticky_state())

    def update_window_handles(self):
        """ Tell WindowManipulator about the active resize/move handles """
        self.set_drag_handles(config.icp.window_handles)

    def get_drag_threshold(self):
        """ Overload for WindowManipulator """
        return config.get_drag_threshold()

    def _new_input_event(self, controller, event_type, point, button=0):
        return GtkInputEvent(self, controller,
                             controller.get_current_event(), event_type,
                             point, button)

    def _on_click_pressed(self, gesture, n_press, x, y):
        button = gesture.get_current_button()
        event = self._new_input_event(
            gesture, Gdk.EventType.BUTTON_PRESS, (x, y), button)

        if event.event and event.event.triggers_context_menu():
            self._menu.popup(event.button, event.get_time(), parent=self)
            return

        if button == Gdk.BUTTON_PRIMARY:
            self._pointer_device = event.get_source_device()
            self._pointer_button = button
            self._pointer_start_point = (x, y)
            self._pointer_start_time = event.get_time()
            self._native_drag_started = False

            self.enable_drag_protection(True)
            sequence = InputSequence()
            sequence.init_from_button_event(event)
            self.handle_press(sequence, move_on_background=True)
            if self.is_moving():
                self.reset_drag_protection()  # force threshold

    def _on_click_released(self, gesture, n_press, x, y):
        button = gesture.get_current_button()
        event = self._new_input_event(
            gesture, Gdk.EventType.BUTTON_RELEASE, (x, y), button)

        if event.button == Gdk.BUTTON_PRIMARY and not self.is_drag_active():
            self.emit("activated")

        self.stop_drag()
        self.set_drag_cursor_at((x, y))
        self._clear_pointer_drag()

    def _on_click_cancel(self, gesture, sequence):
        self.stop_drag()
        self.set_cursor(None)
        self._clear_pointer_drag()

    def _clear_pointer_drag(self):
        self._pointer_device = None
        self._pointer_start_point = None
        self._pointer_start_time = 0
        self._native_drag_started = False

    def _on_pointer_motion(self, controller, x, y):
        event = self._new_input_event(
            controller, Gdk.EventType.MOTION_NOTIFY, (x, y))
        sequence = InputSequence()
        sequence.init_from_motion_event(event)
        self.handle_motion(sequence, fallback=False)
        self.set_drag_cursor_at((x, y))

        # start dwelling if nothing else is going on
        point = (x, y)
        hit = self.hit_test_move_resize(point)
        if hit is None:
            if not self.is_drag_initiated() and \
               not self._is_dwelling() and \
               not self._no_more_dwelling and \
               not config.is_hover_click_active() and \
               not config.lockdown.disable_dwell_activation:
                self._start_dwelling()
        else:
            self._stop_dwelling()  # allow resizing in peace

    def _handle_motion_system(self, dx, dy, snap_to_cursor, sequence):
        """Start compositor-managed GTK4 move and resize operations."""
        if self._native_drag_started:
            return

        # Override-redirect X11 windows have no window manager to handle an
        # interactive operation, so retain the native X11 geometry fallback.
        if self._override_redirect and not WaylandUtils.is_wayland():
            WindowManipulator._handle_motion_fallback(self, dx, dy)
            return

        # Without a window manager (bare X11/Xvfb) _NET_WM_MOVERESIZE is sent
        # to the root window and nothing handles it; fall back to applying
        # the geometry directly.
        if not WaylandUtils.is_wayland() and not self._wm_present():
            WindowManipulator._handle_motion_fallback(self, dx, dy)
            return

        surface = self.get_surface()
        if not surface or not self._pointer_device or \
           self._pointer_start_point is None:
            WindowManipulator._handle_motion_fallback(self, dx, dy)
            return

        x, y = self._pointer_start_point
        try:
            if self.is_moving():
                surface.begin_move(self._pointer_device, self._pointer_button,
                                   x, y, self._pointer_start_time)
            elif self.is_resizing():
                surface.begin_resize(self._drag_handle, self._pointer_device,
                                     self._pointer_button, x, y,
                                     self._pointer_start_time)
            else:
                return
        except (AttributeError, TypeError, ValueError):
            WindowManipulator._handle_motion_fallback(self, dx, dy)
            return

        self._native_drag_started = True

    def _wm_present(self):
        """True if an X11 window manager is running (cached)."""
        if self._wm_present_cache is None:
            try:
                self._wm_present_cache = bool(
                    self._osk_util.get_current_wm_name())
            except Exception:
                # Assume a WM is present; system drag is the normal path.
                self._wm_present_cache = True
        return self._wm_present_cache

    def _on_mouse_enter(self, controller, x, y):
        pass

    def _on_mouse_leave(self, controller):
        self._stop_dwelling()
        self._no_more_dwelling = False

    def _on_draw(self, widget, cr, width, height):
        """
        Draw the onboard icon.
        """
        rect = Rect(0.0, 0.0, float(width), float(height))
        color_scheme = self.get_color_scheme()

        # clear background
        cr.save()
        cr.set_operator(cairo.OPERATOR_CLEAR)
        cr.paint()
        cr.restore()

        display = self.get_display()
        composited = bool(display and display.is_composited())
        if composited:
            cr.push_group()

        # draw background color
        background_rgba = list(color_scheme.get_icon_rgba("background"))

        if composited:
            background_rgba[3] *= 0.75
            cr.set_source_rgba(*background_rgba)

            corner_radius = min(rect.w, rect.h) * 0.1

            roundrect_arc(cr, rect, corner_radius)
            cr.fill()

            # decoration frame
            line_rect = rect.deflate(2)
            cr.set_line_width(2)
            roundrect_arc(cr, line_rect, corner_radius)
            cr.stroke()
        else:
            cr.set_source_rgba(*background_rgba)
            cr.paint()

        # draw themed icon
        self._draw_themed_icon(cr, rect, color_scheme)

        # draw dwell progress
        rgba = [0.8, 0.0, 0.0, 0.5]
        bg_rgba = [0.1, 0.1, 0.1, 0.5]
        if color_scheme:
            # take dwell color from the first icon "key"
            key  = RectKey("icon0")
            rgba = color_scheme.get_key_rgba(key, "dwell-progress")
            rgba[3] = min(0.75, rgba[3])  # more transparency

            key  = RectKey("icon1")
            bg_rgba = color_scheme.get_key_rgba(key, "fill")
            bg_rgba[3] = min(0.75, rgba[3])  # more transparency

        dwell_rect = rect.grow(0.5)
        self._dwell_progress.draw(cr, dwell_rect, rgba, bg_rgba)

        if composited:
            cr.pop_group_to_source()
            cr.paint_with_alpha(self.OPACITY)

    def _draw_themed_icon(self, cr, icon_rect, color_scheme):
        """ draw themed icon """
        keys = [RectKey("icon" + str(i)) for i in range(4)]

        # Default colors for the case when none of the icon keys
        # are defined in the color scheme.
        # background_rgba =  [1.0, 1.0, 1.0, 1.0]
        fill_rgbas      = [[0.9, 0.7, 0.0, 0.75],
                           [1.0, 1.0, 1.0, 1.0],
                           [1.0, 1.0, 1.0, 1.0],
                           [0.0, 0.54, 1.0, 1.0]]
        stroke_rgba     = [0.0, 0.0, 0.0, 1.0]
        label_rgba      = [0.0, 0.0, 0.0, 1.0]

        themed = False
        if color_scheme:
            if any(color_scheme.is_key_in_scheme(key) for key in keys):
                themed = True

        # four rounded rectangles
        rects = Rect(0.0, 0.0, 100.0, 100.0).deflate(5) \
                                            .subdivide(2, 2, 6)
        cr.save()
        cr.scale(icon_rect.w / 100., icon_rect.h / 100.0)
        cr.translate(icon_rect.x, icon_rect.y)
        cr.select_font_face("sans-serif")
        cr.set_line_width(2)

        for i, key in enumerate(keys):
            rect = rects[i]

            if themed:
                fill_rgba   = color_scheme.get_key_rgba(key, "fill")
                stroke_rgba = color_scheme.get_key_rgba(key, "stroke")
                label_rgba  = color_scheme.get_key_rgba(key, "label")
            else:
                fill_rgba   = fill_rgbas[i]

            roundrect_arc(cr, rect, 5)
            cr.set_source_rgba(*fill_rgba)
            cr.fill_preserve()

            cr.set_source_rgba(*stroke_rgba)
            cr.stroke()

            if i == 0 or i == 3:
                if i == 0:
                    letter = "O"
                else:
                    letter = "B"

                cr.set_font_size(25)
                (x_bearing, y_bearing, _width, _height,
                 x_advance, y_advance) = cr.text_extents(letter)
                r = rect.align_rect(Rect(0, 0, _width, _height),
                                    0.3, 0.33)
                cr.move_to(r.x - x_bearing, r.y - y_bearing)
                cr.set_source_rgba(*label_rgba)
                cr.show_text(letter)
                cr.new_path()

        cr.restore()

    def show(self):
        """Show the window while preserving Onboard's visibility state."""
        Gtk.Window.set_visible(self, True)
        self._visible = True

    def hide(self):
        """Hide the window while preserving Onboard's visibility state."""
        Gtk.Window.set_visible(self, False)
        self._visible = False

    def _on_config_rect_changed(self):
        """ Gsettings position or size changed """
        orientation = self.get_screen_orientation()
        rect = self.read_window_rect(orientation)
        if self.get_rect() != rect:
            self.restore_window_rect()

    def read_window_rect(self, orientation):
        """
        Read orientation dependent rect.
        Overload for WindowRectPersist.
        """
        if orientation == Orientation.LANDSCAPE:
            co = config.icp.landscape
        else:
            co = config.icp.portrait
        rect = Rect(co.x,
                    co.y,
                    max(co.width, 10),
                    max(co.height, 10))
        return rect

    def write_window_rect(self, orientation, rect):
        """
        Write orientation dependent rect.
        Overload for WindowRectPersist.
        """
        # There are separate rects for normal and rotated screen (tablets).
        if orientation == Orientation.LANDSCAPE:
            co = config.icp.landscape
        else:
            co = config.icp.portrait

        co.delay()
        co.x, co.y, co.width, co.height = rect
        co.apply()

    def _is_dwelling(self):
        return (bool(self._dwell_begin_timer) and
                (self._dwell_begin_timer.is_running() or
                self._dwell_progress.is_dwelling()))

    def _start_dwelling(self):
        self._stop_dwelling()
        self._dwell_begin_timer = Timer(1.5, self._on_dwell_begin_timer)
        self._no_more_dwelling = True

    def _stop_dwelling(self):
        if self._dwell_begin_timer:
            self._dwell_begin_timer.stop()
            if self._dwell_timer:
                self._dwell_timer.stop()
                self._dwell_progress.stop_dwelling()
                self.queue_draw()

    def _on_dwell_begin_timer(self):
        self._dwell_progress.start_dwelling()
        self._dwell_timer = Timer(0.025, self._on_dwell_timer)
        return False

    def _on_dwell_timer(self):
        self._dwell_progress.opacity, done = \
            Fade.sin_fade(self._dwell_progress.dwell_start_time, 0.3, 0, 1.0)
        self.queue_draw()
        if self._dwell_progress.is_done():
            if not self.is_drag_active():
                self.emit("activated")
                self.stop_drag()
            return False
        return True


def icp_activated(widget):
    widget._main_loop.quit()


def icp_close_requested(widget):
    widget._main_loop.quit()
    return False


if __name__ == "__main__":
    icp = IconPalette(None)
    icp._main_loop = GLib.MainLoop()
    icp.connect("activated", icp_activated)
    icp.connect("close-request", icp_close_requested)
    icp.show()
    icp._main_loop.run()


