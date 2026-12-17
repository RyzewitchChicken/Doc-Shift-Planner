import os

from app import create_app

app = create_app()

if __name__ == "__main__":
    is_render = os.environ.get("RENDER", "").lower() == "true"
    port = int(os.environ.get("PORT", "5000"))
    host = "0.0.0.0" if (is_render or "PORT" in os.environ) else "127.0.0.1"
    debug = False if is_render else os.environ.get("FLASK_DEBUG", "1") == "1"
    app.run(host=host, port=port, debug=debug)
