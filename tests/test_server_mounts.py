"""The plugin service ``server.mounts``: the first path segments the server answers itself."""
from qodalis_server import QdServerOptions, create_qd_server


def test_segments_list_the_first_segments_of_the_api_prefixes_and_of_the_public_paths():
    result = create_qd_server(QdServerOptions())
    mounts = result.builder.plugin_services.get("server.mounts")
    segments = mounts.segments()
    assert "api" in segments and "ws" in segments
    result.public_paths.append("/shop-api/public")
    result.add_qd_route_prefix("/Console-X/app")
    result.public_paths.append("/{param}/x")
    again = mounts.segments()
    assert "shop-api" in again and "console-x" in again and "{param}" not in again
    assert len(again) == len(set(again))
