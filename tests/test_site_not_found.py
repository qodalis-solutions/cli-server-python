"""The not-found text of a site or form: three cases (a list, no item, no right to read) and one sort order."""

import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "plugins", "site"))

from qodalis_server_site.service_base import not_found_with_list


def test_a_caller_who_may_read_and_has_items_gets_the_list() -> None:
    assert not_found_with_list("site", "x", "sites", [{"id": "b", "name": "Beta"}, {"id": "a", "name": "Alpha"}]) == "site not found: x; sites: Alpha (a), Beta (b)"


def test_a_caller_who_may_read_and_has_no_item_is_told_there_are_none() -> None:
    assert not_found_with_list("site", "x", "sites", []) == "site not found: x; there are no sites"


def test_a_caller_who_may_not_read_gets_nothing_more_than_the_name_they_gave() -> None:
    assert not_found_with_list("site", "x", "sites", None) == "site not found: x"


def test_sorts_by_name_ordinally_ties_by_id_and_prints_an_entry_without_a_name_as_its_id() -> None:
    items = [{"id": "i3", "name": "alpha"}, {"id": "i2", "name": "Zed"}, {"id": "i5", "name": "Same"}, {"id": "i4", "name": "Same"}, {"id": "i1", "name": "Éclair"}, {"id": "i0", "name": ""}]
    assert not_found_with_list("site", "x", "sites", items) == "site not found: x; sites: i0, Same (i4), Same (i5), Zed (i2), alpha (i3), Éclair (i1)"
