#!/usr/bin/python3
# -*- coding: utf-8 -*-

# Copyright © 2014-2015 marmuta <marmvta@gmail.com>
# Copyright © 2026 Onboard contributors
#
# This file is part of Onboard.
#
# Onboard is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 3 of the License, or
# (at your option) any later version.

import optparse

from Onboard.Version import require_gi_versions
require_gi_versions()
from gi.repository import GLib, Gtk

from Onboard.WindowUtils import move_window
from Onboard.XEmbed import XEmbedSocket


parser = optparse.OptionParser(
    usage="Usage: %prog [options] [model1 model2 ...]")
parser.add_option(
    "-v", "--verbose",
    action="store_true", dest="verbose", default=False,
    help="Print a few status messages")
parser.add_option("-x", type="int", dest="x", help="Window x position")
parser.add_option("-y", type="int", dest="y", help="Window y position")
parser.add_option(
    "-s", "--size", dest="size", default="800x200",
    help="Window size, widthxheight")
parser.add_option(
    "-t", "--title", dest="title",
    help="Window title")
options, args = parser.parse_args()

verbose = options.verbose
size = [int(val) for val in options.size.split("x")]
loop = GLib.MainLoop()

window = Gtk.Window()
window.set_default_size(*size)
if options.title:
    window.set_title(options.title)
window.connect("close-request", lambda _window: loop.quit())
window.present()

if options.x is not None and options.y is not None:
    move_window(window, options.x, options.y)


def plugged_event(widget):
    if verbose:
        print("XEmbed client inserted into", widget.get_id())


socket = XEmbedSocket(window, *size, on_embedded=plugged_event)
if verbose:
    print("Socket ID=", socket.get_id())

if args:
    socket.add_id(int(args[0]))

loop.run()
socket.destroy()
window.destroy()
