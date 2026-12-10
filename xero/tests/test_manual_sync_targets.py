# Copyright (c) 2024, EPI-USE Global Services and contributors
# For license information, please see license.txt

"""Every manual sync target on the dashboard must name a function that exists,
or the queued job fails in the worker with an import error."""

import inspect
import unittest

import frappe

from xero.xero.page.xero_sync_dashboard.xero_sync_dashboard import (
    MANUAL_SYNC_FUNCTIONS,
    manual_sync_kwargs,
)


class TestManualSyncTargets(unittest.TestCase):
    def test_every_target_resolves(self):
        for entity, path in MANUAL_SYNC_FUNCTIONS.items():
            with self.subTest(entity=entity):
                self.assertTrue(callable(frappe.get_attr(path)), path)

    def test_every_target_takes_the_arguments_it_is_queued_with(self):
        for entity, path in MANUAL_SYNC_FUNCTIONS.items():
            with self.subTest(entity=entity):
                kwargs = manual_sync_kwargs(entity, filters={"name": "x"})
                inspect.signature(frappe.get_attr(path)).bind(**kwargs)
