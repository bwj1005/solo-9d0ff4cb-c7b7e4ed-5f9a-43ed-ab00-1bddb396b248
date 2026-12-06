"""gunicorn / flask 入口。"""
from .web import create_app

application = create_app()

if __name__ == "__main__":
    from .config import Settings

    settings = Settings()
    application.run(host=settings.host, port=settings.port, threaded=True)
