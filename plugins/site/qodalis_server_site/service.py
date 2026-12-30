"""The site service: the Node plugin's ``SiteService`` as a base (plumbing, info, sites) and four mixins."""

from __future__ import annotations

from .service_base import SYSTEM_CALLER, SiteCaller, SiteServiceBase, SiteServiceOptions  # noqa: F401
from .service_media import SiteMediaMixin
from .service_menus_forms import SiteMenusFormsMixin
from .service_pages import SitePagesMixin
from .service_publish import SitePublishMixin


class SiteService(SitePagesMixin, SitePublishMixin, SiteMenusFormsMixin, SiteMediaMixin, SiteServiceBase):
    pass
