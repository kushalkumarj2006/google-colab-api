"""Cloudflare Python Workers entrypoint: exposes the FastAPI app via the ASGI connector."""

from workers import asgi

from colabapi.app import create_app

app = create_app()

Default = asgi.entrypoint(app)