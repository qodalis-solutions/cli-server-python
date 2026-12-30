"""The site plugin on a protected server, last review rules (Node: the new test of site-permissions.test.ts, rule 13i)."""

from __future__ import annotations

from .site_helpers import ADMIN
from .site_helpers_auth import start_protected, seed


def test_13i_a_media_upload_checks_site_edit_before_its_body_is_read_a_reader_gets_403_for_a_file_far_over_the_limit_an_editor_gets_413():
    p = start_protected()
    try:
        site = seed(p)["site"]
        boundary = "xBOUNDARYx"
        file = bytes([1]) * (11 * 1024 * 1024)
        body = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="a.png"\r\nContent-Type: image/png\r\n\r\n').encode() + file + f"\r\n--{boundary}--\r\n".encode()

        def post(token):
            return p.client.post(f"{ADMIN}/sites/{site['id']}/media", content=body,
                                 headers={"Authorization": f"Bearer {token}", "Content-Type": f"multipart/form-data; boundary={boundary}"})

        reader = post(p.tokens["reader"])
        assert [reader.status_code, reader.json()["code"]] == [403, "forbidden"]
        editor = post(p.tokens["editor"])
        assert [editor.status_code, editor.json()["code"]] == [413, "too_large"]
    finally:
        p.dispose()
