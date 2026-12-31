"""The site service: the Node plugin's ``SiteService`` as a base (plumbing, info, sites) and four mixins."""

from __future__ import annotations

from .service_base import SYSTEM_CALLER, SiteCaller, SiteServiceBase, SiteServiceOptions, change_of, explorer_caller, item_address, single_statement  # noqa: F401
from .service_admin import SiteAdminMixin
from .service_data import SiteDataMixin
from .service_flow import SiteFlowMixin
from .service_media import SiteMediaMixin
from .service_menus_forms import SiteMenusFormsMixin
from .service_pages import SitePagesMixin
from .service_parts import SitePartsMixin
from .service_publish import SitePublishMixin
from .service_scripts import SiteScriptsMixin
from .service_texts import SiteTextsMixin
from .service_theme_apply import SiteThemeApplyMixin
from .service_themes import SiteThemesMixin


class SiteService(SiteAdminMixin, SiteDataMixin, SiteFlowMixin, SitePagesMixin, SitePartsMixin, SitePublishMixin, SiteScriptsMixin, SiteMenusFormsMixin, SiteTextsMixin, SiteMediaMixin, SiteThemesMixin, SiteThemeApplyMixin, SiteServiceBase):
    pass
