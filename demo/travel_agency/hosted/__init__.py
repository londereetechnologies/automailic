"""Hosted (HTTP) services in the Castle & Compass demo.

Unlike ``servers/`` (stdio processes the agency runs locally), these stand in for SaaS the
agency signs into over the internet. ``content_hub`` is the agency's hosted CMS: an MCP
server behind OAuth 2.1, built to develop and test MCP OAuth sign-in end to end offline.

    from hosted.content_hub import HubSettings, create_app, serve_in_thread
"""
