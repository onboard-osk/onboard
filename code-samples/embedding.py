#!/usr/bin/python3
# -*- coding: utf-8 -*-

# Copyright © 2013 marmuta <marmvta@gmail.com>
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

import sys
import subprocess

from Onboard.Version import require_gi_versions
require_gi_versions()
from gi.repository import GLib, Gtk

from Onboard.XEmbed import XEmbedSocket


class KeyboardDialog(Gtk.Dialog):
    """ Form with embedded keyboard. """

    def __init__(self):
        super(KeyboardDialog, self).__init__()

        self._value = ""
        self._response = Gtk.ResponseType.NONE
        self._socket = None

        self.add_button("_Cancel", Gtk.ResponseType.CANCEL)
        self.add_button("_OK", Gtk.ResponseType.OK)
        self.set_default_response(Gtk.ResponseType.OK)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        entry_box = Gtk.Box()
        self._entry = Gtk.Entry()
        self._entry.set_activates_default(True)
        entry_box.append(self._entry)

        button = Gtk.Button(label="Enter")
        button.connect("clicked", self._on_done_clicked)
        entry_box.append(button)
        box.append(entry_box)

        socket_widget = Gtk.Box()
        socket_widget.set_size_request(800, 200)
        box.append(socket_widget)
        self.get_content_area().append(box)

        self.connect("response", self._on_response)
        self.present()
        self._socket = XEmbedSocket(socket_widget, 800, 200)
        xid = self._start_onboard()
        if xid:
            self._socket.add_id(xid)

    def run(self):
        loop = GLib.MainLoop()
        self.connect("response", lambda _dialog, _response: loop.quit())
        self.present()
        loop.run()
        self.destroy()
        return self._response

    def get_value(self):
        return self._value

    def _on_response(self, widget, response):
        self._response = response
        if response == Gtk.ResponseType.OK:
            self._value = self._entry.get_text()
        if self._socket:
            self._socket.destroy()
            self._socket = None
        if self._onboard:
            self._onboard.terminate()

    def _on_done_clicked(self, widget):
        self._value = self._entry.get_text()
        self.response(Gtk.ResponseType.OK)

    def _start_onboard(self):
        """ Start Onboard and return the xid of the keyboard plug. """

        self._onboard = None
        xid = 0
        args = ["onboard", "--xid",
                "-l", "Compact"]
        try:
            self._onboard = subprocess.Popen(args,
                                             stdin=subprocess.PIPE,
                                             stdout=subprocess.PIPE,
                                             close_fds=True)
            line = self._onboard.stdout.readline()
            xid = int(line)
        except OSError as e:
            print("Failed to execute '{}', {}".format(" ".join(args), e),
                  file=sys.stderr)

        return xid


dialog = KeyboardDialog()
if dialog.run() == Gtk.ResponseType.OK:
    print("KeyboardDialog returned", repr(dialog.get_value()))


