# -*- coding: utf-8 -*-

# Copyright © 2026 Onboard contributors
#
# This file is part of Onboard.
#
# Onboard is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 3 of the License, or
# (at your option) any later version.

""" Minimal X11 XEmbed support for native GTK4 surfaces. """

import ctypes
from ctypes import POINTER, Structure, Union, c_char, c_char_p
from ctypes import c_int, c_long, c_short, c_uint, c_ulong, c_void_p

from gi.repository import GLib


XEMBED_EMBEDDED_NOTIFY = 0
XEMBED_WINDOW_ACTIVATE = 1
XEMBED_VERSION = 0


class _XClientMessageData(Union):
    _fields_ = [("b", c_char * 20),
                ("s", c_short * 10),
                ("l", c_long * 5)]


class _XClientMessageEvent(Structure):
    _fields_ = [("type", c_int),
                ("serial", c_ulong),
                ("send_event", c_int),
                ("display", c_void_p),
                ("window", c_ulong),
                ("message_type", c_ulong),
                ("format", c_int),
                ("data", _XClientMessageData)]


class _XEvent(Union):
    _fields_ = [("type", c_int),
                ("xclient", _XClientMessageEvent),
                ("pad", c_long * 24)]


class _Xlib:
    def __init__(self):
        self.lib = ctypes.CDLL("libX11.so.6")
        self._declare_functions()

    def _declare_functions(self):
        display = c_void_p
        window = c_ulong
        self.lib.XOpenDisplay.argtypes = [c_char_p]
        self.lib.XOpenDisplay.restype = display
        self.lib.XCloseDisplay.argtypes = [display]
        self.lib.XDefaultRootWindow.argtypes = [display]
        self.lib.XDefaultRootWindow.restype = window
        self.lib.XCreateSimpleWindow.argtypes = [
            display, window, c_int, c_int, c_uint, c_uint, c_uint,
            c_ulong, c_ulong]
        self.lib.XCreateSimpleWindow.restype = window
        self.lib.XDestroyWindow.argtypes = [display, window]
        self.lib.XReparentWindow.argtypes = [
            display, window, window, c_int, c_int]
        self.lib.XMapWindow.argtypes = [display, window]
        self.lib.XMoveResizeWindow.argtypes = [
            display, window, c_int, c_int, c_uint, c_uint]
        self.lib.XResizeWindow.argtypes = [
            display, window, c_uint, c_uint]
        self.lib.XInternAtom.argtypes = [display, c_char_p, c_int]
        self.lib.XInternAtom.restype = c_ulong
        self.lib.XSendEvent.argtypes = [
            display, window, c_int, c_long, POINTER(_XEvent)]
        self.lib.XFlush.argtypes = [display]


class XEmbedSocket:
    """
    An XEmbed socket placed over a GTK4 widget's native toplevel surface.

    The socket is an X11 child window. GTK4 does not manage it, which keeps
    the implementation independent of the removed Gtk.Socket/Gtk.Plug API.
    """

    def __init__(self, widget, width=1, height=1, on_embedded=None):
        self.widget = widget
        self.client_xid = None
        self.on_embedded = on_embedded
        self._xlib = _Xlib()
        self._display = None
        self.xid = None
        self._timer = 0

        native = widget.get_native()
        if native is None or native.get_surface() is None:
            raise RuntimeError("XEmbed requires a realized GTK4 window")
        if not hasattr(native.get_surface(), "get_xid"):
            raise RuntimeError("XEmbed is only available with the X11 backend")

        self.native = native
        display_name = native.get_display().get_name().encode("UTF-8")
        self._display = self._xlib.lib.XOpenDisplay(display_name)
        if not self._display:
            raise RuntimeError("Failed to open the X11 display for XEmbed")
        parent_xid = native.get_surface().get_xid()
        x, y, width, height = self._get_widget_geometry()
        self.xid = self._xlib.lib.XCreateSimpleWindow(
            self._display, parent_xid, x, y, width, height, 0, 0, 0)
        if not self.xid:
            raise RuntimeError("Failed to create the XEmbed socket window")

        self._xlib.lib.XMapWindow(self._display, self.xid)
        self._xlib.lib.XFlush(self._display)
        self._timer = GLib.timeout_add(100, self._sync_geometry)

    def get_id(self):
        return self.xid

    def _get_widget_geometry(self):
        native = self.widget.get_native()
        if native is None:
            return 0, 0, 1, 1

        width = max(1, self.widget.get_allocated_width())
        height = max(1, self.widget.get_allocated_height())
        if self.widget == native:
            return 0, 0, width, height

        result = self.widget.compute_bounds(native)
        if isinstance(result, tuple):
            success, bounds = result
            if not success:
                return 0, 0, width, height
        else:
            bounds = result
        return (int(bounds.origin.x), int(bounds.origin.y), width, height)

    def _sync_geometry(self):
        if not self.xid or self.widget.get_native() is None:
            self._timer = 0
            return False

        x, y, width, height = self._get_widget_geometry()
        self._xlib.lib.XMoveResizeWindow(
            self._display, self.xid, x, y, width, height)
        if self.client_xid:
            self._xlib.lib.XResizeWindow(
                self._display, self.client_xid, width, height)
        self._xlib.lib.XFlush(self._display)
        return True

    def _send_message(self, client_xid, message, detail=0):
        event = _XEvent()
        event.xclient.type = 33  # ClientMessage
        event.xclient.display = self._display
        event.xclient.window = client_xid
        event.xclient.message_type = self._xembed_atom
        event.xclient.format = 32
        event.xclient.data.l[0] = 0  # CurrentTime
        event.xclient.data.l[1] = message
        event.xclient.data.l[2] = detail
        event.xclient.data.l[3] = XEMBED_VERSION
        event.xclient.send_event = True
        self._xlib.lib.XSendEvent(
            self._display, client_xid, False, 0, ctypes.byref(event))

    def add_id(self, client_xid):
        """ Embed a native X11 client window, including GTK4 surfaces. """
        if not self.xid:
            raise RuntimeError("The XEmbed socket has been destroyed")
        client_xid = int(client_xid)
        if not client_xid:
            raise ValueError("Invalid XEmbed client window ID")

        self.client_xid = client_xid
        self._xembed_atom = self._xlib.lib.XInternAtom(
            self._display, b"_XEMBED", False)
        _x, _y, width, height = self._get_widget_geometry()
        self._xlib.lib.XReparentWindow(
            self._display, client_xid, self.xid, 0, 0)
        self._xlib.lib.XResizeWindow(
            self._display, client_xid, width, height)
        self._send_message(client_xid, XEMBED_EMBEDDED_NOTIFY, self.xid)
        self._send_message(client_xid, XEMBED_WINDOW_ACTIVATE)
        self._xlib.lib.XMapWindow(self._display, client_xid)
        self._xlib.lib.XFlush(self._display)

        if self.on_embedded:
            self.on_embedded(self)

    def destroy(self):
        if self._timer:
            GLib.source_remove(self._timer)
            self._timer = 0
        if self.xid and self.client_xid:
            root = self._xlib.lib.XDefaultRootWindow(self._display)
            self._xlib.lib.XReparentWindow(
                self._display, self.client_xid, root, 0, 0)
        if self.xid:
            self._xlib.lib.XDestroyWindow(self._display, self.xid)
            self._xlib.lib.XFlush(self._display)
            self.xid = None
        self.client_xid = None
        if self._display:
            self._xlib.lib.XCloseDisplay(self._display)
            self._display = None
