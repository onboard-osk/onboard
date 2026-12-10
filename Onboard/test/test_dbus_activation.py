#!/usr/bin/python3

# Copyright © 2026 Onboard contributors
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
import unittest
from unittest import mock

from Onboard.Config import Config


class TestDBusActivationVisibility(unittest.TestCase):

    @staticmethod
    def _is_visible(xid_mode=False, start_minimized=False,
                    auto_show=False):
        config = mock.Mock()
        config.xid_mode = xid_mode
        config.start_minimized = start_minimized
        config.auto_show.enabled = auto_show
        return Config.is_visible_on_start(config)

    def test_regular_start_is_visible(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertTrue(self._is_visible())

    def test_dbus_activation_starts_hidden(self):
        with mock.patch.dict(
                os.environ,
                {"DBUS_STARTER_ADDRESS": "unix:path=/tmp/onboard-test"},
                clear=True):
            self.assertFalse(self._is_visible())

    def test_xembed_start_remains_visible(self):
        with mock.patch.dict(
                os.environ,
                {"DBUS_STARTER_ADDRESS": "unix:path=/tmp/onboard-test"},
                clear=True):
            self.assertTrue(self._is_visible(xid_mode=True))

    def test_other_hidden_start_modes_are_unchanged(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(self._is_visible(start_minimized=True))
            self.assertFalse(self._is_visible(auto_show=True))


if __name__ == "__main__":
    unittest.main()
