# -*- coding: utf-8 -*-

# Copyright © 2009 Chris Jones <tortoise@tortuga>
# Copyright © 2011-2012, 2014, 2016 marmuta <marmvta@gmail.com>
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
from gi.repository import Gio, GObject, Gtk

from Onboard.WindowUtils import show_error_dialog

### Config Singleton ###
from Onboard.Config import Config
config = Config()
########################

### Logging ###
import logging
_logger = logging.getLogger("SnippetView")
###############

DEFAULT_SNIPPET_LABEL = _("<Enter label>")
DEFAULT_SNIPPET_TEXT  = _("<Enter text>")


class SnippetRow(GObject.Object):
    number = GObject.Property(type=int, default=0)
    label = GObject.Property(type=str, default="")
    text = GObject.Property(type=str, default="")

    def __init__(self, number, label, text):
        GObject.Object.__init__(self)
        self.number = number
        self.label = label
        self.text = text


class SnippetView(Gtk.ColumnView):

    def __init__(self):
        Gtk.ColumnView.__init__(self)

        self.list_store = Gio.ListStore.new(SnippetRow)
        self.selection = Gtk.SingleSelection.new(self.list_store)
        self.selection.set_autoselect(False)
        self.selection.set_can_unselect(True)
        self.set_model(self.selection)
        self.set_show_column_separators(True)
        self.set_show_row_separators(True)

        self._append_editable_column(_("Button Number"), "number", None)
        self._append_editable_column(_("Button Label"), "label",
                                     DEFAULT_SNIPPET_LABEL)
        self._append_editable_column(_("Snippet Text"), "text",
                                     DEFAULT_SNIPPET_TEXT)

        self.update()
        config.snippets_notify_add(self.on_snippets_changed)

    def _append_editable_column(self, title, field, placeholder):
        factory = Gtk.SignalListItemFactory()
        factory.connect("setup", self._setup_editor, field)
        factory.connect("bind", self._bind_editor, field, placeholder)

        column = Gtk.ColumnViewColumn.new(title, factory)
        column.set_expand(field != "number")
        self.append_column(column)

    def _setup_editor(self, _factory, list_item, field):
        if field == "number":
            editor = Gtk.SpinButton.new_with_range(0, 1000, 1)
            editor.set_numeric(True)
            editor.set_hexpand(False)
            editor.connect("activate", self._commit_number, list_item)
            focus = Gtk.EventControllerFocus.new()
            focus.connect("leave", self._on_number_focus_leave,
                          editor, list_item)
            editor.add_controller(focus)
        else:
            editor = Gtk.EditableLabel.new("")
            editor.set_hexpand(True)
            editor.connect("notify::editing", self._on_editing_changed,
                           list_item, field)
        list_item.set_child(editor)

    def _bind_editor(self, _factory, list_item, field, placeholder):
        row = list_item.get_item()
        editor = list_item.get_child()
        if row is None or editor is None:
            return
        if field == "number":
            editor.set_value(row.number)
        else:
            editor.set_text(getattr(row, field) or placeholder)

    def _commit_number(self, editor, list_item):
        row = list_item.get_item()
        if row is not None:
            self.on_number_edited(editor, row,
                                  str(editor.get_value_as_int()))

    def _on_number_focus_leave(self, _controller, editor, list_item):
        self._commit_number(editor, list_item)

    def _on_editing_changed(self, editor, _pspec, list_item, field):
        if editor.get_editing():
            return

        row = list_item.get_item()
        if row is None:
            return

        value = editor.get_text()
        if field == "label":
            if value != (row.label or DEFAULT_SNIPPET_LABEL):
                self.on_label_edited(editor, row, value)
        elif value != (row.text or DEFAULT_SNIPPET_TEXT):
            self.on_text_edited(editor, row, value)

    def on_snippets_changed(self, value):
        self.update()

    def update(self):
        last_number = self.get_selected_number()

        self.list_store.remove_all()
        for number, (label, text) in sorted(config.snippets.items()):
            self.list_store.append(SnippetRow(number, label, text))

        self.select_number(last_number)

    def on_number_edited(self, cell, row, new_text, user_data=None):
        number = row.number if row else self.get_selected_number()

        try:
            new_number = int(new_text)
        except ValueError:
            show_error_dialog(_("Must be an integer number"))
            cell.set_value(number)
            return

        if new_number == number:
            cell.set_value(number)
            return

        # The old spin cell constrained values to its 0..1000 adjustment.
        if new_number < 0 or new_number > 1000:
            show_error_dialog(_("Button number must be between 0 and 1000."))
            cell.set_value(number)
            return

        if new_number in config.snippets:
            show_error_dialog(_("Snippet %d is already in use.") % new_number)
            cell.set_value(number)
            return

        label, text = config.snippets[number]
        config.del_snippet(number)
        config.set_snippet(new_number, (label, text))
        self.select_number(new_number)

    def on_label_edited(self, cell, row, new_value, user_data=None):
        number = row.number if row else self.get_selected_number()
        if number is not None:
            label, text = config.snippets[number]
            config.set_snippet(number, (new_value, text))

    def on_text_edited(self, cell, row, new_value, user_data=None):
        number = row.number if row else self.get_selected_number()
        if number is not None:
            label, text = config.snippets[number]
            config.set_snippet(number, (label, new_value))

    def append(self, label, text):
        # Find the largest button number
        numbers = list(config.snippets.keys())
        max_number = max(numbers) if numbers else -1
        new_number = max_number + 1
        config.set_snippet(new_number, (label, text))
        self.select_number(new_number)

    def remove_selected(self):
        remove_number = self.get_selected_number()
        if remove_number is not None:

            # find a new item to select
            select_number = None
            numbers = sorted(config.snippets.keys())
            for i, number in enumerate(numbers):
                if number == remove_number:
                    if i < len(numbers) - 1:
                        select_number = numbers[i + 1]
                    elif i > 0:
                        select_number = numbers[i - 1]
            self.select_number(select_number)

            # delete snippet
            config.del_snippet(remove_number)

    def get_selected_number(self):
        row = self.selection.get_selected_item()
        if row:
            return row.number
        return None

    def select_number(self, number):
        if number is None:
            return

        for position in range(self.list_store.get_n_items()):
            row = self.list_store.get_item(position)
            if number == row.number:
                self.selection.set_selected(position)
                if hasattr(self, "scroll_to"):
                    self.scroll_to(position, None, Gtk.ListScrollFlags.SELECT)
                break
