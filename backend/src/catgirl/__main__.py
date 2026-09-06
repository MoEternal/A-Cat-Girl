import uvicorn

from .config import get_settings
from .main import app


def main() -> None:
    settings = get_settings()
    server = uvicorn.Server(uvicorn.Config(
        app,
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level.lower(),
    ))
    app.state.updater.shutdown = lambda: setattr(server, "should_exit", True)
    server.run()


if __name__ == "__main__":
    main()
